"""Application configuration loaded from environment variables / .env."""

import re
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# A full or abbreviated Git commit SHA.
_COMMIT_SHA = re.compile(r"[0-9a-f]{7,40}")


class Settings(BaseSettings):
    """Runtime configuration for TRACE.

    Values are read from environment variables or a local ``.env`` file.
    See ``.env.example`` for the full list and descriptions.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "TRACE"
    app_version: str = "0.3.0"

    # Commit this process was deployed from, reported by ``/health`` so the
    # release can tell which build answered. Render sets ``RENDER_GIT_COMMIT``
    # ("the commit SHA for a service or deploy") at build time and at runtime
    # on every runtime. Unset or not a hex SHA (local runs, tests): ``None``.
    render_git_commit: str | None = None

    @field_validator("render_git_commit")
    @classmethod
    def _normalize_commit(cls, value: str | None) -> str | None:
        commit = (value or "").strip().lower()
        return commit if _COMMIT_SHA.fullmatch(commit) else None

    api_v1_prefix: str = "/api/v1"

    # Async SQLAlchemy URL. Plain ``postgres://`` / ``postgresql://`` URLs
    # (as used by hosted providers such as Render) are normalized to the
    # ``postgresql+psycopg://`` driver automatically.
    database_url: str = "postgresql+psycopg://trace:trace@localhost:5432/trace"

    @field_validator("database_url")
    @classmethod
    def _normalize_database_url(cls, value: str) -> str:
        if value.startswith("postgresql+psycopg://"):
            return value
        if value.startswith("postgresql://"):
            return "postgresql+psycopg://" + value[len("postgresql://") :]
        if value.startswith("postgres://"):
            return "postgresql+psycopg://" + value[len("postgres://") :]
        return value

    # Optional GitHub Personal Access Token (fine-grained or classic).
    # Without a token the client is unauthenticated (60 req/hour IP limit).
    github_token: str | None = None
    github_api_url: str = "https://api.github.com"
    github_timeout_seconds: float = 15.0
    github_retries: int = 2
    # Longest Retry-After (seconds) a sync will sleep through; longer waits
    # fail the sync with a rate-limit error instead of blocking a worker.
    github_max_retry_wait_seconds: float = 60.0

    # GitHub OAuth (see app/api/routes_auth.py). Optional in v0.3.
    github_oauth_client_id: str | None = None
    github_oauth_client_secret: str | None = None
    github_oauth_token_url: str = "https://github.com/login/oauth/access_token"

    # Application session cookie (issued on GitHub OAuth success).
    session_max_age_days: int = 30
    # Secure flag for TRACE's cookies (session and OAuth state). Production is
    # served over HTTPS and must set SESSION_COOKIE_SECURE=true (render.yaml
    # does). The default stays False so plain-HTTP local development, where
    # browsers drop Secure cookies, can still sign in.
    session_cookie_secure: bool = False

    # Ingestion bounds keep a single sync bounded and demo-friendly.
    ingestion_events_per_page: int = 30
    ingestion_events_max_pages: int = 3
    ingestion_repos_per_page: int = 100
    ingestion_repos_max_pages: int = 2
    ingestion_language_repos_limit: int = 10

    # Number of background ingestion workers pulling from the in-process queue.
    sync_worker_concurrency: int = 2
    # A sync running longer is cancelled and marked failed (rolled back).
    sync_job_timeout_seconds: float = 900.0
    # How often queued jobs lost from memory are re-enqueued and running jobs
    # older than the timeout (plus a grace period) are marked failed.
    sync_job_recovery_interval_seconds: float = 60.0

    # When true (default) and a built ``frontend/dist`` exists at serve time,
    # the FastAPI app mounts the TRACE SPA static assets at ``/``. Disable with
    # ``SERVE_SPA=false`` in CI/tests where no built assets exist.
    serve_spa: bool = True


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance (env vars are read once)."""
    return Settings()