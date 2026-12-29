"""Revisions 0004-0009 (deep ingestion), on disposable databases.

Upgrade with existing data, re-run on an adopted database, refusal of a
conflicting pre-existing object (nothing changes), irreversibility and
offline refusal. The application test database is never used.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parent.parent
DEEP_TABLES = {
    "repository_sync_state",
    "commits",
    "ingestion_coverage_intervals",
    "repository_storage_usage",
}


def _config() -> Config:
    return Config(str(REPO_ROOT / "alembic.ini"))


@pytest.fixture
def engine(disposable_database_url, point_settings_at):
    point_settings_at(disposable_database_url)
    engine = create_engine(disposable_database_url, poolclass=NullPool)
    yield engine
    engine.dispose()


def _revision(engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def _seed_m1(engine) -> None:
    with engine.begin() as conn:
        dev = conn.execute(
            text(
                "INSERT INTO developers (username, github_id, followers, following, "
                "public_repos, is_demo) VALUES ('octocat', 1, 0, 0, 0, false) "
                "RETURNING id"
            )
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO repositories (developer_id, owner_id, github_id, name, "
                "full_name, is_private, is_fork, stargazers_count, forks_count, "
                "open_issues_count, watchers_count) VALUES "
                "(:d, :d, 10, 'r', 'octocat/r', false, false, 0, 0, 0, 0), "
                "(:d, NULL, 11, 'legacy', 'octocat/legacy', false, false, 0, 0, 0, 0)"
            ),
            {"d": dev},
        )
        conn.execute(
            text(
                "INSERT INTO sync_jobs (id, developer_username, status, use_token, "
                "events_fetched, events_persisted, events_duplicates, "
                "repositories_synced) VALUES "
                "('job-ok', 'octocat', 'succeeded', true, 1, 1, 0, 2)"
            )
        )


def _sync_job_columns(engine) -> dict:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'sync_jobs'"
            )
        ).all()
    return {name: rest for name, *rest in rows}


def test_upgrade_from_0003_with_data_keeps_rows_and_marks_jobs_profile(engine):
    command.upgrade(_config(), "0003")
    _seed_m1(engine)

    command.upgrade(_config(), "head")

    assert _revision(engine) == "0009"
    with engine.connect() as conn:
        job = conn.execute(
            text(
                "SELECT kind, budget_postponements, not_before, deep_incomplete "
                "FROM sync_jobs WHERE id = 'job-ok'"
            )
        ).one()
        repos = conn.execute(text("SELECT count(*) FROM repositories")).scalar()
    assert tuple(job) == ("profile", 0, None, None)
    assert repos == 2
    columns = _sync_job_columns(engine)
    # The defaults stay: the M1 release inserts jobs without these columns.
    assert columns["kind"] == [
        "character varying",
        "NO",
        "'profile'::character varying",
    ]
    assert columns["budget_postponements"] == ["integer", "NO", "0"]
    assert DEEP_TABLES <= set(inspect(engine).get_table_names())
    command.check(_config())


def test_rerunning_0004_and_0005_on_an_adopted_database_is_harmless(engine):
    # 0005 checks its tables column for column, so it re-runs on a 0005
    # schema (0006 adds columns to them; see the 0006 re-run test).
    command.upgrade(_config(), "0005")
    _seed_m1(engine)
    with engine.connect() as conn:
        oids_before = dict(
            conn.execute(
                text(
                    "SELECT relname, oid FROM pg_class "
                    "WHERE relnamespace = 'public'::regnamespace"
                )
            ).all()
        )
    columns_before = _sync_job_columns(engine)

    command.stamp(_config(), "0003")
    command.upgrade(_config(), "0005")

    assert _revision(engine) == "0005"
    with engine.connect() as conn:
        oids_after = dict(
            conn.execute(
                text(
                    "SELECT relname, oid FROM pg_class "
                    "WHERE relnamespace = 'public'::regnamespace"
                )
            ).all()
        )
    assert oids_after == oids_before  # nothing dropped or recreated
    assert _sync_job_columns(engine) == columns_before


def test_conflicting_table_is_refused_and_nothing_changes(engine):
    command.upgrade(_config(), "0004")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE commits (id integer PRIMARY KEY)"))

    with pytest.raises(CommandError, match="0005 refused: table commits exists"):
        command.upgrade(_config(), "head")

    assert _revision(engine) == "0004"
    # One transaction: repository_sync_state (created before commits) is gone.
    assert set(inspect(engine).get_table_names()) & DEEP_TABLES == {"commits"}


def test_conflicting_sync_job_column_is_refused(engine):
    command.upgrade(_config(), "0003")
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE sync_jobs ADD COLUMN kind integer"))

    with pytest.raises(CommandError, match="0004 refused: sync_jobs.kind"):
        command.upgrade(_config(), "head")
    assert _revision(engine) == "0003"
    assert "not_before" not in _sync_job_columns(engine)


@pytest.mark.parametrize("target", ["0007", "0006", "0005", "0004", "0003"])
def test_downgrade_is_refused_and_data_kept(engine, target):
    command.upgrade(_config(), "head")
    _seed_m1(engine)

    with pytest.raises(CommandError, match="irreversible"):
        command.downgrade(_config(), target)

    assert _revision(engine) == "0009"
    assert DEEP_TABLES <= set(inspect(engine).get_table_names())
    assert "commit_files" in inspect(engine).get_table_names()


@pytest.mark.parametrize(
    "span", ["0003:0004", "0004:0005", "0005:0006", "0006:0007", "0007:0008"]
)
def test_offline_sql_rendering_is_refused(engine, span):
    with pytest.raises(CommandError, match="cannot be rendered as offline SQL"):
        command.upgrade(_config(), span, sql=True)


# --- expand/contract: the M1 release keeps working on the migrated schema ---

# Exactly the columns the M1 release's SyncJob(...) insert sends (no kind,
# no budget_postponements: the release predates them).
M1_JOB_INSERT = (
    "INSERT INTO sync_jobs (id, developer_username, status, use_token, "
    "events_fetched, events_persisted, events_duplicates, repositories_synced) "
    "VALUES (:id, 'octocat', 'queued', false, 0, 0, 0, 0)"
)


def test_m1_release_inserts_still_work_after_0004(engine):
    command.upgrade(_config(), "head")
    with engine.begin() as conn:
        conn.execute(text(M1_JOB_INSERT), {"id": "old-style"})
        conn.execute(
            text(
                "INSERT INTO sync_jobs (id, kind, developer_username, status, "
                "use_token, events_fetched, events_persisted, events_duplicates, "
                "repositories_synced, budget_postponements) VALUES "
                "('new-style', 'deep', 'octocat', 'queued', true, 0, 0, 0, 0, 2)"
            )
        )
        rows = dict(
            conn.execute(
                text("SELECT id, (kind, budget_postponements)::text FROM sync_jobs")
            ).all()
        )
    assert rows == {"old-style": "(profile,0)", "new-style": "(deep,2)"}


def test_m1_release_repository_upsert_still_works_after_0004(engine):
    command.upgrade(_config(), "head")
    _seed_m1(engine)
    with engine.begin() as conn:
        # The M1 upsert key is (owner_id, github_id); it never names the
        # dropped full_name constraint.
        conn.execute(
            text(
                "INSERT INTO repositories (developer_id, owner_id, github_id, "
                "name, full_name, is_private, is_fork, stargazers_count, "
                "forks_count, open_issues_count, watchers_count) "
                "SELECT developer_id, owner_id, 10, 'r2', 'octocat/r2', false, "
                "false, 1, 0, 0, 0 FROM repositories WHERE github_id = 10 "
                "ON CONFLICT (owner_id, github_id) DO UPDATE SET "
                "full_name = excluded.full_name"
            )
        )
        names = (
            conn.execute(text("SELECT full_name FROM repositories ORDER BY github_id"))
            .scalars()
            .all()
        )
    assert names == ["octocat/r2", "octocat/legacy"]


def _repo(conn, dev: int, github_id: int, full_name: str, superseded: bool):
    conn.execute(
        text(
            "INSERT INTO repositories (developer_id, owner_id, github_id, name, "
            "full_name, is_private, is_fork, stargazers_count, forks_count, "
            "open_issues_count, watchers_count, name_superseded_at) VALUES "
            "(:d, :d, :g, 'n', :f, false, false, 0, 0, 0, 0, "
            "CASE WHEN :s THEN now() END)"
        ),
        {"d": dev, "g": github_id, "f": full_name, "s": superseded},
    )


def test_full_name_is_unique_among_current_rows_only(engine):
    command.upgrade(_config(), "head")
    _seed_m1(engine)
    with engine.begin() as conn:
        dev = conn.execute(text("SELECT id FROM developers")).scalar_one()
        # A superseded row keeps its real name next to the current owner.
        _repo(conn, dev, 20, "octocat/r", superseded=True)
    with pytest.raises(Exception, match="uq_repositories_owner_current_full_name"):
        with engine.begin() as conn:
            _repo(conn, dev, 21, "octocat/r", superseded=False)
    with engine.connect() as conn:
        legacy_key = conn.execute(
            text(
                "SELECT count(*) FROM pg_constraint "
                "WHERE conname = 'uq_repositories_owner_full_name'"
            )
        ).scalar()
    assert legacy_key == 0


def test_conflicting_superseded_column_is_refused(engine):
    command.upgrade(_config(), "0003")
    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE repositories ADD COLUMN name_superseded_at text")
        )
    with pytest.raises(CommandError, match="name_superseded_at exists"):
        command.upgrade(_config(), "head")
    assert _revision(engine) == "0003"
    with engine.connect() as conn:
        kept = conn.execute(
            text(
                "SELECT count(*) FROM pg_constraint "
                "WHERE conname = 'uq_repositories_owner_full_name'"
            )
        ).scalar()
    assert kept == 1


# --- 0006: changed-file metadata --------------------------------------------


def _seed_commit(conn) -> tuple[int, int, int]:
    """A developer, a repository and one commit; returns their ids."""
    dev = conn.execute(text("SELECT id FROM developers")).scalar_one()
    repo = conn.execute(
        text("SELECT id FROM repositories WHERE github_id = 10")
    ).scalar_one()
    commit = conn.execute(
        text(
            "INSERT INTO commits (owner_id, repository_id, developer_id, sha, "
            "committed_at, message, message_truncated, parent_shas, "
            "detail_status, unavailable_attempts, files_status, files_stored, "
            "last_seen_at) VALUES "
            "(:d, :r, :d, repeat('a', 40), now(), 'm', false, '{}', 'pending', "
            "0, 'pending', 0, now()) RETURNING id"
        ),
        {"d": dev, "r": repo},
    ).scalar_one()
    return dev, repo, commit


def _relation_oids(engine) -> dict:
    with engine.connect() as conn:
        return dict(
            conn.execute(
                text(
                    "SELECT relname, oid FROM pg_class "
                    "WHERE relnamespace = 'public'::regnamespace"
                )
            ).all()
        )


def test_0006_upgrade_from_0005_keeps_rows_and_adds_defaults(engine):
    command.upgrade(_config(), "0005")
    _seed_m1(engine)
    with engine.begin() as conn:
        _, repo, commit = _seed_commit(conn)
        conn.execute(
            text(
                "INSERT INTO repository_storage_usage (owner_id, repository_id, "
                "commits_rows, coverage_interval_rows, text_bytes) "
                "SELECT owner_id, id, 1, 0, 5 FROM repositories WHERE id = :r"
            ),
            {"r": repo},
        )

    command.upgrade(_config(), "head")

    assert _revision(engine) == "0009"
    with engine.connect() as conn:
        usage = conn.execute(
            text("SELECT commits_rows, commit_files_rows FROM repository_storage_usage")
        ).one()
        kept = conn.execute(text("SELECT id FROM commits")).scalar_one()
    assert tuple(usage) == (1, 0) and kept == commit
    command.check(_config())


def test_0005_release_inserts_still_work_after_0006(engine):
    """The previous release names none of 0006's columns in its inserts."""
    command.upgrade(_config(), "head")
    _seed_m1(engine)
    with engine.begin() as conn:
        dev, repo, _ = _seed_commit(conn)
        conn.execute(
            text(
                "INSERT INTO repository_sync_state (owner_id, repository_id, "
                "commits_status, commits_backfill_done, run_commits_used) "
                "VALUES (:d, :r, 'never', false, 0)"
            ),
            {"d": dev, "r": repo},
        )
        conn.execute(
            text(
                "INSERT INTO repository_storage_usage (owner_id, repository_id, "
                "commits_rows, coverage_interval_rows, text_bytes) "
                "VALUES (:d, :r, 1, 0, 0)"
            ),
            {"d": dev, "r": repo},
        )
        state = conn.execute(
            text(
                "SELECT run_file_rows_used, file_budget_exhausted_job_id "
                "FROM repository_sync_state"
            )
        ).one()
        usage = conn.execute(
            text("SELECT commit_files_rows FROM repository_storage_usage")
        ).scalar_one()
    assert tuple(state) == (0, None) and usage == 0


