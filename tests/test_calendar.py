"""Google Calendar connection (Phase 1 step 1.3). Google is replaced by an httpx MockTransport."""

import base64
import hashlib
import uuid
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core import crypto
from app.integrations import connections, google
from app.models import Connection

CAL_SCOPE = "https://www.googleapis.com/auth/calendar.events.readonly"


class FakeGoogle:
    def __init__(self) -> None:
        self.scope = f"openid email {CAL_SCOPE}"
        self.refresh_fails = False
        self.calendar_401_once = False
        self.calendar_api_disabled = False
        self.connected_email = "alex@example.com"
        self.revoked: list[str] = []
        self.refreshes = 0
        self.verifiers: list[str] = []
        self.token_counter = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(google.TOKEN_URL):
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                self.verifiers.append(form["code_verifier"][0])
                return httpx.Response(200, json={
                    "access_token": "at-initial", "expires_in": 3600,
                    "refresh_token": "rt-secret-value", "scope": self.scope})
            self.refreshes += 1
            if self.refresh_fails:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.token_counter += 1
            return httpx.Response(200, json={"access_token": f"at-{self.token_counter}",
                                             "expires_in": 3600, "scope": CAL_SCOPE})
        if url.startswith(google.REVOKE_URL):
            self.revoked.append(parse_qs(request.content.decode())["token"][0])
            return httpx.Response(200)
        if url.startswith(google.USERINFO_URL):
            return httpx.Response(200, json={
                "email": self.connected_email, "email_verified": True})
        if url.startswith(google.CALENDAR_EVENTS_URL):
            if self.calendar_api_disabled:
                return httpx.Response(403, json={"error": {
                    "errors": [{"reason": "accessNotConfigured"}]}})
            if self.calendar_401_once:
                self.calendar_401_once = False
                return httpx.Response(401)
            return httpx.Response(200, json={"items": [
                {"id": "e1", "summary": "Family video call", "status": "confirmed",
                 "start": {"dateTime": "2026-11-29T10:00:00Z"},
                 "end": {"dateTime": "2026-11-29T10:30:00Z"}},
                {"id": "e2", "summary": "Bank holiday", "start": {"date": "2026-11-29"},
                 "end": {"date": "2026-11-30"}},
                {"id": "e3", "summary": "Cancelled lunch", "status": "cancelled",
                 "start": {"dateTime": "2026-11-29T12:00:00Z"},
                 "end": {"dateTime": "2026-11-29T13:00:00Z"}},
            ]})
        return httpx.Response(404)


@pytest.fixture
def fake_google(monkeypatch) -> FakeGoogle:
    fake = FakeGoogle()
    monkeypatch.setattr(google, "transport", httpx.MockTransport(fake.handler))
    return fake


async def _login(client: AsyncClient, email: str = "alex@example.com") -> dict:
    res = await client.post("/api/v1/auth/dev-login", json={"email": email})
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


async def _start(client: AsyncClient, h: dict) -> dict[str, str]:
    res = await client.post("/api/v1/integrations/google/calendar/connect", headers=h,
                            json={"return_to": "personalaiagent://integrations"})
    assert res.status_code == 200, res.text
    q = parse_qs(urlparse(res.json()["authorization_url"]).query)
    return {k: v[0] for k, v in q.items()}


async def finish(client: AsyncClient, h: dict, location: str) -> str:
    """The app's part after Google's redirect: confirm with the one-time `finish` code (as
    the signed-in user). Returns the outcome as the old redirect link read."""
    q = parse_qs(urlparse(location).query)
    if q.get("status") != ["confirm"]:
        return location
    res = await client.post("/api/v1/integrations/google/finish", headers=h,
                            json={"finish": q["finish"][0]})
    assert res.status_code == 200, res.text
    out = res.json()
    params = {"status": out["status"], **({"reason": out["reason"]} if out["reason"] else {}),
              "service": out["service"]}
    return location.split("?")[0] + "?" + urlencode(params)


async def _connect(client: AsyncClient, h: dict) -> str:
    params = await _start(client, h)
    return await _connect_with(client, params, h)


async def test_authorization_url_asks_for_least_privilege(client: AsyncClient) -> None:
    h = await _login(client)
    q = await _start(client, h)
    assert q["scope"] == f"openid email {CAL_SCOPE}"
    assert q["access_type"] == "offline" and q["code_challenge_method"] == "S256"
    assert q["client_id"] == "test-client.apps.googleusercontent.com"
    assert len(q["state"]) >= 40


async def test_return_link_must_be_the_app(client: AsyncClient) -> None:
    h = await _login(client)
    res = await client.post("/api/v1/integrations/google/calendar/connect", headers=h,
                            json={"return_to": "https://evil.example/steal"})
    assert res.status_code == 422


