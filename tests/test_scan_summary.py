"""The scan summary: one log line per deep-sync slice with code signals on.

The counters are checked against what the real scanner stored in PostgreSQL,
every way a slice can end is taken, and the output is read as production would
write it. ``tests/test_deep_signals.py`` covers the scanning itself.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import subprocess
import sys
import threading
from collections import Counter
from pathlib import Path

import pytest
from app.config import Settings
from app.main import create_app
from app.models import CommitFileSignals, Developer, SyncJob
from app.services.deep import code_signals, scan_summary, service, signal_store
from app.services.deep.code_signals import FileSignals
from app.services.deep.rate_budget import BudgetPolicy, BudgetRegistry
from app.services.deep.scan_summary import (
    RETURNED,
    ScanCounts,
    install_output,
    log_summary,
    remove_output,
)
from app.services.deep.service import DeepSyncService
from app.services.deep.signal_store import JOB_BUDGET_MS, SignalStore
from app.services.jobs import INTERRUPTED_MESSAGE, IngestionJobWorker
from sqlalchemy import select, text, update
from tests import deep_fakes
from tests.conftest import TEST_DATABASE_URL
from tests.deep_fakes import NOW
from tests.test_deep_commits import REPO, _commits, _job, _nosleep, _owner, _run
from tests.test_deep_signals import (
    CRASH,
    UNFINISHED,
    _no_pacing,  # noqa: F401  (autouse here too)
    charge,
    entry,
    fake_with,
    on,
    signals,
    sweep_crashed,
    takes,
)

ROOT = Path(__file__).resolve().parent.parent
LOGGER = logging.getLogger(scan_summary.LOGGER_NAME)

FIELDS = {
    "v": int,
    "result": str,
    "outcome": str,
    "scan_stop": str,
    "stopped_here": bool,
    "commits": {"eligible", "scanned", "unreadable", "skipped", "unfinished"},
    "files": {
        "eligible",
        "attempted",
        "scanned",
        "unreadable",
        "failed",
        "skipped",
        "unfinished",
    },
    "skipped_by": {"commit_size", "commit_time", "job_stopped", "slice_time"},
    "scan_ms": float,
    "avg_commit_ms": float | None,
    "slowest_file_ms": float,
    "errors": {"scan", "budget", "save", "compare"},
}
WORDS = {
    "result": {
        "normal",
        "budget_exhausted",
        "interrupted",
        "limit_breach",
        "failure",
    },
    "outcome": {"completed", "sliced", "paused", "interrupted", "error"},
    "scan_stop": {"none", "budget_exhausted", "slow_file", "unfinished"},
}


def checked(event: dict) -> dict:
    """The fields are the listed ones, and every file and commit is counted once."""
    assert list(event) == list(FIELDS)
    for name, kind in FIELDS.items():
        if isinstance(kind, set):
            assert set(event[name]) == kind
            assert all(type(n) is int and n >= 0 for n in event[name].values())
        else:
            assert isinstance(event[name], kind), name
    assert all(event[name] in words for name, words in WORDS.items())
    files, commits = event["files"], event["commits"]
    returned = files["scanned"] + files["unreadable"] + files["failed"]
    assert files["eligible"] == returned + files["skipped"] + files["unfinished"]
    assert files["attempted"] - returned in (0, 1)
    assert files["attempted"] - returned <= files["unfinished"]
    assert files["skipped"] == sum(event["skipped_by"].values())
    assert commits["eligible"] == sum(commits.values()) - commits["eligible"]
    assert commits["scanned"] <= files["scanned"]
    assert (event["avg_commit_ms"] is None) == (commits["scanned"] == 0)
    return event


class Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.raw: list[str] = []
        self.events: list[tuple[str, dict]] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        name, _, body = message.partition(" ")
        assert name == "code_signals_scan"
        self.raw.append(message)
        self.events.append((record.levelname, checked(json.loads(body))))

    def one(self) -> tuple[str, dict]:
        (line,) = self.events
        self.events.clear()
        return line


@pytest.fixture
def lines():
    handler, before = Lines(), (LOGGER.level, LOGGER.propagate)
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
    yield handler
    LOGGER.removeHandler(handler)
    LOGGER.setLevel(before[0])
    LOGGER.propagate = before[1]


def nonzero(counts: dict) -> dict:
    return {k: n for k, n in counts.items() if n}


# --- counting ----------------------------------------------------------------


def test_every_status_has_one_count():
    """A new status fails here until it is given one."""
    statuses = {v for k, v in vars(code_signals).items() if k.startswith("STATUS_")}
    allowed = next(
        str(c.sqltext)
        for c in CommitFileSignals.__table__.constraints
        if c.name == "ck_commit_file_signals_status"
    )
    assert statuses == {s for s in allowed.split("'")[1::2]}
    # The scanner never returns this one: it is for files it was not given.
    assert statuses - set(RETURNED) == {code_signals.STATUS_BUDGET}
    assert set(RETURNED.values()) == {"scanned", "unreadable", "failed"}


MIXED = [
    entry("ok.py"),
    entry("ok.py", "import numpy"),  # the same path again: the first one counts
    entry("bad.py", "BOOM"),
    entry("no_patch.py", patch=None, additions=3),
    entry("part.py", additions=99),
    entry("big.py", "\n".join(["x = 1"] * 1600)),
    entry("moved.py", patch=None, additions=0, status="renamed"),
    entry("test_x.py"),
    entry("notes.md"),
    {"filename": None},
    "not a file",
]
MANY = [entry(f"m{i}.py") for i in range(103)]


@pytest.fixture
def boom(monkeypatch):
    """The scanner fails on a file that says so."""
    real = code_signals.Scan

    def scan(added):
        if "BOOM" in added:
            raise ValueError
        return real(added)

    monkeypatch.setattr(code_signals, "Scan", scan)


async def test_counts_are_what_was_stored(session_factory, lines, boom):
    owner = await _owner(session_factory)
    fake = fake_with([MIXED, MANY, [entry("notes.md")]])
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    level, event = lines.one()
    rows = Counter(r.status for r in (await signals(session_factory, owner)).values())
    assert rows == {
        "extracted": 102,
        "no_patch": 1,
        "incomplete_patch": 1,
        "oversized": 1,
        "failed": 1,
        "budget_skipped": 3,
    }
    assert nonzero(event["files"]) == {
        "eligible": 109,
        "attempted": 106,
        "scanned": 102,
        "unreadable": 3,
        "failed": 1,
        "skipped": 3,
    }
    assert nonzero(event["skipped_by"]) == {"commit_size": 3}
    assert nonzero(event["commits"]) == {"eligible": 2, "scanned": 2}
    assert (level, event["result"], event["outcome"]) == ("INFO", "normal", "completed")
    assert (event["scan_stop"], event["stopped_here"]) == ("none", False)
    assert event["scan_ms"] > 0 and nonzero(event["errors"]) == {}


async def test_a_slice_without_python_logs_zeros(session_factory, lines):
    owner = await _owner(session_factory)
    fake = fake_with([[entry("notes.md")]])
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    level, event = lines.one()
    assert (level, event["result"], event["avg_commit_ms"]) == ("INFO", "normal", None)
    for group in ("commits", "files", "skipped_by", "errors"):
        assert nonzero(event[group]) == {}


async def test_a_commit_github_gave_in_part_is_not_counted(session_factory, lines):
    owner = await _owner(session_factory)
    fake = fake_with([[entry("a.py")], []])
    sha = fake.commits[REPO][1]["sha"]
    del fake.patched[sha]
    fake.files[sha] = 301
    fake.fail_pages[(f"/repos/{REPO}/commits/{sha}", 2)] = [404]
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    assert lines.one()[1]["commits"]["eligible"] == 1


async def test_a_commit_scanned_but_not_stored_is_counted(session_factory, lines):
    """Over the repository's row limit: it stays pending and is scanned again."""
    owner = await _owner(session_factory)
    settings = on().model_copy(update={"deep_file_rows_per_repo_run": 50})
    fake = fake_with([[entry("a.py")], MANY])
    await _run(
        fake, session_factory, await _job(session_factory, owner), settings=settings
    )
    assert lines.one()[1]["files"]["scanned"] == 101
    assert len(await signals(session_factory, owner)) == 1
    states = [c.files_status for c in await _commits(session_factory, owner)]
    assert sorted(states) == ["complete", "pending"]


