"""Refuse to release a commit that is no longer the head of ``main``.

GitHub Actions can run an older release after a newer one: runs reach the
release job in the order their tests finish, and anyone can press "Re-run" on
an old run. Deploying then would put older code into production. The release
workflow therefore checks, before migrating and again immediately before the
Render deploy is triggered (``scripts.render_deploy --require-head``), that the
commit being released is still the tip of the branch on GitHub::

    GITHUB_TOKEN=... GITHUB_REPOSITORY=owner/repo GITHUB_SHA=<sha> \\
        python -m scripts.release_guard [--branch main]

A stale release exits non-zero without touching the database or Render; the
newer run releases the newer commit. The token needs only ``contents: read``.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from collections.abc import Callable, Sequence

import httpx

from scripts._http import ReleaseError, json_object, request_with_retry

GITHUB_API = "https://api.github.com"
DEFAULT_BRANCH = "main"
LOOKUP_TIMEOUT_SECONDS = 120.0
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


class StaleReleaseError(ReleaseError):
    """The commit being released is no longer the head of the branch."""


def normalize_sha(value: str, *, what: str) -> str:
    sha = (value or "").strip().lower()
    if not FULL_SHA.match(sha):
        raise ReleaseError(f"{what} is not a full 40-character commit SHA: {value!r}")
    return sha


def branch_head(
    client: httpx.Client,
    repository: str,
    branch: str = DEFAULT_BRANCH,
    *,
    timeout: float = LOOKUP_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """The current commit SHA of ``branch`` on GitHub."""
    what = f"GitHub lookup of {repository}@{branch}"
    response = request_with_retry(
        client,
        "GET",
        f"/repos/{repository}/git/ref/heads/{branch}",
        what=what,
        deadline=clock() + timeout,
        clock=clock,
        sleep=sleep,
    )
    payload = json_object(response, what=what)
    target = payload.get("object")
    if not isinstance(target, dict) or not isinstance(target.get("sha"), str):
        raise ReleaseError(f"{what} returned no commit SHA: {payload!r}"[:500])
    return normalize_sha(target["sha"], what=f"{what} result")


def ensure_head(
    client: httpx.Client,
    repository: str,
    commit: str,
    branch: str = DEFAULT_BRANCH,
    **kwargs,
) -> None:
    """Raise :class:`StaleReleaseError` unless ``commit`` is the branch head."""
    commit = normalize_sha(commit, what="release commit")
    head = branch_head(client, repository, branch, **kwargs)
    if head != commit:
        raise StaleReleaseError(
            f"stale release: {commit} is no longer the head of {branch} "
            f"(now {head}). Nothing was migrated or deployed by this check; "
            "the run for the newer commit releases it."
        )
    print(f"{commit} is the head of {branch}", flush=True)


def github_client(token: str) -> httpx.Client:
    return httpx.Client(
        base_url=GITHUB_API,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=30.0,
    )


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ReleaseError(f"{name} is not set")
    return value


def check_from_environment(commit: str | None = None, branch: str = DEFAULT_BRANCH):
    """Run :func:`ensure_head` with GITHUB_TOKEN / GITHUB_REPOSITORY / GITHUB_SHA."""
    token = require_env("GITHUB_TOKEN")
    repository = require_env("GITHUB_REPOSITORY")
    commit = commit or require_env("GITHUB_SHA")
    with github_client(token) as client:
        ensure_head(client, repository, commit, branch)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.release_guard")
    parser.add_argument("--branch", default=DEFAULT_BRANCH)
    args = parser.parse_args(argv)
    try:
        check_from_environment(branch=args.branch)
    except ReleaseError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
