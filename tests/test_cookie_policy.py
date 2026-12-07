"""Cookie policy: one set of attributes for the session and OAuth state cookies.

``SESSION_COOKIE_SECURE`` decides the ``Secure`` flag of both cookies (true in
production, false by default for plain-HTTP local development). Both are
always ``HttpOnly``, ``SameSite=Lax`` and ``Path=/``, and the cookies that
clear them carry the same attributes. OAuth state validation is unchanged.
"""

from __future__ import annotations

import logging

import httpx
import pytest
from app.config import Settings
from app.main import create_app
from app.models import Developer
from app.services import sessions
from sqlalchemy import select
from tests.conftest import async_test_client
from tests.test_oauth import _oauth_handler

STATE_COOKIE = "trace_oauth_state"


def _settings(*, secure: bool) -> Settings:
    return Settings(
        _env_file=None,
        github_oauth_client_id="client-1",
        github_oauth_client_secret="secret-1",
        session_cookie_secure=secure,
        serve_spa=False,
    )


def _app(session_factory, github_client, *, secure: bool):
    app = create_app(
        settings=_settings(secure=secure),
        session_factory=session_factory,
        github_client=github_client,
    )
    app.state.oauth_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_oauth_handler())
    )
    return app


def _cookie(response: httpx.Response, name: str) -> dict[str, str]:
    """Attributes of the one Set-Cookie header for ``name`` (lowercase keys)."""
    headers = [
        h for h in response.headers.get_list("set-cookie") if h.startswith(f"{name}=")
    ]
    assert len(headers) == 1, response.headers.get_list("set-cookie")
    value, *attributes = (part.strip() for part in headers[0].split(";"))
    parsed = {"value": value.partition("=")[2]}
    for attribute in attributes:
        key, _, val = attribute.partition("=")
        parsed[key.lower()] = val
    return parsed


def _assert_policy(cookie: dict[str, str], *, secure: bool) -> None:
    assert "httponly" in cookie
    assert cookie["samesite"].lower() == "lax"
    assert cookie["path"] == "/"
    assert ("secure" in cookie) is secure


async def _callback(app, state_cookie: str, state: str) -> httpx.Response:
    async with async_test_client(app) as client:
        # Sent as a raw header: httpx's cookie jar would hold back a cookie
        # that a previous response marked Secure on this http:// test URL.
        return await client.get(
            "/auth/github/callback",
            params={"code": "abc", "state": state},
            headers={"Cookie": f"{STATE_COOKIE}={state_cookie}"},
        )


@pytest.mark.parametrize("secure", [True, False])
async def test_oauth_state_cookie_follows_the_policy(
    session_factory, mock_github_client, secure
):
    app = _app(session_factory, mock_github_client, secure=secure)
    async with async_test_client(app) as client:
        response = await client.get("/auth/github", follow_redirects=False)
    assert response.status_code == 302
    cookie = _cookie(response, STATE_COOKIE)
    assert len(cookie["value"]) >= 32
    _assert_policy(cookie, secure=secure)


@pytest.mark.parametrize("secure", [True, False])
async def test_session_cookie_and_state_removal_follow_the_policy(
    session_factory, mock_github_client, secure
):
    app = _app(session_factory, mock_github_client, secure=secure)
    response = await _callback(app, "s1", "s1")
    assert response.status_code == 200, response.text

    session_cookie = _cookie(response, sessions.SESSION_COOKIE)
    _assert_policy(session_cookie, secure=secure)
    assert int(session_cookie["max-age"]) == 30 * 24 * 3600
    assert session_cookie["value"]

    cleared = _cookie(response, STATE_COOKIE)
    _assert_policy(cleared, secure=secure)
    assert cleared["max-age"] == "0"


@pytest.mark.parametrize("secure", [True, False])
async def test_logout_clears_the_session_cookie_with_the_policy(app, secure):
    app.state.settings = _settings(secure=secure)
    async with async_test_client(app) as client:
        response = await client.post("/auth/logout")
    assert response.status_code == 200
    cleared = _cookie(response, sessions.SESSION_COOKIE)
    _assert_policy(cleared, secure=secure)
    assert cleared["max-age"] == "0"


@pytest.mark.parametrize(
    ("state_cookie", "state"),
    [("s1", "wrong"), ("s1", ""), ("", "s1")],
    ids=["mismatch", "empty-state", "no-cookie"],
)
async def test_secure_cookies_do_not_weaken_state_validation(
    session_factory, mock_github_client, state_cookie, state
):
    app = _app(session_factory, mock_github_client, secure=True)
    response = await _callback(app, state_cookie, state)
    assert response.status_code == 400
    assert sessions.SESSION_COOKIE not in response.headers.get("set-cookie", "")
    # The code was never exchanged: no developer was connected.
    async with session_factory() as session:
        connected = await session.scalar(
            select(Developer).where(Developer.username == "oauthuser")
        )
    assert connected is None


def test_local_development_default_is_not_secure(monkeypatch):
    monkeypatch.delenv("SESSION_COOKIE_SECURE", raising=False)
    assert Settings(_env_file=None).session_cookie_secure is False


def test_production_value_enables_secure(monkeypatch):
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    assert Settings(_env_file=None).session_cookie_secure is True


@pytest.mark.parametrize(
    ("render", "secure", "warns"),
    [("true", False, True), ("true", True, False), (None, False, False)],
)
def test_startup_warns_on_render_without_secure_cookies(
    session_factory, monkeypatch, caplog, render, secure, warns
):
    if render is None:
        monkeypatch.delenv("RENDER", raising=False)
    else:
        monkeypatch.setenv("RENDER", render)
    with caplog.at_level(logging.WARNING, logger="trace.startup"):
        create_app(settings=_settings(secure=secure), session_factory=session_factory)
    warned = any("SESSION_COOKIE_SECURE" in r.getMessage() for r in caplog.records)
    assert warned is warns
