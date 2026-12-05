"""Confirming an email address with a 6-digit code, and what waits for it."""

from datetime import timedelta
from email.message import EmailMessage
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.auth import email_verify, roles
from app.core import mailer
from app.core.config import get_settings
from app.models import AuditLog, EmailCode, User
from app.models.base import utcnow
from app.notifications.channels import EmailChannel
from app.services import retention

PASSWORD = "lisbon-trip-2026"


@pytest.fixture
def outbox(monkeypatch) -> list[EmailMessage]:
    sent: list[EmailMessage] = []

    async def fake_send(msg, **_):  # noqa: ANN001, ANN003, ANN202
        sent.append(msg)

    monkeypatch.setattr(mailer.aiosmtplib, "send", fake_send)
    return sent


async def _register(client: AsyncClient, email: str = "priya@example.com") -> dict:
    res = await client.post("/api/v1/auth/register", json={
        "email": email, "password": PASSWORD, "display_name": "Priya"})
    assert res.status_code == 201, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _code(msg: EmailMessage) -> str:
    code = msg["Subject"].split()[0]
    assert len(code) == 6 and code.isdigit()
    assert code in msg.get_content()
    return code


async def test_sign_up_emails_a_code_that_confirms_the_address(
        client: AsyncClient, outbox: list[EmailMessage], db_session_factory) -> None:
    h = await _register(client)
    [msg] = outbox
    assert msg["To"] == "priya@example.com"
    code = _code(msg)
    me = (await client.get("/api/v1/me", headers=h)).json()
    assert me["email_verified"] is False

    # Only a keyed hash is stored, never the code.
    async with db_session_factory() as db:
        row = await db.scalar(select(EmailCode))
        assert code not in row.code_hash and len(row.code_hash) == 64

    wrong = "000000" if code != "000000" else "111111"
    res = await client.post("/api/v1/auth/email/verify", headers=h, json={"code": wrong})
    assert res.status_code == 400 and "4 tries left" in res.json()["detail"]
    res = await client.post("/api/v1/auth/email/verify", headers=h, json={"code": "12ab"})
    assert res.status_code == 422

    res = await client.post("/api/v1/auth/email/verify", headers=h, json={"code": f" {code} "})
    assert res.status_code == 200, res.text
    assert res.json()["email_verified"] is True and res.json()["roles"] == ["user"]
    assert (await client.get("/api/v1/me", headers=h)).json()["email_verified"] is True

    async with db_session_factory() as db:
        assert await db.scalar(select(EmailCode)) is None  # used up
        audit = await db.scalar(select(AuditLog).where(AuditLog.action == "email.verified"))
        assert audit is not None
    # Nothing more to send once it's confirmed.
    res = await client.post("/api/v1/auth/email/code", headers=h)
    assert res.status_code == 200 and res.json()["status"] == "already"
    assert len(outbox) == 1


async def test_resend_waits_a_minute(client: AsyncClient, outbox: list[EmailMessage]) -> None:
    h = await _register(client)
    res = await client.post("/api/v1/auth/email/code", headers=h)
    assert res.status_code == 429 and 0 < int(res.headers["Retry-After"]) <= 61
    assert len(outbox) == 1


async def test_sign_up_works_when_the_mail_server_is_down(client: AsyncClient) -> None:
    # conftest points SMTP at a closed port: the account is still made.
    h = await _register(client)
    res = await client.post("/api/v1/auth/email/code", headers=h)
    assert res.status_code == 429  # the failed attempt still counts toward the wait


async def test_five_sends_an_hour_and_a_new_code_replaces_the_old(
        db_session_factory, outbox: list[EmailMessage]) -> None:
    now = utcnow()
    async with db_session_factory() as db:
        user = User(email="sam@example.com", password_hash="x")
        db.add(user)
        await db.commit()
        for i in range(5):
            result = await email_verify.send_code(db, user, now + timedelta(seconds=61 * i))
            assert result.status == "sent", i
        later = now + timedelta(seconds=61 * 5)
        result = await email_verify.send_code(db, user, later)
        assert result.status == "wait" and result.retry_after > 60
        # The hour is up: sending works again.
        assert (await email_verify.send_code(db, user, now + timedelta(hours=1, seconds=1))
                ).status == "sent"
        # Only the newest code works.
        old, new = _code(outbox[-2]), _code(outbox[-1])
        if old != new:
            assert (await email_verify.verify(db, user, old)).status == "wrong"
        assert (await email_verify.verify(db, user, new)).status == "verified"


async def test_five_wrong_tries_spend_the_code(
        db_session_factory, outbox: list[EmailMessage]) -> None:
    async with db_session_factory() as db:
        user = User(email="sam@example.com", password_hash="x")
        db.add(user)
        await db.commit()
        await email_verify.send_code(db, user)
        code = _code(outbox[0])
        wrong = "000000" if code != "000000" else "111111"
        results = [await email_verify.verify(db, user, wrong) for _ in range(5)]
        assert [r.status for r in results] == ["wrong"] * 4 + ["locked"]
        assert (await email_verify.verify(db, user, code)).status == "locked"
        assert user.email_verified is False


