"""Repository identity across renames and delete/recreate (review finding H1).

A repository is identified by ``(owner_id, github_id)``. When GitHub gives a
stored row's ``full_name`` to another repository, the row is marked
``name_superseded_at`` and kept with its commits, coverage, sync state and
storage usage; nothing is deleted, so nothing cascades. Only an explicit
repository delete (the owner removing a fetched snapshot) cascades.

PostgreSQL test database and ``tests.deep_fakes.FakeGitHub`` only.
"""

from __future__ import annotations

from datetime import timedelta

from app.models import (
    Commit,
    IngestionCoverageInterval,
    Repository,
    RepositoryStorageUsage,
    RepositorySyncState,
    SyncJob,
)
from app.normalizers import normalize_repo
from app.services.ingestion import IngestionService
from sqlalchemy import delete, func, select, update
from tests.deep_fakes import LOGIN, NOW, make_commit, make_repo_payload
from tests.test_deep_commits import (
    REPO,
    _fake,
    _job,
    _owner,
    _run,
    _spread,
)

OLD_GITHUB_ID = 5000  # make_repo_payload(0, ...)
NEW_GITHUB_ID = 6000


def _new_repo_named(name: str, pushed_at) -> dict:
    return {**make_repo_payload(1, pushed_at, name=name), "id": NEW_GITHUB_ID}


async def _row(session_factory, owner_id: int, github_id: int) -> Repository:
    async with session_factory() as session:
        return await session.scalar(
            select(Repository).where(
                Repository.owner_id == owner_id, Repository.github_id == github_id
            )
        )


async def _history(session_factory, owner_id: int, repository_id: int) -> dict:
    """Everything stored for one repository row."""
    async with session_factory() as session:

        async def rows(model, *columns):
            return set(
                (
                    await session.execute(
                        select(*columns).where(
                            model.owner_id == owner_id,
                            model.repository_id == repository_id,
                        )
                    )
                ).all()
            )

        return {
            "commits": await rows(Commit, Commit.sha),
            "intervals": await rows(
                IngestionCoverageInterval,
                IngestionCoverageInterval.range_start,
                IngestionCoverageInterval.range_end,
                IngestionCoverageInterval.status,
            ),
            "state": await rows(RepositorySyncState, RepositorySyncState.id),
            "usage": await rows(
                RepositoryStorageUsage, RepositoryStorageUsage.commits_rows
            ),
        }


async def _ingested_old_repo(session_factory) -> tuple[int, int, dict, object]:
    """Deep-ingest ``deep-0`` (GitHub id 5000); return its stored history."""
    owner = await _owner(session_factory)
    fake = _fake(_spread(25, timedelta(days=60)))
    await _run(fake, session_factory, await _job(session_factory, owner))
    old = await _row(session_factory, owner, OLD_GITHUB_ID)
    history = await _history(session_factory, owner, old.id)
    assert len(history["commits"]) == 25
    assert history["intervals"] and history["state"] and history["usage"]
    return owner, old.id, history, fake


async def _upsert(session_factory, owner: int, payloads: list[dict]) -> None:
    service = IngestionService(None, session_factory)  # type: ignore[arg-type]
    async with session_factory() as session, session.begin():
        await service.upsert_repositories(
            session, [normalize_repo(p) for p in payloads], owner, owner
        )


# --- rename collision ---------------------------------------------------------


async def test_rename_collision_in_deep_selection_keeps_old_history(
    session_factory,
):
    """The review's H1 scenario, through deep selection.

    deep-0 (id 5000) is renamed on GitHub and goes quiet (outside the
    window, so not in the eligible set); a new repository takes the name
    deep-0. M1 deleted id 5000's row, cascading to its commits.
    """
    owner, old_id, before, fake = await _ingested_old_repo(session_factory)

    later = NOW + timedelta(days=1)
    fake.repos = [
        make_repo_payload(0, NOW - timedelta(days=400), name="deep-0-old"),
        _new_repo_named("deep-0", later - timedelta(hours=1)),
    ]
    fake.commits = {
        REPO: [
            make_commit(REPO, 1000 + i, later - timedelta(days=i + 1)) for i in range(5)
        ]
    }
    await _run(fake, session_factory, await _job(session_factory, owner), now=later)

    old = await _row(session_factory, owner, OLD_GITHUB_ID)
    new = await _row(session_factory, owner, NEW_GITHUB_ID)
    assert old is not None and old.id == old_id
    # Its real last-known name is kept, not rewritten to a placeholder.
    assert old.full_name == f"{LOGIN}/deep-0"
    assert old.name_superseded_at is not None
    assert await _history(session_factory, owner, old_id) == before
    assert new.full_name == f"{LOGIN}/deep-0" and new.name_superseded_at is None
    new_history = await _history(session_factory, owner, new.id)
    assert len(new_history["commits"]) == 5
    assert not new_history["commits"] & before["commits"]


