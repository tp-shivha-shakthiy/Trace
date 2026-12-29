"""Commit ingestion for one repository (architecture v5 §5, §6, §7.2).

Order per repository and run:

1. **Detail backlog**: commits stored earlier whose detail is still pending
   (newest first), then unavailable details due for a limited retry.
2. **Discovery**:
   * *incremental* (after the first pass): a one-request head check; if the
     default branch moved, list ``[resolved_to - overlap, now)`` and ingest
     only SHAs not stored yet (known SHAs only get ``last_seen_*``);
   * *backfill*: continue the initial pass from ``resolved_from`` down to the
     window start, newest date window first.
3. **Details** for the commits discovered in this run.

**Budget**: at most ``deep_commits_per_repo_run`` *new* commits per
repository per run (discovery and detail share it). Date windows are listed
fully (split when one passes 1,000 results) and cut **locally** by
``committed_at`` (ties by SHA), so the kept set is exact whatever order
GitHub returns. Stored commits are never deleted to make room.

**Coverage** (``ingestion_coverage_intervals``, written in the same
transaction as the rows): ``ingested`` only for fully listed ranges whose
listed commits are all stored; ``excluded_by_cap`` for what the budget left
out (exact count when listed, NULL when never listed); ``unavailable`` when
GitHub could not list the repository. No row = not attempted.

Coverage is over **default-branch commits authored by the developer**, by
``committed_at`` as GitHub reports it (the date ``since``/``until`` filter
on). A commit pushed later with a date older than the overlap is not
listed again; that is the documented limit of incremental sync.

Every write unit is one transaction holding the repository's
``repository_sync_state`` row lock: rows, intervals, cursors, budget
counter, storage counters and job counters change together or not at all.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import (
    COVERAGE_EXCLUDED_BY_CAP,
    COVERAGE_INGESTED,
    COVERAGE_UNAVAILABLE,
    DETAIL_FETCHED,
    DETAIL_PENDING,
    DETAIL_UNAVAILABLE,
    FILES_COMPLETE,
    FILES_NOT_APPLICABLE,
    FILES_PENDING,
    FILES_UNAVAILABLE,
    REVIEWS_COMPLETE,
    Commit,
    CommitFile,
    IngestionCoverageInterval,
    PullRequest,
    RepositoryStorageUsage,
    RepositorySyncState,
    SyncJob,
)
from app.normalizers import parse_iso
from app.services.deep.github_api import (
    PER_PAGE,
    REASON_CONFLICT,
    REASON_FORBIDDEN,
    REASON_NOT_FOUND,
    REASON_SERVER_ERROR,
    DeepGitHub,
    DeepUnavailable,
)
from app.services.deep.manifests import (
    RepositoryManifestIngestor,
    unsettled_manifests,
)
from app.services.deep.pulls import RepositoryPullIngestor

# Re-exported: raised by RunContext.check_deadline and by the rate budget.
from app.services.deep.rate_budget import SliceEnd as SliceEnd
from app.services.deep.signal_store import CommitScan, SignalStore

logger = logging.getLogger("trace.deep.commits")

STREAM_COMMITS = "commits"
WINDOW = timedelta(days=30)
# A window is split when listing it passes this many results (10 pages).
MAX_PAGES_PER_WINDOW = 10
MIN_SPLIT_SPAN = timedelta(minutes=1)
MESSAGE_MAX_BYTES = 8192
# GitHub returns at most 300 files per page of a commit's detail and lists
# at most 3,000 files of one commit (documented ceiling).
COMMIT_FILES_PAGE = 300
COMMIT_FILES_CEILING = 3000
MAX_FILE_PAGES = COMMIT_FILES_CEILING // COMMIT_FILES_PAGE
# files_status_reason values.
FILES_REASON_NOT_ENABLED = "file_ingestion_not_enabled"  # rows from phase 1
FILES_REASON_BUDGET = "budget_exhausted"
FILES_REASON_CEILING = "github_3000_limit"
# How GitHub presents a binary diff: no patch, no line changes.
BINARY_CANDIDATE_STATUSES = frozenset({"added", "removed", "modified"})
FILE_STATUS_MAX = 16

# repository_sync_state.commits_status for repository-level outcomes.
STATUS_FOR_REASON = {
    REASON_NOT_FOUND: "not_found",
    REASON_FORBIDDEN: "forbidden",
    REASON_CONFLICT: "empty",
}
INTERVAL_REASON = {
    REASON_NOT_FOUND: "not_found",
    REASON_FORBIDDEN: "forbidden",
    REASON_CONFLICT: "empty_repository",
}


class FileBudgetExhausted(Exception):  # noqa: N818 - control flow
    """The repository's file-row budget for this run is used up."""


@dataclass(frozen=True)
class ChangedFile:
    """Metadata of one changed file. Never the patch or the contents."""

    path: str
    previous_path: str | None
    status: str
    additions: int | None
    deletions: int | None
    patch_available: bool
    is_binary: bool | None


def _line_count(value: Any) -> int | None:
    return value if isinstance(value, int) and value >= 0 else None


def parse_changed_files(raw_files: list[Any]) -> list[ChangedFile]:
    """GitHub's ``files`` entries -> ChangedFile, one per path, in order.

    Reads only whether a ``patch`` is present, never its text.
    """
    by_path: dict[str, ChangedFile] = {}
    for raw in raw_files:
        if not isinstance(raw, dict):
            continue
        path = raw.get("filename")
        if not isinstance(path, str) or not path:
            continue
        status = raw.get("status")
        if not isinstance(status, str) or not 0 < len(status) <= FILE_STATUS_MAX:
            status = "unknown"
        additions = _line_count(raw.get("additions"))
        deletions = _line_count(raw.get("deletions"))
        patch_available = isinstance(raw.get("patch"), str)
        if patch_available:
            is_binary: bool | None = False
        elif status in BINARY_CANDIDATE_STATUSES and additions == 0 and deletions == 0:
            is_binary = True
        else:
            is_binary = None
        previous = raw.get("previous_filename")
        if not isinstance(previous, str) or not previous:
            previous = None
        by_path.setdefault(
            path,
            ChangedFile(
                path=path,
                previous_path=previous,
                status=status,
                additions=additions,
                deletions=deletions,
                patch_available=patch_available,
                is_binary=is_binary,
            ),
        )
    return list(by_path.values())


