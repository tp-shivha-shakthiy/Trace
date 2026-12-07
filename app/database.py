"""Database engine / session management and the SQLAlchemy declarative base."""

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

DB_CONNECT_TIMEOUT_SECONDS = 5


class Base(DeclarativeBase):
    """Declarative base shared by all ORM models."""


def build_engine(database_url: str) -> AsyncEngine:
    """Create an async SQLAlchemy engine from a ``postgresql+psycopg://`` URL."""
    # A bounded connect timeout makes an unreachable database fail fast
    # (e.g. /health returns 503 promptly) instead of hanging requests.
    return create_async_engine(
        database_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": DB_CONNECT_TIMEOUT_SECONDS},
        # Statement errors would otherwise embed bound values (OAuth tokens,
        # session digests, payloads) in exception text, which reaches logs
        # and sync_jobs.error_message.
        hide_parameters=True,
    )


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory bound to ``engine``."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)