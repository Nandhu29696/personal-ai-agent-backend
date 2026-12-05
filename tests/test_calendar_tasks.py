"""Google Calendar events copied into tasks, and the calendar view."""

from datetime import timedelta

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.integrations import calendar_sync, google
from app.models import Task
from app.models.base import utcnow
from tests.test_calendar import FakeGoogle, _connect, _login


class Calendar(FakeGoogle):
    """A calendar whose events are set by the test, relative to now."""

    def __init__(self) -> None:
        super().__init__()
        now = utcnow().replace(microsecond=0)
        self.items = [
            self.timed("m1", "Team meeting", now + timedelta(hours=3), 60, "Room 4"),
            self.timed("m2", "Dentist", now + timedelta(days=2), 30),
            self.timed("m3", "Yesterday's call", now - timedelta(hours=5), 30),
            {"id": "a1", "summary": "Holiday",
             "start": {"date": (now + timedelta(days=5)).date().isoformat()},
             "end": {"date": (now + timedelta(days=6)).date().isoformat()}},
        ]

    @staticmethod
    def timed(id_: str, title: str, at, minutes: int, where: str | None = None) -> dict:  # type: ignore[no-untyped-def]
        item = {"id": id_, "summary": title, "status": "confirmed",
                "start": {"dateTime": at.isoformat()},
                "end": {"dateTime": (at + timedelta(minutes=minutes)).isoformat()}}
        if where:
            item["location"] = where
        return item

    def handler(self, request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(google.CALENDAR_EVENTS_URL):
            return httpx.Response(200, json={"items": self.items})
        return super().handler(request)


@pytest.fixture
def cal(monkeypatch) -> Calendar:
    fake = Calendar()
    monkeypatch.setattr(google, "transport", httpx.MockTransport(fake.handler))
    return fake


async def _tasks(db_session_factory) -> dict[str, Task]:
    async with db_session_factory() as db:
        rows = (await db.scalars(select(Task).where(
            Task.external_source == calendar_sync.SOURCE))).all()
    return {t.external_id: t for t in rows}


async def test_events_become_tasks_and_follow_changes(
        client: AsyncClient, cal: Calendar, db_session_factory) -> None:
    h = await _login(client)
    await _connect(client, h)
    res = await client.post("/api/v1/calendar/sync", headers=h)
    assert res.status_code == 200, res.text

    tasks = await _tasks(db_session_factory)
    assert set(tasks) == {"m1", "m2", "m3", "a1"}
    assert tasks["m1"].title == "Team meeting" and tasks["m1"].location == "Room 4"
    assert tasks["m1"].status == "open" and tasks["m1"].ends_at is not None
    assert tasks["m3"].status == "done"  # already over
    assert tasks["a1"].notes == "All day" and tasks["a1"].ends_at is None

    # The task list shows them, marked as coming from the calendar.
    listed = (await client.get("/api/v1/tasks?view=upcoming", headers=h)).json()
    assert {t["title"] for t in listed} >= {"Dentist", "Holiday"}
    assert all(t["external_source"] == "google_calendar" for t in listed
               if t["title"] in {"Dentist", "Holiday"})

    # Syncing again changes nothing: one task per event.
    await client.post("/api/v1/calendar/sync", headers=h)
    assert len(await _tasks(db_session_factory)) == 4

    # A renamed event updates its task; a cancelled one removes its open task.
    cal.items[0]["summary"] = "Team meeting (moved)"
    cal.items = [i for i in cal.items if i["id"] != "m2"]
    await client.post("/api/v1/calendar/sync", headers=h)
    tasks = await _tasks(db_session_factory)
    assert tasks["m1"].title == "Team meeting (moved)"
    assert "m2" not in tasks


async def test_turning_off_and_disconnecting_remove_open_copies(
        client: AsyncClient, cal: Calendar, db_session_factory) -> None:
    h = await _login(client)
    await _connect(client, h)
    await client.post("/api/v1/calendar/sync", headers=h)

    res = await client.put("/api/v1/calendar/settings", headers=h, json={"sync_to_tasks": False})
    assert res.status_code == 200 and res.json()["sync_to_tasks"] is False
    assert set(await _tasks(db_session_factory)) == {"m3"}  # only the finished one stays
    await client.post("/api/v1/calendar/sync", headers=h)
    assert set(await _tasks(db_session_factory)) == {"m3"}  # off means off

    await client.put("/api/v1/calendar/settings", headers=h, json={"sync_to_tasks": True})
    assert len(await _tasks(db_session_factory)) == 4

    await client.post("/api/v1/integrations/google/calendar/disconnect", headers=h)
    assert set(await _tasks(db_session_factory)) == {"m3"}


async def test_calendar_view_lists_events_and_own_tasks(
        client: AsyncClient, cal: Calendar) -> None:
    h = await _login(client)
    await _connect(client, h)
    due = (utcnow() + timedelta(days=1)).isoformat()
    await client.post("/api/v1/tasks", headers=h, json={"title": "Pay rent", "due_at": due})
    await client.post("/api/v1/calendar/sync", headers=h)

    now = utcnow()
    res = await client.get("/api/v1/calendar", headers=h, params={
        "start": (now - timedelta(days=2)).isoformat(),
        "end": (now + timedelta(days=28)).isoformat()})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "connected" and body["sync_to_tasks"] is True
    assert {e["title"] for e in body["events"]} == {
        "Team meeting", "Dentist", "Yesterday's call", "Holiday"}
    # Your own tasks come too; calendar copies don't (they are the events).
    assert [t["title"] for t in body["tasks"]] == ["Pay rent"]

    too_long = await client.get("/api/v1/calendar", headers=h, params={
        "start": now.isoformat(), "end": (now + timedelta(days=90)).isoformat()})
    assert too_long.status_code == 422


async def test_worker_job_syncs_connected_calendars(
        client: AsyncClient, cal: Calendar, db_session_factory) -> None:
    h = await _login(client)
    await _connect(client, h)
    async with db_session_factory() as db:
        assert await calendar_sync.sync_due(db, utcnow()) == 5  # 4 new + 1 marked done
        assert await calendar_sync.sync_due(db, utcnow()) == 0  # synced just now
    assert len(await _tasks(db_session_factory)) == 4


async def test_a_failed_calendar_sync_still_shows_tasks(client: AsyncClient, monkeypatch) -> None:
    """The sync rolls back on failure, which expires the signed-in user loaded in the same
    session; the task list and agenda must still load."""
    h = await _login(client)
    await client.post("/api/v1/tasks", headers=h, json={"title": "Buy milk"})

    async def broken(db, user_id):  # type: ignore[no-untyped-def]
        raise RuntimeError("Google exploded")

    monkeypatch.setattr(calendar_sync, "sync_if_stale", broken)
    tasks = await client.get("/api/v1/tasks?view=all", headers=h)
    assert tasks.status_code == 200, tasks.text
    assert [t["title"] for t in tasks.json()] == ["Buy milk"]
    agenda = await client.get("/api/v1/agenda", headers=h)
    assert agenda.status_code == 200, agenda.text


async def test_a_failing_calendar_waits_before_it_is_tried_again(
        client: AsyncClient, cal: Calendar, db_session_factory, monkeypatch) -> None:
    from app.models import Connection  # noqa: PLC0415
    h = await _login(client)
    await _connect(client, h)
    calls: list[int] = []
    real = cal.handler

    def down(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(google.CALENDAR_EVENTS_URL):
            calls.append(1)
            return httpx.Response(503)
        return real(request)

    monkeypatch.setattr(google, "transport", httpx.MockTransport(down))
    now = utcnow()
    async with db_session_factory() as db:
        assert await calendar_sync.sync_due(db, now) == 0
        assert await calendar_sync.sync_due(db, now + timedelta(minutes=1)) == 0
    assert len(calls) == 1  # not retried on the next tick
    async with db_session_factory() as db:
        conn = await db.scalar(select(Connection).where(Connection.service == "calendar"))
        assert conn.synced_at is None and conn.sync_retry_at is not None  # last good stays
    # Back up: after the wait it syncs and clears the backoff.
    monkeypatch.setattr(google, "transport", httpx.MockTransport(real))
    async with db_session_factory() as db:
        assert await calendar_sync.sync_due(db, now + timedelta(minutes=31)) > 0
        conn = await db.scalar(select(Connection).where(Connection.service == "calendar"))
        assert conn.sync_retry_at is None
