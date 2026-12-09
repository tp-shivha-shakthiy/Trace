"""The two-role contract: the runtime role reads and writes rows, nothing else.

Production runs the web service as a restricted role (``trace_app``) and
migrations as the role that owns the tables. These tests reproduce that on
disposable databases with two freshly created, non-superuser roles (a
superuser would bypass every check and prove nothing), and show that:

* ``scripts.db_roles grant`` gives the runtime role exactly what the
  application needs, including for tables created by future migrations, and
  ``audit`` passes on that and catches every deviation;
* the whole application (startup check, demo seed, OAuth, sessions, sync jobs,
  ingestion, fetched-profile deletion) works as the runtime role. The data
  services are unchanged since the previous release, so this also covers the
  previous release's writes against the current schema;
* the legacy schema initializer that the previous release runs at startup
  cannot change the schema as the runtime role: every statement is refused
  and the catalog is identical afterwards;
* the runtime role cannot run migrations or any other DDL.

Roles are server-wide, so each test creates uniquely named roles and drops
them afterwards. Creating roles needs CREATEROLE on the
``TRACE_ALEMBIC_TEST_DATABASE_URL`` server: missing -> skip locally, fail in CI.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import alembic.command
import httpx
import pytest
from alembic.config import Config
from app.config import Settings
from app.database import build_session_factory
from app.github import GitHubClient
from app.main import create_app
from app.models import FetchedDeveloper, SyncJob
from app.schema_version import SchemaState
from app.services import sessions
from app.services.demo import DEMO_USERNAME
from scripts import db_roles
from scripts.db_roles import (
    RoleSetupError,
    audit_runtime_role,
    grant_runtime_role,
    grant_statements,
)
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from tests.conftest import async_test_client, make_github_handler
from tests.disposable_db import (
    create_disposable_database,
    drop_disposable_database,
)
from tests.legacy_models import Base as LegacyBase
from tests.legacy_schema import build_legacy_schema
from tests.test_oauth import _oauth_handler

REPO_ROOT = Path(__file__).resolve().parent.parent

INSUFFICIENT_PRIVILEGE = "42501"
LEGACY_DDL = re.compile(r"^\s*(CREATE|ALTER|DROP|DO)\b", re.I)


@dataclass(frozen=True)
class TwoRoleDatabase:
    database: str
    owner: str
    runtime: str
    admin_url: str  # the test server's superuser, connected to this database
    owner_url: str
    runtime_url: str


def _render(url: URL) -> str:
    return url.render_as_string(hide_password=False)


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@pytest.fixture
def two_role_db(alembic_server_url):
    admin = create_engine(
        alembic_server_url, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    try:
        with admin.connect() as conn:
            can_create_roles = conn.execute(
                text(
                    "SELECT rolsuper OR rolcreaterole FROM pg_roles "
                    "WHERE rolname = current_user"
                )
            ).scalar_one()
        if not can_create_roles:
            message = (
                "The TRACE_ALEMBIC_TEST_DATABASE_URL user needs CREATEROLE to "
                "test the runtime role."
            )
            if os.environ.get("CI"):
                pytest.fail(message)
            pytest.skip(message)

        suffix = uuid4().hex[:10]
        owner, runtime = f"trace_owner_{suffix}", f"trace_app_{suffix}"
        owner_pw, runtime_pw = secrets.token_hex(16), secrets.token_hex(16)
        with admin.connect() as conn:
            for role, password in ((owner, owner_pw), (runtime, runtime_pw)):
                conn.execute(
                    text(
                        f"CREATE ROLE {_ident(role)} LOGIN PASSWORD '{password}' "
                        "NOSUPERUSER NOCREATEDB NOCREATEROLE"
                    )
                )
        db_url = create_disposable_database(alembic_server_url)
        try:
            with admin.connect() as conn:
                conn.execute(
                    text(
                        f"ALTER DATABASE {_ident(db_url.database)} "
                        f"OWNER TO {_ident(owner)}"
                    )
                )
            yield TwoRoleDatabase(
                database=db_url.database,
                owner=owner,
                runtime=runtime,
                admin_url=_render(db_url),
                owner_url=_render(db_url.set(username=owner, password=owner_pw)),
                runtime_url=_render(db_url.set(username=runtime, password=runtime_pw)),
            )
        finally:
            drop_disposable_database(alembic_server_url, db_url)
            with admin.connect() as conn:
                for role in (runtime, owner):
                    conn.execute(text(f"DROP ROLE IF EXISTS {_ident(role)}"))
    finally:
        admin.dispose()


# --- helpers ----------------------------------------------------------------


def _config() -> Config:
    return Config(str(REPO_ROOT / "alembic.ini"))


def _migrate(point_settings_at, url: str, revision: str = "head") -> None:
    point_settings_at(url)
    alembic.command.upgrade(_config(), revision)


def _grant(db: TwoRoleDatabase) -> None:
    engine = create_engine(db.owner_url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            grant_runtime_role(conn, db.runtime)
    finally:
        engine.dispose()


def _audit(db: TwoRoleDatabase, **kwargs) -> list[str]:
    engine = create_engine(db.owner_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return audit_runtime_role(conn, db.runtime, **kwargs)
    finally:
        engine.dispose()


def _execute(url: str, sql: str) -> list:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            result = conn.execute(text(sql))
            return result.all() if result.returns_rows else []
    finally:
        engine.dispose()


def _sqlstate(url: str, sql: str) -> str | None:
    """Run ``sql`` in its own transaction; return its SQLSTATE, None if it ran."""
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(sql)
    except DBAPIError as exc:
        return getattr(exc.orig, "sqlstate", "unknown")
    finally:
        engine.dispose()
    return None


def _catalog(admin_url: str) -> dict[str, list]:
    """Everything in schema public that DDL could change."""
    queries = {
        "relations": "SELECT relname, relkind::text, pg_get_userbyid(relowner) "
        "FROM pg_class WHERE relnamespace = 'public'::regnamespace ORDER BY 1",
        "constraints": "SELECT conrelid::regclass::text, conname, "
        "pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2",
        "indexes": "SELECT indexname, indexdef FROM pg_indexes "
        "WHERE schemaname = 'public' ORDER BY 1",
        "columns": "SELECT c.relname, a.attname, format_type(a.atttypid, "
        "a.atttypmod), a.attnotnull, pg_get_expr(d.adbin, d.adrelid) "
        "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
        "WHERE c.relnamespace = 'public'::regnamespace AND a.attnum > 0 "
        "AND NOT a.attisdropped ORDER BY 1, 2",
        "version": "SELECT version_num FROM alembic_version",
    }
    engine = create_engine(admin_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return {
                key: [tuple(row) for row in conn.execute(text(sql))]
                for key, sql in queries.items()
            }
    finally:
        engine.dispose()


# --- grant and audit --------------------------------------------------------


def test_grant_gives_exact_privileges_and_audit_passes(two_role_db, point_settings_at):
    db = two_role_db
    _migrate(point_settings_at, db.owner_url)

    # Before granting: the role itself is clean, but has no table access.
    assert _audit(db, roles_only=True) == []
    problems = _audit(db)
    assert "table developers: missing SELECT" in problems
    assert "default privileges for new tables: missing INSERT" in problems

    _grant(db)
    assert _audit(db) == []
    _grant(db)  # idempotent
    assert _audit(db) == []

    # The version table is readable, never writable, by the runtime role.
    assert _execute(db.runtime_url, "SELECT version_num FROM alembic_version") == [
        ("0006",)
    ]
    assert (
        _sqlstate(db.runtime_url, "UPDATE alembic_version SET version_num = 'x'")
        == INSUFFICIENT_PRIVILEGE
    )


def test_tables_created_by_future_migrations_get_runtime_privileges(
    two_role_db, point_settings_at
):
    db = two_role_db
    _migrate(point_settings_at, db.owner_url)
    _grant(db)

    # A later migration runs as the owner and creates a table with a sequence.
    _execute(
        db.owner_url,
        "CREATE TABLE future_things (id SERIAL PRIMARY KEY, name TEXT NOT NULL)",
    )

    rows = _execute(
        db.runtime_url,
        "INSERT INTO future_things (name) VALUES ('x') RETURNING id",
    )
    assert rows == [(1,)]
    _execute(db.runtime_url, "UPDATE future_things SET name = 'y'")
    _execute(db.runtime_url, "DELETE FROM future_things")
    assert _sqlstate(db.runtime_url, "TRUNCATE future_things") == INSUFFICIENT_PRIVILEGE
    assert _audit(db) == []


def test_grant_refuses_unsafe_setups(two_role_db, point_settings_at):
    db = two_role_db
    engine = create_engine(db.owner_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            with pytest.raises(RoleSetupError, match="Missing tables"):
                grant_statements(conn, db.runtime)
    finally:
        engine.dispose()

    _migrate(point_settings_at, db.owner_url)
    engine = create_engine(db.owner_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            with pytest.raises(RoleSetupError, match="connected"):
                grant_statements(conn, db.owner)
            with pytest.raises(RoleSetupError, match="does not exist"):
                grant_statements(conn, "no_such_role_" + uuid4().hex[:8])
    finally:
        engine.dispose()


AUDIT_SCENARIOS = [
    pytest.param(
        "ALTER TABLE developers OWNER TO {runtime}",
        "role owns relation public.developers",
        id="owns-table",
    ),
    pytest.param(
        "GRANT {owner} TO {runtime}", "role is a member of", id="member-of-owner"
    ),
    pytest.param(
        "GRANT pg_write_all_data TO {runtime}",
        "role is a member of pg_write_all_data",
        id="member-of-predefined-role",
    ),
    pytest.param(
        "GRANT CREATE ON SCHEMA public TO {runtime}",
        "role can CREATE in schema public",
        id="schema-create",
    ),
    pytest.param(
        "GRANT CREATE ON SCHEMA public TO PUBLIC",
        "role can CREATE in schema public",
        id="schema-create-via-public",
    ),
    pytest.param(
        "GRANT CREATE ON DATABASE {database} TO {runtime}",
        "role can CREATE in the database",
        id="database-create",
    ),
    pytest.param(
        "ALTER ROLE {runtime} CREATEDB", "attribute rolcreatedb", id="createdb"
    ),
    pytest.param(
        "REVOKE DELETE ON repositories FROM {runtime}",
        "table repositories: missing DELETE",
        id="missing-grant",
    ),
    pytest.param(
        "GRANT TRUNCATE ON github_events TO {runtime}",
        "table github_events: unexpected TRUNCATE",
        id="extra-grant",
    ),
    pytest.param(
        "GRANT INSERT ON alembic_version TO {runtime}",
        "table alembic_version: unexpected INSERT",
        id="writable-version-table",
    ),
    pytest.param(
        "GRANT UPDATE ON SEQUENCE developers_id_seq TO {runtime}",
        "sequence developers_id_seq: unexpected UPDATE",
        id="sequence-setval",
    ),
    pytest.param(
        "GRANT UPDATE (version_num) ON alembic_version TO {runtime}",
        "table alembic_version: unexpected column-level UPDATE (version_num)",
        id="column-update-version-table",
    ),
    pytest.param(
        "GRANT INSERT (version_num) ON alembic_version TO {runtime}",
        "table alembic_version: unexpected column-level INSERT (version_num)",
        id="column-insert-version-table",
    ),
    pytest.param(
        "GRANT REFERENCES (id, username) ON developers TO {runtime}",
        "table developers: unexpected column-level REFERENCES (id, username)",
        id="column-references",
    ),
    pytest.param(
        # A column-level SELECT never stands in for the table-level grant.
        "REVOKE SELECT ON alembic_version FROM {runtime}; "
        "GRANT SELECT (version_num) ON alembic_version TO {runtime}",
        "table alembic_version: missing SELECT",
        id="column-select-instead-of-table",
    ),
    pytest.param(
        "ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA public "
        "REVOKE ALL ON TABLES FROM {runtime}",
        "default privileges for new tables: missing",
        id="missing-default-privileges",
    ),
]


@pytest.mark.parametrize(("sql", "expected"), AUDIT_SCENARIOS)
def test_audit_detects_each_deviation(two_role_db, point_settings_at, sql, expected):
    db = two_role_db
    _migrate(point_settings_at, db.owner_url)
    _grant(db)
    assert _audit(db) == []

    statements = sql.format(
        owner=_ident(db.owner),
        runtime=_ident(db.runtime),
        database=_ident(db.database),
    )
    for statement in statements.split("; "):
        _execute(db.admin_url, statement)

    problems = _audit(db)
    assert any(expected in p for p in problems), problems


def test_column_level_grants_are_detected_and_removed_by_grant(
    two_role_db, point_settings_at
):
    db = two_role_db
    _migrate(point_settings_at, db.owner_url)
    _grant(db)
    _execute(
        db.admin_url,
        f"GRANT UPDATE (version_num) ON alembic_version TO {_ident(db.runtime)}",
    )

    # The column grant is real: the runtime role could rewrite the revision.
    no_op_write = "UPDATE alembic_version SET version_num = version_num"
    assert _sqlstate(db.runtime_url, no_op_write) is None
    assert any("column-level UPDATE" in p for p in _audit(db))

    # Re-running grant (as every release does) removes column grants too.
    _grant(db)
    assert _audit(db) == []
    assert (
        _sqlstate(db.runtime_url, "UPDATE alembic_version SET version_num = 'x'")
        == INSUFFICIENT_PRIVILEGE
    )
    assert _execute(db.admin_url, "SELECT version_num FROM alembic_version") == [
        ("0006",)
    ]


# --- the application as the runtime role -----------------------------------


async def _wait_for_jobs(factory, count: int, timeout: float = 30.0) -> list[SyncJob]:
    deadline = time.monotonic() + timeout
    while True:
        async with factory() as session:
            jobs = list((await session.scalars(select(SyncJob))).all())
        finished = all(j.status in ("succeeded", "failed") for j in jobs)
        if len(jobs) >= count and finished:
            return jobs
        states = [(j.developer_username, j.status) for j in jobs]
        assert time.monotonic() < deadline, states
        await asyncio.sleep(0.1)


async def _fetched(factory) -> list[FetchedDeveloper]:
    async with factory() as session:
        return list((await session.scalars(select(FetchedDeveloper))).all())


async def test_application_runs_as_runtime_role(two_role_db, point_settings_at):
    db = two_role_db
    await asyncio.to_thread(_migrate, point_settings_at, db.owner_url)
    await asyncio.to_thread(_grant, db)

    # 1. Real startup path (own engine): read-only revision check + demo seed,
    #    twice, so the second run takes the upsert/update paths.
    for _ in range(2):
        app = create_app(
            settings=Settings(
                database_url=db.runtime_url, github_token=None, serve_spa=False
            )
        )
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(app.state.prepare_task, timeout=30)
            async with async_test_client(app) as client:
                health = await client.get("/health")
                demo = await client.get(f"/api/v1/developers/{DEMO_USERNAME}")
        assert app.state.schema_version.state is SchemaState.CURRENT
        assert health.status_code == 200, health.text
        assert demo.status_code == 200 and demo.json()["is_demo"] is True

    # 2. OAuth sign-in, sessions, sync jobs, ingestion, fetched-profile delete.
    engine = create_async_engine(db.runtime_url, poolclass=NullPool)
    factory = build_session_factory(engine)
    try:
        settings = Settings(
            database_url=db.runtime_url,
            github_token=None,
            serve_spa=False,
            github_oauth_client_id="client-1",
            github_oauth_client_secret="secret-1",
        )
        app = create_app(
            settings=settings,
            session_factory=factory,
            github_client=GitHubClient(
                settings,
                client=httpx.AsyncClient(
                    transport=httpx.MockTransport(make_github_handler()),
                    base_url="https://api.github.com",
                ),
            ),
        )
        app.state.oauth_client = httpx.AsyncClient(
            transport=httpx.MockTransport(_oauth_handler())
        )
        async with app.router.lifespan_context(app):
            async with async_test_client(app) as client:
                # Twice: the second sync of octocat hits ON CONFLICT paths.
                for attempt in (1, 2):
                    client.cookies.set("trace_oauth_state", "s1|/developers/octocat")
                    callback = await client.get(
                        "/auth/github/callback",
                        params={"code": "abc", "state": "s1|/developers/octocat"},
                        headers={"accept": "text/html"},
                    )
                    assert callback.status_code == 303, callback.text
                    jobs = await _wait_for_jobs(factory, 2 * attempt)
                assert sessions.SESSION_COOKIE in client.cookies

                octocat = [j for j in jobs if j.developer_username == "octocat"]
                assert [j.status for j in octocat] == ["succeeded", "succeeded"]
                assert octocat[0].events_persisted == 4
                assert any(j.events_duplicates == 4 for j in octocat)

                me = await client.get("/api/v1/me")
                assert me.status_code == 200 and me.json()["username"] == "oauthuser"
                profile = await client.get("/api/v1/developers/octocat")
                assert profile.status_code == 200

                assert len(await _fetched(factory)) == 1

                deleted = await client.delete("/api/v1/developers/octocat/fetched")
                assert deleted.status_code == 204, deleted.text
                assert await _fetched(factory) == []

                logout = await client.post("/auth/logout")
                assert logout.status_code == 200
                client.cookies.clear()
                assert (await client.get("/api/v1/me")).status_code == 401
    finally:
        await engine.dispose()


# --- the previous release cannot change the schema -------------------------


async def _build_legacy_capturing(url: str) -> list[str]:
    """Build the legacy schema as the owner; return the DDL it issued."""
    captured: list[str] = []
    engine = create_async_engine(url, poolclass=NullPool)

    def record(_conn, _cursor, statement, *_args):
        if LEGACY_DDL.match(statement):
            captured.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        await build_legacy_schema(engine)
    finally:
        await engine.dispose()
    return captured


async def _run_legacy(url: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        await build_legacy_schema(engine)
    finally:
        await engine.dispose()


async def test_legacy_initializer_cannot_change_schema_as_runtime_role(
    two_role_db, point_settings_at
):
    db = two_role_db
    # Production's history: the legacy initializer built the schema as the
    # owner; the database is adopted (stamp 0001) and reconciled (0002).
    legacy_ddl = await _build_legacy_capturing(db.owner_url)
    drop_event_key = "DROP CONSTRAINT IF EXISTS uq_github_event_identity"
    assert any(drop_event_key in s for s in legacy_ddl)
    assert any("ADD COLUMN IF NOT EXISTS" in s for s in legacy_ddl)

    def adopt():
        point_settings_at(db.owner_url)
        alembic.command.stamp(_config(), "0001")
        alembic.command.upgrade(_config(), "head")
        _grant(db)

    await asyncio.to_thread(adopt)
    before = _catalog(db.admin_url)
    assert before["version"] == [("0006",)]

    # The previous release's startup, exactly: one transaction, retried.
    for _ in range(2):
        with pytest.raises(DBAPIError) as raised:
            await _run_legacy(db.runtime_url)
        assert raised.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE

    # Stronger: every statement on its own, so none can rely on an earlier
    # failure aborting the transaction. Each one is refused; a DO block may
    # instead find nothing to do (its guard sees the constraint present).
    outcomes = {s: _sqlstate(db.runtime_url, s) for s in legacy_ddl}
    for statement, state in outcomes.items():
        if statement.lstrip().upper().startswith("DO"):
            assert state in (None, INSUFFICIENT_PRIVILEGE), (statement, state)
        else:
            assert state == INSUFFICIENT_PRIVILEGE, (statement, state)

    assert _catalog(db.admin_url) == before


def test_runtime_role_cannot_migrate_or_run_ddl(
    two_role_db, point_settings_at, monkeypatch
):
    """The runtime role, holding the grants the previous (M1) release gave it
    at revision 0003, cannot apply the next release's migrations."""
    db = two_role_db
    _migrate(point_settings_at, db.owner_url, "0003")
    # The M1 release's grant tool required only the M1 tables; the current
    # one also requires the 0005 and 0006 tables, which do not exist at 0003.
    monkeypatch.setattr(
        db_roles, "app_tables", lambda: tuple(sorted(LegacyBase.metadata.tables))
    )
    _grant(db)

    point_settings_at(db.runtime_url)
    with pytest.raises(Exception) as raised:  # noqa: B017 - any failure is fine
        alembic.command.upgrade(_config(), "head")
    message = str(raised.value)
    assert "must be owner" in message or "permission denied" in message, message
    assert _execute(db.admin_url, "SELECT version_num FROM alembic_version") == [
        ("0003",)
    ]
    # Nothing of 0004-0006 was applied (one transaction, refused as a whole).
    assert _execute(
        db.admin_url,
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'sync_jobs' AND column_name = 'kind'",
    ) == [(0,)]

    for sql in (
        "CREATE TABLE intruder (id int)",
        "CREATE SCHEMA intruder",
        "ALTER TABLE developers ADD COLUMN IF NOT EXISTS is_demo BOOLEAN",
        "CREATE INDEX intruder_ix ON developers (username)",
        "TRUNCATE developers CASCADE",
        "SELECT setval('developers_id_seq', 1000)",
        "DELETE FROM alembic_version",
    ):
        assert _sqlstate(db.runtime_url, sql) == INSUFFICIENT_PRIVILEGE, sql