FAILURES = {
    # broken: (errors, scan_stop, files, saved reason)
    "list": (
        {"scan": 1, "compare": 1},  # the comparison lists the files too
        "none",
        {"eligible": 1, "attempted": 1, "scanned": 1},  # the other commit's
        None,
    ),
    "reserve": ({"scan": 2}, "none", {"eligible": 3, "unfinished": 3}, None),
    "scan": (
        {"scan": 1},
        "unfinished",
        {"eligible": 3, "attempted": 1, "skipped": 1, "unfinished": 2},
        "unfinished_scan",
    ),
    "settle": (
        {"budget": 1},
        "slow_file",  # what happened; the job kept the mark of the scan
        {"eligible": 3, "attempted": 1, "scanned": 1, "skipped": 2},
        "unfinished_scan",
    ),
    "save": ({"save": 2}, "none", {"eligible": 3, "attempted": 3, "scanned": 3}, None),
    "compare": (
        {"compare": 1},
        "none",
        {"eligible": 3, "attempted": 3, "scanned": 3},
        None,
    ),
}


@pytest.mark.parametrize("broken", FAILURES)
async def test_failures_of_signals_are_errors(
    session_factory, monkeypatch, lines, broken
):
    if broken == "list":
        real = signal_store.eligible

        def listing(path):
            if path == "a.py":
                raise ValueError
            return real(path)

        monkeypatch.setattr(signal_store, "eligible", listing)
    elif broken == "reserve":
        monkeypatch.setattr(signal_store, "JOB_BUDGET_MS", 2**40)
    elif broken == "scan":

        def explode(*_):
            raise MemoryError

        monkeypatch.setattr(signal_store, "timed_extract", explode)
    elif broken == "settle":
        monkeypatch.setattr(signal_store, "STOP_SLOW_FILE", "x" * 17)
        monkeypatch.setitem(scan_summary.STOPS, "x" * 17, "slow_file")
        takes(monkeypatch, 1.5)
    elif broken == "save":
        monkeypatch.setattr(signal_store, "EXTRACTOR_VERSION", 99_999)
    else:
        monkeypatch.setattr(signal_store, "_head_state", lambda *_: "bogus")
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    entries = [[entry("a.py"), entry("b.py")], [entry("c.py")]]
    fake = fake_with(entries)
    fake.files_by_repo = {REPO: {"a.py": "x"}}

    assert (await _run(fake, session_factory, job, settings=on())).status == "completed"

    level, event = lines.one()
    errors, stop, files, saved = FAILURES[broken]
    assert (level, event["result"], event["outcome"]) == (
        "ERROR",
        "failure",
        "completed",
    )
    assert nonzero(event["errors"]) == errors
    assert event["scan_stop"] == stop
    assert nonzero(event["files"]) == files
    assert (await charge(session_factory, job))[1] == saved


