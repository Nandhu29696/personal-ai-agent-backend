"""Worker jobs that must not lose, duplicate or block work when one piece fails."""

from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app import worker
from app.assistant import brief as brief_service
from app.assistant import rules
from app.integrations import calendar_sync, google, open_meteo
from app.models import (
    ActionExecution,
    Approval,
    DailyBrief,
    Notification,
    StandingRule,
    Task,
    User,
)
from app.services import approvals

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


async def _user(db, email: str = "sam@example.com") -> User:  # noqa: ANN001
    user = User(email=email)
    db.add(user)
    await db.commit()
    return user


# ---------- notification delivery ----------

async def test_one_failing_notification_doesnt_hold_back_the_rest(db_session_factory,
                                                                  monkeypatch) -> None:
    async with db_session_factory() as db:
        user = await _user(db)
        for title in ("first", "second"):
            db.add(Notification(owner_user_id=user.id, source_agent="task", title=title,
                                body="", channels=["push"], status="pending",
                                deliver_after=NOW - timedelta(minutes=1)))
        await db.commit()

    async def fake_deliver(db, n, now):  # noqa: ANN001, ANN202
        if n.title == "first":
            raise RuntimeError("database hiccup")
        n.status, n.sent_at = "sent", now

    monkeypatch.setattr(worker, "deliver", fake_deliver)
    async with db_session_factory() as db:
        assert await worker.deliver_due_notifications(db, NOW) == 2
    async with db_session_factory() as db:
        rows = {n.title: n for n in (await db.scalars(select(Notification))).all()}
    assert rows["second"].status == "sent"
    # The failed one waits out its lease, then is tried again; it isn't lost or re-sent at once.
    assert rows["first"].status == "pending"
    assert rows["first"].deliver_after == NOW + worker.DELIVERY_LEASE


# ---------- approvals ----------

async def test_an_interrupted_approval_is_marked_failed(db_session_factory) -> None:
    async with db_session_factory() as db:
        user = await _user(db)
        stuck = Approval(owner_user_id=user.id, agent="tasks", action_type="task.create",
                         payload={}, payload_hash="h", summary="Add a task", level="L2",
                         status="executing", decided_at=NOW - timedelta(hours=1),
                         expires_at=NOW + timedelta(days=1))
        fresh = Approval(owner_user_id=user.id, agent="tasks", action_type="task.create",
                         payload={}, payload_hash="h2", summary="Add another", level="L2",
                         status="executing", decided_at=NOW - timedelta(minutes=1),
                         expires_at=NOW + timedelta(days=1))
        db.add_all([stuck, fresh])
        await db.commit()
        stuck_id, fresh_id = stuck.id, fresh.id
    async with db_session_factory() as db:
        assert await approvals.fail_stuck(db, NOW) == 1
    async with db_session_factory() as db:
        assert (await db.get(Approval, stuck_id)).status == "failed"
        assert (await db.get(Approval, fresh_id)).status == "executing"  # may still be running
        [execution] = (await db.scalars(select(ActionExecution))).all()
        assert execution.approval_id == stuck_id and execution.status == "failed"


# ---------- calendar ----------

