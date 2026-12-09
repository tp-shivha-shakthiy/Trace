"""M1.5.2: changed-file ingestion against PostgreSQL and a fake GitHub.

Each commit's detail is fetched page by page (``Link``, 300 files a page, at
most 3,000 files) and written as one unit with its file rows, its
``files_status`` and the repository's per-run file budget. Isolated test
database and ``tests.deep_fakes.FakeGitHub`` only.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

import pytest
from app.models import Commit, CommitFile, Repository, RepositoryStorageUsage, SyncJob
from app.services.deep.commits import RepositoryCommitIngestor
from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from tests.deep_fakes import LOGIN, NOW, FakeGitHub, make_repo_payload
from tests.test_deep_commits import (
    REPO,
    _assert_counters_match,
    _commits,
    _coverage,
    _fake,
    _job,
    _owner,
    _repo_id,
    _run,
    _settings,
    _spread,
    _state,
)

DETAIL = f"/repos/{REPO}/commits/"


def _detail_pages(fake: FakeGitHub) -> Counter:
    """Detail requests per commit sha (each page is one request)."""
    return Counter(
        path.removeprefix(DETAIL)
        for path in fake.requests
        if path.startswith(DETAIL) and not path.endswith("/main")
    )


async def _files(session_factory, owner_id: int, sha: str | None = None):
    async with session_factory() as session:
        query = (
            select(CommitFile)
            .join(Commit, Commit.id == CommitFile.commit_id)
            .where(CommitFile.owner_id == owner_id)
            .order_by(CommitFile.path)
        )
        if sha is not None:
            query = query.where(Commit.sha == sha)
        return list(await session.scalars(query))


def _by_sha(rows: list[Commit]) -> dict[str, Commit]:
    return {r.sha: r for r in rows}


# --- pagination and metadata --------------------------------------------------


@pytest.mark.parametrize(
    ("listed", "pages", "status", "expected"),
    [
        (0, 1, "not_applicable", 0),
        (1, 1, "complete", 1),
        (299, 1, "complete", 299),
        (300, 1, "complete", 300),
        (301, 2, "complete", 301),
        (2999, 10, "complete", 2999),
        # GitHub's ceiling: 3,000 listed files may be a truncated list.
        (3000, 10, "unavailable", None),
        (4200, 10, "unavailable", None),  # GitHub stops listing at 3,000
    ],
)
async def test_every_page_is_ingested_up_to_githubs_ceiling(
    session_factory, listed, pages, status, expected
):
    owner = await _owner(session_factory)
    commits = _spread(1, timedelta(days=5))
    sha = commits[0]["sha"]
    fake = _fake(commits)
    fake.files = {sha: listed}

    await _run(fake, session_factory, await _job(session_factory, owner))

    (row,) = await _commits(session_factory, owner)
    stored = min(listed, 3000)
    assert (row.files_status, row.files_stored, row.files_expected) == (
        status,
        stored,
        expected,
    )
    assert row.files_status_reason == (
        "github_3000_limit" if status == "unavailable" else None
    )
    assert row.detail_status == "fetched" and row.additions == 10
    assert len(await _files(session_factory, owner)) == stored
    assert _detail_pages(fake)[sha] == pages
    await _assert_counters_match(session_factory, owner)


async def test_links_past_the_ceiling_are_not_followed(session_factory):
    owner = await _owner(session_factory)
    commits = _spread(1, timedelta(days=5))
    sha = commits[0]["sha"]
    fake = _fake(commits, file_ceiling=10_000)
    fake.files = {sha: 3600}

    await _run(fake, session_factory, await _job(session_factory, owner))

    (row,) = await _commits(session_factory, owner)
    assert (row.files_status, row.files_status_reason) == (
        "unavailable",
        "github_3000_limit",
    )
    assert row.files_stored == 3000
    assert _detail_pages(fake)[sha] == 10  # page 11 was linked, not fetched


async def test_file_metadata_is_stored_without_patch_or_contents(session_factory):
    owner = await _owner(session_factory)
    commits = _spread(1, timedelta(days=5))
    sha = commits[0]["sha"]
    fake = _fake(commits)
    fake.files = {sha: 12}

    await _run(fake, session_factory, await _job(session_factory, owner))

    files = {f.path: f for f in await _files(session_factory, owner)}
    assert len(files) == 12
    modified = files["f0.py"]
    assert (modified.status, modified.additions, modified.deletions) == (
        "modified",
        1,
        0,
    )
    assert modified.patch_available is True and modified.is_binary is False
    binary = files["f6.png"]
    assert (binary.status, binary.patch_available, binary.is_binary) == (
        "added",
        False,
        True,
    )
    renamed = files["f10.py"]
    assert (renamed.status, renamed.previous_path) == ("renamed", "old/f10.py")
    # A rename without a patch is not called binary: GitHub does not say.
    assert renamed.patch_available is False and renamed.is_binary is None
    assert modified.previous_path is None
    async with session_factory() as session:
        dumped = await session.scalar(
            text("SELECT string_agg(row_to_json(f)::text, ' ') FROM commit_files f")
        )
    assert "secret" not in dumped and "@@" not in dumped
    assert "contents" not in dumped


async def test_job_counts_stored_file_rows(session_factory):
    owner = await _owner(session_factory)
    fake = _fake(_spread(4, timedelta(days=5)), default_files=7)
    job = await _job(session_factory, owner)

    await _run(fake, session_factory, job)

    async with session_factory() as session:
        stored = await session.get(SyncJob, job)
    assert stored.commit_files_stored == 28
    coverage = await _coverage(session_factory, owner)
    assert coverage["window_complete"] is True
    assert coverage["pass_complete"] is True
    assert coverage["reasons"]["pending"] == []


# --- ownership ----------------------------------------------------------------


async def test_file_rows_must_match_their_commits_owner_and_repository(
    session_factory,
):
    owner = await _owner(session_factory)
    other = await _owner(session_factory, github_id=99, username="hubot")
    fake = _fake(_spread(1, timedelta(days=5)), default_files=1)
    fake.repos.append(make_repo_payload(1, NOW - timedelta(hours=2)))
    await _run(fake, session_factory, await _job(session_factory, owner))
    (commit,) = await _commits(session_factory, owner)
    second_repo = await _repo_id(session_factory, owner, f"{LOGIN}/deep-1")
    async with session_factory() as session, session.begin():
        foreign_repo = Repository(
            developer_id=other,
            owner_id=other,
            github_id=777,
            name="theirs",
            full_name="hubot/theirs",
        )
        session.add(foreign_repo)
        await session.flush()
        foreign_repo_id = foreign_repo.id

    base = {
        "commit_id": commit.id,
        "path": "x.py",
        "status": "modified",
        "patch_available": True,
    }
    for wrong, constraint in (
        # Another repository of the same owner than the commit's.
        ({"owner_id": owner, "repository_id": second_repo}, "fk_commit_files_commit"),
        # Another owner's partition.
        (
            {"owner_id": other, "repository_id": foreign_repo_id},
            "fk_commit_files_commit",
        ),
        # The commit's owner, a repository of another owner.
        (
            {"owner_id": owner, "repository_id": foreign_repo_id},
            "fk_commit_files",
        ),
    ):
        with pytest.raises(IntegrityError, match=constraint):
            async with session_factory() as session, session.begin():
                await session.execute(insert(CommitFile).values(**base, **wrong))


async def test_owners_file_rows_are_isolated(session_factory):
    owner = await _owner(session_factory)
    other = await _owner(session_factory, github_id=99, username="hubot")
    fake = _fake(_spread(3, timedelta(days=5)), default_files=4)
    await _run(fake, session_factory, await _job(session_factory, owner))

    assert len(await _files(session_factory, owner)) == 12
    assert await _files(session_factory, other) == []
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(CommitFile)
                .join(Commit, Commit.id == CommitFile.commit_id)
                .where(CommitFile.owner_id != Commit.owner_id)
            )
            == 0
        )


async def test_file_rows_go_only_with_their_commit_or_repository(session_factory):
    owner = await _owner(session_factory)
    fake = _fake(_spread(2, timedelta(days=5)), default_files=3)
    await _run(fake, session_factory, await _job(session_factory, owner))
    first, second = await _commits(session_factory, owner)

    async with session_factory() as session, session.begin():
        await session.execute(delete(Commit).where(Commit.id == first.id))
    assert len(await _files(session_factory, owner)) == 3

    repository_id = await _repo_id(session_factory, owner)
    async with session_factory() as session, session.begin():
        await session.execute(delete(Repository).where(Repository.id == repository_id))
    assert await _files(session_factory, owner) == []
    async with session_factory() as session:
        assert await session.get(RepositoryStorageUsage, (repository_id, owner)) is None


# --- atomic writes and the per-run budget --------------------------------------


async def test_a_failed_write_leaves_the_commit_pending_with_no_rows(
    session_factory, monkeypatch
):
    owner = await _owner(session_factory)
    commits = _spread(3, timedelta(days=5))
    fake = _fake(commits, default_files=50)
    job = await _job(session_factory, owner)
    original = RepositoryCommitIngestor._insert_files
    calls = {"n": 0}

    async def failing(self, session, commit, files):
        calls["n"] += 1
        inserted = await original(self, session, commit, files)
        if calls["n"] == 2:
            raise RuntimeError("crash after inserting the rows")
        return inserted

    monkeypatch.setattr(RepositoryCommitIngestor, "_insert_files", failing)
    with pytest.raises(RuntimeError, match="crash"):
        await _run(fake, session_factory, job)

    rows = _by_sha(await _commits(session_factory, owner))
    statuses = sorted(r.files_status for r in rows.values())
    assert statuses == ["complete", "pending", "pending"]
    pending = [r for r in rows.values() if r.files_status == "pending"]
    for row in pending:
        assert row.files_stored == 0 and row.detail_status == "pending"
    assert len(await _files(session_factory, owner)) == 50
    assert (await _state(session_factory, owner)).run_file_rows_used == 50

    monkeypatch.setattr(RepositoryCommitIngestor, "_insert_files", original)
    await _run(fake, session_factory, job)  # the same job resumes
    assert {r.files_status for r in await _commits(session_factory, owner)} == {
        "complete"
    }
    assert len(await _files(session_factory, owner)) == 150
    await _assert_counters_match(session_factory, owner)


async def test_budget_exhaustion_writes_no_partial_commit_and_resumes_next_run(
    session_factory,
):
    owner = await _owner(session_factory)
    commits = _spread(5, timedelta(days=10))
    fake = _fake(commits, default_files=1000)
    settings = _settings(deep_file_rows_per_repo_run=3000)
    first_job = await _job(session_factory, owner)

    await _run(fake, session_factory, first_job, settings=settings)

    rows = await _commits(session_factory, owner)  # newest first
    assert [r.files_status for r in rows] == ["complete"] * 3 + ["pending"] * 2
    assert [r.files_stored for r in rows] == [1000, 1000, 1000, 0, 0]
    # The commit that did not fit: nothing written, detail left pending too.
    assert (rows[3].detail_status, rows[3].files_status_reason) == (
        "pending",
        "budget_exhausted",
    )
    assert rows[4].detail_status == "pending"
    state = await _state(session_factory, owner)
    assert state.run_file_rows_used == 3000
    assert state.file_budget_exhausted_job_id == first_job
    pages = _detail_pages(fake)
    assert pages[rows[3].sha] == 4  # fetched to learn it does not fit
    assert rows[4].sha not in pages  # file work stopped for this run
    coverage = await _coverage(session_factory, owner)
    assert coverage["window_complete"] is False and coverage["pass_complete"] is False
    # Their detail is pending too (written with the files, or not at all).
    assert coverage["reasons"]["pending"] == ["details: 2 commits"]

    # Another slice of the same run: still out of budget, no file work.
    fake.requests.clear()
    await _run(fake, session_factory, first_job, settings=settings)
    assert _detail_pages(fake) == Counter()

    # The next run has a fresh budget and finishes the backlog first.
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        settings=settings,
        now=NOW + timedelta(hours=1),
    )
    rows = await _commits(session_factory, owner)
    assert [r.files_status for r in rows] == ["complete"] * 5
    assert len(await _files(session_factory, owner)) == 5000
    assert (await _state(session_factory, owner)).run_file_rows_used == 2000
    assert (await _coverage(session_factory, owner))["window_complete"] is True
    await _assert_counters_match(session_factory, owner)


def test_the_budget_always_fits_one_commit():
    with pytest.raises(ValueError, match="at least 3000"):
        _settings(deep_file_rows_per_repo_run=2999)


# --- idempotent retries and unavailable data -----------------------------------


async def test_repeated_runs_fetch_and_store_nothing_again(session_factory):
    owner = await _owner(session_factory)
    fake = _fake(_spread(3, timedelta(days=5)), default_files=301)
    await _run(fake, session_factory, await _job(session_factory, owner))
    before = sorted(
        (f.commit_id, f.path, f.id) for f in await _files(session_factory, owner)
    )
    fake.requests.clear()

    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        now=NOW + timedelta(hours=1),
    )

    assert _detail_pages(fake) == Counter()
    after = sorted(
        (f.commit_id, f.path, f.id) for f in await _files(session_factory, owner)
    )
    assert after == before and len(after) == 903
    await _assert_counters_match(session_factory, owner)


async def test_existing_rows_are_never_merged_into_a_new_response(session_factory):
    owner = await _owner(session_factory)
    commits = _spread(1, timedelta(days=5))
    fake = _fake(commits)
    fake.fail = {DETAIL + commits[0]["sha"]: [404]}
    await _run(fake, session_factory, await _job(session_factory, owner))
    (row,) = await _commits(session_factory, owner)
    # A stray row for a commit whose files were never ingested.
    async with session_factory() as session, session.begin():
        await session.execute(
            insert(CommitFile).values(
                owner_id=owner,
                repository_id=row.repository_id,
                commit_id=row.id,
                path="f0.py",
                status="modified",
                patch_available=True,
            )
        )
    fake.files = {commits[0]["sha"]: 2}

    with pytest.raises(RuntimeError, match="refusing to merge"):
        await _run(
            fake,
            session_factory,
            await _job(session_factory, owner),
            now=NOW + timedelta(days=8),
        )

    (row,) = await _commits(session_factory, owner)
    assert row.detail_status == "unavailable" and row.files_stored == 0
    assert [f.path for f in await _files(session_factory, owner)] == ["f0.py"]


async def test_failed_file_page_is_unavailable_then_retried_after_the_delay(
    session_factory,
):
    owner = await _owner(session_factory)
    commits = _spread(1, timedelta(days=5))
    sha = commits[0]["sha"]
    fake = _fake(commits)
    fake.files = {sha: 650}
    fake.fail_pages = {(DETAIL + sha, 2): [502, 502, 502]}

    await _run(fake, session_factory, await _job(session_factory, owner))

    (row,) = await _commits(session_factory, owner)
    # The detail arrived (stats kept); its files did not: none stored.
    assert row.detail_status == "fetched" and row.additions == 10
    assert (row.files_status, row.files_status_reason, row.files_stored) == (
        "unavailable",
        "files_server_error",
        0,
    )
    assert await _files(session_factory, owner) == []
    coverage = await _coverage(session_factory, owner)
    assert coverage["reasons"]["unavailable"] == ["files: 1 commits"]
    assert coverage["reasons"]["pending"] == []

    fake.requests.clear()
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        now=NOW + timedelta(days=1),
    )
    assert _detail_pages(fake) == Counter()  # not due yet

    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        now=NOW + timedelta(days=8),
    )
    (row,) = await _commits(session_factory, owner)
    assert (row.files_status, row.files_stored, row.files_expected) == (
        "complete",
        650,
        650,
    )
    assert row.unavailable_attempts == 1
    await _assert_counters_match(session_factory, owner)


async def test_unavailable_detail_and_ceiling_are_distinguished_from_pending(
    session_factory,
):
    owner = await _owner(session_factory)
    commits = _spread(3, timedelta(days=5))
    gone, huge, fine = (c["sha"] for c in commits)
    fake = _fake(commits)
    fake.files = {huge: 3000, fine: 2}
    fake.fail = {DETAIL + gone: [404, 404, 404, 404]}

    await _run(fake, session_factory, await _job(session_factory, owner))

    rows = _by_sha(await _commits(session_factory, owner))
    assert (rows[gone].files_status, rows[gone].files_status_reason) == (
        "unavailable",
        "detail_not_found",
    )
    assert (rows[huge].files_status, rows[huge].files_status_reason) == (
        "unavailable",
        "github_3000_limit",
    )
    assert rows[fine].files_status == "complete"
    coverage = await _coverage(session_factory, owner)
    assert coverage["reasons"]["pending"] == []
    assert sorted(coverage["reasons"]["unavailable"]) == [
        "details: 1 commits",
        "files: 1 commits",
    ]

    # The ceiling is final; a missing detail is retried, at most 3 times.
    fake.requests.clear()
    for days in (8, 16, 24, 32):
        await _run(
            fake,
            session_factory,
            await _job(session_factory, owner),
            now=NOW + timedelta(days=days),
        )
    pages = _detail_pages(fake)
    assert huge not in pages
    assert pages[gone] == 2  # attempts 2 and 3; then final
    rows = _by_sha(await _commits(session_factory, owner))
    assert rows[gone].unavailable_attempts == 3


# --- checkpoints across slices and restarts --------------------------------------


class StopAfter(FakeGitHub):
    """Flips a clock after N commit-detail requests (a slice deadline)."""

    def __init__(self, *args, stop_after: int, clock: dict, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.stop_after = stop_after
        self.clock = clock

    def handler(self, request):
        response = super().handler(request)
        path = request.url.path
        if path.startswith(DETAIL) and not path.endswith("/main"):
            self.stop_after -= 1
            if self.stop_after == 0:
                self.clock["now"] = 1e9
        return response


async def test_slice_end_and_restart_resume_from_the_durable_checkpoint(
    session_factory,
):
    owner = await _owner(session_factory)
    commits = _spread(5, timedelta(days=10))
    clock = {"now": 0.0}
    fake = StopAfter(
        repos=[make_repo_payload(0, NOW - timedelta(hours=1))],
        commits={REPO: commits},
        default_files=1000,
        stop_after=2,  # each commit is 4 pages: the slice ends mid-commit
        clock=clock,
    )
    fake.reset = int((NOW + timedelta(hours=1)).timestamp())
    settings = _settings(deep_file_rows_per_repo_run=3000)
    job = await _job(session_factory, owner)

    outcome = await _run(
        fake,
        session_factory,
        job,
        settings=settings,
        slice_seconds=100,
        monotonic=lambda: clock["now"],
    )

    assert outcome.status == "sliced"
    rows = await _commits(session_factory, owner)
    assert {r.files_status for r in rows} == {"pending"}  # nothing half-written
    assert await _files(session_factory, owner) == []

    # A new process (fresh budgets, new service) runs the next slice of the
    # same job: one commit per slice, the budget counter carried over.
    for expected_used in (1000, 2000):
        fake.stop_after = 5  # one commit (4 pages) then the deadline
        clock["now"] = 0.0
        await _run(
            fake,
            session_factory,
            job,
            settings=settings,
            slice_seconds=100,
            monotonic=lambda: clock["now"],
        )
        assert (await _state(session_factory, owner)).run_file_rows_used == (
            expected_used
        )

    fake.stop_after = -1
    clock["now"] = 0.0
    await _run(fake, session_factory, job, settings=settings)
    rows = await _commits(session_factory, owner)
    assert [r.files_status for r in rows] == ["complete"] * 3 + ["pending"] * 2
    assert (await _state(session_factory, owner)).run_file_rows_used == 3000
    await _assert_counters_match(session_factory, owner)


async def test_phase_one_backlog_is_ingested_without_rediscovery(session_factory):
    """Commits stored before file ingestion existed (detail fetched, files
    pending as 'file_ingestion_not_enabled') get their files next run."""
    owner = await _owner(session_factory)
    commits = _spread(3, timedelta(days=5))
    fake = _fake(commits, default_files=5)
    await _run(fake, session_factory, await _job(session_factory, owner))
    async with session_factory() as session, session.begin():
        await session.execute(delete(CommitFile))
        await session.execute(
            update(Commit).values(
                files_status="pending",
                files_stored=0,
                files_expected=None,
                files_status_reason="file_ingestion_not_enabled",
                additions=7,
            )
        )
        await session.execute(
            update(RepositoryStorageUsage).values(
                commit_files_rows=0,
                text_bytes=select(func.sum(func.octet_length(Commit.message)))
                .where(Commit.repository_id == RepositoryStorageUsage.repository_id)
                .scalar_subquery(),
            )
        )
    coverage = await _coverage(session_factory, owner)
    assert coverage["reasons"]["pending"] == [
        "files: 3 commits (file ingestion not enabled yet)"
    ]
    fake.requests.clear()

    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        now=NOW + timedelta(hours=1),
    )

    rows = await _commits(session_factory, owner)
    assert {r.files_status for r in rows} == {"complete"}
    assert {r.additions for r in rows} == {7}  # stored detail kept as it was
    assert len(await _files(session_factory, owner)) == 15
    assert sum(_detail_pages(fake).values()) == 3
    assert (await _coverage(session_factory, owner))["window_complete"] is True
    await _assert_counters_match(session_factory, owner)
