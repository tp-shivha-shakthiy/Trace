"""Commit coverage of one repository, answered from stored records (§9).

Three separate questions, each ``True`` / ``False`` / ``None`` (unknown):

* ``pass_complete``: did the latest pass do everything it set out to do?
* ``window_complete``: is the active window, as of the last listing
  (``as_of`` = ``commits_resolved_to``), entirely covered by ``ingested``
  intervals, with every commit in it complete (detail fetched, files
  complete or not applicable, message not truncated)?
* ``history_complete``: the same from the repository's creation. With a
  365-day initial window this is ``False`` for any older repository.

The predicate is an allow-list: every condition must hold affirmatively.
Unknown inputs give ``None``; any failure gives ``False`` with reasons
grouped as ``pending`` (TRACE will finish it), ``excluded`` (TRACE policy
or budget left it out) and ``unavailable`` (GitHub could not provide it),
plus ``not_attempted`` for time no interval covers. Retained rows never
count as coverage on their own.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    COVERAGE_EXCLUDED_BY_CAP,
    COVERAGE_INGESTED,
    COVERAGE_UNAVAILABLE,
    DETAIL_FETCHED,
    DETAIL_PENDING,
    DETAIL_UNAVAILABLE,
    FILES_COMPLETE,
    FILES_EXCLUDED,
    FILES_NOT_APPLICABLE,
    FILES_PENDING,
    FILES_UNAVAILABLE,
    PARSE_PARSED,
    PARSE_PRESENCE_ONLY,
    REVIEWS_PENDING,
    REVIEWS_UNAVAILABLE,
    Commit,
    IngestionCoverageInterval,
    PullRequest,
    Repository,
    RepositoryManifest,
    RepositorySyncState,
)
from app.services.deep.commits import FILES_REASON_NOT_ENABLED, STREAM_COMMITS


def _empty_reasons() -> dict[str, list[str]]:
    return {"pending": [], "excluded": [], "unavailable": [], "not_attempted": []}


async def _range_assessment(
    session: AsyncSession,
    owner_id: int,
    repository_id: int,
    start: datetime,
    end: datetime,
    reasons: dict[str, list[str]],
) -> bool:
    """True when [start, end) is fully covered and every row in it complete."""
    ok = True
    intervals = list(
        await session.scalars(
            select(IngestionCoverageInterval)
            .where(
                IngestionCoverageInterval.owner_id == owner_id,
                IngestionCoverageInterval.repository_id == repository_id,
                IngestionCoverageInterval.stream == STREAM_COMMITS,
                IngestionCoverageInterval.range_end > start,
                IngestionCoverageInterval.range_start < end,
            )
            .order_by(IngestionCoverageInterval.range_start)
        )
    )
    cursor = start
    for interval in intervals:
        if interval.range_start > cursor:
            reasons["not_attempted"].append(
                f"commits: {cursor.isoformat()}..{interval.range_start.isoformat()}"
            )
            ok = False
        span = (
            f"{max(interval.range_start, start).isoformat()}.."
            f"{min(interval.range_end, end).isoformat()}"
        )
        if interval.status == COVERAGE_EXCLUDED_BY_CAP:
            count = (
                f"{interval.excluded_count} commits"
                if interval.excluded_count is not None
                else "count unknown"
            )
            reasons["excluded"].append(f"commits: excluded_by_cap {span} ({count})")
            ok = False
        elif interval.status == COVERAGE_UNAVAILABLE:
            reasons["unavailable"].append(f"commits: {interval.reason} {span}")
            ok = False
        cursor = max(cursor, interval.range_end)
    if cursor < end:
        reasons["not_attempted"].append(
            f"commits: {cursor.isoformat()}..{end.isoformat()}"
        )
        ok = False

    in_range = (
        Commit.owner_id == owner_id,
        Commit.repository_id == repository_id,
        Commit.committed_at >= start,
        Commit.committed_at < end,
    )
    counts = (
        await session.execute(
            select(
                func.count().filter(Commit.detail_status == DETAIL_PENDING),
                func.count().filter(Commit.detail_status == DETAIL_UNAVAILABLE),
                func.count().filter(
                    Commit.detail_status == DETAIL_FETCHED,
                    Commit.files_status == FILES_PENDING,
                    Commit.files_status_reason == FILES_REASON_NOT_ENABLED,
                ),
                func.count().filter(
                    Commit.files_status == FILES_PENDING,
                    Commit.detail_status == DETAIL_FETCHED,
                    func.coalesce(Commit.files_status_reason, "")
                    != FILES_REASON_NOT_ENABLED,
                ),
                func.count().filter(Commit.files_status == FILES_EXCLUDED),
                func.count().filter(
                    Commit.files_status == FILES_UNAVAILABLE,
                    Commit.detail_status == DETAIL_FETCHED,
                ),
                func.count().filter(Commit.message_truncated.is_(True)),
            ).where(*in_range)
        )
    ).one()
    (
        detail_pending,
        detail_unavailable,
        files_not_enabled,
        files_pending,
        files_excluded,
        files_unavailable,
        truncated,
    ) = counts
    if detail_pending:
        reasons["pending"].append(f"details: {detail_pending} commits")
    if files_not_enabled:
        reasons["pending"].append(
            f"files: {files_not_enabled} commits (file ingestion not enabled yet)"
        )
    if files_pending:
        reasons["pending"].append(f"files: {files_pending} commits")
    if files_excluded:
        reasons["excluded"].append(f"files: {files_excluded} commits")
    if truncated:
        reasons["excluded"].append(f"messages: {truncated} commits truncated at 8 KB")
    if detail_unavailable:
        reasons["unavailable"].append(f"details: {detail_unavailable} commits")
    if files_unavailable:
        reasons["unavailable"].append(f"files: {files_unavailable} commits")
    if any(counts):
        ok = False
    return ok


async def repository_commit_coverage(
    session: AsyncSession,
    *,
    owner_id: int,
    repository_id: int,
    history_days: int,
) -> dict:
    state = await session.scalar(
        select(RepositorySyncState).where(
            RepositorySyncState.owner_id == owner_id,
            RepositorySyncState.repository_id == repository_id,
        )
    )
    repository = await session.scalar(
        select(Repository).where(
            Repository.id == repository_id, Repository.owner_id == owner_id
        )
    )
    summary = await _history_summary(
        session, owner_id, repository_id, history_days, state
    )
    if state is None or repository is None or state.commits_resolved_to is None:
        return {
            "as_of": None,
            "pass_complete": None,
            "window_complete": None,
            "history_complete": None,
            "reasons": _empty_reasons(),
            "history": summary,
        }

    as_of = state.commits_resolved_to
    window_start = as_of - timedelta(days=history_days)
    window_reasons = _empty_reasons()
    window_ok = await _range_assessment(
        session, owner_id, repository_id, window_start, as_of, window_reasons
    )

    if repository.github_created_at is None:
        history: bool | None = None
    elif repository.github_created_at >= window_start:
        history = window_ok
    else:
        history_reasons = _empty_reasons()
        history = await _range_assessment(
            session,
            owner_id,
            repository_id,
            repository.github_created_at,
            as_of,
            history_reasons,
        )

    pass_complete = state.last_pass_complete
    pulls = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(PullRequest.reviews_status == REVIEWS_PENDING),
                func.count().filter(PullRequest.reviews_status == REVIEWS_UNAVAILABLE),
            ).where(
                PullRequest.owner_id == owner_id,
                PullRequest.repository_id == repository_id,
            )
        )
    ).one()
    manifests = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(
                    RepositoryManifest.parse_status.not_in(
                        (PARSE_PARSED, PARSE_PRESENCE_ONLY)
                    )
                ),
            ).where(
                RepositoryManifest.owner_id == owner_id,
                RepositoryManifest.repository_id == repository_id,
                RepositoryManifest.is_current.is_(True),
            )
        )
    ).one()
    return {
        "as_of": as_of,
        "pass_complete": pass_complete,
        "window_complete": window_ok,
        "history_complete": history,
        "reasons": window_reasons,
        "status": state.commits_status,
        "selection_status": state.selection_status,
        "history": summary,
        # The pull-request stream (counts toward pass_complete).
        "pulls": {
            "status": state.pulls_status,
            "listing_complete": state.pulls_listing_complete,
            "updated_through": state.pulls_cursor_updated_at,
            "retained": pulls[0],
            "reviews_pending": pulls[1],
            "reviews_unavailable": pulls[2],
        },
        # The manifest stream (counts toward pass_complete).
        "manifests": {
            "status": state.manifests_status,
            "head_sha": state.manifests_head_sha,
            "partial_reason": state.manifests_coverage_reason,
            "current": manifests[0],
            "not_parsed": manifests[1],
        },
    }


async def _history_summary(
    session: AsyncSession,
    owner_id: int,
    repository_id: int,
    history_days: int,
    state: RepositorySyncState | None,
) -> dict:
    """Retained-record summary: always reported, never collapsed to a flag."""
    as_of = state.commits_resolved_to if state is not None else None
    window_start = as_of - timedelta(days=history_days) if as_of else None
    row = (
        await session.execute(
            select(
                func.count(),
                func.min(Commit.committed_at),
                func.max(Commit.committed_at),
                func.count().filter(
                    Commit.committed_at < window_start
                    if window_start is not None
                    else False
                ),
                func.sum(case((Commit.files_status == FILES_PENDING, 1), else_=0)),
                func.sum(case((Commit.files_status == FILES_EXCLUDED, 1), else_=0)),
                func.sum(case((Commit.files_status == FILES_UNAVAILABLE, 1), else_=0)),
                func.sum(
                    case(
                        (
                            Commit.files_status.in_(
                                (FILES_COMPLETE, FILES_NOT_APPLICABLE)
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
            ).where(Commit.owner_id == owner_id, Commit.repository_id == repository_id)
        )
    ).one()
    gaps = [
        {
            "start": g.range_start,
            "end": g.range_end,
            "status": g.status,
            "excluded_count": g.excluded_count,
            "reason": g.reason,
        }
        for g in await session.scalars(
            select(IngestionCoverageInterval)
            .where(
                IngestionCoverageInterval.owner_id == owner_id,
                IngestionCoverageInterval.repository_id == repository_id,
                IngestionCoverageInterval.stream == STREAM_COMMITS,
                IngestionCoverageInterval.status != COVERAGE_INGESTED,
            )
            .order_by(IngestionCoverageInterval.range_start)
        )
    ]
    return {
        "retained_commits": row[0],
        "retained_oldest_committed_at": row[1],
        "retained_newest_committed_at": row[2],
        "outside_window_retained": row[3],
        "files_pending_objects": int(row[4] or 0),
        "files_excluded_objects": int(row[5] or 0),
        "files_unavailable_objects": int(row[6] or 0),
        "files_complete_objects": int(row[7] or 0),
        "resolved_from": state.commits_resolved_from if state else None,
        "resolved_to": as_of,
        "gaps": gaps,
    }
