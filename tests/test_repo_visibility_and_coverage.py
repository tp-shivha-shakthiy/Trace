"""Private repository ingestion, truncation visibility and repo transfers.

All GitHub traffic is mocked (``httpx.MockTransport``); none of this was
checked against the live API. The endpoint behaviour mirrored here follows
GitHub's REST documentation: ``/users/{username}/repos`` lists public
repositories, ``/user/repos`` lists the token account's repositories.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from app.config import Settings
from app.errors import GitHubApiError
from app.github import GitHubClient
from app.main import create_app
from app.models import (
    Developer,
    FetchedDeveloper,
    GithubEvent,
    Repository,
    SyncJob,
)
from app.services import profiles
from app.services.ingestion import IngestionService
from app.services.jobs import IngestionJobWorker
from app.services.sync_coverage import IngestionLimits
from sqlalchemy import func, select
from tests.conftest import (
    TEST_DATABASE_URL,
    async_test_client,
    make_event,
    make_github_handler,
    make_repo,
    make_user,
)


def _settings(**overrides) -> Settings:
    return Settings(
        database_url=TEST_DATABASE_URL,
        github_token=None,
        serve_spa=False,
        **overrides,
    )


class Recorder:
    def __init__(self, handler):
        self._handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def for_path(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == path]


def _github(handler, settings: Settings | None = None) -> GitHubClient:
    return GitHubClient(
        settings or _settings(),
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://api.github.com",
        ),
    )


async def _count(session_factory, model, *where) -> int:
    async with session_factory() as session:
        return await session.scalar(
            select(func.count()).select_from(model).where(*where)
        )


PUBLIC = [make_repo(0), make_repo(1)]
PRIVATE = [make_repo(7, private=True), make_repo(8, private=True)]
PRIVATE_EVENT = {
    **make_event(2),
    "id": "50000001",
    "repo": {"id": 107, "name": "octocat/repo-7"},
}


def _owner_handler():
    """Public data for everyone; private repos/events only with a token."""
    anonymous = make_github_handler(repos=PUBLIC, private_repos=PRIVATE)
    authed_events = make_github_handler(
        repos=PUBLIC,
        private_repos=PRIVATE,
        events=[PRIVATE_EVENT, make_event(0), make_event(1)],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization"):
            return authed_events(request)
        if request.url.path == "/users/octocat/events":
            return httpx.Response(200, json=[make_event(0), make_event(1)])
        return anonymous(request)

    return handler


# --- Private repositories -------------------------------------------------------


async def test_anonymous_sync_reads_public_endpoint_and_stores_public_only(
    session_factory,
):
    recorder = Recorder(_owner_handler())
    result = await IngestionService(_github(recorder), session_factory).run(
        "octocat"
    )

    assert "/user/repos" not in recorder.paths()
    assert "/user" not in recorder.paths()
    assert recorder.for_path("/users/octocat/repos")
    assert result.repositories_synced == 2
    assert await _count(session_factory, Repository, Repository.is_private) == 0


async def test_owner_token_sync_reads_owned_repos_including_private(
    session_factory,
):
    recorder = Recorder(_owner_handler())
    result = await IngestionService(_github(recorder), session_factory).run(
        "octocat", token="tok-owner"
    )

    assert "/users/octocat/repos" not in recorder.paths()
    (repo_request,) = recorder.for_path("/user/repos")
    params = repo_request.url.params
    assert params["affiliation"] == "owner"
    assert params["visibility"] == "all"
    assert "type" not in params  # GitHub rejects type with these (422)
    assert repo_request.headers["Authorization"] == "Bearer tok-owner"

    assert result.repositories_synced == 4
    async with session_factory() as session:
        flags = {
            r.full_name: r.is_private for r in await session.scalars(select(Repository))
        }
        private_event = await session.scalar(
            select(GithubEvent).where(GithubEvent.github_event_id == "50000001")
        )
    assert flags == {
        "octocat/repo-0": False,
        "octocat/repo-1": False,
        "octocat/repo-7": True,
        "octocat/repo-8": True,
    }
    assert private_event is not None and private_event.is_private is True


async def test_owned_repos_paginate_across_pages(session_factory):
    private = [make_repo(i, private=i % 2 == 0) for i in range(5)]
    recorder = Recorder(make_github_handler(repos=[], private_repos=private))
    settings = _settings(ingestion_repos_per_page=2, ingestion_repos_max_pages=5)

    result = await IngestionService(
        _github(recorder, settings), session_factory
    ).run("octocat", token="tok")

    pages = [int(r.url.params["page"]) for r in recorder.for_path("/user/repos")]
    assert pages == [1, 2, 3]
    assert result.repositories_synced == 5
    assert result.repositories_truncated is False
    assert await _count(session_factory, Repository, Repository.is_private) == 3


async def test_token_of_another_account_is_refused_and_nothing_is_stored(
    session_factory,
):
    base = make_github_handler(private_repos=PRIVATE)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user":  # the token belongs to account 999
            return httpx.Response(200, json={**make_user("someone"), "id": 999})
        return base(request)

    recorder = Recorder(handler)
    with pytest.raises(GitHubApiError, match="does not belong"):
        await IngestionService(_github(recorder), session_factory).run(
            "octocat", token="tok-someone"
        )

    assert "/user/repos" not in recorder.paths()
    assert await _count(session_factory, Developer) == 0
    assert await _count(session_factory, Repository) == 0


async def test_public_view_of_owner_snapshot_hides_private_repos(session_factory):
    async with session_factory() as session:
        async with session.begin():
            owner = Developer(username="octocat", github_id=1, github_token="tok")
            session.add(owner)
        owner_id = owner.id
    await IngestionService(_github(_owner_handler()), session_factory).run(
        "octocat", token="tok", owner_id=owner_id
    )

    async with session_factory() as session:
        owner_row = await session.get(Developer, owner_id)
        mine = await profiles.get_my_profile(session, owner_row)
        public_repos = (
            await session.scalars(
                select(Repository.full_name).where(
                    Repository.owner_id == owner_id,
                    Repository.is_private.is_(False),
                )
            )
        ).all()
    assert mine["summary"]["total_repositories"] == 4
    assert sorted(public_repos) == ["octocat/repo-0", "octocat/repo-1"]


async def _wait(worker, job_id: str, status: str) -> SyncJob:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 15
    while loop.time() < deadline:
        job = await worker.get_job(job_id)
        if job is not None and job.status == status:
            return job
        await asyncio.sleep(0.05)
    raise AssertionError(f"job never reached {status}")


async def test_token_job_uses_requesting_owners_token_by_id(session_factory):
    """The worker reads the token from the owner's row, never by username."""
    async with session_factory() as session:
        async with session.begin():
            octocat = Developer(username="octocat", github_id=1, github_token="tok-oc")
            mallory = Developer(username="mallory", github_id=2, github_token="tok-m")
            session.add_all([octocat, mallory])
        octocat_id, mallory_id = octocat.id, mallory.id

    base = make_github_handler(private_repos=PRIVATE)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user":
            token_accounts = {"Bearer tok-oc": 1, "Bearer tok-m": 2}
            account = token_accounts.get(request.headers.get("Authorization"))
            login = "octocat" if account == 1 else "mallory"
            return httpx.Response(200, json={**make_user(login), "id": account})
        return base(request)

    recorder = Recorder(handler)
    worker = IngestionJobWorker(session_factory, _github(recorder), concurrency=1)
    await worker.start()
    try:
        ok = await worker.create_and_enqueue(
            "octocat", use_token=True, owner_id=octocat_id
        )
        await _wait(worker, ok, "succeeded")
        # A token-backed job whose owner is not the synced account (routes
        # never create one; this is defence in depth) uses the owner's own
        # token, which ingestion then refuses for this username.
        bad = await worker.create_and_enqueue(
            "octocat", use_token=True, owner_id=mallory_id
        )
        failed = await _wait(worker, bad, "failed")
    finally:
        await worker.stop()

    assert "does not belong" in (failed.error_message or "")
    tokens = {r.headers.get("Authorization") for r in recorder.requests}
    assert tokens == {"Bearer tok-oc", "Bearer tok-m"}
    mallory_rows = await _count(
        session_factory, Repository, Repository.owner_id == mallory_id
    )
    assert mallory_rows == 0


