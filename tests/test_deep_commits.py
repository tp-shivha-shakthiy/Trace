"""M1.5 phase 1: deep commit ingestion against PostgreSQL and a fake GitHub.

Every test uses the isolated test database (``TRACE_TEST_DATABASE_URL``) and
``tests.deep_fakes.FakeGitHub`` (``httpx.MockTransport``): nothing reaches
GitHub or any persistent database.
"""

from __future__ import annotations

from datetime import timedelta
from itertools import count

import pytest
from app.config import Settings
from app.errors import GitHubApiError
from app.models import (
    Commit,
    CommitFile,
    CommitFileSignals,
    Developer,
    IngestionCoverageInterval,
    ManifestDependency,
    PullRequest,
    PullRequestHead,
    PullRequestReview,
    Repository,
    RepositoryManifest,
    RepositoryStorageUsage,
    RepositorySyncState,
    SyncJob,
)
from app.services.deep.commits import RepositoryCommitIngestor
from app.services.deep.coverage import repository_commit_coverage
from app.services.deep.rate_budget import BudgetPolicy, BudgetRegistry
from app.services.deep.service import (
    OUTCOME_COMPLETED,
    OUTCOME_PAUSED,
    OUTCOME_SLICED,
    DeepSyncService,
)
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import undefer
from tests.conftest import TEST_DATABASE_URL
from tests.deep_fakes import (
    GITHUB_ID,
    LOGIN,
    NOW,
    FakeGitHub,
    make_commit,
    make_repo_payload,
    sha_for,
)

REPO = f"{LOGIN}/deep-0"
WINDOW_START = NOW - timedelta(days=365)


def _settings(**overrides) -> Settings:
    values = {
        "database_url": TEST_DATABASE_URL,
        "github_token": None,
        "deep_sync_enabled": True,
        "deep_min_request_interval_seconds": 0.0,
        "github_retries": 2,
    }
    values.update(overrides)
    return Settings(**values)


async def _nosleep(_seconds: float) -> None:
    return None


async def _owner(session_factory, *, github_id=GITHUB_ID, username=LOGIN) -> int:
    async with session_factory() as session, session.begin():
        developer = Developer(
            github_id=github_id,
            username=username,
            followers=0,
            following=0,
            public_repos=0,
            github_token="test-token",
        )
        session.add(developer)
        await session.flush()
        return developer.id


async def _job(session_factory, owner_id: int) -> str:
    """A running deep job, as the worker leaves it when it claims one.

    DeepSyncService never changes a job's status (the worker does), and the
    schema allows one queued or running deep job per owner. A test's next
    run therefore first finishes the previous job, as the worker would have
    before a later profile sync could queue a new one.
    """
    async with session_factory() as session, session.begin():
        await session.execute(
            update(SyncJob)
            .where(
                SyncJob.owner_id == owner_id,
                SyncJob.kind == "deep",
                SyncJob.status.in_(("queued", "running")),
            )
            .values(status="succeeded", finished_at=func.now())
        )
        job = SyncJob(
            kind="deep",
            developer_username=LOGIN,
            developer_id=owner_id,
            owner_id=owner_id,
            use_token=True,
            status="running",
            budget_postponements=0,
        )
        session.add(job)
        await session.flush()
        return job.id


async def _run(
    fake: FakeGitHub,
    session_factory,
    job_id: str,
    *,
    now=NOW,
    settings: Settings | None = None,
    slice_seconds: float = 1e9,
    monotonic=None,
):
    settings = settings or _settings()
    budgets = BudgetRegistry(
        BudgetPolicy.from_settings(settings),
        sleep=_nosleep,
        clock=lambda: now.timestamp(),
        jitter=lambda: 2.0,
    )
    service = DeepSyncService(
        fake.client(settings),
        session_factory,
        settings,
        budgets,
        now=lambda: now,
        **({"monotonic": monotonic} if monotonic else {}),
    )
    return await service.run(job_id, "test-token", slice_seconds=slice_seconds)


def _fake(commits: list[dict] | None = None, **options) -> FakeGitHub:
    fake = FakeGitHub(
        repos=[make_repo_payload(0, NOW - timedelta(hours=1))],
        commits={REPO: commits or []},
        **options,
    )
    fake.reset = int((NOW + timedelta(hours=1)).timestamp())
    return fake


