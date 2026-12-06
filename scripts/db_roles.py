"""Grant and audit the restricted runtime database role.

TRACE uses two PostgreSQL roles:

* the **owner** role owns every table and sequence and is the only role that
  runs migrations. Its credential lives only in the GitHub ``production``
  environment and is used by the release workflow;
* the **runtime** role (``trace_app`` in production) is what the web service
  connects as. It may read and write rows and nothing else: it owns nothing,
  belongs to no role, and cannot create objects. An application version that
  still tries to change the schema (the pre-Alembic initializer) therefore
  fails with "must be owner" instead of altering anything.

Usage (``DATABASE_URL`` must hold the **owner** credential; the role name
comes from ``--role`` or ``RUNTIME_DB_ROLE``)::

    python -m scripts.db_roles grant              # after `alembic upgrade head`
    python -m scripts.db_roles audit              # full check, read-only
    python -m scripts.db_roles audit --roles-only # before migrating

``grant`` is idempotent and converges privileges to exactly the set below.
``audit`` only reads the catalogs and exits non-zero on any deviation.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

import app.models  # noqa: F401  (registers all tables on Base.metadata)
from app.config import get_settings
from app.database import Base
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.pool import NullPool

RUNTIME_ROLE_ENV = "RUNTIME_DB_ROLE"
SCHEMA = "public"
VERSION_TABLE = "alembic_version"

# Exactly what the application needs (see the privilege audit in README).
TABLE_PRIVILEGES = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE"})
VERSION_TABLE_PRIVILEGES = frozenset({"SELECT"})
CHECKED_TABLE_PRIVILEGES = (
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "TRUNCATE",
    "REFERENCES",
    "TRIGGER",
)
# Privileges PostgreSQL can also grant per column. has_table_privilege()
# ignores column grants, so these are checked column by column as well: a
# column-level UPDATE on alembic_version would let the runtime role rewrite
# the recorded revision.
COLUMN_PRIVILEGES = frozenset({"SELECT", "INSERT", "UPDATE", "REFERENCES"})
# Sequences back the integer primary keys: nextval() needs USAGE; UPDATE would
# allow setval(), which the application never uses.
SEQUENCE_REQUIRED = ("USAGE",)
SEQUENCE_FORBIDDEN = ("UPDATE",)


class RoleSetupError(Exception):
    """The database is not in a state where grants can be applied safely."""


def app_tables() -> tuple[str, ...]:
    """Tables the application uses, from the ORM metadata."""
    return tuple(sorted(Base.metadata.tables))


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _scalar(conn: Connection, sql: str, **params):
    return conn.execute(text(sql), params).scalar()


def _role_oid(conn: Connection, role: str) -> int | None:
    return _scalar(conn, "SELECT oid FROM pg_roles WHERE rolname = :r", r=role)


def _public_tables(conn: Connection) -> dict[str, tuple[int, str]]:
    """name -> (oid, owner) for ordinary and partitioned tables in public."""
    rows = conn.execute(
        text(
            "SELECT c.relname, c.oid, pg_get_userbyid(c.relowner) "
            "FROM pg_class c "
            "WHERE c.relnamespace = CAST(:s AS regnamespace) "
            "AND c.relkind IN ('r', 'p')"
        ),
        {"s": SCHEMA},
    ).all()
    return {name: (oid, owner) for name, oid, owner in rows}


def _columns_with_privilege(
    conn: Connection, role: str, table_oid: int, privilege: str
) -> list[str]:
    """Columns of a table on which ``role`` holds ``privilege`` (column grants)."""
    return list(
        conn.execute(
            text(
                "SELECT attname FROM pg_attribute "
                "WHERE attrelid = CAST(:t AS oid) AND attnum > 0 "
                "AND NOT attisdropped "
                "AND has_column_privilege(:r, CAST(:t AS oid), attnum, :p) "
                "ORDER BY attnum"
            ),
            {"r": role, "t": table_oid, "p": privilege},
        ).scalars()
    )


# --- grant ------------------------------------------------------------------


def grant_statements(conn: Connection, role: str) -> list[str]:
    """The statements that converge ``role`` to the runtime privilege set.

    Must run as the role that owns the application tables: default privileges
    are recorded for the current user, and migrations run as that user.
    """
    owner = _scalar(conn, "SELECT current_user")
    if role == owner:
        raise RoleSetupError(
            f"Refusing to grant to {role!r}: it is the connected (owner) role."
        )
    if _role_oid(conn, role) is None:
        raise RoleSetupError(f"Role {role!r} does not exist; create it first.")

    tables = _public_tables(conn)
    missing = [t for t in (*app_tables(), VERSION_TABLE) if t not in tables]
    if missing:
        raise RoleSetupError(
            "Missing tables (run `alembic upgrade head` first): " + ", ".join(missing)
        )
    foreign = sorted(t for t, (_oid, o) in tables.items() if o != owner)
    if foreign:
        raise RoleSetupError(
            f"Tables not owned by the connected role {owner!r}: " + ", ".join(foreign)
        )

    database = _scalar(conn, "SELECT current_database()")
    r = _ident(role)
    s = _ident(SCHEMA)
    statements = [
        f"GRANT CONNECT ON DATABASE {_ident(database)} TO {r}",
        f"REVOKE CREATE ON DATABASE {_ident(database)} FROM {r}",
        f"GRANT USAGE ON SCHEMA {s} TO {r}",
        f"REVOKE CREATE ON SCHEMA {s} FROM PUBLIC",
        f"REVOKE CREATE ON SCHEMA {s} FROM {r}",
    ]
    dml = ", ".join(sorted(TABLE_PRIVILEGES))
    for table in sorted(tables):
        qualified = f"{s}.{_ident(table)}"
        # Also revokes every column-level grant on the table.
        statements.append(f"REVOKE ALL ON TABLE {qualified} FROM {r}")
        privileges = "SELECT" if table == VERSION_TABLE else dml
        statements.append(f"GRANT {privileges} ON TABLE {qualified} TO {r}")
    statements += [
        f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {s} FROM {r}",
        f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {s} TO {r}",
        # Objects created by future migrations (run as this owner).
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA {s} REVOKE ALL ON TABLES FROM {r}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA {s} GRANT {dml} ON TABLES TO {r}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA {s} REVOKE ALL ON SEQUENCES FROM {r}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA {s} "
        f"GRANT USAGE, SELECT ON SEQUENCES TO {r}",
    ]
    return statements


def grant_runtime_role(conn: Connection, role: str) -> None:
    """Apply :func:`grant_statements` on ``conn`` (caller owns the transaction)."""
    for statement in grant_statements(conn, role):
        conn.execute(text(statement))


# --- audit ------------------------------------------------------------------


def audit_runtime_role(
    conn: Connection, role: str, *, roles_only: bool = False
) -> list[str]:
    """Return every deviation from the runtime-role contract (empty = OK).

    ``roles_only`` checks attributes, memberships, ownership and CREATE
    rights only; use it before a migration, when tables the new code expects
    may not exist yet.
    """
    attrs = conn.execute(
        text(
            "SELECT oid, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, "
            "rolreplication, rolcanlogin FROM pg_roles WHERE rolname = :r"
        ),
        {"r": role},
    ).one_or_none()
    if attrs is None:
        return [f"role {role!r} does not exist"]

    oid = attrs.oid
    problems: list[str] = []
    for attribute in (
        "rolsuper",
        "rolcreaterole",
        "rolcreatedb",
        "rolbypassrls",
        "rolreplication",
    ):
        if getattr(attrs, attribute):
            problems.append(f"role has attribute {attribute}")
    if not attrs.rolcanlogin:
        problems.append("role cannot log in (needs LOGIN)")

    # Membership in any role (owner, neon_superuser, pg_database_owner,
    # pg_write_all_data, ...) could pass on ownership or extra privileges.
    for (group,) in conn.execute(
        text(
            "SELECT CAST(CAST(roleid AS regrole) AS text) FROM pg_auth_members "
            "WHERE member = :oid ORDER BY 1"
        ),
        {"oid": oid},
    ):
        problems.append(f"role is a member of {group}")

    owned = conn.execute(
        text(
            "SELECT 'relation ' || n.nspname || '.' || c.relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relowner = :oid "
            "UNION ALL SELECT 'schema ' || nspname FROM pg_namespace "
            "WHERE nspowner = :oid "
            "UNION ALL SELECT 'database ' || datname FROM pg_database "
            "WHERE datdba = :oid AND datname = current_database() "
            "UNION ALL SELECT 'function ' || proname FROM pg_proc "
            "WHERE proowner = :oid "
            "UNION ALL SELECT 'type ' || typname FROM pg_type "
            "WHERE typowner = :oid AND typrelid = 0 "
            "ORDER BY 1"
        ),
        {"oid": oid},
    ).scalars()
    problems += [f"role owns {thing}" for thing in owned]

    # has_*_privilege() follows inherited membership and PUBLIC grants.
    if _scalar(conn, "SELECT has_schema_privilege(:r, :s, 'CREATE')", r=role, s=SCHEMA):
        problems.append(f"role can CREATE in schema {SCHEMA}")
    if _scalar(
        conn,
        "SELECT has_database_privilege(:r, current_database(), 'CREATE')",
        r=role,
    ):
        problems.append("role can CREATE in the database (schemas)")
    if roles_only:
        return problems

    if not _scalar(
        conn, "SELECT has_schema_privilege(:r, :s, 'USAGE')", r=role, s=SCHEMA
    ):
        problems.append(f"role lacks USAGE on schema {SCHEMA}")

    checked = list(CHECKED_TABLE_PRIVILEGES)
    if _scalar(conn, "SELECT current_setting('server_version_num')::int") >= 170000:
        checked.append("MAINTAIN")

    tables = _public_tables(conn)
    for table in (*app_tables(), VERSION_TABLE):
        if table not in tables:
            problems.append(f"table {table} is missing")
    for table, (table_oid, _owner) in sorted(tables.items()):
        expected = (
            VERSION_TABLE_PRIVILEGES if table == VERSION_TABLE else TABLE_PRIVILEGES
        )
        for privilege in checked:
            held = _scalar(
                conn,
                "SELECT has_table_privilege(:r, CAST(:t AS oid), :p)",
                r=role,
                t=table_oid,
                p=privilege,
            )
            if held and privilege not in expected:
                problems.append(f"table {table}: unexpected {privilege}")
            elif not held and privilege in expected:
                # A column-level grant never satisfies a table-level need.
                problems.append(f"table {table}: missing {privilege}")
            elif not held and privilege in COLUMN_PRIVILEGES:
                columns = _columns_with_privilege(conn, role, table_oid, privilege)
                if columns:
                    problems.append(
                        f"table {table}: unexpected column-level {privilege} "
                        f"({', '.join(columns)})"
                    )

    sequences = conn.execute(
        text(
            "SELECT relname, oid FROM pg_class WHERE relkind = 'S' "
            "AND relnamespace = CAST(:s AS regnamespace) ORDER BY relname"
        ),
        {"s": SCHEMA},
    ).all()
    for name, seq_oid in sequences:
        for privilege in (*SEQUENCE_REQUIRED, *SEQUENCE_FORBIDDEN):
            held = _scalar(
                conn,
                "SELECT has_sequence_privilege(:r, CAST(:q AS oid), :p)",
                r=role,
                q=seq_oid,
                p=privilege,
            )
            if held and privilege in SEQUENCE_FORBIDDEN:
                problems.append(f"sequence {name}: unexpected {privilege}")
            elif not held and privilege in SEQUENCE_REQUIRED:
                problems.append(f"sequence {name}: missing {privilege}")

    problems += _audit_default_privileges(conn, oid, tables)
    return problems


def _audit_default_privileges(
    conn: Connection, role_oid: int, tables: dict[str, tuple[int, str]]
) -> list[str]:
    """Objects created by future migrations must get exactly the same rights."""
    owners = {owner for _oid, owner in tables.values()}
    if len(owners) != 1:
        return [f"application tables have several owners: {sorted(owners)}"]
    (owner,) = owners
    granted: dict[str, set[str]] = {"r": set(), "S": set()}
    rows = conn.execute(
        text(
            "SELECT d.defaclobjtype, a.privilege_type "
            "FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a "
            "WHERE d.defaclrole = CAST(CAST(:owner AS regrole) AS oid) "
            "AND d.defaclnamespace IN (CAST(:s AS regnamespace), 0) "
            "AND a.grantee = :oid"
        ),
        {"owner": owner, "s": SCHEMA, "oid": role_oid},
    ).all()
    for objtype, privilege in rows:
        granted.setdefault(objtype, set()).add(privilege)

    problems = []
    for privilege in sorted(TABLE_PRIVILEGES - granted["r"]):
        problems.append(f"default privileges for new tables: missing {privilege}")
    for privilege in sorted(granted["r"] - TABLE_PRIVILEGES):
        problems.append(f"default privileges for new tables: unexpected {privilege}")
    for privilege in SEQUENCE_REQUIRED:
        if privilege not in granted["S"]:
            problems.append(
                f"default privileges for new sequences: missing {privilege}"
            )
    for privilege in SEQUENCE_FORBIDDEN:
        if privilege in granted["S"]:
            problems.append(
                f"default privileges for new sequences: unexpected {privilege}"
            )
    return problems


# --- CLI --------------------------------------------------------------------


def describe_target(url: str) -> str:
    """Host, database and user of ``url``; never the password."""
    parsed = make_url(url)
    port = f":{parsed.port}" if parsed.port else ""
    return f"database {parsed.database!r} on {parsed.host}{port} as {parsed.username}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.db_roles")
    parser.add_argument("command", choices=("grant", "audit"))
    parser.add_argument(
        "--role",
        default=os.environ.get(RUNTIME_ROLE_ENV),
        help=f"runtime role name (default: ${RUNTIME_ROLE_ENV})",
    )
    parser.add_argument(
        "--roles-only",
        action="store_true",
        help="audit: check the role itself, not table and sequence grants",
    )
    args = parser.parse_args(argv)
    if not args.role:
        parser.error(f"--role or {RUNTIME_ROLE_ENV} is required")

    url = get_settings().database_url
    print(f"{args.command} runtime role {args.role!r}: {describe_target(url)}")
    engine = create_engine(url, poolclass=NullPool)
    try:
        if args.command == "grant":
            with engine.begin() as conn:
                try:
                    grant_runtime_role(conn, args.role)
                except RoleSetupError as exc:
                    print(f"error: {exc}", file=sys.stderr)
                    return 2
            print("grants applied")
            return 0

        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            problems = audit_runtime_role(conn, args.role, roles_only=args.roles_only)
            conn.rollback()
    finally:
        engine.dispose()

    if problems:
        for problem in problems:
            print(f"FAIL: {problem}", file=sys.stderr)
        return 1
    print("audit passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
