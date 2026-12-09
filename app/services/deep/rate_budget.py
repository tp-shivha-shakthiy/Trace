"""Dynamic GitHub rate-limit control for deep ingestion (architecture §3).

TRACE never assumes a budget. Every response updates the token's budget
state from GitHub's ``x-ratelimit-*`` headers, and every deep request must be
permitted by that state first:

* a **reserve** of ``reserve_fraction`` x the *observed* limit is kept free
  for the user's other tools (40% by default); deep work pauses at it;
* **other consumers** of the same budget are detected as an external drain
  (remaining falling faster than TRACE's own requests explain) and their
  projected use until the reset is subtracted from the headroom;
* the remaining headroom is **spread** over the time left to the reset, one
  request at a time (no concurrency); a paced wait longer than
  ``max_paced_wait`` is not slept through but raised as a pause, and one
  that would run past the end of the job's time slice ends the slice, so a
  job never holds a worker (or runs into its timeout) while waiting;
* **limit responses** (primary, secondary, ``Retry-After``) pause the job:
  no further request is sent with the token until the pause ends;
* **no headers** (proxy, unusual response): conservative pacing, and a pause
  after a bounded number of unobserved requests.

A pause is raised as ``RatePause``; the job runner persists it as
``sync_jobs.not_before`` and the recovery sweep resumes the job.

The clock and sleep are injectable so tests drive time deterministically.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

PAUSE_BUDGET_RESERVE = "budget_reserve"
PAUSE_PRIMARY_LIMIT = "primary_limit"
PAUSE_SECONDARY_LIMIT = "secondary_limit"
PAUSE_RETRY_AFTER = "retry_after"
PAUSE_UNOBSERVED = "unobserved_budget"
PAUSE_PACED_WAIT = "paced_wait"

MIN_LIMIT_PAUSE_SECONDS = 60.0
MAX_SECONDARY_PAUSE_SECONDS = 900.0
SECONDARY_RESET_AFTER_SUCCESSES = 10


class SliceEnd(Exception):  # noqa: N818 - control flow
    """The job's time slice is used up; the job re-queues and resumes."""


class RatePause(Exception):  # noqa: N818 - a control-flow signal, not an error
    """Deep work must stop sending requests with this token until resume_at."""

    def __init__(
        self,
        resume_at: float,
        reason: str,
        *,
        limit: int | None = None,
        remaining: int | None = None,
        reset_at: float | None = None,
    ) -> None:
        super().__init__(f"{reason} until {resume_at:.0f}")
        self.resume_at = resume_at
        self.reason = reason
        self.limit = limit
        self.remaining = remaining
        self.reset_at = reset_at

    @property
    def resume_datetime(self) -> datetime:
        return datetime.fromtimestamp(self.resume_at, tz=UTC)

    @property
    def reset_datetime(self) -> datetime | None:
        if self.reset_at is None:
            return None
        return datetime.fromtimestamp(self.reset_at, tz=UTC)


@dataclass(frozen=True)
class BudgetPolicy:
    reserve_fraction: float = 0.40
    min_interval: float = 0.25
    unobserved_interval: float = 2.0
    unobserved_max_requests: int = 200
    unobserved_pause: float = 900.0
    # Longest paced wait slept in-process; longer waits become a RatePause.
    max_paced_wait: float = 30.0

    @classmethod
    def from_settings(cls, settings) -> BudgetPolicy:
        return cls(
            reserve_fraction=settings.deep_rate_limit_reserve_fraction,
            min_interval=settings.deep_min_request_interval_seconds,
            unobserved_interval=settings.deep_unobserved_interval_seconds,
            unobserved_max_requests=settings.deep_unobserved_max_requests,
            unobserved_pause=settings.deep_unobserved_pause_seconds,
            max_paced_wait=settings.deep_max_paced_wait_seconds,
        )


def _int_header(headers: Mapping[str, str], name: str) -> int | None:
    value = headers.get(name)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


