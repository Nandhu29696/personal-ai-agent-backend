"""WhatsApp channel and opt-in. The Meta Graph API is replaced by an httpx MockTransport."""

import json
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import get_settings
from app.models import Notification, NotificationPreference
from app.notifications import whatsapp
from app.worker import deliver_due_notifications, fire_due_reminders


class FakeGraph:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "nope"}})
        self.sent.append(body)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.{len(self.sent)}"}]})

    def last_text(self) -> str:
        return self.sent[-1]["template"]["components"][0]["parameters"][0]["text"]


@pytest.fixture
def graph(monkeypatch) -> FakeGraph:
    fake = FakeGraph()
    s = get_settings()
    monkeypatch.setattr(s, "whatsapp_phone_number_id", "123456")
    monkeypatch.setattr(s, "whatsapp_access_token", "test-token")
    monkeypatch.setattr(whatsapp, "transport", httpx.MockTransport(fake.handler))
    return fake


async def _login(client: AsyncClient) -> dict:
    res = await client.post("/api/v1/auth/dev-login", json={"email": "alex@example.com"})
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


async def _verify(client: AsyncClient, h: dict, graph: FakeGraph) -> dict:
    res = await client.post("/api/v1/notifications/whatsapp/start", headers=h,
                            json={"phone": "+44 7700 900123"})
    assert res.status_code == 202 and res.json()["sent_to"] == "+44 •••• 0123"
    code = graph.last_text()
    assert re.fullmatch(r"\d{6}", code)
    assert graph.sent[-1]["template"]["name"] == "personal_ai_agent_code"
    ok = await client.post("/api/v1/notifications/whatsapp/verify", headers=h,
                           json={"code": code})
    assert ok.status_code == 200
    return ok.json()


def test_template_text_has_no_newlines() -> None:
    cleaned = whatsapp.template_text("Title\n\n• one\n  • two    three")
    assert cleaned == "Title · • one · • two three"


def test_phone_validation() -> None:
    assert whatsapp.normalise("+44 (7700) 900-123") == "+447700900123"
    with pytest.raises(ValueError):
        whatsapp.normalise("07700 900123")


async def test_not_configured(client: AsyncClient) -> None:
    h = await _login(client)
    res = await client.post("/api/v1/notifications/whatsapp/start", headers=h,
                            json={"phone": "+447700900123"})
    assert res.status_code == 503
    prefs = (await client.get("/api/v1/notifications/preferences", headers=h)).json()
    assert prefs["whatsapp_available"] is False


async def test_opt_in_flow(client: AsyncClient, graph: FakeGraph) -> None:
    h = await _login(client)
    blocked = await client.put("/api/v1/notifications/preferences", headers=h,
                               json={"whatsapp_enabled": True})
    assert blocked.status_code == 409  # can't switch on before verifying

    prefs = await _verify(client, h, graph)
    assert prefs["whatsapp_verified"] and prefs["whatsapp_enabled"]
    assert prefs["whatsapp_number"] == "+44 •••• 0123"

    stopped = (await client.delete("/api/v1/notifications/whatsapp", headers=h)).json()
    assert not stopped["whatsapp_verified"] and stopped["whatsapp_number"] is None


async def test_wrong_codes_then_lockout(client: AsyncClient, graph: FakeGraph) -> None:
    h = await _login(client)
    await client.post("/api/v1/notifications/whatsapp/start", headers=h,
                      json={"phone": "+447700900123"})
    real = graph.last_text()
    wrong = "000000" if real != "000000" else "111111"
    for _ in range(5):
        res = await client.post("/api/v1/notifications/whatsapp/verify", headers=h,
                                json={"code": wrong})
        assert res.status_code == 400
    locked = await client.post("/api/v1/notifications/whatsapp/verify", headers=h,
                               json={"code": real})
    assert locked.status_code == 410
    again = await client.post("/api/v1/notifications/whatsapp/start", headers=h,
                              json={"phone": "+447700900123"})
    assert again.status_code == 429  # cooldown between codes


