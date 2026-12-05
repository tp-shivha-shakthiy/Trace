"""Tests for the Alembic migration environment (infrastructure only).

These tests never run a migration: they load the Alembic configuration, run
``migrations/env.py`` against the test database with a no-op migration
function, and inspect what the environment configured.

Alembic creates its ``alembic_version`` table whenever env.py runs, even with
nothing to apply. The ``trace_database_url`` fixture drops that table again if
these tests created it, so the test database is left as it was found.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from app.config import get_settings
from app.database import Base
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError
from tests.conftest import TEST_DATABASE_URL

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_TABLES = {
    "developers",
    "repositories",
    "github_events",
    "fetched_developers",
    "sync_jobs",
    "auth_sessions",
}


def _alembic_config() -> Config:
    return Config(str(REPO_ROOT / "alembic.ini"))


def _has_version_table(engine) -> bool:
    return inspect(engine).has_table("alembic_version")


@pytest.fixture
def trace_database_url(monkeypatch):
    """Point TRACE settings (and therefore Alembic) at a given database URL."""
    engine = create_engine(TEST_DATABASE_URL)
    had_version_table = _has_version_table(engine)

    def _set(url: str) -> None:
        monkeypatch.setenv("DATABASE_URL", url)
        get_settings.cache_clear()

    yield _set

    get_settings.cache_clear()
    if not had_version_table and _has_version_table(engine):
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE alembic_version"))
    engine.dispose()


def _run_env(config: Config) -> dict:
    """Execute migrations/env.py online with a no-op migration step.

    Returns the options env.py passed to ``context.configure`` and the URL of
    the connection it opened.
    """
    script = ScriptDirectory.from_config(config)
    captured: dict = {}

    def _no_migrations(_revision, migration_context):
        captured["opts"] = migration_context.opts
        captured["url"] = migration_context.connection.engine.url
        return []

    with EnvironmentContext(config, script, fn=_no_migrations):
        script.run_env()
    return captured


def test_alembic_config_loads():
    config = _alembic_config()
    script = ScriptDirectory.from_config(config)

    assert Path(script.dir) == REPO_ROOT / "migrations"
    assert Path(script.versions) == REPO_ROOT / "migrations" / "versions"
    # A single linear history rooted at the baseline.
    assert script.get_heads() == ["0001"]
    assert script.get_revision("0001").down_revision is None


def test_alembic_ini_holds_no_database_url():
    assert _alembic_config().get_main_option("sqlalchemy.url") is None


def test_all_models_registered_on_metadata():
    import app.models  # noqa: F401

    assert EXPECTED_TABLES <= set(Base.metadata.tables)


def test_env_connects_with_trace_configured_url(trace_database_url):
    trace_database_url(TEST_DATABASE_URL)

    captured = _run_env(_alembic_config())

    assert captured["url"].render_as_string(hide_password=False) == TEST_DATABASE_URL
    assert captured["url"].drivername == "postgresql+psycopg"


def test_env_normalizes_plain_postgres_url(trace_database_url):
    # Hosted providers (e.g. Render) hand out postgres:// URLs.
    plain = TEST_DATABASE_URL.replace("postgresql+psycopg://", "postgres://", 1)
    trace_database_url(plain)

    captured = _run_env(_alembic_config())

    assert captured["url"].drivername == "postgresql+psycopg"


def test_env_targets_trace_metadata_with_comparison_options(trace_database_url):
    trace_database_url(TEST_DATABASE_URL)

    opts = _run_env(_alembic_config())["opts"]

    assert opts["target_metadata"] is Base.metadata
    assert EXPECTED_TABLES <= set(opts["target_metadata"].tables)
    assert opts["compare_type"] is True
    assert opts["compare_server_default"] is True


def test_env_applies_no_revisions(trace_database_url):
    trace_database_url(TEST_DATABASE_URL)
    _run_env(_alembic_config())
    engine = create_engine(TEST_DATABASE_URL)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT version_num FROM alembic_version"))
            assert rows.fetchall() == []
    finally:
        engine.dispose()


def test_env_uses_settings_not_a_fallback(trace_database_url):
    # A URL nothing listens on must make env.py fail: proof it does not fall
    # back to alembic.ini or a default database.
    trace_database_url("postgresql+psycopg://nobody:nothing@127.0.0.1:1/missing")

    with pytest.raises(OperationalError):
        command.current(_alembic_config())