def test_the_accounts_hold_for_any_order_of_events():
    """Commits that end by themselves, with an error or cancelled."""
    rng = random.Random(3)
    for _ in range(2_000):
        counts = ScanCounts()
        for _ in range(rng.randint(0, 5)):
            files = rng.randint(1, 6)
            try:
                with counts.commit(files):
                    for _ in range(files):
                        step = rng.random()
                        if step < 0.1:
                            counts.skip_rest(rng.choice(scan_summary.SKIPS))
                            break
                        if step < 0.2:
                            counts.skip("commit_size")
                            continue
                        if step < 0.23:
                            raise rng.choice([OSError, asyncio.CancelledError])
                        counts.attempt()
                        if step < 0.26:
                            raise rng.choice([OSError, asyncio.CancelledError])
                        counts.returned(rng.choice(list(RETURNED)), rng.random())
            except OSError:
                continue
            except asyncio.CancelledError:
                break  # ends the slice
            finally:
                in_flight = counts.files["attempted"] - sum(
                    counts.files[k] for k in ("scanned", "unreadable", "failed")
                )
            if in_flight:
                break
        files, commits = counts.files, counts.commits
        assert files["eligible"] == sum(
            files[k] for k in files if k not in ("eligible", "attempted")
        )
        assert commits["eligible"] == sum(commits.values()) - commits["eligible"]


# --- why scanning stopped ----------------------------------------------------


async def test_an_exhausted_budget_is_reported_also_by_the_last_commit(
    session_factory, monkeypatch, lines
):
    monkeypatch.setattr(signal_store, "JOB_BUDGET_MS", 200)
    takes(monkeypatch, 0.1)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    one = [entry("a.py"), entry("b.py"), entry("c.py")]
    await _run(fake_with([one]), session_factory, job, settings=on())
    level, event = lines.one()
    # The job says so only when the next scan asks for time.
    assert await charge(session_factory, job) == (200, None)
    assert (level, event["result"]) == ("INFO", "budget_exhausted")
    assert (event["scan_stop"], event["stopped_here"]) == ("budget_exhausted", True)
    assert nonzero(event["files"]) == {
        "eligible": 3,
        "attempted": 2,
        "scanned": 2,
        "skipped": 1,
    }
    assert nonzero(event["skipped_by"]) == {"job_stopped": 1}
    assert (event["scan_ms"], event["avg_commit_ms"]) == (200.0, 200.0)


async def test_a_commits_own_limit_does_not_stop_the_job(
    session_factory, monkeypatch, lines
):
    monkeypatch.setattr(signal_store, "COMMIT_BUDGET_MS", 200)
    takes(monkeypatch, 0.1)
    owner = await _owner(session_factory)
    fake = fake_with([[entry(f"{x}.py") for x in "abcd"], [entry("e.py")]])
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    _, event = lines.one()
    assert (event["result"], event["scan_stop"]) == ("normal", "none")
    assert nonzero(event["skipped_by"]) == {"commit_time": 2}
    assert event["commits"]["scanned"] == 2


