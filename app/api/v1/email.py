from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user, user_rate_limit
from app.core.config import get_settings
from app.core.database import get_db
from app.email_agent import service as email
from app.integrations.connections import mail_connections
from app.integrations.errors import ProviderError
from app.models.base import utcnow
from app.schemas.phase1 import ApprovalOut
from app.services import approvals, llm

router = APIRouter(prefix="/email", tags=["email"])

Category = Literal["needs_reply", "bills", "updates", "low_priority", "other"]


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    gmail_id: str  # the provider's message id (Gmail or Outlook)
    thread_id: str
    source: Literal["gmail", "outlook"] = "gmail"
    from_name: str | None
    from_addr: str | None
    subject: str
    snippet: str
    received_at: datetime
    category: str
    is_unread: bool


class InsightOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    thread_id: str
    message_count: int
    summary: list[str]
    action_items: list[dict[str, Any]]
    needs_reply: bool
    generated_by: str


class TasksRequest(BaseModel):
    indices: list[int] | None = None


class DraftRequest(BaseModel):
    instructions: str | None = Field(default=None, max_length=500)


class DraftOut(BaseModel):
    thread_id: str
    to: str
    subject: str
    body: str
    in_reply_to: str | None
    generated_by: str


def _errors(exc: Exception) -> HTTPException:
    if isinstance(exc, email.EmailUnavailable):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    if isinstance(exc, LookupError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, llm.LLMError):
        return HTTPException(status.HTTP_502_BAD_GATEWAY, "The AI model didn't respond properly")
    if isinstance(exc, approvals.ApprovalError):
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    return HTTPException(status.HTTP_502_BAD_GATEWAY, "Your mailbox is unavailable right now")


HANDLED = (email.EmailUnavailable, LookupError, llm.LLMError, approvals.ApprovalError,
           ProviderError, email.httpx.HTTPError)


@router.get("/overview")
async def overview(current: CurrentUser = Depends(get_current_user),
                   db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    data = await email.overview(db, current.user.id)
    data["ai_enabled"] = llm.is_configured("general")
    # The app refreshes the page on the same schedule the worker syncs (set in .env).
    data["sync_interval_minutes"] = get_settings().gmail_sync_interval_minutes
    return data


@router.get("/messages", response_model=list[MessageOut])
async def messages(category: Category | None = Query(None),
                   current: CurrentUser = Depends(get_current_user),
                   db: AsyncSession = Depends(get_db)) -> list[MessageOut]:
    rows = await email.list_messages(db, current.user.id, category)
    source = await email.sources(db, current.user.id)
    return [MessageOut.model_validate(m).model_copy(
        update={"source": source.get(m.connection_id, "gmail")}) for m in rows]


class EmailSettingsIn(BaseModel):
    sync_days: int = Field(ge=email.MIN_SYNC_DAYS, le=email.RETENTION_DAYS)


@router.put("/settings", dependencies=[Depends(user_rate_limit("email_settings", 20, 600))])
async def update_settings(body: EmailSettingsIn, current: CurrentUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """How many days of inbox mail to fetch and keep."""
    await email.set_sync_days(db, current.user.id, body.sync_days, utcnow())
    return await overview(current, db)


@router.post("/sync", dependencies=[Depends(user_rate_limit("email_sync", 10, 600))])
async def sync_now(current: CurrentUser = Depends(get_current_user),
                   db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    user_id = current.user.id
    ids = [c.id for c in await mail_connections(db, user_id) if c.status == "active"]
    if not ids:
        raise HTTPException(status.HTTP_409_CONFLICT, email.NOT_CONNECTED)
    # If the worker syncs a mailbox at the same moment, sync() sees the clash and returns
    # 0 instead of failing: the other run has saved the messages.
    new = 0
    for connection_id in ids:
        conn = await db.get(email.Connection, connection_id)  # fresh after a rollback
        if conn is not None:
            new += await email.sync(db, conn, utcnow())
    return {"new_messages": new, **await email.overview(db, user_id)}


@router.get("/threads/{thread_id}/summary", response_model=InsightOut,
            dependencies=[Depends(user_rate_limit("email_summary", 60, 3600))])
async def summary(thread_id: str, current: CurrentUser = Depends(get_current_user),
                  db: AsyncSession = Depends(get_db)) -> InsightOut:
    try:
        return InsightOut.model_validate(
            await email.summarize_thread(db, current.user.id, thread_id))
    except HANDLED as exc:
        raise _errors(exc) from exc


@router.post("/threads/{thread_id}/tasks", response_model=list[ApprovalOut],
             status_code=status.HTTP_201_CREATED)
async def tasks_from_thread(thread_id: str, body: TasksRequest,
                            current: CurrentUser = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)) -> list[ApprovalOut]:
    """Action items become task proposals. Each needs the user's approval."""
    try:
        created = await email.propose_tasks(db, current.user.id, thread_id, body.indices)
    except HANDLED as exc:
        raise _errors(exc) from exc
    return [ApprovalOut.model_validate(a) for a in created]


@router.post("/threads/{thread_id}/draft", response_model=DraftOut,
             dependencies=[Depends(user_rate_limit("email_draft", 20, 3600))])
async def draft(thread_id: str, body: DraftRequest,
                current: CurrentUser = Depends(get_current_user),
                db: AsyncSession = Depends(get_db)) -> DraftOut:
    """A private draft in the app (L1). Nothing is saved to the mailbox."""
    try:
        return DraftOut(**await email.draft_reply(db, current.user, thread_id, body.instructions))
    except HANDLED as exc:
        raise _errors(exc) from exc


@router.post("/threads/{thread_id}/draft/save", response_model=ApprovalOut,
             status_code=status.HTTP_201_CREATED)
async def save_draft(thread_id: str, body: DraftOut,
                     current: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> ApprovalOut:
    """Propose saving the draft in Gmail or Outlook (L2). It runs only after approval, and is
    never sent."""
    payload = email.DraftPayload(thread_id=thread_id, to=body.to, subject=body.subject,
                                 body=body.body, in_reply_to=body.in_reply_to)
    try:
        return ApprovalOut.model_validate(
            await email.propose_save_draft(db, current.user.id, payload))
    except HANDLED as exc:
        raise _errors(exc) from exc
