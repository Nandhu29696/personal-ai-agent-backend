"""Background worker: reminders, weather, Gmail, news, trips and notification delivery.

Run one or more of these alongside the API:  uv run python -m app.worker

Rows are claimed with SELECT ... FOR UPDATE SKIP LOCKED, so several workers never pick the
same reminder, and a reminder creates at most one notification (unique reminder_id).
Delivery is at-least-once: if the process dies after sending but before committing, that
notification can be sent again.

Two loops run side by side. The fast one (every WORKER_FAST_POLL_SECONDS) fires reminders,
medicine and appointment alerts and sends notifications; the slow one (every
WORKER_POLL_SECONDS) does everything else. A slow Gmail sync or news refresh never holds up
a medicine reminder.
"""

import asyncio
import signal
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.assistant import engine as assistant_engine
from app.assistant.brief import briefs_due
from app.assistant.rules import rules_due
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.logging import configure_logging, log
from app.documents.service import index_due
from app.email_agent.service import sync_due
from app.health.service import health_due
from app.health.smart import weekly_reports
from app.integrations import calendar_sync
from app.models import JobExecution, JobRun, Notification, Reminder, WorkerHeartbeat
from app.models.base import utcnow
from app.news.service import digests_due
from app.notifications.service import deliver, notify_for_reminder
from app.services import approvals, retention, runtime_settings, usage
from app.travel.service import check_trips
from app.weather.climate import watch_due as climate_watch_due
from app.weather.service import check_due_places

BATCH = 50
JOB_HISTORY_LIMIT = 1_000
WORKER_HISTORY_LIMIT = 50


async def fire_due_reminders(db: AsyncSession, now: datetime) -> int:
    reminders = (await db.scalars(
        select(Reminder)
        .where(Reminder.status == "scheduled", Reminder.remind_at <= now)
        .order_by(Reminder.remind_at)
        .limit(BATCH)
        .with_for_update(skip_locked=True)
    )).all()
    ids = [r.id for r in reminders]  # plain ids: a savepoint rollback expires loaded rows
    sent = 0
    for reminder_id in ids:
        reminder = await db.get_one(Reminder, reminder_id)
        try:
            # Each in its own savepoint: one that can't be sent is marked failed on its own,
            # instead of undoing the batch and blocking every reminder behind it.
            async with db.begin_nested():
                await notify_for_reminder(db, reminder, now)
                reminder.status = "sent"
                reminder.sent_at = now
            sent += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("reminder_failed", reminder_id=str(reminder_id), error=type(exc).__name__)
            await db.execute(update(Reminder).where(Reminder.id == reminder_id)
                             .values(status="failed"))
    await db.commit()
    return sent


# How long a claimed notification is left alone before another run may try it again.
DELIVERY_LEASE = timedelta(minutes=5)


async def deliver_due_notifications(db: AsyncSession, now: datetime) -> int:
    """Claim a batch with a short lease, then send and commit one at a time. A worker killed
    mid-batch re-sends at most the one it was on (after the lease), never the whole batch, and
    one notification's database error can't undo the others."""
    ids = list((await db.scalars(
        select(Notification.id)
        .where(Notification.status == "pending", Notification.deliver_after <= now)
        .order_by(Notification.deliver_after)
        .limit(BATCH)
        .with_for_update(skip_locked=True)
    )).all())
    if not ids:
        return 0
    await db.execute(update(Notification).where(Notification.id.in_(ids))
                     .values(deliver_after=now + DELIVERY_LEASE)
                     .execution_options(synchronize_session=False))
    await db.commit()
    for nid in ids:
        try:
            n = await db.get(Notification, nid, populate_existing=True)
            if n is None or n.status != "pending":
                continue
            await deliver(db, n, now)
            await db.commit()
        except Exception as exc:  # noqa: BLE001 - the lease brings it back for another try
            await db.rollback()
            log.warning("notification_delivery_failed", notification_id=str(nid),
                        error=type(exc).__name__)
    return len(ids)


JOB_TIME_LIMIT = 120  # seconds


