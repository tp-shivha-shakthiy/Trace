"""The built-in demo profile: visible to everyone, labelled, never synced."""

from app.models import Developer, GithubEvent, Repository
from app.services.demo import DEMO_USERNAME, build_demo_bundle, seed_demo_profile
from sqlalchemy import func, select
from tests.conftest import async_test_client


def test_demo_bundle_cannot_collide_with_real_github_data():
    bundle = build_demo_bundle()
    assert "." in bundle.user.username  # not allowed in GitHub usernames
    assert bundle.user.github_id < 0
    assert all(repo.github_id < 0 for repo in bundle.repositories)
    assert not any(repo.is_private for repo in bundle.repositories)
    # Fictional repositories must not link to real GitHub pages.
    assert bundle.user.html_url is None
    assert all(repo.html_url is None for repo in bundle.repositories)

    repo_names = {repo.full_name for repo in bundle.repositories}
    assert {event.repository_full_name for event in bundle.events} == repo_names
    event_ids = [event.github_event_id for event in bundle.events]
    assert len(event_ids) == len(set(event_ids))


async def test_demo_is_public_and_labelled(app, session_factory, ingestion_service):
    await seed_demo_profile(ingestion_service, session_factory)

    async with async_test_client(app) as client:
        listing = await client.get("/api/v1/developers")
        profile = await client.get(f"/api/v1/developers/{DEMO_USERNAME}")

    assert [(d["username"], d["is_demo"]) for d in listing.json()] == [
        (DEMO_USERNAME, True)
    ]
    assert profile.status_code == 200
    body = profile.json()
    bundle = build_demo_bundle()
    assert body["is_demo"] is True
    assert body["summary"]["total_repositories"] == len(bundle.repositories)
    assert body["summary"]["total_events"] == len(bundle.events)
    assert body["intelligence"]["domains"]


async def test_seeding_twice_does_not_duplicate(session_factory, ingestion_service):
    await seed_demo_profile(ingestion_service, session_factory)
    await seed_demo_profile(ingestion_service, session_factory)

    bundle = build_demo_bundle()
    async with session_factory() as session:
        counts = [
            await session.scalar(select(func.count()).select_from(model))
            for model in (Developer, Repository, GithubEvent)
        ]
    assert counts == [1, len(bundle.repositories), len(bundle.events)]


async def test_demo_cannot_be_synced(app, session_factory, ingestion_service):
    await seed_demo_profile(ingestion_service, session_factory)
    async with async_test_client(app) as client:
        response = await client.post("/api/v1/sync", json={"username": DEMO_USERNAME})
    assert response.status_code == 409
