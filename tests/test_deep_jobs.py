"""Deep (M1.5) jobs in the background worker: creation, pause and resume.

* a deep job is queued only after a succeeded, token-backed profile sync of
  the owner's own account, and only when ``deep_sync_enabled`` and the
  owner's GitHub id is allowlisted (default deny);
* the allowlist is checked again when a deep job is claimed and in every
  recovery sweep, so queued or paused jobs stop once they are not permitted;
* a queued job with ``not_before`` in the future is neither claimed nor
  re-enqueued; once it is due, the recovery sweep re-enqueues it;
* a paused slice re-queues the job with ``not_before`` and the rate-limit
  snapshot; a used-up time slice re-queues it at once; a completed run
  succeeds with ``deep_incomplete`` recorded.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app.config import Settings
from app.errors import GitHubApiError
from app.github import GitHubClient
from app.models import Developer, SyncJob
from app.services.deep.rate_budget import RatePause
from app.services.deep.service import (
    OUTCOME_COMPLETED,
    OUTCOME_PAUSED,
    OUTCOME_SLICED,
    DeepOutcome,
)
from app.services.jobs import DEEP_NOT_PERMITTED_MESSAGE, IngestionJobWorker
from sqlalchemy import func, select, update
from tests.conftest import TEST_DATABASE_URL, make_github_handler, make_user


def _settings(**overrides) -> Settings:
    return Settings(
        database_url=TEST_DATABASE_URL, github_token=None, github_retries=0, **overrides
    )


def _github() -> GitHubClient:
    return GitHubClient(
        _settings(),
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(make_github_handler()),
            base_url="https://api.github.com",
        ),
    )


class StubDeep:
    """Stands in for DeepSyncService: returns scripted outcomes."""

    def __init__(self, *outcomes: DeepOutcome) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, float]] = []

    async def run(self, job_id: str, token: str, *, slice_seconds: float):
        self.calls.append((job_id, slice_seconds))
        return self.outcomes.pop(0)


# The owner in these tests is make_user()'s GitHub account.
OWNER_GITHUB_ID = make_user()["id"]
DEEP_ALLOWED = {
    "deep_sync_enabled": True,
    "deep_sync_allowed_github_ids": str(OWNER_GITHUB_ID),
}


def _worker(session_factory, *, deep=None, **settings) -> IngestionJobWorker:
    """A worker with deep sync enabled for the owner, unless overridden."""
    settings = {**DEEP_ALLOWED, **settings}
    return IngestionJobWorker(
        session_factory,
        _github(),
        concurrency=1,
        queued_min_age_seconds=0,
        job_timeout_seconds=100,
        settings=_settings(**settings),
        deep_service=deep,
    )


async def _owner(session_factory) -> int:
    user = make_user()
    async with session_factory() as session, session.begin():
        developer = Developer(
            github_id=user["id"],
            username=user["login"],
            followers=0,
            following=0,
            public_repos=0,
            github_token="owner-token",
        )
        session.add(developer)
        await session.flush()
        return developer.id


async def _profile_job(session_factory, owner_id: int, *, use_token=True) -> SyncJob:
    async with session_factory() as session, session.begin():
        job = SyncJob(
            developer_username="octocat",
            owner_id=owner_id,
            use_token=use_token,
            status="running",
        )
        session.add(job)
    async with session_factory() as session:
        return await session.get(SyncJob, job.id)


async def _deep_jobs(session_factory, owner_id: int) -> list[SyncJob]:
    async with session_factory() as session:
        return list(
            await session.scalars(
                select(SyncJob).where(
                    SyncJob.owner_id == owner_id, SyncJob.kind == "deep"
                )
            )
        )


async def test_deep_job_follows_own_token_backed_profile_sync(session_factory):
    owner = await _owner(session_factory)
    worker = _worker(session_factory)

    await worker._run_claimed(await _profile_job(session_factory, owner))
    (deep,) = await _deep_jobs(session_factory, owner)
    assert (deep.status, deep.developer_id, deep.use_token) == ("queued", owner, True)
    assert deep.id in worker._held

    # A second profile sync while the deep job is queued adds no second one.
    await worker._run_claimed(await _profile_job(session_factory, owner))
    assert len(await _deep_jobs(session_factory, owner)) == 1


async def test_no_deep_job_when_disabled_or_not_token_backed(session_factory):
    owner = await _owner(session_factory)
    await _worker(session_factory, deep_sync_enabled=False)._run_claimed(
        await _profile_job(session_factory, owner)
    )
    await _worker(session_factory)._run_claimed(
        await _profile_job(session_factory, owner, use_token=False)
    )
    assert await _deep_jobs(session_factory, owner) == []


async def _queued_deep(session_factory, owner: int, **values) -> str:
    async with session_factory() as session, session.begin():
        job = SyncJob(
            kind="deep",
            developer_username="octocat",
            developer_id=owner,
            owner_id=owner,
            use_token=True,
            status="queued",
            **values,
        )
        session.add(job)
    return job.id


async def test_not_before_blocks_claim_and_sweep_until_due(session_factory):
    owner = await _owner(session_factory)
    job_id = await _queued_deep(
        session_factory, owner, not_before=datetime.now(UTC) + timedelta(hours=1)
    )
    worker = _worker(session_factory)

    assert await worker._claim(job_id) is None
    requeued, _ = await worker.recover_jobs()
    assert job_id not in requeued

    async with session_factory() as session, session.begin():
        await session.execute(
            update(SyncJob)
            .where(SyncJob.id == job_id)
            .values(not_before=func.now() - timedelta(seconds=1))
        )
    requeued, _ = await worker.recover_jobs()
    assert job_id in requeued
    claimed = await worker._claim(job_id)
    assert claimed is not None and claimed.status == "running"


async def test_paused_slice_requeues_with_not_before_and_rate_snapshot(
    session_factory,
):
    owner = await _owner(session_factory)
    job_id = await _queued_deep(session_factory, owner)
    resume = datetime.now(UTC) + timedelta(minutes=30)
    pause = RatePause(
        resume.timestamp(),
        "primary_limit",
        limit=5000,
        remaining=0,
        reset_at=resume.timestamp() - 3,
    )
    deep = StubDeep(DeepOutcome(OUTCOME_PAUSED, pause=pause))
    worker = _worker(session_factory, deep=deep)

    job = await worker._claim(job_id)
    await worker._run_claimed(job)

    async with session_factory() as session:
        stored = await session.get(SyncJob, job_id)
    assert stored.status == "queued" and stored.started_at is None
    assert stored.paused_reason == "primary_limit"
    assert abs((stored.not_before - resume).total_seconds()) < 1
    assert (stored.rate_limit_limit, stored.rate_limit_remaining) == (5000, 0)
    assert stored.budget_postponements == 1
    # Slices always end well before the job timeout (100 s here).
    assert deep.calls[0][1] <= 80
    assert job_id not in worker._held  # resumed by the sweep, not at once


async def test_time_slice_requeues_immediately_then_completes(session_factory):
    owner = await _owner(session_factory)
    job_id = await _queued_deep(session_factory, owner)
    deep = StubDeep(
        DeepOutcome(OUTCOME_SLICED),
        DeepOutcome(OUTCOME_COMPLETED, incomplete=True),
    )
    worker = _worker(session_factory, deep=deep)

    await worker._run_claimed(await worker._claim(job_id))
    async with session_factory() as session:
        stored = await session.get(SyncJob, job_id)
    assert (stored.status, stored.paused_reason) == ("queued", "time_slice")
    assert job_id in worker._held

    await worker._run_claimed(await worker._claim(job_id))
    async with session_factory() as session:
        stored = await session.get(SyncJob, job_id)
    assert stored.status == "succeeded"
    assert stored.deep_incomplete is True
    assert stored.finished_at is not None


async def test_deep_job_without_owner_token_fails_cleanly(session_factory):
    owner = await _owner(session_factory)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(Developer).where(Developer.id == owner).values(github_token=None)
        )
    job_id = await _queued_deep(session_factory, owner)
    deep = StubDeep()
    worker = _worker(session_factory, deep=deep)

    await worker._run_claimed(await worker._claim(job_id))

    async with session_factory() as session:
        stored = await session.get(SyncJob, job_id)
    assert stored.status == "failed"
    assert "token" in stored.error_message
    assert deep.calls == []


async def test_profile_coverage_ignores_deep_jobs(session_factory):
    from app.services.sync_coverage import IngestionLimits, latest_coverage

    owner = await _owner(session_factory)
    worker = _worker(session_factory, deep_sync_enabled=False)
    await worker._run_claimed(await _profile_job(session_factory, owner))
    await _queued_deep(session_factory, owner)

    async with session_factory() as session:
        developer = await session.get(Developer, owner)
        coverage = await latest_coverage(
            session,
            developer=developer,
            owner_id=owner,
            limits=IngestionLimits(repositories=200, events=90),
        )
    assert coverage["latest_attempt_status"] == "succeeded"


class FailingDeep:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def run(self, job_id: str, token: str, *, slice_seconds: float):
        raise self.exc


async def test_permanent_github_failure_fails_the_deep_job_with_its_reason(
    session_factory,
):
    """M7: a permanent inventory failure is recorded with GitHub's answer,
    not as an internal error, and is not re-queued."""
    owner = await _owner(session_factory)
    job_id = await _queued_deep(session_factory, owner)
    message = "deep inventory unavailable: GitHub answered 403 (forbidden)"
    worker = _worker(session_factory, deep=FailingDeep(GitHubApiError(message)))

    await worker._run_claimed(await worker._claim(job_id))

    async with session_factory() as session:
        stored = await session.get(SyncJob, job_id)
    assert stored.status == "failed"
    assert message in stored.error_message
    assert job_id not in worker._held


async def test_paced_wait_pause_requeues_durably_and_resumes_when_due(
    session_factory,
):
    """H3 through the worker lifecycle: queued with not_before (not failed
    on timeout), not claimable until due, then re-enqueued by the sweep."""
    owner = await _owner(session_factory)
    job_id = await _queued_deep(session_factory, owner)
    resume = datetime.now(UTC) + timedelta(minutes=6)
    deep = StubDeep(
        DeepOutcome(OUTCOME_PAUSED, pause=RatePause(resume.timestamp(), "paced_wait")),
        DeepOutcome(OUTCOME_COMPLETED, incomplete=False),
    )
    worker = _worker(session_factory, deep=deep)

    await worker._run_claimed(await worker._claim(job_id))
    async with session_factory() as session:
        stored = await session.get(SyncJob, job_id)
    assert (stored.status, stored.paused_reason) == ("queued", "paced_wait")
    assert abs((stored.not_before - resume).total_seconds()) < 1
    assert await worker._claim(job_id) is None  # not due yet

    async with session_factory() as session, session.begin():
        await session.execute(
            update(SyncJob)
            .where(SyncJob.id == job_id)
            .values(not_before=func.now() - timedelta(seconds=1))
        )
    requeued, failed = await worker.recover_jobs()
    assert job_id in requeued and not failed
    await worker._run_claimed(await worker._claim(job_id))
    async with session_factory() as session:
        assert (await session.get(SyncJob, job_id)).status == "succeeded"


# --- M2.4: default-deny deep-sync allowlist ----------------------------------


async def _stored(session_factory, job_id: str) -> SyncJob:
    async with session_factory() as session:
        return await session.get(SyncJob, job_id)


async def test_allowlisted_owner_gets_a_deep_job(session_factory):
    owner = await _owner(session_factory)
    worker = _worker(
        session_factory,
        deep_sync_allowed_github_ids=f"999, {OWNER_GITHUB_ID}",
    )
    await worker._run_claimed(await _profile_job(session_factory, owner))
    assert len(await _deep_jobs(session_factory, owner)) == 1


async def test_empty_allowlist_creates_no_deep_job(session_factory):
    owner = await _owner(session_factory)
    worker = _worker(session_factory, deep_sync_allowed_github_ids="")
    await worker._run_claimed(await _profile_job(session_factory, owner))
    assert await _deep_jobs(session_factory, owner) == []


async def test_account_not_on_the_allowlist_gets_no_deep_job(session_factory):
    owner = await _owner(session_factory)
    worker = _worker(
        session_factory, deep_sync_allowed_github_ids=str(OWNER_GITHUB_ID + 1)
    )
    await worker._run_claimed(await _profile_job(session_factory, owner))
    assert await _deep_jobs(session_factory, owner) == []


async def test_allowlisted_owner_still_needs_deep_sync_enabled(session_factory):
    owner = await _owner(session_factory)
    worker = _worker(session_factory, deep_sync_enabled=False)
    await worker._run_claimed(await _profile_job(session_factory, owner))
    assert await _deep_jobs(session_factory, owner) == []


@pytest.mark.parametrize(
    "denied",
    [
        {"deep_sync_enabled": False},
        {"deep_sync_allowed_github_ids": ""},
        {"deep_sync_allowed_github_ids": str(OWNER_GITHUB_ID + 1)},
    ],
    ids=["disabled", "empty-allowlist", "not-allowlisted"],
)
async def test_claimed_deep_job_not_permitted_fails_without_running(
    session_factory, denied
):
    """A job queued while permitted does not start once it is not."""
    owner = await _owner(session_factory)
    job_id = await _queued_deep(session_factory, owner)
    deep = StubDeep(DeepOutcome(OUTCOME_COMPLETED, incomplete=False))
    worker = _worker(session_factory, deep=deep, **denied)

    await worker._run_claimed(await worker._claim(job_id))

    stored = await _stored(session_factory, job_id)
    assert stored.status == "failed"
    assert stored.error_message == DEEP_NOT_PERMITTED_MESSAGE
    assert stored.finished_at is not None
    assert deep.calls == []


async def test_recovery_fails_queued_and_paused_deep_jobs_when_disabled(
    session_factory,
):
    owner = await _owner(session_factory)
    paused = await _queued_deep(
        session_factory,
        owner,
        not_before=datetime.now(UTC) + timedelta(hours=1),
        paused_reason="primary_limit",
    )
    worker = _worker(session_factory, deep_sync_enabled=False)

    requeued, failed = await worker.recover_jobs()

    assert paused not in requeued and failed == [paused]
    stored = await _stored(session_factory, paused)
    assert (stored.status, stored.error_message) == (
        "failed",
        DEEP_NOT_PERMITTED_MESSAGE,
    )
    assert paused not in worker._held


async def test_recovery_fails_due_deep_job_of_account_removed_from_allowlist(
    session_factory,
):
    owner = await _owner(session_factory)
    job_id = await _queued_deep(session_factory, owner)
    worker = _worker(session_factory, deep_sync_allowed_github_ids="")

    requeued, failed = await worker.recover_jobs()

    assert job_id not in requeued and failed == [job_id]
    assert (await _stored(session_factory, job_id)).status == "failed"


async def test_recovery_keeps_permitted_deep_jobs_and_profile_jobs(
    session_factory,
):
    owner = await _owner(session_factory)
    deep_id = await _queued_deep(session_factory, owner)
    async with session_factory() as session, session.begin():
        profile = SyncJob(
            developer_username="octocat", owner_id=owner, use_token=True
        )
        session.add(profile)

    permitted = _worker(session_factory)
    requeued, failed = await permitted.recover_jobs()
    assert set(requeued) == {deep_id, profile.id} and failed == []

    # Turning deep sync off never touches profile (non-deep) jobs.
    disabled = _worker(session_factory, deep_sync_enabled=False)
    _requeued, failed = await disabled.recover_jobs()
    assert failed == [deep_id]
    assert (await _stored(session_factory, profile.id)).status == "queued"
