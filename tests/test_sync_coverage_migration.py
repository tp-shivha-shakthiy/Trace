"""Revision 0003: exact sync coverage columns on ``sync_jobs``.

Runs Alembic against brand-new disposable databases only (see
``tests/disposable_db.py``); the application test database is never used.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parent.parent
COLUMNS = ("repositories_truncated", "events_truncated")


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


def _columns(engine) -> dict[str, tuple]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'sync_jobs' "
                "AND column_name IN ('repositories_truncated', 'events_truncated')"
            )
        ).all()
    return {name: (kind, nullable, default) for name, kind, nullable, default in rows}


def _seed_jobs(engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO sync_jobs (id, developer_username, status, use_token, "
                "events_fetched, events_persisted, events_duplicates, "
                "repositories_synced) VALUES "
                "('job-ok', 'octocat', 'succeeded', false, 90, 90, 0, 200), "
                "('job-failed', 'octocat', 'failed', false, 0, 0, 0, 0)"
            )
        )


def _jobs(engine) -> list[tuple]:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT id, status, repositories_synced, events_fetched, "
                "repositories_truncated, events_truncated "
                "FROM sync_jobs ORDER BY id"
            )
        ).all()


def test_fresh_database_reaches_0003_with_nullable_boolean_columns(engine):
    command.upgrade(_config(), "0003")

    assert _revision(engine) == "0003"
    assert _columns(engine) == {name: ("boolean", "YES", None) for name in COLUMNS}
    # The ORM is the head schema: 0003's database continues to a head with
    # no drift, and later revisions leave these columns as 0003 made them.
    command.upgrade(_config(), "head")
    assert _columns(engine) == {name: ("boolean", "YES", None) for name in COLUMNS}
    command.check(_config())  # ORM and migrations agree: no drift


def test_existing_0002_database_upgrades_without_backfilling(engine):
    command.upgrade(_config(), "0002")
    _seed_jobs(engine)
    before = _jobs_without_new_columns(engine)

    command.upgrade(_config(), "0003")

    assert _revision(engine) == "0003"
    assert _jobs_without_new_columns(engine) == before  # data preserved
    # Coverage of historical jobs was never recorded: unknown, not false.
    assert [(job_id, r, e) for job_id, *_, r, e in _jobs(engine)] == [
        ("job-failed", None, None),
        ("job-ok", None, None),
    ]
    command.upgrade(_config(), "head")
    assert _jobs_without_new_columns(engine) == before  # still preserved
    command.check(_config())


def _jobs_without_new_columns(engine) -> list[tuple]:
    """Only pre-0003 columns, so it also works before the upgrade."""
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT id, status, repositories_synced, events_fetched "
                "FROM sync_jobs ORDER BY id"
            )
        ).all()


def test_rerunning_0003_on_an_adopted_database_is_harmless(engine):
    command.upgrade(_config(), "0003")
    _seed_jobs(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE sync_jobs SET repositories_truncated = true WHERE id = 'job-ok'"
            )
        )

    command.stamp(_config(), "0002")
    command.upgrade(_config(), "0003")

    assert _revision(engine) == "0003"
    assert _jobs(engine)[1][-2:] == (True, None)  # recorded values untouched


@pytest.mark.parametrize(
    "conflicting",
    [
        "ALTER TABLE sync_jobs ADD COLUMN events_truncated integer",
        "ALTER TABLE sync_jobs ADD COLUMN events_truncated boolean NOT NULL "
        "DEFAULT false",
        "ALTER TABLE sync_jobs ADD COLUMN events_truncated boolean DEFAULT false",
    ],
)
def test_conflicting_existing_column_is_refused_and_nothing_changes(
    engine, conflicting
):
    command.upgrade(_config(), "0002")
    with engine.begin() as conn:
        conn.execute(text(conflicting))
    columns_before = _columns(engine)

    with pytest.raises(CommandError, match="0003 refused"):
        command.upgrade(_config(), "0003")

    assert _revision(engine) == "0002"
    # One transaction: repositories_truncated was not added either.
    assert _columns(engine) == columns_before
    assert "repositories_truncated" not in _columns(engine)


def test_downgrade_from_0003_is_refused_and_data_kept(engine):
    command.upgrade(_config(), "0003")
    _seed_jobs(engine)
    before = _jobs(engine)

    with pytest.raises(CommandError, match="0003 .* is irreversible"):
        command.downgrade(_config(), "0002")

    assert _revision(engine) == "0003"
    assert _jobs(engine) == before
    assert set(_columns(engine)) == set(COLUMNS)


def test_offline_sql_rendering_of_0003_is_refused(engine):
    with pytest.raises(CommandError, match="cannot be rendered as offline SQL"):
        command.upgrade(_config(), "0002:0003", sql=True)


def test_0003_sets_a_lock_timeout(engine):
    """The ADD COLUMN lock is bounded, like 0002's catalog changes."""
    command.upgrade(_config(), "0002")
    blocker = engine.connect()
    transaction = blocker.begin()
    try:
        blocker.execute(text("LOCK TABLE sync_jobs IN ACCESS SHARE MODE"))
        with pytest.raises(Exception, match="lock timeout"):
            command.upgrade(_config(), "0003")
    finally:
        transaction.rollback()
        blocker.close()

    assert _revision(engine) == "0002"
    command.upgrade(_config(), "0003")  # succeeds once the lock is released
    assert _revision(engine) == "0003"