@dataclass(frozen=True)
class RepoTarget:
    repository_id: int
    full_name: str
    default_branch: str | None
    pushed_at: datetime | None


@dataclass
class RunContext:
    job_id: str
    owner_id: int
    developer_id: int
    login: str
    api: DeepGitHub
    session_factory: async_sessionmaker[AsyncSession]
    now: datetime
    window_start: datetime
    commit_budget: int
    overlap: timedelta
    detail_max_attempts: int
    detail_retry_after: timedelta
    deadline_passed: Callable[[], bool] = field(default=lambda: False)
    # New changed-file rows per repository per run (architecture §7.1).
    file_budget: int = 50_000
    # Pull requests stored or refreshed per repository per run (decision 5).
    pull_budget: int = 500
    # The developer's GitHub id: only their own PR descriptions are stored.
    developer_github_id: int | None = None
    # Code signals (M2.10); None while CODE_SIGNALS_ENABLED is false.
    signals: SignalStore | None = None

    def check_deadline(self) -> None:
        if self.deadline_passed():
            raise SliceEnd()


@dataclass(frozen=True)
class ListedCommit:
    sha: str
    committed_at: datetime
    values: dict[str, Any]

    @property
    def order(self) -> tuple[datetime, str]:
        return (self.committed_at, self.sha)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _truncate_message(message: str) -> tuple[str, bool]:
    encoded = message.encode("utf-8")
    if len(encoded) <= MESSAGE_MAX_BYTES:
        return message, False
    return encoded[:MESSAGE_MAX_BYTES].decode("utf-8", errors="ignore"), True


def parse_listed_commit(raw: dict[str, Any]) -> ListedCommit | None:
    """Normalise one List-commits item. Emails are never read or stored."""
    sha = raw.get("sha")
    commit = raw.get("commit") or {}
    committer = commit.get("committer") or {}
    author = commit.get("author") or {}
    committed_at = parse_iso(committer.get("date"))
    if not isinstance(sha, str) or len(sha) != 40 or committed_at is None:
        return None
    message, truncated = _truncate_message(commit.get("message") or "")
    gh_author = raw.get("author") or {}
    gh_committer = raw.get("committer") or {}
    return ListedCommit(
        sha=sha.lower(),
        committed_at=committed_at,
        values={
            "sha": sha.lower(),
            "html_url": raw.get("html_url"),
            "author_github_id": gh_author.get("id"),
            "author_login": gh_author.get("login"),
            "author_name": (author.get("name") or None),
            "committer_github_id": gh_committer.get("id"),
            "committer_login": gh_committer.get("login"),
            "committer_name": (committer.get("name") or None),
            "authored_at": parse_iso(author.get("date")),
            "committed_at": committed_at,
            "message": message,
            "message_truncated": truncated,
            "parent_shas": [
                p["sha"].lower()
                for p in raw.get("parents") or []
                if isinstance(p, dict) and isinstance(p.get("sha"), str)
            ],
        },
    )


@dataclass
class ListedWindow:
    """A fully listed half-open range and the commits GitHub listed in it."""

    start: datetime
    end: datetime
    commits: list[ListedCommit]


class ListingOverflow(Exception):  # noqa: N818
    def __init__(self, start: datetime, end: datetime) -> None:
        super().__init__(f"more than 1,000 commits in {start}..{end}")
        self.start = start
        self.end = end


def windows_newest_first(start: datetime, end: datetime) -> list[tuple]:
    """[start, end) cut into WINDOW-sized ranges, newest first."""
    out = []
    upper = end
    while upper > start:
        lower = max(start, upper - WINDOW)
        out.append((lower, upper))
        upper = lower
    return out