def _spread(n: int, span: timedelta, *, start=NOW, repo=REPO, first=1) -> list[dict]:
    """n commits evenly spaced (distinct seconds) back from ``start``."""
    step = span / n
    return [make_commit(repo, first + i, start - step * (i + 1)) for i in range(n)]


async def _commits(session_factory, owner_id: int) -> list[Commit]:
    async with session_factory() as session:
        return list(
            await session.scalars(
                select(Commit)
                .where(Commit.owner_id == owner_id)
                .order_by(Commit.committed_at.desc())
            )
        )


async def _intervals(session_factory, owner_id: int):
    async with session_factory() as session:
        return list(
            await session.scalars(
                select(IngestionCoverageInterval)
                .where(IngestionCoverageInterval.owner_id == owner_id)
                .order_by(IngestionCoverageInterval.range_start)
            )
        )


async def _repo_id(session_factory, owner_id: int, full_name=REPO) -> int:
    async with session_factory() as session:
        return await session.scalar(
            select(Repository.id).where(
                Repository.owner_id == owner_id, Repository.full_name == full_name
            )
        )


async def _state(session_factory, owner_id: int, full_name=REPO):
    repository_id = await _repo_id(session_factory, owner_id, full_name)
    async with session_factory() as session:
        return await session.scalar(
            select(RepositorySyncState).where(
                RepositorySyncState.owner_id == owner_id,
                RepositorySyncState.repository_id == repository_id,
            )
        )


async def _coverage(session_factory, owner_id: int, full_name=REPO) -> dict:
    repository_id = await _repo_id(session_factory, owner_id, full_name)
    async with session_factory() as session:
        return await repository_commit_coverage(
            session, owner_id=owner_id, repository_id=repository_id, history_days=365
        )


async def _assert_counters_match(session_factory, owner_id: int) -> None:
    """repository_storage_usage equals the stored rows, per repository."""
    async with session_factory() as session:
        usage = {
            u.repository_id: u
            for u in await session.scalars(
                select(RepositoryStorageUsage)
                .where(RepositoryStorageUsage.owner_id == owner_id)
                .options(undefer(RepositoryStorageUsage.code_signals_rows))
            )
        }
        commits = dict(
            (
                await session.execute(
                    select(Commit.repository_id, func.count())
                    .where(Commit.owner_id == owner_id)
                    .group_by(Commit.repository_id)
                )
            ).all()
        )
        text_bytes = dict(
            (
                await session.execute(
                    select(
                        Commit.repository_id,
                        func.sum(func.octet_length(Commit.message)),
                    )
                    .where(Commit.owner_id == owner_id)
                    .group_by(Commit.repository_id)
                )
            ).all()
        )
        intervals = dict(
            (
                await session.execute(
                    select(IngestionCoverageInterval.repository_id, func.count())
                    .where(IngestionCoverageInterval.owner_id == owner_id)
                    .group_by(IngestionCoverageInterval.repository_id)
                )
            ).all()
        )
        files = dict(
            (
                await session.execute(
                    select(
                        CommitFile.repository_id,
                        func.count(),
                    )
                    .where(CommitFile.owner_id == owner_id)
                    .group_by(CommitFile.repository_id)
                )
            ).all()
        )
        file_bytes = dict(
            (
                await session.execute(
                    select(
                        CommitFile.repository_id,
                        func.sum(
                            func.octet_length(CommitFile.path)
                            + func.coalesce(
                                func.octet_length(CommitFile.previous_path), 0
                            )
                        ),
                    )
                    .where(CommitFile.owner_id == owner_id)
                    .group_by(CommitFile.repository_id)
                )
            ).all()
        )
        pull_counts = {}
        for model, column in (
            (PullRequest, "pull_requests_rows"),
            (PullRequestHead, "pull_request_heads_rows"),
            (PullRequestReview, "pull_request_reviews_rows"),
            (RepositoryManifest, "manifests_rows"),
            (ManifestDependency, "manifest_dependency_rows"),
            (CommitFileSignals, "code_signals_rows"),
        ):
            pull_counts[column] = dict(
                (
                    await session.execute(
                        select(model.repository_id, func.count())
                        .where(model.owner_id == owner_id)
                        .group_by(model.repository_id)
                    )
                ).all()
            )
        pull_bytes = dict(
            (
                await session.execute(
                    select(
                        PullRequest.repository_id,
                        func.sum(
                            func.octet_length(PullRequest.title)
                            + func.coalesce(func.octet_length(PullRequest.body), 0)
                            + func.coalesce(func.octet_length(PullRequest.base_ref), 0)
                            + func.coalesce(func.octet_length(PullRequest.head_ref), 0)
                        ),
                    )
                    .where(PullRequest.owner_id == owner_id)
                    .group_by(PullRequest.repository_id)
                )
            ).all()
        )
        manifest_bytes = dict(
            (
                await session.execute(
                    select(
                        RepositoryManifest.repository_id,
                        func.sum(func.octet_length(RepositoryManifest.path)),
                    )
                    .where(RepositoryManifest.owner_id == owner_id)
                    .group_by(RepositoryManifest.repository_id)
                )
            ).all()
        )
        dependency_bytes = dict(
            (
                await session.execute(
                    select(
                        ManifestDependency.repository_id,
                        func.sum(
                            func.octet_length(ManifestDependency.name)
                            + func.coalesce(
                                func.octet_length(ManifestDependency.version_spec), 0
                            )
                        ),
                    )
                    .where(ManifestDependency.owner_id == owner_id)
                    .group_by(ManifestDependency.repository_id)
                )
            ).all()
        )
        # A commit's files_stored equals its stored rows.
        mismatched = (
            await session.execute(
                select(Commit.sha)
                .where(Commit.owner_id == owner_id)
                .where(
                    Commit.files_stored
                    != select(func.count())
                    .select_from(CommitFile)
                    .where(CommitFile.commit_id == Commit.id)
                    .scalar_subquery()
                )
            )
        ).all()
    assert mismatched == []
    for repository_id in (
        set(commits)
        | set(intervals)
        | set(pull_counts["pull_requests_rows"])
        | set(pull_counts["manifests_rows"])
    ):
        row = usage[repository_id]
        for column, counts in pull_counts.items():
            assert getattr(row, column) == counts.get(repository_id, 0), column
        assert row.commits_rows == commits.get(repository_id, 0)
        assert row.coverage_interval_rows == intervals.get(repository_id, 0)
        assert row.commit_files_rows == files.get(repository_id, 0)
        assert row.text_bytes == (text_bytes.get(repository_id) or 0) + (
            file_bytes.get(repository_id) or 0
        ) + (pull_bytes.get(repository_id) or 0) + (
            manifest_bytes.get(repository_id) or 0
        ) + (dependency_bytes.get(repository_id) or 0)