async def test_connect_stores_tokens_encrypted(
    client: AsyncClient, fake_google: FakeGoogle, db_session_factory
) -> None:
    h = await _login(client)
    params = await _start(client, h)
    location = await _connect_with(client, params, h)
    assert location == "personalaiagent://integrations?status=connected&service=calendar"

    # PKCE: the verifier sent to Google matches the challenge in the authorisation URL.
    verifier = fake_google.verifiers[0]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    assert challenge.decode().rstrip("=") == params["code_challenge"]

    listing = (await client.get("/api/v1/integrations", headers=h)).json()
    assert listing[0]["status"] == "active"
    assert listing[0]["connected_email"] == "alex@example.com"
    assert "https://www.googleapis.com/auth/calendar.events.readonly" in \
        listing[0]["granted_scopes"]
    async with db_session_factory() as db:
        conn = await db.scalar(select(Connection))
        assert "rt-secret-value" not in conn.token_ciphertext
        assert conn.token_ciphertext.startswith("v1:")


async def test_connected_calendar_email_can_differ_from_owner_email(
    client: AsyncClient, fake_google: FakeGoogle
) -> None:
    h = await _login(client, "owner@example.com")
    fake_google.connected_email = "shared-calendar@example.com"
    await _connect(client, h)

    integrations = (await client.get("/api/v1/integrations", headers=h)).json()
    calendar = next(item for item in integrations if item["service"] == "calendar")
    assert calendar["connected_email"] == "shared-calendar@example.com"


async def _connect_with(client: AsyncClient, params: dict[str, str], h: dict) -> str:
    res = await client.get("/api/v1/integrations/google/callback",
                           params={"state": params["state"], "code": "good-code"})
    assert res.status_code == 302, res.text
    return await finish(client, h, res.headers["location"])


async def test_state_is_single_use(client: AsyncClient, fake_google: FakeGoogle) -> None:
    h = await _login(client)
    params = await _start(client, h)
    await _connect_with(client, params, h)
    replay = await client.get("/api/v1/integrations/google/callback",
                              params={"state": params["state"], "code": "good-code"})
    assert replay.status_code == 400
    unknown = await client.get("/api/v1/integrations/google/callback",
                               params={"state": "made-up", "code": "x"})
    assert unknown.status_code == 400


async def test_google_access_denied_is_not_reported_as_user_cancellation(
    client: AsyncClient, fake_google: FakeGoogle
) -> None:
    h = await _login(client)
    params = await _start(client, h)
    res = await client.get("/api/v1/integrations/google/callback",
                           params={"state": params["state"], "error": "access_denied"})
    assert res.headers["location"] == (
        "personalaiagent://integrations?status=error&reason=access_denied&service=calendar")


async def test_missing_google_code_without_error_is_cancellation(
    client: AsyncClient, fake_google: FakeGoogle
) -> None:
    h = await _login(client)
    params = await _start(client, h)
    res = await client.get("/api/v1/integrations/google/callback",
                           params={"state": params["state"]})
    assert res.headers["location"] == (
        "personalaiagent://integrations?status=cancelled&service=calendar")


async def test_missing_permission_is_refused_and_revoked(
    client: AsyncClient, fake_google: FakeGoogle
) -> None:
    fake_google.scope = "openid email"
    h = await _login(client)
    location = await _connect(client, h)
    assert "reason=permission_not_granted" in location
    assert fake_google.revoked == ["rt-secret-value"]
    listing = (await client.get("/api/v1/integrations", headers=h)).json()
    assert listing[0]["status"] == "not_connected"


async def test_agenda_includes_todays_events(client: AsyncClient, fake_google: FakeGoogle) -> None:
    h = await _login(client)
    before = (await client.get("/api/v1/agenda", headers=h)).json()
    assert before["calendar_status"] == "not_connected" and before["events"] == []

    await _connect(client, h)
    agenda = (await client.get("/api/v1/agenda", headers=h)).json()
    assert agenda["calendar_status"] == "connected"
    assert [e["title"] for e in agenda["events"]] == ["Family video call", "Bank holiday"]
    assert agenda["events"][1]["all_day"] is True

    ask = (await client.post("/api/v1/agents/ask", headers=h,
                             json={"text": "what's on my schedule today?"})).json()
    assert "2 calendar events" in ask["results"][0]["summary"]


async def test_disabled_calendar_api_does_not_disconnect_account(
    client: AsyncClient, fake_google: FakeGoogle
) -> None:
    h = await _login(client)
    await _connect(client, h)
    fake_google.calendar_api_disabled = True

    agenda = (await client.get("/api/v1/agenda", headers=h)).json()
    assert agenda["calendar_status"] == "error"
    listing = (await client.get("/api/v1/integrations", headers=h)).json()
    calendar = next(item for item in listing if item["service"] == "calendar")
    assert calendar["status"] == "active"
    assert "Enable the Google Calendar API" in calendar["last_error"]

    fake_google.calendar_api_disabled = False
    recovered = (await client.get("/api/v1/agenda", headers=h)).json()
    assert recovered["calendar_status"] == "connected"
    listing = (await client.get("/api/v1/integrations", headers=h)).json()
    calendar = next(item for item in listing if item["service"] == "calendar")
    assert calendar["last_error"] is None