class RepositoryCommitIngestor:
    """Runs the commit stream of one repository for one deep run."""

    def __init__(self, run: RunContext, repo: RepoTarget) -> None:
        self.run = run
        self.repo = repo

    # ------------------------------------------------------------------ main

    async def ingest(self) -> None:
        run = self.run
        await self._start_run()
        await self.fetch_details()
        state = await self._state()
        if state.commits_resolved_to is not None:
            await self._incremental(state)
            state = await self._state()
        if not state.commits_backfill_done:
            lower_bound = run.window_start
            upper = state.commits_resolved_from or run.now
            if upper > lower_bound:
                await self._backfill(lower_bound, upper)
            else:
                await self._mark_backfill_done()
        await self.fetch_details()
        await RepositoryPullIngestor(self).ingest()
        await RepositoryManifestIngestor(self).ingest()
        await self._finish_pass()

    # -------------------------------------------------------------- listing

    async def _list_window(self, start: datetime, end: datetime) -> list[ListedWindow]:
        """List [start, end) completely; split ranges with > 1,000 results."""
        run = self.run
        run.check_deadline()
        listed: dict[str, ListedCommit] = {}
        page = 1
        while True:
            result = await run.api.list_commits(
                self.repo.full_name,
                author=run.login,
                since=_iso(start),
                until=_iso(end),
                page=page,
            )
            for raw in result.items:
                commit = parse_listed_commit(raw)
                if commit is not None and start <= commit.committed_at < end:
                    listed.setdefault(commit.sha, commit)
            if not result.has_next or len(result.items) < PER_PAGE:
                return [ListedWindow(start, end, list(listed.values()))]
            if page >= MAX_PAGES_PER_WINDOW:
                break
            page += 1
        if end - start <= MIN_SPLIT_SPAN:
            raise ListingOverflow(start, end)
        middle = start + (end - start) / 2
        middle = middle.replace(microsecond=0)
        if middle <= start:
            raise ListingOverflow(start, end)
        return await self._list_window(middle, end) + await self._list_window(
            start, middle
        )

    # ------------------------------------------------------------- backfill

    async def _backfill(self, lower_bound: datetime, upper: datetime) -> None:
        """Initial pass (or its continuation) from ``upper`` down, newest first."""
        head = await self._head_before_first_window()
        for window_start, window_end in windows_newest_first(lower_bound, upper):
            try:
                sub_windows = await self._list_window(window_start, window_end)
            except DeepUnavailable as exc:
                await self._repository_unavailable(exc, lower_bound, window_end)
                return
            except ListingOverflow as exc:
                await self._record_overflow(exc)
                return
            for sub in sub_windows:
                cut = await self._write_backfill_window(sub, lower_bound, head)
                if cut:
                    return
        await self._mark_backfill_done()

    async def _head_before_first_window(self) -> str | None:
        """The default branch head, read *before* the first window is listed.

        Stored with the first ``commits_resolved_to`` so the next run can take
        the unchanged-head shortcut: everything that head reaches was pushed
        before the listing began. Read only when nothing is resolved yet (a
        continuation's head would postdate the resolved range). ``None``
        (no default branch, or GitHub cannot say, e.g. 409 for an empty
        repository) stores no cursor: the next run simply lists.
        """
        if not self.repo.default_branch:
            return None
        async with self.run.session_factory() as session:
            state = await session.scalar(self._state_query())
        if state is None or state.commits_resolved_to is not None:
            return None
        try:
            return await self.run.api.head_sha(
                self.repo.full_name, self.repo.default_branch
            )
        except DeepUnavailable:
            return None

    async def _write_backfill_window(
        self, window: ListedWindow, lower_bound: datetime, head: str | None = None
    ) -> bool:
        """Store one fully listed window. Returns True when the budget cut it."""
        run = self.run
        async with run.session_factory() as session, session.begin():
            state = await self._lock_state(session)
            known = await self._known_shas(session, [c.sha for c in window.commits])
            new = sorted(
                (c for c in window.commits if c.sha not in known),
                key=lambda c: c.order,
                reverse=True,
            )
            remaining = max(run.commit_budget - state.run_commits_used, 0)
            await self._touch_known(session, known)
            if len(new) <= remaining:
                inserted = await self._insert_commits(session, new)
                await self._add_interval(
                    session,
                    window.start,
                    window.end,
                    COVERAGE_INGESTED,
                    listed=len(window.commits),
                    ingested=len(window.commits),
                )
                state.run_commits_used += inserted
                state.commits_resolved_from = window.start
                if state.commits_resolved_to is None:
                    state.commits_resolved_to = window.end
                    self._set_head_cursor(state, head)
                await self._touch_cursor(state, new)
                return False

            kept, excluded = new[:remaining], new[remaining:]
            inserted = await self._insert_commits(session, kept)
            state.run_commits_used += inserted
            cut_at = self._cut_boundary(kept, excluded, window)
            listed_above = [c for c in window.commits if c.committed_at >= cut_at]
            listed_below = [c for c in window.commits if c.committed_at < cut_at]
            if cut_at < window.end:
                await self._add_interval(
                    session,
                    cut_at,
                    window.end,
                    COVERAGE_INGESTED,
                    listed=len(listed_above),
                    ingested=len(listed_above),
                )
            if window.start < cut_at:
                await self._add_interval(
                    session,
                    window.start,
                    cut_at,
                    COVERAGE_EXCLUDED_BY_CAP,
                    listed=len(listed_below),
                    ingested=len(listed_below) - len(excluded),
                    excluded=len(excluded),
                )
            if lower_bound < window.start:
                # Older part of the window never listed: count unknown.
                await self._add_interval(
                    session,
                    lower_bound,
                    window.start,
                    COVERAGE_EXCLUDED_BY_CAP,
                    listed=None,
                    ingested=await self._stored_between(
                        session, lower_bound, window.start
                    ),
                    excluded=None,
                )
            state.commits_resolved_from = lower_bound
            if state.commits_resolved_to is None:
                state.commits_resolved_to = window.end
                self._set_head_cursor(state, head)
            state.commits_backfill_done = True
            await self._touch_cursor(state, kept)
            return True

    def _set_head_cursor(self, state: RepositorySyncState, head: str | None) -> None:
        if head is not None:
            state.cursor_head_sha = head
            state.cursor_pushed_at = self.repo.pushed_at

    @staticmethod
    def _cut_boundary(
        kept: list[ListedCommit], excluded: list[ListedCommit], window: ListedWindow
    ) -> datetime:
        """Start of the range in which every listed commit is stored."""
        if not kept:
            return window.end
        oldest_kept = kept[-1].committed_at
        if any(c.committed_at == oldest_kept for c in excluded):
            # A tie at the cut: that second is not fully stored.
            return min(oldest_kept + timedelta(seconds=1), window.end)
        return oldest_kept

    # ---------------------------------------------------------- incremental

    async def _incremental(self, state: RepositorySyncState) -> None:
        run = self.run
        resolved_to = state.commits_resolved_to
        if resolved_to >= run.now:
            return
        head: str | None = None
        try:
            if self.repo.default_branch:
                head = await run.api.head_sha(
                    self.repo.full_name, self.repo.default_branch
                )
                if (
                    state.cursor_head_sha == head
                    and state.cursor_pushed_at == self.repo.pushed_at
                ):
                    await self._extend_unchanged(resolved_to, head)
                    return
            since = max(
                run.window_start,
                resolved_to - run.overlap,
                state.commits_resolved_from or resolved_to,
            )
            fresh: list[ListedWindow] = []
            for window_start, window_end in windows_newest_first(resolved_to, run.now):
                fresh.extend(await self._list_window(window_start, window_end))
                if await self._fresh_new_count(fresh) > max(
                    run.commit_budget - state.run_commits_used, 0
                ):
                    break  # the cut is inside what has been listed
            overlap: list[ListedWindow] = []
            covered_from = min(w.start for w in fresh) if fresh else resolved_to
            if covered_from <= resolved_to and since < resolved_to:
                overlap = await self._list_window(since, resolved_to)
        except DeepUnavailable as exc:
            await self._repository_unavailable(exc, resolved_to, run.now)
            return
        except ListingOverflow as exc:
            await self._record_overflow(exc)
            return
        await self._write_incremental(resolved_to, fresh, overlap, since, head)

    async def _fresh_new_count(self, windows: list[ListedWindow]) -> int:
        async with self.run.session_factory() as session:
            shas = [c.sha for w in windows for c in w.commits]
            known = await self._known_shas(session, shas)
        return sum(1 for sha in set(shas) if sha not in known)

    async def _extend_unchanged(self, resolved_to: datetime, head: str) -> None:
        """Head and push time unchanged: nothing new on the default branch."""
        run = self.run
        async with run.session_factory() as session, session.begin():
            state = await self._lock_state(session)
            if state.commits_resolved_to != resolved_to:
                return
            await self._add_interval(
                session, resolved_to, run.now, COVERAGE_INGESTED, listed=0, ingested=0
            )
            state.commits_resolved_to = run.now
            state.cursor_head_sha = head
            state.cursor_pushed_at = self.repo.pushed_at
            state.commits_status = "ok"
            state.commits_last_error = None

    async def _write_incremental(
        self,
        resolved_to: datetime,
        fresh: list[ListedWindow],
        overlap: list[ListedWindow],
        since: datetime,
        head: str | None,
    ) -> None:
        run = self.run
        async with run.session_factory() as session, session.begin():
            state = await self._lock_state(session)
            if state.commits_resolved_to != resolved_to:
                return  # another unit already advanced it
            all_shas = [c.sha for w in fresh + overlap for c in w.commits]
            known = await self._known_shas(session, all_shas)
            await self._touch_known(session, known)
            remaining = max(run.commit_budget - state.run_commits_used, 0)

            # Fresh range, newest window first, cut at the budget.
            seen: set[str] = set()
            cut_done = False
            fresh_kept: list[ListedCommit] = []
            for window in fresh:  # newest first
                commits = [c for c in window.commits if c.sha not in seen]
                seen.update(c.sha for c in commits)
                if cut_done:
                    break
                new = sorted(
                    (c for c in commits if c.sha not in known),
                    key=lambda c: c.order,
                    reverse=True,
                )
                if len(new) <= remaining:
                    fresh_kept.extend(new)
                    remaining -= len(new)
                    await self._add_interval(
                        session,
                        window.start,
                        window.end,
                        COVERAGE_INGESTED,
                        listed=len(commits),
                        ingested=len(commits),
                    )
                    continue
                kept, excluded = new[:remaining], new[remaining:]
                fresh_kept.extend(kept)
                remaining = 0
                cut_done = True
                cut_at = self._cut_boundary(kept, excluded, window)
                above = [c for c in commits if c.committed_at >= cut_at]
                below = [c for c in commits if c.committed_at < cut_at]
                if cut_at < window.end:
                    await self._add_interval(
                        session,
                        cut_at,
                        window.end,
                        COVERAGE_INGESTED,
                        listed=len(above),
                        ingested=len(above),
                    )
                if window.start < cut_at:
                    await self._add_interval(
                        session,
                        window.start,
                        cut_at,
                        COVERAGE_EXCLUDED_BY_CAP,
                        listed=len(below),
                        ingested=len(below) - len(excluded),
                        excluded=len(excluded),
                    )
                if resolved_to < window.start:
                    await self._add_interval(
                        session,
                        resolved_to,
                        window.start,
                        COVERAGE_EXCLUDED_BY_CAP,
                        listed=None,
                        ingested=0,
                        excluded=None,
                    )
            inserted = await self._insert_commits(session, fresh_kept)

            # Overlap (already covered range): backdated commits not stored yet.
            overlap_kept: list[ListedCommit] = []
            if not cut_done and overlap:
                overlap_commits = {
                    c.sha: c for w in overlap for c in w.commits if c.sha not in seen
                }
                new = sorted(
                    (c for c in overlap_commits.values() if c.sha not in known),
                    key=lambda c: c.order,
                    reverse=True,
                )
                overlap_kept = new[:remaining]
                excluded = new[remaining:]
                inserted += await self._insert_commits(session, overlap_kept)
                if excluded:
                    # Listed but over budget inside a range already marked
                    # ingested: that claim no longer holds there.
                    span = ListedWindow(
                        since, resolved_to, list(overlap_commits.values())
                    )
                    cut_at = self._cut_boundary(overlap_kept, excluded, span)
                    await self._carve(session, since, cut_at)
                    await self._add_interval(
                        session,
                        since,
                        cut_at,
                        COVERAGE_EXCLUDED_BY_CAP,
                        listed=sum(
                            1
                            for c in overlap_commits.values()
                            if c.committed_at < cut_at
                        ),
                        ingested=await self._stored_between(session, since, cut_at),
                        excluded=len(excluded),
                    )

            state.run_commits_used += inserted
            state.commits_resolved_to = run.now
            state.cursor_head_sha = head
            state.cursor_pushed_at = self.repo.pushed_at
            state.commits_status = "ok"
            state.commits_last_error = None
            await self._touch_cursor(state, fresh_kept + overlap_kept)

    # -------------------------------------------------------------- details

    async def fetch_details(self) -> None:
        """Ingest the detail and changed files of commits, one commit at a time.

        The backlog is the data (architecture §7.2): commits whose files are
        still pending (detail pending, budget exhausted, run ended, or rows
        from before file ingestion), newest first, then unavailable ones due
        for a retry. Stops for this run when the repository's file budget is
        used up: the commits left are still pending, and the next run resumes
        with them before discovering new commits.
        """
        run = self.run
        while True:
            run.check_deadline()
            async with run.session_factory() as session:
                exhausted_by = await session.scalar(
                    select(RepositorySyncState.file_budget_exhausted_job_id).where(
                        RepositorySyncState.owner_id == run.owner_id,
                        RepositorySyncState.repository_id == self.repo.repository_id,
                    )
                )
                if exhausted_by == run.job_id:
                    return
                row = (
                    await session.execute(
                        select(Commit.id, Commit.sha)
                        .where(
                            Commit.owner_id == run.owner_id,
                            Commit.repository_id == self.repo.repository_id,
                            self._needs_files_clause(),
                        )
                        .order_by(
                            (Commit.files_status == FILES_PENDING).desc(),
                            Commit.committed_at.desc(),
                            Commit.sha,
                        )
                        .limit(1)
                    )
                ).first()
            if row is None:
                return
            if run.signals is not None and run.signals.needs_new_slice():
                raise SliceEnd()
            try:
                await self._ingest_commit_files(row.id, row.sha)
            except FileBudgetExhausted:
                return

    def _needs_files_clause(self):
        run = self.run
        return or_(
            Commit.files_status == FILES_PENDING,
            and_(
                Commit.files_status == FILES_UNAVAILABLE,
                func.coalesce(Commit.files_status_reason, "") != FILES_REASON_CEILING,
                Commit.unavailable_attempts < run.detail_max_attempts,
                Commit.last_attempt_at < run.now - run.detail_retry_after,
            ),
        )

    async def _ingest_commit_files(self, commit_id: int, sha: str) -> None:
        """Fetch every page of one commit's detail, then write it as one unit."""
        run = self.run
        body: dict[str, Any] | None = None
        raw_files: list[Any] = []
        truncated = False
        try:
            page = 1
            while True:
                page_body, has_next = await run.api.get_commit_page(
                    self.repo.full_name, sha, page
                )
                body = body or page_body
                raw_files.extend(page_body.get("files") or [])
                if not has_next:
                    break
                if page >= MAX_FILE_PAGES:
                    truncated = True  # GitHub links past its documented ceiling
                    break
                page += 1
        except DeepUnavailable as exc:
            await self._write_commit_files(commit_id, body, [], error=exc)
            return
        files = parse_changed_files(raw_files)
        ceiling = truncated or len(raw_files) >= COMMIT_FILES_CEILING
        # Before the write, so that no lock is held while scanning.
        scan = (
            await run.signals.scan(self.repo.repository_id, raw_files)
            if run.signals is not None
            else None
        )
        exhausted = await self._write_commit_files(
            commit_id, body, files, ceiling=ceiling, scan=scan
        )
        if exhausted:
            raise FileBudgetExhausted()

    async def _write_commit_files(
        self,
        commit_id: int,
        body: dict[str, Any] | None,
        files: list[ChangedFile],
        *,
        ceiling: bool = False,
        error: DeepUnavailable | None = None,
        scan: CommitScan | None = None,
    ) -> bool:
        """Write one commit's detail and files atomically, or nothing.

        Under the repository's state lock (which serialises the run budget)
        and the commit's row lock. Returns True when the files did not fit in
        the repository's remaining budget: nothing of the commit is written,
        it stays pending, and the repository records the exhaustion.
        """
        run = self.run
        async with run.session_factory() as session, session.begin():
            state = await self._lock_state(session)
            commit = await session.scalar(
                select(Commit)
                .where(
                    Commit.id == commit_id,
                    Commit.owner_id == run.owner_id,
                    Commit.repository_id == self.repo.repository_id,
                    self._needs_files_clause(),
                )
                .with_for_update()
            )
            if commit is None:
                return False  # another unit already settled it
            detail_new = commit.detail_status != DETAIL_FETCHED

            if error is not None and body is None and detail_new:
                # GitHub gave no detail at all: the commit's detail and files
                # are unavailable (limited retries, as for details).
                commit.detail_status = DETAIL_UNAVAILABLE
                commit.unavailable_reason = error.reason
                commit.unavailable_attempts += 1
                commit.additions = None
                commit.deletions = None
                self._settle_files(commit, FILES_UNAVAILABLE, f"detail_{error.reason}")
                await self._bump_job(session, details_unavailable=1)
                return False

            if error is None and files:
                if state.run_file_rows_used + len(files) > run.file_budget:
                    state.file_budget_exhausted_at = run.now
                    state.file_budget_exhausted_job_id = run.job_id
                    if commit.files_status == FILES_PENDING:
                        commit.files_status_reason = FILES_REASON_BUDGET
                        commit.files_status_job_id = run.job_id
                        commit.files_status_at = run.now
                    return True

            if detail_new:
                stats = (body or {}).get("stats") or {}
                commit.detail_status = DETAIL_FETCHED
                commit.additions = _line_count(stats.get("additions"))
                commit.deletions = _line_count(stats.get("deletions"))
                commit.detail_fetched_at = run.now
                commit.unavailable_reason = None
                await self._bump_job(session, details_fetched=1)

            if error is not None:
                # The detail arrived but a page of its files did not.
                commit.unavailable_attempts += 1
                self._settle_files(commit, FILES_UNAVAILABLE, f"files_{error.reason}")
                return False

            stored = await self._insert_files(session, commit, files)
            state.run_file_rows_used += stored
            if ceiling:
                # GitHub lists at most 3,000 files: the rest is unavailable.
                self._settle_files(commit, FILES_UNAVAILABLE, FILES_REASON_CEILING)
                commit.files_expected = None
            else:
                self._settle_files(
                    commit, FILES_COMPLETE if stored else FILES_NOT_APPLICABLE, None
                )
                commit.files_expected = stored
            commit.files_stored = stored
            commit.files_excluded_count = None
            if scan is not None:
                await run.signals.save(
                    session, self.repo.repository_id, commit.id, scan
                )
            return False

    def _settle_files(self, commit: Commit, status: str, reason: str | None) -> None:
        commit.files_status = status
        commit.files_status_reason = reason
        commit.files_status_job_id = self.run.job_id
        commit.files_status_at = self.run.now
        commit.last_attempt_at = self.run.now
        if status == FILES_UNAVAILABLE and reason != FILES_REASON_CEILING:
            commit.files_expected = None

    async def _insert_files(
        self, session: AsyncSession, commit: Commit, files: list[ChangedFile]
    ) -> int:
        """Insert all of a commit's file rows; refuse to merge with existing ones."""
        if not files:
            return 0
        run = self.run
        rows = [
            {
                "owner_id": run.owner_id,
                "repository_id": self.repo.repository_id,
                "commit_id": commit.id,
                "path": f.path,
                "previous_path": f.previous_path,
                "status": f.status,
                "additions": f.additions,
                "deletions": f.deletions,
                "patch_available": f.patch_available,
                "is_binary": f.is_binary,
                "first_seen_job_id": run.job_id,
            }
            for f in files
        ]
        result = await session.execute(
            pg_insert(CommitFile)
            .values(rows)
            .on_conflict_do_nothing(constraint="uq_commit_files_commit_path")
            .returning(CommitFile.id)
        )
        inserted = len(result.all())
        if inserted != len(rows):
            # A pending commit has no file rows (ck_commits_pending_files_empty
            # keeps its count at 0): existing rows mean inconsistent data.
            # Roll back rather than mix them with this response.
            raise RuntimeError(
                f"commit {commit.id} already has {len(rows) - inserted} of its "
                "file rows; refusing to merge"
            )
        await self._bump_usage(
            session,
            commit_files=inserted,
            text_bytes=sum(
                len(f.path.encode()) + len((f.previous_path or "").encode())
                for f in files
            ),
        )
        await self._bump_job(session, files_stored=inserted)
        return inserted

    # ------------------------------------------------- repository outcomes

    async def _repository_unavailable(
        self, exc: DeepUnavailable, start: datetime, end: datetime
    ) -> None:
        run = self.run
        async with run.session_factory() as session, session.begin():
            state = await self._lock_state(session)
            if exc.reason == REASON_SERVER_ERROR or exc.reason not in STATUS_FOR_REASON:
                # Transient or unexpected: record the error, claim nothing.
                # The range stays unattempted and the next run retries it.
                state.commits_status = "error"
                state.commits_last_error = f"{exc.reason} (HTTP {exc.status})"
                return
            state.commits_status = STATUS_FOR_REASON[exc.reason]
            state.commits_last_error = f"{exc.reason} (HTTP {exc.status})"
            if start < end:
                await self._add_interval(
                    session,
                    start,
                    end,
                    COVERAGE_UNAVAILABLE,
                    listed=None,
                    ingested=await self._stored_between(session, start, end),
                    excluded=None,
                    reason=INTERVAL_REASON[exc.reason],
                )
                state.commits_resolved_from = min(
                    start, state.commits_resolved_from or start
                )
                state.commits_resolved_to = max(end, state.commits_resolved_to or end)
            if start <= run.window_start:
                state.commits_backfill_done = True

    async def _record_overflow(self, exc: ListingOverflow) -> None:
        """More than 1,000 commits in under a minute: not listable by date."""
        run = self.run
        async with run.session_factory() as session, session.begin():
            state = await self._lock_state(session)
            state.commits_status = "error"
            state.commits_last_error = "listing_overflow"
            logger.warning(
                "repository %s: listing overflow in %s..%s",
                self.repo.repository_id,
                exc.start,
                exc.end,
            )

    async def _mark_backfill_done(self) -> None:
        async with self.run.session_factory() as session, session.begin():
            state = await self._lock_state(session)
            state.commits_backfill_done = True
            if state.commits_resolved_from is not None:
                state.commits_resolved_from = min(
                    state.commits_resolved_from, self.run.window_start
                )

    async def _start_run(self) -> None:
        """A different job starts a fresh budget; a resumed slice keeps it."""
        async with self.run.session_factory() as session, session.begin():
            state = await self._lock_state(session)
            if state.run_job_id != self.run.job_id:
                state.run_job_id = self.run.job_id
                state.run_commits_used = 0
                state.run_file_rows_used = 0
                state.run_pulls_used = 0
            if self.run.signals is not None:
                await self.run.signals.forget_check(session, self.repo.repository_id)

    async def _finish_pass(self) -> None:
        run = self.run
        async with run.session_factory() as session, session.begin():
            state = await self._lock_state(session)
            if state.commits_status == "never":
                state.commits_status = "ok"
            gaps = await session.scalar(
                select(func.count())
                .select_from(IngestionCoverageInterval)
                .where(
                    IngestionCoverageInterval.owner_id == run.owner_id,
                    IngestionCoverageInterval.repository_id == self.repo.repository_id,
                    IngestionCoverageInterval.stream == STREAM_COMMITS,
                    IngestionCoverageInterval.job_id == run.job_id,
                    IngestionCoverageInterval.status != COVERAGE_INGESTED,
                )
            )
            incomplete_rows = await session.scalar(
                select(func.count())
                .select_from(Commit)
                .where(
                    Commit.owner_id == run.owner_id,
                    Commit.repository_id == self.repo.repository_id,
                    or_(
                        Commit.detail_status != DETAIL_FETCHED,
                        Commit.files_status.not_in(("complete", FILES_NOT_APPLICABLE)),
                    ),
                )
            )
            pulls_incomplete = await session.scalar(
                select(func.count())
                .select_from(PullRequest)
                .where(
                    PullRequest.owner_id == run.owner_id,
                    PullRequest.repository_id == self.repo.repository_id,
                    PullRequest.reviews_status != REVIEWS_COMPLETE,
                )
            )
            state.last_pass_complete = (
                state.commits_status == "ok"
                and state.commits_backfill_done
                and not gaps
                and not incomplete_rows
                # Pull requests: listed to the cursor in this run, within the
                # budget, and every one's reviews ingested.
                and state.pulls_status == "ok"
                and state.pulls_listed_job_id == run.job_id
                and state.pulls_listing_complete is True
                and not pulls_incomplete
                # Manifests: the head's whole tree matched (not truncated, at
                # most 20 manifests) and every current one parsed or
                # recorded by presence (architecture v3 §9).
                and state.manifests_status == "ok"
                and state.manifests_coverage_reason is None
                and not await unsettled_manifests(
                    session, run.owner_id, self.repo.repository_id
                )
            )
            state.last_pass_job_id = run.job_id
            state.last_pass_at = run.now

    # ----------------------------------------------------------- write helpers

    async def _state(self) -> RepositorySyncState:
        async with self.run.session_factory() as session:
            state = await session.scalar(self._state_query())
            if state is None:  # pragma: no cover - selection creates it
                raise RuntimeError("repository_sync_state row missing")
            return state

    def _state_query(self):
        return select(RepositorySyncState).where(
            RepositorySyncState.owner_id == self.run.owner_id,
            RepositorySyncState.repository_id == self.repo.repository_id,
        )

    async def _lock_state(self, session: AsyncSession) -> RepositorySyncState:
        state = await session.scalar(self._state_query().with_for_update())
        if state is None:  # pragma: no cover - selection creates it
            raise RuntimeError("repository_sync_state row missing")
        return state

    async def _known_shas(self, session: AsyncSession, shas: list[str]) -> set[str]:
        if not shas:
            return set()
        result = await session.scalars(
            select(Commit.sha).where(
                Commit.owner_id == self.run.owner_id,
                Commit.repository_id == self.repo.repository_id,
                Commit.sha.in_(set(shas)),
            )
        )
        return set(result)

    async def _touch_known(self, session: AsyncSession, known: set[str]) -> None:
        """Re-listed known commits: provenance only, nothing re-fetched."""
        if not known:
            return
        await session.execute(
            update(Commit)
            .where(
                Commit.owner_id == self.run.owner_id,
                Commit.repository_id == self.repo.repository_id,
                Commit.sha.in_(known),
            )
            .values(last_seen_at=self.run.now, last_seen_job_id=self.run.job_id)
        )

    async def _insert_commits(
        self, session: AsyncSession, commits: list[ListedCommit]
    ) -> int:
        if not commits:
            return 0
        run = self.run
        rows = [
            {
                **c.values,
                "owner_id": run.owner_id,
                "repository_id": self.repo.repository_id,
                "developer_id": run.developer_id,
                "detail_status": DETAIL_PENDING,
                "unavailable_attempts": 0,
                "files_status": FILES_PENDING,
                "files_stored": 0,
                "last_seen_at": run.now,
                "first_seen_job_id": run.job_id,
                "last_seen_job_id": run.job_id,
            }
            for c in sorted(commits, key=lambda c: c.sha)
        ]
        result = await session.execute(
            pg_insert(Commit)
            .values(rows)
            .on_conflict_do_nothing(constraint="uq_commits_repository_sha")
            .returning(Commit.sha, func.octet_length(Commit.message))
        )
        inserted = result.all()
        if inserted:
            await self._bump_usage(
                session,
                commits=len(inserted),
                text_bytes=sum(size or 0 for _, size in inserted),
            )
            await self._bump_job(session, discovered=len(inserted))
        return len(inserted)

    async def _stored_between(
        self, session: AsyncSession, start: datetime, end: datetime
    ) -> int:
        return await session.scalar(
            select(func.count())
            .select_from(Commit)
            .where(
                Commit.owner_id == self.run.owner_id,
                Commit.repository_id == self.repo.repository_id,
                Commit.committed_at >= start,
                Commit.committed_at < end,
            )
        )

    async def _add_interval(
        self,
        session: AsyncSession,
        start: datetime,
        end: datetime,
        status: str,
        *,
        listed: int | None,
        ingested: int,
        excluded: int | None = None,
        reason: str | None = None,
    ) -> None:
        """Insert an interval; adjacent ``ingested`` ones are merged."""
        if start >= end:
            return
        run = self.run
        table = IngestionCoverageInterval
        scope = (
            table.owner_id == run.owner_id,
            table.repository_id == self.repo.repository_id,
            table.stream == STREAM_COMMITS,
        )
        overlapping = await session.scalar(
            select(func.count())
            .select_from(table)
            .where(*scope, table.range_start < end, table.range_end > start)
        )
        if overlapping:
            raise RuntimeError(
                f"coverage interval {start}..{end} overlaps a recorded interval"
            )
        if status == COVERAGE_INGESTED:
            neighbour = await session.scalar(
                select(table)
                .where(
                    *scope,
                    table.status == COVERAGE_INGESTED,
                    or_(table.range_end == start, table.range_start == end),
                )
                .order_by(table.range_start)
                .limit(1)
                .with_for_update()
            )
            if neighbour is not None:
                if neighbour.range_end == start:
                    neighbour.range_end = end
                else:
                    neighbour.range_start = start
                neighbour.listed_count = (
                    None
                    if neighbour.listed_count is None or listed is None
                    else neighbour.listed_count + listed
                )
                neighbour.ingested_count += ingested
                neighbour.job_id = run.job_id
                return
        session.add(
            table(
                owner_id=run.owner_id,
                repository_id=self.repo.repository_id,
                stream=STREAM_COMMITS,
                range_start=start,
                range_end=end,
                status=status,
                listed_count=listed,
                ingested_count=ingested,
                excluded_count=excluded,
                reason=reason,
                job_id=run.job_id,
            )
        )
        await session.flush()
        await self._bump_usage(session, intervals=1)

    async def _carve(
        self, session: AsyncSession, start: datetime, end: datetime
    ) -> None:
        """Withdraw coverage claims over [start, end) (truthful downgrade).

        Intervals overlapping the range are trimmed or split; trimmed pieces
        keep their status with ``listed_count`` unknown and ``ingested_count``
        recounted from the stored rows. Only coverage metadata changes.
        """
        if start >= end:
            return
        run = self.run
        table = IngestionCoverageInterval
        rows = list(
            await session.scalars(
                select(table)
                .where(
                    table.owner_id == run.owner_id,
                    table.repository_id == self.repo.repository_id,
                    table.stream == STREAM_COMMITS,
                    table.range_start < end,
                    table.range_end > start,
                )
                .with_for_update()
            )
        )
        removed = 0
        for row in rows:
            pieces = []
            if row.range_start < start:
                pieces.append((row.range_start, start))
            if row.range_end > end:
                pieces.append((end, row.range_end))
            await session.execute(delete(table).where(table.id == row.id))
            removed += 1
            for piece_start, piece_end in pieces:
                session.add(
                    table(
                        owner_id=run.owner_id,
                        repository_id=self.repo.repository_id,
                        stream=STREAM_COMMITS,
                        range_start=piece_start,
                        range_end=piece_end,
                        status=row.status,
                        listed_count=None,
                        ingested_count=await self._stored_between(
                            session, piece_start, piece_end
                        ),
                        excluded_count=None,
                        reason=row.reason,
                        job_id=row.job_id,
                    )
                )
                removed -= 1
        await session.flush()
        if removed:
            await self._bump_usage(session, intervals=-removed)

    async def _touch_cursor(
        self, state: RepositorySyncState, commits: list[ListedCommit]
    ) -> None:
        newest = max((c.committed_at for c in commits), default=None)
        if newest is not None and (
            state.cursor_committed_at is None or newest > state.cursor_committed_at
        ):
            state.cursor_committed_at = newest
        if state.commits_status in ("never", "error"):
            state.commits_status = "ok"
            state.commits_last_error = None

    async def _bump_usage(
        self,
        session: AsyncSession,
        *,
        commits: int = 0,
        intervals: int = 0,
        text_bytes: int = 0,
        commit_files: int = 0,
        pull_requests: int = 0,
        pull_heads: int = 0,
        pull_reviews: int = 0,
        manifests: int = 0,
        manifest_dependencies: int = 0,
    ) -> None:
        run = self.run
        ingested = commits > 0 or pull_requests > 0 or manifests > 0
        stmt = pg_insert(RepositoryStorageUsage).values(
            owner_id=run.owner_id,
            repository_id=self.repo.repository_id,
            commits_rows=max(commits, 0),
            coverage_interval_rows=max(intervals, 0),
            commit_files_rows=max(commit_files, 0),
            pull_requests_rows=max(pull_requests, 0),
            pull_request_heads_rows=max(pull_heads, 0),
            pull_request_reviews_rows=max(pull_reviews, 0),
            manifests_rows=max(manifests, 0),
            manifest_dependency_rows=max(manifest_dependencies, 0),
            text_bytes=max(text_bytes, 0),
            first_ingested_at=run.now if ingested else None,
            last_ingested_at=run.now if ingested else None,
        )
        usage = RepositoryStorageUsage
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[usage.repository_id, usage.owner_id],
                set_={
                    "commits_rows": usage.commits_rows + commits,
                    "coverage_interval_rows": usage.coverage_interval_rows + intervals,
                    "commit_files_rows": usage.commit_files_rows + commit_files,
                    "pull_requests_rows": usage.pull_requests_rows + pull_requests,
                    "pull_request_heads_rows": usage.pull_request_heads_rows
                    + pull_heads,
                    "pull_request_reviews_rows": usage.pull_request_reviews_rows
                    + pull_reviews,
                    "manifests_rows": usage.manifests_rows + manifests,
                    "manifest_dependency_rows": usage.manifest_dependency_rows
                    + manifest_dependencies,
                    "text_bytes": usage.text_bytes + text_bytes,
                    "first_ingested_at": func.coalesce(
                        usage.first_ingested_at, stmt.excluded.first_ingested_at
                    ),
                    "last_ingested_at": func.coalesce(
                        stmt.excluded.last_ingested_at, usage.last_ingested_at
                    ),
                    "updated_at": func.now(),
                },
            )
        )

    async def _bump_job(
        self,
        session: AsyncSession,
        *,
        discovered: int = 0,
        details_fetched: int = 0,
        details_unavailable: int = 0,
        files_stored: int = 0,
        pulls: int = 0,
        reviews: int = 0,
        manifests: int = 0,
    ) -> None:
        await session.execute(
            update(SyncJob)
            .where(SyncJob.id == self.run.job_id)
            .values(
                commits_discovered=func.coalesce(SyncJob.commits_discovered, 0)
                + discovered,
                commit_details_fetched=func.coalesce(SyncJob.commit_details_fetched, 0)
                + details_fetched,
                commit_details_unavailable=func.coalesce(
                    SyncJob.commit_details_unavailable, 0
                )
                + details_unavailable,
                commit_files_stored=func.coalesce(SyncJob.commit_files_stored, 0)
                + files_stored,
                pulls_ingested=func.coalesce(SyncJob.pulls_ingested, 0) + pulls,
                pull_reviews_stored=func.coalesce(SyncJob.pull_reviews_stored, 0)
                + reviews,
                manifests_ingested=func.coalesce(SyncJob.manifests_ingested, 0)
                + manifests,
            )
        )
