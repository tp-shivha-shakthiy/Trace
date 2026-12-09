"""Core ingestion pipeline: fetch -> normalize -> persist (idempotent).

The pipeline is deliberately separated from the API layer so it can be
triggered from anywhere (background worker, tests, manual scripts):

1. ``GitHubActivityService`` fetches and normalizes a developer bundle.
2. The developer row is resolved by GitHub account id (so a renamed account
   keeps its row and a reused username never merges two accounts; see
   ``app.services.identity``).
3. Repositories are upserted (key: ``owner_id + github_id``), refreshing
   metadata and attaching deterministic domain inference. A repository whose
   languages could not be fetched in this sync keeps its stored languages.
4. Events are inserted with ``ON CONFLICT DO NOTHING`` (key:
   ``(owner_id, developer_id, provider, github_event_id)``), so re-ingesting
   the same activity never duplicates rows.

Each batch is de-duplicated first (offset pagination can return an item on
two pages), and rows are written in a stable order.

All statements run inside a single transaction, so a sync is atomic.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.github import GitHubClient
from app.models import Developer, GithubEvent, Repository
from app.normalizers import DeveloperBundle, NormalizedEvent, NormalizedRepo
from app.services import identity
from app.services.domains import DomainInference, KeywordDomainInference
from app.services.github_activity import GitHubActivityService

# ``developer_id`` is refreshed too: a repository belongs to the account that
# currently lists it as owner (both repo endpoints return owned repositories
# only), so a transferred repository moves to its new owner's profile on that
# owner's next sync. Events are not re-attributed: an event records what its
# actor did and keeps its ``developer_id``.
_REPO_UPDATE_KEYS = frozenset(
    {
        "developer_id",
        "name",
        "full_name",
        "description",
        "html_url",
        "homepage",
        "default_branch",
        "language",
        "languages",
        "topics",
        "domains",
        "is_fork",
        "is_private",
        "stargazers_count",
        "forks_count",
        "open_issues_count",
        "watchers_count",
        "github_created_at",
        "github_updated_at",
        "pushed_at",
    }
)


@dataclass(frozen=True)
class IngestionResult:
    """Outcome of one developer sync."""

    developer_id: int
    username: str
    repositories_synced: int
    events_fetched: int
    events_persisted: int
    events_duplicates: int
    # A page limit stopped the fetch while GitHub may hold more items: the
    # stored snapshot must not be treated as the developer's complete data.
    repositories_truncated: bool = False
    events_truncated: bool = False


def _unique_repos(repos: list[NormalizedRepo]) -> list[NormalizedRepo]:
    """One entry per GitHub repository id, sorted for a stable lock order."""
    by_id: dict[int, NormalizedRepo] = {}
    for repo in repos:
        by_id.setdefault(repo.github_id, repo)
    return [by_id[github_id] for github_id in sorted(by_id)]


def _unique_events(events: list[NormalizedEvent]) -> list[NormalizedEvent]:
    """One entry per GitHub event id; events without an id are dropped."""
    by_id: dict[str, NormalizedEvent] = {}
    for event in events:
        if event.github_event_id:
            by_id.setdefault(event.github_event_id, event)
    return [by_id[event_id] for event_id in sorted(by_id)]


def _repo_domains(repo: NormalizedRepo, inference: DomainInference) -> list[str]:
    languages = list(repo.languages.keys()) if repo.languages else []
    if not languages and repo.language:
        languages = [repo.language]
    return inference.infer_repository_domains(
        languages=languages,
        topics=repo.topics,
        name=repo.name,
        description=repo.description,
    )


def _repo_values(
    repo: NormalizedRepo,
    developer_id: int,
    owner_id: int | None,
    domains: list[str],
) -> dict:
    return {
        "developer_id": developer_id,
        "owner_id": owner_id,
        "github_id": repo.github_id,
        "name": repo.name,
        "full_name": repo.full_name,
        "description": repo.description,
        "html_url": repo.html_url,
        "homepage": repo.homepage,
        "default_branch": repo.default_branch,
        "language": repo.language,
        "languages": repo.languages or {},
        "topics": repo.topics,
        "domains": domains,
        "is_fork": repo.is_fork,
        "is_private": repo.is_private,
        "stargazers_count": repo.stargazers_count,
        "forks_count": repo.forks_count,
        "open_issues_count": repo.open_issues_count,
        "watchers_count": repo.watchers_count,
        "github_created_at": repo.github_created_at,
        "github_updated_at": repo.github_updated_at,
        "pushed_at": repo.pushed_at,
    }


def _event_values(
    event: NormalizedEvent,
    developer_id: int,
    owner_id: int | None,
    repository_ids: dict[str, int],
    repository_privacy: dict[str, bool],
) -> dict:
    return {
        "developer_id": developer_id,
        "owner_id": owner_id,
        "repository_id": (
            repository_ids.get(event.repository_full_name)
            if event.repository_full_name
            else None
        ),
        "provider": "github",
        "event_type": event.event_type,
        "github_event_id": event.github_event_id,
        "resource_id": event.resource_id,
        "occurred_at": event.occurred_at,
        "payload": event.payload,
        "is_private": (
            repository_privacy.get(event.repository_full_name, False)
            if event.repository_full_name
            else False
        ),
    }


class IngestionService:
    """Runs the idempotent developer sync pipeline against PostgreSQL."""

    def __init__(
        self,
        github: GitHubClient,
        session_factory: async_sessionmaker[AsyncSession],
        domain_inference: DomainInference | None = None,
        language_repos_limit: int = 10,
    ) -> None:
        self._activity = GitHubActivityService(
            github, language_repos_limit=language_repos_limit
        )
        self._session_factory = session_factory
        self._domains = domain_inference or KeywordDomainInference()

    async def run(
        self,
        username: str,
        *,
        token: str | None = None,
        owner_id: int | None = None,
    ) -> IngestionResult:
        bundle = await self._activity.fetch_developer(username, token=token)
        return await self.persist(bundle, owner_id=owner_id)

    async def persist(
        self, bundle: DeveloperBundle, *, owner_id: int | None = None
    ) -> IngestionResult:
        """Store an already fetched bundle in a single transaction."""
        repositories = _unique_repos(bundle.repositories)
        events = _unique_events(bundle.events)
        async with self._session_factory() as session:
            async with session.begin():
                developer_id = await self._upsert_developer(session, bundle)
                storage_owner_id = owner_id if owner_id is not None else developer_id
                repository_ids = await self._upsert_repositories(
                    session, repositories, developer_id, storage_owner_id
                )
                repository_privacy = {
                    repo.full_name: repo.is_private for repo in repositories
                }
                persisted, total = await self._insert_events(
                    session,
                    events,
                    developer_id,
                    storage_owner_id,
                    repository_ids,
                    repository_privacy,
                )
        return IngestionResult(
            developer_id=developer_id,
            username=bundle.user.username,
            repositories_synced=len(repositories),
            events_fetched=total,
            events_persisted=persisted,
            events_duplicates=total - persisted,
            repositories_truncated=bundle.repositories_truncated,
            events_truncated=bundle.events_truncated,
        )

    async def _upsert_developer(
        self, session: AsyncSession, bundle: DeveloperBundle
    ) -> int:
        user = bundle.user
        values = {
            "github_id": user.github_id,
            "username": user.username,
            "name": user.name,
            "avatar_url": user.avatar_url,
            "html_url": user.html_url,
            "company": user.company,
            "location": user.location,
            "bio": user.bio,
            "followers": user.followers,
            "following": user.following,
            "public_repos": user.public_repos,
        }
        if identity.is_known_github_id(user.github_id):
            # Same rule as OAuth sign-in: the account id owns the row; a
            # username now held by another account is parked, never merged.
            developer_id = await identity.claim_username(
                session, github_id=user.github_id, username=user.username
            )
            if developer_id is not None:
                await session.execute(
                    update(Developer)
                    .where(Developer.id == developer_id)
                    .values(**values)
                )
                return developer_id
            stmt = (
                pg_insert(Developer)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=[Developer.github_id],
                    set_={k: v for k, v in values.items() if k != "github_id"},
                )
                .returning(Developer.id)
            )
            return (await session.execute(stmt)).scalar_one()
        # No account id in the payload: fall back to the username key, and
        # never overwrite a stored account id with an unknown one.
        values["github_id"] = None
        stmt = (
            pg_insert(Developer)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[Developer.username],
                set_={
                    k: v
                    for k, v in values.items()
                    if k not in ("username", "github_id")
                },
            )
            .returning(Developer.id)
        )
        result = await session.execute(stmt)
        return result.scalar_one()

    async def upsert_repositories(
        self,
        session: AsyncSession,
        repos: list[NormalizedRepo],
        developer_id: int,
        owner_id: int,
    ) -> dict[str, int]:
        """Upsert repositories in the caller's transaction (deep selection).

        Same normalisation and rules as a profile sync; repositories whose
        languages were not fetched keep their stored languages.
        """
        return await self._upsert_repositories(
            session, _unique_repos(repos), developer_id, owner_id
        )

    async def _upsert_repositories(
        self,
        session: AsyncSession,
        repos: list[NormalizedRepo],
        developer_id: int,
        owner_id: int | None,
    ) -> dict[str, int]:
        """Upsert repo rows, returning a ``full_name -> repository_id`` map."""
        if not repos:
            return {}
        repos = await self._with_stored_languages(session, repos, owner_id)
        await self._release_reused_names(session, repos, owner_id)
        rows = [
            _repo_values(
                repo, developer_id, owner_id, _repo_domains(repo, self._domains)
            )
            for repo in repos
        ]
        stmt = (
            pg_insert(Repository)
            .values(rows)
            .on_conflict_do_update(
                index_elements=[Repository.owner_id, Repository.github_id],
                set_={
                    **{
                        key: getattr(pg_insert(Repository).excluded, key)
                        for key in _REPO_UPDATE_KEYS
                    },
                    # Listed again under its current name: no longer superseded.
                    "name_superseded_at": None,
                },
            )
            .returning(Repository.full_name, Repository.id)
        )
        result = await session.execute(stmt)
        return {full_name: repo_id for full_name, repo_id in result.all()}

    async def _with_stored_languages(
        self,
        session: AsyncSession,
        repos: list[NormalizedRepo],
        owner_id: int | None,
    ) -> list[NormalizedRepo]:
        """Fill languages that were not fetched this sync from stored rows.

        A failed (or skipped) languages call must not erase what an earlier
        sync stored, nor the domains inferred from it.
        """
        unknown = [repo.github_id for repo in repos if repo.languages is None]
        stored: dict[int, dict] = {}
        if unknown:
            result = await session.execute(
                select(Repository.github_id, Repository.languages).where(
                    Repository.owner_id == owner_id,
                    Repository.github_id.in_(unknown),
                )
            )
            stored = {github_id: languages for github_id, languages in result}
        return [
            repo
            if repo.languages is not None
            else replace(repo, languages=stored.get(repo.github_id) or {})
            for repo in repos
        ]

    async def _release_reused_names(
        self,
        session: AsyncSession,
        repos: list[NormalizedRepo],
        owner_id: int | None,
    ) -> None:
        """Mark stored rows whose ``full_name`` now names another repository.

        GitHub names are unique at any moment, but a repository can be renamed
        and its old name reused (or deleted and recreated). Identity is the
        GitHub id, so such a row is never deleted: it is marked
        ``name_superseded_at`` (keeping its real last-known name, its events,
        commits and coverage), which takes it out of the partial
        ``(owner_id, full_name)`` uniqueness. A row that is itself in this
        sync under a new name is un-marked by the upsert that follows; one
        that is not stays marked until GitHub lists its id again.
        """
        incoming = {repo.full_name: repo.github_id for repo in repos}
        result = await session.execute(
            select(Repository.id, Repository.github_id, Repository.full_name).where(
                Repository.owner_id == owner_id,
                Repository.full_name.in_(list(incoming)),
                Repository.name_superseded_at.is_(None),
            )
        )
        stale = [
            row.id for row in result if incoming[row.full_name] != row.github_id
        ]
        if stale:
            await session.execute(
                update(Repository)
                .where(Repository.id.in_(stale))
                .values(name_superseded_at=func.now())
            )

    async def _insert_events(
        self,
        session: AsyncSession,
        events: list[NormalizedEvent],
        developer_id: int,
        owner_id: int | None,
        repository_ids: dict[str, int],
        repository_privacy: dict[str, bool],
    ) -> tuple[int, int]:
        """Insert events, skipping conflicts. Returns (persisted, total)."""
        total = len(events)
        if not events:
            return 0, 0
        rows = [
            _event_values(
                e,
                developer_id,
                owner_id,
                repository_ids,
                repository_privacy,
            )
            for e in events
        ]
        stmt = (
            pg_insert(GithubEvent)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=[
                    GithubEvent.owner_id,
                    GithubEvent.developer_id,
                    GithubEvent.provider,
                    GithubEvent.github_event_id,
                ]
            )
            .returning(GithubEvent.id)
        )
        result = await session.execute(stmt)
        persisted = len(result.all())
        return persisted, total