"""Google Calendar events copied into tasks.

Each event from yesterday to 30 days ahead becomes one task (matched by the event id), so
meetings and activities show up next to everything else on the task list. A changed event
updates its task; a cancelled or deleted event removes its task while it is still open; an
event that has ended is marked done. Turning the copy off, or disconnecting the calendar,
removes the open copies. Only the title, times and place are kept.
"""

import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import log
from app.integrations import google
from app.integrations.connections import CalendarStatus, get_connection, todays_events
from app.models import Connection, Task
from app.models.base import utcnow
from app.services.timeutil import user_zone

SOURCE = "google_calendar"
SYNC_EVERY = timedelta(minutes=15)
RETRY_AFTER = timedelta(minutes=30)  # after a failed sync
PAST = timedelta(days=1)
AHEAD = timedelta(days=30)


def _times(ev: google.CalendarEvent, tz: ZoneInfo) -> tuple[datetime, datetime | None]:
    """When the task is due, and when it ends. All-day events are due at the end of their
    first day (local time), so they read as "today" rather than overdue from midnight."""
    if ev.all_day:
        day = date.fromisoformat(ev.start[:10])
        return datetime.combine(day, time(23, 59), tz), None
    return datetime.fromisoformat(ev.start), datetime.fromisoformat(ev.end) if ev.end else None


def _starts(ev: google.CalendarEvent, tz: ZoneInfo) -> datetime:
    if ev.all_day:
        return datetime.combine(date.fromisoformat(ev.start[:10]), time(0), tz)
    return datetime.fromisoformat(ev.start)


async def sync_user(db: AsyncSession, user_id: uuid.UUID, now: datetime | None = None
                    ) -> tuple[CalendarStatus, int]:
    """Copy one user's events into tasks. Returns the calendar status and tasks changed."""
    now = now or utcnow()
    conn = await get_connection(db, user_id, "calendar")
    if conn is None or not conn.sync_to_tasks:
        return ("not_connected" if conn is None else "connected"), 0
    start, end = now - PAST, now + AHEAD
    status, events = await todays_events(db, user_id, start, end)
    if status != "connected":
        # Never delete anything when the calendar couldn't be read, and wait before trying
        # again, so a broken calendar isn't retried on every tick.
        conn.sync_retry_at = now + RETRY_AFTER
        await db.commit()
        return status, 0
    tz = await user_zone(db, user_id)

    # Only copies that can still matter: open ones, and any in (or just before) the window.
    # Not the whole history of done meetings on every sync.
    existing = {t.external_id: t for t in (await db.scalars(select(Task).where(
        Task.owner_user_id == user_id, Task.external_source == SOURCE,
        or_(Task.status == "open", Task.due_at >= start - timedelta(days=1))))).all()}
    changed = 0
    seen: set[str] = set()
    for ev in events:
        if not ev.start:
            continue
        due, ends = _times(ev, tz)
        title = ev.title[:300]
        place = ev.location[:300] if ev.location else None
        seen.add(ev.id)
        task = existing.get(ev.id)
        if task is None:
            task = Task(owner_user_id=user_id, title=title, due_at=due, ends_at=ends,
                        location=place, priority="normal", status="open",
                        source_agent="calendar", external_source=SOURCE, external_id=ev.id,
                        notes="All day" if ev.all_day else None)
            db.add(task)
            existing[ev.id] = task
            changed += 1
        elif (task.title, task.due_at, task.ends_at, task.location) != (title, due, ends, place):
            task.title, task.due_at, task.ends_at, task.location = title, due, ends, place
            changed += 1
        # A meeting that is over needs no ticking off.
        over = (ends or due) <= now
        if over and task.status == "open":
            task.status, task.completed_at = "done", ends or due
            changed += 1

    # Open copies of events that are gone from the calendar (cancelled, deleted, moved out).
    # If Google's list was cut short, only up to the last event it did send: past that,
    # "missing" just means "not fetched", and deleting would lose real tasks and reminders.
    truncated = getattr(events, "truncated", False)
    last = end
    if truncated:
        # Google lists by start, and an all-day event starts at midnight: its due time (23:59)
        # would wrongly cover that day's later meetings that weren't fetched.
        dated = [_starts(ev, tz) for ev in events if ev.start]
        last = max(dated) if dated else start
        log.warning("calendar_list_truncated", events=len(events))

    def gone(due: datetime) -> bool:
        return start <= due < last if truncated else start <= due <= end

    for ext_id, task in existing.items():
        if ext_id in seen or task.status != "open" or task.due_at is None:
            continue
        if gone(task.due_at):
            await db.delete(task)
            changed += 1

    conn.synced_at, conn.sync_retry_at = now, None
    await db.commit()
    if changed:
        log.info("calendar_tasks_synced", changed=changed)
    return status, changed


async def sync_if_stale(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Sync on read when the worker hasn't lately, so new events appear without waiting."""
    conn = await get_connection(db, user_id, "calendar")
    if conn is None or not conn.sync_to_tasks or conn.status != "active":
        return
    now = utcnow()
    if conn.sync_retry_at is not None and conn.sync_retry_at > now:
        return  # failed recently: wait
    if conn.synced_at is None or conn.synced_at < now - timedelta(minutes=5):
        await sync_user(db, user_id)


async def sync_due(db: AsyncSession, now: datetime) -> int:
    """Worker job: sync calendars not synced in the last 15 minutes."""
    # Plain ids, not rows: a rollback after one failure would expire every loaded row.
    owners = (await db.scalars(
        select(Connection.owner_user_id).where(
            Connection.service == "calendar", Connection.status == "active",
            Connection.sync_to_tasks.is_(True),
            (Connection.synced_at.is_(None)) | (Connection.synced_at <= now - SYNC_EVERY),
            (Connection.sync_retry_at.is_(None)) | (Connection.sync_retry_at <= now))
        .order_by(Connection.synced_at.asc().nulls_first())
        .limit(20)
    )).all()
    total = 0
    for owner in owners:
        try:
            total += (await sync_user(db, owner, now))[1]
        except Exception:  # noqa: BLE001 - one bad calendar must not stop the others
            log.exception("calendar_sync_failed")
            await db.rollback()
    return total


async def remove_open_copies(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Delete the open tasks copied from the calendar (done ones stay as history)."""
    res = await db.execute(delete(Task).where(
        Task.owner_user_id == user_id, Task.external_source == SOURCE, Task.status == "open"))
    return res.rowcount or 0
