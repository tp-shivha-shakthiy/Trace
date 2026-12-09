"""Eligibility inventory and repository selection (architecture §4).

1. **Inventory.** The developer's own repositories are listed newest push
   first (``sort=pushed``), page by page, until the first repository pushed
   before the window start or the last page. Push order proves every
   eligible repository has been seen. Page 1 is then read once more, so a
   repository pushed during the walk (which moves to page 1) is not missed;
   if the fresh page 1 is full of repositories pushed since the walk began,
   the inventory is marked unknown, never complete.
2. **Ranking.** Repositories already selected keep their slot (sticky), then
   most recent push, then GitHub id.
3. **Selection.** At most ``deep_max_repositories``; every other eligible
   repository is recorded as ``excluded_limit``. A previously tracked
   repository that is no longer eligible becomes ``ineligible_window``
   (only when the inventory is complete). Losing a slot never deletes facts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import (
    SELECTION_EXCLUDED_LIMIT,
    SELECTION_INELIGIBLE_WINDOW,
    SELECTION_SELECTED,
    Repository,
    RepositorySyncState,
    SyncJob,
)
from app.normalizers import NormalizedRepo, normalize_repo
from app.services.deep.github_api import (
    PER_PAGE,
    REASON_TOO_LARGE,
    DeepGitHub,
    DeepUnavailable,
)
from app.services.ingestion import IngestionService

# Walk guard: 30 pages = 3,000 repositories pushed within the window.
MAX_INVENTORY_PAGES = 30


@dataclass
class Inventory:
    eligible: list[NormalizedRepo]
    # True: every eligible repository was seen. None: unknown.
    complete: bool | None
    note: str | None = None


async def build_inventory(
    api: DeepGitHub,
    *,
    login: str,
    owner_github_id: int | None,
    window_start: datetime,
    walk_started: datetime,
) -> Inventory:
    async def fetch(page: int):
        if use_public:
            return await api.public_repos_by_push(login, page)
        return await api.owned_repos_by_push(page)

    use_public = False
    note = None
    try:
        first = await api.owned_repos_by_push(1)
    except DeepUnavailable as exc:
        if exc.reason != REASON_TOO_LARGE:
            raise
        # sort + affiliation rejected: list public repositories instead. The
        # inventory then cannot see private repositories: unknown, not
        # complete.
        use_public = True
        note = "public_listing_fallback"
        first = await api.public_repos_by_push(login, 1)

    seen: dict[int, NormalizedRepo] = {}
    complete: bool | None = None
    page_items, has_next, page = first.items, first.has_next, 1
    while True:
        reached_boundary = False
        for raw in page_items:
            repo = normalize_repo(raw)
            owner = (raw.get("owner") or {}).get("id")
            if owner_github_id is not None and owner not in (None, owner_github_id):
                continue  # not owned by the developer
            if repo.pushed_at is None or repo.pushed_at < window_start:
                reached_boundary = True
                break
            seen.setdefault(repo.github_id, repo)
        if reached_boundary or not has_next or len(page_items) < PER_PAGE:
            complete = True
            break
        if page >= MAX_INVENTORY_PAGES:
            complete = None
            note = "inventory_page_limit"
            break
        page += 1
        next_page = await fetch(page)
        page_items, has_next = next_page.items, next_page.has_next

    # Re-read page 1: a push during the walk moves a repository there.
    fresh = await fetch(1)
    for raw in fresh.items:
        repo = normalize_repo(raw)
        if repo.pushed_at is not None and repo.pushed_at >= window_start:
            seen[repo.github_id] = repo
    if (
        len(fresh.items) >= PER_PAGE
        and fresh.has_next
        and (last := normalize_repo(fresh.items[-1]).pushed_at) is not None
        and last >= walk_started
    ):
        # More than a page of pushes during the walk: some may be unseen.
        complete = None
        note = "pushes_during_walk"
    if use_public:
        complete = None
    return Inventory(eligible=list(seen.values()), complete=complete, note=note)


@dataclass(frozen=True)
class SelectionResult:
    selected_repository_ids: list[int]
    eligible: int
    excluded: int
    truncated: bool | None
    inventory_complete: bool | None


async def apply_selection(
    session_factory: async_sessionmaker[AsyncSession],
    ingestion: IngestionService,
    *,
    job_id: str,
    owner_id: int,
    developer_id: int,
    inventory: Inventory,
    max_repositories: int,
    now: datetime,
) -> SelectionResult:
    """Persist repositories, selection statuses and job counters (one tx)."""
    async with session_factory() as session, session.begin():
        repository_ids = await ingestion.upsert_repositories(
            session, inventory.eligible, developer_id, owner_id
        )
        by_github_id = {repo.github_id: repo for repo in inventory.eligible}
        id_for = {
            repo.github_id: repository_ids[repo.full_name]
            for repo in inventory.eligible
            if repo.full_name in repository_ids
        }
        previous = {
            row.repository_id: row
            for row in await session.scalars(
                select(RepositorySyncState).where(
                    RepositorySyncState.owner_id == owner_id
                )
            )
        }

        def rank_key(github_id: int):
            repo = by_github_id[github_id]
            state = previous.get(id_for[github_id])
            sticky = state is not None and state.selection_status == SELECTION_SELECTED
            return (
                0 if sticky else 1,
                state.selection_rank if sticky and state.selection_rank else 0,
                -(repo.pushed_at.timestamp() if repo.pushed_at else 0),
                github_id,
            )

        ordered = sorted(id_for, key=rank_key)
        selected = ordered[:max_repositories]
        values = []
        for rank, github_id in enumerate(ordered, start=1):
            repository_id = id_for[github_id]
            state = previous.get(repository_id)
            is_selected = github_id in selected
            was_selected = (
                state is not None and state.selection_status == SELECTION_SELECTED
            )
            values.append(
                {
                    "owner_id": owner_id,
                    "repository_id": repository_id,
                    "selection_status": (
                        SELECTION_SELECTED if is_selected else SELECTION_EXCLUDED_LIMIT
                    ),
                    "selection_rank": rank,
                    "selected_since": (
                        (state.selected_since if was_selected else now)
                        if is_selected
                        else None
                    ),
                    "selection_job_id": job_id,
                    "commits_status": "never",
                    "commits_backfill_done": False,
                    "run_commits_used": 0,
                }
            )
        if values:
            stmt = pg_insert(RepositorySyncState).values(values)
            await session.execute(
                stmt.on_conflict_do_update(
                    constraint="uq_repository_sync_state_repository",
                    set_={
                        "selection_status": stmt.excluded.selection_status,
                        "selection_rank": stmt.excluded.selection_rank,
                        "selected_since": stmt.excluded.selected_since,
                        "selection_job_id": stmt.excluded.selection_job_id,
                    },
                )
            )
        if inventory.complete:
            # Tracked repositories of this developer that are no longer
            # eligible keep all their facts; only their slot is released.
            current = set(id_for.values())
            stale = [
                repository_id
                for repository_id, state in previous.items()
                if repository_id not in current
                and state.selection_status != SELECTION_INELIGIBLE_WINDOW
            ]
            if stale:
                await session.execute(
                    update(RepositorySyncState)
                    .where(
                        RepositorySyncState.owner_id == owner_id,
                        RepositorySyncState.repository_id.in_(stale),
                        RepositorySyncState.repository_id.in_(
                            select(Repository.id).where(
                                Repository.owner_id == owner_id,
                                Repository.developer_id == developer_id,
                            )
                        ),
                    )
                    .values(
                        selection_status=SELECTION_INELIGIBLE_WINDOW,
                        selection_rank=None,
                        selected_since=None,
                        selection_job_id=job_id,
                    )
                )
        eligible = len(ordered)
        excluded = max(eligible - max_repositories, 0)
        if eligible > max_repositories:
            truncated: bool | None = True
        elif inventory.complete:
            truncated = False
        else:
            truncated = None
        await session.execute(
            update(SyncJob)
            .where(SyncJob.id == job_id)
            .values(
                inventory_complete=inventory.complete,
                repos_eligible=eligible,
                repos_selected=len(selected),
                repos_excluded=excluded,
                repos_truncated=truncated,
            )
        )
    return SelectionResult(
        selected_repository_ids=[id_for[g] for g in selected],
        eligible=eligible,
        excluded=excluded,
        truncated=truncated,
        inventory_complete=inventory.complete,
    )
