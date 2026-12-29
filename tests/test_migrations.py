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
    # M1.5 deep ingestion (0005)
    "repository_sync_state",
    "commits",
    "ingestion_coverage_intervals",
    "repository_storage_usage",
    # M1.5.2 changed files (0006)
    "commit_files",
    # M1.5.3 pull requests (0007)
    "pull_requests",
    "pull_request_heads",
    "pull_request_reviews",
    # M1.5.4 manifests (0008)
    "repository_manifests",
    "manifest_dependencies",
    # M2.10 code signals (0009)
    "commit_file_signals",
}

HEAD = "0009"

PRIMARY_KEYS = {table: ["id"] for table in APP_TABLES}
PRIMARY_KEYS["repository_storage_usage"] = ["repository_id", "owner_id"]
PRIMARY_KEYS["commit_file_signals"] = ["commit_file_id"]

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
    ("github_events", "uq_github_event_identity"): [
        "owner_id",
        "developer_id",
        "provider",
        "github_event_id",
    ],
    ("repositories", "uq_repositories_id_owner"): ["id", "owner_id"],
    ("repository_sync_state", "uq_repository_sync_state_repository"): [
        "owner_id",
        "repository_id",
    ],
    ("commits", "uq_commits_repository_sha"): ["owner_id", "repository_id", "sha"],
    ("commits", "uq_commits_id_owner"): ["id", "owner_id"],
    ("commits", "uq_commits_id_owner_repository"): [
        "id",
        "owner_id",
        "repository_id",
    ],
    ("commit_files", "uq_commit_files_commit_path"): [
        "owner_id",
        "commit_id",
        "path_md5",
    ],
    ("pull_requests", "uq_pull_requests_number"): [
        "owner_id",
        "repository_id",
        "number",
    ],
    ("pull_requests", "uq_pull_requests_id_owner_repository"): [
        "id",
        "owner_id",
        "repository_id",
    ],
    ("pull_request_heads", "uq_pull_request_heads_sha"): [
        "owner_id",
        "pull_request_id",
        "head_sha",
    ],
    ("pull_request_reviews", "uq_pull_request_reviews_github_id"): [
        "owner_id",
        "pull_request_id",
        "github_id",
    ],
    ("commit_files", "uq_commit_files_id_owner_repository"): [
        "id",
        "owner_id",
        "repository_id",
    ],
    ("repository_manifests", "uq_repository_manifests_path_blob"): [
        "owner_id",
        "repository_id",
        "path",
        "blob_sha",
    ],
    ("repository_manifests", "uq_repository_manifests_id_owner_repository"): [
        "id",
        "owner_id",
        "repository_id",
    ],
    ("manifest_dependencies", "uq_manifest_dependencies_entry"): [
        "owner_id",
        "manifest_id",
        "ecosystem",
        "name",
        "scope",
    ],
}

# (table, name) -> (columns, unique). Indexes not backing a constraint.
INDEXES = {
    ("developers", "ix_developers_username"): (["username"], False),
    ("auth_sessions", "ix_auth_sessions_developer_id"): (["developer_id"], False),
    ("fetched_developers", "ix_fetched_developers_owner_id"): (["owner_id"], False),
    ("repositories", "ix_repositories_developer_id"): (["developer_id"], False),
    ("repositories", "ix_repositories_owner_id"): (["owner_id"], False),
    # Replaces the full-table uq_repositories_owner_full_name (revision 0004).
    ("repositories", "uq_repositories_owner_current_full_name"): (
        ["owner_id", "full_name"],
        True,
    ),
    ("sync_jobs", "ix_sync_jobs_developer_username"): (["developer_username"], False),
    ("github_events", "ix_github_events_developer_occurred"): (
        ["developer_id", "occurred_at"],
        False,
    ),
    ("github_events", "ix_github_events_owner_id"): (["owner_id"], False),
    ("sync_jobs", "uq_sync_jobs_one_active_deep_per_owner"): (["owner_id"], True),
    ("commits", "ix_commits_owner_developer_committed"): (
        ["owner_id", "developer_id", "committed_at"],
        False,
    ),
    ("commits", "ix_commits_repository_committed"): (
        ["repository_id", "committed_at"],
        False,
    ),
    ("commits", "ix_commits_detail_pending"): (
        ["owner_id", "repository_id", "committed_at"],
        False,
    ),
    ("commits", "ix_commits_files_pending"): (
        ["owner_id", "repository_id", "committed_at"],
        False,
    ),
    ("ingestion_coverage_intervals", "ix_ingestion_coverage_intervals_lookup"): (
        ["owner_id", "repository_id", "stream", "range_start"],
        False,
    ),
    ("commit_files", "ix_commit_files_repository"): (
        ["owner_id", "repository_id"],
        False,
    ),
    ("pull_requests", "ix_pull_requests_reviews_pending"): (
        ["owner_id", "repository_id", "gh_updated_at"],
        False,
    ),
    ("repository_manifests", "uq_repository_manifests_current_path"): (
        ["owner_id", "repository_id", "path"],
        True,
    ),
    ("commit_file_signals", "ix_commit_file_signals_repository"): (
        ["owner_id", "repository_id"],
        False,
    ),
    ("manifest_dependencies", "ix_manifest_dependencies_name"): (
        ["owner_id", "ecosystem", "name"],
        False,
    ),
}

