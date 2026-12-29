"""M2.10: code signals in deep sync, against PostgreSQL and a fake GitHub.

Off means untouched; on adds rows and nothing else: no request, no change to
what was stored before, no failure of its own. The job's scanning budget must
survive slices, restarts, cancellation and a killed process.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest
from app.models import (
    Commit,
    CommitFile,
    CommitFileSignals,
    Developer,
    Repository,
    RepositorySyncState,
    SyncJob,
)
from app.services import sessions
from app.services.deep import signal_store
from app.services.deep.code_signals import FileSignals
from app.services.deep.signal_store import JOB_BUDGET_MS, SignalStore
from app.services.jobs import IngestionJobWorker
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from tests.conftest import async_test_client
from tests.deep_fakes import NOW, FakeGitHub, blob_sha, make_commit
from tests.test_deep_commits import (
    REPO,
    _assert_counters_match,
    _commits,
    _fake,
    _job,
    _owner,
    _run,
    _settings,
    _spread,
)

MARKER = "zq_private_marker"
TRAIN = "import torch\nloss.backward()\n" + MARKER + " = 1"


def entry(path: str, source: str = TRAIN, *, sha: str | None = None, **over) -> dict:
    lines = source.split("\n")
    return {
        "filename": path,
        "status": "modified",
        "additions": len(lines),
        "deletions": 0,
        "sha": sha or blob_sha(source),
        "patch": f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + x for x in lines),
    } | over


def fake_with(entries: list[list[dict]], **options) -> FakeGitHub:
    """One commit per list of file entries, newest first."""
    commits = _spread(len(entries), timedelta(days=5))
    fake = _fake(commits, **options)
    fake.patched = {c["sha"]: e for c, e in zip(commits, entries, strict=True)}
    return fake


def on(**overrides):
    return _settings(code_signals_enabled=True, **overrides)


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch):
    """Pauses are measured in the tests that are about them."""
    real = SignalStore.__init__

    async def sleep(_seconds):
        await asyncio.sleep(0)

    def init(self, *args, **kwargs):
        real(self, *args, **{"sleep": sleep, **kwargs})

    monkeypatch.setattr(SignalStore, "__init__", init)


def takes(monkeypatch, seconds: float, clock: dict | None = None):
    """Every scan reports ``seconds`` (and moves the slice's clock)."""

    def extract(patch, additions):
        if clock is not None:
            clock["now"] += seconds
        return FileSignals("extracted", ("backward",)), seconds

    monkeypatch.setattr(signal_store, "timed_extract", extract)


async def signals(session_factory, owner: int) -> dict[str, CommitFileSignals]:
    async with session_factory() as session:
        rows = await session.execute(
            select(CommitFile.path, CommitFileSignals)
            .join(CommitFileSignals, CommitFileSignals.commit_file_id == CommitFile.id)
            .where(CommitFileSignals.owner_id == owner)
            .order_by(CommitFile.path)
        )
        return {path: row for path, row in rows}


async def charge(session_factory, job: str) -> tuple:
    async with session_factory() as session:
        return tuple(
            (
                await session.execute(
                    select(
                        SyncJob.signals_charged_ms, SyncJob.signals_stopped_reason
                    ).where(SyncJob.id == job)
                )
            ).one()
        )


async def check(session_factory, owner: int) -> tuple:
    """(manifest head, signals head, when checked)"""
    state = RepositorySyncState
    async with session_factory() as session:
        return tuple(
            (
                await session.execute(
                    select(
                        state.manifests_head_sha,
                        state.signals_head_sha,
                        state.signals_checked_at,
                    ).where(state.owner_id == owner)
                )
            ).one()
        )


UNFINISHED = (JOB_BUDGET_MS, "unfinished_scan")


async def fail_job(session_factory, job: str, message: str = "GitHub said no") -> None:
    """An ordinary failure, as the worker records it."""
    async with session_factory() as session, session.begin():
        await session.execute(
            update(SyncJob)
            .where(SyncJob.id == job)
            .values(status="failed", error_message=message, finished_at=func.now())
        )


async def sweep_crashed(session_factory, job: str) -> None:
    """The real recovery sweep, on a job whose process died a while ago."""
    async with session_factory() as session, session.begin():
        await session.execute(
            update(SyncJob)
            .where(SyncJob.id == job)
            .values(status="running", started_at=func.now() - timedelta(hours=1))
        )
    worker = IngestionJobWorker(session_factory, None, settings=on())
    assert (await worker.recover_jobs())[1] == [job]


# --- off ---------------------------------------------------------------------


async def test_off_scans_reads_and_writes_nothing(session_factory, monkeypatch):
    def never(*_):
        raise AssertionError("scanned while off")

    monkeypatch.setattr(signal_store, "timed_extract", never)
    monkeypatch.setattr(SignalStore, "__init__", never)
    owner = await _owner(session_factory)
    fake = fake_with([[entry("train.py")]])
    fake.files_by_repo = {REPO: {"train.py": TRAIN, "requirements.txt": "torch\n"}}
    job = await _job(session_factory, owner)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_):
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        await _run(fake, session_factory, job)
        await _run(fake, session_factory, job, now=NOW + timedelta(hours=1))
    finally:
        event.remove(Engine, "before_cursor_execute", record)

    assert len(statements) > 20
    assert not [s for s in statements if "signals" in s]
    assert await signals(session_factory, owner) == {}
    assert await charge(session_factory, job) == (None, None)
    assert (await check(session_factory, owner))[1:] == (None, None)


