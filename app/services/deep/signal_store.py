"""Code signals in deep sync (M2.10): scan, charge, store, compare.

Used only while ``CODE_SIGNALS_ENABLED`` is true: ``RunContext.signals`` is
``None`` otherwise and none of this runs. Everything here uses what deep sync
has already fetched and makes no request.

**Time.** Scans run one file at a time on one thread for the whole process, so
two workers never scan at once, and each is followed by a pause as long as the
scan. Both happen inside the slice: no commit is fetched, and no file scanned,
with less than ``reserve`` seconds of it left. A scan that has started cannot
be interrupted; its size limits bound it.

**Budget.** A job may scan for ``JOB_BUDGET_MS`` over all of its slices. Before
a commit's scan, everything the job has left is charged and the job is marked
``unfinished_scan``, and that is committed. Right after the scan the charge is
corrected to the time used and the mark removed. A crash or a cancellation in
between leaves both, so however long the scan ran, no time it used can be
granted again. A crashed job is failed, not resumed: see ``_inherited`` for
which jobs start from the charge of the one before.

**Failures.** Nothing here may fail the commit or the manifests: scanning
catches its errors, and each write has its own savepoint. Logs name the kind of
error only, since a database error's text can quote the values.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import (
    HEAD_CHANGED,
    HEAD_MOVED,
    HEAD_NOT_PRESENT,
    HEAD_SAME,
    JOB_KIND_DEEP,
    CommitFile,
    CommitFileSignals,
    RepositoryStorageUsage,
    RepositorySyncState,
    SyncJob,
)
from app.services.deep.code_signals import (
    EXTRACTOR_VERSION,
    STATUS_BUDGET,
    STATUS_EXTRACTED,
    CommitBudget,
    FileSignals,
    eligible,
    extract_file,
)
from app.services.deep.scan_summary import (
    SKIP_COMMIT_SIZE,
    SKIP_COMMIT_TIME,
    SKIP_JOB_STOPPED,
    SKIP_SLICE_TIME,
    ScanCounts,
)

logger = logging.getLogger("trace.deep.signals")

# Scanning time one deep job may be charged, over all its slices.
JOB_BUDGET_MS = 30_000
# The most one commit may use, checked between its files.
COMMIT_BUDGET_MS = 5_000
# How long after an interrupted job the next one still counts as its replacement.
REPLACEMENT_WINDOW = timedelta(hours=24)
# A file that takes longer ends scanning for the job.
SLOW_FILE_SECONDS = 1.0
# Slice time that must be left to start a scan (or 5% of a short slice, so
# that every slice can still do some work).
SLICE_RESERVE_SECONDS = 5.0
SLICE_RESERVE_SHARE = 0.05

STOP_JOB_BUDGET = "job_budget"
STOP_SLOW_FILE = "slow_file"
# Set while a scan runs; what is left of it says that the scan was cut short.
STOP_UNFINISHED = "unfinished_scan"

UPDATE_CHUNK = 5_000
EMPTY_BLOB_SHA = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
_BLOB_SHA = re.compile(r"[0-9a-f]{40}")

_scanner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="code-signals")


def slice_reserve(slice_seconds: float) -> float:
    return min(SLICE_RESERVE_SECONDS, slice_seconds * SLICE_RESERVE_SHARE)


def timed_extract(patch: str | None, additions: int | None):
    """Runs on the scanner thread: the signals and the seconds they took."""
    started = time.perf_counter()
    found = extract_file(patch, additions)
    return found, time.perf_counter() - started


@dataclass
class CommitScan:
    """One commit's signals by path, and what its scan was charged."""

    files: dict[str, tuple[FileSignals, str | None]] = field(default_factory=dict)
    reserved_ms: int = 0
    used_ms: int = 0
    stopped: str | None = None


def _adds_nothing(raw: dict) -> bool:
    """A file without a patch because it adds no line: moved as it was, or empty.

    Zero additions alone do not show it: GitHub also reports them for a new
    file with content whose patch it leaves out.
    """
    if raw.get("additions") != 0 or raw.get("deletions") != 0:
        return False
    return raw.get("status") == "renamed" or raw.get("sha") == EMPTY_BLOB_SHA


