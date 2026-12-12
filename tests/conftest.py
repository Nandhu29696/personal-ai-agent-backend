"""Test setup.

Tests that touch the database run against TEST_DATABASE_URL (the personal_ai_agent_test database)
and are skipped with a clear reason when it is not reachable. Pure unit tests always run.
"""

import asyncio
import os
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

os.environ.setdefault("APP_ENV", "local")
os.environ.setdefault("AUTH_DEV_LOGIN_ENABLED", "true")
# Most tests sign in with a password and want tokens straight away; test_login_confirm turns
# the emailed new-device confirmation on.
os.environ.setdefault("LOGIN_CONFIRM_ENABLED", "false")
# Same for the emailed code a new account must enter first (test_mfa turns it on).
os.environ.setdefault("EMAIL_VERIFICATION_REQUIRED", "false")
os.environ.setdefault("MFA_REQUIRED", "0")
os.environ.setdefault("JWT_SIGNING_KEY", "test-signing-key-that-is-long-enough")
os.environ.setdefault("GOOGLE_WEB_CLIENT_ID", "test-client.apps.googleusercontent.com")
os.environ.setdefault("GOOGLE_WEB_CLIENT_SECRET", "test-client-secret")
os.environ.setdefault("MICROSOFT_CLIENT_ID", "test-microsoft-client")
os.environ.setdefault("MICROSOFT_CLIENT_SECRET", "test-microsoft-secret")
# 32 zero bytes, url-safe base64 — test-only key
os.environ.setdefault("TOKEN_ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
# Tests never reach a real mail server, whatever .env says: a closed local port instead.
for _name, _value in {"HOST": "127.0.0.1", "PORT": "1", "USERNAME": "", "PASSWORD": ""}.items():
    os.environ[f"SMTP_{_name}"] = _value
_EMAIL = {"HOST": "127.0.0.1", "PORT": "1", "HOST_USER": "", "HOST_PASSWORD": ""}
for _name, _value in _EMAIL.items():
    os.environ[f"EMAIL_{_name}"] = _value
# Nor a real AI model: tests that need one fake it themselves.
for _name in ("BASE_URL", "API_KEY", "MODEL_FAST", "MODEL_GENERAL", "MODEL_ASSISTANT"):
    os.environ[f"LLM_{_name}"] = ""
os.environ["TRAVEL_CURRENCY"] = "GBP"  # tests check £ amounts, whatever .env prefers

from app.core import ratelimit  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base  # noqa: E402
from app.services import usage  # noqa: E402

app.state.telemetry_session_factory = None
usage.session_factory = None  # tests turn usage tracking on where they check it

TEST_DB_URL = get_settings().test_database_url


async def _prepare_schema(url: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.begin() as conn:
        # A clean schema each run, so tables left by older versions can't get in the way.
        # Only ever the test database: settings refuse to point it at the app database.
        await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS citext"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()


@pytest.fixture(scope="session")
def database_url() -> str:
    if not TEST_DB_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    try:
        asyncio.run(_prepare_schema(TEST_DB_URL))
    except (OSError, Exception) as exc:  # noqa: BLE001 - any connection failure means skip
        pytest.skip(f"Test database not reachable ({type(exc).__name__}). "
                    "Start it with: docker compose -f infra/docker-compose.yml up -d postgres")
    return TEST_DB_URL


@pytest.fixture
async def db_session_factory(database_url: str) -> AsyncIterator[async_sessionmaker]:
    engine = create_async_engine(database_url, poolclass=NullPool)
    async with engine.begin() as conn:
        # DELETE is far faster than TRUNCATE for a handful of rows; children go first.
        for table in reversed(Base.metadata.sorted_tables):
            await conn.execute(table.delete())
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(db_session_factory: async_sessionmaker) -> AsyncIterator[AsyncClient]:
    async def _override() -> AsyncIterator[AsyncSession]:
        async with db_session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
async def plain_client() -> AsyncIterator[AsyncClient]:
    """A client for endpoints that never touch the database."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture(autouse=True)
def _fresh_rate_limits() -> None:
    """Every test starts with empty counters and doesn't write telemetry to the app database."""
    ratelimit.reset()
    from app.integrations import open_meteo  # noqa: PLC0415
    open_meteo._air_cache.clear()  # air quality is cached for 30 minutes
    from app.email_agent import cache as email_cache  # noqa: PLC0415
    email_cache.clear()  # mail read live is kept in memory for a few minutes


EMPTY_FEED = b'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title></channel></rss>'


@pytest.fixture(autouse=True)
def _no_live_news(monkeypatch) -> None:
    """News is fetched live and cached in memory: every test starts with an empty cache, and
    feeds answer with no stories unless a test fakes them (never the real internet)."""
    import httpx  # noqa: PLC0415

    from app.news import service as news  # noqa: PLC0415
    news.reset()
    monkeypatch.setattr(news, "transport", httpx.MockTransport(
        lambda _request: httpx.Response(200, content=EMPTY_FEED)))


@pytest.fixture(autouse=True)
def _env_settings():  # noqa: ANN202
    """Settings an admin saved in one test don't carry over into the next."""
    from app.services import runtime_settings  # noqa: PLC0415
    runtime_settings.reset()
    yield
    runtime_settings.reset()
