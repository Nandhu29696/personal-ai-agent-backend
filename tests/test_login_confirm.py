"""A password sign-in on a new device waits for the emailed link or code."""

import re
from datetime import timedelta
from email.message import EmailMessage
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from app.core import mailer
from app.core.config import get_settings
from app.models import AuditLog, LoginChallenge, TrustedDevice, User
from app.models.base import utcnow

PASSWORD = "lisbon-trip-2026"
EMAIL = "priya@example.com"
WEB = {"X-Client": "web"}


@pytest.fixture
def outbox(monkeypatch) -> list[EmailMessage]:
    sent: list[EmailMessage] = []

    async def fake_send(msg, **_):  # noqa: ANN001, ANN003, ANN202
        sent.append(msg)

    monkeypatch.setattr(mailer.aiosmtplib, "send", fake_send)
    return sent


@pytest.fixture
def confirm_on(monkeypatch, outbox) -> None:  # noqa: ANN001
    monkeypatch.setattr(get_settings(), "login_confirm_enabled", True)


async def _register(client: AsyncClient) -> None:
    res = await client.post("/api/v1/auth/register", json={
        "email": EMAIL, "password": PASSWORD, "display_name": "Priya"})
    assert res.status_code == 201, res.text


async def _login(client: AsyncClient, headers: dict | None = None, **extra) -> object:
    return await client.post("/api/v1/auth/login", headers=headers or {}, json={
        "email": EMAIL, "password": PASSWORD, "device_label": "Edge on Windows", **extra})


def _parts(msg: EmailMessage) -> tuple[str, str]:
    body = msg.get_content()
    code = re.search(r"code in the app: (\d{6})", body).group(1)
    link = re.search(r"(http\S+confirm-sign-in\S+)", body).group(1)
    return code, parse_qs(urlparse(link).query)["token"][0]


async def test_new_device_waits_for_the_link_then_is_trusted(
        client: AsyncClient, outbox, confirm_on, db_session_factory) -> None:
    await _register(client)
    outbox.clear()  # the sign-up code
    res = await _login(client)
    assert res.status_code == 202, res.text
    wait = res.json()
    assert wait["status"] == "confirm_email" and "access_token" not in wait
    assert wait["email_hint"] == "p•••@example.com"
    [msg] = outbox
    assert msg["To"] == EMAIL and "Edge on Windows" in msg.get_content()
    code, token = _parts(msg)
    assert get_settings().web_base_url in msg.get_content()

    ask = {"challenge_id": wait["challenge_id"], "wait_token": wait["wait_token"]}
    res = await client.post("/api/v1/auth/login/wait", json=ask)
    assert res.status_code == 202 and res.json() == {"status": "waiting"}

    # Opening the link only shows what it is for; a mail scanner can't sign anyone in.
    res = await client.post("/api/v1/auth/login/link", json={"token": token})
    assert res.status_code == 200 and res.json()["status"] == "waiting"
    assert res.json()["device_label"] == "Edge on Windows"
    assert (await client.post("/api/v1/auth/login/wait", json=ask)).status_code == 202

    res = await client.post("/api/v1/auth/login/link/confirm", json={"token": token})
    assert res.status_code == 200 and res.json()["status"] == "confirmed"

    res = await client.post("/api/v1/auth/login/wait", json=ask)
    assert res.status_code == 200, res.text
    pair = res.json()
    assert pair["access_token"] and pair["refresh_token"] and pair["device_token"]
    assert pair["user"]["email_verified"] is True  # the email reached them

    # Spent: the same wait can't sign in twice, nor the code.
    assert (await client.post("/api/v1/auth/login/wait", json=ask)).status_code == 410
    res = await client.post("/api/v1/auth/login/code", json={**ask, "code": code})
    assert res.status_code == 410

    # Only hashes are stored.
    async with db_session_factory() as db:
        row = await db.scalar(select(LoginChallenge))
        assert token not in (row.link_hash, row.wait_hash) and code not in row.code_hash
        device = await db.scalar(select(TrustedDevice))
        assert device.label == "Edge on Windows" and pair["device_token"] != device.token_hash

    # This phone is trusted now; another device still has to confirm.
    outbox.clear()
    res = await _login(client, device_token=pair["device_token"])
    assert res.status_code == 200 and res.json()["access_token"]
    assert outbox == []
    assert (await _login(client, device_token="not-a-real-token-123")).status_code == 202


async def test_the_code_works_on_another_device_and_wrong_codes_run_out(
        client: AsyncClient, outbox, confirm_on) -> None:
    await _register(client)
    outbox.clear()
    wait = (await _login(client)).json()
    code, _ = _parts(outbox[0])
    ask = {"challenge_id": wait["challenge_id"], "wait_token": wait["wait_token"]}
    wrong = "000000" if code != "000000" else "111111"
    res = await client.post("/api/v1/auth/login/code", json={**ask, "code": wrong})
    assert res.status_code == 400 and "4 tries left" in res.json()["detail"]
    # Someone else's wait token gets nothing.
    res = await client.post("/api/v1/auth/login/code", json={
        **ask, "wait_token": "x" * 43, "code": code})
    assert res.status_code == 410
    res = await client.post("/api/v1/auth/login/code", json={**ask, "code": f" {code} "})
    assert res.status_code == 200 and res.json()["device_token"]

    outbox.clear()
    wait = (await _login(client)).json()
    ask = {"challenge_id": wait["challenge_id"], "wait_token": wait["wait_token"]}
    for _ in range(5):
        res = await client.post("/api/v1/auth/login/code", json={**ask, "code": wrong})
    assert res.status_code == 410 and "Too many" in res.json()["detail"]
    code, _ = _parts(outbox[0])
    res = await client.post("/api/v1/auth/login/code", json={**ask, "code": code})
    assert res.status_code == 410


