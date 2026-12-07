"""Verify the email before the first sign-in, and the authenticator-app second step."""

import time
from email.message import EmailMessage

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.auth import roles, totp
from app.core import mailer
from app.core.config import get_settings
from app.models import User

PASSWORD = "lisbon-trip-2026"
EMAIL = "priya@example.com"


@pytest.fixture
def outbox(monkeypatch) -> list[EmailMessage]:
    sent: list[EmailMessage] = []

    async def fake_send(msg, **_):  # noqa: ANN001, ANN003, ANN202
        sent.append(msg)

    monkeypatch.setattr(mailer.aiosmtplib, "send", fake_send)
    return sent


@pytest.fixture
def verify_on(monkeypatch, outbox) -> None:  # noqa: ANN001
    monkeypatch.setattr(get_settings(), "email_verification_required", True)


def _now_code(secret: str, offset: int = 0) -> str:
    return totp._code(secret, int(time.time() // totp.STEP) + offset)


def _h(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client: AsyncClient, email: str = EMAIL) -> object:
    return await client.post("/api/v1/auth/register", json={
        "email": email, "password": PASSWORD, "display_name": "Priya"})


async def _login(client: AsyncClient, email: str = EMAIL) -> object:
    return await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})


async def _verified_user(client: AsyncClient, outbox: list[EmailMessage]) -> str:
    """Register, enter the emailed code, sign in. Returns the access token."""
    assert (await _register(client)).status_code == 201
    code = outbox[-1]["Subject"].split()[0]
    ok = await client.post("/api/v1/auth/email/confirm", json={"email": EMAIL, "code": code})
    assert ok.status_code == 200, ok.text
    res = await _login(client)
    assert res.status_code == 200, res.text
    return res.json()["access_token"]


async def _enroll(client: AsyncClient, token: str) -> str:
    setup = await client.post("/api/v1/auth/mfa/setup", headers=_h(token))
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    assert setup.json()["otpauth_uri"].startswith("otpauth://totp/")
    done = await client.post("/api/v1/auth/mfa/enable", headers=_h(token),
                             json={"code": _now_code(secret)})
    assert done.status_code == 200, done.text
    assert done.json()["mfa_enabled"] is True
    return secret


# ---------- the code itself ----------

def test_totp_matches_the_rfc_6238_vector() -> None:
    # RFC 6238 appendix B: SHA-1, secret "12345678901234567890", T = 59 s -> 94287082.
    import base64
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert totp._code(secret, 59 // 30)[-6:] == "287082"


def test_a_code_works_once_and_old_steps_are_refused() -> None:
    secret = totp.new_secret()
    step = int(time.time() // totp.STEP)
    code = totp._code(secret, step)
    assert totp.match(secret, code) == step
    assert totp.match(secret, code, after_step=step) is None  # already used
    assert totp.match(secret, "000000x") is None
    assert totp.match(secret, _now_code(secret, -5)) is None  # too old


# ---------- verify the email before the first sign-in ----------

async def test_new_account_cannot_sign_in_until_the_code_is_entered(
        client: AsyncClient, outbox, verify_on) -> None:
    res = await _register(client)
    assert res.status_code == 201
    body = res.json()
    assert body["status"] == "verify_email" and "access_token" not in body
    [msg] = outbox
    assert msg["To"] == EMAIL
    code = msg["Subject"].split()[0]

    blocked = await _login(client)  # right password, address not proven
    assert blocked.status_code == 403
    assert blocked.json()["code"] == "email_not_verified"

    other = "000000" if code != "000000" else "111111"
    wrong = await client.post("/api/v1/auth/email/confirm", json={"email": EMAIL, "code": other})
    assert wrong.status_code == 400

    ok = await client.post("/api/v1/auth/email/confirm", json={"email": EMAIL, "code": code})
    assert ok.status_code == 200 and ok.json() == {"status": "verified"}
    signed = await _login(client)
    assert signed.status_code == 200 and signed.json()["user"]["email_verified"] is True


async def test_unknown_address_gets_the_same_answer_to_a_resend(
        client: AsyncClient, outbox, verify_on) -> None:
    res = await client.post("/api/v1/auth/email/new-code", json={"email": "nobody@example.com"})
    assert res.status_code == 200 and outbox == []


# ---------- authenticator app ----------

async def test_set_up_then_sign_in_needs_the_code(client: AsyncClient, outbox, verify_on) -> None:
    token = await _verified_user(client, outbox)
    secret = await _enroll(client, token)

    first = await _login(client)
    assert first.status_code == 202, first.text
    asked = first.json()
    assert asked["status"] == "mfa_required" and "access_token" not in asked

    bad = await client.post("/api/v1/auth/login/mfa",
                            json={"mfa_token": asked["mfa_token"], "code": "000000"})
    assert bad.status_code == 400

    # The code seen at setup is spent, so use the next step's (one step ahead is accepted).
    good = await client.post("/api/v1/auth/login/mfa", json={
        "mfa_token": asked["mfa_token"], "code": _now_code(secret, 1)})
    assert good.status_code == 200, good.text
    assert good.json()["user"]["mfa_enabled"] is True

    replay = await client.post("/api/v1/auth/login/mfa", json={
        "mfa_token": asked["mfa_token"], "code": _now_code(secret, 1)})
    assert replay.status_code == 400  # a code only works once


async def test_a_pending_setup_does_not_lock_anyone_out(
        client: AsyncClient, outbox, verify_on) -> None:
    token = await _verified_user(client, outbox)
    assert (await client.post("/api/v1/auth/mfa/setup", headers=_h(token))).status_code == 200
    assert (await _login(client)).status_code == 200  # never confirmed, so not active


async def test_five_wrong_codes_lock_the_account(client: AsyncClient, outbox, verify_on) -> None:
    token = await _verified_user(client, outbox)
    await _enroll(client, token)
    asked = (await _login(client)).json()
    for _ in range(5):
        res = await client.post("/api/v1/auth/login/mfa",
                                json={"mfa_token": asked["mfa_token"], "code": "123456"})
    assert res.status_code in (400, 429)
    locked = await client.post("/api/v1/auth/login/mfa",
                               json={"mfa_token": asked["mfa_token"], "code": "123456"})
    assert locked.status_code == 429


async def test_user_can_turn_it_off_with_a_code(client: AsyncClient, outbox, verify_on) -> None:
    token = await _verified_user(client, outbox)
    secret = await _enroll(client, token)
    off = await client.post("/api/v1/auth/mfa/disable", headers=_h(token),
                            json={"code": _now_code(secret, 1)})
    assert off.status_code == 200 and off.json()["mfa_enabled"] is False
    assert (await _login(client)).status_code == 200


# ---------- admin control ----------

async def _admin(client: AsyncClient, db_session_factory) -> str:
    assert (await _register(client, "boss@example.org")).status_code == 201
    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == "boss@example.org"))
        user.email_verified = True
        user.mfa_override = False  # the admin account itself isn't caught by app-wide tests
        await roles.grant(db, user, roles.ADMIN, None)
        await db.commit()
    res = await _login(client, "boss@example.org")
    assert res.status_code == 200, res.text
    return res.json()["access_token"]


