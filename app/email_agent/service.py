"""Email Agent runtime: Gmail and Outlook sync, triage, thread summaries, tasks and drafts.

Safety: email text is untrusted. It only ever reaches the model inside <email> tags with
an explicit rule, the model has no tools, and everything it suggests becomes a proposal
that needs the user's approval. Personal AI Agent has no code path that sends email.
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import AutonomyLevel, ProposedAction
from app.core.config import get_settings
from app.core.logging import log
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
    EmailMessage,
    EmailSyncState,
    EmailThreadInsight,
    Profile,
    User,
)
from app.models.base import utcnow
from app.notifications.service import notify
from app.services import approvals, llm

RETENTION_DAYS = 30  # the most anyone can choose to keep
MIN_SYNC_DAYS = 1
# More new messages than this since the last sync (the worker was off for days, say): fetch
# the recent mailbox afresh instead, which is bounded, rather than every message one by one.
MAX_INCREMENTAL = 300
SAVE_EVERY = 25  # new messages are saved in chunks, so a run cut short keeps its progress
# Outlook is read by arrival time: each sync looks back this far past the last one, so mail
# delivered late (with an earlier received time) isn't missed. Known messages are skipped.
OUTLOOK_OVERLAP = timedelta(minutes=30)
NAMES = {"gmail": "Gmail", "outlook": "Outlook"}
NOT_CONNECTED = "Connect Gmail or Outlook in Settings first"


class EmailUnavailable(Exception):
    """No mailbox is connected, or the connection needs to be renewed."""


def mailbox_name(conn: Connection) -> str:
    return NAMES.get(conn.service, "your mailbox")


# ---------- mailbox access with token refresh ----------

async def _thread_connection(db: AsyncSession, user_id: uuid.UUID,
                             thread_id: str) -> Connection:
    """The mailbox a thread came from, if it's still usable."""
    row = await _owned_thread(db, user_id, thread_id)
    conn = await db.get(Connection, row.connection_id)
    if conn is None:
        raise EmailUnavailable(NOT_CONNECTED)
    if conn.status != "active":
        raise EmailUnavailable(f"Reconnect {mailbox_name(conn)} in Settings")
    return conn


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
    """Days of inbox mail to fetch and keep: the person's choice, or the server default."""
    chosen = await db.scalar(select(Profile.email_sync_days).where(Profile.user_id == user_id))
    days = chosen or get_settings().gmail_initial_sync_days
    return max(MIN_SYNC_DAYS, min(RETENTION_DAYS, days))


async def set_sync_days(db: AsyncSession, user_id: uuid.UUID, days: int, now: datetime) -> None:
    """More days: the next sync fetches the longer window afresh. Fewer: older mail goes now."""
    before = await sync_days(db, user_id)
    profile = await db.get(Profile, user_id)
    if profile is None:
        profile = Profile(user_id=user_id)
        db.add(profile)
    profile.email_sync_days = days
    for conn in await mail_connections(db, user_id):
        if days > before:
            state = await db.get(EmailSyncState, conn.id)
            if state is not None:
                state.history_id = None  # next sync is a full one over the new window
        elif days < before:
            await db.execute(delete(EmailMessage).where(
                EmailMessage.connection_id == conn.id,
                EmailMessage.received_at < now - timedelta(days=days)))
    await db.commit()


# ---------- sync ----------

async def _gmail_changes(db: AsyncSession, conn: Connection, state: EmailSyncState,
                         days: int) -> tuple[list[str], str, bool]:
    """New Gmail message ids, the history id to store, and whether this was a full sync."""
    full = state.history_id is None
    if not full:
        try:
            ids, history_id = await _call(
                db, conn, lambda t: gmail.history_added(t, state.history_id or ""))
        except gmail.HistoryExpired:
            full = True
        else:
            full = len(ids) > MAX_INCREMENTAL
    if full:
        history_id = await _call(db, conn, gmail.profile_history_id)
        ids = await _call(db, conn, lambda t: gmail.list_message_ids(
            t, f"newer_than:{days}d -in:chats -in:drafts -in:sent", 200))
    return ids, history_id, full


async def _outlook_changes(db: AsyncSession, conn: Connection, state: EmailSyncState,
                           days: int, now: datetime) -> tuple[list[gmail.Meta], str, bool]:
    """Outlook inbox messages since the last sync (or in the window), the time to store as
    the next starting point, and whether this was a full sync."""
    window = now - timedelta(days=days)
    since = None
    if state.history_id:
        try:
            since = max(window, datetime.fromisoformat(state.history_id) - OUTLOOK_OVERLAP)
        except ValueError:
            since = None
    metas: list[gmail.Meta] = []
    full = since is None
    if not full:
        metas = await _call(db, conn, lambda t: outlook.list_inbox(t, since, MAX_INCREMENTAL))
        full = len(metas) >= MAX_INCREMENTAL  # far behind: fetch the recent mailbox afresh
    if full:
        metas = await _call(db, conn, lambda t: outlook.list_inbox(t, window, 200))
    return metas, now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00"), full


