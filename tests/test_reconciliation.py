"""Tests for revision 0002 (reconcile initializer drift).

Production-shaped databases are built by running the legacy initializer
(``tests/legacy_schema.py``, a frozen copy of the former ``app/schema.py``) on
a disposable database - the same code that produced the production schema -
and then adopted the way
production will be: ``alembic stamp 0001`` followed by ``alembic upgrade
head``. ``test_legacy_shape_matches_production_findings`` pins that shape to
the verified production differences.

All databases come from ``disposable_database_url``; the application test
database is never used.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from tests.legacy_schema import build_legacy_schema
from tests.test_migrations import FOREIGN_KEYS, INDEXES, UNIQUE_CONSTRAINTS

REPO_ROOT = Path(__file__).resolve().parent.parent

OWNER_FK_TABLES = ("repositories", "github_events", "sync_jobs")
EVENT_KEY = "uq_github_event_identity"
FETCH_KEY = "uq_fetched_developers_owner_target"
APP_TABLES = (
    "developers",
    "auth_sessions",
    "fetched_developers",
    "repositories",
    "sync_jobs",
    "github_events",
)


def _config() -> Config:
    return Config(str(REPO_ROOT / "alembic.ini"))


# --- catalog helpers --------------------------------------------------------


def _q(engine, sql: str, **params):
    with engine.connect() as conn:
        return conn.execute(text(sql), params).all()


def _unique_kind(engine, table: str, name: str) -> str | None:
    """'constraint', 'index' (standalone) or None."""
    if _q(
        engine,
        "SELECT 1 FROM pg_constraint "
        "WHERE conname = :n AND conrelid = CAST(:t AS regclass)",
        n=name,
        t=table,
    ):
        return "constraint"
    if _q(
        engine,
        "SELECT 1 FROM pg_indexes WHERE indexname = :n AND tablename = :t",
        n=name,
        t=table,
    ):
        return "index"
    return None


def _owner_fk_names(engine, table: str) -> set[str]:
    rows = _q(
        engine,
        "SELECT conname FROM pg_constraint WHERE contype = 'f' "
        "AND conrelid = CAST(:t AS regclass) AND pg_get_constraintdef(oid) "
        "LIKE 'FOREIGN KEY (owner_id)%'",
        t=table,
    )
    return {r[0] for r in rows}


def _index_storage(engine, name: str) -> tuple[int, int]:
    """(oid, relfilenode): both change if the index is rebuilt or recreated."""
    (row,) = _q(
        engine, "SELECT oid, relfilenode FROM pg_class WHERE relname = :n", n=name
    )
    return tuple(row)


def _catalog_snapshot(engine) -> list:
    return _q(
        engine,
        "SELECT conrelid::regclass::text, conname, oid, pg_get_constraintdef(oid) "
        "FROM pg_constraint WHERE connamespace = 'public'::regnamespace "
        "ORDER BY 1, 2",
    ) + _q(
        engine,
        "SELECT tablename, indexname, indexdef FROM pg_indexes "
        "WHERE schemaname = 'public' ORDER BY 1, 2",
    )


def _row_counts(engine) -> dict[str, int]:
    return {t: _q(engine, f"SELECT count(*) FROM {t}")[0][0] for t in APP_TABLES}


def _revision(engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def _execute(engine, *statements: str) -> None:
    with engine.begin() as conn:
        for statement in statements:
            conn.execute(text(statement))


# --- fixtures ---------------------------------------------------------------


def _seed(engine) -> None:
    _execute(
        engine,
        "INSERT INTO developers (id, username, github_id, followers, following, "
        "public_repos, is_demo) VALUES (1, 'owner', 1, 0, 0, 0, false), "
        "(2, 'target', 2, 0, 0, 0, false)",
        "SELECT setval('developers_id_seq', 2)",
        "INSERT INTO repositories (developer_id, owner_id, github_id, name, "
        "full_name, is_private, is_fork, stargazers_count, forks_count, "
        "open_issues_count, watchers_count) "
        "VALUES (2, 1, 100, 'r', 'target/r', false, false, 0, 0, 0, 0)",
        "INSERT INTO github_events (developer_id, owner_id, provider, event_type, "
        "github_event_id, occurred_at, payload, is_private) "
        "VALUES (2, 1, 'github', 'commit', 'evt-1', now(), '{}', false)",
        "INSERT INTO fetched_developers (owner_id, developer_id) VALUES (1, 2)",
        "INSERT INTO sync_jobs (id, developer_username, developer_id, owner_id, "
        "use_token, status, events_fetched, events_persisted, events_duplicates, "
        "repositories_synced) VALUES ('job-1', 'target', 2, 1, false, "
        "'succeeded', 1, 1, 0, 1)",
        "INSERT INTO auth_sessions (developer_id, token_digest, expires_at) "
        "VALUES (1, 'digest', now() + interval '1 day')",
    )


async def _run_initializer(url: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        await build_legacy_schema(engine)
    finally:
        await engine.dispose()


@pytest.fixture
def legacy(disposable_database_url, point_settings_at):
    """A seeded database built by the legacy initializer, like production."""
    point_settings_at(disposable_database_url)
    asyncio.run(_run_initializer(disposable_database_url))
    engine = create_engine(disposable_database_url, poolclass=NullPool)
    _seed(engine)
    yield engine
    engine.dispose()


def _adopt(engine) -> None:
    """Adopt an existing database: stamp the baseline, then upgrade."""
    command.stamp(_config(), "0001")
    command.upgrade(_config(), "head")


def _assert_matches_orm(engine) -> None:
    insp = inspect(engine)
    unique = {
        (t, uc["name"]): uc["column_names"]
        for t in APP_TABLES
        for uc in insp.get_unique_constraints(t)
    }
    indexes = {
        (t, ix["name"]): (ix["column_names"], ix["unique"])
        for t in APP_TABLES
        for ix in insp.get_indexes(t)
        if "duplicates_constraint" not in ix
    }
    fks = {
        (t, fk["name"]): (
            fk["constrained_columns"][0],
            fk["referred_table"],
            fk["options"].get("ondelete"),
        )
        for t in APP_TABLES
        for fk in insp.get_foreign_keys(t)
    }
    # The M1 tables only; the M1.5 tables are checked in test_migrations.py.
    assert unique == {k: v for k, v in UNIQUE_CONSTRAINTS.items() if k[0] in APP_TABLES}
    assert indexes == {k: v for k, v in INDEXES.items() if k[0] in APP_TABLES}
    assert fks == FOREIGN_KEYS


def _assert_unchanged_legacy(engine) -> None:
    """A refused reconciliation must leave the legacy shape fully intact."""
    assert _revision(engine) == "0001"
    assert _unique_kind(engine, "github_events", EVENT_KEY) == "index"
    for table in OWNER_FK_TABLES:
        assert len(_owner_fk_names(engine, table)) == 2, table


def _refused(engine, match: str) -> None:
    command.stamp(_config(), "0001")
    with pytest.raises(RuntimeError, match="0002 reconciliation refused") as exc:
        command.upgrade(_config(), "head")
    assert match in str(exc.value)


# --- the legacy shape is the production shape -------------------------------


def test_legacy_shape_matches_production_findings(legacy):
    assert _unique_kind(legacy, "github_events", EVENT_KEY) == "index"
    assert _unique_kind(legacy, "fetched_developers", FETCH_KEY) == "constraint"
    for name in ("uq_repositories_owner_full_name", "uq_repositories_owner_github_id"):
        assert _unique_kind(legacy, "repositories", name) == "constraint"
    for table in OWNER_FK_TABLES:
        assert _owner_fk_names(legacy, table) == {
            f"fk_{table}_owner_id",
            f"{table}_owner_id_fkey",
        }
    owner_indexes = {
        r[0]
        for r in _q(
            legacy,
            "SELECT tablename FROM pg_indexes WHERE schemaname = 'public' "
            "AND indexdef LIKE '%(owner_id)'",
        )
    }
    assert owner_indexes == {"fetched_developers", "github_events", "repositories"}
    defaults = _q(
        legacy,
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND column_default ILIKE '%false%'",
    )
    assert defaults == []


# --- successful reconciliation ----------------------------------------------


def test_fresh_database_upgrades_through_0001_and_0002(
    disposable_database_url, point_settings_at
):
    point_settings_at(disposable_database_url)
    engine = create_engine(disposable_database_url, poolclass=NullPool)
    try:
        command.upgrade(_config(), "0001")
        assert _revision(engine) == "0001"
        before = _catalog_snapshot(engine)

        command.upgrade(_config(), "0002")

        assert _revision(engine) == "0002"
        assert _catalog_snapshot(engine) == before  # no-op on a 0001 database

        command.upgrade(_config(), "head")
        assert _revision(engine) == "0007"
        _assert_matches_orm(engine)
        command.check(_config())
    finally:
        engine.dispose()


def test_legacy_database_is_reconciled(legacy):
    rows_before = _row_counts(legacy)
    index_before = _index_storage(legacy, EVENT_KEY)

    _adopt(legacy)

    assert _revision(legacy) == "0007"
    assert _unique_kind(legacy, "github_events", EVENT_KEY) == "constraint"
    for table in OWNER_FK_TABLES:
        assert _owner_fk_names(legacy, table) == {f"{table}_owner_id_fkey"}
    _assert_matches_orm(legacy)
    assert _row_counts(legacy) == rows_before
    # Attached in place: same index object and storage, nothing rebuilt.
    assert _index_storage(legacy, EVENT_KEY) == index_before
    command.check(_config())


def test_attached_constraint_keeps_uniqueness_semantics(legacy):
    _adopt(legacy)
    insert = (
        "INSERT INTO github_events (developer_id, owner_id, provider, "
        "event_type, github_event_id, occurred_at, payload, is_private) "
        "VALUES (2, {owner}, 'github', 'commit', '{event}', now(), '{{}}', false)"
    )

    with pytest.raises(IntegrityError, match=EVENT_KEY):
        _execute(legacy, insert.format(owner=1, event="evt-1"))

    with legacy.begin() as conn:
        skipped = conn.execute(
            text(
                insert.format(owner=1, event="evt-1")
                + f" ON CONFLICT ON CONSTRAINT {EVENT_KEY} DO NOTHING RETURNING id"
            )
        ).all()
    assert skipped == []

    # NULLs stay distinct, exactly as with the standalone index.
    _execute(
        legacy,
        insert.format(owner="NULL", event="evt-null"),
        insert.format(owner="NULL", event="evt-null"),
    )
    assert _q(
        legacy, "SELECT count(*) FROM github_events WHERE github_event_id = 'evt-null'"
    ) == [(2,)]


def test_fetched_developers_supports_on_conflict_on_constraint(legacy):
    _adopt(legacy)
    statement = (
        "INSERT INTO fetched_developers (owner_id, developer_id) VALUES (1, 2) "
        f"ON CONFLICT ON CONSTRAINT {FETCH_KEY} DO NOTHING RETURNING id"
    )
    with legacy.begin() as conn:
        assert conn.execute(text(statement)).all() == []
    assert _q(legacy, "SELECT count(*) FROM fetched_developers") == [(1,)]


def test_standalone_fetched_developers_index_is_attached(legacy):
    _execute(
        legacy,
        f"ALTER TABLE fetched_developers DROP CONSTRAINT {FETCH_KEY}",
        f"CREATE UNIQUE INDEX {FETCH_KEY} ON fetched_developers "
        "(owner_id, developer_id)",
    )
    index_before = _index_storage(legacy, FETCH_KEY)

    _adopt(legacy)

    assert _unique_kind(legacy, "fetched_developers", FETCH_KEY) == "constraint"
    assert _index_storage(legacy, FETCH_KEY) == index_before
    _assert_matches_orm(legacy)


def test_rerunning_reconciliation_is_harmless(legacy):
    # 0005 checks its tables column for column, and 0006 adds columns to
    # them: re-running 0002-0005 is harmless on a 0005 schema only (below:
    # on a 0006 schema it is refused and changes nothing).
    command.stamp(_config(), "0001")
    command.upgrade(_config(), "0005")
    snapshot = _catalog_snapshot(legacy)
    rows = _row_counts(legacy)

    command.stamp(_config(), "0001")  # run 0002-0005 again
    command.upgrade(_config(), "0005")

    assert _revision(legacy) == "0005"
    assert _catalog_snapshot(legacy) == snapshot  # same objects, same oids
    assert _row_counts(legacy) == rows
    command.upgrade(_config(), "head")
    command.check(_config())


def test_rerunning_from_the_baseline_on_head_is_refused_and_changes_nothing(
    legacy,
):
    _adopt(legacy)
    snapshot = _catalog_snapshot(legacy)
    rows = _row_counts(legacy)

    command.stamp(_config(), "0001")
    with pytest.raises(CommandError, match="0005 refused"):
        command.upgrade(_config(), "head")

    assert _revision(legacy) == "0001"  # the stamp; no revision ran
    assert _catalog_snapshot(legacy) == snapshot
    assert _row_counts(legacy) == rows


# --- safe failures: nothing changes -----------------------------------------


@pytest.mark.parametrize(
    "definition, expected",
    [
        ("ON DELETE SET NULL", "fk_github_events_owner_id"),
        ("ON DELETE CASCADE NOT VALID", "NOT VALID"),
        ("ON DELETE CASCADE DEFERRABLE", "DEFERRABLE"),
    ],
)
def test_non_equivalent_duplicate_fk_is_refused(legacy, definition, expected):
    _execute(
        legacy,
        "ALTER TABLE github_events DROP CONSTRAINT fk_github_events_owner_id",
        "ALTER TABLE github_events ADD CONSTRAINT fk_github_events_owner_id "
        f"FOREIGN KEY (owner_id) REFERENCES developers(id) {definition}",
    )

    _refused(legacy, expected)

    # The event constraint was attached before the FK check failed: the whole
    # transaction rolled back, so it is a standalone index again.
    _assert_unchanged_legacy(legacy)


def test_non_equivalent_generated_fk_is_refused(legacy):
    _execute(
        legacy,
        "ALTER TABLE sync_jobs DROP CONSTRAINT sync_jobs_owner_id_fkey",
        "ALTER TABLE sync_jobs ADD CONSTRAINT sync_jobs_owner_id_fkey "
        "FOREIGN KEY (owner_id) REFERENCES developers(id) ON DELETE SET NULL",
    )
    _refused(legacy, "sync_jobs.sync_jobs_owner_id_fkey")
    _assert_unchanged_legacy(legacy)


def test_missing_generated_fk_is_refused(legacy):
    _execute(
        legacy, "ALTER TABLE repositories DROP CONSTRAINT repositories_owner_id_fkey"
    )
    _refused(legacy, "repositories.repositories_owner_id_fkey is missing")
    assert _owner_fk_names(legacy, "repositories") == {"fk_repositories_owner_id"}
    assert _revision(legacy) == "0001"


def test_unknown_extra_owner_fk_is_refused(legacy):
    _execute(
        legacy,
        "ALTER TABLE repositories ADD CONSTRAINT some_other_owner_fk "
        "FOREIGN KEY (owner_id) REFERENCES developers(id) ON DELETE CASCADE",
    )
    _refused(legacy, "some_other_owner_fk")
    assert len(_owner_fk_names(legacy, "repositories")) == 3


EVENT_COLUMNS = "owner_id, developer_id, provider, github_event_id"


@pytest.mark.parametrize(
    "replacement, expected",
    [
        (None, "exists neither as a UNIQUE constraint nor as a unique index"),
        (
            "UNIQUE INDEX {n} ON github_events "
            "(developer_id, owner_id, provider, github_event_id)",
            "columns (developer_id, owner_id",
        ),
        (f"INDEX {{n}} ON github_events ({EVENT_COLUMNS})", "not unique"),
        (
            f"UNIQUE INDEX {{n}} ON github_events ({EVENT_COLUMNS}) "
            "WHERE owner_id IS NOT NULL",
            "partial",
        ),
        (
            f"UNIQUE INDEX {{n}} ON github_events ({EVENT_COLUMNS}) "
            "INCLUDE (event_type)",
            "INCLUDE",
        ),
        (
            f"UNIQUE INDEX {{n}} ON github_events ({EVENT_COLUMNS}) NULLS NOT DISTINCT",
            "NULLS NOT DISTINCT",
        ),
        (
            "UNIQUE INDEX {n} ON github_events "
            "(owner_id DESC, developer_id, provider, github_event_id)",
            "non-default sort order",
        ),
        (
            "UNIQUE INDEX {n} ON github_events (owner_id, developer_id, "
            'provider COLLATE "C", github_event_id)',
            "non-default collation",
        ),
    ],
)
def test_incompatible_event_index_is_refused(legacy, replacement, expected):
    statements = [f"DROP INDEX {EVENT_KEY}"]
    if replacement:
        statements.append("CREATE " + replacement.format(n=EVENT_KEY))
    _execute(legacy, *statements)
    kind_before = _unique_kind(legacy, "github_events", EVENT_KEY)

    _refused(legacy, expected)

    assert _revision(legacy) == "0001"
    assert _unique_kind(legacy, "github_events", EVENT_KEY) == kind_before
    for table in OWNER_FK_TABLES:
        assert len(_owner_fk_names(legacy, table)) == 2, table


def test_invalid_event_index_is_refused(legacy):
    # Simulates an interrupted CREATE INDEX CONCURRENTLY (needs superuser,
    # which the disposable test server provides).
    _execute(
        legacy,
        f"UPDATE pg_index SET indisvalid = false WHERE indexrelid = '{EVENT_KEY}'"
        "::regclass",
    )
    _refused(legacy, "not valid")
    _assert_unchanged_legacy(legacy)


@pytest.mark.parametrize(
    "statements, expected",
    [
        (
            [f"ALTER TABLE fetched_developers DROP CONSTRAINT {FETCH_KEY}"],
            "exists neither as a UNIQUE constraint nor as a unique index",
        ),
        (
            [
                f"ALTER TABLE fetched_developers DROP CONSTRAINT {FETCH_KEY}",
                f"ALTER TABLE fetched_developers ADD CONSTRAINT {FETCH_KEY} "
                "UNIQUE (developer_id, owner_id)",
            ],
            "expected UNIQUE (owner_id, developer_id)",
        ),
    ],
)
def test_missing_or_incompatible_fetched_key_is_refused(legacy, statements, expected):
    _execute(legacy, *statements)
    _refused(legacy, expected)
    _assert_unchanged_legacy(legacy)


# --- irreversibility and offline mode ---------------------------------------


def test_downgrade_below_0002_is_refused(legacy):
    _adopt(legacy)
    # Start the downgrade at 0002 itself (0003 refuses first otherwise; see
    # test_migrations.py and test_sync_coverage_migration.py).
    command.stamp(_config(), "0002")
    rows = _row_counts(legacy)
    snapshot = _catalog_snapshot(legacy)

    with pytest.raises(CommandError, match="0002 .* is irreversible"):
        command.downgrade(_config(), "0001")

    assert _revision(legacy) == "0002"
    assert _catalog_snapshot(legacy) == snapshot
    assert _row_counts(legacy) == rows


def test_offline_sql_rendering_is_refused(disposable_database_url, point_settings_at):
    point_settings_at(disposable_database_url)
    with pytest.raises(CommandError, match="cannot be rendered as offline SQL"):
        command.upgrade(_config(), "0001:0002", sql=True)
