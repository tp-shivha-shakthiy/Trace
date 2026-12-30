"""FastAPI application factory and entry point.

Run with::

    uvicorn app.main:app --reload

The lifespan starts/stops the background ingestion worker so that
``POST /api/v1/sync`` jobs are processed asynchronously.

The application never creates or changes the database schema. Alembic owns
it and runs as a separate release step (``python -m alembic upgrade head``)
before the application starts. At startup the application only verifies,
read-only, that the database is at the revision this code expects.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app import _loop  # noqa: F401  (configures the asyncio policy on Windows)
from app.api import (
    routes_auth,
    routes_developers,
    routes_health,
    routes_me,
    routes_sync,
)
from app.config import Settings, get_settings
from app.database import build_engine, build_session_factory
from app.errors import register_exception_handlers
from app.github import GitHubClient
from app.schema_version import (
    UPGRADE_HINT,
    SchemaState,
    SchemaVersion,
    read_schema_version,
)
from app.services.deep.scan_summary import install_output, remove_output
from app.services.demo import seed_demo_profile
from app.services.domains import DomainInference
from app.services.ingestion import IngestionService
from app.services.jobs import IngestionJobWorker

logger = logging.getLogger("trace.startup")

SCHEMA_CHECK_RETRY_SECONDS = 15.0


async def _wait_for_current_schema(
    engine: AsyncEngine,
    state,
    retry_seconds: float = SCHEMA_CHECK_RETRY_SECONDS,
) -> SchemaVersion:
    """Wait until the database is reachable and at the expected revision.

    Read-only: it never creates tables, stamps or upgrades. While the database
    is unreachable or at the wrong revision it logs why and checks again, so
    the process stays up and recovers once the release step has run.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            version = await read_schema_version(engine)
        except Exception as exc:  # noqa: BLE001 - any connect/read failure
            logger.error(
                "database unavailable (attempt %d), retrying in %.0fs - "
                "check DATABASE_URL: %s",
                attempt,
                retry_seconds,
                exc,
            )
        else:
            state.schema_version = version
            if version.is_current:
                logger.info("database %s (attempt %d)", version.describe(), attempt)
                return version
            logger.error(
                "database %s - %s; retrying in %.0fs",
                version.describe(),
                UPGRADE_HINT,
                retry_seconds,
            )
        await asyncio.sleep(retry_seconds)


async def _prepare_database(
    engine: AsyncEngine,
    state,
    session_factory: async_sessionmaker,
    ingestion: IngestionService,
) -> None:
    """Verify the schema revision, then add the demo profile for new visitors."""
    await _wait_for_current_schema(engine, state)
    try:
        await seed_demo_profile(ingestion, session_factory)
    except Exception:  # noqa: BLE001 - the demo is optional
        logger.exception("could not create the demo profile")


def create_app(
    settings: Settings | None = None,
    *,
    session_factory: async_sessionmaker | None = None,
    github_client: GitHubClient | None = None,
    domain_inference: DomainInference | None = None,
) -> FastAPI:
    """Build a fully wired TRACE application.

    Defaults build an engine from ``settings.database_url`` and a live
    ``GitHubClient``. Tests pass their own ``session_factory`` and a mocked
    ``GitHubClient`` to stay fully offline.
    """
    settings = settings or get_settings()
    # Render always sets RENDER=true. Its services are served over HTTPS, so
    # cookies without Secure there mean SESSION_COOKIE_SECURE was not set.
    if os.environ.get("RENDER") == "true" and not settings.session_cookie_secure:
        logger.warning(
            "running on Render without SESSION_COOKIE_SECURE=true: session and "
            "OAuth state cookies are sent without the Secure flag"
        )

    owns_engine = session_factory is None
    engine: AsyncEngine | None = None
    if owns_engine:
        engine = build_engine(settings.database_url)
        session_factory = build_session_factory(engine)

    github = github_client or GitHubClient(settings)
    worker = IngestionJobWorker(
        session_factory,
        github,
        domain_inference=domain_inference,
        concurrency=settings.sync_worker_concurrency,
        language_repos_limit=settings.ingestion_language_repos_limit,
        job_timeout_seconds=settings.sync_job_timeout_seconds,
        recovery_interval_seconds=settings.sync_job_recovery_interval_seconds,
        # The app's own settings (injected or loaded once above), never a
        # second, independent Settings() read from the environment.
        settings=settings,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        prepare_task: asyncio.Task | None = None
        if owns_engine and engine is not None:
            # Never let an unreachable database or an unmigrated schema crash
            # startup: the process stays up, /health reports "degraded" (503)
            # with the reason, and the check repeats until it passes.
            prepare_task = asyncio.create_task(
                _prepare_database(
                    engine,
                    _app.state,
                    session_factory,
                    IngestionService(github, session_factory, domain_inference),
                ),
                name="prepare-database",
            )
        _app.state.prepare_task = prepare_task
        if settings.code_signals_enabled:
            install_output()
        await worker.start()
        try:
            yield
        finally:
            if prepare_task is not None:
                prepare_task.cancel()
                await asyncio.gather(prepare_task, return_exceptions=True)
            await worker.stop()
            # After the workers: a slice they cut off still logs its summary.
            if settings.code_signals_enabled:
                remove_output()
            await _app.state.oauth_client.aclose()
            if owns_engine:
                await engine.dispose()

    app = FastAPI(
        title=f"{settings.app_name} API",
        version=settings.app_version,
        lifespan=lifespan,
    )
    app.state.settings = settings
    # Apps that own their engine verify the schema revision at startup; apps
    # given a session factory (tests) do not.
    app.state.schema_version = SchemaVersion(
        SchemaState.PENDING if owns_engine else SchemaState.UNCHECKED
    )
    app.state.prepare_task = None
    app.state.session_factory = session_factory
    app.state.ingestion_worker = worker
    app.state.oauth_client = httpx.AsyncClient(
        timeout=settings.github_timeout_seconds
    )

    register_exception_handlers(app)

    app.include_router(routes_health.router)
    app.include_router(routes_auth.router)
    app.include_router(routes_developers.router, prefix=settings.api_v1_prefix)
    app.include_router(routes_sync.router, prefix=settings.api_v1_prefix)
    app.include_router(routes_me.router, prefix=settings.api_v1_prefix)

    # When the SPA has been built (frontend/dist exists) it is served at "/".
    # Router registration above happens first, so /api, /auth, /health,
    # /docs and /openapi.json keep precedence; the SPA mount only owns the
    # root and its static assets. The SPA uses hash-based routing, so no
    # server-side fallback is required for client-side routes.
    dist_dir = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if settings.serve_spa and dist_dir.is_dir():
        app.mount(
            "/",
            StaticFiles(directory=dist_dir, html=True),
            name="spa",
        )
    else:
        logging.getLogger(__name__).warning(
            "frontend/dist not found (serve_spa=%s) - serving API JSON at /",
            settings.serve_spa,
        )

        @app.get("/")
        async def root() -> dict:
            return {
                "app": settings.app_name,
                "version": settings.app_version,
                "docs": "/docs",
            }

    return app


app = create_app()