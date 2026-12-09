"""pull requests (M1.5.3): pull_requests, their head SHAs and reviews

Additive only (architecture v5 §5.6, §8, §10.2):

* ``pull_requests``: current metadata of each pull request of a selected
  repository (number, title, author, state, timestamps, base/head branch,
  head SHA). The description is stored only when the developer authored
  the pull request; a CHECK ties ``body`` to ``body_status`` and
  ``developer_authored``. ``reviews_status`` tracks review ingestion.
* ``pull_request_heads``: every head SHA a pull request was seen at, never
  overwritten (the snapshots future pull-request file rows will belong to).
* ``pull_request_reviews``: reviewer, state and submission time; no text.
* ``repository_sync_state``: the pull-request stream's status, cursor,
  last listing job and the per-run budget counter.
* ``repository_storage_usage``: three row counters.
* ``sync_jobs``: ``pulls_ingested`` and ``pull_reviews_stored``.

Ownership: ``(repository_id, owner_id)`` references ``repositories`` on
every table; heads and reviews also reference their pull request through
``(pull_request_id, owner_id, repository_id)``. All CASCADE: rows go only
with their pull request or repository.

NOT NULL columns added to existing tables carry server defaults, so the
previous release keeps inserting during migrate-before-deploy. Every object
is checked in the catalog first: created when missing, left alone when it
is exactly this revision's, anything else refused. One transaction, short
``lock_timeout``; irreversible like 0001-0006.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from alembic.util import CommandError

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "10s"


def _job_fk() -> sa.ForeignKey:
    return sa.ForeignKey("sync_jobs.id", ondelete="SET NULL")


# table -> {column: (SQLAlchemy type, information_schema data_type,
#                    server default or None, catalog default or None)}
NEW_COLUMNS: dict[str, dict[str, tuple]] = {
    "repository_sync_state": {
        "pulls_status": (
            sa.String(16),
            "character varying",
            "'never'",
            "'never'::character varying",
        ),
        "pulls_last_error": (sa.Text(), "text", None, None),
        "pulls_cursor_updated_at": (
            sa.DateTime(timezone=True),
            "timestamp with time zone",
            None,
            None,
        ),
        "pulls_listed_job_id": (sa.String(36), "character varying", None, None),
        "pulls_listing_complete": (sa.Boolean(), "boolean", None, None),
        "run_pulls_used": (sa.Integer(), "integer", "0", "0"),
    },
    "repository_storage_usage": {
        "pull_requests_rows": (sa.BigInteger(), "bigint", "0", "0"),
        "pull_request_heads_rows": (sa.BigInteger(), "bigint", "0", "0"),
        "pull_request_reviews_rows": (sa.BigInteger(), "bigint", "0", "0"),
    },
    "sync_jobs": {
        "pulls_ingested": (sa.Integer(), "integer", None, None),
        "pull_reviews_stored": (sa.Integer(), "integer", None, None),
    },
}

CHECKS = {
    ("repository_sync_state", "ck_repository_sync_state_pulls_status"): (
        "pulls_status IN ('never', 'ok', 'not_found', 'forbidden', 'error')"
    ),
    ("repository_sync_state", "ck_repository_sync_state_run_pulls_budget"): (
        "run_pulls_used >= 0"
    ),
    ("repository_storage_usage", "ck_repository_storage_usage_pulls"): (
        "pull_requests_rows >= 0 AND pull_request_heads_rows >= 0 "
        "AND pull_request_reviews_rows >= 0"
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


def _pull_request_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["pull_request_id", "owner_id", "repository_id"],
        ["pull_requests.id", "pull_requests.owner_id", "pull_requests.repository_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_pull_request",
    )


PULL_REQUESTS = sa.Table(
    "pull_requests",
    metadata,
    *_owner_columns(),
    sa.Column("github_id", sa.BigInteger(), nullable=False),
    sa.Column("number", sa.Integer(), nullable=False),
    sa.Column("title", sa.Text(), nullable=False),
    sa.Column("author_github_id", sa.BigInteger(), nullable=True),
    sa.Column("author_login", sa.String(39), nullable=True),
    sa.Column("developer_authored", sa.Boolean(), nullable=False),
    sa.Column("state", sa.String(16), nullable=False),
    sa.Column("gh_created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("gh_updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("merged_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("base_ref", sa.Text(), nullable=True),
    sa.Column("head_ref", sa.Text(), nullable=True),
    sa.Column("head_sha", sa.String(40), nullable=True),
    sa.Column("body", sa.Text(), nullable=True),
    sa.Column("body_status", sa.String(24), nullable=False),
    sa.Column("reviews_status", sa.String(16), nullable=False),
    sa.Column("reviews_status_reason", sa.String(32), nullable=True),
    sa.Column("reviews_fetched_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("first_seen_job_id", sa.String(36), _job_fk(), nullable=True),
    sa.Column("last_seen_job_id", sa.String(36), _job_fk(), nullable=True),
    sa.Column(
        "first_seen_at",
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    ),
    sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
    sa.UniqueConstraint(
        "owner_id", "repository_id", "number", name="uq_pull_requests_number"
    ),
    sa.UniqueConstraint(
        "id", "owner_id", "repository_id", name="uq_pull_requests_id_owner_repository"
    ),
    _repository_fk("pull_requests"),
    sa.CheckConstraint("number > 0", name="ck_pull_requests_number"),
    sa.CheckConstraint("state IN ('open', 'closed')", name="ck_pull_requests_state"),
    sa.CheckConstraint(
        "body_status IN ('stored', 'empty', 'truncated', 'not_stored_other_author')",
        name="ck_pull_requests_body_status",
    ),
    sa.CheckConstraint(
        "(body IS NOT NULL) = (body_status IN ('stored', 'truncated')) "
        "AND (developer_authored = (body_status <> 'not_stored_other_author'))",
        name="ck_pull_requests_body_owner",
    ),
    sa.CheckConstraint(
        "reviews_status IN ('pending', 'complete', 'unavailable')",
        name="ck_pull_requests_reviews_status",
    ),
    sa.Index(
        "ix_pull_requests_reviews_pending",
        "owner_id",
        "repository_id",
        "gh_updated_at",
        postgresql_where=sa.text("reviews_status = 'pending'"),
    ),
)

PULL_REQUEST_HEADS = sa.Table(
    "pull_request_heads",
    metadata,
    *_owner_columns(),
    sa.Column("pull_request_id", sa.BigInteger(), nullable=False),
    sa.Column("head_sha", sa.String(40), nullable=False),
    sa.Column("first_seen_job_id", sa.String(36), _job_fk(), nullable=True),
    sa.Column(
        "first_seen_at",
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    ),
    sa.UniqueConstraint(
        "owner_id", "pull_request_id", "head_sha", name="uq_pull_request_heads_sha"
    ),
    _pull_request_fk("pull_request_heads"),
    _repository_fk("pull_request_heads"),
)

PULL_REQUEST_REVIEWS = sa.Table(
    "pull_request_reviews",
    metadata,
    *_owner_columns(),
    sa.Column("pull_request_id", sa.BigInteger(), nullable=False),
    sa.Column("github_id", sa.BigInteger(), nullable=False),
    sa.Column("reviewer_github_id", sa.BigInteger(), nullable=True),
    sa.Column("reviewer_login", sa.String(39), nullable=True),
    sa.Column("state", sa.String(24), nullable=False),
    sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("first_seen_job_id", sa.String(36), _job_fk(), nullable=True),
    sa.Column(
        "first_seen_at",
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    ),
    sa.UniqueConstraint(
        "owner_id",
        "pull_request_id",
        "github_id",
        name="uq_pull_request_reviews_github_id",
    ),
    _pull_request_fk("pull_request_reviews"),
    _repository_fk("pull_request_reviews"),
)

NEW_TABLES = (PULL_REQUESTS, PULL_REQUEST_HEADS, PULL_REQUEST_REVIEWS)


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
                    f"0007 refused: {table}.{name} exists as {tuple(existing)}, "
                    f"expected {expected}"
                )


def _add_checks(conn) -> None:
    for (table, name), condition in CHECKS.items():
        existing = _constraint_def(conn, table, name)
        if existing is None:
            op.create_check_constraint(name, table, condition)
        elif not existing.startswith("CHECK"):
            raise CommandError(f"0007 refused: {name} is {existing}")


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
            f"0007 refused: table {table.name} exists but differs from this "
            f"revision: {'; '.join(problems)}"
        )


def upgrade() -> None:
    if context.is_offline_mode():
        raise CommandError(
            "Revision 0007 inspects the live catalog before every change and "
            "cannot be rendered as offline SQL (--sql)."
        )
    conn = op.get_bind()
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    if not _table_exists(conn, "commit_files"):
        raise CommandError("0007 refused: commit_files (revision 0006) is missing")
    _add_columns(conn)
    _add_checks(conn)
    for table in NEW_TABLES:
        if _table_exists(conn, table.name):
            _verify_table(conn, table)
        else:
            table.create(conn)


def downgrade() -> None:
    raise CommandError(
        "Revision 0007 (pull requests) is irreversible: dropping it would "
        "discard ingested evidence. Fix forward with a new revision."
    )
