"""Alembic migration environment for TRACE.

* The database URL comes from TRACE's settings (``app.config``), never from
  ``alembic.ini``. ``Settings`` already normalizes ``postgres://`` and
  ``postgresql://`` URLs to the async ``postgresql+psycopg://`` driver.
* Importing ``app.models`` registers every ORM table on ``Base.metadata``
  before autogenerate compares it against the database.
* Online migrations run on SQLAlchemy's async engine; Alembic's synchronous
  migration API is bridged with ``AsyncConnection.run_sync``.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

import app.models  # noqa: F401  (registers all tables on Base.metadata)
from alembic import context
from app import _loop
from app.config import get_settings
from app.database import DB_CONNECT_TIMEOUT_SECONDS, Base
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def get_database_url() -> str:
    """Return the database URL from TRACE configuration."""
    return get_settings().database_url


def _configure_options() -> dict:
    return {
        "target_metadata": target_metadata,
        # Detect column type changes (e.g. String(255) -> Text, JSON -> JSONB).
        "compare_type": True,
        # Detect server_default changes (e.g. DEFAULT now(), DEFAULT FALSE).
        "compare_server_default": True,
    }


def run_migrations_offline() -> None:
    """Emit SQL to stdout (``alembic upgrade --sql``) without connecting."""
    context.configure(
        url=get_database_url(),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **_configure_options(),
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, **_configure_options())
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    # NullPool: a migration run is a one-shot process, so pooling only adds
    # connections that outlive the run.
    engine = create_async_engine(
        get_database_url(),
        poolclass=pool.NullPool,
        connect_args={"connect_timeout": DB_CONNECT_TIMEOUT_SECONDS},
    )
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    # psycopg's async driver cannot use Windows' default ProactorEventLoop.
    _loop.configure_asyncio_policy()
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