async def test_reminder_delivered_on_whatsapp(
    client: AsyncClient, graph: FakeGraph, db_session_factory
) -> None:
    h = await _login(client)
    await _verify(client, h, graph)
    await client.put("/api/v1/notifications/preferences", headers=h, json={
        "quiet_hours_enabled": False, "routing": {"task": ["whatsapp"]}})
    task = (await client.post("/api/v1/tasks", headers=h,
                              json={"title": "Pay electricity bill"})).json()
    approval = (await client.post(f"/api/v1/tasks/{task['id']}/remind", headers=h, json={
        "remind_at": (datetime.now(UTC) - timedelta(seconds=5)).isoformat()})).json()
    await client.post(f"/api/v1/approvals/{approval['id']}/approve", headers=h,
                      json={"payload_hash": approval["payload_hash"]})
    now = datetime.now(UTC)
    async with db_session_factory() as db:
        await fire_due_reminders(db, now)
    async with db_session_factory() as db:
        await deliver_due_notifications(db, now)
        n = await db.scalar(select(Notification))
        assert n.status == "sent" and n.channels == ["whatsapp"]
    assert graph.sent[-1]["template"]["name"] == "personal_ai_agent_alert"
    assert graph.sent[-1]["to"] == "447700900123"
    assert graph.last_text().startswith("Reminder: Pay electricity bill:")


async def test_whatsapp_outage_is_retried(
    client: AsyncClient, graph: FakeGraph, db_session_factory
) -> None:
    h = await _login(client)
    await _verify(client, h, graph)
    await client.put("/api/v1/notifications/preferences", headers=h,
                     json={"routing": {"task": ["whatsapp"]}})
    graph.status = 503
    res = (await client.post("/api/v1/notifications/test", headers=h)).json()
    assert res["status"] == "pending" and res["results"]["whatsapp"]["ok"] is False
    async with db_session_factory() as db:
        prefs = await db.scalar(select(NotificationPreference))
        assert prefs.whatsapp_phone == "+447700900123"


async def _pending(db_session_factory, *titles: str) -> None:
    from app.models import User  # noqa: PLC0415
    async with db_session_factory() as db:
        user = await db.scalar(select(User))
        for t in titles:
            db.add(Notification(owner_user_id=user.id, source_agent="task", title=t, body="",
                                channels=["whatsapp"], deliver_after=datetime.now(UTC)))
        await db.commit()


async def test_a_sent_message_with_an_odd_reply_is_not_sent_again(
    client: AsyncClient, graph: FakeGraph, db_session_factory, monkeypatch
) -> None:
    h = await _login(client)
    await _verify(client, h, graph)
    await _pending(db_session_factory, "Odd reply")
    # Meta accepted it (200) but the body isn't what we expect.
    monkeypatch.setattr(whatsapp, "transport", httpx.MockTransport(
        lambda r: httpx.Response(200, json={"unexpected": True})))
    async with db_session_factory() as db:
        await deliver_due_notifications(db, datetime.now(UTC))
    async with db_session_factory() as db:
        n = await db.scalar(select(Notification).where(Notification.title == "Odd reply"))
        assert n.status == "sent"


async def test_one_failing_notification_does_not_undo_the_batch(
    client: AsyncClient, graph: FakeGraph, db_session_factory, monkeypatch
) -> None:
    from app.notifications import channels  # noqa: PLC0415
    h = await _login(client)
    await _verify(client, h, graph)
    await _pending(db_session_factory, "First", "Breaks", "Last")
    real = channels.CHANNEL_IMPLS["whatsapp"].send

    async def flaky(db, user, n, devices):  # type: ignore[no-untyped-def]
        if n.title == "Breaks":
            raise RuntimeError("surprise")
        return await real(db, user, n, devices)

    monkeypatch.setattr(channels.CHANNEL_IMPLS["whatsapp"], "send", flaky)
    sent_before = len(graph.sent)
    async with db_session_factory() as db:
        await deliver_due_notifications(db, datetime.now(UTC))
    async with db_session_factory() as db:
        rows = {n.title: n for n in await db.scalars(select(Notification))}
    assert rows["First"].status == "sent" and rows["Last"].status == "sent"
    assert rows["Breaks"].status == "pending" and rows["Breaks"].attempts == 1
    assert len(graph.sent) == sent_before + 2
    # The next tick doesn't send the delivered ones again.
    async with db_session_factory() as db:
        await deliver_due_notifications(db, datetime.now(UTC) + timedelta(hours=1))
    assert len(graph.sent) == sent_before + 2  # "Breaks" still fails; nothing resent
