"""M2.9 Applied ML assessment API: GET /api/v1/me/assessments/ml.

Against PostgreSQL: authentication, owner isolation, what is read from the
stored rows, and that the backend assessment does not read more than before.
"""

from __future__ import annotations

from app.models import Commit, ManifestDependency, RepositoryManifest
from app.schemas import MlAssessmentResponse
from app.services import sessions
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from tests.conftest import async_test_client
from tests.test_backend_assessment_api import _developer, _seed_backend, _signal

URL = "/api/v1/me/assessments/ml"
PATHS = ("train_lstm.py", "train_cnn.py", "trainer.py")
SECRET = "do-not-return-this"


async def _seed_ml(session_factory, owner_id: int, github_id: int, **kwargs) -> dict:
    seeded = await _seed_backend(
        session_factory, owner_id, github_id, name="ml", paths=PATHS, **kwargs
    )
    async with session_factory() as session, session.begin():
        commits = await session.scalars(
            select(Commit).where(Commit.owner_id == owner_id)
        )
        for commit in commits:
            commit.message = f"Tune LSTM learning rate {SECRET}\n\n{SECRET}"
        manifest = await session.scalar(
            select(RepositoryManifest).where(RepositoryManifest.owner_id == owner_id)
        )
        session.add(
            ManifestDependency(
                owner_id=owner_id,
                repository_id=manifest.repository_id,
                manifest_id=manifest.id,
                ecosystem="pypi",
                name="torch",
                scope="requirements",
            )
        )
    return seeded


async def _get(app, token: str | None, url: str = URL):
    async with async_test_client(app) as client:
        cookies = {sessions.SESSION_COOKIE: token} if token else {}
        return await client.get(url, cookies=cookies)


async def test_requires_a_session(app):
    assert (await _get(app, None)).status_code == 401


async def test_no_deep_data_is_not_available(app, session_factory):
    _, token = await _developer(session_factory, "ml-empty", 9101)
    body = (await _get(app, token)).json()
    assert body["assessment_status"] == "not_available"
    assert body["rules_version"] == "m2.9-ml-2"
    assert body["experimental"] is True


async def test_assessed_from_stored_rows(app, session_factory):
    owner_id, token = await _developer(session_factory, "ml-dev", 9102)
    seeded = await _seed_ml(session_factory, owner_id, 9102)
    response = await _get(app, token)
    assert response.status_code == 200
    body = response.json()
    MlAssessmentResponse.model_validate(body)
    assert body["assessment_status"] == "assessed"
    training = _signal(body, "training")
    assert training["strength"] == "moderate"
    credited = [e for e in body["evidence"] if e["id"] in training["evidence_ids"]]
    assert {e["sha"] for e in credited} == set(seeded["shas"])
    # The words that counted are shown; the message itself is not.
    assert credited[0]["explanations"][-1] == (
        "Your commit message says: learning rate, lstm."
    )
    assert SECRET not in response.text


async def test_owners_never_see_each_others_records(app, session_factory):
    owner_id, _ = await _developer(session_factory, "ml-a", 9103)
    await _seed_ml(session_factory, owner_id, 9103)
    _, other = await _developer(session_factory, "ml-b", 9104)
    body = (await _get(app, other)).json()
    assert body["assessment_status"] == "not_available"
    assert body["evidence"] == []


async def test_messages_cost_one_query_and_only_here(app, session_factory):
    owner_id, token = await _developer(session_factory, "ml-sql", 9105)
    await _seed_ml(session_factory, owner_id, 9105)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_):
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        await _get(app, token, "/api/v1/me/assessments/backend")
        backend = list(statements)
        statements.clear()
        await _get(app, token)
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    assert len(statements) == len(backend) + 1
    assert not any(
        "commits.message," in s or "commits.message \n" in s for s in backend
    )
    assert sum("commits.message \n" in s for s in statements) == 1
