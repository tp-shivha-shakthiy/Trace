"""manifests (M1.5.4): repository_manifests and manifest_dependencies

Additive only (architecture audit §4.5, v2 §7, v5 §12):

* ``repository_manifests``: one row per (path, blob SHA) of a dependency or
  configuration manifest on the default branch - type, size, the head commit
  it was first seen at, parse status and parser version, and ``is_current``
  (exactly one current row per path: a partial unique index). A changed
  manifest is a new row; earlier ones stay as history. **No content.**
* ``manifest_dependencies``: what one manifest blob declares - ecosystem,
  normalised name, declared version text and scope (dependency type).
  Derived deterministically from the blob by the parser version.
* ``repository_sync_state``: the manifest stream's status, last error, the
  head SHA whose tree was fully processed, and why its coverage is partial.
* ``repository_storage_usage``: two row counters. ``sync_jobs``:
  ``manifests_ingested``.

Ownership: ``(repository_id, owner_id)`` references ``repositories`` on both
tables; dependencies also reference their manifest through ``(manifest_id,
owner_id, repository_id)``. All CASCADE.

NOT NULL columns added to existing tables carry server defaults (the
previous release keeps inserting). Catalog-checked, one transaction, short
``lock_timeout``; irreversible like 0001-0007.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-10 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from alembic.util import CommandError

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "10s"


def _job_fk() -> sa.ForeignKey:
    return sa.ForeignKey("sync_jobs.id", ondelete="SET NULL")


# table -> {column: (SQLAlchemy type, information_schema data_type,
#                    server default or None, catalog default or None)}
NEW_COLUMNS: dict[str, dict[str, tuple]] = {
    "repository_sync_state": {
        "manifests_status": (
            sa.String(16),
            "character varying",
            "'never'",
            "'never'::character varying",
        ),
        "manifests_last_error": (sa.Text(), "text", None, None),
        "manifests_head_sha": (sa.String(40), "character varying", None, None),
        "manifests_coverage_reason": (
            sa.String(32),
            "character varying",
            None,
            None,
        ),
    },
    "repository_storage_usage": {
        "manifests_rows": (sa.BigInteger(), "bigint", "0", "0"),
        "manifest_dependency_rows": (sa.BigInteger(), "bigint", "0", "0"),
    },
    "sync_jobs": {
        "manifests_ingested": (sa.Integer(), "integer", None, None),
    },
}

CHECKS = {
    ("repository_sync_state", "ck_repository_sync_state_manifests_status"): (
        "manifests_status IN ('never', 'ok', 'not_found', 'forbidden', "
        "'empty', 'error')"
    ),
    ("repository_storage_usage", "ck_repository_storage_usage_manifests"): (
        "manifests_rows >= 0 AND manifest_dependency_rows >= 0"
    ),
}

# The new tables, frozen here (never imported from the application).
metadata = sa.MetaData()
# Referenced tables, for foreign-key resolution only (never created here).
sa.Table("developers", metadata, sa.Column("id", sa.Integer(), primary_key=True))
sa.Table(
    "repositories",
    metadata,
    sa.Column("id", sa.Integer(), primary_key=True),
    sa.Column("owner_id", sa.Integer()),
)
sa.Table("sync_jobs", metadata, sa.Column("id", sa.String(36), primary_key=True))


def _owner_columns() -> list:
    return [
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "owner_id",
            sa.Integer(),
            sa.ForeignKey("developers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("repository_id", sa.Integer(), nullable=False),
    ]


def _repository_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["repository_id", "owner_id"],
        ["repositories.id", "repositories.owner_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_repository_owner",
    )


REPOSITORY_MANIFESTS = sa.Table(
    "repository_manifests",
    metadata,
    *_owner_columns(),
    sa.Column("path", sa.Text(), nullable=False),
    sa.Column("manifest_type", sa.String(32), nullable=False),
    sa.Column("blob_sha", sa.String(40), nullable=False),
    sa.Column("commit_sha", sa.String(40), nullable=False),
    sa.Column("size_bytes", sa.Integer(), nullable=False),
    sa.Column("parse_status", sa.String(16), nullable=False),
    sa.Column("parse_error", sa.String(64), nullable=True),
    sa.Column("parser_version", sa.String(16), nullable=False),
    sa.Column("is_current", sa.Boolean(), nullable=False),
    sa.Column("first_seen_job_id", sa.String(36), _job_fk(), nullable=True),
    sa.Column(
        "first_seen_at",
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    ),
    sa.Column("parsed_at", sa.DateTime(timezone=True), nullable=True),
    sa.UniqueConstraint(
        "owner_id",
        "repository_id",
        "path",
        "blob_sha",
        name="uq_repository_manifests_path_blob",
    ),
    sa.UniqueConstraint(
        "id",
        "owner_id",
        "repository_id",
        name="uq_repository_manifests_id_owner_repository",
    ),
    _repository_fk("repository_manifests"),
    sa.CheckConstraint(
        "parse_status IN ('parsed', 'presence_only', 'too_large', 'invalid', 'error')",
        name="ck_repository_manifests_parse_status",
    ),
    sa.CheckConstraint("size_bytes >= 0", name="ck_repository_manifests_size"),
    sa.Index(
        "uq_repository_manifests_current_path",
        "owner_id",
        "repository_id",
        "path",
        unique=True,
        postgresql_where=sa.text("is_current"),
    ),
)

MANIFEST_DEPENDENCIES = sa.Table(
    "manifest_dependencies",
    metadata,
    *_owner_columns(),
    sa.Column("manifest_id", sa.BigInteger(), nullable=False),
    sa.Column("ecosystem", sa.String(32), nullable=False),
    sa.Column("name", sa.Text(), nullable=False),
    sa.Column("version_spec", sa.Text(), nullable=True),
    sa.Column("scope", sa.String(64), nullable=False),
    sa.UniqueConstraint(
        "owner_id",
        "manifest_id",
        "ecosystem",
        "name",
        "scope",
        name="uq_manifest_dependencies_entry",
    ),
    sa.ForeignKeyConstraint(
        ["manifest_id", "owner_id", "repository_id"],
        [
            "repository_manifests.id",
            "repository_manifests.owner_id",
            "repository_manifests.repository_id",
        ],
        ondelete="CASCADE",
        name="fk_manifest_dependencies_manifest",
    ),
    _repository_fk("manifest_dependencies"),
    sa.Index("ix_manifest_dependencies_name", "owner_id", "ecosystem", "name"),
)

NEW_TABLES = (REPOSITORY_MANIFESTS, MANIFEST_DEPENDENCIES)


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
                fk = [_job_fk()] if name.endswith("_job_id") else []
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
                    f"0008 refused: {table}.{name} exists as {tuple(existing)}, "
                    f"expected {expected}"
                )


def _add_checks(conn) -> None:
    for (table, name), condition in CHECKS.items():
        existing = _constraint_def(conn, table, name)
        if existing is None:
            op.create_check_constraint(name, table, condition)
        elif not existing.startswith("CHECK"):
            raise CommandError(f"0008 refused: {name} is {existing}")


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
            f"0008 refused: table {table.name} exists but differs from this "
            f"revision: {'; '.join(problems)}"
        )


def upgrade() -> None:
    if context.is_offline_mode():
        raise CommandError(
            "Revision 0008 inspects the live catalog before every change and "
            "cannot be rendered as offline SQL (--sql)."
        )
    conn = op.get_bind()
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    if not _table_exists(conn, "pull_requests"):
        raise CommandError("0008 refused: pull_requests (revision 0007) is missing")
    _add_columns(conn)
    _add_checks(conn)
    for table in NEW_TABLES:
        if _table_exists(conn, table.name):
            _verify_table(conn, table)
        else:
            table.create(conn)


def downgrade() -> None:
    raise CommandError(
        "Revision 0008 (manifests) is irreversible: dropping it would discard "
        "ingested evidence. Fix forward with a new revision."
    )
