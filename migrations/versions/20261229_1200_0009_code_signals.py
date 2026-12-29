"""code signals (M2.10): commit_file_signals and their sync state

Additive only:

* ``commit_file_signals``: at most one row per changed file - what the code
  signal scanner (``app/services/deep/code_signals.py``) found in the lines
  the commit added: a status and codes from a fixed list. **No patch text and
  no source.** ``blob_sha`` is GitHub's hash of the file at that commit;
  ``head_state`` compares it with the default branch (NULL = not compared).
* ``repository_sync_state``: the head that comparison was made against and
  when it was last confirmed (NULL = not known to hold).
* ``sync_jobs``: scanning time charged to a deep job, and why it stopped.
* ``repository_storage_usage.code_signals_rows``: retained rows.
* ``commit_files``: a unique key on ``(id, owner_id, repository_id)``, so that
  a signal row's owner and repository are always its file's. Building it scans
  ``commit_files`` under an ACCESS EXCLUSIVE lock: ``lock_timeout`` bounds the
  wait for the lock, not the build.

Nothing writes any of this while ``CODE_SIGNALS_ENABLED`` is false. The one
NOT NULL column has a server default, so the previous release keeps
inserting. Catalog-checked, one transaction; irreversible like 0001-0008.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-29 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from alembic.util import CommandError
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "10s"

# table -> {column: (SQLAlchemy type, information_schema data_type,
#                    server default or None, catalog default or None)}
NEW_COLUMNS: dict[str, dict[str, tuple]] = {
    "repository_sync_state": {
        "signals_head_sha": (sa.String(40), "character varying", None, None),
        "signals_checked_at": (
            sa.DateTime(timezone=True),
            "timestamp with time zone",
            None,
            None,
        ),
    },
    "sync_jobs": {
        "signals_charged_ms": (sa.Integer(), "integer", None, None),
        "signals_stopped_reason": (sa.String(16), "character varying", None, None),
    },
    "repository_storage_usage": {
        "code_signals_rows": (sa.BigInteger(), "bigint", "0", "0"),
    },
}

CHECKS = {
    ("repository_sync_state", "ck_repository_sync_state_signals_checked"): (
        "signals_checked_at IS NULL OR signals_head_sha IS NOT NULL"
    ),
    ("sync_jobs", "ck_sync_jobs_signals_charged"): "signals_charged_ms >= 0",
    ("repository_storage_usage", "ck_repository_storage_usage_code_signals"): (
        "code_signals_rows >= 0"
    ),
}

FILE_KEY = "uq_commit_files_id_owner_repository"
FILE_KEY_COLUMNS = ["id", "owner_id", "repository_id"]

# The new table, frozen here (never imported from the application).
metadata = sa.MetaData()
# Referenced tables, for foreign-key resolution only (never created here).
sa.Table("developers", metadata, sa.Column("id", sa.Integer(), primary_key=True))
sa.Table(
    "commit_files",
    metadata,
    sa.Column("id", sa.BigInteger(), primary_key=True),
    sa.Column("owner_id", sa.Integer()),
    sa.Column("repository_id", sa.Integer()),
)

COMMIT_FILE_SIGNALS = sa.Table(
    "commit_file_signals",
    metadata,
    sa.Column("commit_file_id", sa.BigInteger(), primary_key=True, autoincrement=False),
    sa.Column(
        "owner_id",
        sa.Integer(),
        sa.ForeignKey("developers.id", ondelete="CASCADE"),
        nullable=False,
    ),
    sa.Column("repository_id", sa.Integer(), nullable=False),
    sa.Column("extractor_version", sa.SmallInteger(), nullable=False),
    sa.Column("status", sa.String(16), nullable=False),
    sa.Column("codes", postgresql.ARRAY(sa.String(64)), nullable=False),
    sa.Column("blob_sha", sa.String(40), nullable=True),
    sa.Column("head_state", sa.String(16), nullable=True),
    sa.ForeignKeyConstraint(
        ["commit_file_id", "owner_id", "repository_id"],
        ["commit_files.id", "commit_files.owner_id", "commit_files.repository_id"],
        ondelete="CASCADE",
        name="fk_commit_file_signals_file",
    ),
    sa.Index("ix_commit_file_signals_repository", "owner_id", "repository_id"),
    sa.CheckConstraint(
        "status IN ('extracted', 'no_patch', 'incomplete_patch', 'oversized', "
        "'budget_skipped', 'failed')",
        name="ck_commit_file_signals_status",
    ),
    sa.CheckConstraint(
        "status = 'extracted' OR cardinality(codes) = 0",
        name="ck_commit_file_signals_codes",
    ),
    sa.CheckConstraint(
        "head_state IS NULL OR head_state IN "
        "('same', 'changed', 'moved', 'not_present')",
        name="ck_commit_file_signals_head_state",
    ),
)

NEW_TABLES = (COMMIT_FILE_SIGNALS,)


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


def _constraint_def(conn, table: str, name: str) -> str | None:
    return conn.execute(
        sa.text(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid "
            "WHERE t.relnamespace = current_schema()::regnamespace "
            "AND t.relname = :t AND c.conname = :n"
        ),
        {"t": table, "n": name},
    ).scalar()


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
                op.add_column(
                    table,
                    sa.Column(
                        name,
                        type_,
                        nullable=default is None,
                        server_default=sa.text(default) if default else None,
                    ),
                )
                continue
            expected = (data_type, "YES" if default is None else "NO", catalog_default)
            if tuple(existing) != expected:
                raise CommandError(
                    f"0009 refused: {table}.{name} exists as {tuple(existing)}, "
                    f"expected {expected}"
                )


def _add_checks(conn) -> None:
    for (table, name), condition in CHECKS.items():
        existing = _constraint_def(conn, table, name)
        if existing is None:
            op.create_check_constraint(name, table, condition)
        elif not existing.startswith("CHECK"):
            raise CommandError(f"0009 refused: {name} is {existing}")


def _verify_table(conn, table: sa.Table) -> None:
    """Refuse unless an existing table is exactly this revision's."""
    rows = conn.execute(
        sa.text(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :t"
        ),
        {"t": table.name},
    ).all()
    actual = {name: nullable == "YES" for name, nullable in rows}
    expected = {c.name: bool(c.nullable) for c in table.columns}
    problems = []
    if actual != expected:
        problems.append(f"columns {actual}")
    names = set(
        conn.execute(
            sa.text(
                "SELECT c.conname FROM pg_constraint c "
                "JOIN pg_class t ON t.oid = c.conrelid "
                "WHERE t.relnamespace = current_schema()::regnamespace "
                "AND t.relname = :t"
            ),
            {"t": table.name},
        ).scalars()
    )
    wanted = {c.name for c in table.constraints if c.name}
    if missing := wanted - names:
        problems.append(f"missing constraints {sorted(missing)}")
    indexes = set(
        conn.execute(
            sa.text(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname = current_schema() AND tablename = :t"
            ),
            {"t": table.name},
        ).scalars()
    )
    if missing := {i.name for i in table.indexes} - indexes:
        problems.append(f"missing indexes {sorted(missing)}")
    if problems:
        raise CommandError(
            f"0009 refused: table {table.name} exists but differs from this "
            f"revision: {'; '.join(problems)}"
        )


def _add_file_key(conn) -> None:
    existing = _constraint_def(conn, "commit_files", FILE_KEY)
    if existing is None:
        op.create_unique_constraint(FILE_KEY, "commit_files", FILE_KEY_COLUMNS)
    elif existing != f"UNIQUE ({', '.join(FILE_KEY_COLUMNS)})":
        raise CommandError(f"0009 refused: {FILE_KEY} is {existing}")


def upgrade() -> None:
    if context.is_offline_mode():
        raise CommandError(
            "Revision 0009 inspects the live catalog before every change and "
            "cannot be rendered as offline SQL (--sql)."
        )
    conn = op.get_bind()
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    if not _table_exists(conn, "repository_manifests"):
        raise CommandError(
            "0009 refused: repository_manifests (revision 0008) is missing"
        )
    _add_columns(conn)
    _add_checks(conn)
    _add_file_key(conn)
    for table in NEW_TABLES:
        if _table_exists(conn, table.name):
            _verify_table(conn, table)
        else:
            table.create(conn)


def downgrade() -> None:
    raise CommandError(
        "Revision 0009 (code signals) is irreversible: dropping it would discard "
        "ingested evidence. Fix forward with a new revision."
    )
