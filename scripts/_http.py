"""HTTP helpers shared by the release scripts: bounded retries, strict JSON.

Transient failures (network errors and timeouts, HTTP 429, HTTP 5xx) are
retried until a deadline, honouring ``Retry-After`` when the server sends it.
Any other 4xx is permanent and fails at once. Responses must be JSON objects;
anything else becomes a :class:`ReleaseError` with a clear message.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

MAX_BACKOFF_SECONDS = 30.0
MAX_RETRY_AFTER_SECONDS = 300.0
ERROR_BODY_LIMIT = 500


class ReleaseError(Exception):
    """A release step failed; the message says why. Nothing is retried after."""


def is_transient(status_code: int) -> bool:
    return status_code == 429 or status_code >= 500


def retry_after_seconds(
    response: httpx.Response, *, now: Callable[[], datetime] | None = None
) -> float | None:
    """Seconds requested by a ``Retry-After`` header (delta or HTTP date)."""
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        current = now() if now else datetime.now(UTC)
        seconds = (when - current).total_seconds()
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


def backoff_seconds(attempt: int) -> float:
    return min(2.0**attempt, MAX_BACKOFF_SECONDS)


def request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    what: str,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    **kwargs,
) -> httpx.Response:
    """Send a request, retrying transient failures until ``deadline``.

    Returns the first 2xx/3xx response. Raises :class:`ReleaseError` on a
    permanent 4xx, or when the deadline passes while failures continue.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            response = client.request(method, url, **kwargs)
        except httpx.TransportError as exc:  # connect/read errors, timeouts
            reason = f"{type(exc).__name__}: {exc}"
            delay = backoff_seconds(attempt)
        else:
            if is_transient(response.status_code):
                reason = f"HTTP {response.status_code}"
                requested = retry_after_seconds(response)
                delay = requested if requested is not None else backoff_seconds(attempt)
            elif response.status_code >= 400:
                raise ReleaseError(
                    f"{what} failed with HTTP {response.status_code}: "
                    f"{response.text[:ERROR_BODY_LIMIT]}"
                )
            else:
                return response
        remaining = deadline - clock()
        if remaining <= 0:
            raise ReleaseError(
                f"{what} still failing after {attempt} attempt(s): {reason}"
            )
        delay = min(delay, remaining)
        print(f"{what}: {reason}; retrying in {delay:.0f}s", flush=True)
        sleep(delay)


def json_object(response: httpx.Response, *, what: str) -> dict:
    """The response body as a JSON object, or a clear :class:`ReleaseError`."""
    try:
        payload = response.json()
    except ValueError as exc:
        raise ReleaseError(
            f"{what} returned invalid JSON (HTTP {response.status_code}): "
            f"{response.text[:ERROR_BODY_LIMIT]!r}"
        ) from exc
    if not isinstance(payload, dict):
        raise ReleaseError(
            f"{what} returned {type(payload).__name__}, expected a JSON object"
        )
    return payload
