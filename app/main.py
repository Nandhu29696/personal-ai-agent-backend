from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import router as v1_router
from app.core.config import get_settings
from app.core.database import SessionLocal, get_db
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware
from app.services import usage

configure_logging()
settings = get_settings()
settings.require_safe()  # refuse to start a server with laptop settings


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await usage.flush()  # the last few calls' usage, before the server stops


app = FastAPI(
    lifespan=lifespan,
    title="Personal AI Agent API",
    version="0.1.0",
    docs_url="/docs" if settings.app_env in {"local", "test"} else None,
    redoc_url=None,
)
app.state.telemetry_session_factory = SessionLocal
usage.session_factory = SessionLocal

if settings.cors_allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["Authorization", "Content-Type", "X-Client", "X-Request-ID"],
        # Paged admin lists; how long to wait after a 429 (the email code countdown).
        expose_headers=["X-Total-Count", "Retry-After"],
    )

app.add_middleware(RequestContextMiddleware)  # outermost: wraps CORS and errors
app.include_router(v1_router)


@app.get("/health", tags=["health"])
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/db", tags=["health"])
async def health_db(db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    await db.execute(text("SELECT 1"))
    return {"status": "ok"}