async def test_a_slow_file_is_a_breach_once(session_factory, monkeypatch, lines):
    """The next slice finds scanning stopped, and warns no more."""
    takes(monkeypatch, 1.2)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("a.py"), entry("b.py")], [entry("c.py")]])
    await _run(fake, session_factory, job, settings=on())
    level, event = lines.one()
    assert (level, event["result"], event["outcome"]) == (
        "WARNING",
        "limit_breach",
        "completed",
    )
    assert (event["scan_stop"], event["stopped_here"]) == ("slow_file", True)
    assert event["slowest_file_ms"] == 1200.0
    assert nonzero(event["skipped_by"]) == {"job_stopped": 2}
    assert nonzero(event["commits"]) == {"eligible": 2, "scanned": 1, "skipped": 1}


@pytest.mark.parametrize(
    ("saved", "shown", "result"),
    [
        ("job_budget", "budget_exhausted", "budget_exhausted"),
        ("slow_file", "slow_file", "normal"),
        ("unfinished_scan", "unfinished", "normal"),
    ],
)
async def test_an_earlier_stop_is_named_without_a_warning(
    session_factory, lines, saved, shown, result
):
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(SyncJob)
            .where(SyncJob.id == job)
            .values(signals_charged_ms=JOB_BUDGET_MS, signals_stopped_reason=saved)
        )
    await _run(fake_with([[entry("a.py")]]), session_factory, job, settings=on())
    level, event = lines.one()
    assert (level, event["result"]) == ("INFO", result)
    assert (event["scan_stop"], event["stopped_here"]) == (shown, False)
    assert nonzero(event["files"]) == {"eligible": 1, "skipped": 1}
    assert (await charge(session_factory, job))[1] == saved  # as it was


# --- result and level --------------------------------------------------------


def counts_of(*commits: float) -> ScanCounts:
    counts = ScanCounts()
    for seconds in commits:
        with counts.commit(1):
            counts.attempt()
            counts.returned("extracted", seconds)
    return counts


@pytest.mark.parametrize("commits", [1, 2, 19, 20, 200])
def test_an_average_over_the_limit_is_a_breach_for_any_number(commits):
    level, event = counts_of(*[0.25] * commits).event("completed")
    assert (level, event["result"]) == (logging.INFO, "normal")
    assert event["avg_commit_ms"] == 250.0
    level, event = counts_of(*[0.251] * commits).event("completed")
    assert (level, event["result"]) == (logging.WARNING, "limit_breach")
    assert event["avg_commit_ms"] == 251.0
    assert checked(event)["commits"]["scanned"] == commits


def add(counts: ScanCounts, *files: tuple[str, float]) -> None:
    with counts.commit(len(files)):
        for status, seconds in files:
            counts.attempt()
            counts.returned(status, seconds)


NOT_EXTRACTED = sorted(set(RETURNED) - {"extracted"})


@pytest.mark.parametrize("status", NOT_EXTRACTED)
@pytest.mark.parametrize("others", [1, 50])
def test_commits_without_an_extracted_file_do_not_hide_a_breach(status, others):
    counts = counts_of(0.4)
    for _ in range(others):
        add(counts, (status, 0.0), (status, 0.0))
    level, event = counts.event("completed")
    assert (level, event["result"]) == (logging.WARNING, "limit_breach")
    assert checked(event)["avg_commit_ms"] == 400.0
    assert nonzero(event["commits"]) == {
        "eligible": others + 1,
        "scanned": 1,
        "unreadable": others,
    }


@pytest.mark.parametrize("status", NOT_EXTRACTED)
def test_the_time_of_work_that_extracted_nothing_only_raises_the_average(status):
    """At the limit without it, over the limit with it."""
    counts = counts_of(0.25)
    add(counts, (status, 0.0))
    assert counts.event("completed")[1]["result"] == "normal"
    add(counts, (status, 0.001))
    level, event = counts.event("completed")
    assert (level, event["result"]) == (logging.WARNING, "limit_breach")
    assert checked(event)["avg_commit_ms"] == 251.0


def test_one_extracted_file_makes_a_commit_scanned():
    counts = ScanCounts()
    add(counts, ("failed", 0.1), ("extracted", 0.1), ("no_patch", 0.0))
    event = checked(counts.event("completed")[1])
    assert nonzero(event["commits"]) == {"eligible": 1, "scanned": 1}
    assert event["avg_commit_ms"] == 200.0


@pytest.mark.parametrize("status", NOT_EXTRACTED)
def test_without_a_scanned_commit_there_is_no_average(status):
    """The time stays visible in the other fields."""
    counts = ScanCounts()
    add(counts, (status, 0.4))
    with counts.commit(1):
        counts.skip_rest("slice_time")
    level, event = counts.event("completed")
    assert (level, event["result"]) == (logging.INFO, "normal")
    assert checked(event)["avg_commit_ms"] is None
    assert (event["scan_ms"], event["slowest_file_ms"]) == (400.0, 400.0)
    assert nonzero(event["commits"]) == {"eligible": 2, "unreadable": 1, "skipped": 1}


