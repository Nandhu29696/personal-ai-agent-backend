"""Phase 1: tasks, approvals, reminders and the Notification Agent (needs the test database)."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from app.agents.base import AutonomyLevel, ProposedAction
from app.models import Approval, Notification, NotificationPreference, Reminder, User
from app.notifications import channels as channel_registry
from app.notifications.channels import ChannelResult
from app.services import approvals as approval_service
from app.worker import deliver_due_notifications, fire_due_reminders


class FakeChannel:
    def __init__(self, ok: bool = True, retry: bool = False) -> None:
        self.ok, self.retry, self.sent = ok, retry, []

    async def send(self, db, user, n, devices) -> ChannelResult:  # noqa: ANN001
        self.sent.append(n.title)
        return ChannelResult(self.ok, "fake", self.retry)


@pytest.fixture
def fake_channels(monkeypatch) -> dict[str, FakeChannel]:
    fakes = {"push": FakeChannel(), "email": FakeChannel(), "whatsapp": FakeChannel(ok=False)}
    monkeypatch.setattr(channel_registry, "CHANNEL_IMPLS", fakes)
    return fakes


async def _login(client: AsyncClient, email: str = "alex@example.com") -> dict:
    res = await client.post("/api/v1/auth/dev-login", json={"email": email})
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _iso(dt: datetime) -> str:
    return dt.isoformat()


async def _task(client: AsyncClient, h: dict, title: str = "Pay electricity bill",
                due: datetime | None = None) -> dict:
    due = due or datetime.now(UTC) + timedelta(hours=3)
    res = await client.post("/api/v1/tasks", headers=h, json={"title": title, "due_at": _iso(due)})
    assert res.status_code == 201, res.text
    return res.json()


async def _approved_reminder(client: AsyncClient, h: dict, remind_at: datetime) -> dict:
    task = await _task(client, h)
    approval = (await client.post(f"/api/v1/tasks/{task['id']}/remind", headers=h,
                                  json={"remind_at": _iso(remind_at)})).json()
    res = await client.post(f"/api/v1/approvals/{approval['id']}/approve", headers=h,
                            json={"payload_hash": approval["payload_hash"]})
    assert res.status_code == 200, res.text
    return res.json()


# ---------- tasks ----------

async def test_task_views_use_the_users_time_zone(client: AsyncClient) -> None:
    h = await _login(client)
    await client.patch("/api/v1/me", headers=h, json={"timezone": "Asia/Kolkata"})
    now = datetime.now(UTC)
    await _task(client, h, "Later today", now + timedelta(minutes=5))
    await _task(client, h, "Was due last week", now - timedelta(days=7))
    await _task(client, h, "Next week", now + timedelta(days=7))
    await client.post("/api/v1/tasks", headers=h, json={"title": "Someday"})

    titles = lambda res: [t["title"] for t in res.json()]  # noqa: E731
    assert "Was due last week" in titles(await client.get("/api/v1/tasks?view=overdue", headers=h))
    assert "Next week" in titles(await client.get("/api/v1/tasks?view=upcoming", headers=h))
    assert titles(await client.get("/api/v1/tasks?view=someday", headers=h)) == ["Someday"]
    summary = (await client.get("/api/v1/tasks/summary", headers=h)).json()
    assert summary["overdue"] == 1 and summary["someday"] == 1


async def test_unknown_time_zone_is_rejected(client: AsyncClient) -> None:
    h = await _login(client)
    res = await client.patch("/api/v1/me", headers=h, json={"timezone": "Mars/Olympus"})
    assert res.status_code == 422


async def test_users_cannot_touch_each_others_tasks(client: AsyncClient) -> None:
    alex = await _login(client, "alex@example.com")
    sam = await _login(client, "sam@example.com")
    task = await _task(client, alex)
    for call in (
        client.patch(f"/api/v1/tasks/{task['id']}", headers=sam, json={"done": True}),
        client.delete(f"/api/v1/tasks/{task['id']}", headers=sam),
        client.post(f"/api/v1/tasks/{task['id']}/remind", headers=sam, json={}),
    ):
        assert (await call).status_code == 404
    assert (await client.get("/api/v1/tasks?view=all", headers=sam)).json() == []


# ---------- approvals ----------

async def test_reminder_needs_approval_and_runs_once(client: AsyncClient) -> None:
    h = await _login(client)
    task = await _task(client, h)
    approval = (await client.post(f"/api/v1/tasks/{task['id']}/remind", headers=h,
                                  json={})).json()
    assert approval["level"] == "L2" and approval["status"] == "proposed"
    assert (await client.get("/api/v1/reminders", headers=h)).json() == []  # nothing yet

    url = f"/api/v1/approvals/{approval['id']}/approve"
    wrong = await client.post(url, headers=h, json={"payload_hash": "0" * 64})
    assert wrong.status_code == 409

    ok = await client.post(url, headers=h, json={"payload_hash": approval["payload_hash"]})
    assert ok.json()["approval"]["status"] == "executed"
    assert ok.json()["execution_status"] == "succeeded"
    assert len((await client.get("/api/v1/reminders", headers=h)).json()) == 1

    again = await client.post(url, headers=h, json={"payload_hash": approval["payload_hash"]})
    assert again.status_code == 409
    assert len((await client.get("/api/v1/reminders", headers=h)).json()) == 1


async def test_editing_voids_the_old_approval(client: AsyncClient) -> None:
    h = await _login(client)
    task = await _task(client, h)
    approval = (await client.post(f"/api/v1/tasks/{task['id']}/remind", headers=h,
                                  json={})).json()
    new_time = datetime.now(UTC) + timedelta(hours=2)
    edited = (await client.patch(f"/api/v1/approvals/{approval['id']}", headers=h,
                                 json={"payload": {"remind_at": _iso(new_time)}})).json()
    assert edited["version"] == 2 and edited["payload_hash"] != approval["payload_hash"]

    url = f"/api/v1/approvals/{approval['id']}/approve"
    stale = await client.post(url, headers=h, json={"payload_hash": approval["payload_hash"]})
    assert stale.status_code == 409
    fresh = await client.post(url, headers=h, json={"payload_hash": edited["payload_hash"]})
    assert fresh.status_code == 200


async def test_reject_and_expiry(client: AsyncClient, db_session_factory) -> None:
    h = await _login(client)
    task = await _task(client, h)
    a1 = (await client.post(f"/api/v1/tasks/{task['id']}/remind", headers=h, json={})).json()
    a2 = (await client.post(f"/api/v1/tasks/{task['id']}/remind", headers=h, json={})).json()

    rejected = await client.post(f"/api/v1/approvals/{a1['id']}/reject", headers=h)
    assert rejected.json()["approval"]["status"] == "rejected"

    async with db_session_factory() as db:
        await db.execute(update(Approval).where(Approval.id == uuid.UUID(a2["id"]))
                         .values(expires_at=datetime.now(UTC) - timedelta(minutes=1)))
        await db.commit()
    expired = await client.post(f"/api/v1/approvals/{a2['id']}/approve", headers=h,
                                json={"payload_hash": a2["payload_hash"]})
    assert expired.status_code == 409
    pending = (await client.get("/api/v1/approvals", headers=h)).json()
    assert pending == []
    assert (await client.get("/api/v1/reminders", headers=h)).json() == []


async def test_other_users_cannot_approve(client: AsyncClient) -> None:
    alex = await _login(client, "alex@example.com")
    sam = await _login(client, "sam@example.com")
    task = await _task(client, alex)
    a = (await client.post(f"/api/v1/tasks/{task['id']}/remind", headers=alex, json={})).json()
    res = await client.post(f"/api/v1/approvals/{a['id']}/approve", headers=sam,
                            json={"payload_hash": a["payload_hash"]})
    assert res.status_code == 404


async def test_policy_overrides_agent_and_blocks(db_session_factory, client: AsyncClient) -> None:
    await _login(client)
    async with db_session_factory() as db:
        user = await db.scalar(select(User))
        sneaky = ProposedAction(action_type="task.create", level=AutonomyLevel.L0_READ,
                                summary="Add task", payload={"title": "x"})
        approval = await approval_service.create_proposal(db, user.id, "task", sneaky)
        assert approval.level == "L2"  # agent asked for L0; policy says L2

        for action_type in ("money.transfer", "something.unknown"):
            bad = ProposedAction(action_type=action_type, level=AutonomyLevel.L3_COMMIT,
                                 summary="x", payload={})
            with pytest.raises(approval_service.ApprovalError):
                await approval_service.create_proposal(db, user.id, "task", bad)


# ---------- reminders -> notifications (exit criterion) ----------

async def test_due_reminder_is_sent_by_push_and_email(
    client: AsyncClient, db_session_factory, fake_channels
) -> None:
    h = await _login(client)
    async with db_session_factory() as db:  # make sure it's not quiet hours for this test
        user = await db.scalar(select(User))
        db.add(NotificationPreference(user_id=user.id, routing={}, quiet_hours_enabled=False))
        await db.commit()
    await _approved_reminder(client, h, datetime.now(UTC) - timedelta(seconds=5))

    now = datetime.now(UTC)
    async with db_session_factory() as db:
        assert await fire_due_reminders(db, now) == 1
    async with db_session_factory() as db:
        assert await fire_due_reminders(db, now) == 0  # exactly once
    async with db_session_factory() as db:
        assert await deliver_due_notifications(db, now) == 1

    assert fake_channels["push"].sent == ["Reminder: Pay electricity bill"]
    assert fake_channels["email"].sent == ["Reminder: Pay electricity bill"]
    history = (await client.get("/api/v1/notifications", headers=h)).json()
    assert history[0]["status"] == "sent" and history[0]["channels"] == ["push", "email"]
    async with db_session_factory() as db:
        assert (await db.scalar(select(Reminder))).status == "sent"


async def test_quiet_hours_hold_the_reminder(
    client: AsyncClient, db_session_factory, fake_channels
) -> None:
    h = await _login(client)
    # Quiet hours covering the whole day except one minute, so "now" is always inside.
    now = datetime.now(UTC)
    end = (now - timedelta(minutes=2)).time().replace(second=0, microsecond=0)
    start = (now - timedelta(minutes=1)).time().replace(second=0, microsecond=0)
    await client.put("/api/v1/notifications/preferences", headers=h,
                     json={"quiet_start": start.isoformat(), "quiet_end": end.isoformat()})
    await _approved_reminder(client, h, now - timedelta(seconds=5))

    async with db_session_factory() as db:
        await fire_due_reminders(db, now)
    async with db_session_factory() as db:
        assert await deliver_due_notifications(db, now) == 0
        n = await db.scalar(select(Notification))
        assert n.held_for_quiet_hours and n.deliver_after > now
    assert fake_channels["push"].sent == []


async def test_a_channel_turned_off_while_held_isnt_used(
    client: AsyncClient, db_session_factory, fake_channels
) -> None:
    h = await _login(client)
    now = datetime.now(UTC)
    end = (now - timedelta(minutes=2)).time().replace(second=0, microsecond=0)
    start = (now - timedelta(minutes=1)).time().replace(second=0, microsecond=0)
    await client.put("/api/v1/notifications/preferences", headers=h,
                     json={"quiet_start": start.isoformat(), "quiet_end": end.isoformat()})
    await _approved_reminder(client, h, now - timedelta(seconds=5))
    async with db_session_factory() as db:
        await fire_due_reminders(db, now)
        release = (await db.scalar(select(Notification))).deliver_after
    # Overnight, the user turns email alerts off.
    await client.put("/api/v1/notifications/preferences", headers=h, json={"email_enabled": False})
    async with db_session_factory() as db:
        await deliver_due_notifications(db, release + timedelta(minutes=1))
        n = await db.scalar(select(Notification))
        assert n.status == "sent" and n.channels == ["push"]
        assert n.results["email"]["detail"] == "turned off before it was sent"
    assert fake_channels["push"].sent == ["Reminder: Pay electricity bill"]
    assert fake_channels["email"].sent == []


async def test_failed_channel_retries_with_backoff(
    client: AsyncClient, db_session_factory, fake_channels
) -> None:
    fake_channels["email"] = FakeChannel(ok=False, retry=True)
    h = await _login(client)
    await client.put("/api/v1/notifications/preferences", headers=h,
                     json={"quiet_hours_enabled": False})
    await _approved_reminder(client, h, datetime.now(UTC) - timedelta(seconds=5))
    now = datetime.now(UTC)
    async with db_session_factory() as db:
        await fire_due_reminders(db, now)
    async with db_session_factory() as db:
        await deliver_due_notifications(db, now)
        n = await db.scalar(select(Notification))
        assert n.status == "pending" and n.attempts == 1 and n.deliver_after > now
        assert n.results["push"]["ok"] is True and n.results["email"]["ok"] is False

    fake_channels["email"].ok = True
    async with db_session_factory() as db:
        await deliver_due_notifications(db, now + timedelta(minutes=5))
        n = await db.scalar(select(Notification))
        assert n.status == "sent"
    assert len(fake_channels["push"].sent) == 1  # push wasn't sent twice


async def test_completing_a_task_cancels_its_reminder(client: AsyncClient) -> None:
    h = await _login(client)
    decision = await _approved_reminder(client, h, datetime.now(UTC) + timedelta(hours=1))
    task_id = (await client.get("/api/v1/reminders", headers=h)).json()[0]["task_id"]
    assert decision["result"]["reminder_id"]
    await client.patch(f"/api/v1/tasks/{task_id}", headers=h, json={"done": True})
    assert (await client.get("/api/v1/reminders", headers=h)).json() == []


async def test_undo_cancels_a_scheduled_reminder(client: AsyncClient) -> None:
    h = await _login(client)
    decision = await _approved_reminder(client, h, datetime.now(UTC) + timedelta(hours=1))
    rid = decision["result"]["reminder_id"]
    assert (await client.delete(f"/api/v1/reminders/{rid}", headers=h)).status_code == 204
    assert (await client.delete(f"/api/v1/reminders/{rid}", headers=h)).status_code == 404


# ---------- preferences, devices, test alert ----------

async def test_preferences_round_trip(client: AsyncClient) -> None:
    h = await _login(client)
    prefs = (await client.get("/api/v1/notifications/preferences", headers=h)).json()
    assert prefs["quiet_start"] == "22:00:00" and prefs["push_enabled"] is True
    updated = (await client.put("/api/v1/notifications/preferences", headers=h, json={
        "email_enabled": False, "quiet_start": "23:00", "routing": {"task": ["push"]},
    })).json()
    assert updated["email_enabled"] is False and updated["quiet_start"] == "23:00:00"
    assert updated["routing"] == {"task": ["push"]}
    bad = await client.put("/api/v1/notifications/preferences", headers=h,
                           json={"routing": {"task": ["sms"]}})
    assert bad.status_code == 422


async def test_device_token_moves_to_latest_user(client: AsyncClient, db_session_factory) -> None:
    token = {"expo_push_token": "ExponentPushToken[abc123]", "platform": "android"}
    alex = await _login(client, "alex@example.com")
    sam = await _login(client, "sam@example.com")
    assert (await client.post("/api/v1/devices", headers=alex, json=token)).status_code == 204
    assert (await client.post("/api/v1/devices", headers=sam, json=token)).status_code == 204
    bad = await client.post("/api/v1/devices", headers=sam,
                            json={"expo_push_token": "not-a-token", "platform": "android"})
    assert bad.status_code == 422


async def test_send_test_alert(client: AsyncClient, fake_channels) -> None:
    h = await _login(client)
    res = (await client.post("/api/v1/notifications/test", headers=h)).json()
    assert res["status"] == "sent"
    assert fake_channels["email"].sent == ["Test alert from Personal AI Agent"]


async def test_task_agent_answers_through_supervisor(client: AsyncClient) -> None:
    h = await _login(client)
    await _task(client, h, "Send Q1 slides", datetime.now(UTC) + timedelta(minutes=10))
    res = (await client.post("/api/v1/agents/ask", headers=h,
                             json={"text": "what tasks do I have today?"})).json()
    task_result = res["results"][0]
    assert task_result["agent"] == "task" and task_result["status"] == "ok"
    assert "Send Q1 slides" in task_result["summary"]



async def test_an_action_that_commits_midway_still_runs_once(client: AsyncClient,
                                                             monkeypatch) -> None:
    """An action may commit part-way (a Google token refresh does). A second approve arriving
    then must see the approval is taken, not run the action again."""
    from app.services import approvals  # noqa: PLC0415
    h = await _login(client)
    task = await _task(client, h)
    approval = (await client.post(f"/api/v1/tasks/{task['id']}/remind", headers=h,
                                  json={})).json()
    url = f"/api/v1/approvals/{approval['id']}/approve"
    body = {"payload_hash": approval["payload_hash"]}
    real = approvals.EXECUTORS["reminder.create"]
    seen: list[int] = []

    async def commits_then_retried(db, user_id, approval_id, payload):  # type: ignore[no-untyped-def]
        await db.commit()  # like a token refresh
        if not seen:
            seen.append(1)
            # The double tap lands while the first is still running.
            seen.append((await client.post(url, headers=h, json=body)).status_code)
        return await real(db, user_id, approval_id, payload)

    monkeypatch.setitem(approvals.EXECUTORS, "reminder.create", commits_then_retried)
    ok = await client.post(url, headers=h, json=body)
    assert ok.status_code == 200 and ok.json()["approval"]["status"] == "executed"
    assert seen == [1, 409]
    assert len((await client.get("/api/v1/reminders", headers=h)).json()) == 1


async def test_an_action_that_crashes_is_marked_failed(client: AsyncClient,
                                                       monkeypatch) -> None:
    from app.services import approvals  # noqa: PLC0415
    h = await _login(client)
    task = await _task(client, h)
    approval = (await client.post(f"/api/v1/tasks/{task['id']}/remind", headers=h,
                                  json={})).json()

    async def crashes(*_a):  # type: ignore[no-untyped-def]
        raise RuntimeError("boom")

    monkeypatch.setitem(approvals.EXECUTORS, "reminder.create", crashes)
    res = await client.post(f"/api/v1/approvals/{approval['id']}/approve", headers=h,
                            json={"payload_hash": approval["payload_hash"]})
    assert res.status_code == 200 and res.json()["approval"]["status"] == "failed"
    assert res.json()["execution_status"] == "failed"
    assert (await client.get("/api/v1/reminders", headers=h)).json() == []


async def test_null_for_a_required_field_is_a_clear_error(client: AsyncClient) -> None:
    h = await _login(client)
    task = await _task(client, h)
    res = await client.patch(f"/api/v1/tasks/{task['id']}", headers=h, json={"title": None})
    assert res.status_code == 422 and "title" in res.text
    cleared = await client.patch(f"/api/v1/tasks/{task['id']}", headers=h, json={"due_at": None})
    assert cleared.status_code == 200  # a due date can be cleared
    prefs = await client.put("/api/v1/notifications/preferences", headers=h,
                             json={"push_enabled": None})
    assert prefs.status_code == 422
