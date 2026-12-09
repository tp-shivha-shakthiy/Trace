"""Async GitHub REST API client with pagination and error mapping.

The client talks to ``{GITHUB_API_URL}`` (default ``https://api.github.com``)
and is used by the ingestion pipeline. Authentication is optional; set
``GITHUB_TOKEN`` to raise the unauthenticated rate limit (60 req/hr) to 5000.

Tests inject an ``httpx.AsyncClient`` backed by ``httpx.MockTransport`` so
the API integration behaviour is exercised without live network calls.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.config import Settings
from app.errors import GitHubApiError, GitHubNotFoundError, GitHubRateLimitError


class PagedList(list):
    """Items from a paginated endpoint.

    ``truncated`` is True when the page limit stopped the walk while the last
    page was full, i.e. GitHub may have more items than were read.
    """

    truncated: bool = False


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.reason_phrase
    if isinstance(body, dict) and isinstance(body.get("message"), str):
        return body["message"]
    return response.reason_phrase


def _is_rate_limited(response: httpx.Response) -> bool:
    """True when a 403 is GitHub's primary or secondary rate limit.

    GitHub also answers 403 for plain permission failures; those must not be
    reported (or retried) as rate limits.
    """
    if response.headers.get("Retry-After") is not None:
        return True
    if response.headers.get("X-RateLimit-Remaining") == "0":
        return True
    return "rate limit" in _error_message(response).lower()


def _retry_after_seconds(value: str | None) -> float | None:
    """Parse a Retry-After header given in seconds; None if absent/invalid."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    if seconds != seconds or seconds < 0:  # NaN or negative
        return None
    return seconds


class GitHubClient:
    """Thin async wrapper around the GitHub REST API."""

    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "trace/0.3",
        }
        if settings.github_token:
            headers["Authorization"] = f"Bearer {settings.github_token}"
        self._client = client or httpx.AsyncClient(
            base_url=settings.github_api_url.rstrip("/"),
            headers=headers,
            timeout=settings.github_timeout_seconds,
        )
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Perform a request, mapping HTTP errors to typed exceptions.

        ``token`` overrides authentication for a single request (used when a
        developer connects via OAuth); it never mutates client-wide headers.
        """
        if token:
            kwargs.setdefault("headers", {})["Authorization"] = f"Bearer {token}"
        attempts = 0
        while True:
            attempts += 1
            try:
                response = await self._client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                if attempts > self._settings.github_retries:
                    raise GitHubApiError(f"network error for {path}: {exc}") from exc
                await asyncio.sleep(0.5 * attempts)
                continue

            status = response.status_code
            if status == 404:
                raise GitHubNotFoundError(path)
            if status == 429 or (status == 403 and _is_rate_limited(response)):
                retry_after = response.headers.get("Retry-After")
                wait = _retry_after_seconds(retry_after)
                # Honour Retry-After only when it is short enough to wait in
                # the worker; a long or missing one (primary limit exhausted
                # until X-RateLimit-Reset) fails the sync instead of blocking.
                if (
                    wait is not None
                    and wait <= self._settings.github_max_retry_wait_seconds
                    and attempts <= self._settings.github_retries
                ):
                    await asyncio.sleep(wait)
                    continue
                remaining = response.headers.get("X-RateLimit-Remaining")
                reset = response.headers.get("X-RateLimit-Reset")
                raise GitHubRateLimitError(
                    f"{path} (retry-after={retry_after}, remaining={remaining}, "
                    f"reset={reset})"
                )
            if status >= 500:
                if attempts > self._settings.github_retries:
                    raise GitHubApiError(f"{path} returned {status}")
                await asyncio.sleep(0.5 * attempts)
                continue
            if status >= 400:
                # 401 bad credentials, 403 forbidden (not a rate limit), 422, ...
                # are not transient: fail with a typed error, never retry.
                raise GitHubApiError(
                    f"{path} returned {status}: {_error_message(response)}"
                )
            try:
                return response.json()
            except ValueError as exc:
                raise GitHubApiError(f"{path} returned invalid JSON") from exc

    async def send(
        self,
        path: str,
        *,
        token: str,
        params: dict[str, Any] | None = None,
        accept: str | None = None,
    ) -> httpx.Response:
        """One GET with the given token; the raw response, status untouched.

        Used by deep (M1.5) ingestion, which reads the rate-limit headers of
        every response and decides itself how to treat limits and errors.
        Network errors are raised as ``httpx.HTTPError`` (no retry here: the
        caller's rate controller paces every attempt).
        """
        headers = {"Authorization": f"Bearer {token}"}
        if accept:
            headers["Accept"] = accept
        return await self._client.request("GET", path, params=params, headers=headers)

    async def _paginated(
        self,
        path: str,
        params: dict[str, Any],
        max_pages: int,
        token: str | None = None,
    ) -> PagedList:
        items = PagedList()
        seen_ids: set[Any] = set()
        for page in range(1, max_pages + 1):
            page_params = {**params, "page": page}
            result = await self._request(
                "GET", path, params=page_params, token=token
            )
            if not isinstance(result, list):
                raise GitHubApiError(f"{path} did not return a list")
            for item in result:
                # Offset pagination shifts when items are added while we page
                # (new events, new repos), so one item can appear on two
                # pages. Keep the first copy.
                item_id = item.get("id") if isinstance(item, dict) else None
                if item_id is not None:
                    if item_id in seen_ids:
                        continue
                    seen_ids.add(item_id)
                items.append(item)
            if len(result) < page_params["per_page"]:
                break
        else:
            # Every allowed page was full: GitHub may hold more items than
            # this sync read.
            items.truncated = max_pages > 0
        return items

    async def get_user(
        self, username: str, *, token: str | None = None
    ) -> dict[str, Any]:
        return await self._request("GET", f"/users/{username}", token=token)

    async def get_authenticated_user(self, *, token: str) -> dict[str, Any]:
        """``GET /user``: the account the token belongs to."""
        return await self._request("GET", "/user", token=token)

    async def get_authenticated_user_repos(self, *, token: str) -> PagedList:
        """Repositories the token's account owns, public and private.

        ``GET /users/{username}/repos`` lists public repositories only, so a
        sync running with the owner's token reads ``GET /user/repos``.
        ``affiliation=owner`` keeps collaborator and organization repositories
        out, matching the public endpoint's default ``type=owner``.
        ``visibility=all`` returns private repositories only when the token
        carries a scope that grants them (``repo`` for OAuth apps). ``type``
        is not sent: GitHub rejects it together with these parameters (422).
        """
        return await self._paginated(
            "/user/repos",
            params={
                "per_page": self._settings.ingestion_repos_per_page,
                "affiliation": "owner",
                "visibility": "all",
            },
            max_pages=self._settings.ingestion_repos_max_pages,
            token=token,
        )

    async def get_user_repos(
        self, username: str, *, token: str | None = None
    ) -> PagedList:
        return await self._paginated(
            f"/users/{username}/repos",
            params={"per_page": self._settings.ingestion_repos_per_page},
            max_pages=self._settings.ingestion_repos_max_pages,
            token=token,
        )

    async def get_repo_languages(
        self, full_name: str, *, token: str | None = None
    ) -> dict[str, Any]:
        return await self._request(
            "GET", f"/repos/{full_name}/languages", token=token
        )

    async def get_user_events(
        self, username: str, *, token: str | None = None
    ) -> PagedList:
        return await self._paginated(
            f"/users/{username}/events",
            params={"per_page": self._settings.ingestion_events_per_page},
            max_pages=self._settings.ingestion_events_max_pages,
            token=token,
        )