def test_off_is_the_default():
    assert _settings().code_signals_enabled is False


# --- on against off ----------------------------------------------------------

DUMPED = (
    "commits",
    "commit_files",
    "ingestion_coverage_intervals",
    "pull_requests",
    "pull_request_heads",
    "pull_request_reviews",
    "repository_manifests",
    "manifest_dependencies",
    "repository_storage_usage",
    "repository_sync_state",
    "sync_jobs",
)
# Set by the database's clock or at random, or new with code signals.
VOLATILE = {
    "recorded_at",
    "created_at",
    "updated_at",
    "first_seen_at",
    "finished_at",
    "started_at",
}
NEW = {
    "signals_head_sha",
    "signals_checked_at",
    "signals_charged_ms",
    "signals_stopped_reason",
    "code_signals_rows",
}


async def _dump(session_factory) -> dict[str, list]:
    out = {}
    async with session_factory() as session:
        jobs = {
            job: f"job-{n}"
            for n, job in enumerate(
                await session.scalars(select(SyncJob.id).order_by(SyncJob.created_at))
            )
        }
        for table in DUMPED:
            rows = await session.scalars(text(f"SELECT row_to_json(t) FROM {table} t"))
            out[table] = sorted(
                json.dumps(
                    {
                        k: jobs.get(v, v) if isinstance(v, str) else v
                        for k, v in row.items()
                        if k not in VOLATILE | NEW
                    },
                    sort_keys=True,
                )
                for row in rows
            )
    return out


async def _three_syncs(session_factory, app, settings) -> tuple:
    """First sync, unchanged repository, then a push: requests, rows, responses."""
    async with session_factory() as session, session.begin():
        await session.execute(
            text("TRUNCATE developers, sync_jobs RESTART IDENTITY CASCADE")
        )
    owner = await _owner(session_factory)
    fake = fake_with(
        [
            [
                entry("api/routes.py", "from fastapi import APIRouter"),
                entry("train.py"),
            ],
            [entry("train.py"), entry("tests/test_train.py"), entry("notes.md", "x")],
            [],
        ]
    )
    fake.files_by_repo = {
        REPO: {"train.py": TRAIN, "requirements.txt": "torch\nfastapi\n"}
    }
    for commit in fake.commits[REPO]:
        commit["commit"]["message"] = "Tune LSTM learning rate"
    # A commit whose files take two pages, and one GitHub fails to give once.
    paged = make_commit(REPO, 50, NOW - timedelta(days=9))
    failing = make_commit(REPO, 51, NOW - timedelta(days=10))
    fake.commits[REPO] += [paged, failing]
    fake.files[paged["sha"]] = 301
    fake.fail[f"/repos/{REPO}/commits/{failing['sha']}"] = [404]
    await _run(
        fake, session_factory, await _job(session_factory, owner), settings=settings
    )
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        settings=settings,
        now=NOW + timedelta(hours=1),
    )
    new = make_commit(REPO, 90, NOW + timedelta(hours=2))
    fake.commits[REPO] = [new, *fake.commits[REPO]]
    fake.patched[new["sha"]] = [entry("train_model.py")]
    fake.files_by_repo[REPO]["train_model.py"] = TRAIN
    fake.repos[0]["pushed_at"] = (NOW + timedelta(hours=2)).isoformat()
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        settings=settings,
        now=NOW + timedelta(hours=3),
    )
    async with session_factory() as session, session.begin():
        developer = await session.get(Developer, owner)
        token = await sessions.create_session(session, developer)
    responses = {}
    async with async_test_client(app) as client:
        for domain in ("backend", "ml"):
            response = await client.get(
                f"/api/v1/me/assessments/{domain}",
                cookies={sessions.SESSION_COOKIE: token},
            )
            assert response.status_code == 200
            responses[domain] = response.json()
            assert responses[domain]["assessment_status"] == "assessed", domain
    return fake.requests, await _dump(session_factory), responses, owner


