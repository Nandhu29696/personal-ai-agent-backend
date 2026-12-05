"""Delivery channels. Each returns a result instead of raising, so one failing channel
doesn't block the others."""

import asyncio
import json
import time
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

import aiosmtplib
import httpx
from pywebpush import WebPushException, webpush
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import log
from app.core.mailer import send_email
from app.models import Device, Notification, NotificationPreference, User, WebPushSubscription
from app.notifications import whatsapp
from app.services import usage


@dataclass
class ChannelResult:
    ok: bool
    detail: str
    retry: bool = False


class Channel(Protocol):
    async def send(self, db: AsyncSession, user: User, n: Notification,
                   devices: list[Device]) -> ChannelResult: ...


class EmailChannel:
    async def send(self, db: AsyncSession, user: User, n: Notification,
                   devices: list[Device]) -> ChannelResult:
        if not user.email_verified:
            # Never mail an address nobody has proven: it may belong to someone else.
            return ChannelResult(False, "email address not confirmed yet")
        s = get_settings()
        msg = EmailMessage()
        msg["From"] = s.smtp_from
        msg["To"] = user.email
        msg["Subject"] = n.title
        more = f"\n\nRead more: {n.link}" if n.link and n.link.startswith("https://") else ""
        msg.set_content(f"{n.body}{more}\n\n— Personal AI Agent")
        try:
            await send_email(msg)  # usage is recorded by the mailer
        except (aiosmtplib.SMTPException, OSError) as exc:
            log.warning("email_send_failed", error=type(exc).__name__)
            return ChannelResult(False, f"email failed: {type(exc).__name__}", retry=True)
        return ChannelResult(True, "sent")


