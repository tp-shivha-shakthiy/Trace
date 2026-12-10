"""Deep GitHub requests: every one paced by the token's RateBudget.

Responses are classified into typed outcomes the ingestion records exactly:

* 2xx                         -> the parsed body
* 403/429 rate limit          -> ``RatePause`` (no further request is sent)
* 404 / 409 / 422 / 403       -> ``DeepUnavailable`` with a stable reason
* 5xx / network, after retries -> ``DeepUnavailable("server_error")``
* 401                         -> ``GitHubApiError`` (the token is unusable:
                                  the whole job fails, nothing is recorded as
                                  "unavailable from GitHub")

Pagination follows GitHub's ``Link`` header (``rel="next"``).
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from app.errors import GitHubApiError
from app.github import GitHubClient, _error_message, _is_rate_limited
from app.services.deep.rate_budget import RateBudget

PER_PAGE = 100
SHA_MEDIA_TYPE = "application/vnd.github.sha"

_NEXT_LINK = re.compile(r'<[^>]+>\s*;\s*rel="next"')

REASON_NOT_FOUND = "not_found"
REASON_CONFLICT = "conflict"
REASON_TOO_LARGE = "too_large"
REASON_FORBIDDEN = "forbidden"
REASON_SERVER_ERROR = "server_error"


class DeepUnavailable(Exception):  # noqa: N818 - an outcome, recorded as data
    """GitHub could not provide what was requested (recorded, not retried now)."""

    def __init__(self, reason: str, status: int | None, path: str) -> None:
        super().__init__(f"{path}: {reason} ({status})")
        self.reason = reason
        self.status = status
        self.path = path


@dataclass(frozen=True)
class Page:
    items: list[dict[str, Any]]
    has_next: bool


def _has_next(response: httpx.Response) -> bool:
    return bool(_NEXT_LINK.search(response.headers.get("link", "")))


class DeepGitHub:
    """GitHub API access for one deep job, with one token and its budget."""

    def __init__(
        self,
        github: GitHubClient,
        token: str,
        budget: RateBudget,
        *,
        retries: int = 2,
        time_left: Callable[[], float] | None = None,
    ) -> None:
        self._github = github
        self._token = token
        self.budget = budget
        self._retries = retries
        # Seconds left in the job's slice: a paced wait never runs past it.
        self._time_left = time_left
        self.requests_sent = 0

    async def prime(self) -> None:
        """Read the budget from ``GET /rate_limit`` (free on the core limit)."""
        try:
            response = await self._github.send("/rate_limit", token=self._token)
        except httpx.HTTPError:
            return
        if response.status_code == 401:
            raise GitHubApiError("/rate_limit returned 401: bad credentials")
        if response.status_code != 200:
            return
        if self.budget.observe(response.headers):
            return
        try:
            core = response.json()["resources"]["core"]
            self.budget.set_state(
                limit=int(core["limit"]),
                remaining=int(core["remaining"]),
                reset_at=float(core["reset"]),
            )
        except (ValueError, KeyError, TypeError):
            return

    async def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        accept: str | None = None,
    ) -> httpx.Response:
        attempt = 0
        while True:
            attempt += 1
            await self.budget.acquire(
                max_wait=self._time_left() if self._time_left else None
            )
            self.requests_sent += 1
            try:
                response = await self._github.send(
                    path, token=self._token, params=params, accept=accept
                )
            except httpx.HTTPError as exc:
                if attempt > self._retries:
                    raise DeepUnavailable(REASON_SERVER_ERROR, None, path) from exc
                continue
            status = response.status_code
            if status == 429 or (status == 403 and _is_rate_limited(response)):
                raise self.budget.pause_for_limit(
                    status, response.headers, _error_message(response)
                )
            self.budget.observe(response.headers)
            if status >= 500:
                if attempt > self._retries:
                    raise DeepUnavailable(REASON_SERVER_ERROR, status, path)
                continue
            if status == 401:
                raise GitHubApiError(f"{path} returned 401: bad credentials")
            if status == 404:
                raise DeepUnavailable(REASON_NOT_FOUND, status, path)
            if status == 409:
                raise DeepUnavailable(REASON_CONFLICT, status, path)
            if status == 422:
                raise DeepUnavailable(REASON_TOO_LARGE, status, path)
            if status == 403:
                raise DeepUnavailable(REASON_FORBIDDEN, status, path)
            if status >= 400:
                raise GitHubApiError(f"{path} returned {status}")
            self.budget.note_success()
            return response

    async def _json(self, response: httpx.Response, path: str) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise DeepUnavailable(
                REASON_SERVER_ERROR, response.status_code, path
            ) from exc

    async def _page(self, path: str, params: dict[str, Any]) -> Page:
        response = await self._get(path, params)
        body = await self._json(response, path)
        if not isinstance(body, list):
            raise DeepUnavailable(REASON_SERVER_ERROR, response.status_code, path)
        return Page(items=body, has_next=_has_next(response))

    async def owned_repos_by_push(self, page: int) -> Page:
        """``GET /user/repos`` owned by the token's account, newest push first.

        Combining ``sort`` with ``affiliation``/``visibility`` is not
        documented as supported (architecture §2); callers fall back to
        ``public_repos_by_push`` when GitHub rejects it (422).
        """
        return await self._page(
            "/user/repos",
            {
                "affiliation": "owner",
                "visibility": "all",
                "sort": "pushed",
                "direction": "desc",
                "per_page": PER_PAGE,
                "page": page,
            },
        )

    async def public_repos_by_push(self, login: str, page: int) -> Page:
        return await self._page(
            f"/users/{login}/repos",
            {
                "type": "owner",
                "sort": "pushed",
                "direction": "desc",
                "per_page": PER_PAGE,
                "page": page,
            },
        )

    async def list_commits(
        self, full_name: str, *, author: str, since: str, until: str, page: int
    ) -> Page:
        """Default-branch commits by ``author`` committed in [since, until]."""
        return await self._page(
            f"/repos/{full_name}/commits",
            {
                "author": author,
                "since": since,
                "until": until,
                "per_page": PER_PAGE,
                "page": page,
            },
        )

    async def list_pulls(self, full_name: str, *, page: int) -> Page:
        """All pull requests (open and closed), most recently updated first."""
        return await self._page(
            f"/repos/{full_name}/pulls",
            {
                "state": "all",
                "sort": "updated",
                "direction": "desc",
                "per_page": PER_PAGE,
                "page": page,
            },
        )

    async def list_reviews(self, full_name: str, number: int, *, page: int) -> Page:
        """Reviews of one pull request, oldest first."""
        return await self._page(
            f"/repos/{full_name}/pulls/{number}/reviews",
            {"per_page": PER_PAGE, "page": page},
        )

    async def get_tree(
        self, full_name: str, sha: str
    ) -> tuple[list[dict[str, Any]], bool]:
        """The recursive tree at ``sha`` and GitHub's ``truncated`` flag."""
        path = f"/repos/{full_name}/git/trees/{sha}"
        response = await self._get(path, {"recursive": "1"})
        body = await self._json(response, path)
        if not isinstance(body, dict) or not isinstance(body.get("tree"), list):
            raise DeepUnavailable(REASON_SERVER_ERROR, response.status_code, path)
        return body["tree"], bool(body.get("truncated"))

    async def get_blob(self, full_name: str, sha: str) -> bytes:
        """A blob's bytes (GitHub sends them base64-encoded)."""
        path = f"/repos/{full_name}/git/blobs/{sha}"
        response = await self._get(path)
        body = await self._json(response, path)
        try:
            if body.get("encoding") != "base64":
                raise ValueError(body.get("encoding"))
            return base64.b64decode(body["content"])
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise DeepUnavailable(
                REASON_SERVER_ERROR, response.status_code, path
            ) from exc

    async def get_commit_page(
        self, full_name: str, sha: str, page: int
    ) -> tuple[dict[str, Any], bool]:
        """One page of a commit's detail and whether GitHub links a next one.

        GitHub lists at most 300 changed files per page and paginates the
        rest through ``Link``, up to 3,000 files; every page repeats the
        commit's other fields.
        """
        path = f"/repos/{full_name}/commits/{sha}"
        response = await self._get(path, {"page": page} if page > 1 else None)
        body = await self._json(response, path)
        if not isinstance(body, dict):
            raise DeepUnavailable(REASON_SERVER_ERROR, response.status_code, path)
        return body, _has_next(response)

    async def head_sha(self, full_name: str, ref: str) -> str:
        """The SHA ``ref`` points at, as plain text (one cheap request)."""
        path = f"/repos/{full_name}/commits/{ref}"
        response = await self._get(path, accept=SHA_MEDIA_TYPE)
        sha = response.text.strip()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise DeepUnavailable(REASON_SERVER_ERROR, response.status_code, path)
        return sha
