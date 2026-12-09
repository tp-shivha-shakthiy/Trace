"""M1.5 schema guarantees, enforced by PostgreSQL itself.

* ownership: a row in one owner's partition cannot reference another
  owner's repository (composite foreign keys);
* commit status combinations that would misreport coverage are rejected
  (CHECK constraints);
* one queued or running deep job per owner (partial unique index);
* deleting a repository (the only path that removes facts) cascades.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.models import (
    Commit,
    Developer,
    IngestionCoverageInterval,
    Repository,
    RepositoryStorageUsage,
    RepositorySyncState,
    SyncJob,
)
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

NOW = datetime(2026, 12, 1, tzinfo=UTC)
SHA = "a" * 40


async def _developer(session, username: str, github_id: int) -> int:
    developer = Developer(
        username=username,
        github_id=github_id,
        followers=0,
        following=0,
        public_repos=0,
    )
    session.add(developer)
    await session.flush()
    return developer.id


async def _repository(session, owner_id: int, github_id: int = 10) -> int:
    repository = Repository(
        developer_id=owner_id,
        owner_id=owner_id,
        github_id=github_id,
        name=f"r{github_id}",
        full_name=f"o/r{github_id}",
    )
    session.add(repository)
    await session.flush()
    return repository.id


def _commit(owner_id: int, repository_id: int, **overrides) -> Commit:
    values = {
        "owner_id": owner_id,
        "repository_id": repository_id,
        "developer_id": owner_id,
        "sha": SHA,
        "committed_at": NOW,
        "message": "m",
        "message_truncated": False,
        "parent_shas": [],
        "detail_status": "pending",
        "unavailable_attempts": 0,
        "files_status": "pending",
        "files_stored": 0,
        "last_seen_at": NOW,
    }
    values.update(overrides)
    return Commit(**values)


async def _rejected(session_factory, build) -> None:
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                await build(session)


async def test_commit_cannot_reference_another_owners_repository(session_factory):
    async with session_factory() as session, session.begin():
        alice = await _developer(session, "alice", 1)
        bob = await _developer(session, "bob", 2)
        alice_repo = await _repository(session, alice)

    async def cross_owner(session):
        session.add(_commit(bob, alice_repo, developer_id=bob))
        await session.flush()

    await _rejected(session_factory, cross_owner)

    async def cross_owner_interval(session):
        session.add(
            IngestionCoverageInterval(
                owner_id=bob,
                repository_id=alice_repo,
                stream="commits",
                range_start=NOW,
                range_end=NOW.replace(day=2),
                status="ingested",
                ingested_count=0,
            )
        )
        await session.flush()

    await _rejected(session_factory, cross_owner_interval)

    async def cross_owner_state(session):
        session.add(
            RepositorySyncState(
                owner_id=bob,
                repository_id=alice_repo,
                commits_status="never",
                commits_backfill_done=False,
                run_commits_used=0,
            )
        )
        await session.flush()

    await _rejected(session_factory, cross_owner_state)


@pytest.mark.parametrize(
    "overrides",
    [
        {"sha": "not-a-sha"},
        {"detail_status": "pending", "files_status": "complete"},
        {"detail_status": "unavailable", "files_status": "pending"},
        {"detail_status": "pending", "additions": 3},
        {"detail_status": "fetched", "files_status": "pending", "files_stored": 2},
        {
            "detail_status": "fetched",
            "files_status": "complete",
            "files_expected": 5,
            "files_stored": 4,
        },
        {"detail_status": "fetched", "files_status": "excluded", "files_stored": 0},
        {"files_status": "bogus"},
    ],
)
async def test_inconsistent_commit_statuses_are_rejected(session_factory, overrides):
    async with session_factory() as session, session.begin():
        owner = await _developer(session, "alice", 1)
        repository = await _repository(session, owner)

    async def insert(session):
        session.add(_commit(owner, repository, **overrides))
        await session.flush()

    await _rejected(session_factory, insert)


async def test_interval_requires_reason_when_unavailable_and_a_real_range(
    session_factory,
):
    async with session_factory() as session, session.begin():
        owner = await _developer(session, "alice", 1)
        repository = await _repository(session, owner)

    def interval(**overrides):
        values = {
            "owner_id": owner,
            "repository_id": repository,
            "stream": "commits",
            "range_start": NOW,
            "range_end": NOW.replace(day=2),
            "status": "ingested",
            "ingested_count": 0,
        }
        values.update(overrides)
        return IngestionCoverageInterval(**values)

    for bad in (
        interval(status="unavailable"),  # no reason
        interval(range_end=NOW),  # empty range
        interval(status="complete"),
    ):

        async def insert(session, bad=bad):
            session.add(bad)
            await session.flush()

        await _rejected(session_factory, insert)


async def test_only_one_active_deep_job_per_owner(session_factory):
    async with session_factory() as session, session.begin():
        owner = await _developer(session, "alice", 1)
        session.add(
            SyncJob(
                kind="deep", developer_username="alice", owner_id=owner, status="queued"
            )
        )

    async def second(session):
        session.add(
            SyncJob(
                kind="deep",
                developer_username="alice",
                owner_id=owner,
                status="running",
            )
        )
        await session.flush()

    await _rejected(session_factory, second)

    # Finished deep jobs and profile jobs are not limited.
    async with session_factory() as session, session.begin():
        session.add_all(
            [
                SyncJob(
                    kind="deep",
                    developer_username="alice",
                    owner_id=owner,
                    status="succeeded",
                ),
                SyncJob(developer_username="alice", owner_id=owner, status="queued"),
                SyncJob(developer_username="alice", owner_id=owner, status="queued"),
            ]
        )


async def test_deleting_a_repository_cascades_to_its_deep_rows(session_factory):
    async with session_factory() as session, session.begin():
        owner = await _developer(session, "alice", 1)
        repository = await _repository(session, owner)
        session.add_all(
            [
                _commit(owner, repository),
                RepositorySyncState(
                    owner_id=owner,
                    repository_id=repository,
                    commits_status="ok",
                    commits_backfill_done=True,
                    run_commits_used=0,
                ),
                IngestionCoverageInterval(
                    owner_id=owner,
                    repository_id=repository,
                    stream="commits",
                    range_start=NOW,
                    range_end=NOW.replace(day=2),
                    status="ingested",
                    ingested_count=1,
                ),
                RepositoryStorageUsage(
                    owner_id=owner,
                    repository_id=repository,
                    commits_rows=1,
                    coverage_interval_rows=1,
                    text_bytes=1,
                ),
            ]
        )

    async with session_factory() as session, session.begin():
        await session.execute(delete(Repository).where(Repository.id == repository))

    async with session_factory() as session:
        for model in (
            Commit,
            RepositorySyncState,
            IngestionCoverageInterval,
            RepositoryStorageUsage,
        ):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
