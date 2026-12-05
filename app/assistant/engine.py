"""The assistant's conversation engine, shared by chat and voice.

One turn: store what the user said, then let the model answer, calling tools on the way (at
most MAX_STEPS model calls). Everything streams out as events, and every message (tool calls
and their results included) is stored so the next turn has the context.

Safety lives here and in the tools, not in the prompt alone: tools are scoped to the user,
phase 1 tools only read, health is only offered with AI opted in, and text written by other
people reaches the model wrapped as untrusted data.
"""

import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assistant.tools import Tool, ToolContext, ToolResult, available_tools
from app.core.config import get_settings
from app.core.logging import log
from app.models import AssistantMessage, Conversation, User
from app.services import llm, usage
from app.services.timeutil import day_bounds, user_zone
from app.weather import service as weather_service

MAX_STEPS = 6          # model calls in one turn; the last one may not call tools
HISTORY = 24           # earlier messages sent with each turn
TURN_SECONDS = 120     # after this, the assistant answers with what it has
DATA_TAG = "tool_data"

Event = dict[str, Any]


async def messages_today(db: AsyncSession, user_id: uuid.UUID, now: datetime) -> int:
    start, end = day_bounds(now, await user_zone(db, user_id))
    return await db.scalar(select(func.count()).select_from(AssistantMessage).where(
        AssistantMessage.owner_user_id == user_id, AssistantMessage.role == "user",
        AssistantMessage.created_at >= start, AssistantMessage.created_at < end)) or 0


async def _system_prompt(db: AsyncSession, user: User, ctx: ToolContext) -> str:
    local = ctx.now.astimezone(ctx.tz)
    places = [f"{p.label} ({p.name.split(',')[0]})"
              for p in await weather_service.places(db, user.id)]
    name = user.display_name or "the user"
    return "\n".join([
        "You are Personal AI Agent, a personal assistant. You talk with the user in a chat "
        "and by voice, so keep answers short, warm and easy to listen to: plain sentences, "
        "no tables or headings, a short list only when it helps.",
        f"The user is {name}. It is {local:%A} {local.day} {local:%B %Y}, {local:%H:%M} "
        f"({ctx.tz.key}).",
        f"Saved places: {', '.join(places) if places else 'none yet'}.",
        "Use the tools to look up the user's tasks, calendar, reminders, weather, email, "
        "news, trips and health. Never invent tasks, events, emails, numbers or news: if a "
        "tool doesn't give it, say you don't know. If a tool reports an error, say so plainly "
        "and suggest where in the app to fix it.",
        "For now you can only look things up. If the user asks you to change something (add "
        "or finish a task, set a reminder, send or draft an email, book, log health data), "
        "say you can't do that from chat yet and name the page where they can: Tasks, Email, "
        "Weather, Travel or Health. Never say you did something you didn't do.",
        "Health: general wellness only. Never diagnose, never give medical advice or change a "
        "dose; suggest a doctor or pharmacist for medical questions.",
        llm.untrusted_rule(DATA_TAG),
    ])