# --- Truncation visibility --------------------------------------------------------


@pytest.mark.parametrize(
    ("count", "truncated"),
    [(3, False), (4, False), (6, True), (9, True)],
)
async def test_repo_pagination_reports_truncation(count, truncated):
    # limit = 2 per page * 3 pages = 6
    client = _github(
        make_github_handler(repos=[make_repo(i) for i in range(count)]),
        _settings(ingestion_repos_per_page=2, ingestion_repos_max_pages=3),
    )
    fetched = await client.get_user_repos("octocat")
    assert len(fetched) == min(count, 6)
    assert fetched.truncated is truncated


@pytest.mark.parametrize(
    ("count", "truncated"),
    [(0, False), (5, False), (6, True), (8, True)],
)
async def test_event_pagination_reports_truncation(count, truncated):
    client = _github(
        make_github_handler(events=[make_event(i) for i in range(count)]),
        _settings(ingestion_events_per_page=3, ingestion_events_max_pages=2),
    )
    fetched = await client.get_user_events("octocat")
    assert len(fetched) == min(count, 6)
    assert fetched.truncated is truncated


def _limited_settings() -> Settings:
    # Limits: 2 repositories, 3 events per sync.
    return _settings(
        ingestion_repos_per_page=1,
        ingestion_repos_max_pages=2,
        ingestion_events_per_page=3,
        ingestion_events_max_pages=1,
    )