# Partial indexes: name -> predicate fragment that must appear in indexdef.
PARTIAL_INDEXES = {
    "uq_repositories_owner_current_full_name": "name_superseded_at IS NULL",
    "uq_sync_jobs_one_active_deep_per_owner": "kind)::text = 'deep'",
    "ix_commits_detail_pending": "detail_status)::text = 'pending'",
    "ix_commits_files_pending": "files_status)::text = 'pending'",
    "ix_pull_requests_reviews_pending": "reviews_status)::text = 'pending'",
    "uq_repository_manifests_current_path": "WHERE is_current",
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

# M1.5 tables: (table, name) -> (columns, referred table, referred columns,
# ON DELETE). Ownership travels with every repository reference.
_JOB_FKS = {
    "repository_sync_state": [
        "selection_job_id",
        "run_job_id",
        "last_pass_job_id",
        "file_budget_exhausted_job_id",
        "pulls_listed_job_id",
    ],
    "commits": ["files_status_job_id", "first_seen_job_id", "last_seen_job_id"],
    "ingestion_coverage_intervals": ["job_id"],
    "commit_files": ["first_seen_job_id"],
    "pull_requests": ["first_seen_job_id", "last_seen_job_id"],
    "pull_request_heads": ["first_seen_job_id"],
    "pull_request_reviews": ["first_seen_job_id"],
    "repository_manifests": ["first_seen_job_id"],
}
DEEP_FOREIGN_KEYS = {
    **{
        (table, f"fk_{table}_repository_owner"): (
            ["repository_id", "owner_id"],
            "repositories",
            ["id", "owner_id"],
            "CASCADE",
        )
        for table in (
            "repository_sync_state",
            "commits",
            "ingestion_coverage_intervals",
            "repository_storage_usage",
            "commit_files",
            "pull_requests",
            "pull_request_heads",
            "pull_request_reviews",
            "repository_manifests",
            "manifest_dependencies",
        )
    },
    **{
        (table, f"{table}_owner_id_fkey"): (
            ["owner_id"],
            "developers",
            ["id"],
            "CASCADE",
        )
        for table in (
            "repository_sync_state",
            "commits",
            "ingestion_coverage_intervals",
            "repository_storage_usage",
            "commit_files",
            "pull_requests",
            "pull_request_heads",
            "pull_request_reviews",
            "repository_manifests",
            "manifest_dependencies",
        )
    },
    ("commit_file_signals", "commit_file_signals_owner_id_fkey"): (
        ["owner_id"],
        "developers",
        ["id"],
        "CASCADE",
    ),
    # A signal's owner and repository are its file's.
    ("commit_file_signals", "fk_commit_file_signals_file"): (
        ["commit_file_id", "owner_id", "repository_id"],
        "commit_files",
        ["id", "owner_id", "repository_id"],
        "CASCADE",
    ),
    # A dependency's owner and repository are its manifest's.
    ("manifest_dependencies", "fk_manifest_dependencies_manifest"): (
        ["manifest_id", "owner_id", "repository_id"],
        "repository_manifests",
        ["id", "owner_id", "repository_id"],
        "CASCADE",
    ),
    # A head's or review's owner and repository are its pull request's.
    **{
        (table, f"fk_{table}_pull_request"): (
            ["pull_request_id", "owner_id", "repository_id"],
            "pull_requests",
            ["id", "owner_id", "repository_id"],
            "CASCADE",
        )
        for table in ("pull_request_heads", "pull_request_reviews")
    },
    # A file row's owner and repository are its commit's.
    ("commit_files", "fk_commit_files_commit"): (
        ["commit_id", "owner_id", "repository_id"],
        "commits",
        ["id", "owner_id", "repository_id"],
        "CASCADE",
    ),
    ("commits", "commits_developer_id_fkey"): (
        ["developer_id"],
        "developers",
        ["id"],
        "CASCADE",
    ),
    **{
        (table, f"{table}_{column}_fkey"): ([column], "sync_jobs", ["id"], "SET NULL")
        for table, columns in _JOB_FKS.items()
        for column in columns
    },
}
DEEP_TABLES = {table for table, _ in DEEP_FOREIGN_KEYS}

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
    # Kept for the M1 release's inserts during migrate-before-deploy.
    ("sync_jobs", "kind"): "'profile'::character varying",
    ("sync_jobs", "budget_postponements"): "0",
    ("github_events", "id"): "nextval('github_events_id_seq'::regclass)",
    ("github_events", "received_at"): "now()",
    ("repository_sync_state", "id"): (
        "nextval('repository_sync_state_id_seq'::regclass)"
    ),
    ("repository_sync_state", "created_at"): "now()",
    ("repository_sync_state", "updated_at"): "now()",
    ("commits", "id"): "nextval('commits_id_seq'::regclass)",
    ("commits", "first_seen_at"): "now()",
    ("ingestion_coverage_intervals", "id"): (
        "nextval('ingestion_coverage_intervals_id_seq'::regclass)"
    ),
    ("ingestion_coverage_intervals", "recorded_at"): "now()",
    ("repository_storage_usage", "updated_at"): "now()",
    # Kept for the previous release's inserts during migrate-before-deploy.
    ("repository_sync_state", "run_file_rows_used"): "0",
    ("repository_storage_usage", "commit_files_rows"): "0",
    ("commit_files", "id"): "nextval('commit_files_id_seq'::regclass)",
    ("commit_files", "first_seen_at"): "now()",
    ("repository_sync_state", "pulls_status"): "'never'::character varying",
    ("repository_sync_state", "run_pulls_used"): "0",
    ("repository_storage_usage", "pull_requests_rows"): "0",
    ("repository_storage_usage", "pull_request_heads_rows"): "0",
    ("repository_storage_usage", "pull_request_reviews_rows"): "0",
    ("repository_sync_state", "manifests_status"): "'never'::character varying",
    ("repository_storage_usage", "manifests_rows"): "0",
    ("repository_storage_usage", "manifest_dependency_rows"): "0",
    ("repository_storage_usage", "code_signals_rows"): "0",
    **{
        (table, column): default
        for table in (
            "pull_requests",
            "pull_request_heads",
            "pull_request_reviews",
            "repository_manifests",
        )
        for column, default in (
            ("id", f"nextval('{table}_id_seq'::regclass)"),
            ("first_seen_at", "now()"),
        )
    },
    ("manifest_dependencies", "id"): (
        "nextval('manifest_dependencies_id_seq'::regclass)"
    ),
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


def test_upgrade_head_creates_all_tables(engine):
    assert _app_tables(engine) == APP_TABLES
    assert _current_revision(engine) == HEAD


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
    actual = {t: insp.get_pk_constraint(t)["constrained_columns"] for t in APP_TABLES}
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
    for t in APP_TABLES - DEEP_TABLES:
        for fk in insp.get_foreign_keys(t):
            assert fk["referred_columns"] == ["id"]
            (column,) = fk["constrained_columns"]
            actual[(t, fk["name"])] = (
                column,
                fk["referred_table"],
                fk["options"].get("ondelete"),
            )
    assert actual == FOREIGN_KEYS


def test_deep_foreign_keys_carry_ownership(engine):
    insp = inspect(engine)
    actual = {
        (t, fk["name"]): (
            fk["constrained_columns"],
            fk["referred_table"],
            fk["referred_columns"],
            fk["options"].get("ondelete"),
        )
        for t in DEEP_TABLES
        for fk in insp.get_foreign_keys(t)
    }
    assert actual == DEEP_FOREIGN_KEYS


def test_partial_index_predicates(engine):
    with engine.connect() as conn:
        definitions = dict(
            conn.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = current_schema()"
                )
            ).all()
        )
    for name, predicate in PARTIAL_INDEXES.items():
        assert "WHERE" in definitions[name], name
        assert predicate in definitions[name], (name, definitions[name])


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

        # At the baseline: exactly the M1 tables (the deep tables are 0005's).
        assert _app_tables(engine) == APP_TABLES - DEEP_TABLES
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
    assert _current_revision(engine) == HEAD
    with engine.connect() as conn:
        usernames = conn.execute(text("SELECT username FROM developers")).scalars()
        assert list(usernames) == ["keepme"]


def test_database_usable_after_refused_downgrade(engine):
    with pytest.raises(CommandError):
        command.downgrade(_config(), "base")

    command.upgrade(_config(), "head")  # no-op at head
    assert _current_revision(engine) == HEAD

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
