"""Email + password accounts."""

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.auth import google_oidc
from app.auth.google_oidc import GoogleIdentity
from app.auth.passwords import PasswordPolicyError, check_policy
from app.models import User

GOOD = "lisbon-trip-2026"


async def _register(client: AsyncClient, email: str = "priya@example.com",
                    password: str = GOOD, name: str = "Priya"):  # noqa: ANN202
    return await client.post("/api/v1/auth/register",
                             json={"email": email, "password": password, "display_name": name})


@pytest.mark.parametrize(("password", "message"), [
    ("short1", "at least 10"),
    ("password123", "too easy"),
    ("aaaaaaaaaa1", "too easy"),
    ("onlyletterslong", "Mix letters"),
    ("priya@example.com", "email"),
])
def test_password_policy(password: str, message: str) -> None:
    with pytest.raises(PasswordPolicyError, match=message):
        check_policy(password, "priya@example.com")


async def test_register_login_and_me(client: AsyncClient, db_session_factory) -> None:
    res = await _register(client)
    assert res.status_code == 201, res.text
    assert res.json()["user"]["email"] == "priya@example.com"

    login = await client.post("/api/v1/auth/login",
                              json={"email": "PRIYA@example.com", "password": GOOD})
    assert login.status_code == 200
    me = await client.get("/api/v1/me",
                          headers={"Authorization": f"Bearer {login.json()['access_token']}"})
    assert me.json()["display_name"] == "Priya"

    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.password_hash.is_not(None)))
        assert user.password_hash.startswith("$argon2id$") and GOOD not in user.password_hash
        assert user.password_changed_at is not None


async def test_wrong_password_and_unknown_email_look_the_same(client: AsyncClient) -> None:
    await _register(client)
    wrong = await client.post("/api/v1/auth/login",
                              json={"email": "priya@example.com", "password": "nope-nope-1"})
    unknown = await client.post("/api/v1/auth/login",
                                json={"email": "nobody@example.com", "password": GOOD})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"detail": "Email or password is incorrect"}


async def test_lockout_after_five_failures(client: AsyncClient) -> None:
    await _register(client)
    for _ in range(5):
        await client.post("/api/v1/auth/login",
                          json={"email": "priya@example.com", "password": "wrong-pass-1"})
    locked = await client.post("/api/v1/auth/login",
                               json={"email": "priya@example.com", "password": GOOD})
    assert locked.status_code == 401 and "Too many attempts" in locked.json()["detail"]
    # A wrong password on a locked account looks like any failed sign-in: no hint the
    # account exists.
    probe = await client.post("/api/v1/auth/login",
                              json={"email": "priya@example.com", "password": "wrong-pass-2"})
    assert probe.json() == {"detail": "Email or password is incorrect"}


async def test_duplicate_and_weak_registration(client: AsyncClient) -> None:
    await _register(client)
    dup = await _register(client, email="Priya@Example.com")
    assert dup.status_code == 409
    weak = await _register(client, email="sam@example.com", password="password123")
    assert weak.status_code == 422


async def test_cannot_preregister_a_google_users_email(client: AsyncClient, monkeypatch) -> None:
    async def fake_verify(raw: str, audience: str) -> GoogleIdentity:
        return GoogleIdentity("google-sub-9", "alex@gmail.com", True, "Alex", None)

    monkeypatch.setattr(google_oidc, "verify_google_id_token", fake_verify)
    await client.post("/api/v1/auth/google", json={"id_token": "x" * 30})
    res = await _register(client, email="alex@gmail.com")
    assert res.status_code == 409


async def test_change_password_signs_out_other_devices(client: AsyncClient) -> None:
    phone = (await _register(client)).json()
    laptop = (await client.post("/api/v1/auth/login",
                                json={"email": "priya@example.com", "password": GOOD})).json()
    h = {"Authorization": f"Bearer {phone['access_token']}"}

    bad = await client.post("/api/v1/auth/password", headers=h,
                            json={"current_password": "wrong-pass-1",
                                  "new_password": "new-pass-2026"})
    assert bad.status_code == 403
    ok = await client.post("/api/v1/auth/password", headers=h,
                           json={"current_password": GOOD, "new_password": "new-pass-2026"})
    assert ok.status_code == 204

    assert (await client.get("/api/v1/me", headers=h)).status_code == 200
    other = {"Authorization": f"Bearer {laptop['access_token']}"}
    assert (await client.get("/api/v1/me", headers=other)).status_code == 401
    old = await client.post("/api/v1/auth/login",
                            json={"email": "priya@example.com", "password": GOOD})
    assert old.status_code == 401


async def test_sign_out_works_after_the_access_token_expired(client: AsyncClient) -> None:
    pair = (await _register(client)).json()
    # An idle app: no usable access token, only the refresh token.
    res = await client.post("/api/v1/auth/logout", headers={"Authorization": "Bearer expired"},
                            json={"refresh_token": pair["refresh_token"]})
    assert res.status_code == 204
    again = await client.post("/api/v1/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert again.status_code == 401
    # The old access token is dead too: its session was ended.
    me = await client.get("/api/v1/me", headers={"Authorization": f"Bearer {pair['access_token']}"})
    assert me.status_code == 401


async def test_web_sign_out_with_only_the_cookie_clears_it(client: AsyncClient) -> None:
    web = {"X-Client": "web"}
    res = await client.post("/api/v1/auth/register", headers=web, json={
        "email": "priya@example.com", "password": GOOD, "display_name": "Priya"})
    assert res.status_code == 201
    out = await client.post("/api/v1/auth/logout", headers=web)
    assert out.status_code == 204
    assert "max-age=0" in out.headers.get("set-cookie", "").lower() \
        or "expires=" in out.headers.get("set-cookie", "").lower()
    assert (await client.post("/api/v1/auth/refresh", headers=web)).status_code == 401
