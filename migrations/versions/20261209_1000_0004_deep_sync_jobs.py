"""deep (M1.5) sync jobs: job kind, pause/resume, repository identity keys

Expand-only preparation for M1.5 deep commit ingestion (architecture v5,
revision 0004):

* ``repositories``: ``UNIQUE (id, owner_id)`` (``uq_repositories_id_owner``),
  the target of the composite ``(repository_id, owner_id)`` foreign keys of
  the 0005 tables. It is redundant with the primary key for uniqueness; it
  exists so the foreign keys can carry ``owner_id``. Building it scans the
  table once (small in M1).
* ``repositories.name_superseded_at`` and the partial unique index
  ``uq_repositories_owner_current_full_name`` ``(owner_id, full_name) WHERE
  name_superseded_at IS NULL``, replacing the constraint
  ``uq_repositories_owner_full_name``. A repository is identified by
  ``(owner_id, github_id)``; when GitHub gives a stored row's name to another
  repository (rename, delete and recreate) the row is marked superseded and
  kept, instead of being deleted with - through the 0005 foreign keys - its
  commits and coverage. For rows the M1 release writes the column is NULL,
  so its uniqueness is unchanged.
* ``sync_jobs``: ``kind`` (``profile`` | ``deep``), the pause/resume columns
  (``not_before``, ``paused_reason``, ``budget_postponements`` and the
  rate-limit snapshot), deep selection and progress counters, and
  ``deep_incomplete``.
* ``uq_sync_jobs_one_active_deep_per_owner``: a partial unique index allowing
  one queued or running deep job per owner, so two processes (for example
  the old and new instance during a deploy) never drive one token at once.

``kind`` and ``budget_postponements`` are NOT NULL with a constant server
default (``'profile'`` / ``0``; catalog-only in PostgreSQL 11+). The defaults
stay: CI migrates before the new release is deployed, and the running M1
release inserts ``sync_jobs`` rows without these columns (expand/contract).
Every other new column is nullable without a default: ``NULL`` means unknown.

Repositories whose ``owner_id`` is NULL (legacy rows) cannot be referenced
by the composite keys; deep sync skips them. Their number is logged here.
Making ``repositories.owner_id`` NOT NULL is a later, separate revision.

The runtime role's table-level privileges cover new columns; no grant
change is needed.

Every object is checked in the catalog first: created when missing, left
alone when it is already exactly ours (re-running on an adopted database is
harmless), and anything else is refused. The revision is one transaction, so
a refusal changes nothing. A short ``lock_timeout`` makes it fail rather
than queue behind long transactions.

Irreversible, like 0001-0003: fix forward instead.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-09 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from alembic.util import CommandError

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "10s"

ACTIVE_DEEP_INDEX = "uq_sync_jobs_one_active_deep_per_owner"
ACTIVE_DEEP_WHERE = "kind = 'deep' AND status IN ('queued', 'running')"

# name -> (SQLAlchemy type, information_schema data_type, max length,
#          server default for NOT NULL columns or None if nullable)
SYNC_JOB_COLUMNS: dict[str, tuple] = {
    "kind": (sa.String(16), "character varying", 16, "'profile'"),
    "not_before": (sa.DateTime(timezone=True), "timestamp with time zone", None, None),
    "paused_reason": (sa.String(32), "character varying", 32, None),
    "budget_postponements": (sa.Integer(), "integer", None, "0"),
    "rate_limit_limit": (sa.Integer(), "integer", None, None),
    "rate_limit_remaining": (sa.Integer(), "integer", None, None),
    "rate_limit_reset_at": (
        sa.DateTime(timezone=True),
        "timestamp with time zone",
        None,
        None,
    ),
    "inventory_complete": (sa.Boolean(), "boolean", None, None),
    "repos_eligible": (sa.Integer(), "integer", None, None),
    "repos_selected": (sa.Integer(), "integer", None, None),
    "repos_excluded": (sa.Integer(), "integer", None, None),
    "repos_truncated": (sa.Boolean(), "boolean", None, None),
    "commits_discovered": (sa.Integer(), "integer", None, None),
    "commit_details_fetched": (sa.Integer(), "integer", None, None),
    "commit_details_unavailable": (sa.Integer(), "integer", None, None),
    "deep_incomplete": (sa.Boolean(), "boolean", None, None),
}


def _column(conn, table: str, name: str):
    return conn.execute(
        sa.text(
            "SELECT data_type, character_maximum_length, is_nullable, "
            "column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": name},
    ).one_or_none()


def _constraint_columns(conn, table: str, name: str, contype: str):
    """Ordered column names of a constraint, or None when it is missing."""
    row = conn.execute(
        sa.text(
            "SELECT array_agg(a.attname ORDER BY k.ord) "
            "FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) "
            "JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum "
            "WHERE n.nspname = current_schema() AND t.relname = :t "
            "AND c.conname = :n AND c.contype = :ct"
        ),
        {"t": table, "n": name, "ct": contype},
    ).scalar()
    return list(row) if row is not None else None


def _check_definition(conn, table: str, name: str) -> str | None:
    return conn.execute(
        sa.text(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE n.nspname = current_schema() AND t.relname = :t "
            "AND c.conname = :n AND c.contype = 'c'"
        ),
        {"t": table, "n": name},
    ).scalar()


def _index_definition(conn, name: str) -> str | None:
    return conn.execute(
        sa.text(
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = current_schema() AND indexname = :n"
        ),
        {"n": name},
    ).scalar()


# information_schema.columns.column_default as PostgreSQL reports it.
CATALOG_DEFAULTS = {"'profile'": "'profile'::character varying", "0": "0"}

CURRENT_NAME_INDEX = "uq_repositories_owner_current_full_name"
CURRENT_NAME_WHERE = "name_superseded_at IS NULL"
LEGACY_NAME_KEY = "uq_repositories_owner_full_name"


def _add_sync_job_columns(conn) -> None:
    for name, (type_, data_type, length, default) in SYNC_JOB_COLUMNS.items():
        existing = _column(conn, "sync_jobs", name)
        nullable = default is None
        if existing is None:
            if nullable:
                op.add_column("sync_jobs", sa.Column(name, type_, nullable=True))
            else:
                op.add_column(
                    "sync_jobs",
                    sa.Column(
                        name,
                        type_,
                        nullable=False,
                        server_default=sa.text(default),
                    ),
                )
            continue
        expected = (
            data_type,
            length,
            "YES" if nullable else "NO",
            None if nullable else CATALOG_DEFAULTS[default],
        )
        if tuple(existing) != expected:
            raise CommandError(
                f"0004 refused: sync_jobs.{name} exists as {tuple(existing)}, "
                f"expected {expected}"
            )


def _repository_name_identity(conn) -> None:
    """Names unique among current rows only; superseded rows are kept."""
    existing = _column(conn, "repositories", "name_superseded_at")
    if existing is None:
        op.add_column(
            "repositories",
            sa.Column("name_superseded_at", sa.DateTime(timezone=True), nullable=True),
        )
    elif tuple(existing) != ("timestamp with time zone", None, "YES", None):
        raise CommandError(
            f"0004 refused: repositories.name_superseded_at exists as {tuple(existing)}"
        )

    index = _index_definition(conn, CURRENT_NAME_INDEX)
    if index is None:
        op.create_index(
            CURRENT_NAME_INDEX,
            "repositories",
            ["owner_id", "full_name"],
            unique=True,
            postgresql_where=sa.text(CURRENT_NAME_WHERE),
        )
    elif (
        "UNIQUE" not in index
        or "(owner_id, full_name)" not in index
        or "name_superseded_at IS NULL" not in index
    ):
        raise CommandError(f"0004 refused: {CURRENT_NAME_INDEX} is {index}")

    # The full-table key is dropped only once its replacement exists (one
    # transaction either way). It is a constraint after 0001/0002; a bare
    # unique index of that name (pre-Alembic initializer) is dropped too.
    columns = _constraint_columns(conn, "repositories", LEGACY_NAME_KEY, "u")
    if columns is not None:
        if columns != ["owner_id", "full_name"]:
            raise CommandError(f"0004 refused: {LEGACY_NAME_KEY} is on {columns}")
        op.drop_constraint(LEGACY_NAME_KEY, "repositories", type_="unique")
        return
    legacy_index = _index_definition(conn, LEGACY_NAME_KEY)
    if legacy_index is not None:
        if "(owner_id, full_name)" not in legacy_index or " WHERE " in legacy_index:
            raise CommandError(f"0004 refused: {LEGACY_NAME_KEY} is {legacy_index}")
        op.drop_index(LEGACY_NAME_KEY, table_name="repositories")


def upgrade() -> None:
    if context.is_offline_mode():
        raise CommandError(
            "Revision 0004 inspects the live catalog before every change and "
            "cannot be rendered as offline SQL (--sql)."
        )
    conn = op.get_bind()
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")

    # repositories: UNIQUE (id, owner_id)
    columns = _constraint_columns(conn, "repositories", "uq_repositories_id_owner", "u")
    if columns is None:
        op.create_unique_constraint(
            "uq_repositories_id_owner", "repositories", ["id", "owner_id"]
        )
    elif columns != ["id", "owner_id"]:
        raise CommandError(
            f"0004 refused: uq_repositories_id_owner exists on {columns}"
        )
    legacy = conn.execute(
        sa.text("SELECT count(*) FROM repositories WHERE owner_id IS NULL")
    ).scalar_one()
    if legacy:
        context.config.print_stdout(
            f"0004: {legacy} repositories have no owner_id; deep sync skips them."
        )

    _repository_name_identity(conn)

    # sync_jobs: deep job columns
    _add_sync_job_columns(conn)

    check = _check_definition(conn, "sync_jobs", "ck_sync_jobs_kind")
    if check is None:
        op.create_check_constraint(
            "ck_sync_jobs_kind", "sync_jobs", "kind IN ('profile', 'deep')"
        )
    elif "profile" not in check or "deep" not in check:
        raise CommandError(f"0004 refused: ck_sync_jobs_kind is {check}")

    index = _index_definition(conn, ACTIVE_DEEP_INDEX)
    if index is None:
        op.create_index(
            ACTIVE_DEEP_INDEX,
            "sync_jobs",
            ["owner_id"],
            unique=True,
            postgresql_where=sa.text(ACTIVE_DEEP_WHERE),
        )
    elif "UNIQUE" not in index or "(owner_id)" not in index or "deep" not in index:
        raise CommandError(f"0004 refused: {ACTIVE_DEEP_INDEX} is {index}")


def downgrade() -> None:
    raise CommandError(
        "Revision 0004 (deep sync jobs) is irreversible: dropping the columns "
        "would discard recorded job state. Fix forward with a new revision."
    )
