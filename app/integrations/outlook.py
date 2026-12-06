"""Outlook mail via Microsoft Graph (read + drafts). There is intentionally no send function.

Thread ids given to the app are Outlook conversation ids in URL-safe base64, so they fit in a
URL path. Message ids are immutable ids, which don't change when a message is moved.
"""

import base64
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from app.integrations import microsoft
from app.integrations.gmail import Meta, ThreadMessage, _html_to_text
from app.integrations.microsoft import GRAPH, MicrosoftError

INBOX_URL = f"{GRAPH}/me/mailFolders/inbox/messages"
MESSAGES_URL = f"{GRAPH}/me/messages"
_LIST_FIELDS = ("id,conversationId,from,subject,bodyPreview,receivedDateTime,isRead,"
                "isDraft,inferenceClassification")
_THREAD_FIELDS = ("id,conversationId,from,toRecipients,subject,receivedDateTime,"
                  "internetMessageId,body,isDraft")
OTHER_LABEL = "OUTLOOK_OTHER"  # the "Other" side of Focused Inbox: mostly automated mail


def thread_key(conversation_id: str) -> str:
    return base64.urlsafe_b64encode(conversation_id.encode()).decode().rstrip("=")


def conversation_id(key: str) -> str:
    try:
        return base64.urlsafe_b64decode(key + "=" * (-len(key) % 4)).decode()
    except ValueError as exc:  # bad base64, or not text
        raise LookupError("Thread not found") from exc


def _headers(token: str, text_body: bool = False) -> dict[str, str]:
    prefer = 'IdType="ImmutableId"'
    if text_body:
        prefer += ', outlook.body-content-type="text"'
    return {"Authorization": f"Bearer {token}", "Prefer": prefer}


def _check(res: httpx.Response) -> dict[str, Any]:
    if res.status_code == 401:
        raise MicrosoftError("Outlook access token rejected", stale_token=True)
    try:
        code = str((res.json().get("error") or {}).get("code", "")) if res.status_code >= 400 \
            else ""
    except (ValueError, AttributeError):
        code = ""
    if code in {"MailboxNotEnabledForRESTAPI", "MailboxNotSupportedForRESTAPI"}:
        raise MicrosoftError("This Microsoft account has no Outlook mailbox")
    if res.status_code == 429 or res.status_code == 503:
        raise MicrosoftError("Outlook is busy (rate limit). Try again later.")
    if res.status_code == 403:
        raise MicrosoftError("Outlook permission missing", reauth=True)
    if res.status_code >= 400:
        raise MicrosoftError(f"Outlook request failed ({res.status_code})")
    return res.json()


def _when(value: str | None) -> datetime:
    if not value:
        return datetime.now(UTC)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _sender(item: dict[str, Any]) -> tuple[str | None, str | None]:
    address = ((item.get("from") or {}).get("emailAddress") or {})
    return (str(address.get("name") or "")[:200] or None,
            str(address.get("address") or "")[:320] or None)


def _meta(item: dict[str, Any]) -> Meta:
    name, addr = _sender(item)
    labels = ["INBOX"]
    if not item.get("isRead"):
        labels.append("UNREAD")
    if item.get("inferenceClassification") == "other":
        labels.append(OTHER_LABEL)
    return Meta(
        gmail_id=str(item["id"]),
        thread_id=thread_key(str(item.get("conversationId") or item["id"])),
        from_name=name, from_addr=addr,
        subject=str(item.get("subject") or "")[:500],
        snippet=str(item.get("bodyPreview") or "")[:500],
        received_at=_when(item.get("receivedDateTime")),
        label_ids=labels,
    )


async def list_inbox(token: str, since: datetime, limit: int) -> list[Meta]:
    """Inbox messages received since `since`, newest first, at most `limit`. Drafts are left
    out; the list already carries what triage needs, so there is one request per page."""
    params: dict[str, str] | None = {
        "$filter": f"receivedDateTime ge {since.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
        "$orderby": "receivedDateTime desc",
        "$select": _LIST_FIELDS,
        "$top": str(min(50, limit)),
    }
    url = INBOX_URL
    out: list[Meta] = []
    async with microsoft._client() as c:
        while len(out) < limit:
            data = _check(await c.get(url, params=params, headers=_headers(token)))
            out += [_meta(item) for item in data.get("value", []) if not item.get("isDraft")]
            nxt = data.get("@odata.nextLink")
            if not isinstance(nxt, str) or not nxt.startswith(GRAPH + "/"):
                break  # follow only Graph's own links
            url, params = nxt, None
    return out[:limit]


async def _conversation(token: str, key: str) -> list[dict[str, Any]]:
    conv = conversation_id(key).replace("'", "''")
    params = {"$filter": f"conversationId eq '{conv}'", "$select": _THREAD_FIELDS, "$top": "25"}
    async with microsoft._client() as c:
        data = _check(await c.get(MESSAGES_URL, params=params,
                                  headers=_headers(token, text_body=True)))
    items = [i for i in data.get("value", []) if not i.get("isDraft")]
    # Sorted here: Graph refuses $orderby together with this filter on some mailboxes.
    return sorted(items, key=lambda i: str(i.get("receivedDateTime") or ""))


def _body(item: dict[str, Any]) -> str:
    body = item.get("body") or {}
    content = str(body.get("content") or "")
    if str(body.get("contentType", "")).lower() == "html":
        content = _html_to_text(content)
    return content.strip()


async def get_thread(token: str, key: str, max_chars: int = 4000) -> list[ThreadMessage]:
    out = []
    for item in await _conversation(token, key):
        name, addr = _sender(item)
        to = ", ".join(str((r.get("emailAddress") or {}).get("address") or "")
                       for r in item.get("toRecipients") or [])
        out.append(ThreadMessage(
            from_name=name, from_addr=addr, to=to, subject=str(item.get("subject") or ""),
            date=str(item.get("receivedDateTime") or ""),
            message_id_header=item.get("internetMessageId"),
            text=_body(item)[:max_chars],
        ))
    return out


async def create_draft(token: str, key: str, to: str, subject: str, body: str) -> str:
    """Save a reply to the thread's latest message in the user's Outlook Drafts. Not sent."""
    items = await _conversation(token, key)
    if not items:
        raise LookupError("Thread not found")
    latest = str(items[-1]["id"])
    async with microsoft._client() as c:
        data = _check(await c.post(
            f"{MESSAGES_URL}/{quote(latest, safe='')}/createReply", headers=_headers(token),
            json={"comment": body,
                  "message": {"subject": subject,
                              "toRecipients": [{"emailAddress": {"address": to}}]}}))
    return str(data["id"])