# --- first-time, repeated and incremental ingestion ------------------------


async def test_first_time_ingestion_stores_metadata_coverage_and_counters(
    session_factory,
):
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = _fake(_spread(30, timedelta(days=300)))

    outcome = await _run(fake, session_factory, job)

    assert outcome.status == OUTCOME_COMPLETED
    assert outcome.incomplete is False
    rows = await _commits(session_factory, owner)
    assert len(rows) == 30
    assert {r.detail_status for r in rows} == {"fetched"}
    assert {r.files_status for r in rows} == {"not_applicable"}
    first = rows[0]
    assert first.author_github_id == GITHUB_ID and first.author_login == LOGIN
    assert first.html_url.startswith(f"https://github.com/{REPO}/commit/")
    assert (first.additions, first.deletions) == (10, 2)
    assert first.first_seen_job_id == job and first.last_seen_job_id == job
    # One detail request per commit.
    assert set(fake.detail_requests().values()) == {1}
    assert len(fake.detail_requests()) == 30

    (interval,) = await _intervals(session_factory, owner)
    assert interval.status == "ingested"
    assert (interval.range_start, interval.range_end) == (WINDOW_START, NOW)
    assert interval.listed_count == interval.ingested_count == 30

    state = await _state(session_factory, owner)
    assert state.selection_status == "selected"
    assert state.commits_backfill_done is True
    assert state.cursor_committed_at == rows[0].committed_at
    assert state.last_pass_complete is True

    coverage = await _coverage(session_factory, owner)
    assert coverage["pass_complete"] is True
    assert coverage["window_complete"] is True
    # A window-complete repository created in 2020 is not history-complete.
    assert coverage["history_complete"] is False
    assert coverage["history"]["retained_commits"] == 30

    async with session_factory() as session:
        job_row = await session.get(SyncJob, job)
    assert (job_row.commits_discovered, job_row.commit_details_fetched) == (30, 30)
    assert (job_row.repos_eligible, job_row.repos_selected) == (1, 1)
    assert job_row.inventory_complete is True and job_row.repos_truncated is False
    await _assert_counters_match(session_factory, owner)


