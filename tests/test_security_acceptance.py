"""M1 security acceptance: secrets stay out of logs and errors; listings and
profiles never cross owners.

Other guarantees are proven elsewhere and referenced here, not duplicated:
account-id identity and renames (test_oauth_identity.py), owner-id token
selection (test_repo_visibility_and_coverage.py), private data in profiles
(test_auth.py), runtime role privileges (test_runtime_role.py), migration
credentials kept off the runtime service (test_release.py).
"""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from app.config import Settings
from app.database import build_engine, build_session_factory
from app.github import GitHubClient
from app.main import create_app
from app.models import Developer, FetchedDeveloper, Repository, SyncJob
from app.services import sessions
from app.services.ingestion import IngestionService
from app.services.jobs import IngestionJobWorker
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from tests.conftest import (
    TEST_DATABASE_URL,
    async_test_client,
    make_github_handler,
    make_repo,
)

OAUTH_TOKEN = "gho_SECRETaccessTOKEN0123456789"
CLIENT_SECRET = "oauth-client-SECRET-abcdef"
PAT = "ghp_SECRETpersonalTOKEN987"


def _github(handler, **settings) -> GitHubClient:
    return GitHubClient(
        Settings(database_url=TEST_DATABASE_URL, github_retries=0, **settings),
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://api.github.com",
        ),
    )


def _assert_no_secrets(text: str, *secrets: str) -> None:
    for secret in secrets:
        assert secret not in text, f"secret leaked: {secret[:8]}..."


async def _wait(worker, job_id: str, status: str) -> SyncJob:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 15
    while loop.time() < deadline:
        job = await worker.get_job(job_id)
        if job is not None and job.status == status:
            return job
        await asyncio.sleep(0.05)
    raise AssertionError(f"job never reached {status}")


async def test_oauth_sign_in_and_token_syncs_never_log_secrets(
    session_factory, caplog
):
    caplog.set_level(logging.DEBUG)
    github_user = {"id": 1, "login": "octocat", "name": "Mona"}

    def oauth_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": OAUTH_TOKEN})
        return httpx.Response(200, json=github_user)

    settings = Settings(
        database_url=TEST_DATABASE_URL,
        github_oauth_client_id="client-1",
        github_oauth_client_secret=CLIENT_SECRET,
        serve_spa=False,
    )
    app = create_app(
        settings=settings,
        session_factory=session_factory,
        github_client=_github(make_github_handler()),
    )
    app.state.oauth_client = httpx.AsyncClient(
        transport=httpx.MockTransport(oauth_handler)
    )
    async with async_test_client(app) as client:
        response = await client.get(
            "/auth/github/callback",
            params={"code": "c", "state": "s"},
            cookies={"trace_oauth_state": "s"},
        )
    assert response.status_code == 200
    session_cookie = response.cookies[sessions.SESSION_COOKIE]

    async with session_factory() as session:
        owner_id = await session.scalar(select(Developer.id))

    # A successful token sync, then a token sync failing at GitHub (5xx and
    # a network error), all through the worker.
    failing = {"mode": "ok"}
    base = make_github_handler()

    def github(request: httpx.Request) -> httpx.Response:
        if failing["mode"] == "500" and request.url.path == "/users/octocat/events":
            return httpx.Response(500, text="boom")
        if failing["mode"] == "network" and request.url.path == "/users/octocat":
            raise httpx.ConnectError("connection refused", request=request)
        return base(request)

    worker = IngestionJobWorker(session_factory, _github(github), concurrency=1)
    await worker.start()
    try:
        ok = await worker.create_and_enqueue(
            "octocat", use_token=True, owner_id=owner_id
        )
        await _wait(worker, ok, "succeeded")
        failed_jobs = []
        for mode in ("500", "network"):
            failing["mode"] = mode
            job_id = await worker.create_and_enqueue(
                "octocat", use_token=True, owner_id=owner_id
            )
            failed_jobs.append(await _wait(worker, job_id, "failed"))
    finally:
        await worker.stop()

    _assert_no_secrets(caplog.text, OAUTH_TOKEN, CLIENT_SECRET, session_cookie)
    for job in failed_jobs:
        _assert_no_secrets(job.error_message or "", OAUTH_TOKEN, session_cookie)