async def test_an_unreadable_commit_is_counted_as_one(
    session_factory, monkeypatch, lines
):
    """Through the real scanner and database, next to a slow commit."""
    real = signal_store.timed_extract
    monkeypatch.setattr(
        signal_store,
        "timed_extract",
        lambda patch, additions: (
            real(patch, additions)[0],
            0.0 if patch is None else 0.4,
        ),
    )
    owner = await _owner(session_factory)
    fake = fake_with([[entry("a.py")], [entry("b.py", patch=None, additions=3)]])
    await _run(fake, session_factory, await _job(session_factory, owner), settings=on())
    level, event = lines.one()
    rows = await signals(session_factory, owner)
    assert (rows["a.py"].status, rows["b.py"].status) == ("extracted", "no_patch")
    assert nonzero(event["commits"]) == {"eligible": 2, "scanned": 1, "unreadable": 1}
    assert (level, event["result"]) == ("WARNING", "limit_breach")
    assert event["avg_commit_ms"] == 400.0


def test_skipped_and_unfinished_commits_are_not_in_the_average():
    counts = counts_of(0.1)
    with counts.commit(2):
        counts.skip_rest("slice_time")
    with pytest.raises(OSError), counts.commit(2):
        counts.attempt()
        counts.returned("extracted", 0.9)
        raise OSError
    event = checked(counts.event("completed")[1])
    assert (event["avg_commit_ms"], event["scan_ms"]) == (100.0, 1000.0)


@pytest.mark.parametrize(
    ("outcome", "stop", "here", "error", "expected"),
    [
        ("completed", None, False, False, ("INFO", "normal")),
        ("sliced", None, False, False, ("INFO", "normal")),
        ("paused", None, False, False, ("INFO", "normal")),
        ("completed", "job_budget", True, False, ("INFO", "budget_exhausted")),
        ("interrupted", None, False, False, ("INFO", "interrupted")),
        ("interrupted", "job_budget", True, False, ("INFO", "interrupted")),
        ("interrupted", "unfinished_scan", False, False, ("INFO", "interrupted")),
        ("interrupted", "unfinished_scan", True, False, ("WARNING", "interrupted")),
        ("interrupted", "slow_file", True, False, ("WARNING", "limit_breach")),
        ("sliced", "slow_file", True, False, ("WARNING", "limit_breach")),
        ("error", None, False, False, ("ERROR", "failure")),
        ("completed", None, False, True, ("ERROR", "failure")),
        ("completed", "slow_file", True, True, ("ERROR", "failure")),
    ],
)
def test_levels(outcome, stop, here, error, expected):
    counts = counts_of(0.01)
    if stop:
        counts.stopped(stop, here=here)
    if error:
        counts.failed("save")
    level, event = counts.event(outcome)
    assert (logging.getLevelName(level), event["result"]) == expected
    checked(event)


# --- how a slice ends --------------------------------------------------------


async def test_sliced_and_paused_are_not_completed(session_factory, monkeypatch, lines):
    clock = {"now": 0.0}

    def extract(_patch, _additions):
        clock["now"] += 96
        return FileSignals("extracted"), 0.1

    monkeypatch.setattr(signal_store, "timed_extract", extract)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("a.py"), entry("a2.py")], [entry("b.py")]])
    # Of 100 seconds: too little is left for the second file, or the next commit.
    run = {"settings": on(), "slice_seconds": 100, "monotonic": lambda: clock["now"]}
    outcome = await _run(fake, session_factory, job, **run)
    _, event = lines.one()
    assert outcome.status == event["outcome"] == "sliced"
    assert nonzero(event["skipped_by"]) == {"slice_time": 1}

    clock["now"] = 0.0
    fake.fail["/rate_limit"] = [503]
    sha = fake.commits[REPO][1]["sha"]
    fake.fail[f"/repos/{REPO}/commits/{sha}"] = [429]
    outcome = await _run(fake, session_factory, job, settings=on())
    _, event = lines.one()
    assert outcome.status == event["outcome"] == "paused"


class Boom(Exception):
    pass


async def test_an_exception_is_an_error_and_goes_on(
    session_factory, monkeypatch, lines
):
    async def explode(*_):
        raise Boom

    monkeypatch.setattr(DeepSyncService, "_incomplete", explode)
    owner = await _owner(session_factory)
    with pytest.raises(Boom):
        await _run(
            fake_with([[entry("a.py")]]),
            session_factory,
            await _job(session_factory, owner),
            settings=on(),
        )
    level, event = lines.one()
    assert (level, event["result"], event["outcome"]) == ("ERROR", "failure", "error")
    assert event["files"]["scanned"] == 1


