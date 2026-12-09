"""changed-file ingestion (M1.5.2): commit_files and the per-run file budget

Additive only (architecture v5 §7):

* ``commit_files``: one row per changed file of a commit - path, previous
  path, GitHub status, line counts, patch availability and a binary
  indicator. No patch and no file contents are ever stored. Its
  ``(commit_id, owner_id, repository_id)`` foreign key targets the new
  ``uq_commits_id_owner_repository`` on ``commits``, so a file row's owner and
  repository are always its commit's; ``(repository_id, owner_id)`` also
  references ``repositories`` like every M1.5 table. Both CASCADE: file rows
  are removed only with their commit or repository. Paths are unique per
  commit through a stored ``md5(path)`` (long paths stay indexable).
* ``repository_sync_state``: ``run_file_rows_used`` (the per-repository,
  per-run file-row budget counter) and ``file_budget_exhausted_at`` /
  ``file_budget_exhausted_job_id`` (the last run that ran out of it).
* ``repository_storage_usage.commit_files_rows``: retained file rows.
* ``sync_jobs.commit_files_stored``: file rows a deep job stored.

The two NOT NULL counters carry a server default of 0 (catalog-only in
PostgreSQL 11+), so the previous release keeps inserting rows into these
tables during the migrate-before-deploy window.

Every object is checked in the catalog first: created when missing, left
alone when it is already exactly ours, anything else refused. One
transaction, short ``lock_timeout``; irreversible like 0001-0005.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-09 10:20:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from alembic.util import CommandError

# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "10s"

# table -> {column: (SQLAlchemy type, information_schema data_type,
#                    server default or None, catalog default or None)}
NEW_COLUMNS: dict[str, dict[str, tuple]] = {
    "repository_sync_state": {
        "run_file_rows_used": (sa.Integer(), "integer", "0", "0"),
        "file_budget_exhausted_at": (
            sa.DateTime(timezone=True),
            "timestamp with time zone",
            None,
            None,
        ),
        "file_budget_exhausted_job_id": (
            sa.String(36),
            "character varying",
            None,
            None,
        ),
    },
    "repository_storage_usage": {
        "commit_files_rows": (sa.BigInteger(), "bigint", "0", "0"),
    },
    "sync_jobs": {
        "commit_files_stored": (sa.Integer(), "integer", None, None),
    },
}

CHECKS = {
    ("repository_sync_state", "ck_repository_sync_state_run_file_budget"): (
        "run_file_rows_used >= 0"
    ),
    ("repository_storage_usage", "ck_repository_storage_usage_commit_files"): (
        "commit_files_rows >= 0"
    ),
}

COMMIT_KEY = "uq_commits_id_owner_repository"
COMMIT_KEY_COLUMNS = ["id", "owner_id", "repository_id"]
FILES_INDEX = "ix_commit_files_repository"


def _column(conn, table: str, name: str):
    return conn.execute(
        sa.text(
            "SELECT data_type, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": name},
    ).one_or_none()


def _constraint(conn, table: str, name: str):
    """(contype, ordered columns, definition) of a constraint, or None."""
    return conn.execute(
        sa.text(
            "SELECT c.contype, "
            "(SELECT array_agg(a.attname ORDER BY k.ord) "
            " FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) "
            " JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum), "
            "pg_get_constraintdef(c.oid) "
            "FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE n.nspname = current_schema() AND t.relname = :t "
            "AND c.conname = :n"
        ),
        {"t": table, "n": name},
    ).one_or_none()


def _table_exists(conn, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": name},
        ).scalar()
    )


def _add_columns(conn) -> None:
    for table, columns in NEW_COLUMNS.items():
        for name, (type_, data_type, default, catalog_default) in columns.items():
            existing = _column(conn, table, name)
            if existing is None:
                fk = (
                    [sa.ForeignKey("sync_jobs.id", ondelete="SET NULL")]
                    if name.endswith("_job_id")
                    else []
                )
                op.add_column(
                    table,
                    sa.Column(
                        name,
                        type_,
                        *fk,
                        nullable=default is None,
                        server_default=sa.text(default) if default else None,
                    ),
                )
                continue
            expected = (data_type, "YES" if default is None else "NO", catalog_default)
            if tuple(existing) != expected:
                raise CommandError(
                    f"0006 refused: {table}.{name} exists as {tuple(existing)}, "
                    f"expected {expected}"
                )


def _add_checks(conn) -> None:
    for (table, name), condition in CHECKS.items():
        existing = _constraint(conn, table, name)
        if existing is None:
            op.create_check_constraint(name, table, condition)
        elif existing[0] != "c" or condition.split()[0] not in existing[2]:
            raise CommandError(f"0006 refused: {name} is {existing[2]}")


def _commit_key(conn) -> None:
    existing = _constraint(conn, "commits", COMMIT_KEY)
    if existing is None:
        op.create_unique_constraint(COMMIT_KEY, "commits", COMMIT_KEY_COLUMNS)
    elif existing[0] != "u" or list(existing[1]) != COMMIT_KEY_COLUMNS:
        raise CommandError(f"0006 refused: {COMMIT_KEY} is {existing[2]}")


def _commit_files_table(conn) -> None:
    if _table_exists(conn, "commit_files"):
        _verify_commit_files(conn)
        return
    op.create_table(
        "commit_files",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "owner_id",
            sa.Integer(),
            sa.ForeignKey("developers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("repository_id", sa.Integer(), nullable=False),
        sa.Column("commit_id", sa.BigInteger(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column(
            "path_md5",
            sa.String(32),
            sa.Computed("md5(path)", persisted=True),
            nullable=False,
        ),
        sa.Column("previous_path", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("additions", sa.Integer(), nullable=True),
        sa.Column("deletions", sa.Integer(), nullable=True),
        sa.Column("patch_available", sa.Boolean(), nullable=False),
        sa.Column("is_binary", sa.Boolean(), nullable=True),
        sa.Column(
            "first_seen_job_id",
            sa.String(36),
            sa.ForeignKey("sync_jobs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "owner_id", "commit_id", "path_md5", name="uq_commit_files_commit_path"
        ),
        sa.ForeignKeyConstraint(
            ["commit_id", "owner_id", "repository_id"],
            ["commits.id", "commits.owner_id", "commits.repository_id"],
            ondelete="CASCADE",
            name="fk_commit_files_commit",
        ),
        sa.ForeignKeyConstraint(
            ["repository_id", "owner_id"],
            ["repositories.id", "repositories.owner_id"],
            ondelete="CASCADE",
            name="fk_commit_files_repository_owner",
        ),
        sa.CheckConstraint(
            "(additions IS NULL OR additions >= 0) "
            "AND (deletions IS NULL OR deletions >= 0)",
            name="ck_commit_files_counts",
        ),
        sa.CheckConstraint(
            "is_binary IS NOT TRUE OR NOT patch_available",
            name="ck_commit_files_binary_patch",
        ),
        sa.CheckConstraint("path <> ''", name="ck_commit_files_path"),
    )
    op.create_index(FILES_INDEX, "commit_files", ["owner_id", "repository_id"])


EXPECTED_FILE_COLUMNS = {
    "id": ("bigint", "NO"),
    "owner_id": ("integer", "NO"),
    "repository_id": ("integer", "NO"),
    "commit_id": ("bigint", "NO"),
    "path": ("text", "NO"),
    "path_md5": ("character varying", "NO"),
    "previous_path": ("text", "YES"),
    "status": ("character varying", "NO"),
    "additions": ("integer", "YES"),
    "deletions": ("integer", "YES"),
    "patch_available": ("boolean", "NO"),
    "is_binary": ("boolean", "YES"),
    "first_seen_job_id": ("character varying", "YES"),
    "first_seen_at": ("timestamp with time zone", "NO"),
}

EXPECTED_FILE_CONSTRAINTS = {
    "uq_commit_files_commit_path",
    "fk_commit_files_commit",
    "fk_commit_files_repository_owner",
    "ck_commit_files_counts",
    "ck_commit_files_binary_patch",
    "ck_commit_files_path",
}


def _verify_commit_files(conn) -> None:
    """Refuse unless an existing commit_files is exactly this revision's."""
    rows = conn.execute(
        sa.text(
            "SELECT column_name, data_type, is_nullable "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'commit_files'"
        )
    ).all()
    actual = {name: (data_type, nullable) for name, data_type, nullable in rows}
    problems = []
    if actual != EXPECTED_FILE_COLUMNS:
        problems.append(f"columns {actual}")
    names = set(
        conn.execute(
            sa.text(
                "SELECT c.conname FROM pg_constraint c "
                "JOIN pg_class t ON t.oid = c.conrelid "
                "WHERE t.relname = 'commit_files' "
                "AND t.relnamespace = current_schema()::regnamespace"
            )
        ).scalars()
    )
    if missing := EXPECTED_FILE_CONSTRAINTS - names:
        problems.append(f"missing constraints {sorted(missing)}")
    index = conn.execute(
        sa.text(
            "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() "
            "AND indexname = :n"
        ),
        {"n": FILES_INDEX},
    ).scalar()
    if not index:
        problems.append(f"missing index {FILES_INDEX}")
    if problems:
        raise CommandError(
            "0006 refused: table commit_files exists but differs from this "
            f"revision: {'; '.join(problems)}"
        )


def upgrade() -> None:
    if context.is_offline_mode():
        raise CommandError(
            "Revision 0006 inspects the live catalog before every change and "
            "cannot be rendered as offline SQL (--sql)."
        )
    conn = op.get_bind()
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    if not _table_exists(conn, "commits"):
        raise CommandError("0006 refused: commits (revision 0005) is missing")
    _add_columns(conn)
    _add_checks(conn)
    _commit_key(conn)
    _commit_files_table(conn)


def downgrade() -> None:
    raise CommandError(
        "Revision 0006 (commit files) is irreversible: dropping it would "
        "discard ingested evidence. Fix forward with a new revision."
    )
