"""One slice of a deep (M1.5) job: selection, then commits per repository.

A deep job runs for the token's own account only (owner = developer). Its
work is cut into slices: a slice ends when the job's time slice is used up
(``sliced``: the job re-queues at once), when the rate controller pauses
(``paused``: re-queued with ``not_before``), or when every selected
repository finished its pass in this job (``completed``).

Every unit is idempotent and committed on its own, so a slice can stop at any
point (pause, timeout, crash) and the next slice resumes from the data:
repositories whose pass this job already finished are skipped, pending
details are found by their status, and backfill continues from the
repository's resolved range.
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.errors import GitHubApiError
from app.github import GitHubClient
from app.models import (
    SELECTION_SELECTED,
    Developer,
    Repository,
    RepositorySyncState,
    SyncJob,
)
from app.services.deep.commits import (
    RepositoryCommitIngestor,
    RepoTarget,
    RunContext,
    SliceEnd,
)
from app.services.deep.github_api import (
    REASON_SERVER_ERROR,
    DeepGitHub,
    DeepUnavailable,
)
from app.services.deep.rate_budget import BudgetRegistry, RatePause
from app.services.deep.scan_summary import log_summary, unfinished_outcome
from app.services.deep.selection import apply_selection, build_inventory
from app.services.deep.signal_store import SignalStore, slice_reserve
from app.services.ingestion import IngestionService

logger = logging.getLogger("trace.deep")

OUTCOME_COMPLETED = "completed"
OUTCOME_PAUSED = "paused"
OUTCOME_SLICED = "sliced"

PAUSE_GITHUB_UNAVAILABLE = "github_unavailable"
INVENTORY_RETRY_BASE_SECONDS = 60.0
INVENTORY_RETRY_MAX_SECONDS = 900.0


def inventory_failure(
    exc: DeepUnavailable,
    *,
    previous_reason: str | None,
    postponements: int,
    now_ts: float,
) -> Exception:
    """What a failed repository inventory does to the job.

    Transient (5xx, network, unparseable body: ``server_error``) -> a durable
    ``RatePause`` with exponential backoff, 60 s doubling to at most 900 s,
    growing only while the job's previous pause was also this one. GitHub
    answering 404 / 403 (not a rate limit) / 409 / 422 for the token's own
    repository listing is permanent -> ``GitHubApiError``: the job fails with
    the reason instead of retrying forever. (401 already raises
    ``GitHubApiError``; rate limits already raise ``RatePause``.)
    """
    if exc.reason != REASON_SERVER_ERROR:
        return GitHubApiError(
            f"deep inventory unavailable: GitHub answered {exc.status} "
            f"({exc.reason}) for {exc.path}"
        )
    streak = postponements if previous_reason == PAUSE_GITHUB_UNAVAILABLE else 0
    delay = min(
        INVENTORY_RETRY_BASE_SECONDS * 2 ** min(streak, 10),
        INVENTORY_RETRY_MAX_SECONDS,
    )
    return RatePause(now_ts + delay, PAUSE_GITHUB_UNAVAILABLE)


@dataclass(frozen=True)
class DeepOutcome:
    status: str
    pause: RatePause | None = None
    # completed only: True when the job left work undone or unknown.
    incomplete: bool | None = None


class DeepSyncService:
    def __init__(
        self,
        github: GitHubClient,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        budgets: BudgetRegistry,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._github = github
        self._session_factory = session_factory
        self._settings = settings
        self._budgets = budgets
        self._now = now
        self._monotonic = monotonic

    async def run(
        self, job_id: str, token: str, *, slice_seconds: float
    ) -> DeepOutcome:
        settings = self._settings
        slice_end = self._monotonic() + slice_seconds
        async with self._session_factory() as session:
            job = await session.get(SyncJob, job_id)
            owner = await session.get(Developer, job.owner_id) if job else None
        if job is None or owner is None or job.developer_id != owner.id:
            raise GitHubApiError(
                "deep sync runs only for the token owner's own account"
            )
        now = self._now().replace(microsecond=0)
        api = DeepGitHub(
            self._github,
            token,
            self._budgets.for_token(token),
            retries=settings.github_retries,
            time_left=lambda: slice_end - self._monotonic(),
        )
        run = RunContext(
            job_id=job_id,
            owner_id=owner.id,
            developer_id=owner.id,
            login=owner.username,
            api=api,
            session_factory=self._session_factory,
            now=now,
            window_start=now - timedelta(days=settings.deep_history_days),
            commit_budget=settings.deep_commits_per_repo_run,
            overlap=timedelta(days=settings.deep_incremental_overlap_days),
            detail_max_attempts=settings.deep_detail_max_attempts,
            detail_retry_after=timedelta(days=settings.deep_detail_retry_days),
            file_budget=settings.deep_file_rows_per_repo_run,
            pull_budget=settings.deep_pulls_per_repo_run,
            developer_github_id=owner.github_id,
            deadline_passed=lambda: self._monotonic() >= slice_end,
            signals=(
                SignalStore(
                    self._session_factory,
                    job_id=job_id,
                    owner_id=owner.id,
                    now=now,
                    time_left=lambda: slice_end - self._monotonic(),
                    reserve=slice_reserve(slice_seconds),
                )
                if settings.code_signals_enabled
                else None
            ),
        )
        ended: str | None = None  # unless the slice fails or is cancelled
        try:
            await api.prime()
            if job.repos_selected is None:
                try:
                    inventory = await build_inventory(
                        api,
                        login=owner.username,
                        owner_github_id=owner.github_id,
                        window_start=run.window_start,
                        walk_started=now,
                    )
                except DeepUnavailable as exc:
                    logger.warning("deep job %s inventory failed: %s", job_id, exc)
                    raise inventory_failure(
                        exc,
                        previous_reason=job.paused_reason,
                        postponements=job.budget_postponements or 0,
                        now_ts=self._now().timestamp(),
                    ) from exc
                await apply_selection(
                    self._session_factory,
                    IngestionService(self._github, self._session_factory),
                    job_id=job_id,
                    owner_id=owner.id,
                    developer_id=owner.id,
                    inventory=inventory,
                    max_repositories=settings.deep_max_repositories,
                    now=now,
                )
            for target in await self._pending_targets(job_id, owner.id):
                run.check_deadline()
                await RepositoryCommitIngestor(run, target).ingest()
        except RatePause as pause:
            logger.info("deep job %s paused: %s", job_id, pause.reason)
            ended = OUTCOME_PAUSED
            return DeepOutcome(OUTCOME_PAUSED, pause=pause)
        except SliceEnd:
            ended = OUTCOME_SLICED
            return DeepOutcome(OUTCOME_SLICED)
        else:
            incomplete = await self._incomplete(job_id, owner.id)
            ended = OUTCOME_COMPLETED
            return DeepOutcome(OUTCOME_COMPLETED, incomplete=incomplete)
        finally:
            if run.signals is not None:
                log_summary(
                    run.signals.counts, ended or unfinished_outcome(sys.exception())
                )

    async def _selected(self, session: AsyncSession, owner_id: int):
        return await session.execute(
            select(RepositorySyncState, Repository)
            .join(
                Repository,
                (Repository.id == RepositorySyncState.repository_id)
                & (Repository.owner_id == RepositorySyncState.owner_id),
            )
            .where(
                RepositorySyncState.owner_id == owner_id,
                RepositorySyncState.selection_status == SELECTION_SELECTED,
                Repository.developer_id == owner_id,
                # Its stored full_name now names another GitHub repository:
                # requests by that name would read the other one's commits.
                Repository.name_superseded_at.is_(None),
            )
            .order_by(RepositorySyncState.selection_rank, Repository.id)
        )

    async def _pending_targets(self, job_id: str, owner_id: int) -> list[RepoTarget]:
        async with self._session_factory() as session:
            rows = (await self._selected(session, owner_id)).all()
        return [
            RepoTarget(
                repository_id=repo.id,
                full_name=repo.full_name,
                default_branch=repo.default_branch,
                pushed_at=repo.pushed_at,
            )
            for state, repo in rows
            if state.last_pass_job_id != job_id
        ]

    async def _incomplete(self, job_id: str, owner_id: int) -> bool:
        async with self._session_factory() as session:
            job = await session.get(SyncJob, job_id)
            rows = (await self._selected(session, owner_id)).all()
        if job.inventory_complete is not True or job.repos_truncated is not False:
            return True
        return any(state.last_pass_complete is not True for state, _ in rows)