async def _job(name: str, fn: Callable[[AsyncSession, datetime], Awaitable[int]]) -> int:
    """Run one job in its own session; a failure is logged and doesn't stop the others."""
    started_at = utcnow()
    started_clock = time.monotonic()
    try:
        await _save_job_status(name, started_at, None, None, "running", None, None)
    except Exception:  # noqa: BLE001
        log.exception("worker_job_status_write_failed", job=name, phase="start")

    try:
        with usage.acting_as(usage.JOB_AGENTS.get(name, "system")):
            async with SessionLocal() as db:
                # A time limit: one job stuck on a slow outside service mustn't hold up
                # reminders and delivery for everyone. Work it already committed is kept.
                result_count = await asyncio.wait_for(fn(db, started_at), JOB_TIME_LIMIT)
                await db.commit()
    except Exception as exc:  # noqa: BLE001
        completed_at = utcnow()
        duration_ms = int((time.monotonic() - started_clock) * 1000)
        log.exception("worker_job_failed", job=name)
        try:
            await _save_job_status(
                name, started_at, completed_at, duration_ms, "failed", 0, type(exc).__name__)
        except Exception:  # noqa: BLE001
            log.exception("worker_job_status_write_failed", job=name, phase="failure")
        return 0

    completed_at = utcnow()
    duration_ms = int((time.monotonic() - started_clock) * 1000)
    try:
        await _save_job_status(
            name, started_at, completed_at, duration_ms, "succeeded", result_count, None)
    except Exception:  # noqa: BLE001
        log.exception("worker_job_status_write_failed", job=name, phase="completion")
    return result_count


async def _save_job_status(
    name: str,
    started_at: datetime,
    completed_at: datetime | None,
    duration_ms: int | None,
    status: str,
    result_count: int | None,
    error_type: str | None,
) -> None:
    async with SessionLocal() as db:
        run = await db.get(JobRun, name)
        if run is None:
            run = JobRun(name=name)
            db.add(run)
        run.last_started_at = started_at
        run.last_status = status
        run.last_error_type = error_type
        if completed_at is not None:
            run.last_completed_at = completed_at
            run.last_duration_ms = duration_ms
            run.last_result_count = result_count
            if status == "failed" or (result_count or 0) > 0:
                db.add(JobExecution(
                    job_name=name,
                    started_at=started_at,
                    completed_at=completed_at,
                    duration_ms=duration_ms or 0,
                    status=status,
                    result_count=result_count or 0,
                    error_type=error_type,
                ))
                await db.flush()
                retained_ids = (
                    select(JobExecution.id)
                    .where(JobExecution.job_name == name)
                    .order_by(JobExecution.started_at.desc())
                    .limit(JOB_HISTORY_LIMIT)
                )
                await db.execute(
                    delete(JobExecution).where(
                        JobExecution.job_name == name,
                        JobExecution.id.not_in(retained_ids),
                    )
                )
        await db.commit()


async def _save_worker_heartbeat(
    worker_id: str, started_at: datetime, poll_seconds: int, status: str
) -> None:
    async with SessionLocal() as db:
        heartbeat = await db.get(WorkerHeartbeat, worker_id)
        if heartbeat is None:
            heartbeat = WorkerHeartbeat(worker_id=worker_id, started_at=started_at)
            db.add(heartbeat)
        heartbeat.last_seen_at = utcnow()
        heartbeat.poll_seconds = poll_seconds
        heartbeat.status = status
        if heartbeat in db.new:
            await db.flush()
            retained_ids = (
                select(WorkerHeartbeat.worker_id)
                .order_by(WorkerHeartbeat.last_seen_at.desc())
                .limit(WORKER_HISTORY_LIMIT)
            )
            await db.execute(
                delete(WorkerHeartbeat).where(
                    WorkerHeartbeat.worker_id.not_in(retained_ids)))
        await db.commit()