async def test_a_failure_before_the_slice_logs_nothing(
    session_factory, monkeypatch, lines
):
    def explode(*_a, **_k):
        raise Boom

    monkeypatch.setattr(service, "SignalStore", explode)
    owner = await _owner(session_factory)
    with pytest.raises(Boom):
        await _run(
            fake_with([[]]),
            session_factory,
            await _job(session_factory, owner),
            settings=on(),
        )
    assert lines.events == []


CANCELLED = {
    # where: (files, scanned commits, saved charge, scan_stop)
    "_reserve": ({"eligible": 2, "unfinished": 2}, 0, (None, None), "unfinished"),
    "scan": (
        {"eligible": 2, "attempted": 1, "unfinished": 2},
        0,
        UNFINISHED,
        "unfinished",
    ),
    "_sleep": (
        {"eligible": 2, "attempted": 1, "scanned": 1, "unfinished": 1},
        0,
        UNFINISHED,
        "unfinished",
    ),
    "_settle": (
        {"eligible": 2, "attempted": 2, "scanned": 2},
        1,
        UNFINISHED,
        "unfinished",
    ),
    "save": ({"eligible": 2, "attempted": 2, "scanned": 2}, 1, (2, None), "none"),
}


@pytest.mark.parametrize("where", CANCELLED)
async def test_a_cancelled_slice_is_interrupted(
    session_factory, monkeypatch, lines, where
):
    reached, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    async def stall(*_a, **_k):
        reached.set()
        await asyncio.sleep(60)

    def extract(_patch, _additions):
        if where == "scan":
            loop.call_soon_threadsafe(reached.set)
            release.wait(10)
        return FileSignals("extracted"), 0.001

    monkeypatch.setattr(signal_store, "timed_extract", extract)
    if where != "scan":
        real = SignalStore.__init__

        def init(self, *args, **kwargs):
            real(self, *args, **kwargs)
            setattr(self, where, stall)

        monkeypatch.setattr(SignalStore, "__init__", init)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("a.py"), entry("b.py")]])
    task = asyncio.create_task(_run(fake, session_factory, job, settings=on()))
    await asyncio.wait_for(reached.wait(), 20)
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    files, scanned, saved, stop = CANCELLED[where]
    level, event = lines.one()
    assert (event["result"], event["outcome"]) == ("interrupted", "interrupted")
    assert level == ("INFO" if where == "save" else "WARNING")
    assert event["scan_stop"] == stop
    assert nonzero(event["files"]) == files
    assert event["commits"]["scanned"] == scanned
    assert await charge(session_factory, job) == saved


async def _worker(session_factory, fake, owner: int, job: str, timeout: float):
    """The real worker and deep service, for a queued job, on the fake GitHub."""
    async with session_factory() as session, session.begin():
        await session.execute(
            update(Developer)
            .where(Developer.id == owner)
            .values(github_token="planted-token")
        )
        await session.execute(
            update(SyncJob)
            .where(SyncJob.id == job)
            .values(status="queued", use_token=True, started_at=None)
        )
        github_id = await session.scalar(
            select(Developer.github_id).where(Developer.id == owner)
        )
    settings = on().model_copy(
        update={
            "deep_sync_enabled": True,
            "deep_sync_allowed_github_ids": str(github_id),
        }
    )
    client = fake.client(settings)
    budgets = BudgetRegistry(
        BudgetPolicy.from_settings(settings),
        sleep=_nosleep,
        clock=lambda: NOW.timestamp(),
        jitter=lambda: 2.0,
    )
    return IngestionJobWorker(
        session_factory,
        client,
        concurrency=1,
        queued_min_age_seconds=0,
        job_timeout_seconds=timeout,
        settings=settings,
        deep_service=DeepSyncService(
            client, session_factory, settings, budgets, now=lambda: NOW
        ),
    )


async def _status(session_factory, job: str) -> tuple:
    async with session_factory() as session:
        row = await session.get(SyncJob, job)
        return row.status, row.error_message


@pytest.mark.parametrize("ending", ["success", "timeout", "shutdown"])
async def test_the_worker_ends_jobs_as_before(
    session_factory, monkeypatch, lines, ending
):
    started, release = threading.Event(), threading.Event()

    def extract(_patch, _additions):
        started.set()
        if ending != "success":
            release.wait(20)
        return FileSignals("extracted"), 0.001

    monkeypatch.setattr(signal_store, "timed_extract", extract)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("a.py")]])
    worker = await _worker(session_factory, fake, owner, job, 100)
    if ending == "timeout":
        real_wait_for = asyncio.wait_for

        async def wait_for(run, timeout):
            """The job's 100 s run out once it scans, however slow its setup."""
            if timeout != 100:
                return await real_wait_for(run, timeout)
            task = asyncio.ensure_future(run)
            while not started.is_set() and not task.done():
                await asyncio.sleep(0.01)
            return await real_wait_for(task, 0.01)

        monkeypatch.setattr(asyncio, "wait_for", wait_for)
    try:
        if ending == "shutdown":
            await worker.start()
            await worker._enqueue(job)
            for _ in range(1_000):
                if started.is_set():
                    break
                await asyncio.sleep(0.02)
            await worker.stop()
        else:
            await worker._process_job(job)
    finally:
        release.set()
    assert started.is_set()
    level, event = lines.one()
    assert (level, event["outcome"], await _status(session_factory, job)) == {
        "success": ("INFO", "completed", ("succeeded", None)),
        "timeout": ("WARNING", "interrupted", ("failed", "timed out after 100s")),
        "shutdown": ("WARNING", "interrupted", ("queued", None)),
    }[ending]


