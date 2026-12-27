"""How far deep sync got: the job's state, and coverage per repository stream."""

from __future__ import annotations

from typing import Any

from app.models import (
    FILES_COMPLETE,
    FILES_EXCLUDED,
    FILES_NOT_APPLICABLE,
    FILES_PENDING,
    FILES_UNAVAILABLE,
    PARSE_PARSED,
    PARSE_PRESENCE_ONLY,
    REVIEWS_COMPLETE,
    REVIEWS_PENDING,
    REVIEWS_UNAVAILABLE,
    PullRequest,
    SyncJob,
)
from app.services.assessment.records import CommitRec, ManifestRec, RepoRec

SYNC_NONE = "none"
SYNC_QUEUED = "queued"
SYNC_PAUSED = "paused"
SYNC_RUNNING = "running"
SYNC_SUCCEEDED = "succeeded"
SYNC_INTERRUPTED = "interrupted"
SYNC_FAILED = "failed"


def sync_state(job: SyncJob | None) -> dict[str, Any]:
    """The latest deep job, read from ``sync_jobs`` (no error text exposed).

    ``provisional`` is false only for a job that succeeded *and* reported
    ``deep_incomplete = false``; anything else, including an unknown
    ``deep_incomplete``, keeps the assessment provisional.
    """
    from app.services.jobs import INTERRUPTED_MESSAGE

    if job is None:
        return {
            "state": SYNC_NONE,
            "job_id": None,
            "created_at": None,
            "finished_at": None,
            "deep_incomplete": None,
            "paused_reason": None,
            "provisional": True,
        }
    if job.status == "queued":
        state = (
            SYNC_PAUSED
            if job.not_before is not None or job.paused_reason is not None
            else SYNC_QUEUED
        )
    elif job.status == "running":
        state = SYNC_RUNNING
    elif job.status == "succeeded":
        state = SYNC_SUCCEEDED
    elif job.error_message == INTERRUPTED_MESSAGE:
        state = SYNC_INTERRUPTED
    else:
        state = SYNC_FAILED
    return {
        "state": state,
        "job_id": job.id,
        "created_at": job.created_at,
        "finished_at": job.finished_at,
        "deep_incomplete": job.deep_incomplete,
        "paused_reason": job.paused_reason if state == SYNC_PAUSED else None,
        "provisional": not (state == SYNC_SUCCEEDED and job.deep_incomplete is False),
    }


COVERAGE_SYNCED = "synced"
COVERAGE_NOT_INVENTORIED = "not_inventoried"
COVERAGE_EXCLUDED_BY_CAP = "excluded_by_cap"
COVERAGE_OUTSIDE_WINDOW = "outside_window"
COVERAGE_NOT_SYNCED = "not_synced"
COVERAGE_UNAVAILABLE = "unavailable"
# Why a repository has no deep-sync coverage, as one caveat (no stream list).
COVERAGE_STATE_ISSUES = {
    COVERAGE_NOT_INVENTORIED: (
        "Not yet part of a deep-sync inventory, so none of its records are "
        "covered."
    ),
    COVERAGE_EXCLUDED_BY_CAP: (
        "Not selected in the latest deep-sync inventory: left out by the "
        "repository-selection cap. Records from earlier syncs, if any, are kept "
        "but not updated."
    ),
    COVERAGE_OUTSIDE_WINDOW: (
        "Not selected in the latest deep-sync inventory: no push within the "
        "sync window. Records from earlier syncs, if any, are kept but not "
        "updated."
    ),
    COVERAGE_NOT_SYNCED: (
        "Selected for deep sync, but no pass has covered its commits yet."
    ),
}


def coverage_state(state: Any | None) -> str:
    """How far deep sync got with one repository, from repository_sync_state.

    Only ``synced`` (a commit range has been resolved) counts as deep-sync
    coverage. Selection says whether the latest inventory picked it.
    """
    if state is None or state.selection_status is None:
        return COVERAGE_NOT_INVENTORIED
    if state.selection_status == "excluded_limit":
        return COVERAGE_EXCLUDED_BY_CAP
    if state.selection_status == "ineligible_window":
        return COVERAGE_OUTSIDE_WINDOW
    if state.commits_resolved_to is not None:
        return COVERAGE_SYNCED
    if state.commits_status == "never":
        return COVERAGE_NOT_SYNCED
    return COVERAGE_UNAVAILABLE


