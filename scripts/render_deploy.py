"""Deploy one exact commit to Render and wait until it serves a current schema.

Run by the release workflow *after* ``alembic upgrade head`` has succeeded.
Render auto-deploy is off (``render.yaml``), so this is the only automatic way
a new version reaches production::

    RENDER_API_KEY=... RENDER_SERVICE_ID=srv-... RENDER_SERVICE_URL=https://... \\
    GITHUB_TOKEN=... GITHUB_REPOSITORY=owner/repo \\
        python -m scripts.render_deploy --commit "$GITHUB_SHA" --require-head main

Steps:

1. With ``--require-head``: confirm, immediately before triggering, that the
   commit is still the head of that branch (``scripts.release_guard``); a
   stale release stops here and deploys nothing.
2. ``POST /v1/services/{id}/deploys`` with ``commitId`` (Render API), and
   check that the deploy Render created is for exactly that commit.
3. Poll ``GET /v1/services/{id}/deploys/{deployId}`` until ``live``. A failure
   status, a different commit, no verifiable commit, or the timeout fails the
   release.
4. Poll ``GET {service}/health`` until it returns 200 with
   ``schema_status: current`` from the deployed build (a Free instance may
   need a cold start). ``/health`` reports the deploy's commit (Render's
   ``RENDER_GIT_COMMIT``); an answer naming another commit, or from a build
   too old to report one, is the previous instance and is waited out.

Network errors, HTTP 429 and HTTP 5xx are retried until each step's deadline
(``Retry-After`` honoured); other 4xx responses fail at once. Retrying the
deploy request after a network error can create a second deploy of the same
commit; Render supersedes the first, and the one whose id we received is the
one tracked. The API key is sent only in the ``Authorization`` header and is
never printed. If this job is cancelled, the Render deploy already triggered
continues: its commit has been migrated, so that is safe.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Sequence

import httpx

from scripts import release_guard
from scripts._http import ReleaseError, json_object, request_with_retry
from scripts.release_guard import normalize_sha, require_env

__all__ = ["ReleaseError", "main"]

RENDER_API = "https://api.render.com/v1"

LIVE = "live"
# Terminal statuses that mean this deploy will never go live.
FAILED = frozenset(
    {
        "build_failed",
        "update_failed",
        "pre_deploy_failed",
        "canceled",
        "deactivated",
    }
)

TRIGGER_TIMEOUT_SECONDS = 5 * 60
DEPLOY_TIMEOUT_SECONDS = 25 * 60
DEPLOY_POLL_SECONDS = 15.0
HEALTH_TIMEOUT_SECONDS = 5 * 60
HEALTH_POLL_SECONDS = 10.0


def deploy_object(payload: dict, *, what: str) -> dict:
    """The deploy object (tolerating a ``{"deploy": {...}}`` wrapper)."""
    deploy = payload.get("deploy", payload)
    if not isinstance(deploy, dict):
        raise ReleaseError(f"{what}: unexpected response structure: {payload!r}"[:500])
    return deploy


def deploy_commit(deploy: dict) -> str | None:
    """The commit SHA Render reports for a deploy, or None if it reports none."""
    commit = deploy.get("commit")
    if isinstance(commit, dict) and isinstance(commit.get("id"), str):
        return commit["id"].strip().lower() or None
    return None


def check_commit(deploy: dict, expected: str, *, deploy_id: str) -> bool:
    """True if ``deploy`` reports ``expected``; False if it reports no commit.

    Raises :class:`ReleaseError` if it reports a different commit.
    """
    actual = deploy_commit(deploy)
    if actual is None:
        return False
    if actual != expected:
        raise ReleaseError(
            f"deploy {deploy_id} is for commit {actual}, not the requested "
            f"{expected}; refusing to treat it as this release"
        )
    return True


def trigger_deploy(
    client: httpx.Client,
    service_id: str,
    commit: str,
    *,
    timeout: float = TRIGGER_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, bool]:
    """Create the deploy; return ``(deploy_id, commit_verified)``."""
    what = "Render deploy request"
    response = request_with_retry(
        client,
        "POST",
        f"/services/{service_id}/deploys",
        what=what,
        deadline=clock() + timeout,
        clock=clock,
        sleep=sleep,
        json={"commitId": commit, "clearCache": "do_not_clear"},
    )
    deploy = deploy_object(json_object(response, what=what), what=what)
    deploy_id = deploy.get("id")
    if not isinstance(deploy_id, str) or not deploy_id:
        raise ReleaseError(f"{what}: response has no deploy id: {deploy!r}"[:500])
    verified = check_commit(deploy, commit, deploy_id=deploy_id)
    return deploy_id, verified


def wait_for_deploy(
    client: httpx.Client,
    service_id: str,
    deploy_id: str,
    commit: str,
    *,
    commit_verified: bool = False,
    timeout: float = DEPLOY_TIMEOUT_SECONDS,
    interval: float = DEPLOY_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Poll until the deploy is live for exactly ``commit``."""
    what = f"Render deploy {deploy_id} status"
    deadline = clock() + timeout
    last = None
    while True:
        response = request_with_retry(
            client,
            "GET",
            f"/services/{service_id}/deploys/{deploy_id}",
            what=what,
            deadline=deadline,
            clock=clock,
            sleep=sleep,
        )
        deploy = deploy_object(json_object(response, what=what), what=what)
        status = deploy.get("status")
        if not isinstance(status, str) or not status:
            raise ReleaseError(f"{what}: response has no status: {deploy!r}"[:500])
        commit_verified = (
            check_commit(deploy, commit, deploy_id=deploy_id) or commit_verified
        )
        if status != last:
            print(f"deploy {deploy_id}: {status}", flush=True)
            last = status
        if status in FAILED:
            raise ReleaseError(f"deploy {deploy_id} ended with status {status!r}")
        if status == LIVE:
            if not commit_verified:
                raise ReleaseError(
                    f"deploy {deploy_id} is live, but Render never reported its "
                    f"commit, so it cannot be verified as {commit}"
                )
            return
        if clock() >= deadline:
            raise ReleaseError(
                f"deploy {deploy_id} not live after {timeout:.0f}s (last: {status!r})"
            )
        sleep(min(interval, max(deadline - clock(), 0)))


