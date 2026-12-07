"""Phase 5 hardening: rate limits, headers, safe errors, production checks, data export and
account deletion."""

import json
from email.message import EmailMessage

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.core import mailer, ratelimit
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.main import app
from app.models import Connection, Task, User
from app.services import account

PASSWORD = "correct-horse-42"


async def _register(client: AsyncClient, email: str = "sam@example.com") -> dict:
    res = await client.post("/api/v1/auth/register", json={
        "email": email, "password": PASSWORD, "display_name": "Sam"})
    assert res.status_code == 201, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}",
            "refresh": res.json()["refresh_token"]}


def _h(tokens: dict) -> dict:
    return {"Authorization": tokens["Authorization"]}


# ---------- rate limits ----------

def test_sliding_window() -> None:
    for i in range(3):
        assert ratelimit.check("t", "1.2.3.4", 3, 60, now=100.0 + i) is None
    retry = ratelimit.check("t", "1.2.3.4", 3, 60, now=105.0)
    assert retry is not None and 55 <= retry <= 57
    assert ratelimit.check("t", "5.6.7.8", 3, 60, now=105.0) is None  # other clients unaffected
    assert ratelimit.check("t", "1.2.3.4", 3, 60, now=161.0) is None  # window moved on


async def test_login_is_rate_limited_per_client(client: AsyncClient) -> None:
    for i in range(10):
        res = await client.post("/api/v1/auth/login",
                                json={"email": f"nobody{i}@example.com", "password": "x" * 10})
        assert res.status_code == 401
    res = await client.post("/api/v1/auth/login",
                            json={"email": "nobody@example.com", "password": "x" * 10})
    assert res.status_code == 429 and int(res.headers["retry-after"]) >= 1


async def test_registration_is_rate_limited(client: AsyncClient) -> None:
    for i in range(5):
        await _register(client, f"user{i}@example.com")
    res = await client.post("/api/v1/auth/register", json={
        "email": "user9@example.com", "password": PASSWORD, "display_name": "x"})
    assert res.status_code == 429


# ---------- headers and errors ----------

async def test_security_headers_and_request_id(client: AsyncClient) -> None:
    res = await client.get("/api/v1/me", headers={"X-Request-ID": "abc12345-req"})
    assert res.status_code == 401
    assert res.headers["x-request-id"] == "abc12345-req"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["x-frame-options"] == "DENY"
    assert res.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in res.headers["content-security-policy"]
    bad = await client.get("/health", headers={"X-Request-ID": "<script>"})
    assert bad.headers["x-request-id"] != "<script>" and len(bad.headers["x-request-id"]) == 32


async def test_unhandled_error_is_generic(client: AsyncClient) -> None:
    async def broken():  # noqa: ANN202
        raise RuntimeError("database password is hunter2")
        yield

    app.dependency_overrides[get_db] = broken
    res = await client.get("/health/db", headers={"Origin": "http://localhost:8081"})
    assert res.status_code == 500
    body = res.json()
    assert body["detail"] == "Something went wrong. Try again."
    assert body["request_id"] == res.headers["x-request-id"]
    assert "hunter2" not in res.text
    if "http://localhost:8081" in get_settings().cors_allowed_origins:
        assert res.headers["access-control-allow-origin"] == "http://localhost:8081"


def test_production_settings_are_checked() -> None:
    unsafe = Settings(_env_file=None, app_env="production", auth_dev_login_enabled=True,
                      cors_allowed_origins=["*"], llm_base_url="http://model.local",
                      jwt_signing_key="change_me_to_a_long_random_value",
                      token_encryption_key="", microsoft_client_id="app-id",
                      database_url="postgresql+asyncpg://personal_ai_agent_app:change_me_app@db/personal-ai-agent")
    problems = " ".join(unsafe.production_problems())
    for name in ("JWT_SIGNING_KEY", "TOKEN_ENCRYPTION_KEY", "AUTH_DEV_LOGIN_ENABLED",
                 "CORS_ALLOWED_ORIGINS", "DATABASE_URL", "GOOGLE_INTEGRATION_REDIRECT_URI",
                 "LLM_BASE_URL", "SMTP_HOST", "WEB_BASE_URL",
                 "MICROSOFT_INTEGRATION_REDIRECT_URI"):
        assert name in problems
    with pytest.raises(RuntimeError):
        unsafe.require_safe()
    weak_db = Settings(_env_file=None, app_env="production", database_url="",
                       postgres_password="1234")
    assert "POSTGRES_PASSWORD" in " ".join(weak_db.production_problems())
    safe = Settings(
        _env_file=None, app_env="production", jwt_signing_key="k" * 48,
        auth_dev_login_enabled=False, smtp_host="smtp.example.com",
        token_encryption_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        database_url="postgresql+asyncpg://app:s3cret@db/personal-ai-agent",
        google_integration_redirect_uri="https://api.example.com/api/v1/integrations/google/callback",
        microsoft_integration_redirect_uri=(
            "https://api.example.com/api/v1/integrations/microsoft/callback"),
        web_base_url="https://api.example.com")
    assert safe.production_problems() == []
    assert Settings(_env_file=None, app_env="local").production_problems() == []