async def sync(db: AsyncSession, conn: Connection, now: datetime) -> int:
    """Fetch new message metadata. Full sync first time, then only what changed (Gmail
    history, or Outlook arrival time). Returns the number of new messages."""
    connection_id, service = conn.id, conn.service  # plain values: a rollback expires conn
    days = await sync_days(db, conn.owner_user_id)
    state = await db.get(EmailSyncState, connection_id)
    if state is None:
        state = EmailSyncState(connection_id=conn.id)
        db.add(state)
    try:
        listed: dict[str, gmail.Meta] = {}  # Outlook lists messages with their details
        if service == "outlook":
            metas, history_id, full = await _outlook_changes(db, conn, state, days, now)
            listed = {m.gmail_id: m for m in metas}
            ids = list(listed)
        else:
            ids, history_id, full = await _gmail_changes(db, conn, state, days)

        known = set((await db.scalars(select(EmailMessage.gmail_id).where(
            EmailMessage.connection_id == connection_id, EmailMessage.gmail_id.in_(ids)))).all())
        new_needing_reply: list[EmailMessage] = []
        inserted = 0
        for message_id in ids:
            if message_id in known:
                continue
            meta = listed.get(message_id) or (
                None if listed else
                await _call(db, conn, lambda t, m=message_id: gmail.get_metadata(t, m)))
            # Gone already (deleted, or spam removed): skip it. Failing here would stop every
            # later sync at the same message, and new mail would never arrive.
            if meta is None or {"DRAFT", "SENT"} & set(meta.label_ids):
                continue
            row = EmailMessage(
                owner_user_id=conn.owner_user_id, connection_id=connection_id,
                gmail_id=meta.gmail_id, thread_id=meta.thread_id, from_name=meta.from_name,
                from_addr=meta.from_addr, subject=meta.subject, snippet=meta.snippet,
                received_at=meta.received_at, label_ids=meta.label_ids,
                category=categorize(meta.from_addr, meta.subject, meta.snippet, meta.label_ids),
                is_unread="UNREAD" in meta.label_ids,
            )
            try:
                # Each in a savepoint: one message the database refuses is skipped, instead
                # of failing the sync at the same message every time (a frozen mailbox).
                async with db.begin_nested():
                    db.add(row)
                    await db.flush()
            except DBAPIError as exc:
                log.warning("email_message_skipped", error=type(exc).__name__)
                continue
            inserted += 1
            if inserted % SAVE_EVERY == 0:
                await db.commit()  # the stored ones count as known next time
            if row.category == "needs_reply" and not full:
                new_needing_reply.append(row)

        state.history_id = history_id
        state.last_sync_at = now
        state.last_error = None
        if full:
            state.last_full_sync_at = now
        await db.execute(delete(EmailMessage).where(
            EmailMessage.connection_id == connection_id,
            EmailMessage.received_at < now - timedelta(days=days)))
        if new_needing_reply:
            first = new_needing_reply[0]
            title = (f"{first.from_name or first.from_addr}: {first.subject}"
                     if len(new_needing_reply) == 1
                     else f"{len(new_needing_reply)} new emails need a reply")
            await notify(db, conn.owner_user_id, "email", title[:300],
                         "Open Personal AI Agent to see a summary and draft a reply.", now)
        await db.commit()
        return inserted
    except (ProviderError, httpx.HTTPError, EmailUnavailable) as exc:
        await db.rollback()
        state = await db.get(EmailSyncState, connection_id)
        if state is None:
            state = EmailSyncState(connection_id=connection_id)
            db.add(state)
        # Record the attempt so the worker waits a full interval before retrying.
        state.last_error = str(exc)[:300]
        state.last_sync_at = now
        await db.commit()
        log.warning("email_sync_failed", service=service, error=type(exc).__name__)
        return 0
    except IntegrityError:
        # Another sync (the worker, or a second tap) saved the same messages first.
        await db.rollback()
        return 0


async def sync_due(db: AsyncSession, now: datetime) -> int:
    """Worker job: sync mailboxes (Gmail, Outlook) not synced in the last interval."""
    cutoff = now - timedelta(minutes=get_settings().gmail_sync_interval_minutes)
    ids = (await db.scalars(
        select(Connection.id)
        .outerjoin(EmailSyncState, EmailSyncState.connection_id == Connection.id)
        .where(Connection.service.in_(MAIL_SERVICES), Connection.status == "active",
               (EmailSyncState.last_sync_at.is_(None)) | (EmailSyncState.last_sync_at <= cutoff))
        .order_by(EmailSyncState.last_sync_at.asc().nulls_first())
        .limit(20).with_for_update(of=Connection, skip_locked=True)
    )).all()
    if ids:
        # Claim them: the row locks end at the first commit below, so mark them as synced
        # now; another worker then skips them (a full sync is decided by history_id).
        claim = pg_insert(EmailSyncState).values(
            [{"connection_id": i, "last_sync_at": now} for i in ids])
        await db.execute(claim.on_conflict_do_update(
            index_elements=[EmailSyncState.connection_id], set_={"last_sync_at": now}))
        await db.commit()
    total = 0
    for connection_id in ids:
        # Loaded fresh each time: a rollback for an earlier mailbox expires loaded rows.
        conn = await db.get(Connection, connection_id)
        if conn is None or conn.status != "active":
            continue
        try:
            total += await sync(db, conn, now)
        except Exception:  # noqa: BLE001 - one bad mailbox must not stop the others
            log.exception("email_sync_failed_unexpectedly")
            await db.rollback()
    return total


