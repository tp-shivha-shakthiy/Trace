"""GitHub ingestion and synchronization reliability (M1).

Each test drives the real ``GitHubClient`` over ``httpx.MockTransport`` and,
where persistence matters, the real ``IngestionService`` / worker against the
isolated test database. No request leaves the machine.

Covered behaviour:

* pagination across several pages, including items repeated across pages
* retries for transient failures (5xx, network errors)
* rate limits: Retry-After honoured and bounded, non-rate-limit 403s
* idempotent repeated syncs with changing data
* partial failures (atomic rollback) and later recovery
* per-owner isolation of synced data and OAuth tokens
* identity changes on GitHub (renamed accounts, renamed/recreated repos)
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from app.config import Settings
from app.errors import GitHubApiError, GitHubRateLimitError
from app.github import GitHubClient
from app.models import Developer, FetchedDeveloper, GithubEvent, Repository, SyncJob
from app.services import profiles
from app.services.ingestion import IngestionService
from app.services.jobs import IngestionJobWorker
from sqlalchemy import func, select
from tests.conftest import (
    TEST_DATABASE_URL,
    make_event,
    make_github_handler,
    make_repo,
    make_user,
)

_REAL_SLEEP = asyncio.sleep


def _settings(**overrides) -> Settings:
    values = {
        "database_url": TEST_DATABASE_URL,
        "github_token": None,
        "github_retries": 2,
    }
    values.update(overrides)
    return Settings(**values)


def _github(handler, settings: Settings | None = None) -> GitHubClient:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://api.github.com",
    )
    return GitHubClient(settings or _settings(), client=client)


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    """Record the client's back-off sleeps instead of waiting them out."""
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)
        await _REAL_SLEEP(0)

    monkeypatch.setattr("app.github.asyncio.sleep", fake_sleep)
    return recorded


class Recorder:
    """Wraps a handler and records every request it serves."""

    def __init__(self, handler):
        self._handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    def pages(self, path: str) -> list[int]:
        return [
            int(r.url.params["page"]) for r in self.requests if r.url.path == path
        ]

    def count(self, path: str) -> int:
        return sum(1 for r in self.requests if r.url.path == path)


async def _count(session_factory, model, *where) -> int:
    async with session_factory() as session:
        return await session.scalar(
            select(func.count()).select_from(model).where(*where)
        )


# --- Pagination -------------------------------------------------------------


async def test_pagination_walks_every_page_until_a_short_page():
    repos = [make_repo(i) for i in range(7)]
    recorder = Recorder(make_github_handler(repos=repos))
    client = _github(
        recorder, _settings(ingestion_repos_per_page=2, ingestion_repos_max_pages=10)
    )

    fetched = await client.get_user_repos("octocat")

    assert [r["id"] for r in fetched] == [r["id"] for r in repos]
    assert recorder.pages("/users/octocat/repos") == [1, 2, 3, 4]
    assert all(
        r.url.params["per_page"] == "2"
        for r in recorder.requests
        if r.url.path == "/users/octocat/repos"
    )


async def test_pagination_stops_on_empty_page_after_exact_multiple():
    repos = [make_repo(i) for i in range(6)]
    recorder = Recorder(make_github_handler(repos=repos))
    client = _github(
        recorder, _settings(ingestion_repos_per_page=2, ingestion_repos_max_pages=10)
    )

    fetched = await client.get_user_repos("octocat")

    assert len(fetched) == 6
    assert recorder.pages("/users/octocat/repos") == [1, 2, 3, 4]


async def test_pagination_is_bounded_by_max_pages():
    events = [make_event(i) for i in range(9)]
    recorder = Recorder(make_github_handler(events=events))
    client = _github(
        recorder, _settings(ingestion_events_per_page=2, ingestion_events_max_pages=3)
    )

    fetched = await client.get_user_events("octocat")

    assert [e["id"] for e in fetched] == [e["id"] for e in events[:6]]
    assert recorder.pages("/users/octocat/events") == [1, 2, 3]


