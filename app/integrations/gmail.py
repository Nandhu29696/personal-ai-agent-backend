"""Gmail API client (read + drafts). There is intentionally no send function.

Uses google.transport, so tests can mock Gmail together with the OAuth endpoints.
"""

import base64
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage as MimeMessage
from email.utils import parseaddr
from html import unescape

import httpx

from app.integrations import google

BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


class HistoryExpired(Exception):
    """The stored historyId is too old; do a full sync."""


def _check(res: httpx.Response) -> dict:
    if res.status_code == 401:
        raise google.GoogleError("Gmail access token rejected", stale_token=True)
    if res.status_code == 403:
        if google.api_disabled(res):
            raise google.GoogleError(
                "Gmail API is disabled in Google Cloud. Enable the Gmail API, then check again."
            )
        if google.rate_limited(res):
            raise google.GoogleError("Gmail is busy (rate limit). Try again later.")
        raise google.GoogleError("Gmail permission missing", reauth=True)
    if res.status_code >= 400:
        raise google.GoogleError(f"Gmail request failed ({res.status_code})")
    return res.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def profile_history_id(token: str) -> str:
    async with google._client() as c:
        return str(_check(await c.get(f"{BASE}/profile", headers=_auth(token)))["historyId"])


async def list_message_ids(token: str, query: str, limit: int) -> list[str]:
    ids: list[str] = []
    page: str | None = None
    async with google._client() as c:
        while len(ids) < limit:
            params = {"q": query, "maxResults": min(100, limit - len(ids))}
            if page:
                params["pageToken"] = page
            data = _check(await c.get(f"{BASE}/messages", headers=_auth(token), params=params))
            ids += [m["id"] for m in data.get("messages", [])]
            page = data.get("nextPageToken")
            if not page:
                break
    return ids


@dataclass
class Meta:
    gmail_id: str
    thread_id: str
    from_name: str | None
    from_addr: str | None
    subject: str
    snippet: str
    received_at: datetime
    label_ids: list[str] = field(default_factory=list)


def _headers(payload: dict) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in payload.get("headers", [])}


async def get_metadata(token: str, message_id: str) -> Meta | None:
    """A message's headers, or None if it was deleted since Gmail listed it (spam, say)."""
    params = [("format", "metadata"), ("metadataHeaders", "From"),
              ("metadataHeaders", "Subject")]
    async with google._client() as c:
        res = await c.get(f"{BASE}/messages/{message_id}", headers=_auth(token), params=params)
    if res.status_code == 404:
        return None
    data = _check(res)
    h = _headers(data.get("payload", {}))
    name, addr = parseaddr(h.get("from", ""))
    return Meta(
        gmail_id=data["id"],
        thread_id=data["threadId"],
        from_name=name[:200] or None,  # spam can have very long names; fit the columns
        from_addr=addr[:320] or None,
        subject=h.get("subject", "")[:500],
        snippet=unescape(data.get("snippet", ""))[:500],
        received_at=datetime.fromtimestamp(int(data.get("internalDate", 0)) / 1000, tz=UTC),
        label_ids=data.get("labelIds", []),
    )


async def history_added(token: str, start_history_id: str) -> tuple[list[str], str]:
    """Message ids added since start_history_id, and the newest history id."""
    added: list[str] = []
    page: str | None = None
    latest = start_history_id
    async with google._client() as c:
        while True:
            params = {"startHistoryId": start_history_id, "historyTypes": "messageAdded"}
            if page:
                params["pageToken"] = page
            res = await c.get(f"{BASE}/history", headers=_auth(token), params=params)
            if res.status_code == 404:
                raise HistoryExpired
            data = _check(res)
            for record in data.get("history", []):
                added += [m["message"]["id"] for m in record.get("messagesAdded", [])]
            latest = str(data.get("historyId", latest))
            page = data.get("nextPageToken")
            if not page:
                break
    return list(dict.fromkeys(added)), latest


@dataclass
class ThreadMessage:
    from_name: str | None
    from_addr: str | None
    to: str
    subject: str
    date: str
    message_id_header: str | None
    text: str  # plain text, kept in memory only


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", html)
    return unescape(re.sub(r"<[^>]+>", " ", html))


def _body_text(payload: dict) -> str:
    plain, html = [], []

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and mime == "text/plain":
            plain.append(_decode(data))
        elif data and mime == "text/html":
            html.append(_decode(data))
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    text = "\n".join(plain) if plain else _html_to_text("\n".join(html))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


async def get_thread(token: str, thread_id: str, max_chars: int = 4000) -> list[ThreadMessage]:
    async with google._client() as c:
        data = _check(await c.get(f"{BASE}/threads/{thread_id}", headers=_auth(token),
                                  params={"format": "full"}))
    out = []
    for m in data.get("messages", []):
        payload = m.get("payload", {})
        h = _headers(payload)
        name, addr = parseaddr(h.get("from", ""))
        out.append(ThreadMessage(
            from_name=name or None, from_addr=addr or None, to=h.get("to", ""),
            subject=h.get("subject", ""), date=h.get("date", ""),
            message_id_header=h.get("message-id"),
            text=_body_text(payload)[:max_chars],
        ))
    return out


async def create_draft(token: str, thread_id: str, to: str, subject: str, body: str,
                       in_reply_to: str | None) -> str:
    """Save a reply in the user's Gmail Drafts. It is not sent."""
    mime = MimeMessage()
    mime["To"] = to
    mime["Subject"] = subject
    if in_reply_to:
        mime["In-Reply-To"] = in_reply_to
        mime["References"] = in_reply_to
    mime.set_content(body)
    raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
    async with google._client() as c:
        data = _check(await c.post(f"{BASE}/drafts", headers=_auth(token),
                                   json={"message": {"raw": raw, "threadId": thread_id}}))
    return str(data["id"])
