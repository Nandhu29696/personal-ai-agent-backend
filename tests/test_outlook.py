"""Outlook mail (Microsoft Graph): connecting, sync, summaries and drafts, alongside Gmail.
Microsoft's sign-in and Graph are replaced by an httpx MockTransport."""

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.core.config import get_settings
from app.email_agent.service import sync_due
from app.integrations import microsoft, outlook
from app.models import Connection, EmailSyncState, Notification
from tests.test_email import FakeGmail, _connect_and_sync, _login

CONV = "AAQkADAwATM0MDAAMS1+/ab==="  # Graph conversation ids can hold + / =
CONV2 = "AAQkADAwATM0MDAAMS1zzz="


def _graph_msg(mid: str, conv: str, name: str, addr: str, subject: str, preview: str, *,
               hours_ago: float = 2, read: bool = False, other: bool = False,
               draft: bool = False) -> dict:
    when = datetime.now(UTC) - timedelta(hours=hours_ago)
    return {"id": mid, "conversationId": conv,
            "from": {"emailAddress": {"name": name, "address": addr}},
            "toRecipients": [{"emailAddress": {"address": "alex@contoso.example"}}],
            "subject": subject, "bodyPreview": preview,
            "receivedDateTime": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "isRead": read,
            "isDraft": draft, "inferenceClassification": "other" if other else "focused",
            "internetMessageId": f"<{mid}@contoso.example>",
            "body": {"contentType": "text", "content": f"{preview}\n\nThanks, {name}"}}