def _eligible_files(raw_files: list[Any]) -> dict[str, tuple]:
    """path -> (patch, additions, blob SHA); the first entry of a path wins,
    as in ``parse_changed_files``."""
    found: dict[str, tuple] = {}
    for raw in raw_files:
        if not isinstance(raw, dict):
            continue
        path = raw.get("filename")
        if not isinstance(path, str) or path in found or not eligible(path):
            continue
        patch, additions, sha = raw.get("patch"), raw.get("additions"), raw.get("sha")
        if patch is None and _adds_nothing(raw):
            patch = ""
        found[path] = (
            patch if isinstance(patch, str) else None,
            additions if isinstance(additions, int) else None,
            sha if isinstance(sha, str) and _BLOB_SHA.fullmatch(sha) else None,
        )
    return found


async def _isolated(
    session: AsyncSession,
    what: str,
    repository_id: int,
    work: Callable[[], Awaitable[None]],
) -> bool:
    """Run ``work`` in a savepoint; its failure undoes only itself.

    Returns whether it succeeded.
    """
    # What the caller has pending is not ours: let it fail as it would have.
    await session.flush()
    try:
        async with session.begin_nested():
            await work()
    except Exception as exc:  # noqa: BLE001 - ingestion goes on without it
        _log_failure(what, repository_id, exc)
        return False
    return True


def _log_failure(what: str, repository_id: int, exc: Exception) -> None:
    logger.warning(
        "code signals: %s failed for repository %s (%s)",
        what,
        repository_id,
        type(exc).__name__,
    )