def test_a_cut_off_event_list_says_so(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        n = int(request.url.params.get("pageToken") or 0)
        return httpx.Response(200, json={"nextPageToken": str(n + 1), "items": [
            {"id": f"e{n}", "summary": "Stand-up", "status": "confirmed",
             "start": {"dateTime": "2026-12-08T09:00:00Z"},
             "end": {"dateTime": "2026-12-08T09:15:00Z"}}]})

    monkeypatch.setattr(google, "transport", httpx.MockTransport(handler))
    import asyncio
    events = asyncio.run(google.list_events("t", NOW, NOW + timedelta(days=30), max_pages=3))
    assert len(events) == 3 and events.truncated


async def test_sync_keeps_tasks_past_a_cut_off_list(db_session_factory, monkeypatch) -> None:
    async with db_session_factory() as db:
        user = await _user(db)
        early = NOW + timedelta(days=2)
        late = NOW + timedelta(days=20)
        for ext, due in (("gone-early", early - timedelta(hours=1)), ("past-cutoff", late)):
            db.add(Task(owner_user_id=user.id, title=ext, due_at=due, priority="normal",
                        status="open", source_agent="calendar",
                        external_source=calendar_sync.SOURCE, external_id=ext))
        await db.commit()
        user_id = user.id

    sent = google.EventList([google.CalendarEvent(
        id="kept", title="Dentist", start=early.isoformat(),
        end=(early + timedelta(hours=1)).isoformat(), all_day=False, location=None)])
    sent.truncated = True
    conn = SimpleNamespace(sync_to_tasks=True, synced_at=None, sync_retry_at=None)

    async def fake_connection(db, uid, service):  # noqa: ANN001, ANN202
        return conn

    async def fake_events(db, uid, start, end):  # noqa: ANN001, ANN202
        return "connected", sent

    monkeypatch.setattr(calendar_sync, "get_connection", fake_connection)
    monkeypatch.setattr(calendar_sync, "todays_events", fake_events)
    async with db_session_factory() as db:
        await calendar_sync.sync_user(db, user_id, NOW)
    async with db_session_factory() as db:
        titles = set((await db.scalars(select(Task.external_id))).all())
    # Before the last event Google sent: really gone. After it: just not fetched, so kept.
    assert titles == {"kept", "past-cutoff"}


async def test_a_cut_off_list_ending_in_an_all_day_event_keeps_that_days_meetings(
        db_session_factory, monkeypatch) -> None:
    day = (NOW + timedelta(days=3)).date()
    afternoon = datetime.combine(day, time(15, 0), tzinfo=UTC)
    async with db_session_factory() as db:
        user = await _user(db)
        db.add(Task(owner_user_id=user.id, title="Review", due_at=afternoon, priority="normal",
                    status="open", source_agent="calendar",
                    external_source=calendar_sync.SOURCE, external_id="afternoon"))
        await db.commit()
        user_id = user.id

    # Google lists by start: the all-day event (midnight) came last, the 15:00 meeting
    # after it wasn't fetched.
    sent = google.EventList([google.CalendarEvent(
        id="holiday", title="Holiday", start=day.isoformat(), end=None, all_day=True,
        location=None)])
    sent.truncated = True
    conn = SimpleNamespace(sync_to_tasks=True, synced_at=None, sync_retry_at=None)

    async def fake_connection(db, uid, service):  # noqa: ANN001, ANN202
        return conn

    async def fake_events(db, uid, start, end):  # noqa: ANN001, ANN202
        return "connected", sent

    monkeypatch.setattr(calendar_sync, "get_connection", fake_connection)
    monkeypatch.setattr(calendar_sync, "todays_events", fake_events)
    async with db_session_factory() as db:
        await calendar_sync.sync_user(db, user_id, NOW)
    async with db_session_factory() as db:
        kept = set((await db.scalars(select(Task.external_id))).all())
    assert kept == {"holiday", "afternoon"}


# ---------- morning brief ----------

async def test_a_brief_that_fails_part_way_is_tried_again(db_session_factory,
                                                         monkeypatch) -> None:
    at = datetime.combine(NOW.date(), time(7, 30), tzinfo=UTC)
    async with db_session_factory() as db:
        await _user(db)
    calls = []

    async def flaky_send(db, user_id, now):  # noqa: ANN001, ANN202
        calls.append(now)
        await db.commit()  # what a Google token refresh does mid-build
        if len(calls) == 1:
            raise RuntimeError("weather service down")
        row = await db.scalar(select(DailyBrief).where(DailyBrief.user_id == user_id))
        row.headline = "Good morning"

    monkeypatch.setattr(brief_service, "send", flaky_send)
    async with db_session_factory() as db:
        assert await brief_service.briefs_due(db, at) == 0
    async with db_session_factory() as db:
        assert await brief_service.briefs_due(db, at + timedelta(minutes=1)) == 1
    async with db_session_factory() as db:
        [row] = (await db.scalars(select(DailyBrief))).all()
        assert row.headline == "Good morning"


# ---------- standing rules ----------

async def test_one_broken_rule_doesnt_stop_the_others(db_session_factory, monkeypatch) -> None:
    at = datetime.combine(NOW.date(), time(17, 5), tzinfo=UTC)
    async with db_session_factory() as db:
        user = await _user(db)
        for message in ("Broken", "Plan the weekend"):
            db.add(StandingRule(owner_user_id=user.id, kind="reminder", label=message,
                                enabled=True, state={}, params=rules.validate("reminder", {
                                    "days": [at.weekday()], "time": "17:00",
                                    "message": message})))
        await db.commit()
    real_notify = rules.notify

    async def picky_notify(db, user_id, agent, title, *args, **kw):  # noqa: ANN001, ANN002, ANN003, ANN202
        if title == "Broken":
            raise RuntimeError("unexpected")
        return await real_notify(db, user_id, agent, title, *args, **kw)

    monkeypatch.setattr(rules, "notify", picky_notify)
    async with db_session_factory() as db:
        assert await rules.rules_due(db, at) == 1
    async with db_session_factory() as db:
        [n] = (await db.scalars(select(Notification))).all()
        assert n.title == "Plan the weekend"
        broken = await db.scalar(select(StandingRule).where(StandingRule.label == "Broken"))
        assert broken.last_fired_key is None  # undone, so it can fire on a later tick


async def test_rules_run_a_page_at_a_time_and_none_is_left_out(db_session_factory,
                                                                monkeypatch) -> None:
    at = datetime.combine(NOW.date(), time(17, 5), tzinfo=UTC)
    async with db_session_factory() as db:
        user = await _user(db)
        for message in ("One", "Two", "Three"):
            db.add(StandingRule(owner_user_id=user.id, kind="reminder", label=message,
                                enabled=True, state={}, params=rules.validate("reminder", {
                                    "days": [at.weekday()], "time": "17:00",
                                    "message": message})))
        await db.commit()
    monkeypatch.setattr(rules, "RULE_PAGE", 2)
    async with db_session_factory() as db:
        assert await rules.rules_due(db, at) == 3
    async with db_session_factory() as db:
        assert {n.title for n in (await db.scalars(select(Notification))).all()} == {
            "One", "Two", "Three"}


async def test_a_failed_forecast_is_checked_again(db_session_factory, monkeypatch) -> None:
    at = datetime.combine(NOW.date(), time(19, 5), tzinfo=UTC)
    async with db_session_factory() as db:
        user = await _user(db)
        place = SimpleNamespace(latitude=53.8, longitude=-1.5, label="Leeds")
        rule = StandingRule(owner_user_id=user.id, kind="weather", label="rain", enabled=True,
                            state={}, params=rules.validate("weather", {
                                "days": [(at.weekday() + 1) % 7], "notify_time": "19:00",
                                "condition": "rain", "place_id": str(user.id)}))
        db.add(rule)
        await db.commit()
        rule_id = rule.id

    async def get_place(db, uid, pid):  # noqa: ANN001, ANN202
        return place

    async def down(lat, lon):  # noqa: ANN001, ANN202
        raise open_meteo.WeatherError("timeout")

    monkeypatch.setattr(rules.weather_service, "get_place", get_place)
    monkeypatch.setattr(rules.open_meteo, "forecast", down)
    async with db_session_factory() as db:
        assert await rules.rules_due(db, at) == 0
    async with db_session_factory() as db:
        saved = await db.get(StandingRule, rule_id)
        assert saved.last_fired_key is None  # not marked as checked
        assert "weather_retry_at" in saved.state
    # A tick a moment later doesn't hammer the forecast service.
    async with db_session_factory() as db:
        assert await rules.rules_due(db, at + timedelta(seconds=15)) == 0


# ---------- worker time limit ----------

async def test_a_stuck_job_is_stopped_and_the_rest_carry_on(db_session_factory,
                                                           monkeypatch) -> None:
    import asyncio
    monkeypatch.setattr(worker, "SessionLocal", db_session_factory)
    monkeypatch.setattr(worker, "JOB_TIME_LIMIT", 0.2)

    async def hangs(_db, _now) -> int:  # noqa: ANN001
        await asyncio.sleep(30)
        return 1

    async def quick(_db, _now) -> int:  # noqa: ANN001
        return 3

    assert await asyncio.wait_for(worker._job("test_hangs", hangs), 5) == 0
    assert await worker._job("test_quick", quick) == 3


async def test_reminders_and_delivery_keep_running_while_a_slow_job_works(
        db_session_factory, monkeypatch) -> None:
    """The slow loop (Gmail, news, weather) never holds up the fast one (reminders, sending)."""
    import asyncio
    monkeypatch.setattr(worker, "SessionLocal", db_session_factory)
    release = asyncio.Event()
    fast_runs: list[int] = []

    async def slow_gmail(_db, _now) -> int:  # noqa: ANN001
        await release.wait()  # a sync that takes a long time
        return 1

    async def send(_db, _now) -> int:  # noqa: ANN001
        fast_runs.append(1)
        return 0

    monkeypatch.setattr(worker, "SLOW_JOBS", [("emails_synced", "test_slow", slow_gmail)])
    monkeypatch.setattr(worker, "FAST_JOBS", [("notifications_processed", "test_fast", send)])
    stop = asyncio.Event()
    loops = asyncio.gather(
        worker._loop("fast", worker.fast_tick, 0.05, stop, "test"),
        worker._loop("slow", worker.slow_tick, 0.05, stop, "test"),
    )
    for _ in range(200):
        if len(fast_runs) >= 3:
            break
        await asyncio.sleep(0.05)
    assert len(fast_runs) >= 3 and not release.is_set()  # sent three times, Gmail still busy
    stop.set()
    release.set()
    await asyncio.wait_for(loops, 10)


def test_time_critical_jobs_are_in_the_fast_loop() -> None:
    fast = {name for _, name, _ in worker.FAST_JOBS}
    slow = {name for _, name, _ in worker.SLOW_JOBS}
    assert fast == {"reminders", "health", "deliver"}
    assert not fast & slow and {"gmail", "news_digest", "weather", "brief"} <= slow


# ---------- health ----------

async def test_appointments_waiting_for_their_hour_dont_crowd_out_due_ones(
        db_session_factory, monkeypatch) -> None:
    from app.health import service as health
    from app.health.secure import seal
    from app.models import Appointment
    monkeypatch.setattr(health, "BATCH", 2)
    async with db_session_factory() as db:
        user = await _user(db)
        # Evening notes already sent; their hour isn't near yet: nothing to do this tick.
        for i in range(3):
            db.add(Appointment(owner_user_id=user.id, title_enc=seal(f"Later {i}", user.id),
                               starts_at=NOW + timedelta(hours=5 + i), day_before_sent=True))
        db.add(Appointment(owner_user_id=user.id, title_enc=seal("Dentist", user.id),
                           starts_at=NOW + timedelta(minutes=40), day_before_sent=True))
        await db.commit()
    async with db_session_factory() as db:
        assert await health._appointment_reminders(db, NOW) == 1
        await db.commit()
    async with db_session_factory() as db:
        [n] = (await db.scalars(select(Notification))).all()
    assert n.title == "Health appointment in 1 hour"  # private unless details are turned on


async def test_every_medicine_is_planned_past_one_page(db_session_factory,
                                                       monkeypatch) -> None:
    from app.health import service as health
    from app.health.secure import seal
    from app.models import Medication, MedicationDose
    monkeypatch.setattr(health, "PLAN_PAGE", 2)
    async with db_session_factory() as db:
        user = await _user(db)
        for i in range(5):
            db.add(Medication(owner_user_id=user.id, name_enc=seal(f"Med {i}", user.id),
                              times=["20:00"], start_date=NOW.date(),
                              created_at=NOW - timedelta(days=1)))
        await db.commit()
    async with db_session_factory() as db:
        await health._plan(db, NOW)
        await db.commit()
    async with db_session_factory() as db:
        planned = set((await db.scalars(select(MedicationDose.medication_id))).all())
    assert len(planned) == 5


@pytest.fixture(autouse=True)
def _no_digest_backoff():
    from app.news import service as news
    news._nothing_until.clear()
    yield
    news._nothing_until.clear()


# ---------- reminders ----------

async def test_a_long_reminder_title_is_shortened_and_others_still_fire(db_session_factory,
                                                                         monkeypatch) -> None:
    from app.models import Reminder
    async with db_session_factory() as db:
        user = await _user(db)
        for title, minutes in (("x" * 300, 3), ("Bins", 2), ("Call Sam", 1)):
            db.add(Reminder(owner_user_id=user.id, title=title,
                            remind_at=NOW - timedelta(minutes=minutes)))
        await db.commit()

    real = worker.notify_for_reminder

    async def picky(db, reminder, now):  # noqa: ANN001, ANN202
        if reminder.title == "Bins":
            raise RuntimeError("unexpected")
        return await real(db, reminder, now)

    monkeypatch.setattr(worker, "notify_for_reminder", picky)
    async with db_session_factory() as db:
        assert await worker.fire_due_reminders(db, NOW) == 2
    async with db_session_factory() as db:
        status = {r.title[:8]: r.status for r in (await db.scalars(select(Reminder))).all()}
        titles = [n.title for n in (await db.scalars(select(Notification))).all()]
    assert status == {"x" * 8: "sent", "Bins": "failed", "Call Sam": "sent"}
    assert len(titles) == 2 and all(len(t) <= 300 for t in titles)
    assert any(t.endswith("…") for t in titles)