def test_rerunning_0006_on_an_adopted_database_is_harmless(engine):
    command.upgrade(_config(), "head")
    _seed_m1(engine)
    with engine.begin() as conn:
        dev, repo, commit = _seed_commit(conn)
        conn.execute(
            text(
                "INSERT INTO commit_files (owner_id, repository_id, commit_id, "
                "path, status, patch_available) "
                "VALUES (:d, :r, :c, 'a.py', 'added', true)"
            ),
            {"d": dev, "r": repo, "c": commit},
        )
    before = _relation_oids(engine)

    command.stamp(_config(), "0005")
    command.upgrade(_config(), "head")

    assert _revision(engine) == "0009"
    assert _relation_oids(engine) == before
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM commit_files")).scalar() == 1


def test_conflicting_commit_files_table_is_refused_and_nothing_changes(engine):
    command.upgrade(_config(), "0005")
    with engine.begin() as conn:
        conn.execute(
            text("CREATE TABLE commit_files (id bigint PRIMARY KEY, patch text)")
        )

    with pytest.raises(CommandError, match="0006 refused: table commit_files"):
        command.upgrade(_config(), "head")

    assert _revision(engine) == "0005"
    with engine.connect() as conn:
        added = conn.execute(
            text(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'repository_sync_state' "
                "AND column_name = 'run_file_rows_used'"
            )
        ).scalar()
    assert added == 0  # one transaction: the earlier columns rolled back


