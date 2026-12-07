"""Execute the Alembic migrations against a disposable PostgreSQL database.

Every test gets a brand-new empty database (``disposable_database_url``,
see ``tests/disposable_db.py``) and runs ``alembic upgrade head`` on it. The
application test database is never used.

Expected constraint, index, foreign-key and default names are written out
explicitly rather than derived from the ORM, so an unintended schema change
fails here even if models and migrations change together.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from app.database import Base
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parent.parent

APP_TABLES = {
    "developers",
    "auth_sessions",
    "fetched_developers",
    "repositories",
    "sync_jobs",
    "github_events",
}

PRIMARY_KEYS = {table: ["id"] for table in APP_TABLES}

# (table, name) -> columns. Must be real UNIQUE constraints, not bare indexes.
UNIQUE_CONSTRAINTS = {
    ("developers", "uq_developers_username"): ["username"],
    ("developers", "uq_developers_github_id"): ["github_id"],
    ("auth_sessions", "uq_auth_sessions_token_digest"): ["token_digest"],
    ("fetched_developers", "uq_fetched_developers_owner_target"): [
        "owner_id",
        "developer_id",
    ],
    ("repositories", "uq_repositories_owner_github_id"): ["owner_id", "github_id"],
    ("repositories", "uq_repositories_owner_full_name"): ["owner_id", "full_name"],
    ("github_events", "uq_github_event_identity"): [
        "owner_id",
        "developer_id",
        "provider",
        "github_event_id",
    ],
}

# (table, name) -> (columns, unique). Indexes not backing a constraint.
INDEXES = {
    ("developers", "ix_developers_username"): (["username"], False),
    ("auth_sessions", "ix_auth_sessions_developer_id"): (["developer_id"], False),
    ("fetched_developers", "ix_fetched_developers_owner_id"): (["owner_id"], False),
    ("repositories", "ix_repositories_developer_id"): (["developer_id"], False),
    ("repositories", "ix_repositories_owner_id"): (["owner_id"], False),
    ("sync_jobs", "ix_sync_jobs_developer_username"): (["developer_username"], False),
    ("github_events", "ix_github_events_developer_occurred"): (
        ["developer_id", "occurred_at"],
        False,
    ),
    ("github_events", "ix_github_events_owner_id"): (["owner_id"], False),
}

# (table, name) -> (column, referred table, ON DELETE). Exactly one per column:
# no duplicate fk_*_owner_id constraints.
FOREIGN_KEYS = {
    ("auth_sessions", "auth_sessions_developer_id_fkey"): (
        "developer_id",
        "developers",
        "CASCADE",
    ),
    ("fetched_developers", "fetched_developers_owner_id_fkey"): (
        "owner_id",
        "developers",
        "CASCADE",
    ),
    ("fetched_developers", "fetched_developers_developer_id_fkey"): (
        "developer_id",
        "developers",
        "CASCADE",
    ),
    ("repositories", "repositories_developer_id_fkey"): (
        "developer_id",
        "developers",
        "CASCADE",
    ),
    ("repositories", "repositories_owner_id_fkey"): (
        "owner_id",
        "developers",
        "CASCADE",
    ),
    ("sync_jobs", "sync_jobs_developer_id_fkey"): (
        "developer_id",
        "developers",
        "SET NULL",
    ),
    ("sync_jobs", "sync_jobs_owner_id_fkey"): ("owner_id", "developers", "CASCADE"),
    ("github_events", "github_events_developer_id_fkey"): (
        "developer_id",
        "developers",
        "CASCADE",
    ),
    ("github_events", "github_events_owner_id_fkey"): (
        "owner_id",
        "developers",
        "CASCADE",
    ),
    ("github_events", "github_events_repository_id_fkey"): (
        "repository_id",
        "repositories",
        "CASCADE",
    ),
}

# Every server-side default in the schema. Booleans, counters, provider and
# status are Python-side defaults in the ORM and must have none.
SERVER_DEFAULTS = {
    ("developers", "id"): "nextval('developers_id_seq'::regclass)",
    ("developers", "created_at"): "now()",
    ("developers", "updated_at"): "now()",
    ("auth_sessions", "id"): "nextval('auth_sessions_id_seq'::regclass)",
    ("auth_sessions", "created_at"): "now()",
    ("fetched_developers", "id"): "nextval('fetched_developers_id_seq'::regclass)",
    ("fetched_developers", "fetched_at"): "now()",
    ("repositories", "id"): "nextval('repositories_id_seq'::regclass)",
    ("repositories", "created_at"): "now()",
    ("repositories", "updated_at"): "now()",
    ("sync_jobs", "created_at"): "now()",
    ("github_events", "id"): "nextval('github_events_id_seq'::regclass)",
    ("github_events", "received_at"): "now()",
}


def _config() -> Config:
    return Config(str(REPO_ROOT / "alembic.ini"))


@pytest.fixture
def migrated_database_url(disposable_database_url, point_settings_at) -> str:
    """A disposable database upgraded to head through Alembic."""
    point_settings_at(disposable_database_url)
    command.upgrade(_config(), "head")
    return disposable_database_url


@pytest.fixture
def engine(migrated_database_url):
    engine = create_engine(migrated_database_url, poolclass=NullPool)
    yield engine
    engine.dispose()


def _current_revision(engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def _app_tables(engine) -> set[str]:
    return set(inspect(engine).get_table_names()) - {"alembic_version"}


def test_upgrade_head_creates_all_six_tables(engine):
    assert _app_tables(engine) == APP_TABLES
    assert _current_revision(engine) == "0003"


def test_columns_match_orm_models(engine):
    insp = inspect(engine)
    dialect = postgresql.dialect()
    for table in APP_TABLES:
        expected = {
            c.name: (c.type.compile(dialect), c.nullable)
            for c in Base.metadata.tables[table].columns
        }
        actual = {
            c["name"]: (c["type"].compile(dialect), c["nullable"])
            for c in insp.get_columns(table)
        }
        assert actual == expected, table


def test_primary_keys(engine):
    insp = inspect(engine)
    actual = {
        t: insp.get_pk_constraint(t)["constrained_columns"] for t in APP_TABLES
    }
    assert actual == PRIMARY_KEYS


def test_unique_constraints(engine):
    insp = inspect(engine)
    actual = {
        (t, uc["name"]): uc["column_names"]
        for t in APP_TABLES
        for uc in insp.get_unique_constraints(t)
    }
    assert actual == UNIQUE_CONSTRAINTS


def test_indexes(engine):
    insp = inspect(engine)
    actual = {
        (t, ix["name"]): (ix["column_names"], ix["unique"])
        for t in APP_TABLES
        for ix in insp.get_indexes(t)
        if "duplicates_constraint" not in ix  # skip indexes backing constraints
    }
    assert actual == INDEXES


def test_foreign_keys(engine):
    insp = inspect(engine)
    actual = {}
    for t in APP_TABLES:
        for fk in insp.get_foreign_keys(t):
            assert fk["referred_columns"] == ["id"]
            (column,) = fk["constrained_columns"]
            actual[(t, fk["name"])] = (
                column,
                fk["referred_table"],
                fk["options"].get("ondelete"),
            )
    assert actual == FOREIGN_KEYS


def test_server_defaults(engine):
    insp = inspect(engine)
    actual = {
        (t, c["name"]): c["default"]
        for t in APP_TABLES
        for c in insp.get_columns(t)
        if c["default"] is not None
    }
    assert actual == SERVER_DEFAULTS


def test_alembic_check_reports_no_drift(migrated_database_url):
    # Raises AutogenerateDiffsDetected if models and migrations disagree.
    command.check(_config())


def _insert_developer(conn, username: str) -> int:
    return conn.execute(
        text(
            "INSERT INTO developers "
            "(username, followers, following, public_repos, is_demo) "
            "VALUES (:u, 0, 0, 0, false) RETURNING id"
        ),
        {"u": username},
    ).scalar_one()


def test_downgrade_below_baseline_is_refused(
    disposable_database_url, point_settings_at
):
    # Exercise 0001's own guard: stop at the baseline, then try to go below.
    point_settings_at(disposable_database_url)
    command.upgrade(_config(), "0001")
    engine = create_engine(disposable_database_url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            _insert_developer(conn, "keepme")

        with pytest.raises(CommandError, match=r"0001 \(baseline\) is irreversible"):
            command.downgrade(_config(), "base")

        assert _app_tables(engine) == APP_TABLES
        assert _current_revision(engine) == "0001"
        with engine.connect() as conn:
            usernames = conn.execute(text("SELECT username FROM developers"))
            assert list(usernames.scalars()) == ["keepme"]
    finally:
        engine.dispose()


def test_downgrade_from_head_is_refused(engine):
    with engine.begin() as conn:
        _insert_developer(conn, "keepme")

    with pytest.raises(CommandError, match="irreversible"):
        command.downgrade(_config(), "base")

    assert _app_tables(engine) == APP_TABLES
    assert _current_revision(engine) == "0003"
    with engine.connect() as conn:
        usernames = conn.execute(text("SELECT username FROM developers")).scalars()
        assert list(usernames) == ["keepme"]


def test_database_usable_after_refused_downgrade(engine):
    with pytest.raises(CommandError):
        command.downgrade(_config(), "base")

    command.upgrade(_config(), "head")  # no-op at head
    assert _current_revision(engine) == "0003"

    event_sql = text(
        "INSERT INTO github_events (developer_id, owner_id, provider, "
        "event_type, github_event_id, occurred_at, payload, is_private) "
        "VALUES (:d, :d, 'github', 'commit', 'evt-1', now(), '{}', false) "
        "ON CONFLICT (owner_id, developer_id, provider, github_event_id) "
        "DO NOTHING RETURNING id"
    )
    with engine.begin() as conn:
        dev_id = _insert_developer(conn, "afterwards")
        first = conn.execute(event_sql, {"d": dev_id}).fetchall()
        repeat = conn.execute(event_sql, {"d": dev_id}).fetchall()
    assert len(first) == 1
    assert repeat == []  # idempotency key enforced by the constraint

    command.check(_config())
