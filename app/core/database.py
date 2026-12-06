from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings

engine = create_async_engine(
    get_settings().database_url, pool_pre_ping=True, pool_size=5, max_overflow=10
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_db() -> AsyncIterator[AsyncSession]:
    from app.services import runtime_settings  # noqa: PLC0415 - imports this module

    async with SessionLocal() as session:
        # Settings an admin saved in another process: picked up within half a minute.
        await runtime_settings.reload_if_stale(session)
        if session.in_transaction():
            await session.commit()  # end the read, so the request starts clean
        yield session
