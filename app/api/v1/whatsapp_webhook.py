"""Incoming WhatsApp messages (Meta webhook).

WhatsApp is the Notification Agent's channel: it sends alerts to numbers their owners
verified. Meta's terms don't allow a general-purpose AI assistant on the WhatsApp Business
Platform, so replies here are never passed to the assistant. They are fixed commands only:
STOP and START turn alerts off and on, anything else gets a short help message.

Every delivery must carry Meta's signature (X-Hub-Signature-256, keyed with the app secret);
anything unsigned is refused. Replies go only to verified numbers, within WhatsApp's 24-hour
reply window that the user's own message opens.
"""

import hmac
import json
from collections import OrderedDict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.logging import log
from app.models import AuditLog, NotificationPreference
from app.notifications import whatsapp

router = APIRouter(prefix="/webhooks/whatsapp", tags=["webhooks"])

STOP_WORDS = frozenset({"stop", "unsubscribe", "stop all", "cancel", "end", "quit"})
START_WORDS = frozenset({"start", "unstop", "resume"})
HELP = ("This number sends your Personal AI Agent alerts. Reply STOP to turn them off or "
        "START to turn them back on. To talk to the assistant, open the app.")
STOPPED = ("WhatsApp alerts are off. Reply START to turn them back on, or change it in the "
           "app under Settings > Notifications.")
STARTED = "WhatsApp alerts are back on. Reply STOP at any time to turn them off."

# Meta may deliver the same message more than once; answer each one once.
_seen: OrderedDict[str, None] = OrderedDict()
SEEN_MAX = 2000


def _first_time(message_id: str) -> bool:
    """False for a message already answered. One without an id can't be checked: answer it."""
    if not message_id:
        return True
    if message_id in _seen:
        return False
    _seen[message_id] = None
    while len(_seen) > SEEN_MAX:
        _seen.popitem(last=False)
    return True


def reset() -> None:
    _seen.clear()


@router.get("", response_class=PlainTextResponse, include_in_schema=False)
async def verify(mode: str = Query("", alias="hub.mode"),
                 token: str = Query("", alias="hub.verify_token"),
                 challenge: str = Query("", alias="hub.challenge", max_length=200)) -> str:
    """Meta's one-time check when the webhook URL is saved in the Meta app."""
    want = get_settings().whatsapp_verify_token
    if not whatsapp.webhook_configured() or mode != "subscribe" or not want or not (
            hmac.compare_digest(token.encode(), want.encode())):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Verification failed")
    return challenge


def _text_of(message: dict[str, Any]) -> str:
    kind = message.get("type")
    if kind == "text":
        return str((message.get("text") or {}).get("body", ""))
    if kind == "button":
        return str((message.get("button") or {}).get("text", ""))
    if kind == "interactive":
        reply = message.get("interactive") or {}
        picked = reply.get("button_reply") or reply.get("list_reply") or {}
        return str(picked.get("title", ""))
    return ""


async def _handle(db: AsyncSession, message: dict[str, Any]) -> None:
    sender = str(message.get("from", ""))
    if not sender.isdigit() or not _first_time(str(message.get("id", ""))):
        return
    phone = f"+{sender}"
    owners = list((await db.scalars(
        select(NotificationPreference).where(NotificationPreference.whatsapp_phone == phone,
                                             NotificationPreference.whatsapp_verified_at
                                             .is_not(None)))).all())
    if not owners:
        return  # not a verified number: say nothing to strangers
    said = " ".join(_text_of(message).lower().split()).strip(" .!")
    if said in STOP_WORDS:
        answer, enabled, action = STOPPED, False, "whatsapp.stopped_by_reply"
    elif said in START_WORDS:
        answer, enabled, action = STARTED, True, "whatsapp.started_by_reply"
    else:
        answer, enabled, action = HELP, None, None
    if enabled is not None:
        for prefs in owners:
            if prefs.whatsapp_enabled != enabled:
                prefs.whatsapp_enabled = enabled
                db.add(AuditLog(owner_user_id=prefs.user_id, actor="user", action=action,
                                target="whatsapp"))
        await db.commit()
    try:
        await whatsapp.reply_text(phone, answer)
    except whatsapp.WhatsAppError as exc:
        log.warning("whatsapp_reply_failed", error=str(exc))


def _dicts(items: Any) -> list[dict[str, Any]]:
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _values(event: Any) -> list[dict[str, Any]]:
    """The "value" of every change in a delivery; anything oddly shaped is skipped."""
    if not isinstance(event, dict):
        return []
    return [change["value"] for entry in _dicts(event.get("entry"))
            for change in _dicts(entry.get("changes")) if isinstance(change.get("value"), dict)]


@router.post("", include_in_schema=False)
async def receive(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, bool]:
    if not whatsapp.webhook_configured():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    body = await request.body()
    if not whatsapp.signature_ok(body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bad signature")
    try:
        event = json.loads(body)
    except ValueError:
        return {"ok": True}  # signed but unreadable: nothing to do, and no retry wanted
    for value in _values(event):
        for update in _dicts(value.get("statuses")):
            if update.get("status") == "failed":
                errors = _dicts(update.get("errors")) or [{}]
                log.warning("whatsapp_delivery_failed", code=errors[0].get("code"))
        for message in _dicts(value.get("messages")):
            await _handle(db, message)
    return {"ok": True}