def _differences(a, b, at: str = "") -> list[str]:
    """Where two JSON values differ, each with both values."""
    if isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys():
        return [d for k in a for d in _differences(a[k], b[k], f"{at}.{k}")]
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [
            d for i in range(len(a)) for d in _differences(a[i], b[i], f"{at}[{i}]")
        ]
    return [] if a == b else [f"{at}: {a!r} != {b!r}"]


async def test_on_changes_no_request_row_or_response(session_factory, app):
    requests, rows, responses, owner = await _three_syncs(
        session_factory, app, _settings()
    )
    assert await signals(session_factory, owner) == {}
    on_requests, on_rows, on_responses, owner = await _three_syncs(
        session_factory, app, on()
    )
    stored = await signals(session_factory, owner)

    assert stored["train.py"].codes == ["backward", "i:torch"]
    assert len(requests) > 15 and on_requests == requests
    for table in DUMPED:
        assert on_rows[table] == rows[table], table
    # Any two syncs differ in these; nothing else may.
    assert {d.split(":")[0] for d in _differences(responses, on_responses)} == {
        f".{domain}.sync.{field}"
        for domain in ("backend", "ml")
        for field in ("job_id", "created_at")
    }
    await _assert_counters_match(session_factory, owner)


async def test_turning_it_off_again_leaves_stored_signals_unused(session_factory, app):
    *_, with_signals, owner = await _three_syncs(session_factory, app, on())
    before = await check(session_factory, owner)
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(CommitFileSignals)
        )
    assert count and before[2] is not None

    fake = fake_with([[entry("late.py")]])
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        settings=_settings(),
        now=NOW + timedelta(hours=5),
    )

    # The head moved while off: the hashes differ, so nothing stale is shown.
    manifests_head, signals_head, _ = await check(session_factory, owner)
    assert signals_head == before[1] != manifests_head
    assert "late.py" not in await signals(session_factory, owner)


# --- what is stored ----------------------------------------------------------


async def test_statuses_and_eligibility(session_factory):
    owner = await _owner(session_factory)
    fake = fake_with(
        [
            [
                entry("a.py"),
                entry("big.py", "\n".join(["x = 1"] * 1501)),
                entry("cut.py", additions=9),
                entry("large.py", patch=None),
                entry("moved.py", patch=None, additions=0, status="renamed"),
                entry("empty.py", "", patch=None, additions=0),
                # Seen on GitHub: a new file with content, reported like this.
                entry("omitted.py", patch=None, additions=0),
                entry(
                    "cut_moved.py",
                    patch=None,
                    additions=0,
                    deletions=3,
                    status="renamed",
                ),
                entry("no_hash.py", sha="not-a-hash"),
                entry("tests/test_a.py"),
                entry("web.ts"),
            ]
        ]
    )
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    rows = await signals(session_factory, owner)
    assert {p: (r.status, r.codes) for p, r in rows.items()} == {
        "a.py": ("extracted", ["backward", "i:torch"]),
        "big.py": ("oversized", []),
        "cut.py": ("incomplete_patch", []),
        "large.py": ("no_patch", []),
        "moved.py": ("extracted", []),
        "empty.py": ("extracted", []),
        "omitted.py": ("no_patch", []),
        "cut_moved.py": ("no_patch", []),
        "no_hash.py": ("extracted", ["backward", "i:torch"]),
    }
    assert rows["a.py"].blob_sha == blob_sha(TRAIN) and rows["no_hash.py"].blob_sha is (
        None
    )
    await _assert_counters_match(session_factory, owner)


