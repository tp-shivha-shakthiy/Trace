"""Durable pauses (review findings H3, M7) and worker settings (M6).

Pure unit tests: no database and no network (``FakeGitHub`` is an
``httpx.MockTransport``). The end-to-end paths through the job table are in
``test_deep_commits.py`` and ``test_deep_jobs.py``.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from app.config import Settings
from app.errors import GitHubApiError
from app.github import GitHubClient
from app.main import create_app
from app.services.deep.github_api import (
    REASON_FORBIDDEN,
    REASON_NOT_FOUND,
    REASON_SERVER_ERROR,
    REASON_TOO_LARGE,
    DeepGitHub,
    DeepUnavailable,
)
from app.services.deep.rate_budget import (
    PAUSE_PACED_WAIT,
    BudgetPolicy,
    RateBudget,
    RatePause,
    SliceEnd,
)
from app.services.deep.selection import build_inventory
from app.services.deep.service import (
    INVENTORY_RETRY_MAX_SECONDS,
    PAUSE_GITHUB_UNAVAILABLE,
    inventory_failure,
)
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.deep_fakes import GITHUB_ID, LOGIN, NOW, FakeGitHub, make_repo_payload

T0 = 1_000_000.0
LIMIT = 5000
RESERVE = 2000  # ceil(0.4 * 5000)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> float:
        return self.now


class Sleeps:
    def __init__(self, clock: Clock, *, raise_cancel: bool = False) -> None:
        self.clock = clock
        self.calls: list[float] = []
        self.raise_cancel = raise_cancel

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self.raise_cancel:
            raise asyncio.CancelledError
        self.clock.now += seconds


def _budget(clock: Clock, sleeps: Sleeps, *, headroom: int, reset_in: float):
    budget = RateBudget(
        BudgetPolicy(min_interval=0.0, max_paced_wait=30.0),
        clock=clock,
        sleep=sleeps,
        jitter=lambda: 2.0,
    )
    budget.set_state(
        limit=LIMIT, remaining=RESERVE + headroom, reset_at=clock.now + reset_in
    )
    return budget


# --- H3: paced waits ----------------------------------------------------------


async def test_wait_below_threshold_is_slept_and_counted():
    clock = Clock()
    sleeps = Sleeps(clock)
    budget = _budget(clock, sleeps, headroom=200, reset_in=2000)  # 10 s/request

    await budget.acquire()

    assert sleeps.calls == [pytest.approx(10.0)]
    assert budget.sent_since_observation == 1


async def test_wait_above_threshold_pauses_durably_without_sleeping():
    clock = Clock()
    sleeps = Sleeps(clock)
    # 5 requests above the reserve, 3000 s to the reset: 600 s per request.
    budget = _budget(clock, sleeps, headroom=5, reset_in=3000)

    with pytest.raises(RatePause) as exc:
        await budget.acquire()

    pause = exc.value
    assert pause.reason == PAUSE_PACED_WAIT
    assert pause.resume_at == pytest.approx(T0 + 600.0)
    assert (pause.limit, pause.remaining) == (LIMIT, RESERVE + 5)
    assert sleeps.calls == []
    assert budget.sent_since_observation == 0  # nothing was sent


async def test_threshold_boundary_sleeps_at_exactly_max_paced_wait():
    clock = Clock()
    sleeps = Sleeps(clock)
    budget = _budget(clock, sleeps, headroom=100, reset_in=3000)  # 30 s

    await budget.acquire()
    assert sleeps.calls == [pytest.approx(30.0)]


async def test_wait_past_the_slice_deadline_ends_the_slice():
    clock = Clock()
    sleeps = Sleeps(clock)
    budget = _budget(clock, sleeps, headroom=200, reset_in=2000)  # 10 s

    with pytest.raises(SliceEnd):
        await budget.acquire(max_wait=4.0)
    with pytest.raises(SliceEnd):
        await budget.acquire(max_wait=-1.0)  # slice already over
    assert sleeps.calls == [] and budget.sent_since_observation == 0

    await budget.acquire(max_wait=10.5)  # fits in what is left
    assert sleeps.calls == [pytest.approx(10.0)]


async def test_long_wait_is_a_pause_even_with_slice_time_left():
    clock = Clock()
    budget = _budget(clock, Sleeps(clock), headroom=5, reset_in=3000)
    with pytest.raises(RatePause):
        await budget.acquire(max_wait=10_000.0)


async def test_cancelled_wait_counts_no_request():
    clock = Clock()
    sleeps = Sleeps(clock, raise_cancel=True)
    budget = _budget(clock, sleeps, headroom=200, reset_in=2000)

    with pytest.raises(asyncio.CancelledError):
        await budget.acquire()
    assert budget.sent_since_observation == 0


async def test_resuming_at_the_pause_end_sends_without_a_fresh_wait():
    clock = Clock()
    sleeps = Sleeps(clock)
    budget = _budget(clock, sleeps, headroom=5, reset_in=3000)
    with pytest.raises(RatePause) as exc:
        await budget.acquire()

    # The job is claimed again at not_before (same process: same budget).
    clock.now = exc.value.resume_at
    await budget.acquire()

    assert sleeps.calls == []  # the interval elapsed while paused
    assert budget.sent_since_observation == 1
    # The next one is paced from that request (2400 s left / 4 = 600 s).
    with pytest.raises(RatePause):
        await budget.acquire()


async def test_resume_in_a_fresh_process_converges_to_sending():
    """No pacing memory (restart): each resume re-paces from scratch, but the
    intervals shrink until one fits under max_paced_wait and is slept."""
    clock = Clock()
    reset_at = clock.now + 3000
    for _ in range(50):
        sleeps = Sleeps(clock)
        budget = _budget(clock, sleeps, headroom=5, reset_in=reset_at - clock.now)
        try:
            await budget.acquire()
        except RatePause as pause:
            clock.now = pause.resume_at
            continue
        break
    assert budget.sent_since_observation == 1
    assert clock.now < reset_at


def test_policy_reads_the_threshold_from_settings():
    settings = Settings(github_token=None, deep_max_paced_wait_seconds=12.5)
    assert BudgetPolicy.from_settings(settings).max_paced_wait == 12.5


def _api(fake: FakeGitHub, budget: RateBudget, **kwargs) -> DeepGitHub:
    settings = Settings(github_token=None)
    return DeepGitHub(fake.client(settings), "test-token", budget, **kwargs)


async def test_deep_api_pauses_before_sending_when_the_wait_is_long():
    clock = Clock()
    fake = FakeGitHub(repos=[make_repo_payload(0, NOW)])
    budget = _budget(clock, Sleeps(clock), headroom=5, reset_in=3000)

    with pytest.raises(RatePause):
        await _api(fake, budget).owned_repos_by_push(1)
    assert fake.requests == []


async def test_deep_api_ends_the_slice_before_sending():
    clock = Clock()
    fake = FakeGitHub(repos=[make_repo_payload(0, NOW)])
    budget = _budget(clock, Sleeps(clock), headroom=200, reset_in=2000)

    with pytest.raises(SliceEnd):
        await _api(fake, budget, time_left=lambda: 1.0).owned_repos_by_push(1)
    assert fake.requests == []

    page = await _api(fake, budget, time_left=lambda: 60.0).owned_repos_by_push(1)
    assert len(page.items) == 1 and fake.requests == ["/user/repos"]


# --- M7: inventory failures ---------------------------------------------------


def test_transient_inventory_failure_pauses_with_growing_capped_backoff():
    exc = DeepUnavailable(REASON_SERVER_ERROR, 502, "/user/repos")

    first = inventory_failure(exc, previous_reason=None, postponements=7, now_ts=T0)
    assert isinstance(first, RatePause)
    assert first.reason == PAUSE_GITHUB_UNAVAILABLE
    assert first.resume_at == T0 + 60  # earlier rate pauses do not count

    delays = [
        inventory_failure(
            exc,
            previous_reason=PAUSE_GITHUB_UNAVAILABLE,
            postponements=n,
            now_ts=T0,
        ).resume_at
        - T0
        for n in range(1, 8)
    ]
    assert delays == [120, 240, 480, 900, 900, 900, 900]
    assert max(delays) == INVENTORY_RETRY_MAX_SECONDS


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        (REASON_FORBIDDEN, 403),
        (REASON_NOT_FOUND, 404),
        (REASON_TOO_LARGE, 422),
        ("conflict", 409),
    ],
)
def test_permanent_inventory_failure_fails_the_job(reason, status):
    exc = DeepUnavailable(reason, status, "/user/repos")
    failure = inventory_failure(
        exc, previous_reason=PAUSE_GITHUB_UNAVAILABLE, postponements=3, now_ts=T0
    )
    assert isinstance(failure, GitHubApiError)
    assert str(status) in str(failure) and reason in str(failure)


async def _inventory(fake: FakeGitHub):
    clock = Clock()
    clock.now = NOW.timestamp()  # the fake's x-ratelimit-reset is NOW + 1 h
    budget = _budget(clock, Sleeps(clock), headroom=3000, reset_in=3600)
    return await build_inventory(
        _api(fake, budget, retries=2),
        login=LOGIN,
        owner_github_id=GITHUB_ID,
        window_start=NOW - timedelta(days=365),
        walk_started=NOW,
    )


async def test_inventory_5xx_after_retries_is_classified_transient():
    fake = FakeGitHub(
        repos=[make_repo_payload(0, NOW)], fail={"/user/repos": [502, 503, 500]}
    )
    with pytest.raises(DeepUnavailable) as exc:
        await _inventory(fake)
    assert exc.value.reason == REASON_SERVER_ERROR
    assert len(fake.requests) == 3  # 1 + 2 retries, then a durable pause
    assert isinstance(
        inventory_failure(exc.value, previous_reason=None, postponements=0, now_ts=0),
        RatePause,
    )


async def test_inventory_transient_error_recovered_within_retries():
    fake = FakeGitHub(repos=[make_repo_payload(0, NOW)], fail={"/user/repos": [502]})
    inventory = await _inventory(fake)
    assert len(inventory.eligible) == 1


async def test_inventory_permission_error_is_classified_permanent():
    fake = FakeGitHub(repos=[make_repo_payload(0, NOW)], fail={"/user/repos": [403]})
    with pytest.raises(DeepUnavailable) as exc:
        await _inventory(fake)
    assert exc.value.reason == REASON_FORBIDDEN
    assert len(fake.requests) == 1  # not retried
    assert isinstance(
        inventory_failure(exc.value, previous_reason=None, postponements=0, now_ts=0),
        GitHubApiError,
    )


async def test_inventory_bad_credentials_is_not_retryable():
    fake = FakeGitHub(repos=[make_repo_payload(0, NOW)], fail={"/user/repos": [401]})
    with pytest.raises(GitHubApiError, match="401"):
        await _inventory(fake)
    assert len(fake.requests) == 1


# --- M6: the worker uses the application's settings ---------------------------


def test_create_app_passes_its_settings_to_the_worker(monkeypatch):
    # The environment says otherwise: the worker must not read it again.
    monkeypatch.setenv("DEEP_SYNC_ENABLED", "false")
    monkeypatch.setenv("DEEP_TIME_SLICE_SECONDS", "999")
    monkeypatch.setenv("DEEP_MAX_PACED_WAIT_SECONDS", "999")
    settings = Settings(
        github_token=None,
        deep_sync_enabled=True,
        deep_time_slice_seconds=123,
        deep_max_paced_wait_seconds=7,
    )
    github = GitHubClient(
        settings,
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(500)),
            base_url="https://api.github.com",
        ),
    )

    app = create_app(
        settings=settings, session_factory=async_sessionmaker(), github_client=github
    )

    worker = app.state.ingestion_worker
    assert worker._settings is settings
    assert worker._deep._settings is settings
    assert worker._deep._budgets._policy.max_paced_wait == 7