class RateBudget:
    """Budget state of one token, as observed from GitHub's responses."""

    def __init__(
        self,
        policy: BudgetPolicy,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = lambda: random.uniform(1.0, 5.0),
    ) -> None:
        self.policy = policy
        self._clock = clock
        self._sleep = sleep
        self._jitter = jitter
        self.limit: int | None = None
        self.remaining: int | None = None
        self.reset_at: float | None = None
        self.observed_at: float | None = None
        # TRACE's own requests since the last header reading.
        self.sent_since_observation = 0
        # Other consumers' use, requests per second (estimated).
        self.external_drain_rate = 0.0
        self.unobserved_requests = 0
        self.secondary_strikes = 0
        self.successes_since_secondary = 0
        # The paced interval runs from here: the last request sent, or the
        # moment a paced wait was turned into a pause (so resuming at that
        # pause's end sends at once instead of waiting a fresh interval).
        self.pacing_anchor: float | None = None

    # --- observation ------------------------------------------------------

    def observe(self, headers: Mapping[str, str]) -> bool:
        """Update from a response's headers; False when none were present."""
        resource = headers.get("x-ratelimit-resource")
        if resource is not None and resource != "core":
            # Another bucket (search, graphql, ...): not the deep budget.
            return False
        limit = _int_header(headers, "x-ratelimit-limit")
        remaining = _int_header(headers, "x-ratelimit-remaining")
        reset = _int_header(headers, "x-ratelimit-reset")
        if limit is None or remaining is None or reset is None:
            self.unobserved_requests += 1
            return False
        self.set_state(limit=limit, remaining=remaining, reset_at=float(reset))
        return True

    def set_state(self, *, limit: int, remaining: int, reset_at: float) -> None:
        now = self._clock()
        if (
            self.remaining is not None
            and self.reset_at == reset_at
            and self.observed_at is not None
        ):
            expected = self.remaining - self.sent_since_observation
            drained = expected - remaining
            elapsed = now - self.observed_at
            if drained > 0 and elapsed > 0:
                self.external_drain_rate = drained / elapsed
            elif drained <= 0:
                self.external_drain_rate = 0.0
        else:
            # New window (or first reading): no drain estimate carries over.
            self.external_drain_rate = 0.0
        self.limit = limit
        self.remaining = remaining
        self.reset_at = reset_at
        self.observed_at = now
        self.sent_since_observation = 0
        self.unobserved_requests = 0

    def note_success(self) -> None:
        self.successes_since_secondary += 1
        if self.successes_since_secondary >= SECONDARY_RESET_AFTER_SUCCESSES:
            self.secondary_strikes = 0

    # --- decision ---------------------------------------------------------

    def _pause(self, resume_at: float, reason: str) -> RatePause:
        return RatePause(
            resume_at,
            reason,
            limit=self.limit,
            remaining=self.remaining,
            reset_at=self.reset_at,
        )

    def check(self) -> float:
        """Seconds to wait before the next request, or raise RatePause."""
        now = self._clock()
        if self.limit is None or self.remaining is None or self.reset_at is None:
            if self.unobserved_requests >= self.policy.unobserved_max_requests:
                raise self._pause(now + self.policy.unobserved_pause, PAUSE_UNOBSERVED)
            return self.policy.unobserved_interval
        if self.reset_at <= now:
            # The window has reset since the last reading: the next response
            # brings fresh numbers. One paced request is safe.
            return self.policy.min_interval
        reserve = math.ceil(self.policy.reserve_fraction * self.limit)
        headroom = self.remaining - self.sent_since_observation - reserve
        time_left = max(self.reset_at - now, 1.0)
        if headroom <= 0:
            raise self._pause(self.reset_at + self._jitter(), PAUSE_BUDGET_RESERVE)
        if self.external_drain_rate > 0:
            headroom -= self.external_drain_rate * time_left
            if headroom <= 0:
                raise self._pause(self.reset_at + self._jitter(), PAUSE_BUDGET_RESERVE)
        return max(self.policy.min_interval, time_left / headroom)

    async def acquire(self, *, max_wait: float | None = None) -> None:
        """Wait the paced interval, then account one request as sent.

        A wait longer than the policy's ``max_paced_wait`` raises
        ``RatePause`` resuming when the wait would have ended (persisted as
        the job's ``not_before``) instead of sleeping. ``max_wait`` is the
        time left in the caller's slice: a shorter wait that would still run
        past it raises ``SliceEnd`` (the job re-queues at once). Nothing is
        counted unless the request may be sent now; a cancelled sleep counts
        nothing either.
        """
        interval = self.check()
        now = self._clock()
        anchor = self.pacing_anchor
        wait = interval if anchor is None else max(anchor + interval - now, 0.0)
        if wait > self.policy.max_paced_wait:
            if anchor is None:
                self.pacing_anchor = now
            raise self._pause(now + wait, PAUSE_PACED_WAIT)
        if max_wait is not None and wait > max(max_wait, 0.0):
            raise SliceEnd()
        if wait > 0:
            await self._sleep(wait)
        self.sent_since_observation += 1
        self.pacing_anchor = self._clock()

    def pause_for_limit(
        self, status: int, headers: Mapping[str, str], message: str
    ) -> RatePause:
        """The pause a 403/429 limit response requires (architecture §3.4)."""
        now = self._clock()
        self.observe(headers)
        retry_after = headers.get("retry-after")
        if retry_after is not None:
            try:
                seconds = max(float(retry_after), 0.0)
            except ValueError:
                seconds = 0.0
            return self._pause(
                now + max(seconds, MIN_LIMIT_PAUSE_SECONDS), PAUSE_RETRY_AFTER
            )
        if headers.get("x-ratelimit-remaining") == "0":
            reset = _int_header(headers, "x-ratelimit-reset")
            resume = float(reset) if reset is not None else now
            return self._pause(
                max(resume, now + 1.0) + self._jitter(), PAUSE_PRIMARY_LIMIT
            )
        # Secondary limit without Retry-After: at least 60 s, doubling.
        wait = min(
            MIN_LIMIT_PAUSE_SECONDS * (2**self.secondary_strikes),
            MAX_SECONDARY_PAUSE_SECONDS,
        )
        self.secondary_strikes += 1
        self.successes_since_secondary = 0
        return self._pause(now + wait, PAUSE_SECONDARY_LIMIT)


class BudgetRegistry:
    """One RateBudget per token in this process (keyed by a digest)."""

    def __init__(self, policy: BudgetPolicy, **budget_kwargs) -> None:
        self._policy = policy
        self._kwargs = budget_kwargs
        self._budgets: dict[str, RateBudget] = {}

    def for_token(self, token: str) -> RateBudget:
        key = hashlib.sha256(token.encode()).hexdigest()
        budget = self._budgets.get(key)
        if budget is None:
            budget = RateBudget(self._policy, **self._kwargs)
            self._budgets[key] = budget
        return budget