def test_conflicting_file_budget_column_is_refused(engine):
    command.upgrade(_config(), "0005")
    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE repository_sync_state ADD COLUMN run_file_rows_used text")
        )
    with pytest.raises(CommandError, match="run_file_rows_used exists"):
        command.upgrade(_config(), "head")
    assert _revision(engine) == "0005"
    assert "commit_files" not in inspect(engine).get_table_names()


# --- 0007: pull requests ------------------------------------------------------


def test_0006_release_inserts_still_work_after_0007(engine):
    """The previous release names none of 0007's columns in its inserts."""
    command.upgrade(_config(), "0006")
    _seed_m1(engine)
    command.upgrade(_config(), "head")
    assert _revision(engine) == "0009"
    with engine.begin() as conn:
        dev, repo, _ = _seed_commit(conn)
        conn.execute(
            text(
                "INSERT INTO repository_sync_state (owner_id, repository_id, "
                "commits_status, commits_backfill_done, run_commits_used, "
                "run_file_rows_used) VALUES (:d, :r, 'never', false, 0, 0)"
            ),
            {"d": dev, "r": repo},
        )
        conn.execute(
            text(
                "INSERT INTO repository_storage_usage (owner_id, repository_id, "
                "commits_rows, coverage_interval_rows, text_bytes, "
                "commit_files_rows) VALUES (:d, :r, 1, 0, 0, 0)"
            ),
            {"d": dev, "r": repo},
        )
        state = conn.execute(
            text(
                "SELECT pulls_status, run_pulls_used, pulls_listed_job_id "
                "FROM repository_sync_state"
            )
        ).one()
        usage = conn.execute(
            text(
                "SELECT pull_requests_rows, pull_request_heads_rows, "
                "pull_request_reviews_rows FROM repository_storage_usage"
            )
        ).one()
    assert tuple(state) == ("never", 0, None)
    assert tuple(usage) == (0, 0, 0)
    command.check(_config())