@pytest.mark.parametrize(
    ("repos", "events", "repos_truncated", "events_truncated"),
    [
        (1, 2, False, False),
        (3, 2, True, False),
        (1, 4, False, True),
        (3, 4, True, True),
    ],
)
async def test_sync_result_job_and_profile_expose_truncation(
    session_factory, repos, events, repos_truncated, events_truncated
):
    settings = _limited_settings()
    handler = make_github_handler(
        repos=[make_repo(i) for i in range(repos)],
        events=[make_event(i) for i in range(events)],
    )
    async with session_factory() as session:
        async with session.begin():
            owner = Developer(username="octocat", github_id=1)
            session.add(owner)
        owner_id = owner.id

    # Exact flags on the ingestion result.
    result = await IngestionService(_github(handler, settings), session_factory).run(
        "octocat", owner_id=owner_id
    )
    assert result.repositories_truncated is repos_truncated
    assert result.events_truncated is events_truncated

    # The same through a worker job and the HTTP API.
    worker = IngestionJobWorker(
        session_factory, _github(handler, settings), concurrency=1
    )
    await worker.start()
    try:
        job_id = await worker.create_and_enqueue("octocat", owner_id=owner_id)
        await _wait(worker, job_id, "succeeded")
    finally:
        await worker.stop()

    from app.services import sessions

    async with session_factory() as session:
        async with session.begin():
            owner_row = await session.get(Developer, owner_id)
            cookie = await sessions.create_session(session, owner_row)

    app = create_app(
        settings=settings,
        session_factory=session_factory,
        github_client=_github(handler, settings),
    )
    async with async_test_client(app) as client:
        job = (
            await client.get(
                f"/api/v1/sync/{job_id}", cookies={sessions.SESSION_COOKIE: cookie}
            )
        ).json()
        profile = (
            await client.get(
                "/api/v1/me/profile", cookies={sessions.SESSION_COOKIE: cookie}
            )
        ).json()

    assert (job["repositories_limit"], job["events_limit"]) == (2, 3)
    assert job["repositories_truncated"] is repos_truncated
    assert job["events_truncated"] is events_truncated
    coverage = profile["sync_coverage"]
    assert coverage["job_id"] == job_id
    assert coverage["repositories_truncated"] is repos_truncated
    assert coverage["events_truncated"] is events_truncated
    assert coverage["complete"] is not (repos_truncated or events_truncated)


async def test_unfinished_or_failed_job_reports_no_truncation(session_factory, app):
    async with session_factory() as session:
        async with session.begin():
            failed = SyncJob(
                developer_username="octocat",
                status="failed",
                repositories_synced=500,
                events_fetched=500,
            )
            session.add(failed)
        job_id = failed.id

    async with async_test_client(app) as client:
        job = (await client.get(f"/api/v1/sync/{job_id}")).json()

    assert job["repositories_truncated"] is False
    assert job["events_truncated"] is False
    assert job["repositories_limit"] == IngestionLimits.from_settings().repositories


