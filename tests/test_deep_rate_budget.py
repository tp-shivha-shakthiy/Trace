"""Dynamic rate-limit control (architecture §3): pure unit tests, no I/O."""

from __future__ import annotations

import pytest
from app.services.deep.rate_budget import (
    PAUSE_BUDGET_RESERVE,
    PAUSE_PRIMARY_LIMIT,
    PAUSE_RETRY_AFTER,
    PAUSE_SECONDARY_LIMIT,
    PAUSE_UNOBSERVED,
    BudgetPolicy,
    BudgetRegistry,
    RateBudget,
    RatePause,
)

T0 = 1_000_000.0


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> float:
        return self.now


def _budget(clock: Clock, **policy) -> RateBudget:
    async def sleep(_seconds: float) -> None:
        return None

    return RateBudget(
        BudgetPolicy(**{"min_interval": 0.0, **policy}),
        clock=clock,
        sleep=sleep,
        jitter=lambda: 3.0,
    )


def _headers(limit: int, remaining: int, reset: float, **extra) -> dict:
    return {
        "x-ratelimit-limit": str(limit),
        "x-ratelimit-remaining": str(remaining),
        "x-ratelimit-reset": str(int(reset)),
        **extra,
    }


def test_pacing_spreads_headroom_over_time_to_reset_from_observed_values():
    clock = Clock()
    budget = _budget(clock)
    budget.observe(_headers(5000, 5000, T0 + 3600))
    # headroom = 5000 - 40% reserve (2000) = 3000 over 3600 s.
    assert budget.check() == pytest.approx(1.2)

    # An enterprise limit is used as observed: no constant anywhere.
    budget.observe(_headers(15000, 15000, T0 + 3600))
    assert budget.check() == pytest.approx(3600 / 9000)


def test_reserve_is_a_fraction_of_the_observed_limit():
    clock = Clock()
    budget = _budget(clock)
    budget.observe(_headers(5000, 2001, T0 + 600))
    assert budget.check() == pytest.approx(600.0)
    budget.observe(_headers(5000, 2000, T0 + 600))
    with pytest.raises(RatePause) as exc:
        budget.check()
    assert exc.value.reason == PAUSE_BUDGET_RESERVE
    assert exc.value.resume_at == T0 + 600 + 3.0


def test_own_requests_since_the_last_reading_count_against_headroom():
    clock = Clock()
    budget = _budget(clock)
    budget.observe(_headers(5000, 2002, T0 + 600))
    budget.sent_since_observation = 2
    with pytest.raises(RatePause):
        budget.check()


def test_external_drain_pauses_before_the_reserve_is_reached():
    clock = Clock()
    budget = _budget(clock)
    budget.observe(_headers(5000, 4000, T0 + 3600))
    # TRACE sent 10 requests in 100 s, but remaining fell by 1,010: other
    # tools use ~10 requests/s. Headroom is still 990 above the reserve, but
    # their projected use until the reset would exhaust it: pause now rather
    # than race them into the reserve.
    budget.sent_since_observation = 10
    clock.now += 100
    budget.observe(_headers(5000, 4000 - 1010, T0 + 3600))
    assert budget.external_drain_rate == pytest.approx(10.0)
    with pytest.raises(RatePause) as exc:
        budget.check()
    assert exc.value.reason == PAUSE_BUDGET_RESERVE

    # The same headroom without other consumers is simply paced.
    calm = _budget(clock)
    calm.observe(_headers(5000, 2990, T0 + 3600))
    assert calm.check() == pytest.approx(3500 / 990)


def test_no_drain_carried_across_a_new_window():
    clock = Clock()
    budget = _budget(clock)
    budget.observe(_headers(5000, 3000, T0 + 60))
    clock.now += 120
    budget.observe(_headers(5000, 5000, T0 + 3720))
    assert budget.external_drain_rate == 0.0


def test_missing_headers_use_fallback_pacing_then_pause():
    clock = Clock()
    budget = _budget(clock, unobserved_interval=2.0, unobserved_max_requests=3)
    for _ in range(3):
        assert budget.check() == 2.0
        assert budget.observe({}) is False
    with pytest.raises(RatePause) as exc:
        budget.check()
    assert exc.value.reason == PAUSE_UNOBSERVED


def test_other_resources_do_not_update_the_core_budget():
    clock = Clock()
    budget = _budget(clock)
    assert (
        budget.observe(_headers(30, 0, T0 + 60, **{"x-ratelimit-resource": "search"}))
        is False
    )
    assert budget.limit is None


def test_primary_limit_pauses_until_reset():
    clock = Clock()
    budget = _budget(clock)
    pause = budget.pause_for_limit(403, _headers(5000, 0, T0 + 900), "rate limit")
    assert pause.reason == PAUSE_PRIMARY_LIMIT
    assert pause.resume_at == T0 + 900 + 3.0


def test_retry_after_is_honoured_with_a_sixty_second_minimum():
    clock = Clock()
    budget = _budget(clock)
    assert budget.pause_for_limit(429, {"retry-after": "120"}, "").resume_at == T0 + 120
    pause = budget.pause_for_limit(429, {"retry-after": "5"}, "")
    assert pause.reason == PAUSE_RETRY_AFTER
    assert pause.resume_at == T0 + 60


def test_secondary_limit_backs_off_exponentially_and_resets_after_successes():
    clock = Clock()
    budget = _budget(clock)
    waits = [
        budget.pause_for_limit(403, {}, "secondary rate limit").resume_at - T0
        for _ in range(6)
    ]
    assert waits == [60, 120, 240, 480, 900, 900]
    assert budget.pause_for_limit(403, {}, "x").reason == PAUSE_SECONDARY_LIMIT
    for _ in range(10):
        budget.note_success()
    assert budget.pause_for_limit(403, {}, "x").resume_at - T0 == 60


async def test_acquire_counts_requests_and_sleeps_the_paced_interval():
    clock = Clock()
    slept = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    budget = RateBudget(BudgetPolicy(min_interval=0.5), clock=clock, sleep=sleep)
    budget.observe(_headers(5000, 5000, T0 + 30))
    await budget.acquire()
    await budget.acquire()
    assert budget.sent_since_observation == 2
    assert slept == [0.5, 0.5]


def test_registry_keeps_one_budget_per_token_without_storing_the_token():
    registry = BudgetRegistry(BudgetPolicy())
    first = registry.for_token("token-a")
    assert registry.for_token("token-a") is first
    assert registry.for_token("token-b") is not first
    assert "token-a" not in repr(registry._budgets)