def answered_by(body: dict, commit: str | None) -> bool:
    """True if a ``/health`` body may come from the build of ``commit``.

    A body without a ``commit`` key is from a build that predates the field,
    i.e. not the one being released. ``null`` means the platform reported no
    commit: accepted, with a warning, since it cannot be told apart. Render
    may report an abbreviated SHA, so a prefix of ``commit`` matches.
    """
    if commit is None:
        return True
    if "commit" not in body:
        return False
    reported = body["commit"]
    if reported is None:
        print(
            "warning: /health reports no commit (RENDER_GIT_COMMIT unset); "
            "cannot confirm which build answered",
            flush=True,
        )
        return True
    reported = str(reported).strip().lower()
    return len(reported) >= 7 and commit.startswith(reported)


def wait_for_health(
    client: httpx.Client,
    service_url: str,
    *,
    commit: str | None = None,
    timeout: float = HEALTH_TIMEOUT_SECONDS,
    interval: float = HEALTH_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Poll ``/health`` until it reports 200 and ``schema_status: current``.

    With ``commit``, the answer must also come from that build (see
    :func:`answered_by`); the previous instance may still answer for a while.
    """
    url = service_url.rstrip("/") + "/health"
    deadline = clock() + timeout
    last = "no response"
    while True:
        try:
            response = client.get(url)
            body = response.json()
            if (
                response.status_code == 200
                and isinstance(body, dict)
                and body.get("schema_status") == "current"
                and answered_by(body, commit)
            ):
                print(f"health: {body}", flush=True)
                return body
            last = f"{response.status_code} {body}"
        except (httpx.HTTPError, ValueError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        if clock() >= deadline:
            raise ReleaseError(f"{url} not healthy after {timeout:.0f}s: {last}")
        sleep(interval)


def render_client(api_key: str) -> httpx.Client:
    return httpx.Client(
        base_url=RENDER_API,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
        timeout=30.0,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.render_deploy")
    parser.add_argument("--commit", required=True, help="full commit SHA to deploy")
    parser.add_argument(
        "--require-head",
        metavar="BRANCH",
        help="refuse to deploy unless --commit is the head of BRANCH on GitHub "
        "(needs GITHUB_TOKEN and GITHUB_REPOSITORY)",
    )
    args = parser.parse_args(argv)
    try:
        commit = normalize_sha(args.commit, what="--commit")
        api_key = require_env("RENDER_API_KEY")
        service_id = require_env("RENDER_SERVICE_ID")
        service_url = require_env("RENDER_SERVICE_URL")
        if args.require_head:
            # Immediately before triggering: a newer commit may have landed
            # while this run was migrating.
            release_guard.check_from_environment(commit, args.require_head)
        with render_client(api_key) as api:
            deploy_id, verified = trigger_deploy(api, service_id, commit)
            print(f"deploy {deploy_id} created for {commit}", flush=True)
            wait_for_deploy(
                api, service_id, deploy_id, commit, commit_verified=verified
            )
        with httpx.Client(timeout=60.0, follow_redirects=True) as web:
            wait_for_health(web, service_url, commit=commit)
    except ReleaseError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    print("release complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