async def test_patch_text_reaches_no_table_or_log(session_factory, monkeypatch, caplog):
    owner = await _owner(session_factory)
    caplog.set_level("DEBUG", logger="trace")
    entries = [[entry("a.py")], [entry("b.py")]]
    await _run(
        fake_with(entries),
        session_factory,
        await _job(session_factory, owner),
        settings=on(),
    )
    # And when saving fails with an error that quotes its values.
    monkeypatch.setattr(signal_store, "EXTRACTOR_VERSION", 99_999)
    fake = fake_with([*entries, [entry("c.py")]])
    fake.heads[REPO] = "e" * 40
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        settings=on(),
        now=NOW + timedelta(days=1),
    )
    async with session_factory() as session:
        tables = list(
            await session.scalars(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
        )
        for table in tables:
            dumped = await session.scalar(
                text(f"SELECT string_agg(row_to_json(t)::text, ' ') FROM \"{table}\" t")
            )
            assert MARKER not in (dumped or ""), table
    assert len(tables) > 15
    assert "save failed" in caplog.text
    assert MARKER not in caplog.text and "backward" not in caplog.text


async def test_rows_go_with_their_commit(session_factory):
    owner = await _owner(session_factory)
    fake = fake_with([[entry("a.py")], [entry("b.py")]])
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    async with session_factory() as session, session.begin():
        newest = (await _commits(session_factory, owner))[0]
        await session.execute(delete(Commit).where(Commit.id == newest.id))
    assert set(await signals(session_factory, owner)) == {"b.py"}
    async with session_factory() as session, session.begin():
        await session.execute(delete(Repository).where(Repository.owner_id == owner))
    assert await signals(session_factory, owner) == {}


# --- failures ----------------------------------------------------------------


async def _complete(session_factory, owner: int, files: int) -> None:
    """Every commit and file was stored as if signals did not exist."""
    assert {c.files_status for c in await _commits(session_factory, owner)} == {
        "complete"
    }
    async with session_factory() as session:
        assert await session.scalar(
            select(func.count()).where(CommitFile.owner_id == owner)
        ) == (files)
    assert (await check(session_factory, owner))[0] is not None  # manifests finished
    await _assert_counters_match(session_factory, owner)


async def test_a_failing_file_is_recorded_and_the_others_scanned(
    session_factory, monkeypatch
):
    from app.services.deep import code_signals

    real = code_signals.extract

    def extract(patch, additions):
        if "boom" in patch:
            raise RecursionError(patch)
        return real(patch, additions)

    monkeypatch.setattr(code_signals, "extract", extract)
    owner = await _owner(session_factory)
    fake = fake_with([[entry("a.py", "boom"), entry("b.py")]])
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    rows = await signals(session_factory, owner)
    assert (rows["a.py"].status, rows["b.py"].status) == ("failed", "extracted")
    await _complete(session_factory, owner, 2)


@pytest.mark.parametrize("broken", ["save", "scan", "reserve", "settle", "compare"])
async def test_a_failure_of_signals_never_costs_ingestion(
    session_factory, monkeypatch, broken, caplog
):
    """Each is a real error where possible: the database refuses the value."""
    if broken == "save":
        monkeypatch.setattr(signal_store, "EXTRACTOR_VERSION", 99_999)
    elif broken == "compare":
        monkeypatch.setattr(signal_store, "_head_state", lambda *_: "bogus")
    elif broken == "settle":
        monkeypatch.setattr(signal_store, "STOP_SLOW_FILE", "x" * 17)
        takes(monkeypatch, 1.5)
    elif broken == "reserve":
        monkeypatch.setattr(signal_store, "JOB_BUDGET_MS", 2**40)
    else:

        def explode(*_):
            raise MemoryError

        monkeypatch.setattr(signal_store, "timed_extract", explode)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("a.py")], [entry("b.py"), entry("c.py")]])
    fake.files_by_repo = {REPO: {"a.py": TRAIN, "requirements.txt": "torch\n"}}

    outcome = await _run(fake, session_factory, job, settings=on())

    assert outcome.status == "completed"
    await _complete(session_factory, owner, 3)
    assert "code signals:" in caplog.text
    head, signals_head, checked = await check(session_factory, owner)
    if broken == "compare":
        assert (signals_head, checked) == (None, None)
    if broken in ("scan", "settle"):
        # Not corrected: too much, never too little.
        assert await charge(session_factory, job) == UNFINISHED


async def test_a_lost_connection_while_saving_leaves_the_commit_pending(
    session_factory, monkeypatch
):
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("a.py")]])
    real = SignalStore.save

    async def save(self, session, repository_id, commit_id, scan):
        async def work():
            await session.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))

        await signal_store._isolated(session, "save", repository_id, work)

    monkeypatch.setattr(SignalStore, "save", save)
    with pytest.raises(SQLAlchemyError):
        await _run(fake, session_factory, job, settings=on())
    assert [c.files_status for c in await _commits(session_factory, owner)] == [
        "pending"
    ]
    # The scan was over, so its time is known; the next one is charged as well.
    once, stopped = await charge(session_factory, job)
    assert 0 < once < 1000 and stopped is None

    monkeypatch.setattr(SignalStore, "save", real)
    await _run(fake, session_factory, job, settings=on())
    assert set(await signals(session_factory, owner)) == {"a.py"}
    assert (await charge(session_factory, job))[0] > once
    await _complete(session_factory, owner, 1)


# --- the job's budget --------------------------------------------------------


