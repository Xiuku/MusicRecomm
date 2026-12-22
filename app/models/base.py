from typing import AsyncGenerator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool

from app.core.config import settings

_NORMALIZED_DB_URL = settings.DATABASE_URL
_DB_CONNECT_ARGS = dict(settings.DB_CONNECT_ARGS)

if not _NORMALIZED_DB_URL.startswith("postgresql+asyncpg://"):
    raise RuntimeError(
        "Only PostgreSQL (postgresql+asyncpg://, postgresql://, or postgres://) is supported. "
        "Please check DATABASE_URL in .env."
    )

# Use NullPool in automated test environment to avoid cross-event-loop connection reuse;
# use resilient QueuePool with pre-ping & SSL support for local and cloud-managed PostgreSQL.
if settings.ENVIRONMENT == "testing":
    engine = create_async_engine(
        _NORMALIZED_DB_URL,
        echo=False,
        future=True,
        poolclass=NullPool,
        connect_args=_DB_CONNECT_ARGS,
    )
else:
    engine = create_async_engine(
        _NORMALIZED_DB_URL,
        echo=False,
        future=True,
        pool_size=10,
        max_overflow=20,
        pool_pre_ping=True,
        pool_recycle=300,
        connect_args=_DB_CONNECT_ARGS,
    )

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()
