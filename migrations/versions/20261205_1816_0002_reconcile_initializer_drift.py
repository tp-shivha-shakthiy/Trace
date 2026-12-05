"""reconcile initializer drift

Brings databases built by ``app/schema.py`` in line with the ORM and the
``0001`` baseline, without rebuilding indexes or touching rows:

1. ``github_events.uq_github_event_identity`` - the initializer leaves it as
   a standalone unique index. An exactly compatible index is attached as a
   UNIQUE constraint with ``ADD CONSTRAINT ... UNIQUE USING INDEX``: a catalog
   change only, with no table scan, no index build and no moment without
   uniqueness enforcement.
2. ``fetched_developers.uq_fetched_developers_owner_target`` - application
   code relies on it through ``ON CONFLICT ON CONSTRAINT``. It is verified,
   and attached the same way if it exists only as a compatible index.
3. Duplicate ``owner_id`` foreign keys on ``repositories``, ``github_events``
   and ``sync_jobs`` - the initializer adds ``fk_<table>_owner_id`` next to
   PostgreSQL's generated ``<table>_owner_id_fkey``. The ``fk_*`` copy is
   dropped only when both are verified to be identical to the ORM's
   definition.

Every step reads the PostgreSQL catalog first and is a no-op when the
database is already correct (e.g. built by ``0001``), so re-running is
harmless. Anything unexpected - a missing or incompatible index, a
non-equivalent or unknown foreign key - raises ``ReconciliationError`` and,
because the whole migration runs in one transaction, changes nothing.

A short ``lock_timeout`` makes the migration fail instead of queueing behind
long-running transactions while holding a lock other sessions wait on.

Irreversible: a constraint attached to an index cannot be detached without
dropping the index, and re-creating duplicate foreign keys has no value.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-05 18:16:22.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from alembic.util import CommandError

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "10s"

UNIQUE_KEYS = (
    (
        "github_events",
        "uq_github_event_identity",
        ["owner_id", "developer_id", "provider", "github_event_id"],
    ),
    (
        "fetched_developers",
        "uq_fetched_developers_owner_target",
        ["owner_id", "developer_id"],
    ),
)

OWNER_FK_TABLES = ("repositories", "github_events", "sync_jobs")

# What the ORM declares for every owner_id foreign key.
EXPECTED_OWNER_FK = {
    "columns": ["owner_id"],
    "ref_table": "developers",
    "ref_columns": ["id"],
    "on_delete": "c",  # CASCADE
    "on_update": "a",  # NO ACTION
    "match": "s",  # MATCH SIMPLE
    "deferrable": False,
    "deferred": False,
    "validated": True,
}


class ReconciliationError(RuntimeError):
    """The database is not in a shape this migration can safely reconcile."""

    def __init__(self, message: str) -> None:
        super().__init__(f"0002 reconciliation refused: {message}")


def _quote(name: str) -> str:
    return op.get_bind().dialect.identifier_preparer.quote(name)


def _unique_constraint(conn, table: str, name: str):
    return (
        conn.execute(
            sa.text(
                """
                SELECT c.contype,
                       ARRAY(SELECT a.attname
                             FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
                             JOIN pg_attribute a
                               ON a.attrelid = c.conrelid AND a.attnum = k.attnum
                             ORDER BY k.ord)::text[] AS columns,
                       c.condeferrable, c.condeferred,
                       pg_get_constraintdef(c.oid) AS definition
                FROM pg_constraint c
                JOIN pg_class t ON t.oid = c.conrelid
                WHERE c.conname = :name
                  AND t.relname = :table
                  AND t.relnamespace = current_schema()::regnamespace
                """
            ),
            {"name": name, "table": table},
        )
        .mappings()
        .one_or_none()
    )


def _index(conn, table: str, name: str):
    nulls_not_distinct = (
        "ix.indnullsnotdistinct"
        if conn.dialect.server_version_info >= (15,)
        else "false"
    )
    return (
        conn.execute(
            sa.text(
                f"""
                SELECT ix.indisunique, ix.indisvalid, ix.indisready, ix.indislive,
                       ix.indpred IS NULL AS no_predicate,
                       ix.indexprs IS NULL AS no_expressions,
                       ix.indnatts = ix.indnkeyatts AS no_include,
                       {nulls_not_distinct} AS nulls_not_distinct,
                       am.amname,
                       ARRAY(SELECT a.attname
                             FROM unnest(ix.indkey::int2[])
                                  WITH ORDINALITY AS k(attnum, ord)
                             JOIN pg_attribute a
                               ON a.attrelid = ix.indrelid AND a.attnum = k.attnum
                             ORDER BY k.ord)::text[] AS columns,
                       (SELECT bool_and(o = 0)
                        FROM unnest(ix.indoption::int2[]) AS o) AS default_order,
                       (SELECT bool_and(oc.opcdefault)
                        FROM unnest(ix.indclass::oid[]) AS k(opc)
                        JOIN pg_opclass oc ON oc.oid = k.opc) AS default_opclass,
                       (SELECT bool_and(k.coll = 0 OR k.coll = a.attcollation)
                        FROM unnest(ix.indkey::int2[], ix.indcollation::oid[])
                             AS k(attnum, coll)
                        JOIN pg_attribute a
                          ON a.attrelid = ix.indrelid AND a.attnum = k.attnum
                       ) AS default_collation,
                       EXISTS (SELECT 1 FROM pg_constraint c
                               WHERE c.conindid = ix.indexrelid) AS owned
                FROM pg_class i
                JOIN pg_index ix ON ix.indexrelid = i.oid
                JOIN pg_class t ON t.oid = ix.indrelid
                JOIN pg_am am ON am.oid = i.relam
                WHERE i.relname = :name
                  AND t.relname = :table
                  AND i.relnamespace = current_schema()::regnamespace
                """
            ),
            {"name": name, "table": table},
        )
        .mappings()
        .one_or_none()
    )


def _ensure_unique_constraint(conn, table: str, name: str, columns: list[str]):
    constraint = _unique_constraint(conn, table, name)
    if constraint is not None:
        if constraint["contype"] != "u":
            raise ReconciliationError(
                f"{table}.{name} exists but is not a UNIQUE constraint "
                f"({constraint['definition']})."
            )
        if list(constraint["columns"]) != columns or constraint["condeferrable"]:
            raise ReconciliationError(
                f"{table}.{name} is {constraint['definition']}"
                f"{' DEFERRABLE' if constraint['condeferrable'] else ''}; "
                f"expected UNIQUE ({', '.join(columns)})."
            )
        index = _index(conn, table, name)
        if index is not None and (
            not index["no_include"] or index["nulls_not_distinct"]
        ):
            raise ReconciliationError(
                f"{table}.{name} is {constraint['definition']}; expected plain "
                f"UNIQUE ({', '.join(columns)}) without INCLUDE or "
                "NULLS NOT DISTINCT."
            )
        return  # already correct

    index = _index(conn, table, name)
    if index is None:
        raise ReconciliationError(
            f"{table}.{name} exists neither as a UNIQUE constraint nor as a "
            "unique index. Refusing to build a new index on a populated table "
            "inside this migration; create it deliberately first."
        )

    problems = []
    if list(index["columns"]) != columns:
        problems.append(
            f"columns ({', '.join(index['columns'])}) != ({', '.join(columns)})"
        )
    checks = (
        ("indisunique", "not unique"),
        ("indisvalid", "not valid (failed or in-progress build)"),
        ("indisready", "not ready"),
        ("indislive", "not live"),
        ("no_predicate", "partial"),
        ("no_expressions", "has expression columns"),
        ("no_include", "has INCLUDE columns"),
        ("default_order", "non-default sort order"),
        ("default_opclass", "non-default operator class"),
        ("default_collation", "non-default collation"),
    )
    problems += [message for key, message in checks if not index[key]]
    if index["amname"] != "btree":
        problems.append(f"access method {index['amname']}, not btree")
    if index["nulls_not_distinct"]:
        problems.append("NULLS NOT DISTINCT")
    if index["owned"]:
        problems.append("already owned by another constraint")
    if problems:
        raise ReconciliationError(
            f"index {table}.{name} cannot be attached as a UNIQUE constraint: "
            + "; ".join(problems)
            + "."
        )

    op.execute(
        f"ALTER TABLE {_quote(table)} ADD CONSTRAINT {_quote(name)} "
        f"UNIQUE USING INDEX {_quote(name)}"
    )


def _owner_foreign_keys(conn, table: str) -> dict[str, dict]:
    rows = (
        conn.execute(
            sa.text(
                """
                SELECT c.conname,
                       ARRAY(SELECT a.attname
                             FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
                             JOIN pg_attribute a
                               ON a.attrelid = c.conrelid AND a.attnum = k.attnum
                             ORDER BY k.ord)::text[] AS columns,
                       r.relname AS ref_table,
                       ARRAY(SELECT a.attname
                             FROM unnest(c.confkey) WITH ORDINALITY AS k(attnum, ord)
                             JOIN pg_attribute a
                               ON a.attrelid = c.confrelid AND a.attnum = k.attnum
                             ORDER BY k.ord)::text[] AS ref_columns,
                       r.relnamespace = t.relnamespace AS same_schema,
                       c.confdeltype::text AS on_delete,
                       c.confupdtype::text AS on_update,
                       c.confmatchtype::text AS match,
                       c.condeferrable AS deferrable,
                       c.condeferred AS deferred,
                       c.convalidated AS validated,
                       pg_get_constraintdef(c.oid) AS definition
                FROM pg_constraint c
                JOIN pg_class t ON t.oid = c.conrelid
                JOIN pg_class r ON r.oid = c.confrelid
                WHERE c.contype = 'f'
                  AND t.relname = :table
                  AND t.relnamespace = current_schema()::regnamespace
                """
            ),
            {"table": table},
        )
        .mappings()
        .all()
    )
    return {
        row["conname"]: dict(row)
        for row in rows
        if list(row["columns"]) == ["owner_id"]
    }


def _is_expected_owner_fk(fk: dict) -> bool:
    return fk["same_schema"] and all(
        (list(fk[key]) if isinstance(value, list) else fk[key]) == value
        for key, value in EXPECTED_OWNER_FK.items()
    )


def _describe(fk: dict) -> str:
    extras = [
        "DEFERRABLE" if fk["deferrable"] else "",
        "NOT VALID" if not fk["validated"] else "",
    ]
    return " ".join([fk["definition"], *filter(None, extras)])


def _remove_duplicate_owner_fk(conn, table: str) -> None:
    generated = f"{table}_owner_id_fkey"
    legacy = f"fk_{table}_owner_id"
    fks = _owner_foreign_keys(conn, table)

    unknown = sorted(set(fks) - {generated, legacy})
    if unknown:
        raise ReconciliationError(
            f"{table} has unexpected owner_id foreign key(s) {unknown}; only "
            f"{generated} (and the duplicate {legacy}) are known."
        )
    if generated not in fks:
        raise ReconciliationError(
            f"{table}.{generated} is missing"
            + (f" (only {legacy} exists)" if legacy in fks else "")
            + ". Renaming or recreating it needs a deliberate decision."
        )
    for name in (generated, legacy):
        if name in fks and not _is_expected_owner_fk(fks[name]):
            raise ReconciliationError(
                f"{table}.{name} is '{_describe(fks[name])}'; expected "
                "FOREIGN KEY (owner_id) REFERENCES developers(id) "
                "ON DELETE CASCADE, not deferrable, validated."
            )
    if legacy in fks:
        op.execute(f"ALTER TABLE {_quote(table)} DROP CONSTRAINT {_quote(legacy)}")


def upgrade() -> None:
    if context.is_offline_mode():
        raise CommandError(
            "Revision 0002 inspects the live catalog before every change and "
            "cannot be rendered as offline SQL (--sql)."
        )
    conn = op.get_bind()
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    for table, name, columns in UNIQUE_KEYS:
        _ensure_unique_constraint(conn, table, name, columns)
    for table in OWNER_FK_TABLES:
        _remove_duplicate_owner_fk(conn, table)


def downgrade() -> None:
    raise CommandError(
        "Revision 0002 (reconcile initializer drift) is irreversible: a UNIQUE "
        "constraint attached to an index cannot be detached without dropping "
        "the index, and re-adding duplicate foreign keys serves no purpose."
    )
