"""Tests for the health and root operational endpoints."""

from app.deps import get_db
from tests.conftest import async_test_client


async def test_root(app):
    async with async_test_client(app) as client:
        response = await client.get("/")
    assert response.status_code == 200
    body = response.json()
    assert body["app"] == "TRACE"
    assert body["version"] == "0.3.0"


async def test_health_ok(app):
    async with async_test_client(app) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    # Test apps receive a session factory and do not run the startup check.
    assert body["schema_status"] == "unchecked"


async def test_health_database_unavailable(app):
    class BrokenSession:
        async def execute(self, *a, **kw):
            raise ConnectionError("fake db down")

    async def override_get_db():
        yield BrokenSession()

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with async_test_client(app) as client:
            response = await client.get("/health")
        assert response.status_code == 503
        assert response.json()["status"] == "degraded"
    finally:
        del app.dependency_overrides[get_db]

# --- deployment identity ------------------------------------------------------

FULL_SHA = "0123456789abcdef0123456789abcdef01234567"


def _app_with(session_factory, **settings):
    from app.config import Settings
    from app.main import create_app

    return create_app(
        settings=Settings(_env_file=None, serve_spa=False, **settings),
        session_factory=session_factory,
    )


async def test_health_reports_null_commit_off_render(session_factory, monkeypatch):
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    async with async_test_client(_app_with(session_factory)) as client:
        body = (await client.get("/health")).json()
    assert body["commit"] is None
    # The existing fields are unchanged.
    assert {"status", "database", "schema_status", "version"} <= body.keys()


async def test_health_reports_render_git_commit(session_factory, monkeypatch):
    # Render's variable, read from the environment like any other setting.
    monkeypatch.setenv("RENDER_GIT_COMMIT", FULL_SHA.upper())
    async with async_test_client(_app_with(session_factory)) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["commit"] == FULL_SHA


async def test_health_reports_commit_when_degraded(session_factory):
    app = _app_with(session_factory, render_git_commit=FULL_SHA)

    class BrokenSession:
        async def execute(self, *a, **kw):
            raise ConnectionError("fake db down")

    async def override_get_db():
        yield BrokenSession()

    app.dependency_overrides[get_db] = override_get_db
    async with async_test_client(app) as client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json()["commit"] == FULL_SHA


async def test_livez_is_unchanged(session_factory):
    app = _app_with(session_factory, render_git_commit=FULL_SHA)
    async with async_test_client(app) as client:
        response = await client.get("/livez")
    assert response.json() == {"status": "ok"}