async def test_the_charge_accumulates_over_slices_and_restarts(
    session_factory, monkeypatch
):
    """Three files of 0.9 s a commit; every slice is a new service."""
    clock = {"now": 0.0}
    takes(monkeypatch, 0.9, clock)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    n = 15
    fake = fake_with([[entry(f"{i}_{x}.py") for x in "abc"] for i in range(n)])
    charges, outcomes = [], []
    while not outcomes or outcomes[-1] == "sliced":
        clock["now"] = 0.0
        outcome = await _run(
            fake,
            session_factory,
            job,
            settings=on(),
            slice_seconds=10,
            monotonic=lambda: clock["now"],
        )
        outcomes.append(outcome.status)
        charges.append((await charge(session_factory, job))[0])

    assert outcomes[-1] == "completed" and len(outcomes) >= 3
    assert charges == sorted(charges) and charges[0] < charges[1]
    charged, stopped = await charge(session_factory, job)
    assert stopped == "job_budget" and charged == JOB_BUDGET_MS + 600
    statuses = [r.status for r in (await signals(session_factory, owner)).values()]
    assert statuses.count("extracted") * 900 == charged
    assert statuses.count("budget_skipped") == n * 3 - 34
    # Scanning never made a commit be fetched twice.
    assert set(fake.detail_requests().values()) == {1}
    await _complete(session_factory, owner, n * 3)


async def test_one_commit_cannot_use_more_than_its_share(session_factory, monkeypatch):
    takes(monkeypatch, 0.9)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry(f"{x}.py") for x in "abcdefgh"]])
    await _run(fake, session_factory, job, settings=on())
    statuses = [r.status for r in (await signals(session_factory, owner)).values()]
    assert statuses == ["extracted"] * 6 + ["budget_skipped"] * 2
    assert await charge(session_factory, job) == (5400, None)


async def test_a_slow_file_ends_scanning_for_the_job(session_factory, monkeypatch):
    takes(monkeypatch, 1.2)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("a.py"), entry("b.py")], [entry("c.py")]])
    for _ in range(2):  # and for its later slices
        await _run(fake, session_factory, job, settings=on())
    rows = await signals(session_factory, owner)
    assert [r.status for r in rows.values()] == [
        "extracted",
        "budget_skipped",
        "budget_skipped",
    ]
    assert await charge(session_factory, job) == (1200, "slow_file")
    await _complete(session_factory, owner, 3)


async def test_a_cancelled_scan_ends_scanning_for_the_job_not_ingestion(
    session_factory, monkeypatch
):
    started, release = threading.Event(), threading.Event()

    def extract(patch, additions):
        started.set()
        release.wait(10)
        return FileSignals("extracted"), 0.001

    monkeypatch.setattr(signal_store, "timed_extract", extract)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("a.py")]])
    task = asyncio.create_task(_run(fake, session_factory, job, settings=on()))
    while not started.is_set():
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()

    assert await charge(session_factory, job) == UNFINISHED
    assert [c.files_status for c in await _commits(session_factory, owner)] == [
        "pending"
    ]
    # A graceful stop re-queues the job: it goes on, without scanning.
    monkeypatch.undo()
    await _run(fake, session_factory, job, settings=on())
    assert await charge(session_factory, job) == UNFINISHED
    assert (await signals(session_factory, owner))["a.py"].status == "budget_skipped"
    await _complete(session_factory, owner, 1)


CRASH = """
import asyncio, os, sys, time
from app import _loop
_loop.configure_asyncio_policy()
from app.database import build_session_factory
from app.services.deep import signal_store
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from tests.conftest import TEST_DATABASE_URL
from tests.test_deep_commits import _run
from tests.test_deep_signals import entry, fake_with, on
job, when = sys.argv[1:]
real = signal_store.timed_extract
def scan(patch, additions):
    if when == "long":  # well past any five seconds, without yielding
        print("scanning", flush=True)
        time.sleep(60)
    if when == "during":
        os._exit(42)
    return real(patch, additions)[0], 0.7
signal_store.timed_extract = scan
async def die(*_):
    os._exit(42)
if when == "after":  # the scan is over and settled, the commit not stored
    signal_store.SignalStore.save = die
engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
asyncio.run(_run(fake_with([[entry("a.py")]]), build_session_factory(engine),
                 job, settings=on()))
"""


def _crash(job: str, when: str) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", CRASH, job, when],
        cwd=Path(__file__).resolve().parent.parent,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        if when == "long":
            assert process.stdout.readline().strip() == b"scanning"
            time.sleep(6)
            assert process.poll() is None
            process.kill()
        _, error = process.communicate(timeout=60)
    finally:
        process.kill()
    if when != "long":
        assert process.returncode == 42, error.decode()[-2000:]


