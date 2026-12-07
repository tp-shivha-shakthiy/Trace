"""Background sync-job lifecycle against PostgreSQL.

queued -> running -> succeeded | failed, with atomic claims (no double
execution), a per-job timeout, recovery of jobs lost on restart, failure of
interrupted ``running`` jobs, and re-queueing on graceful stop.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
from app.config import Settings
from app.github import GitHubClient
from app.models import Developer, GithubEvent, Repository, SyncJob
from app.services.jobs import INTERRUPTED_MESSAGE, IngestionJobWorker
from sqlalchemy import func, select, update
from tests.conftest import TEST_DATABASE_URL, make_github_handler


def _github(handler) -> GitHubClient:
    return GitHubClient(
        Settings(database_url=TEST_DATABASE_URL, github_token=None, github_retries=0),
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://api.github.com",
        ),
    )


def _worker(session_factory, handler, **options) -> IngestionJobWorker:
    options.setdefault("concurrency", 1)
    options.setdefault("queued_min_age_seconds", 0)
    return IngestionJobWorker(session_factory, _github(handler), **options)


class Counting:
    def __init__(self, handler):
        self._handler = handler
        self.user_calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            self.user_calls += 1
        return self._handler(request)


async def _wait(worker, job_id: str, status: str, timeout: float = 15.0) -> SyncJob:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        job = await worker.get_job(job_id)
        if job is not None and job.status == status:
            return job
        await asyncio.sleep(0.05)
    job = await worker.get_job(job_id)
    raise AssertionError(f"job {job_id} is {job and job.status}, not {status}")


async def _insert_job(session_factory, **values) -> str:
    async with session_factory() as session:
        async with session.begin():
            job = SyncJob(developer_username="octocat", **values)
            session.add(job)
        return job.id


async def _count(session_factory, model) -> int:
    async with session_factory() as session:
        return await session.scalar(select(func.count()).select_from(model))


async def test_transitions_queued_running_succeeded_with_timestamps(session_factory):
    started = asyncio.Event()
    release = asyncio.Event()
    base = make_github_handler()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            started.set()
            await release.wait()
        return base(request)

    worker = _worker(session_factory, handler)
    job_id = await _insert_job(session_factory)
    queued = await worker.get_job(job_id)
    assert (queued.status, queued.started_at) == ("queued", None)

    await worker.start()
    try:
        await asyncio.wait_for(started.wait(), 10)
        running = await worker.get_job(job_id)
        assert running.status == "running"
        assert running.started_at is not None and running.finished_at is None
        release.set()
        done = await _wait(worker, job_id, "succeeded")
    finally:
        await worker.stop()

    assert done.finished_at >= done.started_at
    assert done.error_message is None


async def test_job_delivered_twice_runs_once(session_factory):
    counting = Counting(make_github_handler())
    worker = _worker(session_factory, counting, concurrency=2)
    await worker.start()
    try:
        job_id = await worker.create_and_enqueue("octocat")
        await worker._enqueue(job_id)  # a second delivery of the same id
        await _wait(worker, job_id, "succeeded")
        await worker._queue.join()
    finally:
        await worker.stop()

    assert counting.user_calls == 1


async def test_two_workers_sharing_the_database_run_a_job_once(session_factory):
    """Two processes (e.g. old and new instance during a deploy)."""
    counting = Counting(make_github_handler())
    job_id = await _insert_job(session_factory)
    first = _worker(session_factory, counting)
    second = _worker(session_factory, counting)
    await asyncio.gather(first.start(), second.start())
    try:
        await _wait(first, job_id, "succeeded")
        await asyncio.gather(first._queue.join(), second._queue.join())
    finally:
        await asyncio.gather(first.stop(), second.stop())

    assert counting.user_calls == 1


async def test_queued_job_lost_on_restart_is_recovered_at_start(session_factory):
    # Created by a process that stopped before handing it to a worker.
    job_id = await _insert_job(session_factory)

    worker = _worker(session_factory, make_github_handler())
    await worker.start()
    try:
        job = await _wait(worker, job_id, "succeeded")
    finally:
        await worker.stop()

    assert job.repositories_synced == 3


async def test_recently_created_queued_job_is_left_to_its_creator(session_factory):
    job_id = await _insert_job(session_factory)
    worker = _worker(session_factory, make_github_handler(), queued_min_age_seconds=60)

    requeued, failed = await worker.recover_jobs()

    assert (requeued, failed) == ([], [])
    assert (await worker.get_job(job_id)).status == "queued"


async def test_stale_running_job_is_failed_fresh_one_is_left(session_factory):
    old = datetime.now(UTC) - timedelta(minutes=30)
    stale_id = await _insert_job(session_factory, status="running", started_at=old)
    fresh_id = await _insert_job(
        session_factory, status="running", started_at=datetime.now(UTC)
    )
    worker = _worker(
        session_factory,
        make_github_handler(),
        job_timeout_seconds=600,
        stale_grace_seconds=60,
    )

    requeued, failed = await worker.recover_jobs()

    assert failed == [stale_id]
    stale = await worker.get_job(stale_id)
    assert (stale.status, stale.error_message) == ("failed", INTERRUPTED_MESSAGE)
    assert stale.finished_at is not None
    assert (await worker.get_job(fresh_id)).status == "running"
    assert requeued == []


async def test_periodic_sweep_fails_jobs_interrupted_after_startup(session_factory):
    worker = _worker(
        session_factory,
        make_github_handler(),
        job_timeout_seconds=0.2,
        stale_grace_seconds=0.1,
        recovery_interval_seconds=0.1,
    )
    await worker.start()
    try:
        # A crashed process left this job running after this one started.
        job_id = await _insert_job(
            session_factory, status="running", started_at=datetime.now(UTC)
        )
        job = await _wait(worker, job_id, "failed", timeout=10)
    finally:
        await worker.stop()

    assert job.error_message == INTERRUPTED_MESSAGE


async def test_sync_exceeding_timeout_fails_and_rolls_back(session_factory):
    base = make_github_handler()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat/events":
            await asyncio.sleep(30)  # stalls after user and repos were read
        return base(request)

    worker = _worker(session_factory, handler, job_timeout_seconds=0.5)
    await worker.start()
    try:
        job_id = await worker.create_and_enqueue("octocat")
        job = await _wait(worker, job_id, "failed")
    finally:
        await worker.stop()

    assert "timed out" in (job.error_message or "")
    assert await _count(session_factory, Developer) == 0
    assert await _count(session_factory, Repository) == 0
    assert await _count(session_factory, GithubEvent) == 0


async def test_graceful_stop_requeues_running_job_and_next_worker_finishes_it(
    session_factory,
):
    started = asyncio.Event()
    base = make_github_handler()

    async def hanging(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat/events":
            started.set()
            await asyncio.sleep(30)
        return base(request)

    first = _worker(session_factory, hanging)
    await first.start()
    job_id = await first.create_and_enqueue("octocat")
    await asyncio.wait_for(started.wait(), 10)
    await first.stop()  # e.g. a deploy replaces this instance

    requeued = await first.get_job(job_id)
    assert (requeued.status, requeued.started_at) == ("queued", None)
    assert await _count(session_factory, Repository) == 0  # rolled back

    second = _worker(session_factory, make_github_handler())
    await second.start()
    try:
        job = await _wait(second, job_id, "succeeded")
    finally:
        await second.stop()
    assert job.repositories_synced == 3


async def test_failure_is_final_and_not_overwritten(session_factory):
    job_id = await _insert_job(session_factory, status="failed", error_message="x")
    counting = Counting(make_github_handler())
    worker = _worker(session_factory, counting)
    await worker.start()
    try:
        await worker._enqueue(job_id)
        await worker._queue.join()
    finally:
        await worker.stop()

    job = await worker.get_job(job_id)
    assert (job.status, job.error_message) == ("failed", "x")
    assert counting.user_calls == 0


async def test_succeeded_job_is_not_marked_failed_by_late_errors(session_factory):
    worker = _worker(session_factory, make_github_handler())
    await worker.start()
    try:
        job_id = await worker.create_and_enqueue("octocat")
        await _wait(worker, job_id, "succeeded")
    finally:
        await worker.stop()

    await worker._mark_failed(job_id, "late error")

    job = await worker.get_job(job_id)
    assert (job.status, job.error_message) == ("succeeded", None)


async def test_recovery_sweep_survives_database_errors(session_factory, caplog):
    worker = _worker(session_factory, make_github_handler())
    calls = {"n": 0}
    real = worker.recover_jobs

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database unavailable")
        return await real()

    worker.recover_jobs = flaky
    worker._recovery_interval = 0.05
    job_id = await _insert_job(session_factory)
    await worker.start()
    try:
        await _wait(worker, job_id, "succeeded")
    finally:
        await worker.stop()

    assert calls["n"] >= 2
    assert "recovery sweep failed" in caplog.text


async def test_running_job_without_started_at_uses_created_at(session_factory):
    job_id = await _insert_job(session_factory, status="running", started_at=None)
    async with session_factory() as session:
        await session.execute(
            update(SyncJob)
            .where(SyncJob.id == job_id)
            .values(created_at=datetime.now(UTC) - timedelta(hours=2))
        )
        await session.commit()
    worker = _worker(session_factory, make_github_handler(), job_timeout_seconds=60)

    _, failed = await worker.recover_jobs()

    assert failed == [job_id]
