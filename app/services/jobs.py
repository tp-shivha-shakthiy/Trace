"""In-process asynchronous ingestion worker, with PostgreSQL as the job record.

The background worker is an ``asyncio`` task pool over an in-process
``asyncio.Queue`` of sync-job ids. It is started/stopped by the FastAPI
lifespan and processes jobs independently of request/response handling:

    POST /api/v1/sync  -->  create SyncJob row (queued)  -->  enqueue job id
    worker task        -->  claim row (queued -> running) -->  IngestionService
    job row            -->  running -> succeeded | failed (+ counts)

No extra infrastructure (no Celery/Redis): ``sync_jobs`` is the durable
record, and the queue is only a delivery hint. The lifecycle is made safe
by the database rather than by the queue:

* **Claim.** A job moves ``queued -> running`` only through a conditional
  ``UPDATE ... WHERE status = 'queued'``, so a job id delivered twice (or to
  two processes) runs once.
* **Timeout.** A sync that exceeds ``job_timeout_seconds`` is cancelled and
  marked failed; its ingestion transaction rolls back.
* **Recovery sweep.** At start and then every ``recovery_interval_seconds``:
  queued jobs this process does not hold (lost when a process stopped) are
  re-enqueued, and ``running`` jobs older than the timeout plus a grace
  period are marked failed as interrupted. Nothing that old can still be
  running anywhere, because every worker enforces the timeout, so the sweep
  is safe while an old and a new instance overlap during a deploy.
* **Graceful stop.** Jobs this process was running when it stops are put
  back to ``queued`` for the next sweep.

Jobs are not retried automatically after they fail; GitHub calls inside a
sync are retried by ``GitHubClient``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.errors import GitHubError
from app.github import GitHubClient
from app.models import Developer, FetchedDeveloper, SyncJob
from app.services.domains import DomainInference
from app.services.ingestion import IngestionService

logger = logging.getLogger("trace.jobs")

JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_FAILED = "failed"

INTERRUPTED_MESSAGE = (
    "interrupted: the worker stopped or crashed before the sync finished"
)


class IngestionJobWorker:
    """Pulls sync-job ids from a queue and processes them in background tasks."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        github: GitHubClient,
        domain_inference: DomainInference | None = None,
        concurrency: int = 2,
        language_repos_limit: int = 10,
        *,
        job_timeout_seconds: float = 900.0,
        recovery_interval_seconds: float = 60.0,
        stale_grace_seconds: float = 60.0,
        queued_min_age_seconds: float = 10.0,
    ) -> None:
        self._session_factory = session_factory
        self._github = github
        self._domains = domain_inference
        self._concurrency = concurrency or 1
        self._language_repos_limit = language_repos_limit
        self._job_timeout = job_timeout_seconds
        self._recovery_interval = recovery_interval_seconds
        self._stale_after = timedelta(seconds=job_timeout_seconds + stale_grace_seconds)
        self._queued_min_age = timedelta(seconds=queued_min_age_seconds)
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        # Job ids handed to this process's queue and not yet finished here.
        self._held: set[str] = set()
        # Job ids this process has claimed and is running.
        self._active: set[str] = set()

    async def start(self) -> None:
        if self._tasks:
            return
        logger.info("starting %d ingestion workers", self._concurrency)
        self._tasks = [
            asyncio.create_task(self._worker(index), name=f"ingestion-{index}")
            for index in range(self._concurrency)
        ]
        self._tasks.append(
            asyncio.create_task(self._recovery_loop(), name="ingestion-recovery")
        )

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            results = await asyncio.gather(*self._tasks, return_exceptions=True)
            for task, result in zip(self._tasks, results, strict=True):
                if isinstance(result, asyncio.CancelledError):
                    continue
                if isinstance(result, Exception):
                    logger.error(
                        "ingestion worker %s failed: %s", task.get_name(), result
                    )
        self._tasks = []
        await self._requeue_interrupted()
        await self._github.aclose()

    async def create_and_enqueue(
        self,
        username: str,
        *,
        use_token: bool = False,
        owner_id: int | None = None,
    ) -> str:
        """Create a persisted ``queued`` job and hand its id to the queue.

        ``use_token=True`` authorizes the worker to run this job with the
        developer's stored OAuth token (ingesting private data). Only the
        account owner should create token-backed jobs.
        """
        async with self._session_factory() as session:
            job = SyncJob(
                developer_username=username,
                use_token=use_token,
                owner_id=owner_id,
            )
            session.add(job)
            await session.commit()
            job_id = job.id
        await self._enqueue(job_id)
        return job_id

    async def get_job(self, job_id: str) -> SyncJob | None:
        async with self._session_factory() as session:
            return await session.get(SyncJob, job_id)

    async def recover_jobs(self) -> tuple[list[str], list[str]]:
        """Run one recovery sweep; return (re-enqueued ids, failed ids)."""
        async with self._session_factory() as session:
            stale = (
                await session.scalars(
                    update(SyncJob)
                    .where(
                        SyncJob.status == JOB_RUNNING,
                        func.coalesce(SyncJob.started_at, SyncJob.created_at)
                        < func.now() - self._stale_after,
                    )
                    .values(
                        status=JOB_FAILED,
                        error_message=INTERRUPTED_MESSAGE,
                        finished_at=func.now(),
                    )
                    .returning(SyncJob.id)
                )
            ).all()
            queued = (
                await session.scalars(
                    select(SyncJob.id)
                    .where(
                        SyncJob.status == JOB_QUEUED,
                        SyncJob.created_at < func.now() - self._queued_min_age,
                    )
                    .order_by(SyncJob.created_at)
                )
            ).all()
            await session.commit()
        for job_id in stale:
            logger.warning("job %s marked failed: %s", job_id, INTERRUPTED_MESSAGE)
        requeued = [job_id for job_id in queued if job_id not in self._held]
        for job_id in requeued:
            logger.info("re-enqueueing queued job %s", job_id)
            await self._enqueue(job_id)
        return requeued, list(stale)

    async def _enqueue(self, job_id: str) -> None:
        self._held.add(job_id)
        await self._queue.put(job_id)

    async def _recovery_loop(self) -> None:
        while True:
            try:
                await self.recover_jobs()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - e.g. database still unavailable
                logger.exception("sync job recovery sweep failed; will retry")
            await asyncio.sleep(self._recovery_interval)

    async def _worker(self, index: int) -> None:
        logger.info("ingestion worker %d ready", index)
        while True:
            job_id = await self._queue.get()
            try:
                await self._process_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("unexpected worker error for job %s", job_id)
                await self._mark_failed(job_id, f"internal error: {exc}")
            finally:
                self._held.discard(job_id)
                self._queue.task_done()

    async def _claim(self, job_id: str) -> SyncJob | None:
        """Atomically move a job from queued to running; None if not queued."""
        async with self._session_factory() as session:
            job = await session.scalar(
                update(SyncJob)
                .where(SyncJob.id == job_id, SyncJob.status == JOB_QUEUED)
                .values(status=JOB_RUNNING, started_at=func.now())
                .returning(SyncJob)
            )
            await session.commit()
        return job

    async def _process_job(self, job_id: str) -> None:
        job = await self._claim(job_id)
        if job is None:
            logger.info("job %s is no longer queued; skipping", job_id)
            return
        self._active.add(job_id)
        try:
            await self._run_claimed(job)
        except asyncio.CancelledError:
            # Stopping: leave it in _active so stop() puts it back to queued.
            raise
        except BaseException:
            self._active.discard(job_id)
            raise
        self._active.discard(job_id)

    async def _run_claimed(self, job: SyncJob) -> None:
        job_id = job.id
        token = await self._owner_token(job.owner_id) if job.use_token else None
        service = IngestionService(
            self._github,
            self._session_factory,
            domain_inference=self._domains,
            language_repos_limit=self._language_repos_limit,
        )
        try:
            result = await asyncio.wait_for(
                service.run(
                    job.developer_username,
                    token=token,
                    owner_id=job.owner_id,
                ),
                timeout=self._job_timeout,
            )
        except TimeoutError:
            await self._mark_failed(
                job_id, f"timed out after {self._job_timeout:.0f}s"
            )
            return
        except GitHubError as exc:
            await self._mark_failed(job_id, str(exc))
            return
        except Exception as exc:
            logger.exception("ingestion failed for %s", job.developer_username)
            await self._mark_failed(job_id, str(exc))
            return

        async with self._session_factory() as session:
            stored = await session.get(SyncJob, job_id, with_for_update=True)
            if stored is None or stored.status != JOB_RUNNING:
                logger.warning("job %s finished but is no longer running", job_id)
                return
            stored.status = JOB_SUCCEEDED
            stored.finished_at = datetime.now(UTC)
            stored.developer_id = result.developer_id
            stored.repositories_synced = result.repositories_synced
            stored.events_fetched = result.events_fetched
            stored.events_persisted = result.events_persisted
            stored.events_duplicates = result.events_duplicates
            # Exact pagination outcome, recorded with the success itself.
            stored.repositories_truncated = result.repositories_truncated
            stored.events_truncated = result.events_truncated
            if stored.owner_id is not None:
                await session.execute(
                    pg_insert(FetchedDeveloper)
                    .values(
                        owner_id=stored.owner_id,
                        developer_id=result.developer_id,
                    )
                    .on_conflict_do_nothing(
                        constraint="uq_fetched_developers_owner_target"
                    )
                )
            await session.commit()
        logger.info(
            "job %s succeeded: %d repos, %d events (+%d dup skipped)%s",
            job_id,
            result.repositories_synced,
            result.events_persisted,
            result.events_duplicates,
            " [truncated: page limit reached]"
            if result.repositories_truncated or result.events_truncated
            else "",
        )

    async def _owner_token(self, owner_id: int | None) -> str | None:
        """Return the requesting owner's stored OAuth token, if any.

        Token-backed jobs are only created by the account owner for their own
        username, so the token is read from the owner's row (by id, which
        never moves between GitHub accounts, unlike a username). Ingestion
        then checks the token's account matches the synced username.
        """
        if owner_id is None:
            return None
        async with self._session_factory() as session:
            return await session.scalar(
                select(Developer.github_token).where(Developer.id == owner_id)
            )

    async def _requeue_interrupted(self) -> None:
        """Put jobs this process was running back to queued (graceful stop)."""
        if not self._active:
            return
        interrupted = list(self._active)
        self._active.clear()
        try:
            async with self._session_factory() as session:
                await session.execute(
                    update(SyncJob)
                    .where(SyncJob.id.in_(interrupted), SyncJob.status == JOB_RUNNING)
                    .values(status=JOB_QUEUED, started_at=None)
                )
                await session.commit()
        except Exception:  # noqa: BLE001 - the sweep fails them later instead
            logger.exception("could not re-queue interrupted jobs %s", interrupted)
            return
        logger.info("re-queued interrupted jobs %s", interrupted)

    async def _mark_failed(self, job_id: str, error_message: str) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(SyncJob)
                .where(
                    SyncJob.id == job_id,
                    SyncJob.status.in_((JOB_QUEUED, JOB_RUNNING)),
                )
                .values(
                    status=JOB_FAILED,
                    error_message=error_message,
                    finished_at=func.now(),
                )
            )
            await session.commit()
