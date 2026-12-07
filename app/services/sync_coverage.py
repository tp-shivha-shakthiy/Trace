"""How much of a developer's GitHub data a sync covered.

Each sync reads at most ``per_page * max_pages`` repositories and events.
When a sync reaches that limit GitHub may hold more, so the stored snapshot
must not be presented as the developer's complete data.

``sync_jobs`` has no column for this (the schema is fixed for M1), so it is
derived from the persisted counts: a sync that stored at least the limit's
worth of items is reported as truncated. The rule is conservative: a
developer with exactly the limit is reported as possibly truncated.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import SyncJob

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
    """Limits and truncation flags for one job (meaningful once it succeeded)."""
    succeeded = job.status == JOB_SUCCEEDED
    return {
        "repositories_limit": limits.repositories,
        "events_limit": limits.events,
        "repositories_truncated": succeeded
        and job.repositories_synced >= limits.repositories,
        "events_truncated": succeeded and job.events_fetched >= limits.events,
    }


async def latest_coverage(
    session: AsyncSession,
    *,
    developer_id: int,
    owner_id: int,
    limits: IngestionLimits,
) -> dict | None:
    """Coverage of the newest successful sync behind a profile, if any."""
    job = await session.scalar(
        select(SyncJob)
        .where(
            SyncJob.developer_id == developer_id,
            SyncJob.owner_id == owner_id,
            SyncJob.status == JOB_SUCCEEDED,
        )
        .order_by(SyncJob.finished_at.desc().nulls_last(), SyncJob.created_at.desc())
        .limit(1)
    )
    if job is None:
        return None
    coverage = job_coverage(job, limits)
    return {
        **coverage,
        "complete": not (
            coverage["repositories_truncated"] or coverage["events_truncated"]
        ),
        "job_id": job.id,
        "synced_at": job.finished_at,
    }
