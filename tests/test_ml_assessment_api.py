"""Applied ML assessment API (M2.9, M2.10): GET /api/v1/me/assessments/ml.

Against PostgreSQL: authentication, owner isolation, what is read from the
stored rows, and that the backend assessment does not read more than before.
With CODE_SIGNALS_ENABLED off, stored code signals must change nothing at all.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from app.models import (
    Commit,
    CommitFile,
    CommitFileSignals,
    Developer,
    ManifestDependency,
    RepositoryManifest,
    RepositorySyncState,
)
from app.schemas import MlAssessmentResponse, MlCodeAssessmentResponse
from app.services import sessions
from app.services.ml_assessment import build_ml_assessment
from sqlalchemy import event, select, update
from sqlalchemy.engine import Engine
from tests.conftest import async_test_client
from tests.test_backend_assessment_api import T0, _developer, _seed_backend, _signal

URL = "/api/v1/me/assessments/ml"
BACKEND_URL = "/api/v1/me/assessments/backend"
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


# ----------------------------------------------------------- code signals (M2.10)

HEAD = "c" * 40
CODES = ["backward", "i:torch"]


@pytest.fixture
def signals_on(app):
    app.state.settings = app.state.settings.model_copy(
        update={"code_signals_enabled": True}
    )
    return app


async def _store_signals(session_factory, owner_id: int, *, compared=HEAD) -> None:
    """A scan of every stored file, compared with the head ``compared``."""
    async with session_factory() as session, session.begin():
        for f in await session.scalars(
            select(CommitFile).where(CommitFile.owner_id == owner_id)
        ):
            session.add(
                CommitFileSignals(
                    commit_file_id=f.id,
                    owner_id=owner_id,
                    repository_id=f.repository_id,
                    extractor_version=1,
                    status="extracted",
                    codes=CODES,
                    blob_sha=f"{f.id:040x}",
                    head_state="changed",
                )
            )
        await session.execute(
            update(RepositorySyncState)
            .where(RepositorySyncState.owner_id == owner_id)
            .values(
                manifests_head_sha=HEAD,
                signals_head_sha=compared,
                signals_checked_at=T0,
            )
        )


@contextmanager
def _statements():
    found: list[str] = []

    def record(_conn, _cursor, statement, *_):
        found.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield found
    finally:
        event.remove(Engine, "before_cursor_execute", record)


async def test_off_stored_signals_change_neither_response_nor_queries(
    app, session_factory
):
    owner_id, token = await _developer(session_factory, "ml-off", 9110)
    await _seed_ml(session_factory, owner_id, 9110)
    assert app.state.settings.code_signals_enabled is False
    before = {}
    for url in (URL, BACKEND_URL):
        with _statements() as queries:
            before[url] = ((await _get(app, token, url)).content, queries)
    await _store_signals(session_factory, owner_id)
    for url in (URL, BACKEND_URL):
        with _statements() as queries:
            body = (await _get(app, token, url)).content
        assert (body, queries) == before[url]
        assert not any("signals" in statement for statement in queries)
    assert b"code_scan" not in before[URL][0]


async def test_off_the_body_is_the_m2_9_model_exactly(app, session_factory):
    """The route also documents a second model; it must not pick that one."""
    owner_id, token = await _developer(session_factory, "ml-same", 9111)
    await _seed_ml(session_factory, owner_id, 9111)
    async with session_factory() as session:
        developer = await session.get(Developer, owner_id)
        days = app.state.settings.deep_history_days
        built = await build_ml_assessment(session, developer, history_days=days)
    expected = MlAssessmentResponse.model_validate(built).model_dump_json()
    assert (await _get(app, token)).text == expected


async def test_on_the_backend_response_and_queries_are_the_same(app, session_factory):
    owner_id, token = await _developer(session_factory, "ml-be", 9112)
    await _seed_backend(session_factory, owner_id, 9112)
    seen = []
    for stored in (False, True):
        if stored:
            await _store_signals(session_factory, owner_id)
        for enabled in (False, True):
            app.state.settings = app.state.settings.model_copy(
                update={"code_signals_enabled": enabled}
            )
            with _statements() as queries:
                seen.append(((await _get(app, token, BACKEND_URL)).content, queries))
    assert all(result == seen[0] for result in seen)


async def test_on_signals_add_evidence_with_one_more_query(signals_on, session_factory):
    owner_id, token = await _developer(session_factory, "ml-on", 9113)
    await _seed_backend(
        session_factory, owner_id, 9113, name="ml", paths=("a/core.py",)
    )
    await _store_signals(session_factory, owner_id)
    with _statements() as backend:
        await _get(signals_on, token, BACKEND_URL)
    with _statements() as queries:
        response = await _get(signals_on, token)
    assert response.status_code == 200
    # The commit messages and the signals.
    assert len(queries) == len(backend) + 2
    assert sum("commit_file_signals" in q for q in queries) == 1
    body = response.json()
    MlCodeAssessmentResponse.model_validate(body)
    assert body["rules_version"] == "m2.10-ml-1"
    assert body["experimental"] is True
    assert _signal(body, "training")["strength"] == "limited"
    (item,) = [e for e in body["evidence"] if e["path"] == "a/core.py"]
    assert item["basis"] == ["code"]
    assert item["file_state"]["state"] == "changed"
    assert item["file_state"]["as_of_sha"] == HEAD
    (scan,) = body["code_scan"]
    assert (scan["python_changes"], scan["compared_with_sha"]) == (1, HEAD)


async def test_on_a_moderate_rating_is_kept(signals_on, session_factory):
    owner_id, token = await _developer(session_factory, "ml-keep", 9114)
    await _seed_ml(session_factory, owner_id, 9114)
    for stored in (False, True):
        if stored:
            await _store_signals(session_factory, owner_id)
        response = await _get(signals_on, token)
        assert _signal(response.json(), "training")["strength"] == "moderate"
        assert SECRET not in response.text


@pytest.mark.parametrize("compared", ["d" * 40, None])
async def test_on_a_comparison_with_another_head_is_not_shown(
    signals_on, session_factory, compared
):
    owner_id, token = await _developer(session_factory, "ml-stale", 9115)
    await _seed_ml(session_factory, owner_id, 9115)
    await _store_signals(session_factory, owner_id)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(RepositorySyncState)
            .where(RepositorySyncState.owner_id == owner_id)
            .values(
                {"signals_head_sha": compared}
                if compared
                else {"signals_checked_at": None}
            )
        )
    body = (await _get(signals_on, token)).json()
    states = {e["file_state"]["state"] for e in body["evidence"] if e["file_state"]}
    assert states == {"unknown"}
    assert body["code_scan"][0]["compared_with_sha"] is None


async def test_on_owners_never_see_each_others_signals(signals_on, session_factory):
    owner_id, _ = await _developer(session_factory, "ml-c", 9116)
    await _seed_ml(session_factory, owner_id, 9116)
    await _store_signals(session_factory, owner_id)
    _, other = await _developer(session_factory, "ml-d", 9117)
    body = (await _get(signals_on, other)).json()
    assert body["assessment_status"] == "not_available"
    assert body["evidence"] == body["code_scan"] == body["learning_evidence"] == []