async def test_superseded_repository_is_never_deep_synced_by_its_stale_name(
    session_factory,
):
    """A superseded row that is still 'selected' (incomplete inventory) must
    not be listed by name: that name now returns the other repository."""
    owner, old_id, before, fake = await _ingested_old_repo(session_factory)
    await _upsert(
        session_factory, owner, [_new_repo_named("deep-0", NOW - timedelta(hours=1))]
    )
    fake.repos = [_new_repo_named("deep-0", NOW - timedelta(hours=1))]
    fake.commits = {REPO: _spread(5, timedelta(days=10), first=1000)}
    job_id = await _job(session_factory, owner)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(RepositorySyncState)
            .where(RepositorySyncState.repository_id == old_id)
            .values(selection_status="selected", last_pass_job_id=None)
        )
        # Selection already done for this job: only the selected rows run.
        await session.execute(
            update(SyncJob).where(SyncJob.id == job_id).values(repos_selected=1)
        )
    fake.requests.clear()

    await _run(fake, session_factory, job_id, now=NOW + timedelta(hours=1))

    assert await _history(session_factory, owner, old_id) == before
    assert not any(path.startswith(f"/repos/{REPO}") for path in fake.requests)


async def test_rename_within_one_sync_swaps_names_without_placeholders(
    session_factory,
):
    owner = await _owner(session_factory)
    a = make_repo_payload(0, NOW, name="x")
    b = make_repo_payload(2, NOW, name="y")
    await _upsert(session_factory, owner, [a, b])

    await _upsert(
        session_factory,
        owner,
        [
            {**a, "name": "y", "full_name": f"{LOGIN}/y"},
            {**b, "name": "x", "full_name": f"{LOGIN}/x"},
        ],
    )

    rows = {
        r.github_id: (r.full_name, r.name_superseded_at)
        for r in [
            await _row(session_factory, owner, a["id"]),
            await _row(session_factory, owner, b["id"]),
        ]
    }
    assert rows == {a["id"]: (f"{LOGIN}/y", None), b["id"]: (f"{LOGIN}/x", None)}


async def test_superseded_repository_listed_again_is_current_with_its_history(
    session_factory,
):
    owner, old_id, before, _fake_github = await _ingested_old_repo(session_factory)
    await _upsert(
        session_factory, owner, [_new_repo_named("deep-0", NOW - timedelta(hours=1))]
    )
    assert (await _row(session_factory, owner, OLD_GITHUB_ID)).name_superseded_at

    # The profile sync lists id 5000 again, under its new name.
    await _upsert(
        session_factory,
        owner,
        [make_repo_payload(0, NOW - timedelta(days=400), name="deep-0-old")],
    )

    old = await _row(session_factory, owner, OLD_GITHUB_ID)
    assert old.id == old_id
    assert old.full_name == f"{LOGIN}/deep-0-old"
    assert old.name_superseded_at is None
    assert await _history(session_factory, owner, old_id) == before


# --- delete and recreate ------------------------------------------------------


async def test_delete_and_recreate_under_the_same_name_keeps_old_history(
    session_factory,
):
    """GitHub deletes deep-0 and a new repository is created as deep-0. The
    profile sync (M1 upsert path) only lists the new one."""
    owner, old_id, before, _fake_github = await _ingested_old_repo(session_factory)

    await _upsert(
        session_factory, owner, [_new_repo_named("deep-0", NOW + timedelta(hours=1))]
    )

    old = await _row(session_factory, owner, OLD_GITHUB_ID)
    new = await _row(session_factory, owner, NEW_GITHUB_ID)
    assert old.id == old_id and old.name_superseded_at is not None
    assert old.full_name == new.full_name == f"{LOGIN}/deep-0"
    assert new.id != old_id and new.name_superseded_at is None
    assert await _history(session_factory, owner, old_id) == before
    async with session_factory() as session:
        current = await session.scalar(
            select(func.count())
            .select_from(Repository)
            .where(
                Repository.owner_id == owner,
                Repository.full_name == f"{LOGIN}/deep-0",
                Repository.name_superseded_at.is_(None),
            )
        )
    assert current == 1


async def test_supersession_never_cascades_but_explicit_delete_still_does(
    session_factory,
):
    owner, old_id, before, _fake_github = await _ingested_old_repo(session_factory)
    await _upsert(
        session_factory, owner, [_new_repo_named("deep-0", NOW + timedelta(hours=1))]
    )
    assert await _history(session_factory, owner, old_id) == before

    # Explicit removal (e.g. the owner deleting the fetched snapshot) is the
    # only path that removes a repository, and it takes its deep rows along.
    async with session_factory() as session, session.begin():
        await session.execute(delete(Repository).where(Repository.id == old_id))
    assert await _history(session_factory, owner, old_id) == {
        "commits": set(),
        "intervals": set(),
        "state": set(),
        "usage": set(),
    }