def _shifting_events_handler(events: list[dict], new_event: dict):
    """Events feed where a new event arrives between page 1 and page 2.

    GitHub's newest-first offset pagination then repeats the last item of
    page 1 at the top of page 2.
    """
    base = make_github_handler(events=events)
    state = {"shifted": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat/events":
            page = int(request.url.params["page"])
            per_page = int(request.url.params["per_page"])
            feed = [new_event, *events] if state["shifted"] else events
            if page == 1:
                state["shifted"] = True
            start = (page - 1) * per_page
            return httpx.Response(200, json=feed[start : start + per_page])
        return base(request)

    return handler


async def test_items_repeated_across_shifting_pages_are_returned_once():
    events = [make_event(i) for i in range(5)]
    new_event = {**make_event(0), "id": "39999999"}
    client = _github(
        _shifting_events_handler(events, new_event),
        _settings(ingestion_events_per_page=2, ingestion_events_max_pages=5),
    )

    fetched = await client.get_user_events("octocat")

    ids = [e["id"] for e in fetched]
    assert len(ids) == len(set(ids))
    assert set(ids) == {e["id"] for e in events}


async def test_multi_page_sync_with_repeated_repo_persists_each_row_once(
    session_factory,
):
    """A repo listed on two pages used to abort the whole sync.

    Postgres rejects an ``ON CONFLICT DO UPDATE`` that touches one row twice
    in a single statement ("cannot affect row a second time").
    """
    repos = [make_repo(i) for i in range(5)]
    base = make_github_handler(repos=repos)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat/repos":
            page = int(request.url.params["page"])
            # page 2 repeats the last repo of page 1 (a repo was created
            # between the two requests).
            pages = {1: repos[0:2], 2: repos[1:3], 3: repos[3:5], 4: []}
            return httpx.Response(200, json=pages[page])
        return base(request)

    settings = _settings(ingestion_repos_per_page=2, ingestion_repos_max_pages=10)
    service = IngestionService(_github(handler, settings), session_factory)

    result = await service.run("octocat")

    assert result.repositories_synced == 5
    assert await _count(session_factory, Repository) == 5


async def test_persist_tolerates_duplicate_items_in_a_bundle(session_factory):
    """``persist`` is also called with bundles built elsewhere (demo seed)."""
    from app.normalizers import (
        DeveloperBundle,
        normalize_event,
        normalize_repo,
        normalize_user,
    )

    service = IngestionService(_github(make_github_handler()), session_factory)
    repo = normalize_repo(make_repo(0))
    event = normalize_event(make_event(0))
    bundle = DeveloperBundle(
        user=normalize_user(make_user()),
        repositories=[repo, repo],
        events=[event, event],
    )

    result = await service.persist(bundle)

    assert result.repositories_synced == 1
    assert (result.events_fetched, result.events_persisted) == (1, 1)
    assert await _count(session_factory, Repository) == 1
    assert await _count(session_factory, GithubEvent) == 1


# --- Transient failures -----------------------------------------------------


def _sequence_handler(responses: list):
    """Serve ``/users/octocat`` from a scripted list of outcomes."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        index = min(calls["n"], len(responses) - 1)
        calls["n"] += 1
        outcome = responses[index]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    handler.calls = calls
    return handler


async def test_transient_5xx_is_retried_then_succeeds(sleeps):
    handler = _sequence_handler(
        [
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json=make_user()),
        ]
    )
    client = _github(handler, _settings(github_retries=2))

    user = await client.get_user("octocat")

    assert user["login"] == "octocat"
    assert handler.calls["n"] == 3
    assert sleeps == [0.5, 1.0]  # linear back-off between attempts


async def test_network_error_is_retried_then_succeeds(sleeps):
    request = httpx.Request("GET", "https://api.github.com/users/octocat")
    handler = _sequence_handler(
        [
            httpx.ConnectError("connection reset", request=request),
            httpx.ReadTimeout("timed out", request=request),
            httpx.Response(200, json=make_user()),
        ]
    )
    client = _github(handler, _settings(github_retries=2))

    user = await client.get_user("octocat")

    assert user["login"] == "octocat"
    assert handler.calls["n"] == 3


async def test_persistent_5xx_gives_up_after_configured_retries(sleeps):
    handler = _sequence_handler([httpx.Response(500, text="boom")])
    client = _github(handler, _settings(github_retries=2))

    with pytest.raises(GitHubApiError, match="returned 500"):
        await client.get_user("octocat")

    assert handler.calls["n"] == 3  # 1 attempt + 2 retries
    assert len(sleeps) == 2


async def test_persistent_network_error_maps_to_github_api_error(sleeps):
    request = httpx.Request("GET", "https://api.github.com/users/octocat")
    handler = _sequence_handler([httpx.ConnectError("down", request=request)])
    client = _github(handler, _settings(github_retries=1))

    with pytest.raises(GitHubApiError, match="network error"):
        await client.get_user("octocat")

    assert handler.calls["n"] == 2


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, {"message": "Bad credentials"}),
        (403, {"message": "Resource not accessible by integration"}),
        (422, {"message": "Validation Failed"}),
    ],
)
async def test_non_transient_client_errors_fail_fast_with_typed_error(
    sleeps, status, body
):
    handler = _sequence_handler([httpx.Response(status, json=body)])
    client = _github(handler)

    with pytest.raises(GitHubApiError, match=body["message"]) as raised:
        await client.get_user("octocat")

    assert not isinstance(raised.value, GitHubRateLimitError)
    assert handler.calls["n"] == 1
    assert sleeps == []


async def test_invalid_json_maps_to_github_api_error():
    handler = _sequence_handler([httpx.Response(200, text="<html>oops</html>")])
    client = _github(handler)

    with pytest.raises(GitHubApiError, match="invalid JSON"):
        await client.get_user("octocat")


# --- Rate limits ------------------------------------------------------------


async def test_retry_after_is_honoured_then_request_succeeds(sleeps):
    handler = _sequence_handler(
        [
            httpx.Response(
                429,
                json={"message": "You have exceeded a secondary rate limit"},
                headers={"Retry-After": "7"},
            ),
            httpx.Response(200, json=make_user()),
        ]
    )
    client = _github(handler)

    user = await client.get_user("octocat")

    assert user["login"] == "octocat"
    assert sleeps == [7.0]
    assert handler.calls["n"] == 2


async def test_long_retry_after_fails_fast_instead_of_blocking(sleeps):
    handler = _sequence_handler(
        [httpx.Response(403, json={"message": "x"}, headers={"Retry-After": "3600"})]
    )
    client = _github(handler, _settings(github_max_retry_wait_seconds=60))

    with pytest.raises(GitHubRateLimitError, match="retry-after=3600"):
        await client.get_user("octocat")

    assert sleeps == []
    assert handler.calls["n"] == 1


async def test_unparseable_retry_after_raises_rate_limit_not_value_error(sleeps):
    handler = _sequence_handler(
        [
            httpx.Response(
                429,
                json={"message": "slow down"},
                headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"},
            )
        ]
    )
    client = _github(handler)

    with pytest.raises(GitHubRateLimitError):
        await client.get_user("octocat")

    assert sleeps == []


async def test_primary_rate_limit_exhausted_fails_with_reset_details(sleeps):
    handler = _sequence_handler(
        [
            httpx.Response(
                403,
                json={"message": "API rate limit exceeded for user ID 1."},
                headers={
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": "1767225600",
                },
            )
        ]
    )
    client = _github(handler)

    with pytest.raises(GitHubRateLimitError, match="reset=1767225600"):
        await client.get_user("octocat")

    assert handler.calls["n"] == 1
    assert sleeps == []


async def test_secondary_rate_limit_403_without_headers_is_a_rate_limit(sleeps):
    handler = _sequence_handler(
        [
            httpx.Response(
                403,
                json={"message": "You have exceeded a secondary rate limit."},
            )
        ]
    )
    client = _github(handler)

    with pytest.raises(GitHubRateLimitError):
        await client.get_user("octocat")


async def test_rate_limit_retries_are_bounded(sleeps):
    handler = _sequence_handler(
        [httpx.Response(429, json={"message": "x"}, headers={"Retry-After": "1"})]
    )
    client = _github(handler, _settings(github_retries=2))

    with pytest.raises(GitHubRateLimitError):
        await client.get_user("octocat")

    assert handler.calls["n"] == 3
    assert sleeps == [1.0, 1.0]


async def test_per_request_token_is_sent_without_leaking_to_other_requests():
    recorder = Recorder(make_github_handler())
    client = _github(recorder)

    await client.get_user("octocat", token="tok-owner")
    await client.get_user("octocat")

    first, second = recorder.requests
    assert first.headers["Authorization"] == "Bearer tok-owner"
    assert "Authorization" not in second.headers


# --- Idempotent repeated syncs ---------------------------------------------


async def test_repeated_syncs_add_only_new_events_and_refresh_repo_metadata(
    session_factory,
):
    settings = _settings(ingestion_events_per_page=2, ingestion_events_max_pages=10)
    repos = [make_repo(i) for i in range(3)]
    first_events = [make_event(i) for i in range(4)]
    service = IngestionService(
        _github(make_github_handler(repos=repos, events=first_events), settings),
        session_factory,
    )
    first = await service.run("octocat")

    # Second sync: two new events on top, the feed still contains the old
    # ones, and a repository gained stars.
    new_events = [
        {**make_event(5), "id": "40000001"},
        {**make_event(6), "id": "40000002"},
    ]
    starred = [{**repos[0], "stargazers_count": 999}, *repos[1:]]
    service = IngestionService(
        _github(
            make_github_handler(repos=starred, events=new_events + first_events),
            settings,
        ),
        session_factory,
    )
    second = await service.run("octocat")
    third = await service.run("octocat")

    assert (first.events_persisted, first.events_duplicates) == (4, 0)
    assert (second.events_persisted, second.events_duplicates) == (2, 4)
    assert (third.events_persisted, third.events_duplicates) == (0, 6)
    assert await _count(session_factory, Developer) == 1
    assert await _count(session_factory, Repository) == 3
    assert await _count(session_factory, GithubEvent) == 6
    async with session_factory() as session:
        stars = await session.scalar(
            select(Repository.stargazers_count).where(Repository.github_id == 100)
        )
    assert stars == 999


async def test_concurrent_syncs_of_same_developer_do_not_duplicate(session_factory):
    service = IngestionService(_github(make_github_handler()), session_factory)

    results = await asyncio.gather(*(service.run("octocat") for _ in range(4)))

    assert sum(r.events_persisted for r in results) == 4
    assert await _count(session_factory, Developer) == 1
    assert await _count(session_factory, Repository) == 3
    assert await _count(session_factory, GithubEvent) == 4


# --- Partial failure and recovery -------------------------------------------


def _failing_paths_handler(base, failing: set[str], status: int = 500):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in failing:
            return httpx.Response(status, text="upstream failure")
        return base(request)

    return handler


async def test_failure_after_partial_fetch_persists_nothing_then_recovers(
    session_factory, sleeps
):
    """Repos and user fetched, events endpoint down: nothing half-written."""
    base = make_github_handler()
    broken = IngestionService(
        _github(_failing_paths_handler(base, {"/users/octocat/events"})),
        session_factory,
    )

    with pytest.raises(GitHubApiError):
        await broken.run("octocat")

    assert await _count(session_factory, Developer) == 0
    assert await _count(session_factory, Repository) == 0

    healthy = IngestionService(_github(base), session_factory)
    result = await healthy.run("octocat")

    assert (result.repositories_synced, result.events_persisted) == (3, 4)
    assert await _count(session_factory, GithubEvent) == 4


async def test_failed_resync_leaves_previous_snapshot_intact(session_factory, sleeps):
    repos = [make_repo(i) for i in range(3)]
    await IngestionService(
        _github(make_github_handler(repos=repos)), session_factory
    ).run("octocat")

    changed = [{**repo, "stargazers_count": 500} for repo in repos]
    changed_handler = make_github_handler(
        repos=changed, events=[make_event(i) for i in range(6)]
    )
    with pytest.raises(GitHubApiError):
        await IngestionService(
            _github(_failing_paths_handler(changed_handler, {"/users/octocat/events"})),
            session_factory,
        ).run("octocat")

    async with session_factory() as session:
        stars = set(await session.scalars(select(Repository.stargazers_count)))
    assert stars == {0, 2, 4}  # untouched: the failed sync rolled back
    assert await _count(session_factory, GithubEvent) == 4

    recovered = await IngestionService(
        _github(changed_handler), session_factory
    ).run("octocat")

    assert (recovered.events_persisted, recovered.events_duplicates) == (2, 4)
    async with session_factory() as session:
        stars = set(await session.scalars(select(Repository.stargazers_count)))
    assert stars == {500}
    assert await _count(session_factory, GithubEvent) == 6


async def test_failed_language_lookups_keep_stored_languages_and_domains(
    session_factory, sleeps
):
    repos = [make_repo(i) for i in range(3)]
    base = make_github_handler(repos=repos, languages={"Go": 7000, "Shell": 10})
    await IngestionService(_github(base), session_factory).run("octocat")

    async with session_factory() as session:
        before = {
            r.github_id: (r.languages, r.domains)
            for r in await session.scalars(select(Repository))
        }
    assert all(langs == {"Go": 7000, "Shell": 10} for langs, _ in before.values())

    language_paths = {f"/repos/{r['full_name']}/languages" for r in repos}
    result = await IngestionService(
        _github(_failing_paths_handler(base, language_paths)), session_factory
    ).run("octocat")

    assert result.repositories_synced == 3  # the sync itself still succeeds
    async with session_factory() as session:
        after = {
            r.github_id: (r.languages, r.domains)
            for r in await session.scalars(select(Repository))
        }
    assert after == before


async def test_repos_outside_language_limit_keep_previously_fetched_languages(
    session_factory,
):
    repos = [make_repo(i) for i in range(3)]
    handler = make_github_handler(repos=repos, languages={"Rust": 4242})
    await IngestionService(
        _github(handler), session_factory, language_repos_limit=3
    ).run("octocat")

    # Now only the most recently pushed repo is enriched.
    await IngestionService(
        _github(handler), session_factory, language_repos_limit=1
    ).run("octocat")

    async with session_factory() as session:
        languages = list(await session.scalars(select(Repository.languages)))
    assert languages == [{"Rust": 4242}] * 3


async def test_reported_empty_languages_replace_stored_ones(session_factory):
    repos = [make_repo(0)]
    await IngestionService(
        _github(make_github_handler(repos=repos, languages={"Go": 1})),
        session_factory,
    ).run("octocat")
    await IngestionService(
        _github(make_github_handler(repos=repos, languages={})),
        session_factory,
    ).run("octocat")

    async with session_factory() as session:
        languages = await session.scalar(select(Repository.languages))
    assert languages == {}


async def _wait_for_status(worker, job_id: str, status: str, timeout=15.0) -> SyncJob:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        job = await worker.get_job(job_id)
        if job is not None and job.status == status:
            return job
        await _REAL_SLEEP(0.05)
    raise AssertionError(f"job {job_id} never reached {status}")


async def test_worker_marks_partial_failure_failed_then_next_job_recovers(
    session_factory,
):
    healthy = make_github_handler()
    outage = {"on": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if outage["on"] and request.url.path == "/users/octocat/events":
            return httpx.Response(503, text="unavailable")
        return healthy(request)

    worker = IngestionJobWorker(
        session_factory,
        _github(handler, _settings(github_retries=0)),
        concurrency=1,
    )
    await worker.start()
    try:
        failed_id = await worker.create_and_enqueue("octocat")
        failed = await _wait_for_status(worker, failed_id, "failed")
        assert "503" in (failed.error_message or "")
        assert failed.finished_at is not None
        assert await _count(session_factory, Repository) == 0

        outage["on"] = False
        ok_id = await worker.create_and_enqueue("octocat")
        ok = await _wait_for_status(worker, ok_id, "succeeded")
        assert (ok.repositories_synced, ok.events_persisted) == (3, 4)
    finally:
        await worker.stop()

    assert await _count(session_factory, GithubEvent) == 4


async def test_worker_reports_rate_limit_as_failed_job(session_factory):
    handler = _failing_paths_handler(
        make_github_handler(), {"/users/octocat/repos"}, status=429
    )
    worker = IngestionJobWorker(
        session_factory, _github(handler, _settings(github_retries=0)), concurrency=1
    )
    await worker.start()
    try:
        job_id = await worker.create_and_enqueue("octocat")
        job = await _wait_for_status(worker, job_id, "failed")
    finally:
        await worker.stop()

    assert "/users/octocat/repos" in (job.error_message or "")
    assert await _count(session_factory, Developer) == 0


# --- Per-owner isolation ----------------------------------------------------


def _token_aware_handler(owner_token: str):
    """GitHub that shows a private repo and its events only to the owner."""
    public_repos = [make_repo(i) for i in range(2)]
    private_repo = make_repo(7, private=True)
    public_events = [make_event(i) for i in range(2)]
    private_event = {
        **make_event(3),
        "id": "49999999",
        "repo": {"id": 107, "name": private_repo["full_name"]},
    }
    public = make_github_handler(repos=public_repos, events=public_events)
    owner = make_github_handler(
        repos=[*public_repos, private_repo],
        events=[private_event, *public_events],
    )
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        seen.append(auth)
        if auth == f"Bearer {owner_token}":
            return owner(request)
        return public(request)

    handler.seen = seen
    return handler


async def test_two_owners_syncing_same_developer_stay_isolated(session_factory):
    async with session_factory() as session:
        async with session.begin():
            octocat = Developer(username="octocat", github_id=1, github_token="tok-a")
            bob = Developer(username="bob", github_id=2)
            session.add_all([octocat, bob])
        octocat_id, bob_id = octocat.id, bob.id

    handler = _token_aware_handler("tok-a")
    worker = IngestionJobWorker(session_factory, _github(handler), concurrency=1)
    await worker.start()
    try:
        own_job = await worker.create_and_enqueue(
            "octocat", use_token=True, owner_id=octocat_id
        )
        await _wait_for_status(worker, own_job, "succeeded")
        own_requests = len(handler.seen)

        async with session_factory() as session:
            owner_rows_before = sorted(
                (r.id, r.full_name, r.stargazers_count)
                for r in await session.scalars(
                    select(Repository).where(Repository.owner_id == octocat_id)
                )
            )

        for _ in range(2):  # bob syncs twice: idempotent in his partition too
            bob_job = await worker.create_and_enqueue(
                "octocat", use_token=False, owner_id=bob_id
            )
            bob_result = await _wait_for_status(worker, bob_job, "succeeded")
    finally:
        await worker.stop()

    # The owner's token was used for the owner's job only.
    assert set(handler.seen[:own_requests]) == {"Bearer tok-a"}
    assert set(handler.seen[own_requests:]) == {None}

    # Each owner has a separate copy, scoped by owner_id.
    repo_counts = {
        owner: await _count(session_factory, Repository, Repository.owner_id == owner)
        for owner in (octocat_id, bob_id)
    }
    event_counts = {
        owner: await _count(
            session_factory, GithubEvent, GithubEvent.owner_id == owner
        )
        for owner in (octocat_id, bob_id)
    }
    assert repo_counts == {octocat_id: 3, bob_id: 2}
    assert event_counts == {octocat_id: 3, bob_id: 2}
    assert (bob_result.events_persisted, bob_result.events_duplicates) == (0, 2)

    # Bob's partition holds no private data.
    assert await _count(
        session_factory,
        Repository,
        Repository.owner_id == bob_id,
        Repository.is_private.is_(True),
    ) == 0
    assert await _count(
        session_factory,
        GithubEvent,
        GithubEvent.owner_id == bob_id,
        GithubEvent.github_event_id == "49999999",
    ) == 0

    # Bob's syncs did not touch the owner's rows.
    async with session_factory() as session:
        owner_rows_after = sorted(
            (r.id, r.full_name, r.stargazers_count)
            for r in await session.scalars(
                select(Repository).where(Repository.owner_id == octocat_id)
            )
        )
        fetched = list(
            await session.scalars(
                select(FetchedDeveloper.owner_id).where(
                    FetchedDeveloper.developer_id == octocat_id
                )
            )
        )
        bob_dev = await session.get(Developer, bob_id)
        owner_dev = await session.get(Developer, octocat_id)
        bob_view = await profiles.get_developer_profile(
            session, "octocat", viewer=bob_dev
        )
        owner_view = await profiles.get_my_profile(session, owner_dev)
    assert owner_rows_after == owner_rows_before
    assert sorted(fetched) == sorted([octocat_id, bob_id])
    assert bob_view["summary"]["total_repositories"] == 2
    assert owner_view["summary"]["total_repositories"] == 3


async def test_owner_cannot_see_another_owners_fetch_without_own_sync(
    session_factory,
):
    async with session_factory() as session:
        async with session.begin():
            alice = Developer(username="alice", github_id=10)
            carol = Developer(username="carol", github_id=11)
            session.add_all([alice, carol])
        alice_id, carol_id = alice.id, carol.id

    service = IngestionService(_github(make_github_handler()), session_factory)
    await service.run("octocat", owner_id=alice_id)

    from app.errors import DeveloperNotFoundError

    async with session_factory() as session:
        carol_dev = await session.get(Developer, carol_id)
        with pytest.raises(DeveloperNotFoundError):
            await profiles.get_developer_profile(session, "octocat", viewer=carol_dev)
    carol_rows = await _count(
        session_factory, Repository, Repository.owner_id == carol_id
    )
    assert carol_rows == 0


# --- Identity changes on GitHub ---------------------------------------------


async def test_renamed_github_account_keeps_its_developer_row(session_factory):
    await IngestionService(_github(make_github_handler()), session_factory).run(
        "octocat"
    )
    async with session_factory() as session:
        original_id = await session.scalar(select(Developer.id))

    renamed = make_github_handler(
        username="octo-renamed",
        user={**make_user("octo-renamed"), "id": 1},
        repos=[make_repo(i, "octo-renamed") for i in range(3)],
        events=[make_event(i, "octo-renamed") for i in range(4)],
    )
    result = await IngestionService(_github(renamed), session_factory).run(
        "octo-renamed"
    )

    assert result.developer_id == original_id
    assert await _count(session_factory, Developer) == 1
    assert await _count(session_factory, Repository) == 3
    async with session_factory() as session:
        username = await session.scalar(select(Developer.username))
        names = set(await session.scalars(select(Repository.full_name)))
    assert username == "octo-renamed"
    assert names == {f"octo-renamed/repo-{i}" for i in range(3)}


async def test_reused_username_is_not_merged_into_previous_account(session_factory):
    await IngestionService(_github(make_github_handler()), session_factory).run(
        "octocat"
    )
    async with session_factory() as session:
        before = await session.scalar(select(Developer))
        before_id, before_name = before.id, before.name

    other_person = make_github_handler(
        user={**make_user(), "id": 999, "name": "Someone Else"},
        repos=[make_repo(5)],
        events=[],
    )
    result = await IngestionService(_github(other_person), session_factory).run(
        "octocat"
    )

    assert result.developer_id != before_id
    async with session_factory() as session:
        old = await session.get(Developer, before_id)
        new = await session.get(Developer, result.developer_id)
        old_repos = await _count(
            session_factory, Repository, Repository.developer_id == before_id
        )
        new_repos = await _count(
            session_factory, Repository, Repository.developer_id == new.id
        )
    # The previous account keeps its row and data under a parked username.
    assert (old.github_id, old.name) == (1, before_name)
    assert old.username == f"~former-{before_id}"
    assert old_repos == 3
    # The new holder of the name gets a separate, fresh row.
    assert (new.username, new.github_id, new.name) == ("octocat", 999, "Someone Else")
    assert new_repos == 1


async def test_repository_deleted_and_recreated_with_same_name(session_factory):
    repos = [make_repo(i) for i in range(2)]
    await IngestionService(
        _github(make_github_handler(repos=repos)), session_factory
    ).run("octocat")

    recreated = [{**repos[0], "id": 555}, repos[1]]
    await IngestionService(
        _github(make_github_handler(repos=recreated)), session_factory
    ).run("octocat")

    # Identity is the GitHub id: the deleted repository's row is kept, marked
    # superseded, under its last-known name. Two rows therefore share
    # "octocat/repo-0", so key by github_id (unique per owner); keying by name
    # would keep whichever row an unordered SELECT happened to return last.
    async with session_factory() as session:
        rows = {
            r.github_id: (r.full_name, r.name_superseded_at is not None)
            for r in await session.scalars(select(Repository))
        }
    assert rows == {
        100: ("octocat/repo-0", True),
        555: ("octocat/repo-0", False),
        101: ("octocat/repo-1", False),
    }
    # Activity history is kept.
    assert await _count(session_factory, GithubEvent) == 4


async def test_repository_renamed_and_old_name_reused(session_factory):
    repos = [make_repo(i) for i in range(2)]
    await IngestionService(
        _github(make_github_handler(repos=repos)), session_factory
    ).run("octocat")

    # repo-0 (id 100) was renamed to repo-0-old; a new repo took "repo-0".
    # The new repo comes first in the batch, before the rename is applied.
    swapped = [
        {**repos[0], "id": 50, "name": "repo-0"},
        {**repos[0], "name": "repo-0-old", "full_name": "octocat/repo-0-old"},
        repos[1],
    ]
    await IngestionService(
        _github(make_github_handler(repos=swapped)), session_factory
    ).run("octocat")

    async with session_factory() as session:
        rows = {
            r.github_id: r.full_name for r in await session.scalars(select(Repository))
        }
    assert rows == {
        50: "octocat/repo-0",
        100: "octocat/repo-0-old",
        101: "octocat/repo-1",
    }
