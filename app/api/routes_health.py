"""Operational endpoints: health checks."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.deps import get_db
from app.schema_version import SchemaState, SchemaVersion
from app.schemas import HealthResponse

router = APIRouter(tags=["operations"])


@router.get("/livez")
async def livez() -> dict[str, str]:
    """Liveness probe: the process is up. Deliberately ignores the database.

    Hosting platforms restart instances and cancel deploys when this fails,
    neither of which helps during a database outage. Use ``/health`` for
    database readiness.
    """
    return {"status": "ok"}


@router.get("/health", response_model=HealthResponse)
async def health(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Liveness + database-readiness probe.

    Degraded (503) when the database is unreachable or when the startup check
    found the schema at the wrong Alembic revision (missing, outdated or
    unrecognized). The revision is read at startup, never changed here, and
    not re-read per request: ``schema_status`` describes the database as this
    process found it when it started. ``commit`` identifies the running
    deploy, so the release (``scripts.render_deploy``) only accepts an answer
    from the build it deployed, which checked the schema after the migration.
    """
    settings: Settings = request.app.state.settings
    schema: SchemaVersion = getattr(
        request.app.state, "schema_version", SchemaVersion(SchemaState.UNCHECKED)
    )
    database_ok = True
    try:
        await db.execute(text("SELECT 1"))
    except Exception:
        database_ok = False
    healthy = database_ok and not schema.is_mismatch
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "status": "ok" if healthy else "degraded",
            "database": "ok" if database_ok else "unavailable",
            "schema_status": str(schema.state),
            "version": settings.app_version,
            "commit": settings.render_git_commit,
        },
    )