def test_rerunning_0007_on_an_adopted_database_is_harmless(engine):
    command.upgrade(_config(), "head")
    _seed_m1(engine)
    before = _relation_oids(engine)

    command.stamp(_config(), "0006")
    command.upgrade(_config(), "head")

    assert _revision(engine) == "0009"
    assert _relation_oids(engine) == before


def test_conflicting_pull_requests_table_is_refused_and_nothing_changes(engine):
    command.upgrade(_config(), "0006")
    with engine.begin() as conn:
        conn.execute(
            text("CREATE TABLE pull_requests (id bigint PRIMARY KEY, body text)")
        )

    with pytest.raises(CommandError, match="0007 refused: table pull_requests"):
        command.upgrade(_config(), "head")

    assert _revision(engine) == "0006"
    tables = set(inspect(engine).get_table_names())
    assert "pull_request_reviews" not in tables
    with engine.connect() as conn:
        added = conn.execute(
            text(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'repository_sync_state' "
                "AND column_name = 'pulls_status'"
            )
        ).scalar()
    assert added == 0  # one transaction: the earlier columns rolled back


# --- 0008: manifests --------------------------------------------------------------


def test_0007_release_inserts_still_work_after_0008(engine):
    """The previous release names none of 0008's columns in its inserts."""
    command.upgrade(_config(), "head")
    _seed_m1(engine)
    with engine.begin() as conn:
        dev, repo, _ = _seed_commit(conn)
        conn.execute(
            text(
                "INSERT INTO repository_sync_state (owner_id, repository_id, "
                "commits_status, commits_backfill_done, run_commits_used, "
                "run_file_rows_used, pulls_status, run_pulls_used) "
                "VALUES (:d, :r, 'never', false, 0, 0, 'never', 0)"
            ),
            {"d": dev, "r": repo},
        )
        conn.execute(
            text(
                "INSERT INTO repository_storage_usage (owner_id, repository_id, "
                "commits_rows, coverage_interval_rows, text_bytes, "
                "commit_files_rows, pull_requests_rows, pull_request_heads_rows, "
                "pull_request_reviews_rows) VALUES (:d, :r, 1, 0, 0, 0, 0, 0, 0)"
            ),
            {"d": dev, "r": repo},
        )
        state = conn.execute(
            text(
                "SELECT manifests_status, manifests_head_sha FROM repository_sync_state"
            )
        ).one()
        usage = conn.execute(
            text(
                "SELECT manifests_rows, manifest_dependency_rows "
                "FROM repository_storage_usage"
            )
        ).one()
    assert tuple(state) == ("never", None) and tuple(usage) == (0, 0)


