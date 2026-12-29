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

    # --- M1.5 deep commit ingestion (ingestion policies, not GitHub limits) ---
    # Off by default: when false no deep job is ever created, so existing
    # deployments behave exactly as before until this is enabled explicitly.
    deep_sync_enabled: bool = False
    # Default-deny allowlist of GitHub account ids (numeric, comma-separated)
    # whose deep jobs may be created and run while deep sync is enabled. Empty
    # means no account: enabling deep sync alone runs nothing. Ids, not
    # logins, because a login can be renamed or reused by another account.
    deep_sync_allowed_github_ids: str = ""
    # Initial historical window, in days.
    deep_history_days: int = 365
    # At most this many repositories (owned by the developer) are deep-synced.
    deep_max_repositories: int = 50
    # New commits discovered per repository per ingestion run (discovery and
    # detail share it). A budget, not a retention limit: stored commits stay.
    deep_commits_per_repo_run: int = 1000
    # Pull requests stored or refreshed per repository per ingestion run
    # (architecture decision 5). A budget, not a retention limit.
    deep_pulls_per_repo_run: int = 500
    # New changed-file rows stored per repository per ingestion run
    # (architecture §7.1). A budget, not a retention limit: stored rows stay.
    # At least GitHub's 3,000-file ceiling, so any single commit fits a fresh
    # run's budget (a commit's files are written all at once or not at all).
    deep_file_rows_per_repo_run: int = 50_000

    @field_validator("deep_sync_allowed_github_ids")
    @classmethod
    def _allowlist_is_github_ids(cls, value: str) -> str:
        ids = [part for part in re.split(r"[\s,]+", value.strip()) if part]
        for part in ids:
            if not part.isdigit() or int(part) <= 0:
                raise ValueError(
                    "deep_sync_allowed_github_ids must list numeric GitHub "
                    f"account ids separated by commas, got {part!r}"
                )
        return ",".join(str(i) for i in sorted({int(part) for part in ids}))

    @property
    def deep_sync_allowed_ids(self) -> frozenset[int]:
        if not self.deep_sync_allowed_github_ids:
            return frozenset()
        return frozenset(
            int(part) for part in self.deep_sync_allowed_github_ids.split(",")
        )

    def deep_sync_permits(self, github_id: int | None) -> bool:
        """Whether deep jobs may be created and run for this GitHub account."""
        return (
            self.deep_sync_enabled
            and github_id is not None
            and github_id in self.deep_sync_allowed_ids
        )

    @field_validator("deep_file_rows_per_repo_run")
    @classmethod
    def _file_budget_fits_one_commit(cls, value: int) -> int:
        if value < 3000:
            raise ValueError(
                "deep_file_rows_per_repo_run must be at least 3000 (GitHub's "
                "per-commit file ceiling)"
            )
        return value

    # Incremental runs re-list this many days before the covered end, to catch
    # commits whose dates were set or rewritten before they were pushed.
    deep_incremental_overlap_days: int = 7
    # Fraction of the observed GitHub rate limit kept free for the user's
    # other tools; deep work pauses when remaining falls to this reserve.
    deep_rate_limit_reserve_fraction: float = 0.40
    # Smallest gap between two deep requests (seconds).
    deep_min_request_interval_seconds: float = 0.25
    # Pacing when GitHub sends no rate-limit headers, and how many such
    # requests are allowed before pausing for deep_unobserved_pause_seconds.
    deep_unobserved_interval_seconds: float = 2.0
    deep_unobserved_max_requests: int = 200
    deep_unobserved_pause_seconds: float = 900.0
    # A paced wait longer than this (or than the rest of the slice) pauses
    # the job durably (not_before) instead of sleeping in the worker.
    deep_max_paced_wait_seconds: float = 30.0
    # A deep job works in slices of at most this long, then re-queues itself
    # so it never reaches sync_job_timeout_seconds.
    deep_time_slice_seconds: float = 600.0
    # Retries of a commit detail GitHub could not provide: at most this many
    # attempts in total, at least this many days apart.
    deep_detail_max_attempts: int = 3
    deep_detail_retry_days: int = 7

    # M2.10 code signals: deep sync also scans the Python patches it receives
    # and stores codes (never source). Off: nothing is scanned, read or
    # written. See the activation gate in docs/m2_10_code_signals.md first.
    code_signals_enabled: bool = False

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