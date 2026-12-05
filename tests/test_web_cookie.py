"""Web sign-in keeps the refresh token in an httpOnly cookie; the phone flow is unchanged."""

from httpx import AsyncClient

from app.core.config import get_settings

WEB = {"X-Client": "web"}
PASSWORD = "correct-horse-42"
COOKIE = "paa_refresh"


async def _register(client: AsyncClient, headers: dict | None = None,
                    email: str = "sam@example.com"):
    return await client.post("/api/v1/auth/register", headers=headers or {}, json={
        "email": email, "password": PASSWORD, "display_name": "Sam"})


def _set_cookie(res) -> str:  # noqa: ANN001
    return "; ".join(v for k, v in res.headers.multi_items() if k.lower() == "set-cookie")


async def test_phone_flow_unchanged(client: AsyncClient) -> None:
    res = await _register(client)
    assert res.status_code == 201
    assert len(res.json()["refresh_token"]) > 20
    assert COOKIE not in _set_cookie(res)
    again = await client.post("/api/v1/auth/refresh",
                              json={"refresh_token": res.json()["refresh_token"]})
    assert again.status_code == 200 and again.json()["refresh_token"]


async def test_web_gets_an_httponly_cookie_not_a_token(client: AsyncClient, monkeypatch) -> None:
    res = await _register(client, WEB)
    assert res.status_code == 201
    assert res.json()["refresh_token"] is None and res.json()["access_token"]
    header = _set_cookie(res).lower()
    assert f"{COOKIE}=" in header
    for part in ("httponly", "samesite=strict", "path=/api/v1/auth", "max-age="):
        assert part in header
    assert "secure" not in header  # plain http on a developer machine

    # Refresh reads the cookie (no body) and rotates it.
    first = client.cookies.get(COOKIE)
    refreshed = await client.post("/api/v1/auth/refresh", headers=WEB)
    assert refreshed.status_code == 200 and refreshed.json()["refresh_token"] is None
    assert client.cookies.get(COOKIE) not in (None, first)

    # Reusing the old cookie (after the few seconds two tabs may overlap) is treated as
    # theft: 401 and the cookie is cleared.
    from datetime import timedelta  # noqa: PLC0415

    from app.auth import session_service  # noqa: PLC0415
    monkeypatch.setattr(session_service, "CONCURRENT_REFRESH", timedelta(0))
    client.cookies.set(COOKIE, first, path="/api/v1/auth")
    reused = await client.post("/api/v1/auth/refresh", headers=WEB)
    assert reused.status_code == 401
    assert f'{COOKIE}=""' in _set_cookie(reused) or "max-age=0" in _set_cookie(reused).lower()


async def test_cookie_alone_is_not_enough(client: AsyncClient) -> None:
    """Without the X-Client header (which other sites can't add), the cookie is ignored."""
    await _register(client, WEB)
    assert client.cookies.get(COOKIE)
    res = await client.post("/api/v1/auth/refresh")
    assert res.status_code == 401


async def test_logout_clears_the_cookie(client: AsyncClient) -> None:
    res = await _register(client, WEB)
    h = {"Authorization": f"Bearer {res.json()['access_token']}", **WEB}
    out = await client.post("/api/v1/auth/logout", headers=h)
    assert out.status_code == 204
    assert "max-age=0" in _set_cookie(out).lower() or f'{COOKIE}=""' in _set_cookie(out)
    assert (await client.post("/api/v1/auth/refresh", headers=WEB)).status_code == 401


async def test_cookie_is_secure_on_servers(client: AsyncClient, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "app_env", "production")
    res = await _register(client, WEB, "prod@example.com")
    assert "secure" in _set_cookie(res).lower()


async def test_cors_allows_the_web_header(client: AsyncClient) -> None:
    res = await client.options("/api/v1/auth/refresh", headers={
        "Origin": "http://localhost:8081", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-client, content-type"})
    if get_settings().cors_allowed_origins:
        assert res.status_code == 200
        assert "x-client" in res.headers.get("access-control-allow-headers", "").lower()
        assert res.headers.get("access-control-allow-credentials") == "true"
