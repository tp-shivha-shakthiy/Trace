"""One log line per deep-sync slice: what the code scanner did (M2.10).

Production shows warnings only and nothing else reports the scanner's times, so
this is how an operator sees whether a limit was reached. Used only while
``CODE_SIGNALS_ENABLED`` is true. The counters observe the scan and never
decide anything about it.

The line holds numbers and the fixed words below. The counters are never given
a path, patch, repository, account, token, commit or error text.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any

from app.services.deep.code_signals import (
    STATUS_EXTRACTED,
    STATUS_FAILED,
    STATUS_INCOMPLETE,
    STATUS_NO_PATCH,
    STATUS_OVERSIZED,
)

EVENT = "code_signals_scan"
EVENT_VERSION = 1
LOGGER_NAME = "trace.scan_summary"

logger = logging.getLogger(LOGGER_NAME)
_fallback = logging.getLogger("trace.deep.signals")

# ``avg_commit_ms`` above which an operator must act.
COMMIT_AVERAGE_SECONDS = 0.250

# How a slice ended. Beside these: the service's completed, sliced, paused.
OUTCOME_INTERRUPTED = "interrupted"
OUTCOME_ERROR = "error"

# ``sync_jobs.signals_stopped_reason`` -> why scanning stopped.
STOPPED_BUDGET = "budget_exhausted"
STOPPED_SLOW_FILE = "slow_file"
STOPPED_UNFINISHED = "unfinished"
STOPS = {
    "job_budget": STOPPED_BUDGET,
    "slow_file": STOPPED_SLOW_FILE,
    "unfinished_scan": STOPPED_UNFINISHED,
}

SCANNED, UNREADABLE, FAILED = "scanned", "unreadable", "failed"
# What the scanner returned -> the one count it goes to. ``budget_skipped`` is
# stored for a file the scanner was not given: skipped or unfinished here.
RETURNED = {
    STATUS_EXTRACTED: SCANNED,
    STATUS_NO_PATCH: UNREADABLE,
    STATUS_INCOMPLETE: UNREADABLE,
    STATUS_OVERSIZED: UNREADABLE,
    STATUS_FAILED: FAILED,
}

SKIP_COMMIT_SIZE = "commit_size"
SKIP_COMMIT_TIME = "commit_time"
SKIP_JOB_STOPPED = "job_stopped"
SKIP_SLICE_TIME = "slice_time"
SKIPS = (SKIP_COMMIT_SIZE, SKIP_COMMIT_TIME, SKIP_JOB_STOPPED, SKIP_SLICE_TIME)

STAGES = ("scan", "budget", "save", "compare")

RESULT_NORMAL = "normal"
RESULT_BUDGET = "budget_exhausted"
RESULT_INTERRUPTED = "interrupted"
RESULT_BREACH = "limit_breach"
RESULT_FAILURE = "failure"


class ScanCounts:
    """What one slice scanned. Every eligible file ends in one count:

    eligible = scanned + unreadable + failed + skipped + unfinished
    """

    def __init__(self) -> None:
        self.commits = dict.fromkeys(
            ("eligible", SCANNED, UNREADABLE, "skipped", "unfinished"), 0
        )
        self.files = dict.fromkeys(
            ("eligible", "attempted", *RETURNED.values(), "skipped", "unfinished"), 0
        )
        self.skipped_by = dict.fromkeys(SKIPS, 0)
        self.errors = dict.fromkeys(STAGES, 0)
        self.scan_seconds = 0.0
        self.slowest_file_seconds = 0.0
        self.scan_stop: str | None = None
        self.stopped_here = False
        # True from before the budget is reserved until it is corrected.
        self.charging = False
        self._commit_seconds = 0.0  # of every commit but the unfinished
        self._left = 0  # files of the commit in hand without a result

    @contextmanager
    def commit(self, files: int) -> Iterator[None]:
        """One commit's scan. Files left without a result are unfinished.

        Scanned: a file of it was extracted. Unreadable: none of those given to
        the scanner was. Skipped: none was given.
        """
        self.commits["eligible"] += 1
        self.files["eligible"] += files
        self._left = files
        attempted, scanned = self.files["attempted"], self.files[SCANNED]
        seconds = self.scan_seconds
        ended = "unfinished"
        try:
            yield
            if self.files[SCANNED] > scanned:
                ended = SCANNED
            elif self.files["attempted"] > attempted:
                ended = UNREADABLE
            else:
                ended = "skipped"
        finally:
            self.commits[ended] += 1
            if ended != "unfinished":
                self._commit_seconds += self.scan_seconds - seconds
            self.files["unfinished"] += self._left
            self._left = 0

    def attempt(self) -> None:
        self.files["attempted"] += 1

    def returned(self, status: str, seconds: float) -> None:
        self.files[RETURNED.get(status, UNREADABLE)] += 1
        self._left -= 1
        self.scan_seconds += seconds
        self.slowest_file_seconds = max(self.slowest_file_seconds, seconds)

    def skip(self, reason: str) -> None:
        self._skip(reason, 1)

    def skip_rest(self, reason: str) -> None:
        self._skip(reason, self._left)

    def _skip(self, reason: str, files: int) -> None:
        self.files["skipped"] += files
        self.skipped_by[reason] += files
        self._left -= files

    def stopped(self, reason: str, *, here: bool) -> None:
        """Scanning ended for the job; ``here``: because of this slice. The
        first reason counts: later ones only find it stopped."""
        if self.scan_stop is None:
            self.scan_stop, self.stopped_here = STOPS.get(reason, reason), here

    def failed(self, stage: str) -> None:
        self.errors[stage] += 1

    # ---------------------------------------------------------------- event

    def _average(self) -> float | None:
        """Scanning time of all completed commits, for each scanned one.

        Made to detect a breach, not the mean time of a successful scan: work
        that extracted nothing adds its time but no commit, so it can only
        raise the figure.
        """
        commits = self.commits[SCANNED]
        return self._commit_seconds / commits if commits else None

    def _result(self, outcome: str) -> tuple[str, int]:
        average = self._average()
        if outcome == OUTCOME_ERROR or any(self.errors.values()):
            return RESULT_FAILURE, logging.ERROR
        if (self.stopped_here and self.scan_stop == STOPPED_SLOW_FILE) or (
            average is not None and average > COMMIT_AVERAGE_SECONDS
        ):
            return RESULT_BREACH, logging.WARNING
        if outcome == OUTCOME_INTERRUPTED:
            cut = self.stopped_here and self.scan_stop == STOPPED_UNFINISHED
            return RESULT_INTERRUPTED, logging.WARNING if cut else logging.INFO
        if self.scan_stop == STOPPED_BUDGET:
            return RESULT_BUDGET, logging.INFO
        return RESULT_NORMAL, logging.INFO

    def event(self, outcome: str) -> tuple[int, dict[str, Any]]:
        """The log level and the line's fields."""
        if self.charging:
            # Cut off before the charge was corrected: the job keeps all of it.
            self.stopped("unfinished_scan", here=True)
        result, level = self._result(outcome)
        average = self._average()
        return level, {
            "v": EVENT_VERSION,
            "result": result,
            "outcome": outcome,
            "scan_stop": self.scan_stop or "none",
            "stopped_here": self.stopped_here,
            "commits": self.commits,
            "files": self.files,
            "skipped_by": self.skipped_by,
            "scan_ms": _ms(self.scan_seconds),
            "avg_commit_ms": None if average is None else _ms(average),
            "slowest_file_ms": _ms(self.slowest_file_seconds),
            "errors": self.errors,
        }


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


