"""How much of a developer's GitHub data a sync covered.

Each sync reads at most ``per_page * max_pages`` repositories and events.
When a page limit stops the fetch while GitHub may hold more, the stored
snapshot must not be presented as the developer's complete data.

The worker records that outcome exactly, from the raw GitHub pages, in
``sync_jobs.repositories_truncated`` / ``events_truncated`` when it marks a
job succeeded (revision 0003). Coverage is read from those columns only;
it is never re-derived from stored counts or the limits configured now, so
duplicates removed from a full last page cannot hide truncation and a
later configuration change cannot rewrite history.

``None`` means unknown: the job has not succeeded (queued, running, failed,
interrupted), or it succeeded before 0003 recorded coverage.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import JOB_KIND_PROFILE, Developer, SyncJob

JOB_SUCCEEDED = "succeeded"


@dataclass(frozen=True)
class IngestionLimits:
    repositories: int
    events: int

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> IngestionLimits:
        settings = settings or get_settings()
        return cls(
            repositories=settings.ingestion_repos_per_page
            * settings.ingestion_repos_max_pages,
            events=settings.ingestion_events_per_page
            * settings.ingestion_events_max_pages,
        )


def job_coverage(job: SyncJob, limits: IngestionLimits) -> dict:
    """Coverage of one job: the recorded flags, or None when unknown.

    ``*_limit`` report the limits configured now (for context); they play no
    part in the flags.
    """
    succeeded = job.status == JOB_SUCCEEDED
    return {
        "repositories_limit": limits.repositories,
        "events_limit": limits.events,
        "repositories_truncated": job.repositories_truncated if succeeded else None,
        "events_truncated": job.events_truncated if succeeded else None,
    }


def _jobs_for(developer: Developer, owner_id: int):
    """Profile jobs one owner ran for one developer.

    Deep (M1.5) jobs are excluded: they do not refresh the profile snapshot,
    so they must never become its "latest attempt".

    ``developer_id`` is only set when a job succeeds, so jobs that never got
    that far are matched by the requested username (GitHub logins are
    case-insensitive).
    """
    return select(SyncJob).where(
        SyncJob.kind == JOB_KIND_PROFILE,
        SyncJob.owner_id == owner_id,
        or_(
            SyncJob.developer_id == developer.id,
            func.lower(SyncJob.developer_username) == developer.username.lower(),
        ),
    )


async def latest_coverage(
    session: AsyncSession,
    *,
    developer: Developer,
    owner_id: int,
    limits: IngestionLimits,
) -> dict | None:
    """Coverage of a profile: its newest successful sync and the latest attempt.

    ``complete`` is True only when the latest attempt is a succeeded,
    untruncated sync. A newer queued, running, failed or interrupted attempt
    makes it False. Returns None when the owner never synced this developer.
    """
    latest = await session.scalar(
        _jobs_for(developer, owner_id)
        .order_by(SyncJob.created_at.desc(), SyncJob.id.desc())
        .limit(1)
    )
    if latest is None:
        return None
    snapshot = await session.scalar(
        _jobs_for(developer, owner_id)
        .where(SyncJob.status == JOB_SUCCEEDED)
        .order_by(SyncJob.created_at.desc(), SyncJob.id.desc())
        .limit(1)
    )
    if snapshot is None:
        coverage = {
            "repositories_limit": limits.repositories,
            "events_limit": limits.events,
            "repositories_truncated": None,
            "events_truncated": None,
        }
    else:
        coverage = job_coverage(snapshot, limits)
    complete = (
        snapshot is not None
        and snapshot.id == latest.id
        and coverage["repositories_truncated"] is False
        and coverage["events_truncated"] is False
    )
    return {
        **coverage,
        "complete": complete,
        "job_id": snapshot.id if snapshot is not None else None,
        "synced_at": snapshot.finished_at if snapshot is not None else None,
        "latest_attempt_job_id": latest.id,
        "latest_attempt_status": latest.status,
    }
