"""Email Agent runtime: Gmail and Outlook mail read live, triage, thread summaries, tasks, drafts.

Mail is not stored. A page load fetches the recent inbox from the provider and keeps it in
memory for a few minutes (email_agent.cache); nothing about a message reaches the database.
The worker only checks for new mail that needs a reply, to send an alert, and remembers
nothing but when it last looked.

Safety: email text is untrusted. It only ever reaches the model inside <email> tags with
an explicit rule, the model has no tools, and everything it suggests becomes a proposal
that needs the user's approval. Personal AI Agent has no code path that sends email.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import AutonomyLevel, ProposedAction
from app.core.config import get_settings
from app.core.logging import log
from app.email_agent import cache
from app.email_agent.cache import Insight, Item
from app.email_agent.triage import CATEGORIES, categorize
from app.integrations import gmail, outlook
from app.integrations.connections import (
    MAIL_SERVICES,
    get_access_token,
    mail_connections,
)
from app.integrations.errors import ProviderError
from app.models import (
    Approval,
    Connection,
    EmailSyncState,
    Profile,
    User,
)
from app.models.base import utcnow
from app.notifications.service import notify
from app.services import approvals, llm

RETENTION_DAYS = 30  # the most days of inbox anyone can choose to show
MIN_SYNC_DAYS = 1
FETCH_LIMIT = 100  # newest messages read per mailbox
LIST_LIMIT = 50  # shown in the list
MAX_CACHE_SECONDS = 300  # a fetch is reused for at most this long
CONCURRENT_LOOKUPS = 8  # Gmail needs one request per message's headers
NAMES = {"gmail": "Gmail", "outlook": "Outlook"}
NOT_CONNECTED = "Connect Gmail or Outlook in Settings first"


class EmailUnavailable(Exception):
    """No mailbox is connected, or the connection needs to be renewed."""


def mailbox_name(conn: Connection) -> str:
    return NAMES.get(conn.service, "your mailbox")


# ---------- mailbox access with token refresh ----------

async def _call[T](db: AsyncSession, conn: Connection, fn: Callable[[str], Awaitable[T]]) -> T:
    try:
        try:
            return await fn(await get_access_token(db, conn))
        except ProviderError as exc:
            if not exc.stale_token:
                raise
            return await fn(await get_access_token(db, conn, force_refresh=True))
    except ProviderError as exc:
        if exc.reauth:
            conn.status, conn.last_error = "needs_reauth", str(exc)
            await db.commit()
            raise EmailUnavailable(f"Reconnect {mailbox_name(conn)} in Settings") from exc
        raise


async def _thread(db: AsyncSession, conn: Connection,
                  thread_id: str) -> list[gmail.ThreadMessage]:
    if conn.service == "outlook":
        return await _call(db, conn, lambda t: outlook.get_thread(t, thread_id))
    return await _call(db, conn, lambda t: gmail.get_thread(t, thread_id))


# ---------- how much mail ----------

async def sync_days(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Days of inbox mail to show: the person's choice, or the server default."""
    chosen = await db.scalar(select(Profile.email_sync_days).where(Profile.user_id == user_id))
    days = chosen or get_settings().gmail_initial_sync_days
    return max(MIN_SYNC_DAYS, min(RETENTION_DAYS, days))


async def set_sync_days(db: AsyncSession, user_id: uuid.UUID, days: int, now: datetime) -> None:
    profile = await db.get(Profile, user_id)
    if profile is None:
        profile = Profile(user_id=user_id)
        db.add(profile)
    profile.email_sync_days = days
    await db.commit()
    for conn in await mail_connections(db, user_id):
        cache.forget_connection(conn.id)  # the next load fetches the new window


# ---------- reading the mailbox live ----------

def cache_seconds() -> float:
    """How long a fetch is reused: the server's check interval, but never long."""
    return float(min(MAX_CACHE_SECONDS, max(60, get_settings().gmail_sync_interval_minutes * 60)))