def _for_model(m: AssistantMessage) -> dict[str, Any]:
    if m.role == "tool":
        return {"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content}
    out: dict[str, Any] = {"role": m.role, "content": m.content}
    if m.tool_calls:
        out["tool_calls"] = m.tool_calls
    return out


async def _history(db: AsyncSession, conversation_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = list((await db.scalars(
        select(AssistantMessage).where(AssistantMessage.conversation_id == conversation_id)
        .order_by(AssistantMessage.created_at.desc(), AssistantMessage.id)
        .limit(HISTORY))).all())[::-1]
    # Start at a user message, so no tool result is cut off from the call that asked for it.
    while rows and rows[0].role != "user":
        rows.pop(0)
    return [_for_model(m) for m in rows]


async def _run_tool(ctx: ToolContext, call: llm.ToolCall,
                    offered: dict[str, Tool]) -> tuple[ToolResult, bool]:
    """Run one tool call. Returns the result and whether it worked."""
    tool = offered.get(call.name)
    if tool is None:
        return ToolResult({"error": f"There is no tool called {call.name}."}), False
    try:
        args = tool.args.model_validate(json.loads(call.arguments or "{}"))
    except (ValueError, ValidationError) as exc:
        return ToolResult({"error": f"Bad arguments for {call.name}: {str(exc)[:300]}"}), False
    try:
        # A savepoint: a tool that fails undoes only its own work, not the conversation's.
        async with ctx.db.begin_nested():
            with usage.acting_as(tool.agent):
                return await tool.run(ctx, args), True
    except Exception:  # noqa: BLE001 - a failing tool must not end the conversation
        log.exception("assistant_tool_failed", tool=call.name)
        return ToolResult({"error": f"{call.name} failed. Try again later."}), False


async def start(db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID | None,
                text: str, now: datetime) -> Conversation:
    """Store the user's message (in a new conversation if none is given). Commits."""
    if conversation_id is None:
        conv = Conversation(owner_user_id=user_id, title=" ".join(text.split())[:80],
                            created_at=now, updated_at=now)
        db.add(conv)
        await db.flush()
    else:
        conv = await db.get(Conversation, conversation_id)
        if conv is None or conv.owner_user_id != user_id:
            raise LookupError("conversation")
        conv.updated_at = now
    db.add(AssistantMessage(conversation_id=conv.id, owner_user_id=user_id, role="user",
                            content=text, created_at=now))
    await db.commit()
    return conv


async def reply(db: AsyncSession, user_id: uuid.UUID, conv: Conversation,
                now: datetime) -> AsyncIterator[Event]:
    """The assistant's answer to the last user message, as events:
    text {delta} · tool {id, name, status: running|done|error, card?} · done {message_id}
    · error {message}."""
    user = await db.get(User, user_id)
    if user is None:
        return
    ctx = ToolContext(db=db, user_id=user_id, tz=await user_zone(db, user_id), now=now)
    offered = {t.name: t for t in await available_tools(ctx)}
    schemas = [t.schema() for t in offered.values()]
    messages = [{"role": "system", "content": await _system_prompt(db, user, ctx)},
                *await _history(db, conv.id)]
    deadline = time.monotonic() + TURN_SECONDS
    step = 0

    def stamp() -> datetime:
        # Strictly increasing times keep the stored order the order things happened.
        nonlocal step
        step += 1
        return now + timedelta(microseconds=step)

    for attempt in range(MAX_STEPS):
        last = attempt == MAX_STEPS - 1 or time.monotonic() > deadline
        answer: llm.ChatReply | None = None
        try:
            async for item in llm.chat_stream(messages, [] if last else schemas,
                                              agent="assistant"):
                if isinstance(item, str):
                    yield {"type": "text", "delta": item}
                else:
                    answer = item
        except llm.LLMNotConfigured:
            yield {"type": "error", "message": "The assistant needs an AI model. An admin can "
                                               "set one up (LLM_BASE_URL)."}
            return
        except llm.LLMError:
            yield {"type": "error", "message": "The assistant couldn't reach the AI model. "
                                               "Try again in a moment."}
            return
        if answer is None:  # the stream ended without a reply
            answer = llm.ChatReply("")

        if not answer.tool_calls or last:
            text = answer.text.strip() or "Sorry, I don't have an answer for that."
            if not answer.text.strip():
                yield {"type": "text", "delta": text}
            msg = AssistantMessage(conversation_id=conv.id, owner_user_id=user_id,
                                   role="assistant", content=text, created_at=stamp())
            db.add(msg)
            conv.updated_at = now
            await db.commit()
            yield {"type": "done", "message_id": str(msg.id), "conversation_id": str(conv.id)}
            return

        calls = [{"id": c.id, "type": "function",
                  "function": {"name": c.name, "arguments": c.arguments}}
                 for c in answer.tool_calls]
        db.add(AssistantMessage(conversation_id=conv.id, owner_user_id=user_id,
                                role="assistant", content=answer.text, tool_calls=calls,
                                created_at=stamp()))
        messages.append({"role": "assistant", "content": answer.text, "tool_calls": calls})
        for call in answer.tool_calls:
            yield {"type": "tool", "id": call.id, "name": call.name, "status": "running"}
            result, ok = await _run_tool(ctx, call, offered)
            content = json.dumps(result.data, ensure_ascii=False, default=str)
            if result.untrusted:
                content = llm.untrusted(DATA_TAG, content, limit=8000)
            db.add(AssistantMessage(conversation_id=conv.id, owner_user_id=user_id,
                                    role="tool", content=content, tool_call_id=call.id,
                                    tool_name=call.name, card=result.card if ok else None,
                                    created_at=stamp()))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
            yield {"type": "tool", "id": call.id, "name": call.name,
                   "status": "done" if ok else "error", "card": result.card if ok else None}
        await db.commit()


async def prune(db: AsyncSession, now: datetime) -> int:
    """Worker job: delete conversations nobody has touched for the retention period."""
    cutoff = now - timedelta(days=get_settings().assistant_retention_days)
    res = await db.execute(delete(Conversation).where(Conversation.updated_at < cutoff))
    await db.commit()
    return res.rowcount or 0