@pytest.mark.parametrize("when", ["during", "long", "after"])
async def test_a_killed_process_leaves_no_time_to_use_again(session_factory, when):
    """A real process, killed while it scans (for over 6 s in "long") or before
    it stores what it scanned."""
    owner = await _owner(session_factory)
    crashed = await _job(session_factory, owner)
    await asyncio.to_thread(_crash, crashed, when)
    left = (700, None) if when == "after" else UNFINISHED
    assert await charge(session_factory, crashed) == left

    await sweep_crashed(session_factory, crashed)
    # A job that failed before scanning does not hide the crash.
    await fail_job(session_factory, await _job(session_factory, owner))

    fake = fake_with([[entry("a.py")]])
    replacement = await _job(session_factory, owner)
    await _run(fake, session_factory, replacement, settings=on())
    row = (await signals(session_factory, owner))["a.py"]
    if when == "after":
        charged, stopped = await charge(session_factory, replacement)
        assert 700 < charged < 1700 and stopped is None
        assert row.status == "extracted"
    else:
        assert await charge(session_factory, replacement) == UNFINISHED
        assert row.status == "budget_skipped"
    await _complete(session_factory, owner, 1)

    # The replacement succeeded, so the next sync is a new one.
    new = make_commit(REPO, 90, NOW + timedelta(hours=2))
    fake.commits[REPO] = [new, *fake.commits[REPO]]
    fake.patched[new["sha"]] = [entry("b.py")]
    later = await _job(session_factory, owner)
    await _run(
        fake, session_factory, later, settings=on(), now=NOW + timedelta(hours=3)
    )
    charged, stopped = await charge(session_factory, later)
    assert 0 < charged < 1000 and stopped is None
    assert (await signals(session_factory, owner))["b.py"].status == "extracted"


@pytest.mark.parametrize(
    ("ending", "charged", "stopped", "hours", "inherits"),
    [
        ("crash", 12_000, None, 0, True),
        ("crash", 1_200, "slow_file", 0, True),
        ("crash", *UNFINISHED, 0, True),
        ("crash", *UNFINISHED, 23, True),
        ("crash", *UNFINISHED, 25, False),  # too long ago to be its replacement
        ("failure", *UNFINISHED, 0, True),  # e.g. the job timeout, mid-scan
        ("failure", *UNFINISHED, 25, False),
        ("failure", 29_000, None, 0, False),
        ("failure", 1_200, "slow_file", 0, False),
        ("failure", 30_100, "job_budget", 0, False),
        ("success", 30_100, "job_budget", 0, False),
    ],
)
async def test_which_jobs_start_from_the_charge_of_the_one_before(
    session_factory, ending, charged, stopped, hours, inherits
):
    owner = await _owner(session_factory)
    before = await _job(session_factory, owner)
    if ending == "crash":
        await sweep_crashed(session_factory, before)
    else:
        await fail_job(session_factory, before)
    async with session_factory() as session, session.begin():
        job = await session.get(SyncJob, before)
        if ending == "success":
            job.status = "succeeded"
        job.signals_charged_ms, job.signals_stopped_reason = charged, stopped
        job.finished_at = func.now() - timedelta(hours=hours)
    # Another account's crash is nobody else's.
    other = await _job(session_factory, await _second_owner(session_factory))
    await sweep_crashed(session_factory, other)
    async with session_factory() as session, session.begin():
        (await session.get(SyncJob, other)).signals_charged_ms = 20_000

    after = await _job(session_factory, owner)
    async with session_factory() as session:
        found = await _store(session_factory, after, owner)._inherited(session)
    assert found == ((charged, stopped) if inherits else (0, None))


async def _second_owner(session_factory) -> int:
    return await _owner(session_factory, github_id=777, username="second")


def _store(session_factory, job: str, owner: int, **over) -> SignalStore:
    values = {
        "job_id": job,
        "owner_id": owner,
        "now": NOW,
        "time_left": lambda: 1e9,
        "reserve": 5.0,
    }
    return SignalStore(session_factory, **(values | over))


async def test_two_workers_never_scan_at_once_and_are_charged_apart(
    session_factory, monkeypatch
):
    running, most = 0, 0
    lock = threading.Lock()

    def extract(patch, additions):
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.01)
        with lock:
            running -= 1
        return FileSignals("extracted"), 0.5

    monkeypatch.setattr(signal_store, "timed_extract", extract)
    one, two = await _owner(session_factory), await _second_owner(session_factory)
    jobs = [await _job(session_factory, one), await _job(session_factory, two)]
    files = [entry(f"{x}.py") for x in "abcd"]
    scans = await asyncio.gather(
        *(
            _store(session_factory, job, owner).scan(1, files)
            for job, owner in zip(jobs, (one, two), strict=True)
        )
    )
    assert most == 1
    assert [s.used_ms for s in scans] == [2000, 2000]
    for job in jobs:
        assert await charge(session_factory, job) == (2000, None)


