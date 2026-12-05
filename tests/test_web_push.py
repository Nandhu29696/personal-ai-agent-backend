"""Web push: browsers subscribe, get pushes from the push channel, and expired ones are dropped."""

import json
from types import SimpleNamespace

from httpx import AsyncClient
from pywebpush import WebPushException
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models import Notification, User, WebPushSubscription
from app.notifications import channels

SUB = {
    "endpoint": "https://fcm.googleapis.com/fcm/send/abc123",
    "keys": {"p256dh": "B" * 87, "auth": "a" * 22},
}


async def _login(client: AsyncClient, email: str = "web@example.com") -> dict:
    res = await client.post("/api/v1/auth/dev-login", json={"email": email})
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _keys(monkeypatch, on: bool = True) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "vapid_public_key", "BPUBLIC" if on else "")
    monkeypatch.setattr(s, "vapid_private_key", "private" if on else "")


async def test_subscribe_and_unsubscribe(
    client: AsyncClient, db_session_factory, monkeypatch
) -> None:
    _keys(monkeypatch)
    h = await _login(client)
    key = (await client.get("/api/v1/notifications/webpush/key", headers=h)).json()
    assert key == {"enabled": True, "public_key": "BPUBLIC"}

    for _ in range(2):  # subscribing twice keeps one row
        res = await client.post("/api/v1/notifications/webpush/subscribe", headers=h, json=SUB)
        assert res.status_code == 204, res.text
    async with db_session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(WebPushSubscription)) == 1

    res = await client.post(
        "/api/v1/notifications/webpush/unsubscribe", headers=h, json={"endpoint": SUB["endpoint"]}
    )
    assert res.status_code == 204
    async with db_session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(WebPushSubscription)) == 0


async def test_subscribe_needs_server_keys(client: AsyncClient, monkeypatch) -> None:
    _keys(monkeypatch, on=False)
    h = await _login(client)
    assert (await client.get("/api/v1/notifications/webpush/key", headers=h)).json()[
        "enabled"
    ] is False
    res = await client.post("/api/v1/notifications/webpush/subscribe", headers=h, json=SUB)
    assert res.status_code == 409


async def test_push_channel_sends_to_browsers(
    client: AsyncClient, db_session_factory, monkeypatch
) -> None:
    _keys(monkeypatch)
    h = await _login(client)
    await client.post("/api/v1/notifications/webpush/subscribe", headers=h, json=SUB)
    sent: list[dict] = []
    monkeypatch.setattr(channels, "webpush", lambda **kw: sent.append(kw))

    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == "web@example.com"))
        n = Notification(
            owner_user_id=user.id,
            source_agent="weather",
            title="Rain at 15:00",
            body="Take an umbrella.",
            channels=["push"],
        )
        db.add(n)
        await db.flush()
        result = await channels.PushChannel().send(db, user, n, [])
    assert result.ok and result.detail == "sent to 1 device(s)"
    [call] = sent
    assert call["subscription_info"]["endpoint"] == SUB["endpoint"]
    payload = json.loads(call["data"])
    assert payload["title"] == "Rain at 15:00" and payload["url"] == "/weather"


async def test_expired_browser_is_removed(
    client: AsyncClient, db_session_factory, monkeypatch
) -> None:
    _keys(monkeypatch)
    h = await _login(client)
    await client.post("/api/v1/notifications/webpush/subscribe", headers=h, json=SUB)

    def gone(**_kw):  # noqa: ANN003, ANN202
        raise WebPushException("gone", response=SimpleNamespace(status_code=410))

    monkeypatch.setattr(channels, "webpush", gone)
    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == "web@example.com"))
        n = Notification(
            owner_user_id=user.id, source_agent="task", title="t", body="b", channels=["push"]
        )
        db.add(n)
        await db.flush()
        result = await channels.PushChannel().send(db, user, n, [])
        await db.commit()
        assert not result.ok and not result.retry
        assert await db.scalar(select(func.count()).select_from(WebPushSubscription)) == 0


async def test_only_real_push_services_can_be_subscribed(client: AsyncClient,
                                                         monkeypatch) -> None:
    """The server POSTs to the endpoint, so a made-up one could point it at internal hosts."""
    _keys(monkeypatch)
    h = await _login(client)
    for bad in ("https://localhost/x", "https://10.0.0.5:8443/x", "https://evil.test/x",
                "https://fcm.googleapis.com.evil.test/x", "https://fcm.googleapis.com:8443/x"):
        res = await client.post("/api/v1/notifications/webpush/subscribe", headers=h,
                                json={**SUB, "endpoint": bad})
        assert res.status_code == 422, bad
    for good in ("https://updates.push.services.mozilla.com/wpush/v2/x",
                 "https://wns2-par02p.notify.windows.com/w/?token=x",
                 "https://web.push.apple.com/x"):
        assert channels.is_push_service(good), good
