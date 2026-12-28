"""WhatsApp Cloud API (Meta) for the Notification Agent.

Business-initiated messages must use templates approved in WhatsApp Manager. Personal AI Agent uses
two, each with one body variable {{1}}:
  personal_ai_agent_code  — "Your Personal AI Agent code is {{1}}. It expires in 10 minutes."
  personal_ai_agent_alert — "{{1}}"   (the alert title and text)
A number is only messaged after its owner proves it with a code (explicit opt-in).
"""

import hashlib
import hmac
import re
import secrets
import uuid
from datetime import datetime, timedelta

import httpx

from app.core.config import get_settings
from app.services import usage

transport: httpx.AsyncBaseTransport | None = None
PHONE = re.compile(r"^\+[1-9]\d{7,14}$")  # E.164
CODE_TTL = timedelta(minutes=10)
MAX_CODE_ATTEMPTS = 5


class WhatsAppError(Exception):
    def __init__(self, message: str, *, retry: bool = False) -> None:
        super().__init__(message)
        self.retry = retry


def is_configured() -> bool:
    s = get_settings()
    return bool(s.whatsapp_phone_number_id and s.whatsapp_access_token)


def normalise(phone: str) -> str:
    cleaned = re.sub(r"[\s()-]", "", phone)
    if not PHONE.match(cleaned):
        raise ValueError("Enter the number in international format, e.g. +44 7700 900123")
    return cleaned


def mask(phone: str | None) -> str | None:
    return f"{phone[:3]} •••• {phone[-4:]}" if phone else None


def code_hash(user_id: uuid.UUID, code: str) -> str:
    """Keyed and per-user, so a leaked database can't be turned back into codes."""
    key = get_settings().jwt_signing_key.encode()
    return hmac.new(key, f"whatsapp-code:{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


def new_code(user_id: uuid.UUID) -> tuple[str, str]:
    code = f"{secrets.randbelow(1_000_000):06d}"
    return code, code_hash(user_id, code)


def code_expiry(now: datetime) -> datetime:
    return now + CODE_TTL


def template_text(text: str) -> str:
    """WhatsApp rejects variables with newlines, tabs or more than 4 spaces in a row."""
    text = re.sub(r"\s*\n\s*", " · ", text.strip())
    return re.sub(r"[ \t]{2,}", " ", text)[:1000]


def webhook_configured() -> bool:
    s = get_settings()
    return is_configured() and bool(s.whatsapp_app_secret and s.whatsapp_verify_token)


def signature_ok(body: bytes, header: str | None) -> bool:
    """Meta signs each webhook delivery with the app secret (X-Hub-Signature-256)."""
    secret = get_settings().whatsapp_app_secret
    if not secret or not header or not header.startswith("sha256="):
        return False
    want = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, header.removeprefix("sha256="))


async def send_template(to: str, template: str, text: str) -> str:
    s = get_settings()
    text = template_text(text)
    return await _post({
        "messaging_product": "whatsapp",
        "to": to.lstrip("+"),
        "type": "template",
        "template": {
            "name": template,
            "language": {"code": s.whatsapp_template_language},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": text}]}],
        },
    })


async def reply_text(to: str, text: str) -> str:
    """A plain reply. WhatsApp allows these only within 24 hours of the user's own message,
    so it is used only to answer one."""
    return await _post({"messaging_product": "whatsapp", "to": to.lstrip("+"), "type": "text",
                        "text": {"body": text[:1000], "preview_url": False}})


async def _post(body: dict) -> str:
    s = get_settings()
    url = (f"https://graph.facebook.com/{s.whatsapp_api_version}/"
           f"{s.whatsapp_phone_number_id}/messages")
    try:
        async with httpx.AsyncClient(timeout=10, transport=transport,
                                     event_hooks=usage.http_hooks("whatsapp")) as client:
            res = await client.post(url, json=body,
                                    headers={"Authorization": f"Bearer {s.whatsapp_access_token}"})
    except httpx.HTTPError as exc:
        raise WhatsAppError(f"WhatsApp unreachable: {type(exc).__name__}", retry=True) from exc
    if res.status_code == 429 or res.status_code >= 500:
        raise WhatsAppError(f"WhatsApp busy ({res.status_code})", retry=True)
    if res.status_code != 200:
        try:
            detail = str(res.json().get("error", {}).get("message", ""))
        except (ValueError, AttributeError):
            detail = ""
        raise WhatsAppError(f"WhatsApp refused the message ({res.status_code}) {detail}".strip())
    # A 200 means it was sent: an odd body must not make us send it again.
    try:
        return str(res.json()["messages"][0]["id"])
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return ""
