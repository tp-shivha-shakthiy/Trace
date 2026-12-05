"""Disposable PostgreSQL databases for migration tests.

Migration tests never use the application test database (``trace_test``) or
any other existing database. Instead ``TRACE_ALEMBIC_TEST_DATABASE_URL`` names
a PostgreSQL *server* (through its maintenance database, normally
``postgres``) on which every test creates its own uniquely named database,
proves it is empty, and drops exactly that database afterwards.

Safety rules, enforced by :func:`resolve_alembic_server_url`:

* Not configured -> skip locally, fail under CI (``CI`` env var set), so CI
  can never silently skip the migration tests.
* The host must be local (localhost / 127.0.0.1 / ::1) unless
  ``TRACE_ALEMBIC_TEST_ALLOW_REMOTE=1`` is set explicitly.
* The URL must not point at the application test database or the
  application database.
* Only databases whose names start with :data:`DISPOSABLE_PREFIX` and that
  were created by this process are ever dropped.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from uuid import uuid4

from app.config import Settings
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import NullPool

ALEMBIC_TEST_URL_ENV = "TRACE_ALEMBIC_TEST_DATABASE_URL"
ALLOW_REMOTE_ENV = "TRACE_ALEMBIC_TEST_ALLOW_REMOTE"
DISPOSABLE_PREFIX = "trace_alembic_test_"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class AlembicTestDatabaseError(Exception):
    """The disposable-database configuration is missing or unsafe."""

    def __init__(self, message: str, *, skip: bool = False) -> None:
        super().__init__(message)
        self.skip = skip


def _normalize(url: str) -> URL:
    # Reuse TRACE's own postgres:// -> postgresql+psycopg:// normalization.
    return make_url(Settings(database_url=url).database_url)


def _same_database(a: URL, b: URL) -> bool:
    return (a.host, a.port or 5432, a.database) == (b.host, b.port or 5432, b.database)


def resolve_alembic_server_url(
    environ: Mapping[str, str], *, protected_urls: list[str]
) -> URL:
    """Return the validated server URL, or raise AlembicTestDatabaseError."""
    raw = environ.get(ALEMBIC_TEST_URL_ENV, "").strip()
    if not raw:
        message = (
            f"{ALEMBIC_TEST_URL_ENV} is not set. Point it at a local PostgreSQL "
            "server's maintenance database (e.g. "
            "postgresql+psycopg://trace:trace@localhost:5432/postgres); each "
            "migration test creates and drops its own database there."
        )
        raise AlembicTestDatabaseError(message, skip=not environ.get("CI"))

    url = _normalize(raw)
    if url.get_backend_name() != "postgresql":
        raise AlembicTestDatabaseError(
            f"{ALEMBIC_TEST_URL_ENV} must be a PostgreSQL URL."
        )
    if url.host not in LOCAL_HOSTS and environ.get(ALLOW_REMOTE_ENV) != "1":
        raise AlembicTestDatabaseError(
            f"{ALEMBIC_TEST_URL_ENV} points at non-local host {url.host!r}. "
            f"Set {ALLOW_REMOTE_ENV}=1 only for a server that is itself "
            "disposable."
        )
    for protected in protected_urls:
        if _same_database(url, _normalize(protected)):
            raise AlembicTestDatabaseError(
                f"{ALEMBIC_TEST_URL_ENV} must not point at the application or "
                f"application test database ({url.database!r}). Use the "
                "server's maintenance database, e.g. 'postgres'."
            )
    return url


def protected_database_urls(test_database_url: str) -> list[str]:
    """URLs migration tests must never be pointed at."""
    return [
        test_database_url,
        os.environ.get("DATABASE_URL") or Settings.model_fields["database_url"].default,
    ]


def create_disposable_database(server_url: URL) -> URL:
    """Create a new, empty, uniquely named database and return its URL."""
    name = f"{DISPOSABLE_PREFIX}{uuid4().hex[:12]}"
    admin = create_engine(server_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin.dispose()

    url = server_url.set(database=name)
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            tables = conn.execute(
                text(
                    "SELECT count(*) FROM pg_tables "
                    "WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
                )
            ).scalar_one()
    finally:
        engine.dispose()
    if tables:
        drop_disposable_database(server_url, url)
        raise AlembicTestDatabaseError(
            f"Newly created database {name!r} is not empty ({tables} tables); "
            "the server's template database is not clean."
        )
    return url


def drop_disposable_database(server_url: URL, database_url: URL) -> None:
    """Drop a database created by :func:`create_disposable_database`."""
    name = database_url.database or ""
    if not name.startswith(DISPOSABLE_PREFIX):
        raise AlembicTestDatabaseError(f"Refusing to drop non-disposable {name!r}.")
    admin = create_engine(server_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        admin.dispose()
