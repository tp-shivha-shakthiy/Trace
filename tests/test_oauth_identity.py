"""OAuth sign-in identity: the GitHub account id, not the username, is the key.

Covers account renames, username reuse by a different account, users who
are already signed in when that happens, and conflicting rows (one holding
the username, another holding the account id).
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from app.config import Settings
from app.errors import OAuthExchangeFailedError
from app.github import GitHubClient
from app.main import create_app
from app.models import AuthSession, Developer, GithubEvent, Repository
from app.services import oauth, sessions
from sqlalchemy import func, select
from tests.conftest import async_test_client, make_github_handler

OAUTH_SETTINGS = Settings(
    github_oauth_client_id="client-1",
    github_oauth_client_secret="secret-1",
    serve_spa=False,
)


def _github_user(github_id: int, login: str, **extra) -> dict:
    return {"id": github_id, "login": login, "name": login.title(), **extra}


async def _connect(session_factory, github_user: dict, token: str) -> int:
    async with session_factory() as session:
        async with session.begin():
            developer = await oauth.connect_developer(session, github_user, token)
        return developer.id


async def _developer(session_factory, developer_id: int) -> Developer:
    async with session_factory() as session:
        developer = await session.get(Developer, developer_id)
        assert developer is not None
        return developer


async def _seed_private_data(session_factory, developer_id: int) -> None:
    """Private repo + event in the developer's own partition."""
    async with session_factory() as session:
        async with session.begin():
            repo = Repository(
                developer_id=developer_id,
                owner_id=developer_id,
                github_id=900 + developer_id,
                name="secret",
                full_name=f"dev{developer_id}/secret",
                is_private=True,
                languages={"Python": 10},
                topics=[],
                domains=[],
            )
            session.add(repo)
            await session.flush()
            session.add(
                GithubEvent(
                    developer_id=developer_id,
                    owner_id=developer_id,
                    repository_id=repo.id,
                    provider="github",
                    event_type="commit",
                    github_event_id=f"secret-{developer_id}",
                    occurred_at=datetime.now(UTC),
                    payload={},
                    is_private=True,
                )
            )


# --- connect_developer --------------------------------------------------------


async def test_rename_keeps_the_developer_row_and_refreshes_token(session_factory):
    original = await _connect(session_factory, _github_user(77, "oldname"), "tok-1")

    renamed = await _connect(session_factory, _github_user(77, "newname"), "tok-2")

    assert renamed == original
    developer = await _developer(session_factory, original)
    assert (developer.username, developer.github_token) == ("newname", "tok-2")
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Developer)) == 1


async def test_reused_username_gets_a_new_row_and_old_row_is_parked(session_factory):
    old_id = await _connect(session_factory, _github_user(77, "shared"), "tok-old")
    await _seed_private_data(session_factory, old_id)

    new_id = await _connect(session_factory, _github_user(88, "shared"), "tok-new")

    assert new_id != old_id
    old = await _developer(session_factory, old_id)
    new = await _developer(session_factory, new_id)
    # The old account keeps its token and data, under a placeholder name.
    assert (old.github_id, old.github_token) == (77, "tok-old")
    assert old.username == f"~former-{old_id}"
    # The new account owns the username and only its own token.
    assert (new.username, new.github_id, new.github_token) == (
        "shared",
        88,
        "tok-new",
    )
    async with session_factory() as session:
        new_repos = await session.scalar(
            select(func.count())
            .select_from(Repository)
            .where(Repository.developer_id == new_id)
        )
    assert new_repos == 0


async def test_previous_account_regains_its_name_on_next_sign_in(session_factory):
    old_id = await _connect(session_factory, _github_user(77, "shared"), "tok-old")
    await _connect(session_factory, _github_user(88, "shared"), "tok-new")

    # Account 77 now uses a new login on GitHub and signs in again.
    again = await _connect(session_factory, _github_user(77, "moved"), "tok-old-2")

    assert again == old_id
    developer = await _developer(session_factory, old_id)
    assert (developer.username, developer.github_token) == ("moved", "tok-old-2")


async def test_conflicting_rows_resolve_to_the_account_id(session_factory):
    """Account 77's row is under 'alpha'; account 88's row holds 'beta'.

    77 renames to 'beta' (88 renamed away earlier but has not signed in since).
    77 must keep its own row and take the name; 88's row is parked.
    """
    seventy_seven = await _connect(session_factory, _github_user(77, "alpha"), "t77")
    eighty_eight = await _connect(session_factory, _github_user(88, "beta"), "t88")

    result = await _connect(session_factory, _github_user(77, "beta"), "t77-new")

    assert result == seventy_seven
    assert (await _developer(session_factory, seventy_seven)).username == "beta"
    parked = await _developer(session_factory, eighty_eight)
    assert (parked.username, parked.github_token) == (
        f"~former-{eighty_eight}",
        "t88",
    )