async def test_no_email_patch_or_file_content_is_persisted(session_factory):
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = _fake(_spread(5, timedelta(days=10)), default_files=3)
    await _run(fake, session_factory, job)

    async with session_factory() as session:
        columns = await session.scalars(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name IN ('commits', 'commit_files')"
            )
        )
        names = set(columns)
        dumped = await session.scalar(
            text("SELECT string_agg(row_to_json(c)::text, ' ') FROM commits c")
        )
        files_dumped = await session.scalar(
            text("SELECT string_agg(row_to_json(f)::text, ' ') FROM commit_files f")
        )
    # patch_available is the only patch-related column: availability, not text.
    assert {n for n in names if "email" in n or "patch" in n or "content" in n} == {
        "patch_available"
    }
    assert "mona@example.com" not in dumped
    assert "secret" not in dumped and "f0.py" not in dumped
    # File metadata is stored; patch text and content links never are.
    assert "f0.py" in files_dumped
    assert "secret" not in files_dumped and "@@" not in files_dumped
    assert "contents" not in files_dumped and "api.github.com" not in files_dumped


async def test_repeated_ingestion_adds_no_duplicates_and_fetches_nothing_again(
    session_factory,
):
    owner = await _owner(session_factory)
    fake = _fake(_spread(40, timedelta(days=200)))
    await _run(fake, session_factory, await _job(session_factory, owner))
    before = fake.counts()

    later = NOW + timedelta(hours=1)
    outcome = await _run(
        fake, session_factory, await _job(session_factory, owner), now=later
    )

    assert outcome.status == OUTCOME_COMPLETED
    assert len(await _commits(session_factory, owner)) == 40
    after = fake.counts() - before
    # Inventory walk and page-1 re-read, then one head check: nothing listed,
    # no detail fetched again. The pull-request stream reads its first page
    # to look for changes (none: the repository has no pull requests), and
    # the manifest stream checks the head (unchanged: no tree, no blobs).
    assert after == {
        "/user/repos": 2,
        f"/repos/{REPO}/commits/main": 2,
        f"/repos/{REPO}/pulls": 1,
    }
    (interval,) = await _intervals(session_factory, owner)
    assert (interval.range_start, interval.range_end) == (WINDOW_START, later)
    await _assert_counters_match(session_factory, owner)


async def test_incremental_ingests_new_and_backdated_commits_within_overlap(
    session_factory,
):
    owner = await _owner(session_factory)
    commits = _spread(20, timedelta(days=100))
    fake = _fake(commits)
    await _run(fake, session_factory, await _job(session_factory, owner))
    known = {c.sha for c in await _commits(session_factory, owner)}

    new = [make_commit(REPO, 100 + i, NOW + timedelta(hours=10 + i)) for i in range(3)]
    backdated_in_overlap = make_commit(REPO, 200, NOW - timedelta(days=3))
    backdated_too_old = make_commit(REPO, 201, NOW - timedelta(days=20))
    fake.commits[REPO] = commits + new + [backdated_in_overlap, backdated_too_old]
    fake.repos[0]["pushed_at"] = fake.repos[0]["updated_at"] = "2026-12-02T23:00:00Z"
    detail_before = fake.detail_requests()

    later = NOW + timedelta(days=2)
    await _run(fake, session_factory, await _job(session_factory, owner), now=later)

    stored = {c.sha for c in await _commits(session_factory, owner)}
    added = stored - known
    assert added == {c["sha"] for c in new} | {backdated_in_overlap["sha"]}
    # A commit dated before the overlap is not listed again (documented
    # limit of incremental sync), and nothing known was fetched twice.
    assert backdated_too_old["sha"] not in stored
    fetched_now = fake.detail_requests() - detail_before
    assert set(fetched_now) == {f"/repos/{REPO}/commits/{sha}" for sha in added}
    (interval,) = await _intervals(session_factory, owner)
    assert (interval.range_start, interval.range_end) == (WINDOW_START, later)
    await _assert_counters_match(session_factory, owner)


# --- pagination and the 1,000-commit budget ---------------------------------


@pytest.mark.parametrize("n", [99, 100, 101, 1000])
async def test_pagination_boundaries_store_every_commit(session_factory, n):
    owner = await _owner(session_factory)
    # All commits in one 30-day window: exercises full pages and Link.
    fake = _fake(_spread(n, timedelta(days=20)))
    await _run(fake, session_factory, await _job(session_factory, owner))

    rows = await _commits(session_factory, owner)
    assert len(rows) == n
    intervals = await _intervals(session_factory, owner)
    assert [i.status for i in intervals] == ["ingested"]
    coverage = await _coverage(session_factory, owner)
    assert coverage["window_complete"] is True


