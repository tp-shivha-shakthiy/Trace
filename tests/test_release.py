"""The release pipeline: migrate with the owner credential, then deploy.

Pins the deployment configuration (``render.yaml`` and the parsed GitHub
Actions workflow) that keeps the owner credential off the web service, makes
the migration a precondition of every deploy and keeps releases in order, and
unit-tests the release scripts against mocked HTTP (no network):

* ``scripts/release_guard.py``: a release proceeds only for the head of main;
* ``scripts/render_deploy.py``: retries, strict responses, exact commit;
* ``scripts/_http.py``: ``Retry-After`` parsing.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml
from scripts import _http, db_roles, release_guard, render_deploy
from scripts.release_guard import StaleReleaseError
from scripts.render_deploy import ReleaseError

REPO_ROOT = Path(__file__).resolve().parent.parent
RENDER_YAML = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
CI_YAML = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
WORKFLOW = yaml.safe_load(CI_YAML)
JOBS = WORKFLOW["jobs"]
RELEASE = JOBS["release"]
STEPS = RELEASE["steps"]

SHA = "a" * 40
OTHER_SHA = "b" * 40


def _uncommented(source: str) -> str:
    return "\n".join(
        line for line in source.splitlines() if not line.lstrip().startswith("#")
    )


def _step_index(fragment: str) -> int:
    """Index of the only release step whose `run` contains ``fragment``."""
    matches = [i for i, s in enumerate(STEPS) if fragment in s.get("run", "")]
    assert len(matches) == 1, (fragment, matches)
    return matches[0]


# --- render.yaml ------------------------------------------------------------


def test_render_never_auto_deploys():
    triggers = re.findall(r"^\s*autoDeployTrigger:\s*(\S+)\s*$", RENDER_YAML, re.M)
    # Quoted: a bare `off` is the boolean false in YAML 1.1.
    assert triggers == ['"off"']
    assert yaml.safe_load(RENDER_YAML)["services"][0]["autoDeployTrigger"] == "off"
    assert not re.search(r"^\s*autoDeploy:", RENDER_YAML, re.M)


def test_render_build_does_not_migrate():
    (service,) = yaml.safe_load(RENDER_YAML)["services"]
    assert "alembic" not in service["buildCommand"]
    assert "preDeployCommand" not in service


def test_render_service_has_only_the_runtime_database_url():
    (service,) = yaml.safe_load(RENDER_YAML)["services"]
    keys = [var["key"] for var in service["envVars"]]
    assert [k for k in keys if "DATABASE" in k or "MIGRATION" in k] == ["DATABASE_URL"]
    assert "MIGRATION" not in _uncommented(RENDER_YAML)


def test_render_marks_cookies_secure():
    from app.config import Settings

    (service,) = yaml.safe_load(RENDER_YAML)["services"]
    values = {var["key"]: var.get("value") for var in service["envVars"]}
    # A string, as Render stores it; the application parses it as true.
    assert values["SESSION_COOKIE_SECURE"] == "true"
    assert Settings(_env_file=None, session_cookie_secure="true").session_cookie_secure
    # Render sets the deployed commit itself; a fixed value would lie.
    assert "RENDER_GIT_COMMIT" not in values


def test_cookie_and_commit_settings_are_documented():
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    # Local development stays on plain HTTP.
    assert re.search(r"^SESSION_COOKIE_SECURE=false$", env_example, re.M)
    assert "SESSION_COOKIE_SECURE" in readme
    assert "RENDER_GIT_COMMIT" in readme
    # The old claim was wrong: an unmigrated deploy does not start read-only.
    assert "starts read-only" not in readme


# --- workflow: structure, permissions, ordering ------------------------------


def test_workflow_triggers():
    # PyYAML (YAML 1.1) reads the key `on` as True.
    triggers = WORKFLOW.get("on", WORKFLOW.get(True))
    assert triggers["push"] == {"branches": ["main"]}
    assert "pull_request" in triggers
    assert "workflow_dispatch" in triggers
    assert "pull_request_target" not in triggers


def test_workflow_token_is_read_only():
    assert WORKFLOW["permissions"] == {"contents": "read"}
    for name, job in JOBS.items():
        assert job.get("permissions") in (None, {"contents": "read"}), name


def test_workflow_runs_queue_on_main_and_cancel_elsewhere():
    assert WORKFLOW["concurrency"] == {
        "group": "ci-${{ github.ref }}",
        "cancel-in-progress": "${{ github.ref != 'refs/heads/main' }}",
    }
    assert RELEASE["concurrency"] == {
        "group": "production-release",
        "cancel-in-progress": False,
    }


def test_release_runs_only_after_tests_and_only_for_main():
    assert RELEASE["needs"] == "lint-and-test"
    condition = RELEASE["if"]
    assert "github.ref == 'refs/heads/main'" in condition
    assert "github.event_name == 'push'" in condition
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert RELEASE["environment"] == "production"


def test_release_documents_the_required_environment_branch_rule():
    assert "REQUIRED repository setting" in CI_YAML
    assert "Deployment branches and tags" in CI_YAML
    assert "main only" in CI_YAML


def test_release_checkout_does_not_persist_credentials():
    checkout = STEPS[0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["persist-credentials"] is False


def test_release_step_order():
    guard = _step_index("scripts.release_guard")
    roles_audit = _step_index("scripts.db_roles audit --roles-only")
    migrate = _step_index("alembic upgrade head")
    grant = _step_index("scripts.db_roles grant")
    deploy = _step_index("scripts.render_deploy")
    assert guard < roles_audit < migrate < grant < deploy == len(STEPS) - 1
    assert "alembic check" in STEPS[migrate]["run"]
    full_audit = STEPS[grant]["run"].splitlines()
    assert full_audit == [
        "python -m scripts.db_roles grant",
        "python -m scripts.db_roles audit",
    ]
    assert STEPS[guard]["run"] == "python -m scripts.release_guard --branch main"


def test_deploy_rechecks_freshness_and_pins_the_commit():
    run = STEPS[_step_index("scripts.render_deploy")]["run"]
    assert '--commit "$GITHUB_SHA"' in run
    assert "--require-head main" in run


def test_secrets_are_scoped_to_the_steps_that_need_them():
    assert "secrets." not in json.dumps(JOBS["lint-and-test"])
    assert "secrets." not in json.dumps(RELEASE.get("env", {}))
    owner_steps = {
        i for i, s in enumerate(STEPS) if "MIGRATION_DATABASE_URL" in json.dumps(s)
    }
    expected = {
        _step_index("for name in MIGRATION_DATABASE_URL"),
        _step_index("scripts.db_roles audit --roles-only"),
        _step_index("alembic upgrade head"),
        _step_index("scripts.db_roles grant"),
    }
    assert owner_steps == expected
    token_steps = {i for i, s in enumerate(STEPS) if "github.token" in json.dumps(s)}
    assert token_steps == {
        _step_index("scripts.release_guard"),
        _step_index("scripts.render_deploy"),
    }
    render_key_steps = {
        i for i, s in enumerate(STEPS) if "RENDER_API_KEY }}" in json.dumps(s)
    }
    assert render_key_steps == {
        _step_index("for name in MIGRATION_DATABASE_URL"),
        _step_index("scripts.render_deploy"),
    }
    # Steps that run third-party code (checkout, setup, pip) see no secrets.
    for step in STEPS[:3]:
        assert "env" not in step


def test_ci_lints_the_scripts():
    assert "ruff check app tests migrations benchmarks scripts serve.py" in CI_YAML


# --- credentials are never printed -----------------------------------------


def test_describe_target_hides_the_password():
    url = "postgresql+psycopg://trace_owner:s3cr3t-pw@db.example:5432/trace"
    described = db_roles.describe_target(url)
    assert "s3cr3t-pw" not in described
    assert described == "database 'trace' on db.example:5432 as trace_owner"


def test_db_roles_requires_a_role(monkeypatch):
    monkeypatch.delenv(db_roles.RUNTIME_ROLE_ENV, raising=False)
    with pytest.raises(SystemExit) as exited:
        db_roles.main(["audit"])
    assert exited.value.code == 2


# --- helpers for mocked HTTP --------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _client(handler, base_url: str = render_deploy.RENDER_API) -> httpx.Client:
    return httpx.Client(base_url=base_url, transport=httpx.MockTransport(handler))


def _deploy(status: str = "created", commit: str | None = SHA, **extra) -> dict:
    body = {"id": "dep-1", "status": status, **extra}
    if commit is not None:
        body["commit"] = {"id": commit, "message": "msg"}
    return body


def _replay(*responses):
    """Handler returning ``responses`` in order (repeating the last).

    An ``Exception`` instance is raised instead of returned.
    """
    remaining = list(responses)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        item = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, httpx.Response):
            return item
        return httpx.Response(200, json=item)

    handler.calls = calls
    return handler


# --- scripts/_http.py ---------------------------------------------------------


def test_retry_after_seconds_and_http_date():
    def response(value):
        return httpx.Response(429, headers={"Retry-After": value})

    assert _http.retry_after_seconds(response("7")) == 7.0
    now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
    in_45s = "Sun, 06 Dec 2026 12:00:45 GMT"
    assert _http.retry_after_seconds(response(in_45s), now=lambda: now) == 45.0
    assert _http.retry_after_seconds(response("garbage")) is None
    assert _http.retry_after_seconds(response("99999")) == _http.MAX_RETRY_AFTER_SECONDS
    assert _http.retry_after_seconds(httpx.Response(503)) is None


# --- scripts/render_deploy.py: trigger and commit verification ---------------


def test_trigger_deploy_pins_and_verifies_the_commit():
    handler = _replay(httpx.Response(201, json=_deploy()))
    with _client(handler) as api:
        assert render_deploy.trigger_deploy(api, "srv-1", SHA) == ("dep-1", True)
    (request,) = handler.calls
    assert request.method == "POST"
    assert request.url.path == "/v1/services/srv-1/deploys"
    assert json.loads(request.read())["commitId"] == SHA


def test_trigger_deploy_rejects_a_different_commit():
    handler = _replay(httpx.Response(201, json=_deploy(commit=OTHER_SHA)))
    with _client(handler) as api:
        with pytest.raises(ReleaseError, match="not the requested"):
            render_deploy.trigger_deploy(api, "srv-1", SHA)


def test_trigger_deploy_without_commit_is_not_yet_verified():
    handler = _replay(httpx.Response(201, json=_deploy(commit=None)))
    with _client(handler) as api:
        assert render_deploy.trigger_deploy(api, "srv-1", SHA) == ("dep-1", False)


def test_wait_verifies_commit_reported_while_polling():
    clock = FakeClock()
    handler = _replay(_deploy("build_in_progress"), _deploy("live"))
    with _client(handler) as api:
        render_deploy.wait_for_deploy(
            api, "srv-1", "dep-1", SHA, sleep=clock.sleep, clock=clock
        )


def test_wait_fails_when_render_reports_a_different_commit():
    clock = FakeClock()
    handler = _replay(_deploy("build_in_progress", commit=OTHER_SHA))
    with _client(handler) as api:
        with pytest.raises(ReleaseError, match="not the requested"):
            render_deploy.wait_for_deploy(
                api, "srv-1", "dep-1", SHA, sleep=clock.sleep, clock=clock
            )


def test_wait_fails_when_no_commit_is_ever_reported():
    clock = FakeClock()
    handler = _replay(_deploy("build_in_progress", commit=None), _deploy("live", None))
    with _client(handler) as api:
        with pytest.raises(ReleaseError, match="cannot be verified"):
            render_deploy.wait_for_deploy(
                api, "srv-1", "dep-1", SHA, sleep=clock.sleep, clock=clock
            )


def test_wait_accepts_commit_verified_at_trigger_time():
    clock = FakeClock()
    handler = _replay(_deploy("live", commit=None))
    with _client(handler) as api:
        render_deploy.wait_for_deploy(
            api,
            "srv-1",
            "dep-1",
            SHA,
            commit_verified=True,
            sleep=clock.sleep,
            clock=clock,
        )


@pytest.mark.parametrize("status", sorted(render_deploy.FAILED))
def test_wait_fails_on_terminal_status(status):
    clock = FakeClock()
    with _client(_replay(_deploy("build_in_progress"), _deploy(status))) as api:
        with pytest.raises(ReleaseError, match=status):
            render_deploy.wait_for_deploy(
                api, "srv-1", "dep-1", SHA, sleep=clock.sleep, clock=clock
            )


def test_wait_times_out():
    clock = FakeClock()
    with _client(_replay(_deploy("build_in_progress"))) as api:
        with pytest.raises(ReleaseError, match="not live"):
            render_deploy.wait_for_deploy(
                api, "srv-1", "dep-1", SHA, timeout=60, sleep=clock.sleep, clock=clock
            )


# --- scripts/render_deploy.py: transient vs permanent failures ---------------


def test_transient_failures_are_retried_honouring_retry_after():
    clock = FakeClock()
    handler = _replay(
        httpx.Response(503),
        httpx.ConnectError("connection reset"),
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.ReadTimeout("slow"),
        _deploy("live"),
    )
    with _client(handler) as api:
        render_deploy.wait_for_deploy(
            api, "srv-1", "dep-1", SHA, sleep=clock.sleep, clock=clock
        )
    assert len(handler.calls) == 5
    assert 7.0 in clock.sleeps


def test_trigger_retries_transient_errors():
    clock = FakeClock()
    handler = _replay(httpx.Response(502), httpx.Response(201, json=_deploy()))
    with _client(handler) as api:
        result = render_deploy.trigger_deploy(
            api, "srv-1", SHA, sleep=clock.sleep, clock=clock
        )
    assert result == ("dep-1", True)
    assert len(handler.calls) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_permanent_client_errors_are_not_retried(status):
    clock = FakeClock()
    handler = _replay(httpx.Response(status, json={"message": "no"}))
    with _client(handler) as api:
        with pytest.raises(ReleaseError, match=f"HTTP {status}"):
            render_deploy.trigger_deploy(
                api, "srv-1", SHA, sleep=clock.sleep, clock=clock
            )
    assert len(handler.calls) == 1
    assert clock.sleeps == []


def test_transient_failures_give_up_at_the_deadline():
    clock = FakeClock()
    handler = _replay(httpx.Response(503))
    with _client(handler) as api:
        with pytest.raises(ReleaseError, match="still failing"):
            render_deploy.wait_for_deploy(
                api, "srv-1", "dep-1", SHA, timeout=60, sleep=clock.sleep, clock=clock
            )
    assert clock.now <= 60


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(200, text="<html>maintenance</html>"), "invalid JSON"),
        (httpx.Response(200, json=["not", "an", "object"]), "expected a JSON object"),
        (httpx.Response(200, json={"deploy": "nope"}), "unexpected response"),
        (httpx.Response(200, json={"id": "dep-1"}), "no status"),
    ],
)
def test_malformed_status_responses_fail_clearly(response, message):
    clock = FakeClock()
    with _client(_replay(response)) as api:
        with pytest.raises(ReleaseError, match=message):
            render_deploy.wait_for_deploy(
                api, "srv-1", "dep-1", SHA, sleep=clock.sleep, clock=clock
            )


def test_trigger_response_without_id_fails_clearly():
    with _client(_replay(httpx.Response(201, json={"status": "created"}))) as api:
        with pytest.raises(ReleaseError, match="no deploy id"):
            render_deploy.trigger_deploy(api, "srv-1", SHA)


# --- scripts/render_deploy.py: health --------------------------------------


def test_wait_for_health_requires_current_schema():
    clock = FakeClock()
    handler = _replay(
        httpx.Response(503, json={"status": "degraded", "schema_status": "pending"}),
        httpx.ConnectError("cold start"),
        httpx.Response(503, json={"status": "degraded", "schema_status": "outdated"}),
        httpx.Response(200, json={"status": "ok", "schema_status": "current"}),
    )
    with _client(handler, "https://trace.example") as web:
        body = render_deploy.wait_for_health(
            web, "https://trace.example/", sleep=clock.sleep, clock=clock
        )
    assert body["schema_status"] == "current"
    assert all(call.url.path == "/health" for call in handler.calls)


def test_wait_for_health_times_out_on_outdated_schema():
    clock = FakeClock()
    handler = _replay(httpx.Response(503, json={"schema_status": "outdated"}))
    with _client(handler, "https://trace.example") as web:
        with pytest.raises(ReleaseError, match="not healthy"):
            render_deploy.wait_for_health(
                web, "https://trace.example", timeout=30, sleep=clock.sleep, clock=clock
            )


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        ({"commit": SHA}, True),
        ({"commit": SHA[:7]}, True),  # Render may report an abbreviated SHA
        ({"commit": SHA.upper()}, True),
        ({"commit": OTHER_SHA}, False),  # the previous deploy
        ({"commit": SHA[:6]}, False),  # too short to identify anything
        ({}, False),  # a build that predates the field: not this release
        ({"commit": None}, True),  # platform reported none: cannot tell
    ],
)
def test_answered_by(body, accepted):
    assert render_deploy.answered_by(body, SHA) is accepted


def test_answered_by_without_an_expected_commit_accepts_anything():
    assert render_deploy.answered_by({}, None)


def test_wait_for_health_waits_out_the_previous_instance():
    clock = FakeClock()
    current = {"status": "ok", "schema_status": "current"}
    handler = _replay(
        # The instance being replaced: healthy, but older code.
        httpx.Response(200, json=current),
        httpx.Response(200, json={**current, "commit": OTHER_SHA}),
        httpx.Response(200, json={**current, "commit": SHA[:7]}),
    )
    with _client(handler, "https://trace.example") as web:
        body = render_deploy.wait_for_health(
            web, "https://trace.example", commit=SHA, sleep=clock.sleep, clock=clock
        )
    assert body["commit"] == SHA[:7]
    assert len(handler.calls) == 3


def test_wait_for_health_times_out_when_only_another_commit_answers():
    clock = FakeClock()
    handler = _replay(
        httpx.Response(200, json={"schema_status": "current", "commit": OTHER_SHA})
    )
    with _client(handler, "https://trace.example") as web:
        with pytest.raises(ReleaseError, match="not healthy"):
            render_deploy.wait_for_health(
                web,
                "https://trace.example",
                commit=SHA,
                timeout=30,
                sleep=clock.sleep,
                clock=clock,
            )


def test_wait_for_health_accepts_an_unreported_commit_with_a_warning(capsys):
    clock = FakeClock()
    handler = _replay(
        httpx.Response(200, json={"schema_status": "current", "commit": None})
    )
    with _client(handler, "https://trace.example") as web:
        render_deploy.wait_for_health(
            web, "https://trace.example", commit=SHA, sleep=clock.sleep, clock=clock
        )
    assert "cannot confirm which build answered" in capsys.readouterr().out


# --- scripts/render_deploy.py: main -----------------------------------------


@pytest.fixture
def render_env(monkeypatch):
    monkeypatch.setenv("RENDER_API_KEY", "rnd_SECRETKEY")
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-1")
    monkeypatch.setenv("RENDER_SERVICE_URL", "https://trace.example")
    return monkeypatch


def test_main_requires_configuration_and_never_prints_the_key(render_env, capsys):
    render_env.delenv("RENDER_SERVICE_ID")
    assert render_deploy.main(["--commit", SHA]) == 1
    out = capsys.readouterr()
    assert "RENDER_SERVICE_ID is not set" in out.err
    assert "rnd_SECRETKEY" not in out.out + out.err


def test_main_rejects_an_abbreviated_commit(render_env, capsys):
    assert render_deploy.main(["--commit", "abc123"]) == 1
    assert "not a full 40-character commit SHA" in capsys.readouterr().err


def test_main_stale_release_never_contacts_render(render_env, capsys):
    calls: list[str] = []

    def stale(commit, branch):
        calls.append(f"guard {commit} {branch}")
        raise StaleReleaseError("stale release: test")

    def no_render(_key):
        calls.append("render")
        raise AssertionError("Render must not be contacted for a stale release")

    render_env.setattr(release_guard, "check_from_environment", stale)
    render_env.setattr(render_deploy, "render_client", no_render)
    assert render_deploy.main(["--commit", SHA, "--require-head", "main"]) == 1
    assert calls == [f"guard {SHA} main"]
    assert "stale release" in capsys.readouterr().err


def test_main_checks_freshness_immediately_before_triggering(render_env):
    order: list[str] = []
    render_env.setattr(
        release_guard,
        "check_from_environment",
        lambda commit, branch: order.append("guard"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        order.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            return httpx.Response(201, json=_deploy())
        return httpx.Response(200, json=_deploy("live"))

    render_env.setattr(render_deploy, "render_client", lambda _key: _client(handler))
    render_env.setattr(
        render_deploy,
        "wait_for_health",
        lambda *a, **k: order.append(f"health {k.get('commit')}"),
    )
    assert render_deploy.main(["--commit", SHA, "--require-head", "main"]) == 0
    assert order == [
        "guard",
        "POST /v1/services/srv-1/deploys",
        "GET /v1/services/srv-1/deploys/dep-1",
        f"health {SHA}",
    ]


# --- scripts/release_guard.py -------------------------------------------------


def _ref(sha: str) -> dict:
    return {"ref": "refs/heads/main", "object": {"sha": sha, "type": "commit"}}


def test_guard_accepts_the_head_of_main():
    handler = _replay(_ref(SHA))
    with _client(handler, release_guard.GITHUB_API) as gh:
        release_guard.ensure_head(gh, "owner/repo", SHA.upper())
    (request,) = handler.calls
    assert request.url.path == "/repos/owner/repo/git/ref/heads/main"


def test_guard_rejects_a_stale_commit():
    with _client(_replay(_ref(OTHER_SHA)), release_guard.GITHUB_API) as gh:
        with pytest.raises(StaleReleaseError, match="no longer the head of main"):
            release_guard.ensure_head(gh, "owner/repo", SHA)


def test_guard_retries_transient_lookup_failures():
    clock = FakeClock()
    handler = _replay(httpx.Response(502), httpx.ConnectError("x"), _ref(SHA))
    with _client(handler, release_guard.GITHUB_API) as gh:
        release_guard.ensure_head(
            gh, "owner/repo", SHA, sleep=clock.sleep, clock=clock
        )
    assert len(handler.calls) == 3


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(404, json={"message": "Not Found"}), "HTTP 404"),
        (httpx.Response(200, json={"object": {}}), "no commit SHA"),
        (httpx.Response(200, text="oops"), "invalid JSON"),
        (httpx.Response(200, json=_ref("not-a-sha")), "not a full 40-character"),
    ],
)
def test_guard_fails_clearly_on_bad_lookups(response, message):
    with _client(_replay(response), release_guard.GITHUB_API) as gh:
        with pytest.raises(ReleaseError, match=message):
            release_guard.ensure_head(gh, "owner/repo", SHA)


def test_guard_main_requires_environment(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_SECRETTOKEN")
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert release_guard.main([]) == 1
    out = capsys.readouterr()
    assert "GITHUB_REPOSITORY is not set" in out.err
    assert "ghs_SECRETTOKEN" not in out.out + out.err