async def test_server_token_never_logged_on_github_errors(caplog):
    caplog.set_level(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {PAT}"
        return httpx.Response(401, json={"message": "Bad credentials"})

    client = GitHubClient(
        Settings(database_url=TEST_DATABASE_URL, github_token=PAT),
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://api.github.com",
            headers={"Authorization": f"Bearer {PAT}"},
        ),
    )
    with pytest.raises(Exception) as raised:
        await client.get_user("octocat")

    _assert_no_secrets(caplog.text + str(raised.value), PAT)


async def test_database_errors_do_not_expose_bound_values():
    """A failed statement's message must not carry tokens or other values."""
    app_engine = build_engine(TEST_DATABASE_URL)
    plain_engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    try:
        messages = {}
        for name, engine in (("app", app_engine), ("plain", plain_engine)):
            factory = build_session_factory(engine)
            async with factory() as session:
                await session.execute(
                    Developer.__table__.delete().where(
                        Developer.username == "leak-probe"
                    )
                )
                await session.commit()
            with pytest.raises(IntegrityError) as raised:
                async with factory() as session:
                    async with session.begin():
                        for _ in range(2):  # violates uq_developers_username
                            session.add(
                                Developer(
                                    username="leak-probe", github_token=OAUTH_TOKEN
                                )
                            )
                            await session.flush()
            messages[name] = str(raised.value)
    finally:
        await app_engine.dispose()
        await plain_engine.dispose()

    assert OAUTH_TOKEN in messages["plain"]  # the leak the setting prevents
    _assert_no_secrets(messages["app"], OAUTH_TOKEN)
    assert "hidden" in messages["app"]


async def _seed_user(session_factory, username: str, github_id: int):
    async with session_factory() as session:
        async with session.begin():
            developer = Developer(username=username, github_id=github_id)
            session.add(developer)
            await session.flush()
            token = await sessions.create_session(session, developer)
        return developer.id, token


async def test_developer_list_is_scoped_to_the_viewer(session_factory, app):
    alice_id, alice_cookie = await _seed_user(session_factory, "alice", 10)
    bob_id, bob_cookie = await _seed_user(session_factory, "bob", 11)

    for owner_id, username, github_id, repo in (
        (alice_id, "target-a", 20, make_repo(0, "target-a")),
        (bob_id, "target-b", 21, make_repo(1, "target-b")),
    ):
        handler = make_github_handler(
            username=username,
            user={"id": github_id, "login": username},
            repos=[repo],
        )
        await IngestionService(_github(handler), session_factory).run(
            username, owner_id=owner_id
        )
        async with session_factory() as session:
            target_id = await session.scalar(
                select(Developer.id).where(Developer.username == username)
            )
            session.add(FetchedDeveloper(owner_id=owner_id, developer_id=target_id))
            await session.commit()

    async with async_test_client(app) as client:
        alice_list = await client.get(
            "/api/v1/developers", cookies={sessions.SESSION_COOKIE: alice_cookie}
        )
        bob_list = await client.get(
            "/api/v1/developers", cookies={sessions.SESSION_COOKIE: bob_cookie}
        )
        anonymous = await client.get("/api/v1/developers")
        alice_reads_b = await client.get(
            "/api/v1/developers/target-b",
            cookies={sessions.SESSION_COOKIE: alice_cookie},
        )

    assert {d["username"] for d in alice_list.json()} == {"target-a"}
    assert {d["username"] for d in bob_list.json()} == {"target-b"}
    assert anonymous.json() == []
    assert alice_reads_b.status_code == 404

    async with session_factory() as session:
        owners = {
            r.owner_id: r.full_name for r in await session.scalars(select(Repository))
        }
    assert owners == {alice_id: "target-a/repo-0", bob_id: "target-b/repo-1"}