class FakeMicrosoft:
    def __init__(self) -> None:
        self.inbox = [
            _graph_msg("o1", CONV, "Priya Shah", "priya@contoso.example", "Budget review",
                       "Could you check the Q3 numbers by Friday?"),
            _graph_msg("o2", CONV2, "Contoso IT", "it@contoso.example", "Password policy",
                       "Policy changes next week", other=True),
            _graph_msg("o3", CONV2, "Me", "alex@contoso.example", "Draft", "x", draft=True),
        ]
        self.scope = "https://graph.microsoft.com/Mail.ReadWrite https://graph.microsoft.com/User.Read"
        self.refresh_error: str | None = None
        self.forbid = False
        self.no_mailbox = False
        self.filters: list[str] = []  # the $filter of each inbox listing
        self.replies: list[tuple[str, dict]] = []  # (message id, body) of createReply
        self.urls: list[str] = []
        self.token_forms: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.urls.append(url)
        if url.startswith("https://login.microsoftonline.com/"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_forms.append(form)
            if form["grant_type"] == "authorization_code":
                return httpx.Response(200, json={"access_token": "mat", "expires_in": 3600,
                                                 "refresh_token": "mrt", "scope": self.scope})
            if self.refresh_error:
                return httpx.Response(400, json={"error": self.refresh_error})
            return httpx.Response(200, json={"access_token": "mat2", "expires_in": 3600,
                                             "refresh_token": "mrt2", "scope": self.scope})
        assert request.headers["Authorization"].startswith("Bearer mat")
        if self.forbid:
            return httpx.Response(403, json={"error": {"code": "ErrorAccessDenied"}})
        if self.no_mailbox and "/mailFolders/" in request.url.path:
            return httpx.Response(404, json={"error": {"code": "MailboxNotEnabledForRESTAPI"}})
        path = request.url.path
        if path == "/v1.0/me":
            return httpx.Response(200, json={"mail": None,
                                             "userPrincipalName": "Alex@Contoso.example"})
        if path == "/v1.0/me/mailFolders/inbox/messages":
            flt = request.url.params["$filter"]
            self.filters.append(flt)
            since = datetime.fromisoformat(flt.rsplit(" ", 1)[1].replace("Z", "+00:00"))
            items = [m for m in self.inbox
                     if datetime.fromisoformat(m["receivedDateTime"].replace("Z", "+00:00"))
                     >= since]
            return httpx.Response(200, json={"value": items})
        if path == "/v1.0/me/messages" and request.method == "GET":
            conv = request.url.params["$filter"].split("'", 1)[1].rsplit("'", 1)[0]
            conv = conv.replace("''", "'")
            return httpx.Response(200, json={"value": [m for m in self.inbox
                                                       if m["conversationId"] == conv]})
        if path.endswith("/createReply") and request.method == "POST":
            mid = path.split("/")[-2]
            self.replies.append((mid, json.loads(request.content)))
            return httpx.Response(201, json={"id": "odraft-1"})
        return httpx.Response(404, json={"error": {"code": "ResourceNotFound"}})


@pytest.fixture
def fake_ms(monkeypatch) -> FakeMicrosoft:
    fake = FakeMicrosoft()
    monkeypatch.setattr(microsoft, "transport", httpx.MockTransport(fake.handler))
    return fake


@pytest.fixture
def fake_gmail(monkeypatch) -> FakeGmail:
    from app.integrations import google
    fake = FakeGmail()
    monkeypatch.setattr(google, "transport", httpx.MockTransport(fake.handler))
    return fake


async def _start(client: AsyncClient, h: dict) -> dict[str, str]:
    res = await client.post("/api/v1/integrations/microsoft/outlook/connect", headers=h,
                            json={"return_to": "personalaiagent://integrations"})
    assert res.status_code == 200, res.text
    url = res.json()["authorization_url"]
    assert url.startswith("https://login.microsoftonline.com/common/oauth2/v2.0/authorize?")
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


async def _finish_ms(client: AsyncClient, h: dict, location: str) -> str:
    q = parse_qs(urlparse(location).query)
    if q.get("status") != ["confirm"]:
        return location
    res = await client.post("/api/v1/integrations/microsoft/finish", headers=h,
                            json={"finish": q["finish"][0]})
    assert res.status_code == 200, res.text
    return f"status={res.json()['status']}&reason={res.json()['reason']}"


async def _connect_outlook(client: AsyncClient, h: dict, db_session_factory) -> None:
    q = await _start(client, h)
    back = await client.get("/api/v1/integrations/microsoft/callback",
                            params={"state": q["state"], "code": "m-code"})
    assert "status=connected" in await _finish_ms(client, h, back.headers["location"])
    async with db_session_factory() as db:
        await sync_due(db, datetime.now(UTC))


# ---------- connecting ----------

async def test_consent_asks_for_mail_but_never_send(client: AsyncClient, fake_ms) -> None:
    h = await _login(client)
    q = await _start(client, h)
    assert q["scope"].split() == ["offline_access", "User.Read", "Mail.ReadWrite"]
    assert "Mail.Send" not in q["scope"]
    assert q["code_challenge_method"] == "S256" and q["response_mode"] == "query"
    assert q["client_id"] == "test-microsoft-client"
    assert q["redirect_uri"].endswith("/api/v1/integrations/microsoft/callback")


async def test_connect_outlook_and_sync(client: AsyncClient, fake_ms: FakeMicrosoft,
                                        db_session_factory) -> None:
    h = await _login(client)
    await _connect_outlook(client, h, db_session_factory)
    listing = {i["service"]: i for i in
               (await client.get("/api/v1/integrations", headers=h)).json()}
    assert listing["outlook"]["provider"] == "microsoft"
    assert listing["outlook"]["status"] == "active"
    # Personal accounts may have no `mail`: the sign-in name is the address.
    assert listing["outlook"]["connected_email"] == "alex@contoso.example"
    assert listing["gmail"]["status"] == "not_connected"
    # PKCE went with the code, and the tokens are stored encrypted only.
    assert fake_ms.token_forms[0]["code_verifier"]
    async with db_session_factory() as db:
        conn = await db.scalar(select(Connection).where(Connection.service == "outlook"))
        assert "mrt" not in conn.token_ciphertext and "mat" not in conn.token_ciphertext

    overview = (await client.get("/api/v1/email/overview", headers=h)).json()
    assert overview["status"] == "active"
    assert overview["counts"]["needs_reply"] == 1 and overview["counts"]["updates"] == 1
    assert [m["service"] for m in overview["mailboxes"]] == ["outlook"]
    msgs = (await client.get("/api/v1/email/messages", headers=h)).json()
    assert {m["gmail_id"] for m in msgs} == {"o1", "o2"}  # the draft is left out
    first = next(m for m in msgs if m["gmail_id"] == "o1")
    assert first["source"] == "outlook" and first["from_name"] == "Priya Shah"
    assert first["is_unread"] is True
    assert first["thread_id"] == outlook.thread_key(CONV)
    assert "/" not in first["thread_id"] and "+" not in first["thread_id"]
    async with db_session_factory() as db:  # the first sync never notifies
        assert await db.scalar(select(func.count()).select_from(Notification)) == 0


async def test_later_checks_ask_only_for_new_mail_and_notify(
    client: AsyncClient, fake_ms: FakeMicrosoft, db_session_factory
) -> None:
    h = await _login(client)
    await _connect_outlook(client, h, db_session_factory)
    await client.get("/api/v1/email/messages", headers=h)  # opening the page reads the inbox
    first_filter = fake_ms.filters[-1]
    async with db_session_factory() as db:  # the last look was an hour ago
        state = await db.scalar(select(EmailSyncState))
        state.last_sync_at = datetime.now(UTC) - timedelta(hours=1)
        await db.commit()
    fake_ms.inbox.append(_graph_msg("o4", "conv-4", "Sam Lee", "sam@contoso.example",
                                    "Lunch?", "Are you free on Thursday?", hours_ago=0))
    async with db_session_factory() as db:
        assert await sync_due(db, datetime.now(UTC)) == 1
    # The check starts near the last look, not at the start of the whole window.
    later = datetime.fromisoformat(fake_ms.filters[-1].rsplit(" ", 1)[1].replace("Z", "+00:00"))
    first = datetime.fromisoformat(first_filter.rsplit(" ", 1)[1].replace("Z", "+00:00"))
    assert later - first > timedelta(days=1)
    async with db_session_factory() as db:
        note = await db.scalar(select(Notification))
        assert note is not None and note.title.startswith("Sam Lee: Lunch?")
        state = await db.scalar(select(EmailSyncState))
        assert state.last_error is None


async def test_gmail_and_outlook_together(
    client: AsyncClient, fake_ms: FakeMicrosoft, fake_gmail: FakeGmail, db_session_factory
) -> None:
    h = await _login(client)
    await _connect_and_sync(client, h, db_session_factory)
    await _connect_outlook(client, h, db_session_factory)
    overview = (await client.get("/api/v1/email/overview", headers=h)).json()
    assert [m["service"] for m in overview["mailboxes"]] == ["gmail", "outlook"]
    assert overview["counts"]["needs_reply"] == 2 and overview["counts"]["bills"] == 1
    sources = {m["gmail_id"]: m["source"] for m in
               (await client.get("/api/v1/email/messages", headers=h)).json()}
    assert sources == {"m1": "gmail", "m2": "gmail", "o1": "outlook", "o2": "outlook"}
    # Disconnecting Outlook leaves Gmail and its mail alone.
    res = await client.post("/api/v1/integrations/microsoft/outlook/disconnect", headers=h)
    assert res.status_code == 204
    left = {m["gmail_id"] for m in (await client.get("/api/v1/email/messages", headers=h)).json()}
    assert left == {"m1", "m2"}
    # Each provider's routes take only its own services.
    wrong = await client.post("/api/v1/integrations/google/outlook/disconnect", headers=h)
    assert wrong.status_code == 422


async def test_summary_and_draft_saved_to_outlook_never_sent(
    client: AsyncClient, fake_ms: FakeMicrosoft, db_session_factory
) -> None:
    h = await _login(client)
    await _connect_outlook(client, h, db_session_factory)
    thread = outlook.thread_key(CONV)
    s = await client.get(f"/api/v1/email/threads/{thread}/summary", headers=h)
    assert s.status_code == 200, s.text
    assert s.json()["summary"][0].startswith("Priya Shah: Could you check")

    draft = (await client.post(f"/api/v1/email/threads/{thread}/draft", headers=h,
                               json={})).json()
    assert draft["to"] == "priya@contoso.example" and draft["subject"] == "Re: Budget review"
    approval = (await client.post(f"/api/v1/email/threads/{thread}/draft/save", headers=h,
                                  json=draft)).json()
    assert "Outlook drafts" in approval["summary"]
    assert fake_ms.replies == []  # nothing saved before approval
    decided = (await client.post(f"/api/v1/approvals/{approval['id']}/approve", headers=h,
                                 json={"payload_hash": approval["payload_hash"]})).json()
    assert decided["execution_status"] == "succeeded", decided
    mid, body = fake_ms.replies[0]
    assert mid == "o1"  # a reply to the thread's latest message
    assert body["comment"] == draft["body"]
    assert body["message"]["toRecipients"][0]["emailAddress"]["address"] == \
        "priya@contoso.example"
    assert not any("/send" in u for u in fake_ms.urls)  # Personal AI Agent never sends


async def test_missing_permission_is_refused(client: AsyncClient, fake_ms) -> None:
    fake_ms.scope = "https://graph.microsoft.com/User.Read"  # Mail.ReadWrite unticked
    h = await _login(client)
    q = await _start(client, h)
    back = await client.get("/api/v1/integrations/microsoft/callback",
                            params={"state": q["state"], "code": "m-code"})
    assert "reason=permission_not_granted" in await _finish_ms(client, h,
                                                               back.headers["location"])
    listing = {i["service"]: i for i in
               (await client.get("/api/v1/integrations", headers=h)).json()}
    assert listing["outlook"]["status"] == "not_connected"


async def test_revoked_access_asks_to_reconnect(
    client: AsyncClient, fake_ms: FakeMicrosoft, db_session_factory
) -> None:
    h = await _login(client)
    await _connect_outlook(client, h, db_session_factory)
    async with db_session_factory() as db:  # the access token has run out
        conn = await db.scalar(select(Connection).where(Connection.service == "outlook"))
        from app.integrations.connections import get_access_token
        fake_ms.refresh_error = "invalid_grant"
        with pytest.raises(microsoft.MicrosoftError):
            await get_access_token(db, conn, force_refresh=True)
    overview = (await client.get("/api/v1/email/overview", headers=h)).json()
    assert overview["status"] == "needs_reauth"
    ask = (await client.post("/api/v1/agents/ask", headers=h,
                             json={"text": "check my outlook"})).json()
    assert "reconnecting" in ask["results"][0]["summary"]


async def test_google_callback_cannot_finish_a_microsoft_connection(
    client: AsyncClient, fake_ms
) -> None:
    h = await _login(client)
    q = await _start(client, h)
    res = await client.get("/api/v1/integrations/google/callback",
                           params={"state": q["state"], "code": "x"})
    assert res.status_code == 400
    # Still usable at its own callback.
    res = await client.get("/api/v1/integrations/microsoft/callback",
                           params={"state": q["state"], "code": "x"})
    assert res.status_code == 302


async def test_not_configured(client: AsyncClient, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "microsoft_client_id", "")
    h = await _login(client)
    res = await client.post("/api/v1/integrations/microsoft/outlook/connect", headers=h,
                            json={})
    assert res.status_code == 503 and "Microsoft" in res.json()["detail"]
    listing = {i["service"]: i for i in
               (await client.get("/api/v1/integrations", headers=h)).json()}
    assert listing["outlook"]["status"] == "not_configured"


async def test_forbidden_mailbox_needs_reauth(
    client: AsyncClient, fake_ms: FakeMicrosoft, db_session_factory
) -> None:
    h = await _login(client)
    await _connect_outlook(client, h, db_session_factory)
    fake_ms.forbid = True
    res = await client.post("/api/v1/email/sync", headers=h)
    assert res.status_code == 200
    assert res.json()["status"] == "needs_reauth"


def test_thread_key_round_trip() -> None:
    for conv in (CONV, CONV2, "a'b"):
        key = outlook.thread_key(conv)
        assert outlook.conversation_id(key) == conv
        assert set(key) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    with pytest.raises(LookupError):
        outlook.conversation_id("\xff\xfe")


async def test_account_without_a_mailbox_says_so(
    client: AsyncClient, fake_ms: FakeMicrosoft, db_session_factory
) -> None:
    fake_ms.no_mailbox = True  # a work account with no Exchange Online licence, say
    h = await _login(client)
    await _connect_outlook(client, h, db_session_factory)
    overview = (await client.get("/api/v1/email/overview", headers=h)).json()
    assert overview["status"] == "active"  # not a permission problem: no reconnect loop
    assert overview["last_error"] == "This Microsoft account has no Outlook mailbox"