async def test_exactly_one_thousand_commits_is_complete_not_capped(session_factory):
    owner = await _owner(session_factory)
    fake = _fake(_spread(1000, timedelta(days=300)))
    outcome = await _run(fake, session_factory, await _job(session_factory, owner))

    assert len(await _commits(session_factory, owner)) == 1000
    assert [i.status for i in await _intervals(session_factory, owner)] == ["ingested"]
    assert outcome.incomplete is False
    state = await _state(session_factory, owner)
    assert state.run_commits_used == 1000


async def test_over_budget_keeps_exactly_the_newest_and_records_the_gap(
    session_factory,
):
    owner = await _owner(session_factory)
    commits = _spread(1500, timedelta(days=25))
    fake = _fake(commits)
    outcome = await _run(fake, session_factory, await _job(session_factory, owner))

    rows = await _commits(session_factory, owner)
    expected = sorted(
        commits, key=lambda c: (c["commit"]["committer"]["date"], c["sha"])
    )[-1000:]
    assert {r.sha for r in rows} == {c["sha"] for c in expected}
    assert outcome.incomplete is True

    intervals = await _intervals(session_factory, owner)
    statuses = [(i.status, i.excluded_count) for i in intervals]
    # oldest first: never-listed rest of the window (count unknown), the
    # listed part cut by the budget (exact count), then the ingested part.
    assert statuses == [
        ("excluded_by_cap", None),
        ("excluded_by_cap", 500),
        ("ingested", None),
    ]
    assert intervals[0].range_start == WINDOW_START
    assert intervals[0].listed_count is None
    assert intervals[2].range_start == min(r.committed_at for r in rows)
    coverage = await _coverage(session_factory, owner)
    assert coverage["window_complete"] is False
    assert any("excluded_by_cap" in r for r in coverage["reasons"]["excluded"])

    # The next run does not backfill the excluded range and deletes nothing.
    fake_before = fake.counts()
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        now=NOW + timedelta(hours=1),
    )
    assert len(await _commits(session_factory, owner)) == 1000
    assert (fake.counts() - fake_before)[f"/repos/{REPO}/commits"] == 0
    await _assert_counters_match(session_factory, owner)


async def test_cut_boundary_tie_is_not_claimed_as_ingested(session_factory):
    owner = await _owner(session_factory)
    tie = NOW - timedelta(days=2)
    commits = [
        make_commit(REPO, 1, NOW - timedelta(days=1)),
        make_commit(REPO, 2, tie),
        make_commit(REPO, 3, tie),
        make_commit(REPO, 4, tie),
    ]
    fake = _fake(commits)
    settings = _settings(deep_commits_per_repo_run=2)
    await _run(
        fake, session_factory, await _job(session_factory, owner), settings=settings
    )

    rows = await _commits(session_factory, owner)
    assert len(rows) == 2
    ingested = [
        i for i in await _intervals(session_factory, owner) if i.status == "ingested"
    ]
    # The tie second holds an excluded commit, so it is outside "ingested".
    assert ingested[0].range_start == tie + timedelta(seconds=1)
    excluded = [
        i
        for i in await _intervals(session_factory, owner)
        if i.status == "excluded_by_cap" and i.excluded_count is not None
    ]
    assert excluded[0].excluded_count == 2


# --- interruption, recovery and rate limits ---------------------------------


async def test_time_slices_resume_without_duplicates_or_refetch(session_factory):
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = _fake(_spread(250, timedelta(days=200)))
    ticks = count()

    outcomes = []
    for _ in range(200):
        outcome = await _run(
            fake,
            session_factory,
            job,
            slice_seconds=25,
            monotonic=lambda: float(next(ticks)),
        )
        outcomes.append(outcome.status)
        if outcome.status == OUTCOME_COMPLETED:
            break
    assert outcomes[0] == OUTCOME_SLICED and outcomes[-1] == OUTCOME_COMPLETED
    rows = await _commits(session_factory, owner)
    assert len(rows) == 250
    assert set(fake.detail_requests().values()) == {1}
    state = await _state(session_factory, owner)
    assert state.run_commits_used == 250  # one run (job): one budget
    await _assert_counters_match(session_factory, owner)