# ---------- account ----------

async def test_account_methods(client: AsyncClient) -> None:
    t = await _register(client)
    acct = (await client.get("/api/v1/me/account", headers=_h(t))).json()
    assert acct["sign_in_methods"] == ["password"] and acct["has_password"] is True
    dev = await client.post("/api/v1/auth/dev-login", json={"email": "dev@example.com"})
    h = {"Authorization": f"Bearer {dev.json()['access_token']}"}
    acct = (await client.get("/api/v1/me/account", headers=h)).json()
    assert acct["sign_in_methods"] == ["dev"] and acct["has_password"] is False


async def test_export_has_my_data_and_no_secrets(client: AsyncClient) -> None:
    t = await _register(client)
    await client.post("/api/v1/tasks", headers=_h(t), json={"title": "Renew passport"})
    await client.post("/api/v1/devices", headers=_h(t),
                      json={"expo_push_token": "ExponentPushToken[abc123]", "platform": "android"})
    other = await _register(client, "other@example.com")
    await client.post("/api/v1/tasks", headers=_h(other), json={"title": "Other person's task"})

    res = await client.get("/api/v1/me/export", headers=_h(t))
    assert res.status_code == 200
    data = res.json()
    text = json.dumps(data)
    assert data["account"]["email"] == "sam@example.com"
    assert [x["title"] for x in data["tasks"]] == ["Renew passport"]
    assert "Other person" not in text
    assert data["auth_sessions"] and len(data["user_roles"]) == 1
    assert "password_hash" not in data["account"]
    assert "ExponentPushToken" not in text and "argon2" not in text
    keys = {k for rows in data.values() if isinstance(rows, list) for row in rows for k in row}
    assert not any(m in k for k in keys for m in ("hash", "token", "secret", "cipher"))
    assert "news_stories" not in data


async def test_email_export(client: AsyncClient, monkeypatch) -> None:
    sent: list[EmailMessage] = []

    async def fake_send(msg, **_):  # noqa: ANN001, ANN003, ANN202
        sent.append(msg)

    monkeypatch.setattr(mailer.aiosmtplib, "send", fake_send)
    t = await _register(client)
    # Not until the address is confirmed: it may be someone else's.
    res = await client.post("/api/v1/me/export/email", headers=_h(t))
    assert res.status_code == 409
    [code_mail] = sent
    code = code_mail["Subject"].split()[0]
    res = await client.post("/api/v1/auth/email/verify", headers=_h(t), json={"code": code})
    assert res.status_code == 200, res.text
    sent.clear()

    res = await client.post("/api/v1/me/export/email", headers=_h(t))
    assert res.status_code == 202 and res.json()["sent_to"] == "sam@example.com"
    [msg] = sent
    assert msg["To"] == "sam@example.com"
    [attachment] = list(msg.iter_attachments())
    assert attachment.get_filename().startswith("personal-ai-agent-export-")
    assert json.loads(attachment.get_content())["account"]["email"] == "sam@example.com"


async def test_delete_account_needs_confirmation_and_removes_everything(
        client: AsyncClient, db_session_factory, monkeypatch) -> None:
    disconnected: list[str] = []

    async def fake_disconnect(db, user_id, service):  # noqa: ANN001, ANN202
        disconnected.append(service)
        conn = await db.scalar(select(Connection).where(Connection.owner_user_id == user_id,
                                                        Connection.service == service))
        await db.delete(conn)
        await db.commit()
        return True

    monkeypatch.setattr(account.connections, "disconnect", fake_disconnect)
    t = await _register(client)
    keep = await _register(client, "keep@example.com")
    await client.post("/api/v1/tasks", headers=_h(t), json={"title": "Mine"})
    await client.post("/api/v1/tasks", headers=_h(keep), json={"title": "Theirs"})
    me = (await client.get("/api/v1/me", headers=_h(t))).json()
    async with db_session_factory() as db:
        db.add(Connection(owner_user_id=me["id"], provider="google", service="gmail",
                          token_ciphertext="x"))
        await db.commit()

    url = "/api/v1/me/delete"
    assert (await client.post(url, headers=_h(t), json={"confirm_email": "wrong@example.com",
                                                         "password": PASSWORD})).status_code == 422
    assert (await client.post(url, headers=_h(t), json={"confirm_email": "sam@example.com"})
            ).status_code == 403
    assert (await client.post(url, headers=_h(t), json={"confirm_email": "SAM@example.com",
                                                         "password": "wrong-password-1"})
            ).status_code == 403
    res = await client.post(url, headers=_h(t), json={"confirm_email": "SAM@example.com",
                                                      "password": PASSWORD})
    assert res.status_code == 204
    assert disconnected == ["gmail"]

    async with db_session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(User)) == 1
        assert [x.title for x in (await db.scalars(select(Task))).all()] == ["Theirs"]
    assert (await client.get("/api/v1/me", headers=_h(t))).status_code == 401
    refresh = await client.post("/api/v1/auth/refresh", json={"refresh_token": t["refresh"]})
    assert refresh.status_code == 401
    # The email is free again.
    await _register(client, "sam@example.com")


