"""Read-only check that the database is at the Alembic revision this code expects.

Alembic owns the TRACE schema: migrations run as an explicit release step
(``python -m alembic upgrade head``), never from the application. At startup
the application only *reads* ``alembic_version`` and compares it with the
heads of ``migrations/versions``. It never creates the version table, stamps
or upgrades.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy.ext.asyncio import AsyncEngine

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

UPGRADE_HINT = "run `python -m alembic upgrade head` as a release step"


class SchemaState(StrEnum):
    PENDING = "pending"  # not checked yet (e.g. database unreachable so far)
    UNCHECKED = "unchecked"  # the app does not own its engine (tests)
    CURRENT = "current"
    MISSING = "missing"  # no alembic_version / no revision recorded
    OUTDATED = "outdated"  # a known revision older than the code's head
    UNRECOGNIZED = "unrecognized"  # a revision this code does not know


@dataclass(frozen=True)
class SchemaVersion:
    state: SchemaState
    current: tuple[str, ...] = ()
    expected: tuple[str, ...] = ()

    @property
    def is_current(self) -> bool:
        return self.state is SchemaState.CURRENT

    @property
    def is_mismatch(self) -> bool:
        return self.state in (
            SchemaState.MISSING,
            SchemaState.OUTDATED,
            SchemaState.UNRECOGNIZED,
        )

    def describe(self) -> str:
        current = ", ".join(self.current) or "none"
        expected = ", ".join(self.expected) or "none"
        return f"schema {self.state} (database: {current}; application: {expected})"


def load_script_directory() -> ScriptDirectory:
    return ScriptDirectory(str(MIGRATIONS_DIR))


def classify(current: tuple[str, ...], script: ScriptDirectory) -> SchemaVersion:
    """Compare the database's recorded revisions with the code's heads."""
    expected = tuple(sorted(script.get_heads()))
    current = tuple(sorted(current))
    if not current:
        return SchemaVersion(SchemaState.MISSING, current, expected)
    if current == expected:
        return SchemaVersion(SchemaState.CURRENT, current, expected)
    try:
        known = all(script.get_revision(rev) is not None for rev in current)
    except CommandError:
        known = False
    state = SchemaState.OUTDATED if known else SchemaState.UNRECOGNIZED
    return SchemaVersion(state, current, expected)


def _current_heads(sync_conn) -> tuple[str, ...]:
    # get_current_heads() only SELECTs; it returns () when the version table
    # does not exist and never creates it.
    return tuple(MigrationContext.configure(sync_conn).get_current_heads())


async def read_schema_version(
    engine: AsyncEngine, script: ScriptDirectory | None = None
) -> SchemaVersion:
    """Read the recorded revision (read-only) and classify it."""
    script = script or load_script_directory()
    async with engine.connect() as conn:
        current = await conn.run_sync(_current_heads)
        await conn.rollback()
    return classify(current, script)
