"""Records what each agent spends: model tokens and calls to outside services.

Which agent is working comes from a context variable: the API sets it from the URL
(/api/v1/weather/... -> weather) and the worker from the job it runs. Model calls can also
name their agent directly. Recording never breaks the caller: errors are logged and dropped.
Nothing identifying is stored: hosts, not full URLs; token counts, not text.
"""

import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import httpx
from sqlalchemy import delete, insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.logging import log
from app.models import ApiUsage
from app.models.base import utcnow

# Set by app.main and app.worker; None turns recording off (the default in tests).
session_factory: async_sessionmaker | None = None
RETENTION_DAYS = 90

# Rows wait here and are written together: a moment later, or once there are enough. One
# insert per batch instead of a database connection and transaction per outside call (a
# Gmail sync makes hundreds), taken while the caller is still holding its own.
FLUSH_AFTER = 2.0  # seconds
FLUSH_AT = 100  # rows
MAX_PENDING = 5000  # if the database is down, keep the newest
_pending: list[dict[str, Any]] = []
_flusher: asyncio.Task | None = None

_agent: ContextVar[str] = ContextVar("usage_agent", default="system")

# URL prefix -> agent, for API requests.
PATH_AGENTS = {
    "/api/v1/tasks": "task", "/api/v1/reminders": "task", "/api/v1/calendar": "task",
    "/api/v1/agenda": "task", "/api/v1/notifications": "notification",
    "/api/v1/weather": "weather", "/api/v1/email": "email", "/api/v1/news": "news",
    "/api/v1/travel": "travel", "/api/v1/health": "health",
    "/api/v1/assistant": "assistant", "/api/v1/agents": "assistant",
    "/api/v1/integrations": "system", "/api/v1/approvals": "assistant",
}

# Worker job -> agent.
JOB_AGENTS = {
    "reminders": "task", "calendar": "task", "weather": "weather", "climate_watch": "weather",
    "gmail": "email", "news_refresh": "news",
    "news_digest": "news", "travel": "travel", "health": "health", "health_week": "health",
    "rules": "assistant", "brief": "assistant", "assistant_prune": "assistant",
    "document_index": "assistant",
    "deliver": "notification",
}


def current_agent() -> str:
    return _agent.get()


def agent_for_path(path: str) -> str:
    return next((a for p, a in PATH_AGENTS.items() if path.startswith(p)), "system")


@contextmanager
def acting_as(agent: str) -> Iterator[None]:
    token = _agent.set(agent)
    try:
        yield
    finally:
        _agent.reset(token)


def set_agent(agent: str) -> None:
    """For middleware: set for the rest of this request's task."""
    _agent.set(agent)


async def record(service: str, *, ok: bool, operation: str = "", agent: str | None = None,
                 model: str | None = None, http_status: int | None = None, latency_ms: int = 0,
                 prompt_tokens: int | None = None, completion_tokens: int | None = None) -> None:
    if session_factory is None:
        return
    _pending.append({
        "occurred_at": utcnow(), "agent": (agent or current_agent())[:32],
        "service": service[:32], "operation": operation[:120],
        "model": model[:120] if model else None, "ok": ok, "http_status": http_status,
        "latency_ms": max(0, latency_ms), "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0)})
    if len(_pending) > MAX_PENDING:
        del _pending[:len(_pending) - MAX_PENDING]
    if len(_pending) >= FLUSH_AT:
        await flush()
    else:
        _flush_soon()


def _flush_soon() -> None:
    global _flusher  # noqa: PLW0603 - one timer for the whole process
    if _flusher is None or _flusher.done():
        _flusher = asyncio.get_running_loop().create_task(_flush_later())


async def _flush_later() -> None:
    await asyncio.sleep(FLUSH_AFTER)
    await flush()


async def flush() -> None:
    """Write the waiting rows now. Called before usage is read and when shutting down."""
    factory = session_factory
    if factory is None or not _pending:
        return
    rows = _pending[:]
    _pending.clear()
    try:
        async with factory() as db:
            await db.execute(insert(ApiUsage), rows)
            await db.commit()
    except Exception:  # noqa: BLE001 - usage tracking must never break the real work
        log.exception("usage_record_failed", rows=len(rows))


def google_service(url: httpx.URL) -> str:
    host, path = url.host, url.path
    if host == "gmail.googleapis.com":
        return "gmail"
    if "/calendar/" in path:
        return "google_calendar"
    return "google_account"  # sign-in, tokens, user info


def microsoft_service(url: httpx.URL) -> str:
    return "outlook" if url.host == "graph.microsoft.com" else "microsoft_account"


def http_hooks(service: str | Any) -> dict[str, list]:
    """httpx event hooks recording one row per response. `service` is a name, or a function
    from the request URL to a name."""

    async def on_request(request: httpx.Request) -> None:
        request.extensions["usage_started"] = time.monotonic()

    async def on_response(response: httpx.Response) -> None:
        request = response.request
        started = request.extensions.get("usage_started", time.monotonic())
        name = service(request.url) if callable(service) else service
        await record(name, ok=response.status_code < 400, operation=request.url.host,
                     http_status=response.status_code,
                     latency_ms=int((time.monotonic() - started) * 1000))

    return {"request": [on_request], "response": [on_response]}


async def prune(now: Any | None = None) -> None:
    factory = session_factory
    if factory is None:
        return
    from datetime import timedelta

    cutoff = (now or utcnow()) - timedelta(days=RETENTION_DAYS)
    try:
        async with factory() as db:
            await db.execute(delete(ApiUsage).where(ApiUsage.occurred_at < cutoff))
            await db.commit()
    except Exception:  # noqa: BLE001
        log.exception("usage_prune_failed")