async def test_rejected_access_token_is_refreshed_once(
    client: AsyncClient, fake_google: FakeGoogle
) -> None:
    h = await _login(client)
    await _connect(client, h)
    fake_google.calendar_401_once = True
    agenda = (await client.get("/api/v1/agenda", headers=h)).json()
    assert agenda["calendar_status"] == "connected" and fake_google.refreshes == 1


async def test_revoked_access_needs_reconnect_and_agenda_still_loads(
    client: AsyncClient, fake_google: FakeGoogle, db_session_factory
) -> None:
    h = await _login(client)
    await _connect(client, h)
    async with db_session_factory() as db:  # make the stored access token expired
        conn = await db.scalar(select(Connection))
        aad = f"{conn.owner_user_id}:google:calendar"
        conn.token_ciphertext = crypto.encrypt(
            '{"access_token": "old", "expires_at": 0, "refresh_token": "rt-secret-value"}', aad)
        await db.commit()
    fake_google.refresh_fails = True
    await client.post("/api/v1/tasks", headers=h, json={"title": "Still here"})

    agenda = (await client.get("/api/v1/agenda", headers=h)).json()
    assert agenda["calendar_status"] == "needs_reauth"
    listing = (await client.get("/api/v1/integrations", headers=h)).json()
    assert listing[0]["status"] == "needs_reauth"
    someday = (await client.get("/api/v1/tasks?view=someday", headers=h)).json()
    assert someday[0]["title"] == "Still here"


async def test_disconnect_revokes_at_google(client: AsyncClient, fake_google: FakeGoogle) -> None:
    h = await _login(client)
    await _connect(client, h)
    res = await client.post("/api/v1/integrations/google/calendar/disconnect", headers=h)
    assert res.status_code == 204
    assert fake_google.revoked == ["rt-secret-value"]
    agenda = (await client.get("/api/v1/agenda", headers=h)).json()
    assert agenda["calendar_status"] == "not_connected"
    again = await client.post("/api/v1/integrations/google/calendar/disconnect", headers=h)
    assert again.status_code == 404


async def test_not_configured_server(client: AsyncClient, monkeypatch) -> None:
    monkeypatch.setattr(connections, "is_configured", lambda provider="google": False)
    h = await _login(client)
    res = await client.post("/api/v1/integrations/google/calendar/connect", headers=h, json={})
    assert res.status_code == 503
    listing = (await client.get("/api/v1/integrations", headers=h)).json()
    assert listing[0]["status"] == "not_configured"


def test_ciphertext_is_bound_to_its_owner() -> None:
    alex, sam = uuid.uuid4(), uuid.uuid4()
    sealed = crypto.encrypt("secret", f"{alex}:google:calendar")
    assert crypto.decrypt(sealed, f"{alex}:google:calendar") == "secret"
    with pytest.raises(crypto.CryptoError):
        crypto.decrypt(sealed, f"{sam}:google:calendar")


async def test_a_connection_finishes_only_for_who_started_it(
    client: AsyncClient, fake_google: FakeGoogle, db_session_factory
) -> None:
    """An attacker starts a connection and sends the consent link to a victim. The victim's
    browser comes back with the finish code, but only the attacker could confirm it, and
    the attacker never sees the code; the victim's app confirming it is refused."""
    attacker = await _login(client, "attacker@example.com")
    victim = await _login(client, "victim@example.com")
    params = await _start(client, attacker)
    res = await client.get("/api/v1/integrations/google/callback",
                           params={"state": params["state"], "code": "victims-consent"})
    assert "status=confirm" in res.headers["location"]
    assert fake_google.verifiers == []  # nothing exchanged with Google yet
    code = parse_qs(urlparse(res.headers["location"]).query)["finish"][0]

    refused = await client.post("/api/v1/integrations/google/finish", headers=victim,
                                json={"finish": code})
    assert refused.status_code == 403
    # Burned: the attacker can't finish it either.
    late = await client.post("/api/v1/integrations/google/finish", headers=attacker,
                             json={"finish": code})
    assert late.status_code == 410
    for h in (attacker, victim):
        listing = (await client.get("/api/v1/integrations", headers=h)).json()
        assert all(i["status"] == "not_connected" for i in listing)


async def test_finish_code_is_single_use(client: AsyncClient, fake_google: FakeGoogle) -> None:
    h = await _login(client)
    params = await _start(client, h)
    res = await client.get("/api/v1/integrations/google/callback",
                           params={"state": params["state"], "code": "good-code"})
    code = parse_qs(urlparse(res.headers["location"]).query)["finish"][0]
    first = await client.post("/api/v1/integrations/google/finish", headers=h,
                              json={"finish": code})
    assert first.json()["status"] == "connected"
    again = await client.post("/api/v1/integrations/google/finish", headers=h,
                              json={"finish": code})
    assert again.status_code == 410