async def test_two_jobs_log_apart(session_factory, lines):
    async def job(name: str, login: str, files: int):
        async with session_factory() as session, session.begin():
            developer = Developer(
                github_id=files + 7_000,
                username=login,
                followers=0,
                following=0,
                public_repos=0,
            )
            session.add(developer)
        store = SignalStore(
            session_factory,
            job_id=await _job(session_factory, developer.id),
            owner_id=developer.id,
            now=NOW,
            time_left=lambda: 1e9,
            reserve=5,
        )
        for i in range(3):
            await store.scan(1, [entry(f"{name}{i}{n}.py") for n in range(files)])
        log_summary(store.counts, "completed")

    await asyncio.gather(job("a", "first", 2), job("b", "second", 5))
    assert sorted(e["files"]["scanned"] for _, e in lines.events) == [6, 15]


# --- a summary that fails ----------------------------------------------------


@pytest.mark.parametrize("ending", ["success", "error", "cancel"])
@pytest.mark.parametrize("broken", ["build", "write", "everything"])
async def test_a_broken_summary_changes_nothing(
    session_factory, monkeypatch, caplog, broken, ending
):
    def explode(*_a, **_k):
        raise RuntimeError("summary")

    if broken == "build":
        monkeypatch.setattr(ScanCounts, "event", explode)
    else:
        monkeypatch.setattr(scan_summary.logger, "log", explode)
    if broken == "everything":
        monkeypatch.setattr(scan_summary._fallback, "warning", explode)
    reached = asyncio.Event()

    async def incomplete(*_):
        if ending == "error":
            raise Boom("original")
        if ending == "cancel":
            reached.set()
            await asyncio.sleep(60)
        return False

    monkeypatch.setattr(DeepSyncService, "_incomplete", incomplete)
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("a.py")]])
    task = asyncio.create_task(_run(fake, session_factory, job, settings=on()))
    if ending == "cancel":
        await asyncio.wait_for(reached.wait(), 20)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif ending == "error":
        with pytest.raises(Boom, match="original"):
            await task
    else:
        assert (await task).status == "completed"
    assert set(await signals(session_factory, owner)) == {"a.py"}
    if broken != "everything":
        assert "summary failed (RuntimeError)" in caplog.text


# --- privacy, and off --------------------------------------------------------


async def test_the_line_identifies_nothing(session_factory, monkeypatch, lines, boom):
    """Also when things fail with errors that quote what they were given."""
    monkeypatch.setattr(signal_store, "EXTRACTOR_VERSION", 99_999)
    monkeypatch.setattr(deep_fakes, "GITHUB_ID", 987_654_321)
    owner = await _owner(session_factory, github_id=987_654_321)
    job = await _job(session_factory, owner)
    fake = fake_with([[entry("secret_dir/planted_path.py"), entry("bad.py", "BOOM")]])
    commit = fake.commits[REPO][0]
    commit["commit"]["message"] = "planted message"
    worker = await _worker(session_factory, fake, owner, job, 100)
    await worker._process_job(job)
    assert lines.one()[1]["errors"]["save"] == 1
    async with session_factory() as session:
        developer = await session.get(Developer, owner)
        repository = await session.scalar(text("SELECT github_id FROM repositories"))
    (line,) = lines.raw
    for planted in (
        "secret_dir",
        "planted",
        ".py",
        "torch",
        "backward",
        "zq_private_marker",
        "ValueError",
        REPO,
        REPO.split("/")[1],
        developer.username,
        str(developer.github_id),
        str(repository),
        job,
        commit["sha"][:7],
    ):
        assert planted.lower() not in line.lower(), planted


async def test_off_there_is_no_summary_counter_or_handler(
    session_factory, monkeypatch, lines
):
    def never(*_a, **_k):
        raise AssertionError("used while off")

    monkeypatch.setattr(ScanCounts, "__init__", never)
    monkeypatch.setattr(service, "log_summary", never)
    owner = await _owner(session_factory)
    settings = on().model_copy(update={"code_signals_enabled": False})
    outcome = await _run(
        fake_with([[entry("a.py")]]),
        session_factory,
        await _job(session_factory, owner),
        settings=settings,
    )
    assert outcome.status == "completed" and lines.events == []


