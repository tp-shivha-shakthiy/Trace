"""The built-in demo profile shown to visitors who have not signed in.

The developer, repositories and events below are fictional. They are written
in GitHub's API format and pass through the same normalizers and ingestion
pipeline as real data, so the resulting profile is genuine TRACE output.
"""

from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Developer
from app.normalizers import (
    DeveloperBundle,
    normalize_event,
    normalize_repo,
    normalize_user,
)
from app.services.ingestion import IngestionService

# GitHub usernames cannot contain dots and GitHub ids are positive, so neither
# this name nor the negative ids below can collide with a real account.
DEMO_USERNAME = "demo.developer"

_USER = {
    "id": -1,
    "login": DEMO_USERNAME,
    "name": "Demo Developer",
    "bio": "A fictional developer with sample data, showing what TRACE produces.",
    "public_repos": 5,
}

# (name, description, language bytes, topics, last push)
_REPOS: list[tuple[str, str, dict[str, int], list[str], str]] = [
    (
        "orders-api",
        "REST API for order processing with PostgreSQL",
        {"Python": 84200, "Dockerfile": 900},
        ["fastapi", "postgresql", "api"],
        "2026-11-21T10:00:00Z",
    ),
    (
        "auth-gateway",
        "OAuth gateway and session service",
        {"Go": 41800, "Makefile": 1200},
        ["oauth", "security", "microservices"],
        "2026-10-18T10:00:00Z",
    ),
    (
        "ops-dashboard",
        "React dashboard for service metrics",
        {"TypeScript": 52600, "CSS": 8400},
        ["react", "dashboard"],
        "2026-09-24T10:00:00Z",
    ),
    (
        "infra-modules",
        "Reusable Terraform and Kubernetes deployment modules",
        {"Shell": 12500, "Dockerfile": 3100},
        ["terraform", "kubernetes", "devops"],
        "2026-08-15T10:00:00Z",
    ),
    (
        "churn-model",
        "Customer churn prediction experiments",
        {"Jupyter Notebook": 96000, "Python": 14300},
        ["machine-learning", "pandas"],
        "2026-06-12T10:00:00Z",
    ),
]

# (repository index, month of 2026, number of events)
_ACTIVITY: list[tuple[int, int, int]] = [
    (4, 4, 5),
    (4, 5, 8),
    (4, 6, 4),
    (3, 6, 3),
    (3, 7, 7),
    (3, 8, 5),
    (2, 8, 6),
    (2, 9, 9),
    (1, 9, 4),
    (1, 10, 10),
    (0, 10, 6),
    (0, 11, 14),
]

# Cycled through to give each repository a realistic mix of activity.
_EVENT_TYPES = [
    "PushEvent",
    "PushEvent",
    "PullRequestEvent",
    "PushEvent",
    "IssuesEvent",
]


def _payload(event_type: str, number: int) -> dict:
    if event_type == "PullRequestEvent":
        return {"pull_request": {"number": number}}
    if event_type == "IssuesEvent":
        return {"issue": {"number": number}}
    return {"ref": "refs/heads/main"}


def build_demo_bundle() -> DeveloperBundle:
    """Return the fictional developer's data. Deterministic across calls."""
    repos = [
        {
            "id": -(index + 1),
            "name": name,
            "full_name": f"{DEMO_USERNAME}/{name}",
            "description": description,
            "default_branch": "main",
            "language": next(iter(languages)),
            "languages": languages,
            "topics": topics,
            "pushed_at": pushed_at,
        }
        for index, (name, description, languages, topics, pushed_at) in enumerate(
            _REPOS
        )
    ]
    events = []
    for repo_index, month, count in _ACTIVITY:
        for _ in range(count):
            number = len(events) + 1
            event_type = _EVENT_TYPES[number % len(_EVENT_TYPES)]
            day = 1 + (number * 3) % 21
            events.append(
                {
                    "id": f"demo-{number}",
                    "type": event_type,
                    "created_at": f"2026-{month:02d}-{day:02d}T09:30:00Z",
                    "repo": {"name": repos[repo_index]["full_name"]},
                    "payload": _payload(event_type, number),
                }
            )
    return DeveloperBundle(
        user=normalize_user(_USER),
        repositories=[normalize_repo(repo) for repo in repos],
        events=[normalize_event(event) for event in events],
    )


async def seed_demo_profile(
    ingestion: IngestionService,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Create or refresh the demo profile. Safe to run on every startup."""
    result = await ingestion.persist(build_demo_bundle())
    async with session_factory() as session:
        await session.execute(
            update(Developer)
            .where(Developer.id == result.developer_id)
            .values(is_demo=True)
        )
        await session.commit()