async def test_failure_inside_a_unit_rolls_back_only_that_unit(
    session_factory, monkeypatch
):
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    # Two windows with commits: [now-30d, now) and [now-60d, now-30d).
    fake = _fake(_spread(40, timedelta(days=50)))
    original = RepositoryCommitIngestor._add_interval
    calls = count(1)

    async def failing(self, *args, **kwargs):
        if next(calls) == 2:
            raise RuntimeError("simulated crash while writing a window")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(RepositoryCommitIngestor, "_add_interval", failing)
    with pytest.raises(RuntimeError, match="simulated crash"):
        await _run(fake, session_factory, job)

    rows = await _commits(session_factory, owner)
    intervals = await _intervals(session_factory, owner)
    # The first window is committed with its interval; the second is not.
    assert len(intervals) == 1
    assert {r.committed_at >= intervals[0].range_start for r in rows} == {True}
    assert len(rows) == intervals[0].ingested_count
    await _assert_counters_match(session_factory, owner)

    monkeypatch.setattr(RepositoryCommitIngestor, "_add_interval", original)
    outcome = await _run(fake, session_factory, job)
    assert outcome.status == OUTCOME_COMPLETED
    assert len(await _commits(session_factory, owner)) == 40
    assert set(fake.detail_requests().values()) == {1}
    await _assert_counters_match(session_factory, owner)


async def test_primary_rate_limit_pauses_then_resumes_without_more_requests(
    session_factory,
):
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = _fake(_spread(30, timedelta(days=100)), primary_limit_at=6)

    outcome = await _run(fake, session_factory, job)

    assert outcome.status == OUTCOME_PAUSED
    assert outcome.pause.reason == "primary_limit"
    assert outcome.pause.resume_at == fake.reset + 2.0  # reset + jitter
    assert len(fake.requests) == 6  # nothing sent after the limit response

    fake.primary_limit_at = None
    fake.remaining = 5000
    outcome = await _run(fake, session_factory, job, now=NOW + timedelta(hours=2))
    assert outcome.status == OUTCOME_COMPLETED
    assert len(await _commits(session_factory, owner)) == 30
    assert set(fake.detail_requests().values()) == {1}


async def test_reserve_pauses_before_sending_any_request(session_factory):
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = _fake(_spread(5, timedelta(days=10)))
    fake.remaining = 2000  # exactly the 40% reserve of 5,000

    outcome = await _run(fake, session_factory, job)

    assert outcome.status == OUTCOME_PAUSED
    assert outcome.pause.reason == "budget_reserve"
    assert outcome.pause.limit == 5000 and outcome.pause.remaining == 2000
    assert fake.requests == []


async def test_long_paced_wait_pauses_durably_instead_of_sleeping(session_factory):
    """H3: 10 requests of headroom over the hour to the reset is 360 s per
    request. That wait is not slept through (it would outlast the slice and
    the job timeout): the slice ends paused, resuming when it would end."""
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = _fake(_spread(5, timedelta(days=10)))
    fake.remaining = 2010  # reserve 2,000 + 10

    outcome = await _run(fake, session_factory, job)

    assert outcome.status == OUTCOME_PAUSED
    assert outcome.pause.reason == "paced_wait"
    assert outcome.pause.resume_at == NOW.timestamp() + 360.0
    assert fake.requests == []

    # Resumed by the worker after the window reset: the job finishes.
    fake.remaining = 5000
    fake.reset = int((NOW + timedelta(hours=2)).timestamp())
    outcome = await _run(fake, session_factory, job, now=NOW + timedelta(hours=1))
    assert outcome.status == OUTCOME_COMPLETED
    assert len(await _commits(session_factory, owner)) == 5


async def test_paced_wait_past_the_slice_end_slices_and_keeps_progress(
    session_factory,
):
    """A short paced wait that does not fit in the slice ends the slice
    (re-queued at once); each committed unit stays committed."""
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = _fake(_spread(30, timedelta(days=100)))
    fake.remaining = 2000 + 360  # 3,600 s / 360 = 10 s per request
    settings = _settings(deep_min_request_interval_seconds=0.0)

    clock = iter(float(t) for t in range(10_000))
    outcome = await _run(
        fake,
        session_factory,
        job,
        settings=settings,
        slice_seconds=5,  # every request needs 10 s: never fits
        monotonic=lambda: next(clock),
    )
    assert outcome.status == OUTCOME_SLICED
    assert fake.requests == []

    fake.remaining = 5000
    outcome = await _run(fake, session_factory, job, settings=settings)
    assert outcome.status == OUTCOME_COMPLETED
    assert len(await _commits(session_factory, owner)) == 30