# --- the handler -------------------------------------------------------------

UNTOUCHED = ([], logging.NOTSET, True)


def output_state() -> tuple:
    return list(LOGGER.handlers), LOGGER.level, LOGGER.propagate


def _app(session_factory, enabled: bool):
    return create_app(
        Settings(
            database_url=TEST_DATABASE_URL,
            github_token=None,
            serve_spa=False,
            code_signals_enabled=enabled,
        ),
        session_factory=session_factory,
    )


async def test_the_app_installs_one_handler_and_removes_it(session_factory):
    others = (list(logging.getLogger().handlers), logging.getLogger("trace").level)
    app, second = _app(session_factory, True), _app(session_factory, True)
    assert output_state() == UNTOUCHED  # not by building an app
    in_shutdown = []
    stop = app.state.ingestion_worker.stop

    async def stopping():
        in_shutdown.append(len(LOGGER.handlers))
        await stop()
        in_shutdown.append(len(LOGGER.handlers))

    app.state.ingestion_worker.stop = stopping
    async with second.router.lifespan_context(second):
        async with app.router.lifespan_context(app):
            handlers, level, propagate = output_state()
            assert (len(handlers), level, propagate) == (1, logging.INFO, False)
        assert output_state() == (handlers, level, propagate)  # still in use
    assert in_shutdown == [1, 1]
    assert output_state() == UNTOUCHED
    third = _app(session_factory, True)
    async with third.router.lifespan_context(third):
        assert len(LOGGER.handlers) == 1
    remove_output()  # once too often: nothing to undo
    assert output_state() == UNTOUCHED
    assert others == (
        list(logging.getLogger().handlers),
        logging.getLogger("trace").level,
    )


async def test_off_the_app_installs_no_handler(session_factory):
    app = _app(session_factory, False)
    async with app.router.lifespan_context(app):
        assert output_state() == UNTOUCHED
    assert output_state() == UNTOUCHED


def test_a_stream_that_fails_raises_nothing(monkeypatch):
    class Broken:
        def write(self, _):
            raise BrokenPipeError

        def flush(self):
            raise BrokenPipeError

    monkeypatch.setattr(sys, "stderr", Broken())
    install_output()
    try:
        log_summary(ScanCounts(), "completed")
    finally:
        remove_output()
    assert output_state() == UNTOUCHED


SERVE = """
import asyncio, logging
from app import _loop
_loop.configure_asyncio_policy()
import uvicorn
from app.services.deep.scan_summary import ScanCounts, log_summary
async def main():
    config = uvicorn.Config("app.main:app", host="127.0.0.1", port=0, reload=False)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    from app.main import app
    if app.state.settings.code_signals_enabled:
        slow = ScanCounts()
        slow.stopped("slow_file", here=True)
        log_summary(ScanCounts(), "completed")
        log_summary(slow, "completed")
        log_summary(ScanCounts(), "error")
    logging.getLogger("trace.deep").info("OTHER-INFO")
    logging.getLogger("trace.deep").warning("OTHER-WARNING")
    server.should_exit = True
    await task
asyncio.run(main())
"""


@pytest.mark.parametrize("enabled", [True, False])
def test_the_output_of_a_production_process(enabled):
    """As ``serve.py`` starts it: uvicorn's logging and the real application."""
    done = subprocess.run(
        [sys.executable, "-c", SERVE],
        cwd=ROOT,
        env={
            **os.environ,
            "CODE_SIGNALS_ENABLED": str(enabled).lower(),
            "DATABASE_URL": "postgresql+psycopg://trace:trace@127.0.0.1:1/trace",
            "DEEP_SYNC_ENABLED": "false",
        },
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    output = done.stdout + done.stderr
    found = [line for line in output.splitlines() if "code_signals_scan" in line]
    levels = [line.partition(": code_signals_scan ")[0] for line in found]
    assert levels == (["INFO", "WARNING", "ERROR"] if enabled else [])
    for line in found:
        checked(json.loads(line.partition("code_signals_scan ")[2]))
    assert "OTHER-INFO" not in output and output.count("OTHER-WARNING") == 1


@pytest.mark.parametrize("when", ["never", "during"])
async def test_a_killed_process_logs_no_summary(session_factory, caplog, when):
    """Nothing can run then: the recovery sweep's warning is what is left."""
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    script = (
        "from app.services.deep.scan_summary import install_output\n"
        "install_output()\n" + CRASH
    )
    done = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script, job, when],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=90,
    )
    lines = done.stderr.count("code_signals_scan")
    if when == "never":
        assert (done.returncode, lines) == (0, 1), done.stderr[-2000:]
        return
    assert (done.returncode, lines) == (42, 0), done.stderr[-2000:]
    await sweep_crashed(session_factory, job)
    assert f"job {job} marked failed: {INTERRUPTED_MESSAGE}" in caplog.text