async def test_legacy_row_without_account_id_is_not_adopted(session_factory):
    async with session_factory() as session:
        async with session.begin():
            legacy = Developer(username="legacy", github_id=None)
            session.add(legacy)
        legacy_id = legacy.id

    new_id = await _connect(session_factory, _github_user(55, "legacy"), "tok")

    assert new_id != legacy_id
    assert (await _developer(session_factory, legacy_id)).username == (
        f"~former-{legacy_id}"
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"login": "noid"},
        {"id": None, "login": "noid"},
        {"id": "77", "login": "noid"},
        {"id": 0, "login": "noid"},
        {"id": 77},
    ],
)
async def test_profile_without_account_id_or_login_is_rejected(
    session_factory, payload
):
    with pytest.raises(OAuthExchangeFailedError):
        await _connect(session_factory, payload, "tok")
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Developer)) == 0


async def test_parking_rolls_back_with_the_sign_in_transaction(session_factory):
    old_id = await _connect(session_factory, _github_user(77, "shared"), "tok-old")

    class Boom(Exception):
        pass

    with pytest.raises(Boom):
        async with session_factory() as session:
            async with session.begin():
                await oauth.connect_developer(
                    session, _github_user(88, "shared"), "tok-new"
                )
                raise Boom  # e.g. session creation failed

    old = await _developer(session_factory, old_id)
    assert (old.username, old.github_token) == ("shared", "tok-old")
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Developer)) == 1


# --- Through the callback, with sessions ---------------------------------------


def _oauth_handler(github_user: dict, token: str):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": token})
        if request.url.path == "/user":
            return httpx.Response(200, json=github_user)
        return httpx.Response(404, json={"message": "Not Found"})

    return handler


def _app(session_factory, github_user: dict, token: str):
    app = create_app(
        settings=OAUTH_SETTINGS,
        session_factory=session_factory,
        github_client=GitHubClient(
            Settings(),
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(make_github_handler()),
                base_url="https://api.github.com",
            ),
        ),
    )
    app.state.oauth_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_oauth_handler(github_user, token))
    )
    return app


async def _sign_in(session_factory, github_user: dict, token: str) -> str:
    app = _app(session_factory, github_user, token)
    async with async_test_client(app) as client:
        response = await client.get(
            "/auth/github/callback",
            params={"code": "c", "state": "s"},
            cookies={"trace_oauth_state": "s"},
        )
    assert response.status_code == 200, response.text
    cookie = response.cookies.get(sessions.SESSION_COOKIE)
    assert cookie
    return cookie


async def _me_profile(session_factory, cookie: str) -> dict:
    app = _app(session_factory, {}, "unused")
    async with async_test_client(app) as client:
        response = await client.get(
            "/api/v1/me/profile", cookies={sessions.SESSION_COOKIE: cookie}
        )
    assert response.status_code == 200, response.text
    return response.json()


async def test_reused_username_sign_in_never_sees_previous_owners_data(
    session_factory,
):
    old_cookie = await _sign_in(session_factory, _github_user(77, "shared"), "t-old")
    async with session_factory() as session:
        old_id = await session.scalar(
            select(Developer.id).where(Developer.github_id == 77)
        )
    await _seed_private_data(session_factory, old_id)
    assert (await _me_profile(session_factory, old_cookie))["summary"][
        "total_repositories"
    ] == 1

    new_cookie = await _sign_in(session_factory, _github_user(88, "shared"), "t-new")

    new_profile = await _me_profile(session_factory, new_cookie)
    assert new_profile["username"] == "shared"
    assert new_profile["summary"]["total_repositories"] == 0
    assert new_profile["recent_activity"] == []

    # The previous owner is still signed in to their own row and data.
    old_profile = await _me_profile(session_factory, old_cookie)
    assert old_profile["username"] == f"~former-{old_id}"
    assert old_profile["summary"]["total_repositories"] == 1

    async with session_factory() as session:
        owners = {
            row.developer_id
            for row in await session.execute(select(AuthSession.developer_id))
        }
    assert old_id in owners and len(owners) == 2


async def test_signed_in_user_who_renames_keeps_session_and_data(session_factory):
    first_cookie = await _sign_in(session_factory, _github_user(77, "before"), "t1")
    async with session_factory() as session:
        developer_id = await session.scalar(select(Developer.id))
    await _seed_private_data(session_factory, developer_id)

    second_cookie = await _sign_in(session_factory, _github_user(77, "after"), "t2")

    for cookie in (first_cookie, second_cookie):
        profile = await _me_profile(session_factory, cookie)
        assert profile["username"] == "after"
        assert profile["summary"]["total_repositories"] == 1