async def test_an_account_without_a_password_needs_a_recent_sign_in_to_delete(
        client: AsyncClient, db_session_factory) -> None:
    from datetime import timedelta  # noqa: PLC0415

    from sqlalchemy import update  # noqa: PLC0415

    from app.models import AuthSession  # noqa: PLC0415
    res = await client.post("/api/v1/auth/dev-login", json={"email": "gil@example.com"})
    h = {"Authorization": f"Bearer {res.json()['access_token']}"}
    body = {"confirm_email": "gil@example.com"}
    # Signed in 20 minutes ago (say, a phone left unlocked): sign in again first.
    async with db_session_factory() as db:
        await db.execute(update(AuthSession).values(
            created_at=func.now() - timedelta(minutes=20)))
        await db.commit()
    late = await client.post("/api/v1/me/delete", headers=h, json=body)
    assert late.status_code == 403 and "sign in again" in late.json()["detail"]

    fresh = await client.post("/api/v1/auth/dev-login", json={"email": "gil@example.com"})
    h = {"Authorization": f"Bearer {fresh.json()['access_token']}"}
    assert (await client.post("/api/v1/me/delete", headers=h, json=body)).status_code == 204


def test_django_style_email_settings() -> None:
    """EMAIL_* names (as in a Django .env) configure the same SMTP settings."""
    s = Settings(_env_file=None, EMAIL_HOST="smtp.gmail.com", EMAIL_PORT="587",
                 EMAIL_HOST_USER="me@example.com", EMAIL_HOST_PASSWORD="abcd efgh ijkl mnop",
                 EMAIL_USE_TLS="True", EMAIL_USE_SSL="False", EMAIL_TIMEOUT="20",
                 DEFAULT_FROM_EMAIL="me@example.com")
    assert (s.smtp_host, s.smtp_port, s.smtp_username) == ("smtp.gmail.com", 587, "me@example.com")
    assert s.smtp_password == "abcdefghijklmnop"
    assert s.smtp_starttls and not s.smtp_ssl and s.smtp_timeout == 20
    assert s.smtp_from == "Personal AI Agent <me@example.com>"


async def test_old_personal_data_is_pruned(client: AsyncClient, db_session_factory) -> None:
    from datetime import UTC, datetime, timedelta  # noqa: PLC0415

    from app.models import AuditLog, Notification, OAuthState, User  # noqa: PLC0415
    from app.services import retention  # noqa: PLC0415
    await client.post("/api/v1/auth/dev-login", json={"email": "old@example.com"})
    now = datetime.now(UTC)
    async with db_session_factory() as db:
        uid = (await db.scalar(select(User))).id
        old, recent = now - timedelta(days=120), now - timedelta(days=5)
        db.add_all([
            Notification(owner_user_id=uid, source_agent="health", title="Metformin 8:00",
                         status="sent", created_at=old),
            Notification(owner_user_id=uid, source_agent="task", title="Recent", status="sent",
                         created_at=recent),
            Notification(owner_user_id=uid, source_agent="task", title="Still pending",
                         status="pending", created_at=old),
            OAuthState(state_hash="h" * 64, user_id=uid, provider="google", service="gmail",
                       code_verifier="v", return_to="/", expires_at=now - timedelta(days=2)),
            AuditLog(owner_user_id=uid, actor="user", action="old",
                     created_at=now - timedelta(days=400)),
        ])
        await db.commit()
    retention._last_run.clear()
    async with db_session_factory() as db:
        assert await retention.prune(db, now) >= 3
        titles = set(await db.scalars(select(Notification.title)))
        assert titles == {"Recent", "Still pending"}
        assert await db.scalar(select(func.count()).select_from(OAuthState)) == 0
        assert await db.scalar(select(func.count()).select_from(AuditLog)
                               .where(AuditLog.action == "old")) == 0
        assert await retention.prune(db, now) == 0  # not again for a while
