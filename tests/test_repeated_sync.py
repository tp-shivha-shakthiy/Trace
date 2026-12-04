"""Repeated syncs of unchanged GitHub data must never add rows."""

from app.models import Developer, GithubEvent, Repository
from sqlalchemy import func, select

SYNC_RUNS = 5


async def _row_counts(session_factory) -> dict[str, int]:
    async with session_factory() as session:
        return {
            model.__tablename__: await session.scalar(
                select(func.count()).select_from(model)
            )
            for model in (Developer, Repository, GithubEvent)
        }


async def test_five_syncs_create_no_duplicate_rows(session_factory, ingestion_service):
    results = []
    counts = []
    for _ in range(SYNC_RUNS):
        results.append(await ingestion_service.run("octocat"))
        counts.append(await _row_counts(session_factory))

    assert counts == [
        {"developers": 1, "repositories": 3, "github_events": 4}
    ] * SYNC_RUNS
    assert [r.events_persisted for r in results] == [4, 0, 0, 0, 0]
    assert [r.events_duplicates for r in results] == [0, 4, 4, 4, 4]
