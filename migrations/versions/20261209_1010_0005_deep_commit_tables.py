"""deep (M1.5) commit ingestion tables

Creates the tables of M1.5 phase 1 (architecture v5, revision 0005):

* ``repository_sync_state``: per (owner, repository) selection, commit
  cursors, the current run's commit budget and the last pass outcome;
* ``commits``: commit metadata in one owner's partition. No patch, no file
  contents and no email columns (decision 7). Detail and file status are
  backed by CHECK constraints, so an inconsistent status cannot be stored;
* ``ingestion_coverage_intervals``: what was listed and ingested, excluded
  by the per-run cap, or unavailable from GitHub, as half-open time ranges
  (no row = not attempted);
* ``repository_storage_usage``: cumulative row counters per repository,
  updated in the same transaction as the rows they count (no eviction:
  storage growth is reported, never trimmed automatically).

Ownership: every table has ``owner_id`` NOT NULL (FK ``developers`` CASCADE)
and references its repository through the composite foreign key
``(repository_id, owner_id) -> repositories (id, owner_id)`` ON DELETE
CASCADE (``uq_repositories_id_owner``, revision 0004), so a row in one
owner's partition cannot point at another owner's repository. Job references
are plain foreign keys to ``sync_jobs`` ON DELETE SET NULL.

Coverage intervals of one (owner, repository, stream) must not overlap.
That is enforced by the writer under the repository's sync-state row lock
(deep work per owner is serial), not by an EXCLUDE constraint, so the
revision needs no ``btree_gist`` extension (architecture v5 open point 6).

Commit files, pull requests and manifests come in later revisions; their
storage counters are added with them.

New tables only: nothing existing is locked beyond the brief locks taken by
the foreign keys on ``developers``, ``repositories`` and ``sync_jobs``, under
a short ``lock_timeout``. A table that already exists is accepted only when
it is exactly what this revision creates (same columns, types, nullability,
primary key, named constraints and indexes), so re-running the revision on an
adopted database (stamp 0001, upgrade head) is harmless; anything else is
refused and, the revision being one transaction, nothing changes. The runtime
role gets its privileges from ``python -m scripts.db_roles grant``, which
derives the table list from the ORM metadata (the release workflow runs it
after ``alembic upgrade head``).

Irreversible, like 0001-0004: dropping these tables would discard ingested
evidence. Fix forward instead.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-09 10:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from alembic.util import CommandError
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "10s"

TABLES = (
    "repository_sync_state",
    "commits",
    "ingestion_coverage_intervals",
    "repository_storage_usage",
)


def _metadata() -> sa.MetaData:
    """A fresh MetaData (upgrade may run more than once in one process)."""
    meta = sa.MetaData()
    # Referenced tables, declared only so the foreign keys below compile.
    sa.Table("developers", meta, sa.Column("id", sa.Integer(), primary_key=True))
    sa.Table(
        "repositories",
        meta,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.Integer()),
    )
    sa.Table("sync_jobs", meta, sa.Column("id", sa.String(36), primary_key=True))
    return meta


_META: sa.MetaData | None = None

# table -> [(index name, columns, partial predicate or None)]
INDEXES: dict[str, list[tuple[str, list[str], str | None]]] = {
    "commits": [
        (
            "ix_commits_owner_developer_committed",
            ["owner_id", "developer_id", "committed_at"],
            None,
        ),
        ("ix_commits_repository_committed", ["repository_id", "committed_at"], None),
        (
            "ix_commits_detail_pending",
            ["owner_id", "repository_id", "committed_at"],
            "detail_status = 'pending'",
        ),
        (
            "ix_commits_files_pending",
            ["owner_id", "repository_id", "committed_at"],
            "files_status = 'pending'",
        ),
    ],
    "ingestion_coverage_intervals": [
        (
            "ix_ingestion_coverage_intervals_lookup",
            ["owner_id", "repository_id", "stream", "range_start"],
            None,
        ),
    ],
}


def _define(name: str, *items) -> sa.Table:
    assert _META is not None
    return sa.Table(name, _META, *items)


def _owner_column() -> sa.Column:
    return sa.Column(
        "owner_id",
        sa.Integer(),
        sa.ForeignKey("developers.id", ondelete="CASCADE"),
        nullable=False,
    )


def _repository_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["repository_id", "owner_id"],
        ["repositories.id", "repositories.owner_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_repository_owner",
    )


def _job_column(name: str) -> sa.Column:
    return sa.Column(
        name,
        sa.String(36),
        sa.ForeignKey("sync_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )


def _ts(name: str, *, nullable: bool = True, now: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=sa.text("now()") if now else None,
    )


def _repository_sync_state() -> sa.Table:
    return _define(
        "repository_sync_state",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        _owner_column(),
        sa.Column("repository_id", sa.Integer(), nullable=False),
        sa.Column("selection_status", sa.String(24), nullable=True),
        sa.Column("selection_rank", sa.Integer(), nullable=True),
        _ts("selected_since"),
        _job_column("selection_job_id"),
        sa.Column("commits_status", sa.String(16), nullable=False),
        sa.Column("commits_last_error", sa.Text(), nullable=True),
        _ts("cursor_committed_at"),
        sa.Column("cursor_head_sha", sa.String(40), nullable=True),
        _ts("cursor_pushed_at"),
        _ts("commits_resolved_from"),
        _ts("commits_resolved_to"),
        sa.Column("commits_backfill_done", sa.Boolean(), nullable=False),
        _job_column("run_job_id"),
        sa.Column("run_commits_used", sa.Integer(), nullable=False),
        sa.Column("last_pass_complete", sa.Boolean(), nullable=True),
        _job_column("last_pass_job_id"),
        _ts("last_pass_at"),
        _ts("created_at", nullable=False, now=True),
        _ts("updated_at", nullable=False, now=True),
        sa.UniqueConstraint(
            "owner_id", "repository_id", name="uq_repository_sync_state_repository"
        ),
        _repository_fk("repository_sync_state"),
        sa.CheckConstraint(
            "selection_status IS NULL OR selection_status IN "
            "('selected', 'excluded_limit', 'ineligible_window')",
            name="ck_repository_sync_state_selection_status",
        ),
        sa.CheckConstraint(
            "commits_status IN ('never', 'ok', 'not_found', 'forbidden', "
            "'empty', 'error')",
            name="ck_repository_sync_state_commits_status",
        ),
        sa.CheckConstraint(
            "run_commits_used >= 0", name="ck_repository_sync_state_run_budget"
        ),
    )


def _commits() -> sa.Table:
    return _define(
        "commits",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        _owner_column(),
        sa.Column("repository_id", sa.Integer(), nullable=False),
        sa.Column(
            "developer_id",
            sa.Integer(),
            sa.ForeignKey("developers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sha", sa.String(40), nullable=False),
        sa.Column("html_url", sa.String(512), nullable=True),
        sa.Column("author_github_id", sa.BigInteger(), nullable=True),
        sa.Column("author_login", sa.String(39), nullable=True),
        sa.Column("author_name", sa.String(255), nullable=True),
        sa.Column("committer_github_id", sa.BigInteger(), nullable=True),
        sa.Column("committer_login", sa.String(39), nullable=True),
        sa.Column("committer_name", sa.String(255), nullable=True),
        _ts("authored_at"),
        _ts("committed_at", nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("message_truncated", sa.Boolean(), nullable=False),
        sa.Column("parent_shas", postgresql.ARRAY(sa.String(40)), nullable=False),
        sa.Column("detail_status", sa.String(16), nullable=False),
        sa.Column("additions", sa.Integer(), nullable=True),
        sa.Column("deletions", sa.Integer(), nullable=True),
        _ts("detail_fetched_at"),
        sa.Column("unavailable_reason", sa.String(32), nullable=True),
        sa.Column("unavailable_attempts", sa.SmallInteger(), nullable=False),
        _ts("last_attempt_at"),
        sa.Column("files_status", sa.String(16), nullable=False),
        sa.Column("files_stored", sa.Integer(), nullable=False),
        sa.Column("files_expected", sa.Integer(), nullable=True),
        sa.Column("files_excluded_count", sa.Integer(), nullable=True),
        sa.Column("files_status_reason", sa.String(32), nullable=True),
        _job_column("files_status_job_id"),
        _ts("files_status_at"),
        _ts("first_seen_at", nullable=False, now=True),
        _ts("last_seen_at", nullable=False),
        _job_column("first_seen_job_id"),
        _job_column("last_seen_job_id"),
        sa.UniqueConstraint(
            "owner_id", "repository_id", "sha", name="uq_commits_repository_sha"
        ),
        sa.UniqueConstraint("id", "owner_id", name="uq_commits_id_owner"),
        _repository_fk("commits"),
        sa.CheckConstraint("sha ~ '^[0-9a-f]{40}$'", name="ck_commits_sha"),
        sa.CheckConstraint(
            "detail_status IN ('pending', 'fetched', 'unavailable')",
            name="ck_commits_detail_status",
        ),
        sa.CheckConstraint(
            "files_status IN ('pending', 'complete', 'not_applicable', "
            "'excluded', 'unavailable')",
            name="ck_commits_files_status",
        ),
        sa.CheckConstraint(
            "detail_status <> 'pending' OR files_status = 'pending'",
            name="ck_commits_pending_detail_files",
        ),
        sa.CheckConstraint(
            "detail_status <> 'unavailable' OR files_status = 'unavailable'",
            name="ck_commits_unavailable_detail_files",
        ),
        sa.CheckConstraint(
            "detail_status = 'fetched' OR (additions IS NULL AND deletions IS NULL)",
            name="ck_commits_stats_need_detail",
        ),
        sa.CheckConstraint(
            "files_status <> 'pending' OR files_stored = 0",
            name="ck_commits_pending_files_empty",
        ),
        sa.CheckConstraint(
            "files_status <> 'complete' OR files_expected IS NULL "
            "OR files_stored = files_expected",
            name="ck_commits_complete_files",
        ),
        sa.CheckConstraint(
            "files_status <> 'excluded' OR files_stored > 0",
            name="ck_commits_excluded_files",
        ),
        sa.CheckConstraint(
            "unavailable_attempts >= 0 AND files_stored >= 0",
            name="ck_commits_counts",
        ),
    )


def _coverage_intervals() -> sa.Table:
    return _define(
        "ingestion_coverage_intervals",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        _owner_column(),
        sa.Column("repository_id", sa.Integer(), nullable=False),
        sa.Column("stream", sa.String(16), nullable=False),
        _ts("range_start", nullable=False),
        _ts("range_end", nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("listed_count", sa.Integer(), nullable=True),
        sa.Column("ingested_count", sa.Integer(), nullable=False),
        sa.Column("excluded_count", sa.Integer(), nullable=True),
        sa.Column("reason", sa.String(32), nullable=True),
        _job_column("job_id"),
        _ts("recorded_at", nullable=False, now=True),
        _repository_fk("ingestion_coverage_intervals"),
        sa.CheckConstraint(
            "stream IN ('commits', 'pulls')", name="ck_coverage_intervals_stream"
        ),
        sa.CheckConstraint(
            "status IN ('ingested', 'excluded_by_cap', 'unavailable')",
            name="ck_coverage_intervals_status",
        ),
        sa.CheckConstraint(
            "range_start < range_end", name="ck_coverage_intervals_range"
        ),
        sa.CheckConstraint(
            "status <> 'unavailable' OR reason IS NOT NULL",
            name="ck_coverage_intervals_unavailable_reason",
        ),
        sa.CheckConstraint(
            "ingested_count >= 0 AND (listed_count IS NULL OR listed_count >= 0) "
            "AND (excluded_count IS NULL OR excluded_count >= 0)",
            name="ck_coverage_intervals_counts",
        ),
    )


def _storage_usage() -> sa.Table:
    return _define(
        "repository_storage_usage",
        sa.Column("repository_id", sa.Integer(), primary_key=True),
        sa.Column(
            "owner_id",
            sa.Integer(),
            sa.ForeignKey("developers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("commits_rows", sa.BigInteger(), nullable=False),
        sa.Column("coverage_interval_rows", sa.BigInteger(), nullable=False),
        sa.Column("text_bytes", sa.BigInteger(), nullable=False),
        _ts("first_ingested_at"),
        _ts("last_ingested_at"),
        _ts("updated_at", nullable=False, now=True),
        _repository_fk("repository_storage_usage"),
        sa.CheckConstraint(
            "commits_rows >= 0 AND coverage_interval_rows >= 0 AND text_bytes >= 0",
            name="ck_repository_storage_usage_counts",
        ),
    )


def _verify_existing(conn, table: sa.Table) -> None:
    """Refuse unless an existing table is exactly the one defined here."""
    insp = sa.inspect(conn)
    dialect = conn.dialect
    expected = {c.name: (c.type.compile(dialect), c.nullable) for c in table.columns}
    actual = {
        c["name"]: (c["type"].compile(dialect), c["nullable"])
        for c in insp.get_columns(table.name)
    }
    problems = []
    if actual != expected:
        problems.append(f"columns {actual} != {expected}")
    pk = insp.get_pk_constraint(table.name)["constrained_columns"]
    if pk != [c.name for c in table.primary_key.columns]:
        problems.append(f"primary key {pk}")
    named = {
        c.name
        for c in table.constraints
        if c.name and not isinstance(c, sa.PrimaryKeyConstraint)
    }
    present = (
        {u["name"] for u in insp.get_unique_constraints(table.name)}
        | {c["name"] for c in insp.get_check_constraints(table.name)}
        | {f["name"] for f in insp.get_foreign_keys(table.name)}
    )
    if missing := named - present:
        problems.append(f"missing constraints {sorted(missing)}")
    indexes = {i["name"] for i in insp.get_indexes(table.name)}
    if missing := {name for name, _, _ in INDEXES.get(table.name, [])} - indexes:
        problems.append(f"missing indexes {sorted(missing)}")
    if problems:
        raise CommandError(
            f"0005 refused: table {table.name} exists but differs from this "
            f"revision: {'; '.join(problems)}"
        )


def upgrade() -> None:
    if context.is_offline_mode():
        raise CommandError(
            "Revision 0005 inspects the live catalog before every change and "
            "cannot be rendered as offline SQL (--sql)."
        )
    conn = op.get_bind()
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    if (
        conn.execute(
            sa.text(
                "SELECT 1 FROM pg_constraint WHERE conname = 'uq_repositories_id_owner'"
            )
        ).scalar()
        is None
    ):
        raise CommandError("0005 refused: uq_repositories_id_owner (0004) is missing")
    global _META
    _META = _metadata()
    tables = [
        _repository_sync_state(),
        _commits(),
        _coverage_intervals(),
        _storage_usage(),
    ]
    assert [table.name for table in tables] == list(TABLES)
    existing = set(sa.inspect(conn).get_table_names())
    for table in tables:
        if table.name in existing:
            _verify_existing(conn, table)
            continue
        table.create(conn)
        for name, columns, where in INDEXES.get(table.name, []):
            op.create_index(
                name,
                table.name,
                columns,
                postgresql_where=sa.text(where) if where else None,
            )


def downgrade() -> None:
    raise CommandError(
        "Revision 0005 (deep commit tables) is irreversible: dropping the "
        "tables would discard ingested evidence. Fix forward with a new "
        "revision instead."
    )
