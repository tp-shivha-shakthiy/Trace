"""Tests for the Alembic migration environment.

Configuration tests need no database. Tests that execute
``migrations/env.py`` run against a disposable database created for the test
(see ``tests/disposable_db.py``), never the application test database.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from app.database import Base
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import OperationalError
from tests.disposable_db import (
    ALEMBIC_TEST_URL_ENV,
    ALLOW_REMOTE_ENV,
    DISPOSABLE_PREFIX,
    AlembicTestDatabaseError,
    drop_disposable_database,
    resolve_alembic_server_url,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_TABLES = {
    "developers",
    "repositories",
    "github_events",
    "fetched_developers",
    "sync_jobs",
    "auth_sessions",
}

APP_TEST_DB = "postgresql+psycopg://trace:trace@localhost:5432/trace_test"
APP_DB = "postgresql+psycopg://trace:trace@localhost:5432/trace"
PROTECTED = [APP_TEST_DB, APP_DB]
SERVER = "postgresql+psycopg://trace:trace@localhost:5432/postgres"


def _alembic_config() -> Config:
    return Config(str(REPO_ROOT / "alembic.ini"))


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


# --- configuration (no database) -------------------------------------------


def test_alembic_config_loads():
    config = _alembic_config()
    script = ScriptDirectory.from_config(config)

    assert Path(script.dir) == REPO_ROOT / "migrations"
    assert Path(script.versions) == REPO_ROOT / "migrations" / "versions"
    # A single linear history rooted at the baseline.
    assert script.get_heads() == ["0008"]
    assert script.get_revision("0008").down_revision == "0007"
    assert script.get_revision("0007").down_revision == "0006"
    assert script.get_revision("0006").down_revision == "0005"
    assert script.get_revision("0005").down_revision == "0004"
    assert script.get_revision("0004").down_revision == "0003"
    assert script.get_revision("0003").down_revision == "0002"
    assert script.get_revision("0002").down_revision == "0001"
    assert script.get_revision("0001").down_revision is None


def test_alembic_ini_holds_no_database_url():
    assert _alembic_config().get_main_option("sqlalchemy.url") is None


def test_all_models_registered_on_metadata():
    import app.models  # noqa: F401

    assert EXPECTED_TABLES <= set(Base.metadata.tables)


# --- disposable-database safety rules (no database) ------------------------


def test_unconfigured_server_skips_locally():
    with pytest.raises(AlembicTestDatabaseError) as exc:
        resolve_alembic_server_url({}, protected_urls=PROTECTED)
    assert exc.value.skip is True


def test_unconfigured_server_fails_under_ci():
    with pytest.raises(AlembicTestDatabaseError) as exc:
        resolve_alembic_server_url({"CI": "true"}, protected_urls=PROTECTED)
    assert exc.value.skip is False


@pytest.mark.parametrize("url", [APP_TEST_DB, APP_DB])
def test_application_databases_are_refused(url):
    with pytest.raises(AlembicTestDatabaseError, match="must not point at"):
        resolve_alembic_server_url(
            {ALEMBIC_TEST_URL_ENV: url}, protected_urls=PROTECTED
        )


def test_plain_postgres_url_to_protected_database_is_refused():
    plain = APP_TEST_DB.replace("postgresql+psycopg://", "postgres://", 1)
    with pytest.raises(AlembicTestDatabaseError, match="must not point at"):
        resolve_alembic_server_url(
            {ALEMBIC_TEST_URL_ENV: plain}, protected_urls=PROTECTED
        )


def test_remote_host_is_refused_without_opt_in():
    remote = "postgresql+psycopg://u:p@db.example.com:5432/postgres"
    with pytest.raises(AlembicTestDatabaseError, match="non-local host"):
        resolve_alembic_server_url(
            {ALEMBIC_TEST_URL_ENV: remote}, protected_urls=PROTECTED
        )
    url = resolve_alembic_server_url(
        {ALEMBIC_TEST_URL_ENV: remote, ALLOW_REMOTE_ENV: "1"},
        protected_urls=PROTECTED,
    )
    assert url.host == "db.example.com"


def test_local_maintenance_database_is_accepted():
    url = resolve_alembic_server_url(
        {ALEMBIC_TEST_URL_ENV: SERVER}, protected_urls=PROTECTED
    )
    assert url.database == "postgres"
    assert url.drivername == "postgresql+psycopg"


def test_only_disposable_databases_can_be_dropped():
    server = resolve_alembic_server_url(
        {ALEMBIC_TEST_URL_ENV: SERVER}, protected_urls=PROTECTED
    )
    for name in ("trace_test", "trace", "postgres"):
        with pytest.raises(AlembicTestDatabaseError, match="Refusing to drop"):
            drop_disposable_database(server, server.set(database=name))


# --- env.py against a disposable database ----------------------------------


def test_disposable_database_is_fresh_and_isolated(disposable_database_url):
    engine = create_engine(disposable_database_url)
    try:
        assert engine.url.database.startswith(DISPOSABLE_PREFIX)
        assert inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


def test_env_connects_with_trace_configured_url(
    disposable_database_url, point_settings_at
):
    point_settings_at(disposable_database_url)

    captured = _run_env(_alembic_config())

    rendered = captured["url"].render_as_string(hide_password=False)
    assert rendered == disposable_database_url
    assert captured["url"].drivername == "postgresql+psycopg"


def test_env_normalizes_plain_postgres_url(disposable_database_url, point_settings_at):
    # Hosted providers (e.g. Render) hand out postgres:// URLs.
    plain = disposable_database_url.replace("postgresql+psycopg://", "postgres://", 1)
    point_settings_at(plain)

    captured = _run_env(_alembic_config())

    assert captured["url"].drivername == "postgresql+psycopg"


def test_env_targets_trace_metadata_with_comparison_options(
    disposable_database_url, point_settings_at
):
    point_settings_at(disposable_database_url)

    opts = _run_env(_alembic_config())["opts"]

    assert opts["target_metadata"] is Base.metadata
    assert EXPECTED_TABLES <= set(opts["target_metadata"].tables)
    assert opts["compare_type"] is True
    assert opts["compare_server_default"] is True


def test_env_uses_settings_not_a_fallback(point_settings_at):
    # A URL nothing listens on must make env.py fail: proof it does not fall
    # back to alembic.ini or a default database.
    point_settings_at("postgresql+psycopg://nobody:nothing@127.0.0.1:1/missing")

    with pytest.raises(OperationalError):
        command.current(_alembic_config())