class SignalStore:
    """Code signals of one slice of a deep job."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        job_id: str,
        owner_id: int,
        now: datetime,
        time_left: Callable[[], float],
        reserve: float,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._session_factory = session_factory
        self._job_id = job_id
        self._owner_id = owner_id
        self._now = now
        self._time_left = time_left
        self._reserve_seconds = reserve
        self._sleep = sleep
        self._stopped = False
        # For the slice's log line only: nothing here is decided by it.
        self.counts = ScanCounts()

    # ------------------------------------------------------------------ scan

    def needs_new_slice(self) -> bool:
        """Too little of the slice is left to scan another commit.

        Asked before a commit is fetched, so that its signals are not lost and
        nothing is fetched twice.
        """
        return not self._stopped and self._time_left() < self._reserve_seconds

    async def scan(self, repository_id: int, raw_files: list[Any]) -> CommitScan:
        """Scan a fetched commit's files. Call it outside any transaction."""
        scan = CommitScan()
        try:
            await self._scan(scan, _eligible_files(raw_files))
        except Exception as exc:  # noqa: BLE001 - the commit is stored without
            # How long it ran is not known, so the charge is not corrected.
            _log_failure("scan", repository_id, exc)
            self.counts.failed("scan")
            if scan.reserved_ms:
                self.counts.stopped(STOP_UNFINISHED, here=True)
            self.counts.charging = False
            return scan
        if scan.reserved_ms and scan.used_ms >= scan.reserved_ms:
            self.counts.stopped(STOP_JOB_BUDGET, here=True)
        try:
            await self._settle(scan)
        except Exception as exc:  # noqa: BLE001 - what was reserved stays charged
            _log_failure("budget", repository_id, exc)
            self.counts.failed("budget")
            self.counts.stopped(STOP_UNFINISHED, here=True)
        self.counts.charging = False
        return scan

    async def _scan(self, scan: CommitScan, files: dict[str, tuple]) -> None:
        if not files:
            return
        with self.counts.commit(len(files)):
            await self._scan_files(scan, files)

    async def _scan_files(self, scan: CommitScan, files: dict[str, tuple]) -> None:
        skipped = FileSignals(STATUS_BUDGET)
        scan.files = {path: (skipped, sha) for path, (_, _, sha) in files.items()}
        if not self._stopped:
            self.counts.charging = True
            scan.reserved_ms = await self._reserve()
        budget = CommitBudget()
        allowed = min(scan.reserved_ms, COMMIT_BUDGET_MS)
        used = 0.0
        loop = asyncio.get_running_loop()
        for path, (patch, additions, sha) in files.items():
            if (
                self._stopped
                or used * 1000 >= allowed
                or self._time_left() < self._reserve_seconds
            ):
                self.counts.skip_rest(self._why_left(scan, used, allowed))
                break
            if not budget.admits(patch):
                self.counts.skip(SKIP_COMMIT_SIZE)
                continue
            self.counts.attempt()
            found, seconds = await loop.run_in_executor(
                _scanner, timed_extract, patch, additions
            )
            self.counts.returned(found.status, seconds)
            used += seconds
            scan.used_ms = math.ceil(used * 1000)
            scan.files[path] = (found, sha)
            if found.status == STATUS_EXTRACTED:
                budget.charge(patch)
            if seconds > SLOW_FILE_SECONDS:
                self._stopped = True
                scan.stopped = STOP_SLOW_FILE
                self.counts.stopped(STOP_SLOW_FILE, here=True)
            await self._sleep(max(min(seconds, self._time_left()), 0.0))

    def _why_left(self, scan: CommitScan, used: float, allowed: int) -> str:
        """Which of the conditions that ended a commit's scan it was."""
        if self._stopped:
            return SKIP_JOB_STOPPED
        if used * 1000 >= allowed:
            job_is_out = used * 1000 >= scan.reserved_ms
            return SKIP_JOB_STOPPED if job_is_out else SKIP_COMMIT_TIME
        return SKIP_SLICE_TIME

    # ---------------------------------------------------------------- budget

    async def _reserve(self) -> int:
        """Charge all the job has left for a scan about to start; 0: no scan."""
        async with self._session_factory() as session, session.begin():
            charged, stopped = (
                await session.execute(
                    select(SyncJob.signals_charged_ms, SyncJob.signals_stopped_reason)
                    .where(SyncJob.id == self._job_id)
                    .with_for_update()
                )
            ).one()
            if charged is None:
                charged, stopped = await self._inherited(session)
            granted = 0 if stopped else max(JOB_BUDGET_MS - charged, 0)
            if not granted:
                stopped = stopped or STOP_JOB_BUDGET
            await session.execute(
                update(SyncJob)
                .where(SyncJob.id == self._job_id)
                .values(
                    signals_charged_ms=charged + granted,
                    signals_stopped_reason=stopped or STOP_UNFINISHED,
                )
            )
        self._stopped = stopped is not None
        if stopped is not None:
            self.counts.stopped(stopped, here=False)
        return granted

    async def _inherited(self, session: AsyncSession) -> tuple[int, str | None]:
        """What a job starts with: an interrupted predecessor's charge, else nothing.

        A job replaces the owner's latest deep job that scanned or succeeded
        (one that failed before scanning does not hide a crash) if that one

        * was failed by the recovery sweep, its process having died, or failed
          with a scan unfinished, and
        * ended less than ``REPLACEMENT_WINDOW`` ago.

        After a success, an ordinary failure or a longer time, a sync is a new
        one with a full allowance. The commits an ordinary failure had scanned
        are stored, so they are not scanned again.
        """
        # Imported here: jobs imports the deep service, which imports this.
        from app.services.jobs import INTERRUPTED_MESSAGE

        interrupted = and_(
            SyncJob.status == "failed",
            or_(
                SyncJob.error_message == INTERRUPTED_MESSAGE,
                SyncJob.signals_stopped_reason == STOP_UNFINISHED,
            ),
            SyncJob.finished_at > func.now() - REPLACEMENT_WINDOW,
        )
        previous = (
            await session.execute(
                select(
                    func.coalesce(interrupted, False).label("interrupted"),
                    SyncJob.signals_charged_ms,
                    SyncJob.signals_stopped_reason,
                )
                .where(
                    SyncJob.owner_id == self._owner_id,
                    SyncJob.kind == JOB_KIND_DEEP,
                    SyncJob.id != self._job_id,
                    or_(
                        SyncJob.status == "succeeded",
                        SyncJob.signals_charged_ms.is_not(None),
                    ),
                )
                .order_by(SyncJob.created_at.desc(), SyncJob.id)
                .limit(1)
            )
        ).one_or_none()
        if previous is None or not previous.interrupted:
            return 0, None
        return previous.signals_charged_ms, previous.signals_stopped_reason

    async def _settle(self, scan: CommitScan) -> None:
        """Correct the charge to the time used, and remove the mark."""
        if not scan.reserved_ms:
            return
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(SyncJob)
                .where(SyncJob.id == self._job_id)
                .values(
                    signals_charged_ms=SyncJob.signals_charged_ms
                    - scan.reserved_ms
                    + scan.used_ms,
                    signals_stopped_reason=scan.stopped,
                )
                .execution_options(synchronize_session=False)
            )

    # ----------------------------------------------------------------- store

    async def save(
        self,
        session: AsyncSession,
        repository_id: int,
        commit_id: int,
        scan: CommitScan,
    ) -> None:
        """Store a commit's signals, after its file rows, in their transaction."""
        if not scan.files:
            return

        async def work() -> None:
            ids = await session.execute(
                select(CommitFile.id, CommitFile.path).where(
                    CommitFile.owner_id == self._owner_id,
                    CommitFile.commit_id == commit_id,
                )
            )
            rows = [
                {
                    "commit_file_id": file_id,
                    "owner_id": self._owner_id,
                    "repository_id": repository_id,
                    "extractor_version": EXTRACTOR_VERSION,
                    "status": scan.files[path][0].status,
                    "codes": list(scan.files[path][0].codes),
                    "blob_sha": scan.files[path][1],
                }
                for file_id, path in ids
                if path in scan.files
            ]
            if not rows:
                return
            await session.execute(pg_insert(CommitFileSignals).values(rows))
            await session.execute(
                update(RepositoryStorageUsage)
                .where(
                    RepositoryStorageUsage.owner_id == self._owner_id,
                    RepositoryStorageUsage.repository_id == repository_id,
                )
                .values(
                    code_signals_rows=RepositoryStorageUsage.code_signals_rows
                    + len(rows)
                )
                .execution_options(synchronize_session=False)
            )

        if not await _isolated(session, "save", repository_id, work):
            self.counts.failed("save")

    # --------------------------------------------------------------- compare

    def _set_state(self, repository_id: int, *conditions, **values):
        return (
            update(RepositorySyncState)
            .where(
                RepositorySyncState.owner_id == self._owner_id,
                RepositorySyncState.repository_id == repository_id,
                *conditions,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )

    async def forget_check(self, session: AsyncSession, repository_id: int) -> None:
        """A pass starts: until it has compared again, nothing is known."""
        await session.execute(self._set_state(repository_id, signals_checked_at=None))

    async def confirm_check(
        self, session: AsyncSession, repository_id: int, head: str
    ) -> None:
        """The head is unchanged: a comparison made against it still holds."""

        async def work() -> None:
            await session.execute(
                self._set_state(
                    repository_id,
                    RepositorySyncState.signals_head_sha == head,
                    signals_checked_at=self._now,
                )
            )

        if not await _isolated(session, "check", repository_id, work):
            self.counts.failed("compare")

    async def compare(
        self,
        session: AsyncSession,
        repository_id: int,
        head: str,
        entries: list[Any],
    ) -> None:
        """Compare the stored signals' files with the head's complete tree."""

        async def work() -> None:
            tree = {
                e["path"]: e["sha"]
                for e in entries
                if isinstance(e, dict)
                and e.get("type") == "blob"
                and isinstance(e.get("path"), str)
                and isinstance(e.get("sha"), str)
            }
            # Contents that are in exactly one file, and that one is code.
            copies = Counter(tree.values())
            unique = {s for p, s in tree.items() if copies[s] == 1 and eligible(p)}
            stored = await session.execute(
                select(
                    CommitFileSignals.commit_file_id,
                    CommitFile.path,
                    CommitFileSignals.blob_sha,
                    CommitFileSignals.head_state,
                )
                .join(CommitFile, CommitFile.id == CommitFileSignals.commit_file_id)
                .where(
                    CommitFileSignals.owner_id == self._owner_id,
                    CommitFileSignals.repository_id == repository_id,
                    func.cardinality(CommitFileSignals.codes) > 0,
                )
            )
            changed: dict[str | None, list[int]] = {}
            for file_id, path, sha, before in stored:
                after = _head_state(tree, unique, path, sha)
                if after != before:
                    changed.setdefault(after, []).append(file_id)
            for after, ids in changed.items():
                for i in range(0, len(ids), UPDATE_CHUNK):
                    await session.execute(
                        update(CommitFileSignals)
                        .where(
                            CommitFileSignals.commit_file_id.in_(
                                ids[i : i + UPDATE_CHUNK]
                            )
                        )
                        .values(head_state=after)
                        .execution_options(synchronize_session=False)
                    )
            await session.execute(
                self._set_state(
                    repository_id, signals_head_sha=head, signals_checked_at=self._now
                )
            )

        if not await _isolated(session, "comparison", repository_id, work):
            self.counts.failed("compare")


def _head_state(
    tree: dict[str, str], unique: set[str], path: str, sha: str | None
) -> str | None:
    if sha is None:
        return None if path in tree else HEAD_NOT_PRESENT
    if path in tree:
        return HEAD_SAME if tree[path] == sha else HEAD_CHANGED
    # The same contents elsewhere, but only if there is no doubt where.
    return HEAD_MOVED if sha in unique else HEAD_NOT_PRESENT