def test_rerunning_0008_on_an_adopted_database_is_harmless(engine):
    command.upgrade(_config(), "head")
    _seed_m1(engine)
    before = _relation_oids(engine)

    command.stamp(_config(), "0007")
    command.upgrade(_config(), "head")

    assert _revision(engine) == "0009"
    assert _relation_oids(engine) == before
    command.check(_config())


def test_conflicting_manifests_table_is_refused_and_nothing_changes(engine):
    command.upgrade(_config(), "0007")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE repository_manifests (id bigint PRIMARY KEY, "
                "content text)"
            )
        )

    with pytest.raises(CommandError, match="0008 refused: table repository_manif"):
        command.upgrade(_config(), "head")

    assert _revision(engine) == "0007"
    assert "manifest_dependencies" not in inspect(engine).get_table_names()


# --- 0009: code signals -----------------------------------------------------------


def _seed_file(conn) -> tuple[int, int, int]:
    dev, repo, commit = _seed_commit(conn)
    file_id = conn.execute(
        text(
            "INSERT INTO commit_files (owner_id, repository_id, commit_id, path, "
            "status, patch_available) VALUES (:d, :r, :c, 'a.py', 'added', true) "
            "RETURNING id"
        ),
        {"d": dev, "r": repo, "c": commit},
    ).scalar_one()
    return dev, repo, file_id