async def test_two_reservations_of_one_job_are_both_charged(session_factory):
    """Not expected (a job has one worker), but it must not undercount."""
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    granted = await asyncio.gather(
        *(_store(session_factory, job, owner)._reserve() for _ in range(8))
    )
    assert sorted(granted) == [0] * 7 + [JOB_BUDGET_MS]
    assert await charge(session_factory, job) == UNFINISHED


# --- the slice's deadline ----------------------------------------------------


async def test_without_time_to_scan_the_slice_ends_before_the_next_fetch(
    session_factory, monkeypatch
):
    """The commit in hand is stored; the next is left for a slice with time."""
    clock = {"now": 0.0}

    def extract(patch, additions):
        clock["now"] += 96  # of 100: less than the 5 s reserve is left
        return FileSignals("extracted", ("backward",)), 0.1

    monkeypatch.setattr(signal_store, "timed_extract", extract)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("a.py"), entry("a2.py")], [entry("b.py")]])
    run = {"settings": on(), "slice_seconds": 100, "monotonic": lambda: clock["now"]}

    first = await _run(fake, session_factory, job, **run)

    assert first.status == "sliced" and clock["now"] < 100
    assert [c.files_status for c in await _commits(session_factory, owner)] == [
        "complete",
        "pending",
    ]
    assert sum(fake.detail_requests().values()) == 1
    rows = await signals(session_factory, owner)
    assert {path: row.status for path, row in rows.items()} == {
        "a.py": "extracted",
        "a2.py": "budget_skipped",
    }

    clock["now"] = 0.0
    await _run(fake, session_factory, job, **run)
    assert "b.py" in await signals(session_factory, owner)
    assert set(fake.detail_requests().values()) == {1}


async def test_scans_and_pauses_stay_inside_the_slice(session_factory, monkeypatch):
    """No scan starts with less than the reserve left; no pause outlasts it."""
    clock = {"now": 0.0}
    starts, pauses = [], []

    def extract(patch, additions):
        starts.append(100 - clock["now"])
        clock["now"] += 0.8
        return FileSignals("extracted"), 0.8

    async def sleep(seconds):
        pauses.append((seconds, 100 - clock["now"]))
        clock["now"] += seconds

    monkeypatch.setattr(signal_store, "timed_extract", extract)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    store = _store(
        session_factory,
        job,
        owner,
        time_left=lambda: 100 - clock["now"],
        sleep=sleep,
    )
    clock["now"] = 92.0
    scan = await store.scan(1, [entry(f"{x}.py") for x in "abcdef"])

    assert [round(s, 1) for s in starts] == [8.0, 6.4]
    assert all(pause == 0.8 and pause <= left for pause, left in pauses)
    assert [f.status for f, _ in scan.files.values()] == ["extracted"] * 2 + [
        "budget_skipped"
    ] * 4
    assert store.needs_new_slice()
    clock["now"] = 99.9
    assert (await store.scan(1, [entry("g.py")])).used_ms == 0


# --- comparison with the head ------------------------------------------------

OTHER = "import torch\noptimizer.step()"


def _tree_fake() -> FakeGitHub:
    fake = fake_with(
        [
            [
                entry("same.py"),
                entry("changed.py", OTHER),
                entry("old_name.py", "import torch\nx = 1"),
                entry("copied.py", "import torch\ny = 2"),
                entry("into_tests.py", "import torch\nz = 3"),
                entry("gone.py", "import torch\nw = 4"),
                entry("plain.py", "x = 1"),
            ]
        ]
    )
    fake.files_by_repo = {
        REPO: {
            "same.py": TRAIN,
            "changed.py": OTHER + "\n# edited",
            "new_name.py": "import torch\nx = 1",
            "copy1.py": "import torch\ny = 2",
            "tests/copy2.py": "import torch\ny = 2",
            "tests/moved.py": "import torch\nz = 3",
            "plain.py": "x = 1",
        }
    }
    return fake


STATES = {
    "same.py": "same",
    "changed.py": "changed",
    "old_name.py": "moved",
    "copied.py": "not_present",  # two files have its contents
    "into_tests.py": "not_present",  # its contents are only in a test
    "gone.py": "not_present",
    "plain.py": None,  # has no codes: nothing to compare
}


async def _states(session_factory, owner: int) -> dict:
    return {p: r.head_state for p, r in (await signals(session_factory, owner)).items()}


async def _again(fake, session_factory, owner, hours: int, settings=None, **kwargs):
    return await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        settings=settings or on(),
        now=NOW + timedelta(hours=hours),
        **kwargs,
    )


