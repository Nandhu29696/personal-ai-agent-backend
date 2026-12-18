"""Chat with the assistant: one streamed endpoint for chat and voice, plus the conversations.

POST /assistant/chat answers with Server-Sent Events, one JSON event per `data:` line:
  start {conversation_id} · text {delta} · tool {id, name, status, card?}
  · done {message_id, conversation_id} · error {message}
"""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user, user_rate_limit
from app.assistant import engine
from app.core.config import get_settings
from app.core.database import SessionLocal, get_db
from app.core.ratelimit import rate_limit
from app.models import AssistantMessage, Conversation, User
from app.models.base import utcnow
from app.services import llm

router = APIRouter(prefix="/assistant", tags=["assistant"])


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: uuid.UUID | None = None
    # The language to answer in, as a tag such as "ta-IN" (voice sends the one picked).
    language: str | None = Field(default=None, pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]{2,4})?$")
    # Where it was asked: typed in the chat, or spoken to the voice assistant. Only used when
    # a new conversation starts.
    source: Literal["chat", "voice"] = "chat"


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str
    source: str = "chat"
    updated_at: datetime


class MessageOut(BaseModel):
    id: uuid.UUID
    role: str  # user | assistant | tool
    content: str = ""  # empty for tool items: they have a card
    tool_name: str | None = None
    card: dict | None = None
    created_at: datetime


class ConversationDetail(ConversationOut):
    messages: list[MessageOut]


def _sse(event: dict) -> bytes:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode()


@router.post("/chat", dependencies=[Depends(rate_limit("assistant_chat", 30, 60)),
                                    Depends(user_rate_limit("assistant_chat_user", 20, 60))])
async def chat(body: ChatIn, current: CurrentUser = Depends(get_current_user),
               db: AsyncSession = Depends(get_db)) -> StreamingResponse:
    if not llm.is_configured("assistant"):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "The assistant needs an AI model. An admin can set one up.")
    user_id = current.user.id
    now = utcnow()
    if body.conversation_id is not None:
        conv = await db.get(Conversation, body.conversation_id)
        if conv is None or conv.owner_user_id != user_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    # Count and store the message under a lock on the user's row: two messages sent at once
    # can't both slip in under the daily limit. engine.start commits, which releases it.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    if await engine.messages_today(db, user_id, now) >= get_settings().assistant_daily_messages:
        await db.rollback()
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "You've reached today's assistant limit. It resets at midnight.")
    conv_id = (await engine.start(db, user_id, body.conversation_id, body.message, now,
                                  body.source)).id

    async def events() -> AsyncIterator[bytes]:
        # Its own session: the request's one may close before the stream ends.
        async with SessionLocal() as session:
            conv = await session.get(Conversation, conv_id)
            yield _sse({"type": "start", "conversation_id": str(conv_id)})
            async for event in engine.reply(session, user_id, conv, now, body.language):
                yield _sse(event)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/conversations", response_model=list[ConversationOut])
async def list_conversations(response: Response, limit: int = Query(20, ge=1, le=100),
                             offset: int = Query(0, ge=0),
                             source: Literal["chat", "voice"] | None = None,
                             current: CurrentUser = Depends(get_current_user),
                             db: AsyncSession = Depends(get_db)) -> list[Conversation]:
    mine = Conversation.owner_user_id == current.user.id
    if source is not None:
        mine = mine & (Conversation.source == source)
    response.headers["X-Total-Count"] = str(
        await db.scalar(select(func.count()).select_from(Conversation).where(mine)) or 0)
    return list((await db.scalars(select(Conversation).where(mine)
                                  .order_by(Conversation.updated_at.desc())
                                  .limit(limit).offset(offset))).all())


async def _owned(db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID) -> Conversation:
    conv = await db.get(Conversation, conversation_id)
    if conv is None or conv.owner_user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    return conv


@router.get("/conversations/{conversation_id}", response_model=ConversationDetail)
async def read_conversation(conversation_id: uuid.UUID,
                            current: CurrentUser = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)) -> ConversationDetail:
    conv = await _owned(db, current.user.id, conversation_id)
    rows = (await db.scalars(select(AssistantMessage)
                             .where(AssistantMessage.conversation_id == conv.id)
                             .order_by(AssistantMessage.created_at, AssistantMessage.id))).all()
    shown = []
    for m in rows:
        if m.role == "tool":
            if m.card:  # what the app shows; the raw data was for the model
                shown.append(MessageOut(id=m.id, role="tool", tool_name=m.tool_name,
                                        card=m.card, created_at=m.created_at))
        elif m.content.strip():  # skip the empty "calling tools" steps
            shown.append(MessageOut(id=m.id, role=m.role, content=m.content,
                                    created_at=m.created_at))
    return ConversationDetail(id=conv.id, title=conv.title, source=conv.source,
                              updated_at=conv.updated_at, messages=shown)


@router.delete("/conversations/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(conversation_id: uuid.UUID,
                              current: CurrentUser = Depends(get_current_user),
                              db: AsyncSession = Depends(get_db)) -> None:
    conv = await _owned(db, current.user.id, conversation_id)
    await db.execute(delete(Conversation).where(Conversation.id == conv.id))
    await db.commit()