def test_0009_keeps_rows_and_0008_release_inserts_still_work(engine):
    """Data from before stays; the previous release names no new column."""
    command.upgrade(_config(), "0008")
    _seed_m1(engine)
    with engine.begin() as conn:
        dev, repo, file_id = _seed_file(conn)
    command.upgrade(_config(), "head")
    assert _revision(engine) == "0009"
    with engine.begin() as conn:
        assert conn.execute(text("SELECT id, path FROM commit_files")).all() == [
            (file_id, "a.py")
        ]
        conn.execute(
            text(
                "INSERT INTO repository_sync_state (owner_id, repository_id, "
                "commits_status, commits_backfill_done, run_commits_used, "
                "run_file_rows_used, pulls_status, run_pulls_used, "
                "manifests_status) "
                "VALUES (:d, :r, 'never', false, 0, 0, 'never', 0, 'never')"
            ),
            {"d": dev, "r": repo},
        )
        conn.execute(
            text(
                "INSERT INTO repository_storage_usage (owner_id, repository_id, "
                "commits_rows, coverage_interval_rows, text_bytes, "
                "commit_files_rows, pull_requests_rows, pull_request_heads_rows, "
                "pull_request_reviews_rows, manifests_rows, "
                "manifest_dependency_rows) "
                "VALUES (:d, :r, 1, 0, 0, 1, 0, 0, 0, 0, 0)"
            ),
            {"d": dev, "r": repo},
        )
        state = conn.execute(
            text(
                "SELECT signals_head_sha, signals_checked_at, code_signals_rows "
                "FROM repository_sync_state, repository_storage_usage"
            )
        ).one()
        job = conn.execute(
            text("SELECT signals_charged_ms, signals_stopped_reason FROM sync_jobs")
        ).one()
    assert tuple(state) == (None, None, 0) and tuple(job) == (None, None)
    command.check(_config())


def test_rerunning_0009_on_an_adopted_database_is_harmless(engine):
    command.upgrade(_config(), "head")
    _seed_m1(engine)
    before = _relation_oids(engine)

    command.stamp(_config(), "0008")
    command.upgrade(_config(), "head")

    assert _revision(engine) == "0009"
    assert _relation_oids(engine) == before
    command.check(_config())


