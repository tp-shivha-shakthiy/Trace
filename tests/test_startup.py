"""Startup must survive an unreachable database (e.g. an expired Render DB)."""

import app.main as main_module
from app.config import Settings
from app.main import _bootstrap_schema, create_app
from tests.conftest import async_test_client

# Nothing listens on port 1, so every connection attempt fails fast.
UNREACHABLE_DB = "postgresql+psycopg://trace:trace@127.0.0.1:1/trace"


async def test_startup_does_not_crash_when_database_unreachable():
    app = create_app(
        settings=Settings(
            database_url=UNREACHABLE_DB, github_token=None, serve_spa=False
        )
    )
    # Before the fix, entering the lifespan raised OperationalError and
    # uvicorn exited with status 3.
    async with app.router.lifespan_context(app):
        async with async_test_client(app) as client:
            response = await client.get("/health")
            liveness = await client.get("/livez")
    # Render's deploy health check must pass even while the database is down.
    assert liveness.status_code == 200
    assert response.status_code == 503
    assert response.json() == {
        "status": "degraded",
        "database": "unavailable",
        "version": "0.3.0",
    }


async def test_bootstrap_schema_retries_until_database_is_reachable(monkeypatch):
    calls = 0

    async def flaky_ensure(_engine):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise ConnectionError("database not ready")

    monkeypatch.setattr(main_module, "ensure_database_schema", flaky_ensure)
    await _bootstrap_schema(engine=None, retry_seconds=0)
    assert calls == 3