async def test_inventory_transient_failure_pauses_and_records_nothing(
    session_factory,
):
    """M7: 5xx on the repository inventory, after retries, is a durable
    pause with backoff, not an internal error."""
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = _fake(_spread(5, timedelta(days=10)))
    fake.fail["/user/repos"] = [502, 502, 502]

    outcome = await _run(fake, session_factory, job)

    assert outcome.status == OUTCOME_PAUSED
    assert outcome.pause.reason == "github_unavailable"
    assert outcome.pause.resume_at == NOW.timestamp() + 60.0
    async with session_factory() as session:
        stored = await session.get(SyncJob, job)
        states = await session.scalar(
            select(func.count()).select_from(RepositorySyncState)
        )
    assert stored.repos_selected is None and states == 0

    outcome = await _run(fake, session_factory, job, now=NOW + timedelta(minutes=2))
    assert outcome.status == OUTCOME_COMPLETED
    assert len(await _commits(session_factory, owner)) == 5


async def test_inventory_permission_failure_fails_instead_of_retrying(
    session_factory,
):
    owner = await _owner(session_factory)
    job = await _job(session_factory, owner)
    fake = _fake(_spread(5, timedelta(days=10)))
    fake.fail["/user/repos"] = [403]

    with pytest.raises(GitHubApiError, match="403"):
        await _run(fake, session_factory, job)
    assert fake.requests == ["/user/repos"]


# --- unavailable data -------------------------------------------------------


async def test_unavailable_details_are_recorded_and_retried_sparingly(
    session_factory,
):
    owner = await _owner(session_factory)
    commits = _spread(6, timedelta(days=20))
    fake = _fake(commits)
    detail = f"/repos/{REPO}/commits/"
    fake.fail = {
        detail + commits[0]["sha"]: [404],
        detail + commits[1]["sha"]: [422],
        detail + commits[2]["sha"]: [502, 502, 502],
    }
    await _run(fake, session_factory, await _job(session_factory, owner))

    by_sha = {r.sha: r for r in await _commits(session_factory, owner)}
    reasons = {
        sha: (by_sha[sha].detail_status, by_sha[sha].unavailable_reason)
        for sha in (c["sha"] for c in commits[:3])
    }
    assert reasons == {
        commits[0]["sha"]: ("unavailable", "not_found"),
        commits[1]["sha"]: ("unavailable", "too_large"),
        commits[2]["sha"]: ("unavailable", "server_error"),
    }
    assert {by_sha[c["sha"]].files_status for c in commits[:3]} == {"unavailable"}
    coverage = await _coverage(session_factory, owner)
    assert coverage["window_complete"] is False
    assert coverage["reasons"]["unavailable"] == ["details: 3 commits"]
    assert coverage["reasons"]["pending"] == []

    # Not retried a day later.
    before = fake.detail_requests()
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        now=NOW + timedelta(days=1),
    )
    assert fake.detail_requests() == before

    # Retried once the retry delay has passed; GitHub now answers.
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        now=NOW + timedelta(days=8),
    )
    rows = await _commits(session_factory, owner)
    assert {r.detail_status for r in rows} == {"fetched"}
    assert by_sha[commits[0]["sha"]].unavailable_attempts == 1
    coverage = await _coverage(session_factory, owner)
    assert coverage["reasons"]["unavailable"] == []


async def test_unreadable_repository_is_unavailable_while_others_continue(
    session_factory,
):
    owner = await _owner(session_factory)
    other = f"{LOGIN}/deep-1"
    fake = _fake(_spread(5, timedelta(days=10)))
    fake.repos.append(make_repo_payload(1, NOW - timedelta(hours=2)))
    fake.commits[other] = _spread(4, timedelta(days=10), repo=other)
    fake.fail = {f"/repos/{REPO}/commits": [404]}

    outcome = await _run(fake, session_factory, await _job(session_factory, owner))

    assert outcome.status == OUTCOME_COMPLETED and outcome.incomplete is True
    gone = await _state(session_factory, owner, REPO)
    assert gone.commits_status == "not_found"
    coverage = await _coverage(session_factory, owner, REPO)
    assert coverage["window_complete"] is False
    assert coverage["reasons"]["unavailable"]
    assert (await _coverage(session_factory, owner, other))["window_complete"] is True


