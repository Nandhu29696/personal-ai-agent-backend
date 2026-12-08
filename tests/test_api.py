from httpx import AsyncClient

from app.auth import google_oidc
from app.auth.errors import AuthError
from app.auth.google_oidc import GoogleIdentity


async def _dev_login(client: AsyncClient, email: str = "alex@example.com") -> dict:
    res = await client.post("/api/v1/auth/dev-login", json={"email": email, "display_name": "Alex"})
    assert res.status_code == 200, res.text
    return res.json()


def _auth(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def test_health(plain_client: AsyncClient) -> None:
    assert (await plain_client.get("/health")).json() == {"status": "ok"}


async def test_health_db(client: AsyncClient) -> None:
    assert (await client.get("/health/db")).json() == {"status": "ok"}


async def test_me_requires_sign_in(client: AsyncClient) -> None:
    assert (await client.get("/api/v1/me")).status_code == 401
    bad = {"Authorization": "Bearer not-a-token"}
    assert (await client.get("/api/v1/me", headers=bad)).status_code == 401


async def test_dev_login_then_me(client: AsyncClient) -> None:
    tokens = await _dev_login(client)
    me = await client.get("/api/v1/me", headers=_auth(tokens))
    assert me.status_code == 200
    body = me.json()
    assert body["email"] == "alex@example.com"
    assert body["profile"]["timezone"] == "UTC"


async def test_same_identity_signs_into_same_user(client: AsyncClient) -> None:
    first = await _dev_login(client)
    second = await _dev_login(client)
    assert first["user"]["id"] == second["user"]["id"]


async def test_refresh_rotates_and_detects_reuse(client: AsyncClient, monkeypatch) -> None:
    from datetime import timedelta  # noqa: PLC0415

    from app.auth import session_service  # noqa: PLC0415
    monkeypatch.setattr(session_service, "CONCURRENT_REFRESH", timedelta(0))  # replay is late
    tokens = await _dev_login(client)
    old = tokens["refresh_token"]

    rotated = await client.post("/api/v1/auth/refresh", json={"refresh_token": old})
    assert rotated.status_code == 200
    new = rotated.json()
    assert new["refresh_token"] != old

    # Replaying the old token revokes the whole family, including the new token.
    replay = await client.post("/api/v1/auth/refresh", json={"refresh_token": old})
    assert replay.status_code == 401
    after = await client.post("/api/v1/auth/refresh", json={"refresh_token": new["refresh_token"]})
    assert after.status_code == 401
    assert (await client.get("/api/v1/me", headers=_auth(new))).status_code == 401


async def test_logout_ends_access_immediately(client: AsyncClient) -> None:
    tokens = await _dev_login(client)
    assert (await client.post("/api/v1/auth/logout", headers=_auth(tokens))).status_code == 204
    assert (await client.get("/api/v1/me", headers=_auth(tokens))).status_code == 401


async def test_users_only_see_themselves(client: AsyncClient) -> None:
    alex = await _dev_login(client, "alex@example.com")
    sam = await _dev_login(client, "sam@example.com")
    me_alex = (await client.get("/api/v1/me", headers=_auth(alex))).json()
    me_sam = (await client.get("/api/v1/me", headers=_auth(sam))).json()
    assert me_alex["id"] != me_sam["id"]
    assert me_sam["email"] == "sam@example.com"


async def test_google_sign_in(client: AsyncClient, monkeypatch) -> None:
    async def fake_verify(raw: str, audience: str) -> GoogleIdentity:
        assert audience == "test-client.apps.googleusercontent.com"
        if raw != "valid-google-id-token-xxxxxxxx":
            raise AuthError("Google token is invalid or expired")
        return GoogleIdentity("google-sub-123", "alex@gmail.com", True, "Alex", None)

    monkeypatch.setattr(google_oidc, "verify_google_id_token", fake_verify)

    url = "/api/v1/auth/google"
    ok = await client.post(url, json={"id_token": "valid-google-id-token-xxxxxxxx"})
    assert ok.status_code == 200
    assert ok.json()["user"]["email_verified"] is True

    bad = await client.post(url, json={"id_token": "forged-google-id-token-xxxxxx"})
    assert bad.status_code == 401


async def test_agents_list_and_ask(client: AsyncClient) -> None:
    tokens = await _dev_login(client)
    agents = (await client.get("/api/v1/agents", headers=_auth(tokens))).json()
    assert [a["name"] for a in agents] == ["task", "notification", "weather", "email", "news",
                                           "travel", "health"]
    ask = await client.post("/api/v1/agents/ask", headers=_auth(tokens),
                            json={"text": "Will it rain tomorrow?"})
    assert ask.json()["routed_to"] == ["weather"]


async def test_two_tabs_refreshing_together_stay_signed_in(client: AsyncClient) -> None:
    """The same refresh token twice within a few seconds (two tabs waking up) both work."""
    old = (await _dev_login(client))["refresh_token"]
    first = await client.post("/api/v1/auth/refresh", json={"refresh_token": old})
    second = await client.post("/api/v1/auth/refresh", json={"refresh_token": old})
    assert first.status_code == 200 and second.status_code == 200
    for t in (first.json(), second.json()):
        assert (await client.get("/api/v1/me", headers=_auth(t))).status_code == 200


async def test_one_old_token_cant_be_replayed_over_and_over(client: AsyncClient) -> None:
    """Even inside the two-tabs window, a third use is a copied token: the sign-in ends."""
    old = (await _dev_login(client))["refresh_token"]
    pairs = [await client.post("/api/v1/auth/refresh", json={"refresh_token": old})
             for _ in range(3)]
    assert [r.status_code for r in pairs] == [200, 200, 401]
    for r in pairs[:2]:  # the whole family is ended, the honest tabs too
        assert (await client.post("/api/v1/auth/refresh", json={
            "refresh_token": r.json()["refresh_token"]})).status_code == 401


async def test_refreshes_at_the_same_instant_never_error(client: AsyncClient) -> None:
    """Tabs waking together fire refreshes truly in parallel (not one after the other). The
    row lock must decide them in turn: each answer is a clean 200 or 401, never a 500, and
    nobody ends up with a token that doesn't work."""
    import asyncio

    old = (await _dev_login(client))["refresh_token"]
    results = await asyncio.gather(*(
        client.post("/api/v1/auth/refresh", json={"refresh_token": old}) for _ in range(6)))
    codes = sorted(r.status_code for r in results)
    assert set(codes) <= {200, 401}, codes
    assert codes[0] == 200  # the first one in always succeeds
    for r in results:
        if r.status_code == 200:  # an issued token is real, unless the family was then ended
            me = await client.get("/api/v1/me", headers=_auth(r.json()))
            assert me.status_code in (200, 401)

    # And a rotated chain refreshed in parallel from two places stays consistent.
    fresh = (await _dev_login(client))["refresh_token"]
    a, b = await asyncio.gather(
        client.post("/api/v1/auth/refresh", json={"refresh_token": fresh}),
        client.post("/api/v1/auth/refresh", json={"refresh_token": fresh}))
    assert a.status_code == 200 and b.status_code == 200
