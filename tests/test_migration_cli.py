"""The explicit release step: ``python -m alembic upgrade head`` as a process.

Runs the real CLI in subprocesses against disposable databases, with the URL
passed only through ``DATABASE_URL`` (as in deployment), and checks that
concurrent runs are serialized by the advisory lock in ``migrations/env.py``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parent.parent

# Must match MIGRATION_LOCK_KEY in migrations/env.py (checked below).
MIGRATION_LOCK_KEY = 7_303_011_520_250_906


def _alembic(url: str, *args: str, **popen) -> subprocess.Popen:
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": str(REPO_ROOT)}
    return subprocess.Popen(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        **popen,
    )


def _run(url: str, *args: str, timeout: float = 120) -> tuple[int, str]:
    proc = _alembic(url, *args)
    out, _ = proc.communicate(timeout=timeout)
    return proc.returncode, out


def test_cli_upgrade_head_migrates_a_fresh_database(disposable_database_url):
    code, out = _run(disposable_database_url, "upgrade", "head")
    assert code == 0, out

    code, out = _run(disposable_database_url, "current")
    assert code == 0 and "0008 (head)" in out, out

    code, out = _run(disposable_database_url, "check")
    assert code == 0 and "No new upgrade operations detected" in out, out


def test_cli_logs_target_without_password(disposable_database_url):
    from sqlalchemy.engine import make_url

    url = make_url(disposable_database_url)
    code, out = _run(disposable_database_url, "upgrade", "head")
    assert code == 0, out
    assert f"Migrating database '{url.database}' on {url.host}" in out
    assert f"as {url.username}" in out
    assert f":{url.password}@" not in out


def test_lock_key_matches_env():
    env_source = (REPO_ROOT / "migrations" / "env.py").read_text(encoding="utf-8")
    assert f"MIGRATION_LOCK_KEY = {MIGRATION_LOCK_KEY:_}" in env_source


def test_upgrade_waits_for_the_migration_lock(disposable_database_url):
    holder = create_engine(disposable_database_url, poolclass=NullPool)
    try:
        with holder.connect() as conn:
            conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": MIGRATION_LOCK_KEY})
            proc = _alembic(disposable_database_url, "upgrade", "head")
            try:
                # Wait until the migration process is blocked on our lock.
                deadline = time.monotonic() + 60
                while True:
                    waiting = conn.execute(
                        text(
                            "SELECT count(*) FROM pg_locks "
                            "WHERE locktype = 'advisory' AND NOT granted"
                        )
                    ).scalar_one()
                    if waiting:
                        break
                    assert proc.poll() is None, proc.communicate()[0]
                    assert time.monotonic() < deadline, "never waited for lock"
                    time.sleep(0.2)
                tables = conn.execute(
                    text("SELECT count(*) FROM pg_tables WHERE schemaname='public'")
                ).scalar_one()
                assert tables == 0  # nothing ran while the lock was held
            finally:
                conn.execute(
                    text("SELECT pg_advisory_unlock(:k)"), {"k": MIGRATION_LOCK_KEY}
                )
            out, _ = proc.communicate(timeout=120)
            assert proc.returncode == 0, out
    finally:
        holder.dispose()

    code, out = _run(disposable_database_url, "current")
    assert "0008 (head)" in out, out


def test_concurrent_upgrades_both_succeed(disposable_database_url):
    procs = [_alembic(disposable_database_url, "upgrade", "head") for _ in range(2)]
    results = [(p.communicate(timeout=180)[0], p.returncode) for p in procs]
    for out, code in results:
        assert code == 0, out

    code, out = _run(disposable_database_url, "check")
    assert code == 0, out
