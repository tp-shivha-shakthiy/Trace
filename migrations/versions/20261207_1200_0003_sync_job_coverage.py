"""persist exact sync coverage on sync_jobs

Adds ``sync_jobs.repositories_truncated`` and ``sync_jobs.events_truncated``:
whether a succeeded sync stopped at its repository / event page limit while
GitHub may have held more. The worker records the exact result of the
pagination; the API no longer re-derives it from stored counts and the
limits configured at read time (which duplicates on a full last page and
later configuration changes made wrong). See
docs/m1_sync_coverage_migration.md.

Both columns are nullable with no default: ``NULL`` means unknown. Existing
rows are not backfilled, because their coverage was never recorded. Adding
a nullable column without a default changes only the catalog in PostgreSQL
11+ (no table rewrite or scan). It still takes a brief ACCESS EXCLUSIVE
lock, so a short ``lock_timeout`` makes the migration fail rather than queue
behind long transactions while blocking other sessions.

The runtime role's table-level privileges cover new columns; no grant change
is needed.

Each column is checked in the catalog first: added when missing, left alone
when it is already exactly a nullable boolean without a default (so re-running
on an adopted database is harmless), and anything else is refused, which,
because the migration is one transaction, changes nothing.

Irreversible, like 0001 and 0002: dropping the columns would discard
recorded coverage. Fix forward instead.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-07 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from alembic.util import CommandError

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "10s"

COLUMNS = ("repositories_truncated", "events_truncated")


def _existing_column(conn, name: str):
    return conn.execute(
        sa.text(
            "SELECT data_type, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'sync_jobs' AND column_name = :name"
        ),
        {"name": name},
    ).one_or_none()


def upgrade() -> None:
    if context.is_offline_mode():
        raise CommandError(
            "Revision 0003 inspects the live catalog before every change and "
            "cannot be rendered as offline SQL (--sql)."
        )
    conn = op.get_bind()
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    for name in COLUMNS:
        existing = _existing_column(conn, name)
        if existing is None:
            op.add_column("sync_jobs", sa.Column(name, sa.Boolean(), nullable=True))
            continue
        # Re-running on an adopted database (stamp 0001, upgrade head) finds
        # the column already there: accept it only if it is exactly ours.
        if tuple(existing) != ("boolean", "YES", None):
            raise CommandError(
                f"0003 refused: sync_jobs.{name} exists but is not a nullable "
                f"boolean without a default ({tuple(existing)})"
            )


def downgrade() -> None:
    raise CommandError(
        "Revision 0003 (sync job coverage) is irreversible: dropping the "
        "columns would discard recorded sync coverage. Fix forward with a new "
        "revision instead."
    )