class PushChannel:
    """Phones through the Expo push service (FCM on Android, APNs on iOS), and browsers through
    Web Push (the website's notifications, even with its tab closed)."""

    async def send(self, db: AsyncSession, user: User, n: Notification,
                   devices: list[Device]) -> ChannelResult:
        subs = list((await db.scalars(select(WebPushSubscription)
                                      .where(WebPushSubscription.owner_user_id == user.id))).all())
        if not devices and not subs:
            return ChannelResult(False, "no phone or browser registered for push")
        sent, retry = 0, False
        if devices:
            ok, again = await self._expo(db, n, devices)
            sent, retry = sent + ok, retry or again
        if subs:
            ok, again = await self._web(db, n, subs)
            sent, retry = sent + ok, retry or again
        if sent:
            return ChannelResult(True, f"sent to {sent} device(s)")
        return ChannelResult(False, "push rejected by every device", retry=retry)

    async def _expo(self, db: AsyncSession, n: Notification,
                    devices: list[Device]) -> tuple[int, bool]:
        s = get_settings()
        messages = [
            {"to": d.expo_push_token, "title": n.title, "body": n.body, "sound": "default",
             "data": {"notification_id": str(n.id), "agent": n.source_agent, "url": open_url(n)}}
            for d in devices
        ]
        headers = {"Accept": "application/json"}
        if s.expo_access_token:
            headers["Authorization"] = f"Bearer {s.expo_access_token}"
        try:
            async with httpx.AsyncClient(timeout=10,
                                         event_hooks=usage.http_hooks("expo_push")) as client:
                res = await client.post(s.expo_push_url, json=messages, headers=headers)
            res.raise_for_status()
            tickets = res.json().get("data", [])
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("push_send_failed", error=type(exc).__name__)
            return 0, True

        ok = 0
        for device, ticket in zip(devices, tickets, strict=False):
            if ticket.get("status") == "ok":
                ok += 1
            elif (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                # The app was uninstalled or the token rotated: stop sending to it.
                await db.execute(delete(Device).where(Device.id == device.id))
        return ok, False

    async def _web(self, db: AsyncSession, n: Notification,
                   subs: list[WebPushSubscription]) -> tuple[int, bool]:
        s = get_settings()
        if not (s.vapid_public_key and s.vapid_private_key):
            return 0, False
        payload = json.dumps({
            "title": n.title, "body": n.body, "tag": str(n.id),
            "url": open_url(n),
        })
        ok, retry = 0, False
        for sub in subs:
            if not is_push_service(sub.endpoint):  # saved before the check existed
                await db.execute(delete(WebPushSubscription)
                                 .where(WebPushSubscription.id == sub.id))
                continue
            info = {"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}}
            host = httpx.URL(sub.endpoint).host
            started = time.monotonic()
            try:
                # pywebpush is synchronous; keep the event loop free while it talks to the
                # browser's push service.
                await asyncio.to_thread(
                    webpush, subscription_info=info, data=payload, ttl=12 * 3600,
                    vapid_private_key=s.vapid_private_key,
                    vapid_claims={"sub": s.vapid_subject}, timeout=10)
                ok += 1
                await usage.record("web_push", ok=True, operation=host,
                                   latency_ms=int((time.monotonic() - started) * 1000))
            except WebPushException as exc:
                code = getattr(exc.response, "status_code", None)
                await usage.record("web_push", ok=False, operation=host, http_status=code,
                                   latency_ms=int((time.monotonic() - started) * 1000))
                if code in (404, 410):
                    # The browser unsubscribed or the subscription expired.
                    await db.execute(delete(WebPushSubscription)
                                     .where(WebPushSubscription.id == sub.id))
                else:
                    log.warning("web_push_failed", status=code)
                    retry = True
            except Exception as exc:  # noqa: BLE001 - network errors from requests
                log.warning("web_push_failed", error=type(exc).__name__)
                retry = True
        return ok, retry


# Where a click on a browser notification opens the website.
WEB_PATHS = {"task": "/tasks", "weather": "/weather", "email": "/email", "news": "/news",
             "travel": "/travel", "brief": "/brief", "health": "/health"}


def open_url(n: Notification) -> str:
    """What tapping a notification opens: its own link, else its agent's page."""
    return n.link or WEB_PATHS.get(n.source_agent, "/alerts")


# The browsers' own push services. A subscription anywhere else is refused, so the server
# never POSTs to an address a user made up (an internal host, say).
PUSH_SERVICE_HOSTS = ("fcm.googleapis.com", "push.services.mozilla.com", "notify.windows.com",
                      "push.apple.com")


def is_push_service(endpoint: str) -> bool:
    try:
        url = httpx.URL(endpoint)
    except (httpx.InvalidURL, TypeError, ValueError):
        return False
    host = (url.host or "").lower().rstrip(".")
    return url.scheme == "https" and url.port in (None, 443) and any(
        host == h or host.endswith("." + h) for h in PUSH_SERVICE_HOSTS)


class WhatsAppChannel:
    """Sends via an approved template, only to a number the user verified."""

    async def send(self, db: AsyncSession, user: User, n: Notification,
                   devices: list[Device]) -> ChannelResult:
        if not whatsapp.is_configured():
            return ChannelResult(False, "WhatsApp isn't set up on this server")
        prefs = await db.get(NotificationPreference, user.id)
        if prefs is None or not prefs.whatsapp_phone or prefs.whatsapp_verified_at is None:
            return ChannelResult(False, "no verified WhatsApp number")
        text = f"{n.title}: {n.body}".strip()  # template variables can't hold newlines
        try:
            await whatsapp.send_template(prefs.whatsapp_phone,
                                         get_settings().whatsapp_template_alert, text)
        except whatsapp.WhatsAppError as exc:
            return ChannelResult(False, str(exc)[:200], retry=exc.retry)
        return ChannelResult(True, "sent")


CHANNEL_IMPLS: dict[str, Channel] = {
    "push": PushChannel(),
    "email": EmailChannel(),
    "whatsapp": WhatsAppChannel(),
}