async def _heartbeat_loop(
    worker_id: str, started_at: datetime, poll_seconds: int, stop: asyncio.Event
) -> None:
    interval = max(5, min(poll_seconds, 30))
    while not stop.is_set():
        try:
            await _save_worker_heartbeat(worker_id, started_at, poll_seconds, "running")
        except Exception:  # noqa: BLE001
            log.exception("worker_heartbeat_write_failed", worker_id=worker_id)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def _prune_usage(_db: AsyncSession, now: datetime) -> int:
    await usage.prune(now)
    return 0


Job = tuple[str, str, Callable[[AsyncSession, datetime], Awaitable[int]]]

# Time-critical and quick: only the database, no outside services. Order matters: what
# creates notifications runs before delivery.
FAST_JOBS: list[Job] = [
    ("reminders_fired", "reminders", fire_due_reminders),
    ("health_reminders", "health", health_due),
    ("notifications_processed", "deliver", deliver_due_notifications),
]
# Everything else; some of it waits on Google, news feeds or the language model. What these
# create is sent by the fast loop's next run.
SLOW_JOBS: list[Job] = [
    ("calendar_tasks", "calendar", calendar_sync.sync_due),
    ("weather_alerts", "weather", check_due_places),
    ("climate_watch", "climate_watch", climate_watch_due),
    ("emails_synced", "gmail", sync_due),
    ("news_digests", "news_digest", digests_due),
    ("travel_alerts", "travel", check_trips),
    ("health_reports", "health_week", weekly_reports),
    ("rules_fired", "rules", rules_due),
    ("briefs_sent", "brief", briefs_due),
    ("documents_indexed", "document_index", index_due),
    ("approvals_unstuck", "approvals_stuck", approvals.fail_stuck),
    ("usage_pruned", "usage_prune", _prune_usage),
    ("conversations_pruned", "assistant_prune", assistant_engine.prune),
    ("old_data_pruned", "retention", retention.prune),
]


async def _run(jobs: list[Job]) -> dict[str, int]:
    return {key: await _job(name, fn) for key, name, fn in jobs}


async def fast_tick() -> dict[str, int]:
    return await _run(FAST_JOBS)


async def slow_tick() -> dict[str, int]:
    return await _run(SLOW_JOBS)


async def tick() -> dict[str, int]:
    """Everything once (slow jobs first, so what they create is delivered in the same run)."""
    slow = await slow_tick()
    return {**slow, **await fast_tick()}


async def _loop(name: str, run: Callable[[], Awaitable[dict[str, int]]], every: float,
                stop: asyncio.Event, worker_id: str) -> None:
    while not stop.is_set():
        # Settings an admin changed in the app (check intervals, retention, …).
        await runtime_settings.reload_if_stale(SessionLocal)
        try:
            counts = await run()
            if any(counts.values()):
                log.info("worker_tick", worker_id=worker_id, loop=name, **counts)
        except Exception:  # noqa: BLE001 - _job already isolates jobs; keep the loop alive
            log.exception("worker_loop_failed", loop=name)
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except TimeoutError:
            pass




async def main() -> None:
    configure_logging()
    usage.session_factory = SessionLocal
    get_settings().require_safe()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows: Ctrl+C raises KeyboardInterrupt instead
            pass
    poll = get_settings().worker_poll_seconds
    fast = min(poll, get_settings().worker_fast_poll_seconds)
    worker_id = f"worker-{uuid.uuid4().hex[:12]}"
    worker_started_at = utcnow()
    log.info("worker_started", worker_id=worker_id, poll_seconds=poll, fast_poll_seconds=fast)
    heartbeat_task = asyncio.create_task(
        _heartbeat_loop(worker_id, worker_started_at, poll, stop))
    try:
        await asyncio.gather(
            _loop("fast", fast_tick, fast, stop, worker_id),
            _loop("slow", slow_tick, poll, stop, worker_id),
        )
    finally:
        stop.set()
        await heartbeat_task
        await usage.flush()  # the last few calls' usage
        try:
            await _save_worker_heartbeat(worker_id, worker_started_at, poll, "stopped")
        except Exception:  # noqa: BLE001
            log.exception("worker_heartbeat_write_failed", worker_id=worker_id)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