@pytest.mark.parametrize(
    ("conflict", "message"),
    [
        (
            "CREATE TABLE commit_file_signals (commit_file_id bigint, source text)",
            "0009 refused: table commit_file_signals",
        ),
        (
            "ALTER TABLE sync_jobs ADD COLUMN signals_charged_ms text",
            "0009 refused: sync_jobs.signals_charged_ms",
        ),
        (
            "ALTER TABLE commit_files ADD CONSTRAINT "
            "uq_commit_files_id_owner_repository UNIQUE (id)",
            "0009 refused: uq_commit_files_id_owner_repository",
        ),
    ],
)
def test_0009_refuses_a_conflicting_object_and_changes_nothing(
    engine, conflict, message
):
    command.upgrade(_config(), "0008")
    with engine.begin() as conn:
        conn.execute(text(conflict))

    with pytest.raises(CommandError, match=message):
        command.upgrade(_config(), "head")

    assert _revision(engine) == "0008"
    columns = {c["name"] for c in inspect(engine).get_columns("repository_sync_state")}
    assert not {"signals_head_sha", "signals_checked_at"} & columns


def test_0009_gives_up_when_the_table_stays_locked(engine, monkeypatch):
    """It waits for lock_timeout at most, and leaves the database at 0008."""
    command.upgrade(_config(), "0008")
    from alembic.script import ScriptDirectory

    module = ScriptDirectory.from_config(_config()).get_revision("0009").module
    source = Path(module.__file__).read_text(encoding="utf-8")
    assert "SET LOCAL lock_timeout" in source and module.LOCK_TIMEOUT == "10s"
    with engine.connect() as holder:
        holder.execute(text("LOCK TABLE commit_files IN ACCESS SHARE MODE"))
        with engine.connect() as conn, pytest.raises(Exception, match="lock timeout"):
            conn.execute(text("SET LOCAL lock_timeout = '200ms'"))
            conn.execute(
                text("ALTER TABLE commit_files ADD CONSTRAINT x UNIQUE (id, owner_id)")
            )
    assert _revision(engine) == "0008"


def test_which_builds_accept_a_database_at_0009(engine, tmp_path):
    """Rollback: a build that has 0009 is current; one from before is not."""
    import shutil

    from alembic.script import ScriptDirectory
    from app.schema_version import MIGRATIONS_DIR, SchemaState, classify

    command.upgrade(_config(), "head")
    current = (_revision(engine),)
    script = ScriptDirectory(str(MIGRATIONS_DIR))
    assert classify(current, script).state is SchemaState.CURRENT

    older = tmp_path / "migrations"
    shutil.copytree(
        MIGRATIONS_DIR, older, ignore=shutil.ignore_patterns("*_0009_*", "__pycache__")
    )
    before = classify(current, ScriptDirectory(str(older)))
    assert before.state is SchemaState.UNRECOGNIZED
    assert before.expected == ("0008",)


@pytest.mark.parametrize(
    "values",
    [
        "(:f, :d + 1, :r, 1, 'extracted', '{}', NULL)",  # another owner
        "(:f, :d, :r + 1, 1, 'extracted', '{}', NULL)",  # another repository
        "(:f + 1, :d, :r, 1, 'extracted', '{}', NULL)",  # no such file
        "(:f, :d, :r, 1, 'unknown', '{}', NULL)",
        "(:f, :d, :r, 1, 'failed', '{backward}', NULL)",
        "(:f, :d, :r, 1, 'extracted', '{}', 'current')",
    ],
)
def test_inconsistent_signal_rows_are_rejected(engine, values):
    command.upgrade(_config(), "head")
    _seed_m1(engine)
    insert = (
        "INSERT INTO commit_file_signals (commit_file_id, owner_id, repository_id, "
        "extractor_version, status, codes, head_state) VALUES "
    )
    with engine.begin() as conn:
        dev, repo, file_id = _seed_file(conn)
        params = {"f": file_id, "d": dev, "r": repo}
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(insert + values), params)
    with engine.begin() as conn:
        conn.execute(
            text(insert + "(:f, :d, :r, 1, 'extracted', '{backward}', 'same')"), params
        )
        conn.execute(text("DELETE FROM commits"))
        left = conn.execute(text("SELECT count(*) FROM commit_file_signals")).scalar()
    assert left == 0