async def test_codes_expire_after_15_minutes(
        db_session_factory, outbox: list[EmailMessage]) -> None:
    now = utcnow()
    async with db_session_factory() as db:
        user = User(email="sam@example.com", password_hash="x")
        db.add(user)
        await db.commit()
        await email_verify.send_code(db, user, now)
        code = _code(outbox[0])
        late = await email_verify.verify(db, user, code, now + timedelta(minutes=15, seconds=1))
        assert late.status == "expired"
        assert (await email_verify.verify(db, user, code, now + timedelta(minutes=14))
                ).status == "verified"


async def test_a_confirmed_password_account_never_gets_admin_from_the_list(
        client: AsyncClient, outbox: list[EmailMessage], monkeypatch) -> None:
    # A 6-digit code is too weak a proof for admin; the list is for Google sign-in only.
    monkeypatch.setattr(get_settings(), "admin_emails", ["boss@example.com"])
    h = await _register(client, "boss@example.com")
    res = await client.post("/api/v1/auth/email/verify", headers=h,
                            json={"code": _code(outbox[0])})
    assert res.status_code == 200 and res.json()["roles"] == ["user"]
    login = await client.post("/api/v1/auth/login",
                              json={"email": "boss@example.com", "password": PASSWORD})
    assert login.json()["user"]["roles"] == ["user"]
    assert (await client.get("/api/v1/admin/users", headers=h)).status_code == 403


async def test_wrong_codes_are_capped_across_resends(
        db_session_factory, outbox: list[EmailMessage]) -> None:
    now = utcnow()
    async with db_session_factory() as db:
        user = User(email="sam@example.com", password_hash="x")
        db.add(user)
        await db.commit()
        results = []
        for i in range(4):  # resending gives a fresh 5 tries, but not past the lifetime cap
            await email_verify.send_code(db, user, now + timedelta(minutes=2 * i))
            code = _code(outbox[-1])
            wrong = "000000" if code != "000000" else "111111"
            for _ in range(5):
                results.append((await email_verify.verify(
                    db, user, wrong, now + timedelta(minutes=2 * i)) ).status)
        assert results.count("wrong") + results.count("locked") == 20
        assert results[14] == "locked" and set(results[15:]) == {"locked"}
        later = now + timedelta(minutes=10)
        assert (await email_verify.send_code(db, user, later)).status == "locked"
        assert (await email_verify.verify(db, user, _code(outbox[-1]), later)).status == "locked"


async def test_email_alerts_wait_for_a_confirmed_address(outbox: list[EmailMessage]) -> None:
    n = SimpleNamespace(title="Rain at 4pm", body="Take a coat.", link=None)
    user = User(email="sam@example.com", email_verified=False)
    result = await EmailChannel().send(None, user, n, [])  # type: ignore[arg-type]
    assert not result.ok and not result.retry and outbox == []
    user.email_verified = True
    assert (await EmailChannel().send(None, user, n, [])).ok  # type: ignore[arg-type]
    assert [m["To"] for m in outbox] == ["sam@example.com"]


async def test_sign_up_starts_the_week_to_confirm_once_a_code_is_sent(
        client: AsyncClient, outbox: list[EmailMessage], db_session_factory) -> None:
    await _register(client)
    async with db_session_factory() as db:
        user = await db.scalar(select(User))
        assert user.unconfirmed_delete_after is not None
        assert timedelta(days=6) < user.unconfirmed_delete_after - utcnow() <= timedelta(days=7)


async def test_no_deadline_when_the_code_email_failed(client: AsyncClient,
                                                      db_session_factory) -> None:
    await _register(client)  # conftest's mail server is a closed port
    async with db_session_factory() as db:
        assert (await db.scalar(select(User))).unconfirmed_delete_after is None


async def test_only_new_unused_unconfirmed_accounts_are_removed(db_session_factory,
                                                               monkeypatch) -> None:
    now = utcnow()
    old = now - timedelta(days=30)
    passed = now - timedelta(hours=1)
    monkeypatch.setattr(retention, "_last_run", [])
    async with db_session_factory() as db:
        db.add_all([
            User(email="gone@example.com", password_hash="x", created_at=old,
                 unconfirmed_delete_after=passed),
            # From before email verification: no deadline, never removed.
            User(email="legacy@example.com", password_hash="x", created_at=old),
            # Still inside its week.
            User(email="new@example.com", password_hash="x", created_at=now,
                 unconfirmed_delete_after=now + timedelta(days=6)),
            # Deadline passed but in use this week.
            User(email="active@example.com", password_hash="x", created_at=old,
                 unconfirmed_delete_after=passed, last_login_at=now - timedelta(days=1)),
            User(email="kept@example.com", password_hash="x", email_verified=True,
                 created_at=old, unconfirmed_delete_after=passed),
        ])
        boss = User(email="boss@example.com", password_hash="x", created_at=old,
                    unconfirmed_delete_after=passed)
        db.add(boss)
        await db.flush()
        await roles.grant(db, boss, roles.ADMIN, None)
        await db.commit()

        await retention.prune(db, now)
        left = set((await db.scalars(select(User.email))).all())
    assert left == {"legacy@example.com", "new@example.com", "active@example.com",
                    "kept@example.com", "boss@example.com"}