async def test_head_states_and_their_renewal(session_factory):
    owner = await _owner(session_factory)
    fake = _tree_fake()
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    assert await _states(session_factory, owner) == STATES
    manifests_head, signals_head, checked = await check(session_factory, owner)
    assert manifests_head == signals_head and checked == NOW

    fake.requests.clear()
    await _again(fake, session_factory, owner, 1)
    assert not [r for r in fake.requests if "/git/" in r]  # no tree fetched
    head, signals_head, checked = await check(session_factory, owner)
    assert head == signals_head and checked == NOW + timedelta(hours=1)

    # The next push restores one file and removes another.
    fake.heads[REPO] = "e" * 40
    fake.files_by_repo[REPO] |= {"gone.py": "import torch\nw = 4"}
    del fake.files_by_repo[REPO]["same.py"]
    await _again(fake, session_factory, owner, 2)
    assert await _states(session_factory, owner) == STATES | {
        "gone.py": "same",
        "same.py": "not_present",
    }
    assert (await check(session_factory, owner))[:2] == ("e" * 40, "e" * 40)


async def test_a_truncated_tree_is_unknown(session_factory):
    owner = await _owner(session_factory)
    fake = _tree_fake()
    fake.truncated_trees = {REPO}
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    assert set((await _states(session_factory, owner)).values()) == {None}
    head, signals_head, checked = await check(session_factory, owner)
    assert head is not None and (signals_head, checked) == (None, None)


@pytest.mark.parametrize("status", [404, 503])
async def test_an_unreadable_tree_withdraws_the_earlier_check(session_factory, status):
    owner = await _owner(session_factory)
    fake = _tree_fake()
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    first = (await check(session_factory, owner))[0]
    fake.heads[REPO] = "e" * 40
    fake.fail[f"/repos/{REPO}/git/trees/{'e' * 40}"] = [status] * 9
    await _again(fake, session_factory, owner, 1)
    assert await check(session_factory, owner) == (first, first, None)


async def test_an_interrupted_pass_withdraws_the_check_until_it_finishes(
    session_factory, monkeypatch
):
    from app.services.deep.manifests import RepositoryManifestIngestor

    owner = await _owner(session_factory)
    fake = _tree_fake()
    fake.files_by_repo[REPO]["requirements.txt"] = "torch\n"
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    first = (await check(session_factory, owner))[0]
    fake.heads[REPO] = "e" * 40
    real = RepositoryManifestIngestor._finish

    async def crash(*_args, **_kwargs):
        raise RuntimeError("process died before the tree was finished")

    monkeypatch.setattr(RepositoryManifestIngestor, "_finish", crash)
    with pytest.raises(RuntimeError):
        await _again(fake, session_factory, owner, 1)
    assert await check(session_factory, owner) == (first, first, None)

    monkeypatch.setattr(RepositoryManifestIngestor, "_finish", real)
    await _again(fake, session_factory, owner, 2)
    head, signals_head, checked = await check(session_factory, owner)
    assert head == signals_head == "e" * 40 and checked == NOW + timedelta(hours=2)


async def test_the_comparison_is_saved_with_the_head_or_not_at_all(
    session_factory, monkeypatch
):
    """The transaction that stores both fails at its end: neither is stored."""
    owner = await _owner(session_factory)
    fake = _tree_fake()
    real = SignalStore.compare

    async def compare(self, session, *args):
        await real(self, session, *args)
        raise RuntimeError("died before commit")

    monkeypatch.setattr(SignalStore, "compare", compare)
    with pytest.raises(RuntimeError):
        await _run(
            fake, session_factory, await _job(session_factory, owner), settings=on()
        )
    assert await check(session_factory, owner) == (None, None, None)
    assert set((await _states(session_factory, owner)).values()) == {None}


async def test_enabled_later_nothing_is_known_until_the_head_moves(session_factory):
    owner = await _owner(session_factory)
    fake = _tree_fake()
    await _run(fake, session_factory, await _job(session_factory, owner))
    fake.requests.clear()
    await _again(fake, session_factory, owner, 1)
    assert not [r for r in fake.requests if "/git/" in r]
    assert (await check(session_factory, owner))[1:] == (None, None)
    assert await signals(session_factory, owner) == {}  # no backfill


async def test_signals_added_after_the_comparison_are_unknown(session_factory):
    """A backdated commit arrives while the head stays where it was."""
    owner = await _owner(session_factory)
    fake = _tree_fake()
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    late = make_commit(REPO, 95, NOW - timedelta(hours=1))
    head = fake.commits[REPO][0]["sha"]
    fake.commits[REPO].append(late)
    fake.patched[late["sha"]] = [entry("late.py")]
    fake.heads[REPO] = (await check(session_factory, owner))[0]
    assert fake.heads[REPO] == head
    fake.repos[0]["pushed_at"] = (NOW + timedelta(minutes=5)).isoformat()
    await _again(fake, session_factory, owner, 1)
    states = await _states(session_factory, owner)
    assert states.pop("late.py") is None and states == STATES