async def _gmail_items(token: str, query: str, limit: int) -> list[gmail.Meta]:
    ids = await gmail.list_message_ids(token, query, limit)
    gate = asyncio.Semaphore(CONCURRENT_LOOKUPS)

    async def one(message_id: str) -> gmail.Meta | None:
        async with gate:
            return await gmail.get_metadata(token, message_id)

    # A message gone since it was listed (deleted, spam removed) comes back as None.
    return [m for m in await asyncio.gather(*(one(i) for i in ids)) if m is not None]


async def _read(db: AsyncSession, conn: Connection, days: int, since: datetime | None,
                limit: int) -> list[Item]:
    """Recent inbox messages from the provider, newest first."""
    connection_id, service = conn.id, conn.service
    if service == "outlook":
        window = since or utcnow() - timedelta(days=days)
        metas = await _call(db, conn, lambda t: outlook.list_inbox(t, window, limit))
    else:
        query = (f"after:{int(since.timestamp())}" if since else f"newer_than:{days}d")
        query += " -in:chats -in:drafts -in:sent"
        metas = await _call(db, conn, lambda t: _gmail_items(t, query, limit))
    items = [
        Item(gmail_id=m.gmail_id, thread_id=m.thread_id, from_name=m.from_name,
             from_addr=m.from_addr, subject=m.subject, snippet=m.snippet,
             received_at=m.received_at, label_ids=m.label_ids,
             category=categorize(m.from_addr, m.subject, m.snippet, m.label_ids),
             is_unread="UNREAD" in m.label_ids, connection_id=connection_id, source=service)
        for m in metas if not {"DRAFT", "SENT"} & set(m.label_ids)
    ]
    items.sort(key=lambda i: i.received_at, reverse=True)
    return items[:limit]


async def _load(db: AsyncSession, conn: Connection, days: int, force: bool) -> list[Item]:
    """One mailbox's recent messages: the cached fetch, or a fresh one. A mailbox that can't
    be reached shows what was last fetched (if anything) and records why."""
    connection_id, service = conn.id, conn.service  # plain values: a rollback expires conn
    if not force and (held := cache.box(connection_id, days, cache_seconds())):
        return held.items
    try:
        items = await _read(db, conn, days, None, FETCH_LIMIT)
    except (ProviderError, httpx.HTTPError, EmailUnavailable) as exc:
        cache.set_error(connection_id, str(exc)[:300])
        log.warning("email_fetch_failed", service=service, error=type(exc).__name__)
        old = cache.stale(connection_id)
        return old.items if old else []
    cache.put(connection_id, items, days, utcnow())
    return items


async def _active(db: AsyncSession, user_id: uuid.UUID) -> list[Connection]:
    return [c for c in await mail_connections(db, user_id) if c.status == "active"]


