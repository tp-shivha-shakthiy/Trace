"""Application startup: no schema changes, read-only revision check, demo seed.

Alembic owns the schema and runs as a separate release step. These tests pin
that the application lifespan never executes DDL, never invokes Alembic's
upgrade/stamp, verifies the recorded revision read-only, and seeds the demo
profile only once the schema is current.

Tests that need PostgreSQL use disposable databases (tests/disposable_db.py).
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import time
from pathlib import Path
from types import SimpleNamespace

import alembic.command
import app.main as main_module
import pytest
from alembic.config import Config
from app.config import Settings
from app.main import _wait_for_current_schema, create_app
from app.schema_version import (
    SchemaState,
    SchemaVersion,
    classify,
    load_script_directory,
)
from app.services.demo import DEMO_USERNAME
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool
from tests.conftest import async_test_client

REPO_ROOT = Path(__file__).resolve().parent.parent

# Nothing listens on port 1, so every connection attempt fails fast.
UNREACHABLE_DB = "postgresql+psycopg://trace:trace@127.0.0.1:1/trace"

DDL = re.compile(r"^\s*(CREATE|ALTER|DROP|TRUNCATE|COMMENT|GRANT|REVOKE)\b", re.I)


def _config() -> Config:
    return Config(str(REPO_ROOT / "alembic.ini"))


def _settings(url: str) -> Settings:
    return Settings(
        database_url=url, github_token=None, serve_spa=False, render_git_commit=None
    )


# --- unit: revision classification and retry loop ---------------------------


def test_classify_revision_states():
    script = load_script_directory()
    head = tuple(script.get_heads())
    assert head == ("0008",)

    assert classify((), script).state is SchemaState.MISSING
    assert classify(("0008",), script).state is SchemaState.CURRENT
    assert classify(("0003",), script).state is SchemaState.OUTDATED
    assert classify(("0002",), script).state is SchemaState.OUTDATED
    assert classify(("0001",), script).state is SchemaState.OUTDATED
    assert classify(("feedfacecafe",), script).state is SchemaState.UNRECOGNIZED

    outdated = classify(("0001",), script)
    assert outdated.current == ("0001",) and outdated.expected == ("0008",)
    assert outdated.describe() == (
        "schema outdated (database: 0001; application: 0008)"
    )


async def test_wait_retries_until_schema_is_current(monkeypatch):
    results = iter(
        [
            ConnectionError("database not ready"),
            SchemaVersion(SchemaState.OUTDATED, ("0001",), ("0002",)),
            SchemaVersion(SchemaState.CURRENT, ("0002",), ("0002",)),
        ]
    )
    calls = 0

    async def fake_read(_engine):
        nonlocal calls
        calls += 1
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(main_module, "read_schema_version", fake_read)
    state = SimpleNamespace(schema_version=SchemaVersion(SchemaState.PENDING))

    version = await _wait_for_current_schema(None, state, retry_seconds=0)

    assert calls == 3
    assert version.is_current
    assert state.schema_version is version


async def test_startup_does_not_crash_when_database_unreachable():
    app = create_app(settings=_settings(UNREACHABLE_DB))
    async with app.router.lifespan_context(app):
        async with async_test_client(app) as client:
            response = await client.get("/health")
            liveness = await client.get("/livez")
    # Render's deploy health check must pass even while the database is down.
    assert liveness.status_code == 200
    assert response.status_code == 503
    assert response.json() == {
        "status": "degraded",
        "database": "unavailable",
        "schema_status": "pending",
        "version": "0.3.0",
        "commit": None,
    }


def test_no_production_path_uses_the_legacy_initializer():
    assert importlib.util.find_spec("app.schema") is None
    assert not (REPO_ROOT / "trace_schema.py").exists()

    production_files = [
        *REPO_ROOT.joinpath("app").rglob("*.py"),
        *REPO_ROOT.joinpath("migrations").rglob("*.py"),
        *REPO_ROOT.joinpath("benchmarks").rglob("*.py"),
        REPO_ROOT / "serve.py",
    ]
    forbidden = ("ensure_database_schema", "legacy_schema", "create_all(")
    offenders = [
        f"{path.relative_to(REPO_ROOT)}: {word}"
        for path in production_files
        for word in forbidden
        if word in path.read_text(encoding="utf-8")
    ]
    assert offenders == []

    # The application never drives Alembic commands itself.
    main_source = (REPO_ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(import|from)\s+alembic", main_source, re.M)
    version_source = (REPO_ROOT / "app" / "schema_version.py").read_text(
        encoding="utf-8"
    )
    assert "alembic.command" not in version_source
    for call in (".stamp(", ".upgrade(", ".run_migrations(", "_ensure_version_table"):
        assert call not in version_source


# --- lifespan against disposable databases ---------------------------------


@pytest.fixture
def statements():
    """Every SQL statement sent by any engine during the test."""
    captured: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        captured.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    yield captured
    event.remove(Engine, "before_cursor_execute", record)


@pytest.fixture
def alembic_commands_forbidden(monkeypatch):
    """Fail loudly if anything invokes Alembic's state-changing commands."""
    called: list[str] = []
    for name in ("upgrade", "downgrade", "stamp"):

        def forbidden(*_args, _name=name, **_kwargs):
            called.append(_name)
            raise AssertionError(f"alembic {_name} invoked during startup")

        monkeypatch.setattr(alembic.command, name, forbidden)
    return called


def _catalog(url: str) -> list:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return conn.execute(
                text(
                    "SELECT 'rel', relname, relkind::text, oid::text FROM pg_class "
                    "WHERE relnamespace = 'public'::regnamespace "
                    "UNION ALL SELECT 'con', conname, contype::text, oid::text "
                    "FROM pg_constraint "
                    "WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2"
                )
            ).all()
    finally:
        engine.dispose()