def stream_coverage(
    repo: RepoRec,
    commit_cov: dict[str, Any],
    commits: list[CommitRec],
    pulls: list[PullRequest],
    manifests: list[ManifestRec],
    state: Any | None = None,
) -> dict[str, Any]:
    """Coverage of one repository, one block per stream, never merged.

    Selection and stream statuses come from the repository's sync-state row
    (``repository_commit_coverage`` omits them for a repository whose commit
    range was never resolved).
    """
    files_counts = {
        s: 0
        for s in (
            FILES_COMPLETE,
            FILES_NOT_APPLICABLE,
            FILES_PENDING,
            FILES_EXCLUDED,
            FILES_UNAVAILABLE,
        )
    }
    for c in commits:
        if c.files_status in files_counts:
            files_counts[c.files_status] += 1
    reviews_counts = {REVIEWS_COMPLETE: 0, REVIEWS_PENDING: 0, REVIEWS_UNAVAILABLE: 0}
    for p in pulls:
        if p.reviews_status in reviews_counts:
            reviews_counts[p.reviews_status] += 1
    pulls_block = commit_cov.get("pulls") or {}
    manifests_block = commit_cov.get("manifests") or {}
    if state is not None:
        selection = state.selection_status
        commits_status = state.commits_status
        pulls_status = state.pulls_status
        listing_complete = state.pulls_listing_complete
        updated_through = state.pulls_cursor_updated_at
        manifests_status = state.manifests_status
        partial_reason = state.manifests_coverage_reason
    else:
        selection = commit_cov.get("selection_status")
        commits_status = commit_cov.get("status")
        pulls_status = pulls_block.get("status")
        listing_complete = pulls_block.get("listing_complete")
        updated_through = pulls_block.get("updated_through")
        manifests_status = manifests_block.get("status")
        partial_reason = manifests_block.get("partial_reason")
    presence_only = sorted(
        {m.manifest_type for m in manifests if m.parse_status == PARSE_PRESENCE_ONLY}
    )
    not_parsed = sorted(
        {
            f"{m.path} ({m.parse_status})"
            for m in manifests
            if m.parse_status not in (PARSE_PARSED, PARSE_PRESENCE_ONLY)
        }
    )
    return {
        "repository": repo.full_name,
        "selection_status": selection,
        "coverage_state": coverage_state(state),
        "commits": {
            "status": commits_status,
            "as_of": commit_cov.get("as_of"),
            "resolved_from": (commit_cov.get("history") or {}).get("resolved_from"),
            "pass_complete": commit_cov.get("pass_complete"),
            "window_complete": commit_cov.get("window_complete"),
            "history_complete": commit_cov.get("history_complete"),
            "reasons": commit_cov.get("reasons"),
            "retained": len(commits),
        },
        "changed_files": {
            "commits_by_files_status": files_counts,
        },
        "pulls": {
            "status": pulls_status,
            "listing_complete": listing_complete,
            "updated_through": updated_through,
            "retained": len(pulls),
            "note": (
                "Pull-request listing records no time intervals; completeness "
                "is the last listing's status only."
            ),
        },
        "reviews": {"pulls_by_reviews_status": reviews_counts},
        "manifests": {
            "status": manifests_status,
            "partial_reason": partial_reason,
            "current": len(manifests),
            "not_parsed": not_parsed,
            "presence_only_types": presence_only,
        },
    }


def stream_issues(cov: dict[str, Any]) -> list[dict[str, str]]:
    """Caveats of one repository's coverage, each tagged with its stream."""
    repo = cov["repository"]
    out: list[dict[str, str]] = []

    def add(stream: str, issue: str) -> None:
        out.append({"stream": stream, "repository": repo, "issue": issue})

    state = cov.get("coverage_state", COVERAGE_SYNCED)
    if state in COVERAGE_STATE_ISSUES:
        # One caveat for the whole repository; its streams were never synced,
        # so per-stream statuses would only repeat that.
        add("commits", COVERAGE_STATE_ISSUES[state])
        return out

    c = cov["commits"]
    if c["window_complete"] is None:
        add("commits", "Commit coverage of the active window is unknown.")
    elif c["window_complete"] is False:
        reasons = c.get("reasons") or {}
        detail = "; ".join(
            f"{group}: {', '.join(items)}"
            for group, items in sorted(reasons.items())
            if items
        )
        add("commits", f"Commit window not fully covered ({detail}).")
    if c["status"] not in (None, "ok"):
        add("commits", f"Commit stream status: {_status_text(c['status'])}.")
    f = cov["changed_files"]["commits_by_files_status"]
    missing = f[FILES_PENDING] + f[FILES_EXCLUDED] + f[FILES_UNAVAILABLE]
    if missing:
        add(
            "changed_files",
            f"{missing} commit(s) without a complete changed-file list "
            f"(pending {f[FILES_PENDING]}, excluded {f[FILES_EXCLUDED]}, "
            f"unavailable {f[FILES_UNAVAILABLE]}).",
        )
    p = cov["pulls"]
    if p["status"] != "ok":
        add("pulls", f"Pull-request stream status: {_status_text(p['status'])}.")
    elif p["listing_complete"] is not True:
        add("pulls", "The last pull-request listing did not complete.")
    r = cov["reviews"]["pulls_by_reviews_status"]
    if r[REVIEWS_PENDING] or r[REVIEWS_UNAVAILABLE]:
        add(
            "reviews",
            f"Reviews not fetched for {r[REVIEWS_PENDING]} pull request(s) "
            f"(pending) and unavailable for {r[REVIEWS_UNAVAILABLE]}.",
        )
    m = cov["manifests"]
    if m["status"] != "ok":
        add("manifests", f"Manifest stream status: {_status_text(m['status'])}.")
    if m["partial_reason"]:
        add("manifests", f"Manifests only partly covered: {m['partial_reason']}.")
    if m["not_parsed"]:
        add("manifests", f"Not parsed: {', '.join(m['not_parsed'])}.")
    if m["presence_only_types"]:
        add(
            "manifests",
            "Dependencies not read for: "
            f"{', '.join(m['presence_only_types'])} (recorded as present only).",
        )
    return out


def _status_text(status: str | None) -> str:
    if status is None or status == "never":
        return "not synced yet"
    return status