async def refresh(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Fetch every connected mailbox now (the Check now button). Returns messages listed."""
    days = await sync_days(db, user_id)
    total = 0
    for conn in await _active(db, user_id):
        total += len(await _load(db, conn, days, force=True))
    return total


async def _everything(db: AsyncSession, user_id: uuid.UUID) -> list[Item]:
    days = await sync_days(db, user_id)
    out: list[Item] = []
    for conn in await _active(db, user_id):
        out += await _load(db, conn, days, force=False)
    out.sort(key=lambda i: i.received_at, reverse=True)
    return out


# ---------- the worker: alerts for new mail needing a reply ----------

async def _alert(db: AsyncSession, conn: Connection, since: datetime, now: datetime) -> int:
    """Alert for mail that arrived since the last look and needs a reply. Returns how many."""
    days = await sync_days(db, conn.owner_user_id)
    owner = conn.owner_user_id
    items = await _read(db, conn, days, since, 50)
    fresh = [i for i in items
             if i.category == "needs_reply" and i.is_unread and i.received_at > since]
    if not fresh:
        return 0
    first = fresh[0]
    title = (f"{first.from_name or first.from_addr}: {first.subject}" if len(fresh) == 1
             else f"{len(fresh)} new emails need a reply")
    await notify(db, owner, "email", title[:300],
                 "Open Personal AI Agent to see a summary and draft a reply.", now)
    return len(fresh)


async def sync_due(db: AsyncSession, now: datetime) -> int:
    """Worker job: look for new mail needing a reply in mailboxes not checked in the last
    interval. Only the time of the look is stored; the first look just sets the starting point."""
    cutoff = now - timedelta(minutes=get_settings().gmail_sync_interval_minutes)
    rows = (await db.execute(
        select(Connection.id, EmailSyncState.last_sync_at)
        .outerjoin(EmailSyncState, EmailSyncState.connection_id == Connection.id)
        .where(Connection.service.in_(MAIL_SERVICES), Connection.status == "active",
               (EmailSyncState.last_sync_at.is_(None)) | (EmailSyncState.last_sync_at <= cutoff))
        .order_by(EmailSyncState.last_sync_at.asc().nulls_first())
        .limit(20).with_for_update(of=Connection, skip_locked=True)
    )).all()
    since_by_id = dict(rows)
    if since_by_id:
        # Claim them: the row locks end at the first commit below, so mark them as looked at
        # now; another worker then skips them.
        claim = pg_insert(EmailSyncState).values(
            [{"connection_id": i, "last_sync_at": now} for i in since_by_id])
        await db.execute(claim.on_conflict_do_update(
            index_elements=[EmailSyncState.connection_id], set_={"last_sync_at": now}))
        await db.commit()
    total = 0
    for connection_id, since in since_by_id.items():
        # Loaded fresh each time: a rollback for an earlier mailbox expires loaded rows.
        conn = await db.get(Connection, connection_id)
        if conn is None or conn.status != "active":
            continue
        try:
            if since is not None:
                total += await _alert(db, conn, since, now)
            state = await db.get(EmailSyncState, connection_id)
            if state is not None:
                state.last_error = None
            await db.commit()
        except (ProviderError, httpx.HTTPError, EmailUnavailable) as exc:
            await db.rollback()
            state = await db.get(EmailSyncState, connection_id)
            if state is not None:
                state.last_error = str(exc)[:300]
                await db.commit()
            log.warning("email_check_failed", service=conn.service, error=type(exc).__name__)
        except Exception:  # noqa: BLE001 - one bad mailbox must not stop the others
            log.exception("email_check_failed_unexpectedly")
            await db.rollback()
    return total


# ---------- reading ----------

async def overview(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    """Counts across every connected mailbox, and how each one is doing."""
    conns = await mail_connections(db, user_id)
    days = await sync_days(db, user_id)
    counts = dict.fromkeys(CATEGORIES, 0)
    week = utcnow() - timedelta(days=7)
    mailboxes = []
    for conn in conns:
        if conn.status == "active":
            for item in await _load(db, conn, days, force=False):
                if item.received_at >= week:
                    counts[item.category] = counts.get(item.category, 0) + 1
        held = cache.stale(conn.id)
        state = await db.get(EmailSyncState, conn.id)
        mailboxes.append({
            "service": conn.service, "name": mailbox_name(conn), "status": conn.status,
            "email": conn.connected_email,
            "last_sync_at": held.fetched_at if held else None,
            "last_error": cache.error(conn.id) or (state.last_error if state else None),
        })
    active = [m for m in mailboxes if m["status"] == "active"]
    status = "active" if active else ("needs_reauth" if conns else "not_connected")
    checked = [m["last_sync_at"] for m in active]
    errors = [m for m in active if m["last_error"]]
    error = None
    if errors:
        error = errors[0]["last_error"]
        if len(mailboxes) > 1:
            error = f"{errors[0]['name']}: {error}"
    return {
        "status": status,
        "counts": counts,
        # The oldest check: "checked 5 min ago" must hold for every mailbox.
        "last_sync_at": None if not checked or None in checked else min(checked),
        "last_error": error,
        "sync_days": days,
        "mailboxes": mailboxes,
    }


async def list_messages(db: AsyncSession, user_id: uuid.UUID,
                        category: str | None) -> list[Item]:
    items = await _everything(db, user_id)
    if category:
        items = [i for i in items if i.category == category]
    return items[:LIST_LIMIT]


async def recent(db: AsyncSession, user_id: uuid.UUID, since: datetime) -> list[Item]:
    """Messages received after `since` (oldest first), for standing rules. Read fresh, never
    from the cache. A mailbox that can't be reached is skipped this time."""
    days = await sync_days(db, user_id)
    out: list[Item] = []
    for conn in await _active(db, user_id):
        try:
            out += [i for i in await _read(db, conn, days, since, 50) if i.received_at > since]
        except (ProviderError, httpx.HTTPError, EmailUnavailable):
            continue  # skipped this time
    out.sort(key=lambda i: i.received_at)
    return out[:50]


async def _find_thread(db: AsyncSession, user_id: uuid.UUID,
                       thread_id: str) -> tuple[Connection, list[gmail.ThreadMessage]]:
    """The mailbox a thread is in and its messages. The thread id is looked up only in this
    person's own mailboxes, so nobody can read another person's mail by guessing one."""
    conns = await mail_connections(db, user_id)
    if not conns:
        raise EmailUnavailable(NOT_CONNECTED)
    active = [c for c in conns if c.status == "active"]
    if not active:
        raise EmailUnavailable(f"Reconnect {mailbox_name(conns[0])} in Settings")
    # The mailbox that listed it recently first, so a typical open is one request.
    active.sort(key=lambda c: not cache.thread_in_cache(c.id, thread_id))
    for conn in active:
        try:
            messages = await _thread(db, conn, thread_id)
        except (ProviderError, LookupError):
            continue  # not this mailbox's thread (Gmail and Outlook ids differ)
        if messages:
            return conn, messages
    raise LookupError("Thread not found")


def _cached_connection(user_id: uuid.UUID, thread_id: str) -> uuid.UUID | None:
    held = cache.insight(user_id, thread_id)
    return held.connection_id if held else None


# ---------- model output schemas ----------

class ActionItem(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    due_hint: str | None = Field(default=None, max_length=60)


class ThreadAnalysis(BaseModel):
    summary: list[str] = Field(max_length=5)
    action_items: list[ActionItem] = Field(default_factory=list, max_length=5)
    needs_reply: bool = False


class DraftReply(BaseModel):
    body: str = Field(min_length=1, max_length=4000)


def _thread_prompt(messages: list[gmail.ThreadMessage]) -> str:
    parts = [
        llm.untrusted("email", f"From: {m.from_name or ''} <{m.from_addr or ''}>\n"
                               f"Date: {m.date}\nSubject: {m.subject}\n\n{m.text}", 3000)
        for m in messages[-6:]
    ]
    return "Email thread, oldest first:\n\n" + "\n\n".join(parts)


async def summarize_thread(db: AsyncSession, user_id: uuid.UUID, thread_id: str) -> Insight:
    held = cache.insight(user_id, thread_id)
    conn, messages = await _find_thread(db, user_id, thread_id)
    if held and held.message_count == len(messages):
        return held

    if llm.is_configured("general"):
        analysis = await llm.complete_json(
            "general",
            "You are the Email Agent of a personal assistant. Summarise the thread for its "
            "owner in at most 5 short bullet points, list concrete action items the owner "
            "must do (not things others will do), and say whether the owner should reply. "
            + llm.UNTRUSTED_RULE,
            _thread_prompt(messages),
            ThreadAnalysis,
        )
        generated_by = "llm"
    else:
        analysis = ThreadAnalysis(
            summary=[f"{m.from_name or m.from_addr}: {m.text[:140]}" for m in messages[-3:]],
            needs_reply=False,
        )
        generated_by = "fallback"

    return cache.put_insight(user_id, Insight(
        thread_id=thread_id, message_count=len(messages), summary=analysis.summary,
        action_items=[a.model_dump() for a in analysis.action_items],
        needs_reply=analysis.needs_reply, generated_by=generated_by, connection_id=conn.id))


async def propose_tasks(db: AsyncSession, user_id: uuid.UUID, thread_id: str,
                        indices: list[int] | None) -> list[Approval]:
    """Each action item becomes a task.create proposal (L2). Nothing is created yet."""
    insight = cache.insight(user_id, thread_id)
    if insight is None:
        raise LookupError("Summarise the thread first")
    items = insight.action_items
    chosen = [items[i] for i in (indices if indices is not None else range(len(items)))
              if 0 <= i < len(items)]
    created = []
    for item in chosen:
        title = item["title"] + (f" ({item['due_hint']})" if item.get("due_hint") else "")
        action = ProposedAction(action_type="task.create", level=AutonomyLevel.L2_ACT,
                                summary=f"Add task “{title[:120]}” from email",
                                payload={"title": title[:300], "source_agent": "email"})
        created.append(await approvals.create_proposal(db, user_id, "email", action))
    return created


async def draft_reply(db: AsyncSession, user: User, thread_id: str,
                      instructions: str | None) -> dict[str, Any]:
    """A private draft for the user to edit (L1). Nothing is saved to the mailbox here."""
    _, messages = await _find_thread(db, user.id, thread_id)
    if not messages:
        raise LookupError("Thread is empty")
    last = messages[-1]
    subject = last.subject if last.subject.lower().startswith("re:") else f"Re: {last.subject}"
    name = user.display_name or "Me"
    if llm.is_configured("general"):
        reply = await llm.complete_json(
            "general",
            f"You draft email replies for {name}. Write a short, polite reply to the latest "
            "message, in plain text, signed with the owner's first name. Don't promise "
            "anything the owner hasn't said. " + llm.UNTRUSTED_RULE,
            _thread_prompt(messages)
            + (f"\n\nThe owner's instructions for this reply: {instructions[:500]}"
               if instructions else ""),
            DraftReply,
        )
        body, generated_by = reply.body, "llm"
    else:
        first = (last.from_name or "").split(" ")[0] or "there"
        body, generated_by = f"Hi {first},\n\n\n\n{name.split(' ')[0]}", "fallback"
    return {"to": last.from_addr or "", "subject": subject[:500], "body": body,
            "in_reply_to": last.message_id_header, "thread_id": thread_id,
            "generated_by": generated_by}


# ---------- approved action: save a draft in Gmail or Outlook (L2) ----------

class DraftPayload(BaseModel):
    thread_id: str = Field(min_length=1, max_length=512)
    to: str = Field(min_length=3, max_length=320)
    subject: str = Field(max_length=500)
    body: str = Field(min_length=1, max_length=10000)
    in_reply_to: str | None = Field(default=None, max_length=500)


async def propose_save_draft(db: AsyncSession, user_id: uuid.UUID,
                             draft: DraftPayload) -> Approval:
    conn_id = _cached_connection(user_id, draft.thread_id)
    conn = await db.get(Connection, conn_id) if conn_id else None
    where = mailbox_name(conn) if conn else "email"
    action = ProposedAction(action_type="email.draft.save", level=AutonomyLevel.L2_ACT,
                            summary=f"Save a reply to {draft.to} in your {where} drafts",
                            payload=draft.model_dump())
    return await approvals.create_proposal(db, user_id, "email", action)


async def _execute_save_draft(db: AsyncSession, user_id: uuid.UUID, approval_id: uuid.UUID,
                              raw: dict[str, Any]) -> dict:
    payload = DraftPayload.model_validate(raw)
    try:
        conn, _ = await _find_thread(db, user_id, payload.thread_id)
        if conn.service == "outlook":
            # Outlook replies to the thread's latest message itself (in_reply_to is Gmail's).
            draft_id = await _call(db, conn, lambda t: outlook.create_draft(
                t, payload.thread_id, payload.to, payload.subject, payload.body))
        else:
            draft_id = await _call(db, conn, lambda t: gmail.create_draft(
                t, payload.thread_id, payload.to, payload.subject, payload.body,
                payload.in_reply_to))
    except (EmailUnavailable, LookupError, ProviderError, httpx.HTTPError) as exc:
        raise approvals.ApprovalError(f"Couldn't save the draft: {exc}") from exc
    name = mailbox_name(conn)
    return {"draft_id": draft_id,
            "note": f"Saved in {name} drafts. Personal AI Agent did not send it."}


approvals.register("email.draft.save", AutonomyLevel.L2_ACT, DraftPayload, _execute_save_draft)