def unfinished_outcome(error: BaseException | None) -> str:
    """How a slice ended that did not end by itself."""
    if isinstance(error, asyncio.CancelledError):
        return OUTCOME_INTERRUPTED
    return OUTCOME_ERROR


def log_summary(counts: ScanCounts, outcome: str) -> None:
    """Log the slice's line. Called while the slice ends, perhaps with an
    error of its own, so nothing here may raise."""
    try:
        level, event = counts.event(outcome)
        logger.log(level, "%s %s", EVENT, json.dumps(event, separators=(",", ":")))
    except Exception as exc:  # noqa: BLE001 - the slice's own end matters more
        with suppress(Exception):
            _fallback.warning("code signals: summary failed (%s)", type(exc).__name__)


# ------------------------------------------------------------------ output

_handler: logging.Handler | None = None
_users = 0


def install_output() -> None:
    """Let the summary's INFO lines through, and no other logger's.

    Python's default output shows warnings only. Several apps in one process
    share one handler, so that no line is written twice.
    """
    global _handler, _users
    _users += 1
    if _handler is None:
        _handler = logging.StreamHandler()
        _handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logger.addHandler(_handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False


def remove_output() -> None:
    """Undo ``install_output`` when its last user has gone."""
    global _handler, _users
    if _handler is None:
        return
    _users -= 1
    if _users:
        return
    logger.removeHandler(_handler)
    _handler.close()
    _handler = None
    logger.setLevel(logging.NOTSET)
    logger.propagate = True