async def test_transient_listing_error_claims_nothing_and_retries_next_run(
    session_factory,
):
    owner = await _owner(session_factory)
    fake = _fake(_spread(5, timedelta(days=10)))
    fake.fail = {f"/repos/{REPO}/commits": [500, 500, 500]}
    await _run(fake, session_factory, await _job(session_factory, owner))

    state = await _state(session_factory, owner)
    assert state.commits_status == "error"
    assert await _intervals(session_factory, owner) == []
    assert (await _coverage(session_factory, owner))["window_complete"] is None

    await _run(fake, session_factory, await _job(session_factory, owner))
    assert len(await _commits(session_factory, owner)) == 5
    assert (await _coverage(session_factory, owner))["window_complete"] is True


# --- selection and ownership -------------------------------------------------


async def test_selection_limits_to_fifty_most_recent_and_records_exclusions(
    session_factory,
):
    owner = await _owner(session_factory)
    fake = FakeGitHub(
        repos=[make_repo_payload(i, NOW - timedelta(days=i + 1)) for i in range(55)]
        + [make_repo_payload(100 + i, NOW - timedelta(days=400)) for i in range(3)]
    )
    job = await _job(session_factory, owner)
    await _run(fake, session_factory, job)

    async with session_factory() as session:
        job_row = await session.get(SyncJob, job)
        statuses = dict(
            (
                await session.execute(
                    select(Repository.name, RepositorySyncState.selection_status).join(
                        RepositorySyncState,
                        RepositorySyncState.repository_id == Repository.id,
                    )
                )
            ).all()
        )
    assert (job_row.repos_eligible, job_row.repos_selected) == (55, 50)
    assert (job_row.repos_excluded, job_row.repos_truncated) == (5, True)
    assert job_row.inventory_complete is True
    assert {n for n, s in statuses.items() if s == "excluded_limit"} == {
        f"deep-{i}" for i in range(50, 55)
    }
    # Repositories not pushed within the window are not eligible at all.
    assert not {f"deep-{100 + i}" for i in range(3)} & set(statuses)

    # Sticky: a newly pushed excluded repository does not evict a selected one.
    fake.repos[54]["pushed_at"] = "2026-12-01T11:59:00Z"
    await _run(fake, session_factory, await _job(session_factory, owner))
    state = await _state(session_factory, owner, f"{LOGIN}/deep-54")
    assert state.selection_status == "excluded_limit"


async def test_owner_partitions_are_isolated(session_factory):
    owner = await _owner(session_factory)
    other = await _owner(session_factory, github_id=2, username="hubot")
    async with session_factory() as session, session.begin():
        foreign = Repository(
            developer_id=other,
            owner_id=other,
            github_id=5000,  # same GitHub repository id, other user's copy
            name="deep-0",
            full_name=REPO,
        )
        session.add(foreign)
        await session.flush()
        session.add(
            RepositorySyncState(
                owner_id=other,
                repository_id=foreign.id,
                commits_status="never",
                commits_backfill_done=False,
                run_commits_used=0,
            )
        )
    fake = _fake(_spread(10, timedelta(days=30)))
    await _run(fake, session_factory, await _job(session_factory, owner))

    assert len(await _commits(session_factory, owner)) == 10
    assert await _commits(session_factory, other) == []
    assert await _intervals(session_factory, other) == []
    other_state = await _state(session_factory, other)
    assert other_state.commits_status == "never"
    assert other_state.selection_status is None
    assert (await _coverage(session_factory, other))["window_complete"] is None


async def test_deep_ingestion_never_deletes_commits(session_factory):
    """Retention: nothing in a run removes stored commits (no eviction)."""
    owner = await _owner(session_factory)
    fake = _fake(_spread(30, timedelta(days=60)))
    await _run(fake, session_factory, await _job(session_factory, owner))
    stored = {c.sha for c in await _commits(session_factory, owner)}

    # The repository's history disappears from GitHub's listing and the
    # window slides past part of it: rows stay.
    fake.commits[REPO] = []
    fake.heads[REPO] = sha_for("rewritten")
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        now=NOW + timedelta(days=400),
    )
    assert {c.sha for c in await _commits(session_factory, owner)} == stored
    await _assert_counters_match(session_factory, owner)