async def test_profile_without_successful_sync_has_no_coverage(session_factory):
    async with session_factory() as session:
        async with session.begin():
            owner = Developer(username="octocat", github_id=1)
            session.add(owner)
    async with session_factory() as session:
        owner_row = await session.scalar(select(Developer))
        profile = await profiles.get_my_profile(session, owner_row)
    assert profile["sync_coverage"] is None


async def test_profile_coverage_follows_latest_successful_sync(session_factory):
    settings = _limited_settings()
    async with session_factory() as session:
        async with session.begin():
            owner = Developer(username="octocat", github_id=1)
            session.add(owner)
        owner_id = owner.id

    async def sync(repo_count: int) -> str:
        handler = make_github_handler(
            repos=[make_repo(i) for i in range(repo_count)], events=[]
        )
        worker = IngestionJobWorker(
            session_factory, _github(handler, settings), concurrency=1
        )
        await worker.start()
        try:
            job_id = await worker.create_and_enqueue("octocat", owner_id=owner_id)
            await _wait(worker, job_id, "succeeded")
        finally:
            await worker.stop()
        return job_id

    limits = IngestionLimits.from_settings(settings)
    await sync(3)  # truncated
    latest = await sync(1)  # complete

    async with session_factory() as session:
        owner_row = await session.get(Developer, owner_id)
        profile = await profiles.get_my_profile(session, owner_row, limits=limits)
    assert profile["sync_coverage"]["job_id"] == latest
    assert profile["sync_coverage"]["complete"] is True


# --- Transferred repositories ---------------------------------------------------


async def test_transferred_repository_moves_to_new_owner_events_stay(session_factory):
    """alice/tool (id 700) is transferred to bob; the viewer fetched both."""
    async with session_factory() as session:
        async with session.begin():
            viewer = Developer(username="viewer", github_id=50)
            session.add(viewer)
        viewer_id = viewer.id

    tool = {**make_repo(0, "alice"), "id": 700, "name": "tool"}
    tool["full_name"] = "alice/tool"
    alice_event = {
        **make_event(0, "alice"),
        "id": "70000001",
        "repo": {"id": 700, "name": "alice/tool"},
    }
    alice = make_github_handler(
        username="alice",
        user={**make_user("alice"), "id": 501},
        repos=[tool, make_repo(1, "alice")],
        events=[alice_event],
    )
    await IngestionService(_github(alice), session_factory).run(
        "alice", owner_id=viewer_id
    )

    moved = {**tool, "full_name": "bob/tool", "html_url": "https://github.com/bob/tool"}
    bob = make_github_handler(
        username="bob",
        user={**make_user("bob"), "id": 502},
        repos=[moved, {**make_repo(2, "bob"), "id": 800}],
        events=[],
    )
    await IngestionService(_github(bob), session_factory).run(
        "bob", owner_id=viewer_id
    )

    async with session_factory() as session:
        ids = {
            d.username: d.id for d in await session.scalars(select(Developer))
        }
        # The worker records these grants; this test calls ingestion directly.
        session.add_all(
            [
                FetchedDeveloper(owner_id=viewer_id, developer_id=ids["alice"]),
                FetchedDeveloper(owner_id=viewer_id, developer_id=ids["bob"]),
            ]
        )
        await session.commit()
        row = await session.scalar(
            select(Repository).where(Repository.github_id == 700)
        )
        event = await session.scalar(
            select(GithubEvent).where(GithubEvent.github_event_id == "70000001")
        )
        viewer_row = await session.get(Developer, viewer_id)
        alice_view = await profiles.get_developer_profile(
            session, "alice", viewer=viewer_row
        )
        bob_view = await profiles.get_developer_profile(
            session, "bob", viewer=viewer_row
        )

    assert (row.developer_id, row.full_name) == (ids["bob"], "bob/tool")
    # The event is alice's activity and stays hers, linked to the same repo.
    assert (event.developer_id, event.repository_id) == (ids["alice"], row.id)
    alice_names = {r["full_name"] for r in alice_view["repositories"]}
    bob_names = {r["full_name"] for r in bob_view["repositories"]}
    assert "bob/tool" not in alice_names
    assert "bob/tool" in bob_names
    assert await _count(session_factory, Repository, Repository.github_id == 700) == 1