async def test_admin_can_require_it_for_one_person_who_must_then_set_it_up(
        client: AsyncClient, outbox, verify_on, db_session_factory) -> None:
    member = await _verified_user(client, outbox)
    admin = await _admin(client, db_session_factory)
    async with db_session_factory() as db:
        uid = str(await db.scalar(select(User.id).where(User.email == EMAIL)))

    res = await client.post(f"/api/v1/admin/users/{uid}/mfa", headers=_h(admin),
                            json={"override": True})
    assert res.status_code == 200
    assert res.json()["mfa_required"] is True and res.json()["mfa_enabled"] is False

    # Until set up, the person can reach only the setup calls.
    blocked = await client.get("/api/v1/tasks", headers=_h(member))
    assert blocked.status_code == 403 and blocked.headers["x-auth-step"] == "mfa_setup"
    me = await client.get("/api/v1/me", headers=_h(member))
    assert me.status_code == 200 and me.json()["mfa_required"] is True
    secret = await _enroll(client, member)
    assert (await client.get("/api/v1/tasks", headers=_h(member))).status_code == 200

    # Required: they can't switch it off themselves.
    off = await client.post("/api/v1/auth/mfa/disable", headers=_h(member),
                            json={"code": _now_code(secret, 1)})
    assert off.status_code == 403

    # Lost phone: the admin resets it, and signs them out.
    reset = await client.post(f"/api/v1/admin/users/{uid}/mfa", headers=_h(admin),
                              json={"override": None, "reset": True})
    assert reset.json()["mfa_enabled"] is False
    assert (await client.get("/api/v1/me", headers=_h(member))).status_code == 401


async def test_app_wide_switch_and_a_per_user_exemption(
        client: AsyncClient, outbox, verify_on, db_session_factory, monkeypatch) -> None:
    member = await _verified_user(client, outbox)
    admin = await _admin(client, db_session_factory)
    monkeypatch.setattr(get_settings(), "mfa_required", 1)
    assert (await client.get("/api/v1/tasks", headers=_h(member))).status_code == 403

    async with db_session_factory() as db:
        uid = str(await db.scalar(select(User.id).where(User.email == EMAIL)))
    await client.post(f"/api/v1/admin/users/{uid}/mfa", headers=_h(admin),
                      json={"override": False})
    assert (await client.get("/api/v1/tasks", headers=_h(member))).status_code == 200


async def test_admin_switch_is_admin_only(client: AsyncClient, outbox, verify_on) -> None:
    member = await _verified_user(client, outbox)
    res = await client.post("/api/v1/admin/users/00000000-0000-0000-0000-000000000000/mfa",
                            headers=_h(member), json={"override": True})
    assert res.status_code == 403


async def test_admin_can_list_who_has_and_hasnt_set_up_two_step(
        client: AsyncClient, outbox, verify_on, db_session_factory) -> None:
    member = await _verified_user(client, outbox)
    admin = await _admin(client, db_session_factory)
    await _enroll(client, member)

    def emails(res) -> set[str]:
        return {u["email"] for u in res.json()["users"]}

    on = await client.get("/api/v1/admin/users?mfa=on", headers=_h(admin))
    off = await client.get("/api/v1/admin/users?mfa=off", headers=_h(admin))
    assert emails(on) == {EMAIL}
    assert emails(off) == {"boss@example.org"}
