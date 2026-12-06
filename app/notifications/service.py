"""Notification Agent runtime: turns events into notifications and delivers them."""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import log
from app.models import Device, Notification, NotificationPreference, Reminder, Task, User
from app.notifications import channels as channel_registry
from app.notifications.policy import choose_channels, delivery_time
from app.services.timeutil import user_zone


async def get_preferences(db: AsyncSession, user_id: uuid.UUID) -> NotificationPreference:
    prefs = await db.get(NotificationPreference, user_id)
    if prefs is None:
        prefs = NotificationPreference(user_id=user_id, routing={})
        db.add(prefs)
        await db.flush()
    return prefs


async def notify(
    db: AsyncSession,
    user_id: uuid.UUID,
    source_agent: str,
    title: str,
    body: str,
    now: datetime,
    reminder_id: uuid.UUID | None = None,
    urgent: bool = False,
    link: str | None = None,
) -> Notification:
    """Create a notification with its channels and delivery time. Doesn't commit.
    `link` is where tapping it goes: an app path or an https URL (default: the agent's page)."""
    if link and not (link.startswith("/") or link.startswith("https://")):
        link = None  # only app paths and secure web links
    # Fit the columns: a long task or email subject must not make the insert fail (that
    # rolled back whole batches, and the same item failed again on every tick).
    title, body = _fit(title, TITLE_MAX), _fit(body, BODY_MAX)
    prefs = await get_preferences(db, user_id)
    enabled = {"push": prefs.push_enabled, "email": prefs.email_enabled,
               "whatsapp": prefs.whatsapp_enabled}
    chosen = choose_channels(source_agent, prefs.routing or {}, enabled)
    tz = await user_zone(db, user_id)
    deliver_after, held = delivery_time(now, tz, prefs.quiet_hours_enabled,
                                        prefs.quiet_start, prefs.quiet_end, urgent)
    n = Notification(
        owner_user_id=user_id,
        source_agent=source_agent,
        title=title,
        body=body,
        link=link[:500] if link else None,
        channels=chosen,
        status="pending" if chosen else "skipped",
        held_for_quiet_hours=held,
        deliver_after=deliver_after,
        reminder_id=reminder_id,
        results={} if chosen else {"note": "every channel for this agent is turned off"},
    )
    db.add(n)
    await db.flush()
    return n


TITLE_MAX = 300
BODY_MAX = 2000


def _fit(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


async def notify_for_reminder(db: AsyncSession, reminder: Reminder, now: datetime) -> Notification:
    body = "You asked Personal AI Agent to remind you."
    if reminder.task_id:
        task = await db.get(Task, reminder.task_id)
        if task and task.due_at:
            tz = await user_zone(db, reminder.owner_user_id)
            body = f"Due {task.due_at.astimezone(tz):%a %d %b, %H:%M}."
    return await notify(db, reminder.owner_user_id, "task", f"Reminder: {reminder.title}",
                        body, now, reminder_id=reminder.id)


async def deliver(db: AsyncSession, n: Notification, now: datetime) -> None:
    """Try each channel that hasn't succeeded yet. Retries with backoff, then gives up."""
    user = await db.get_one(User, n.owner_user_id)
    devices = list((await db.scalars(
        select(Device).where(Device.owner_user_id == n.owner_user_id))).all())
    results = dict(n.results or {})
    # Channels as they are now, not when the alert was made: one held overnight for quiet
    # hours mustn't go to WhatsApp after WhatsApp was turned off (or its number removed).
    prefs = await get_preferences(db, n.owner_user_id)
    still = {c for c, on in (("push", prefs.push_enabled), ("email", prefs.email_enabled),
                             ("whatsapp", prefs.whatsapp_enabled)) if on}
    dropped = [c for c in n.channels if c not in still and not (results.get(c) or {}).get("ok")]
    if dropped:
        n.channels = [c for c in n.channels if c not in dropped]
        for c in dropped:
            results[c] = {"ok": False, "detail": "turned off before it was sent"}
        if not n.channels:
            n.results, n.status = results, "skipped"
            return
    retry = False
    for name in n.channels:
        if (results.get(name) or {}).get("ok"):
            continue
        try:
            # A savepoint: a channel's own database writes (dropping a dead push token) that
            # fail are undone on their own, and the session stays usable for the rest.
            async with db.begin_nested():
                res = await channel_registry.CHANNEL_IMPLS[name].send(db, user, n, devices)
        except Exception as exc:  # noqa: BLE001 - one channel's surprise mustn't undo the others
            log.warning("notification_channel_failed", channel=name, error=type(exc).__name__)
            res = channel_registry.ChannelResult(False, "unexpected error", retry=True)
        results[name] = {"ok": res.ok, "detail": res.detail}
        retry = retry or (not res.ok and res.retry)

    n.results = results
    n.attempts += 1
    oks = [bool((results.get(c) or {}).get("ok")) for c in n.channels]
    if oks and all(oks):
        n.status, n.sent_at = "sent", now
    elif retry and n.attempts < get_settings().notification_max_attempts:
        n.status = "pending"
        n.deliver_after = now + timedelta(minutes=2 ** n.attempts)
    else:
        n.status = "partial" if any(oks) else "failed"
        n.sent_at = now if any(oks) else None