def _query(url: str, sql: str):
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return conn.execute(text(sql)).all()
    finally:
        engine.dispose()


async def _wait_for_state(app, timeout: float = 15.0) -> SchemaVersion:
    deadline = time.monotonic() + timeout
    while app.state.schema_version.state is SchemaState.PENDING:
        assert time.monotonic() < deadline, "startup schema check never ran"
        await asyncio.sleep(0.05)
    return app.state.schema_version


def _assert_no_ddl(statements: list[str]) -> None:
    assert [s for s in statements if DDL.match(s)] == []


async def test_startup_on_current_schema_seeds_demo_without_ddl(
    disposable_database_url, point_settings_at, statements, monkeypatch
):
    point_settings_at(disposable_database_url)
    await asyncio.to_thread(alembic.command.upgrade, _config(), "head")
    catalog_before = _catalog(disposable_database_url)
    statements.clear()
    called: list[str] = []
    for name in ("upgrade", "downgrade", "stamp"):
        monkeypatch.setattr(
            alembic.command, name, lambda *a, _n=name, **k: called.append(_n)
        )

    app = create_app(settings=_settings(disposable_database_url))
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(app.state.prepare_task, timeout=30)
        async with async_test_client(app) as client:
            health = await client.get("/health")
            demo = await client.get(f"/api/v1/developers/{DEMO_USERNAME}")

    assert app.state.schema_version.state is SchemaState.CURRENT
    assert health.status_code == 200
    assert health.json()["schema_status"] == "current"
    assert demo.status_code == 200 and demo.json()["is_demo"] is True
    _assert_no_ddl(statements)
    assert called == []
    assert _catalog(disposable_database_url) == catalog_before


async def test_startup_on_empty_database_reports_missing_and_changes_nothing(
    disposable_database_url, statements, alembic_commands_forbidden, monkeypatch
):
    monkeypatch.setattr(main_module, "SCHEMA_CHECK_RETRY_SECONDS", 0.05)
    app = create_app(settings=_settings(disposable_database_url))
    async with app.router.lifespan_context(app):
        version = await _wait_for_state(app)
        async with async_test_client(app) as client:
            health = await client.get("/health")

    assert version.state is SchemaState.MISSING
    assert health.status_code == 503
    assert health.json() == {
        "status": "degraded",
        "database": "ok",
        "schema_status": "missing",
        "version": "0.3.0",
        "commit": None,
    }
    _assert_no_ddl(statements)
    assert alembic_commands_forbidden == []
    # Not even alembic_version: the check is strictly read-only.
    engine = create_engine(disposable_database_url, poolclass=NullPool)
    try:
        assert inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


async def test_startup_on_outdated_schema_is_degraded_and_not_seeded(
    disposable_database_url, point_settings_at, statements, monkeypatch
):
    point_settings_at(disposable_database_url)
    await asyncio.to_thread(alembic.command.upgrade, _config(), "0001")
    statements.clear()
    monkeypatch.setattr(main_module, "SCHEMA_CHECK_RETRY_SECONDS", 0.05)

    app = create_app(settings=_settings(disposable_database_url))
    async with app.router.lifespan_context(app):
        version = await _wait_for_state(app)
        async with async_test_client(app) as client:
            health = await client.get("/health")

    assert version.state is SchemaState.OUTDATED
    assert (version.current, version.expected) == (("0001",), ("0008",))
    assert health.status_code == 503
    assert health.json()["schema_status"] == "outdated"
    _assert_no_ddl(statements)
    assert _query(
        disposable_database_url, "SELECT version_num FROM alembic_version"
    ) == [("0001",)]
    assert _query(disposable_database_url, "SELECT count(*) FROM developers") == [(0,)]


async def test_startup_on_unrecognized_revision_is_degraded(
    disposable_database_url, point_settings_at, monkeypatch
):
    point_settings_at(disposable_database_url)
    await asyncio.to_thread(alembic.command.upgrade, _config(), "head")
    engine = create_engine(disposable_database_url, poolclass=NullPool)
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = 'feedfacecafe'"))
    engine.dispose()
    monkeypatch.setattr(main_module, "SCHEMA_CHECK_RETRY_SECONDS", 0.05)

    app = create_app(settings=_settings(disposable_database_url))
    async with app.router.lifespan_context(app):
        version = await _wait_for_state(app)
        async with async_test_client(app) as client:
            health = await client.get("/health")

    assert version.state is SchemaState.UNRECOGNIZED
    assert health.status_code == 503
    assert health.json()["schema_status"] == "unrecognized"


async def test_startup_recovers_once_migrations_run(
    disposable_database_url, point_settings_at, monkeypatch
):
    point_settings_at(disposable_database_url)
    monkeypatch.setattr(main_module, "SCHEMA_CHECK_RETRY_SECONDS", 0.05)

    app = create_app(settings=_settings(disposable_database_url))
    async with app.router.lifespan_context(app):
        assert (await _wait_for_state(app)).state is SchemaState.MISSING
        assert not app.state.prepare_task.done()

        # The explicit release step, run separately from the application.
        await asyncio.to_thread(alembic.command.upgrade, _config(), "head")

        await asyncio.wait_for(app.state.prepare_task, timeout=30)
        async with async_test_client(app) as client:
            health = await client.get("/health")

    assert app.state.schema_version.state is SchemaState.CURRENT
    assert health.status_code == 200
    rows = _query(
        disposable_database_url,
        f"SELECT is_demo FROM developers WHERE username = '{DEMO_USERNAME}'",
    )
    assert rows == [(True,)]