# ---------- reading ----------

async def overview(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    """Counts across every connected mailbox, and how each one is doing."""
    conns = await mail_connections(db, user_id)
    counts = dict.fromkeys(CATEGORIES, 0)
    if conns:
        rows = (await db.execute(
            select(EmailMessage.category, func.count()).where(
                EmailMessage.connection_id.in_([c.id for c in conns]),
                EmailMessage.received_at >= utcnow() - timedelta(days=7))
            .group_by(EmailMessage.category))).all()
        counts.update({c: n for c, n in rows})
    mailboxes = []
    for conn in conns:
        state = await db.get(EmailSyncState, conn.id)
        mailboxes.append({
            "service": conn.service, "name": mailbox_name(conn), "status": conn.status,
            "email": conn.connected_email,
            "last_sync_at": state.last_sync_at if state else None,
            "last_error": state.last_error if state else None,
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
        "sync_days": await sync_days(db, user_id),
        "mailboxes": mailboxes,
    }


async def list_messages(db: AsyncSession, user_id: uuid.UUID,
                        category: str | None) -> list[EmailMessage]:
    q = select(EmailMessage).where(EmailMessage.owner_user_id == user_id)
    if category:
        q = q.where(EmailMessage.category == category)
    return list((await db.scalars(q.order_by(EmailMessage.received_at.desc()).limit(50))).all())


async def sources(db: AsyncSession, user_id: uuid.UUID) -> dict[uuid.UUID, str]:
    """Which service (gmail, outlook) each of the person's mailbox connections is."""
    rows = await db.execute(select(Connection.id, Connection.service).where(
        Connection.owner_user_id == user_id, Connection.service.in_(MAIL_SERVICES)))
    return {cid: service for cid, service in rows.all()}


async def _owned_thread(db: AsyncSession, user_id: uuid.UUID, thread_id: str) -> EmailMessage:
    row = await db.scalar(select(EmailMessage).where(
        EmailMessage.owner_user_id == user_id, EmailMessage.thread_id == thread_id)
        .order_by(EmailMessage.received_at.desc()).limit(1))
    if row is None:
        raise LookupError("Thread not found")
    return row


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


async def summarize_thread(db: AsyncSession, user_id: uuid.UUID,
                           thread_id: str) -> EmailThreadInsight:
    conn = await _thread_connection(db, user_id, thread_id)
    messages = await _thread(db, conn, thread_id)
    cached = await db.scalar(select(EmailThreadInsight).where(
        EmailThreadInsight.connection_id == conn.id, EmailThreadInsight.thread_id == thread_id))
    if cached and cached.message_count == len(messages):
        return cached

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

    insight = cached or EmailThreadInsight(owner_user_id=user_id, connection_id=conn.id,
                                           thread_id=thread_id, message_count=0,
                                           generated_by=generated_by)
    insight.message_count = len(messages)
    insight.summary = analysis.summary
    insight.action_items = [a.model_dump() for a in analysis.action_items]
    insight.needs_reply = analysis.needs_reply
    insight.generated_by = generated_by
    if cached is None:
        db.add(insight)
    await db.commit()
    return insight


async def propose_tasks(db: AsyncSession, user_id: uuid.UUID, thread_id: str,
                        indices: list[int] | None) -> list[Approval]:
    """Each action item becomes a task.create proposal (L2). Nothing is created yet."""
    insight = await db.scalar(select(EmailThreadInsight).where(
        EmailThreadInsight.owner_user_id == user_id, EmailThreadInsight.thread_id == thread_id))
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
    conn = await _thread_connection(db, user.id, thread_id)
    messages = await _thread(db, conn, thread_id)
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
    row = await _owned_thread(db, user_id, draft.thread_id)
    conn = await db.get(Connection, row.connection_id)
    where = mailbox_name(conn) if conn else "email"
    action = ProposedAction(action_type="email.draft.save", level=AutonomyLevel.L2_ACT,
                            summary=f"Save a reply to {draft.to} in your {where} drafts",
                            payload=draft.model_dump())
    return await approvals.create_proposal(db, user_id, "email", action)


async def _execute_save_draft(db: AsyncSession, user_id: uuid.UUID, approval_id: uuid.UUID,
                              raw: dict[str, Any]) -> dict:
    payload = DraftPayload.model_validate(raw)
    try:
        conn = await _thread_connection(db, user_id, payload.thread_id)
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