async def test_this_wasnt_me_stops_the_sign_in(
        client: AsyncClient, outbox, confirm_on, db_session_factory) -> None:
    await _register(client)
    outbox.clear()
    wait = (await _login(client)).json()
    _, token = _parts(outbox[0])
    res = await client.post("/api/v1/auth/login/link/deny", json={"token": token})
    assert res.status_code == 200 and res.json()["status"] == "denied"
    # Confirming afterwards doesn't undo it.
    res = await client.post("/api/v1/auth/login/link/confirm", json={"token": token})
    assert res.json()["status"] == "denied"
    ask = {"challenge_id": wait["challenge_id"], "wait_token": wait["wait_token"]}
    res = await client.post("/api/v1/auth/login/wait", json=ask)
    assert res.status_code == 403 and "change your password" in res.json()["detail"]
    async with db_session_factory() as db:
        assert await db.scalar(select(AuditLog).where(AuditLog.action == "auth.sign_in_denied"))


async def test_links_expire_and_resend_replaces_them(
        client: AsyncClient, outbox, confirm_on, db_session_factory) -> None:
    await _register(client)
    outbox.clear()
    wait = (await _login(client)).json()
    ask = {"challenge_id": wait["challenge_id"], "wait_token": wait["wait_token"]}
    _, first = _parts(outbox[0])
    res = await client.post("/api/v1/auth/login/new-email", json=ask)
    assert res.status_code == 429 and int(res.headers["Retry-After"]) > 0

    async with db_session_factory() as db:
        await db.execute(update(LoginChallenge).values(sent_at=utcnow() - timedelta(minutes=2)))
        await db.commit()
    res = await client.post("/api/v1/auth/login/new-email", json=ask)
    assert res.status_code == 200 and res.json()["retry_after"] == 60
    assert len(outbox) == 2
    _, second = _parts(outbox[1])
    assert (await client.post("/api/v1/auth/login/link", json={"token": first})).status_code == 410
    assert (await client.post("/api/v1/auth/login/link",
                              json={"token": second})).status_code == 200

    async with db_session_factory() as db:
        await db.execute(update(LoginChallenge).values(expires_at=utcnow() - timedelta(seconds=1)))
        await db.commit()
    res = await client.post("/api/v1/auth/login/link/confirm", json={"token": second})
    assert res.status_code == 410
    assert (await client.post("/api/v1/auth/login/wait", json=ask)).status_code == 410


async def test_wrong_password_sends_nothing_and_attempts_are_capped(
        client: AsyncClient, outbox, confirm_on) -> None:
    await _register(client)
    outbox.clear()
    res = await client.post("/api/v1/auth/login", json={"email": EMAIL, "password": "nope-nope"})
    assert res.status_code == 401 and outbox == []
    for _ in range(5):
        assert (await _login(client)).status_code == 202
    res = await _login(client)
    assert res.status_code == 429
    assert len(outbox) == 5


async def test_web_keeps_the_device_in_an_httponly_cookie(
        client: AsyncClient, outbox, confirm_on) -> None:
    await _register(client)
    outbox.clear()
    wait = (await _login(client, WEB)).json()
    code, _ = _parts(outbox[0])
    res = await client.post("/api/v1/auth/login/code", headers=WEB, json={
        "challenge_id": wait["challenge_id"], "wait_token": wait["wait_token"], "code": code})
    assert res.status_code == 200
    assert res.json()["device_token"] is None and res.json()["refresh_token"] is None
    cookie = next(c for c in res.headers.get_list("set-cookie") if c.startswith("paa_device="))
    assert "HttpOnly" in cookie and "Path=/api/v1/auth" in cookie
    h = {"Authorization": f"Bearer {res.json()['access_token']}", **WEB}

    # The cookie goes along by itself: no email this time.
    outbox.clear()
    res = await _login(client, WEB)
    assert res.status_code == 200 and outbox == []

    devices = (await client.get("/api/v1/auth/devices", headers=h)).json()
    assert [(d["label"], d["this_device"]) for d in devices] == [("Edge on Windows", True)]
    res = await client.delete(f"/api/v1/auth/devices/{devices[0]['id']}", headers=h)
    assert res.status_code == 204
    assert (await client.get("/api/v1/auth/devices", headers=h)).json() == []
    assert (await _login(client, WEB)).status_code == 202


async def test_password_change_and_sign_out_everywhere_forget_devices(
        client: AsyncClient, outbox, confirm_on, db_session_factory) -> None:
    await _register(client)
    outbox.clear()
    wait = (await _login(client)).json()
    code, _ = _parts(outbox[0])
    pair = (await client.post("/api/v1/auth/login/code", json={
        "challenge_id": wait["challenge_id"], "wait_token": wait["wait_token"],
        "code": code})).json()
    h = {"Authorization": f"Bearer {pair['access_token']}"}
    res = await client.get("/api/v1/auth/devices", headers={
        **h, "X-Device-Token": pair["device_token"]})
    assert [d["this_device"] for d in res.json()] == [True]

    assert (await client.post("/api/v1/auth/logout-all", headers=h)).status_code == 204
    async with db_session_factory() as db:
        assert await db.scalar(select(TrustedDevice)) is None
    assert (await _login(client, device_token=pair["device_token"])).status_code == 202


async def test_off_signs_in_straight_away(client: AsyncClient, outbox, db_session_factory) -> None:
    await _register(client)
    res = await _login(client)
    assert res.status_code == 200 and res.json()["access_token"]
    async with db_session_factory() as db:
        assert await db.scalar(select(LoginChallenge)) is None
        assert (await db.scalar(select(User))).email == EMAIL
