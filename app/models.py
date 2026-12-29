"""SQLAlchemy ORM models for TRACE's PostgreSQL persistence layer.

Tables:

* ``developers``      - developer/user accounts synced from GitHub
* ``repositories``    - repositories owned by a developer
* ``github_events``   - normalized, immutable GitHub activity events
* ``sync_jobs``       - background ingestion jobs (async processing status)

M1.5 deep ingestion (revision 0005), each row in one owner's partition:

* ``repository_sync_state``         - per-repository selection, cursors, status
* ``commits``                       - commit metadata (no patches, no emails)
* ``commit_files``                  - changed-file metadata of a commit (no
                                      patches, no file contents)
* ``pull_requests``                 - pull requests of a selected repository
* ``pull_request_heads``            - every head SHA a pull request was seen at
* ``pull_request_reviews``          - review metadata (reviewer, state, time)
* ``repository_manifests``          - dependency/configuration manifests seen
                                      (path, blob SHA, parse status; no content)
* ``manifest_dependencies``         - what each manifest blob declares
* ``ingestion_coverage_intervals``  - what was listed, excluded or unavailable
* ``repository_storage_usage``      - cumulative row counters per repository

Every M1.5 table references its repository through ``(repository_id,
owner_id)`` -> ``repositories (id, owner_id)``, so the database itself keeps
one owner's facts from pointing at another owner's repository.
"""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class Developer(Base, TimestampMixin):
    __tablename__ = "developers"
    __table_args__ = (
        UniqueConstraint("username", name="uq_developers_username"),
        UniqueConstraint("github_id", name="uq_developers_github_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    github_id: Mapped[int] = mapped_column(Integer, nullable=True)
    username: Mapped[str] = mapped_column(String(39), nullable=False, index=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    html_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    company: Mapped[str | None] = mapped_column(String(255), nullable=True)
    location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    followers: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    following: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    public_repos: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Only explicitly marked demo identities may be viewed without a fetch owner.
    is_demo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # OAuth access token for this developer (used for their syncs only).
    # Never exposed by the API.
    github_token: Mapped[str | None] = mapped_column(String(512), nullable=True)


class Repository(Base, TimestampMixin):
    __tablename__ = "repositories"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "github_id", name="uq_repositories_owner_github_id"
        ),
        # A name identifies one *current* repository per owner. A row whose
        # name GitHub has given to another repository (renamed, or deleted
        # and recreated) is marked ``name_superseded_at`` and kept with its
        # history; identity is ``(owner_id, github_id)`` (revision 0004).
        Index(
            "uq_repositories_owner_current_full_name",
            "owner_id",
            "full_name",
            unique=True,
            postgresql_where=text("name_superseded_at IS NULL"),
        ),
        # Target of the composite (repository_id, owner_id) foreign keys of
        # the M1.5 tables (revision 0004).
        UniqueConstraint("id", "owner_id", name="uq_repositories_id_owner"),
        Index("ix_repositories_developer_id", "developer_id"),
        Index("ix_repositories_owner_id", "owner_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    developer_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=True
    )
    github_id: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    html_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    homepage: Mapped[str | None] = mapped_column(String(512), nullable=True)
    default_branch: Mapped[str | None] = mapped_column(String(100), nullable=True)
    language: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Language byte counts, e.g. {"Python": 1287, "HTML": 300}
    languages: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # GitHub topics, e.g. ["api", "python"]
    topics: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Inferred coarse technical domains, e.g. ["backend", "devops"]
    domains: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # True when the repository is private on GitHub. Owner-only data: it must
    # never be served through public developer profile endpoints.
    is_private: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_fork: Mapped[bool] = mapped_column(nullable=False, default=False)
    stargazers_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    forks_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    open_issues_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    watchers_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    github_created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    github_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pushed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Set when another GitHub repository took this row's full_name while this
    # one was absent from the sync; cleared when this github_id is listed
    # again. Superseded rows are hidden from profiles and never deep-synced
    # by name, but their commits, coverage and events are kept.
    name_superseded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class GithubEvent(Base):
    __tablename__ = "github_events"
    __table_args__ = (
        # Idempotency key: the same GitHub event must never be stored twice
        # for the same developer, regardless of how many times it is ingested.
        UniqueConstraint(
            "owner_id",
            "developer_id",
            "provider",
            "github_event_id",
            name="uq_github_event_identity",
        ),
        Index("ix_github_events_developer_occurred", "developer_id", "occurred_at"),
        Index("ix_github_events_owner_id", "owner_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    developer_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=True
    )
    repository_id: Mapped[int | None] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), nullable=True
    )
    provider: Mapped[str] = mapped_column(String(32), default="github", nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    github_event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # Visibility snapshot at ingestion: True when the event is associated with
    # a private GitHub repository. Set alongside ``repositories.is_private``
    # and enforced (along with the repo flag) at profile-read time.
    is_private: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class FetchedDeveloper(Base):
    """A private record that a TRACE user fetched a GitHub identity."""

    __tablename__ = "fetched_developers"
    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "developer_id",
            name="uq_fetched_developers_owner_target",
        ),
        Index("ix_fetched_developers_owner_id", "owner_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    developer_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


JOB_KIND_PROFILE = "profile"
JOB_KIND_DEEP = "deep"


class SyncJob(Base):
    __tablename__ = "sync_jobs"
    __table_args__ = (
        Index("ix_sync_jobs_developer_username", "developer_username"),
        # One deep job per owner may be queued or running: a token is never
        # driven by two deep workers (e.g. old and new instance in a deploy).
        Index(
            "uq_sync_jobs_one_active_deep_per_owner",
            "owner_id",
            unique=True,
            postgresql_where=text("kind = 'deep' AND status IN ('queued', 'running')"),
        ),
        CheckConstraint("kind IN ('profile', 'deep')", name="ck_sync_jobs_kind"),
        CheckConstraint("signals_charged_ms >= 0", name="ck_sync_jobs_signals_charged"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid4())
    )
    developer_username: Mapped[str] = mapped_column(String(39), nullable=False)
    developer_id: Mapped[int | None] = mapped_column(
        ForeignKey("developers.id", ondelete="SET NULL"), nullable=True
    )
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=True
    )
    # When True the worker may run this job with the developer's stored OAuth
    # token (which exposes private data). Only the account owner may create a
    # token-backed job; everyone else's syncs run anonymously (public only).
    use_token: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # queued | running | succeeded | failed
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    events_fetched: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    events_persisted: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    events_duplicates: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    repositories_synced: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Exact pagination result of a succeeded sync: True when a page limit
    # stopped the fetch while GitHub may hold more. NULL = unknown (job not
    # succeeded, or recorded before revision 0003).
    repositories_truncated: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    events_truncated: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    # --- revision 0004: deep (M1.5) jobs, pause and resume ------------------
    # profile = the M1 developer sync; deep = M1.5 commit ingestion.
    kind: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=JOB_KIND_PROFILE,
        # Kept in the schema so code that predates the column (the M1 release
        # during the migrate-before-deploy window) can still insert jobs.
        server_default=text("'profile'"),
    )
    # A queued job is not claimed before this time (rate-limit pause).
    not_before: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Why the job last paused: budget_reserve | primary_limit |
    # secondary_limit | retry_after | unobserved_budget | time_slice.
    paused_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    budget_postponements: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # Rate-limit headers observed at the last pause (observability only).
    rate_limit_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rate_limit_remaining: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rate_limit_reset_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Repository selection of a deep job. NULL = not determined (yet).
    inventory_complete: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    repos_eligible: Mapped[int | None] = mapped_column(Integer, nullable=True)
    repos_selected: Mapped[int | None] = mapped_column(Integer, nullable=True)
    repos_excluded: Mapped[int | None] = mapped_column(Integer, nullable=True)
    repos_truncated: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Cumulative over all slices of a deep job.
    commits_discovered: Mapped[int | None] = mapped_column(Integer, nullable=True)
    commit_details_fetched: Mapped[int | None] = mapped_column(Integer, nullable=True)
    commit_details_unavailable: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    # Changed-file rows stored by the job (revision 0006).
    commit_files_stored: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Pull requests stored or refreshed, and reviews stored (revision 0007).
    pulls_ingested: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pull_reviews_stored: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Manifest blobs parsed (or recorded unparsed) by the job (revision 0008).
    manifests_ingested: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Code signals (revision 0009), written only while they are enabled, and
    # deferred so that nothing reads them otherwise. Scanning time charged to
    # the job: all it has left before a scan, corrected after it, so a crash
    # leaves too much charged, never too little. And why it stopped scanning:
    # job_budget | slow_file | unfinished_scan (a scan is running, or was cut).
    signals_charged_ms: Mapped[int | None] = mapped_column(
        Integer, nullable=True, deferred=True
    )
    signals_stopped_reason: Mapped[str | None] = mapped_column(
        String(16), nullable=True, deferred=True
    )
    # True when a succeeded deep job left work undone (cap, unavailable data,
    # pending details); NULL until the job succeeds.
    deep_incomplete: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AuthSession(Base):
    """An opaque application session linking a browser to a Developer.

    Created on GitHub OAuth success; the raw token is given to the browser as
    an HttpOnly cookie and only its SHA-256 digest is stored here. Sessions
    expire after ``settings.session_max_age_days``.
    """

    __tablename__ = "auth_sessions"
    __table_args__ = (
        UniqueConstraint("token_digest", name="uq_auth_sessions_token_digest"),
        Index("ix_auth_sessions_developer_id", "developer_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    developer_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    # SHA-256 hex digest of the opaque session token handed to the browser.
    token_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


# --- M1.5 deep ingestion (revision 0005) -------------------------------------


def _repository_fk(table: str) -> ForeignKeyConstraint:
    """``(repository_id, owner_id)`` -> ``repositories (id, owner_id)``."""
    return ForeignKeyConstraint(
        ["repository_id", "owner_id"],
        ["repositories.id", "repositories.owner_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_repository_owner",
    )


def _job_fk() -> ForeignKey:
    # Plain FK: a composite SET NULL would also null owner_id.
    return ForeignKey("sync_jobs.id", ondelete="SET NULL")


SELECTION_SELECTED = "selected"
SELECTION_EXCLUDED_LIMIT = "excluded_limit"
SELECTION_INELIGIBLE_WINDOW = "ineligible_window"


class RepositorySyncState(Base, TimestampMixin):
    """Deep-sync state of one repository in one owner's partition.

    Holds the repository's selection, the commit stream's cursors and the
    current run's budget. Coverage itself is in
    ``ingestion_coverage_intervals``; this row only says where to resume.
    """

    __tablename__ = "repository_sync_state"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "repository_id", name="uq_repository_sync_state_repository"
        ),
        _repository_fk("repository_sync_state"),
        CheckConstraint(
            "selection_status IS NULL OR selection_status IN "
            "('selected', 'excluded_limit', 'ineligible_window')",
            name="ck_repository_sync_state_selection_status",
        ),
        CheckConstraint(
            "commits_status IN ('never', 'ok', 'not_found', 'forbidden', "
            "'empty', 'error')",
            name="ck_repository_sync_state_commits_status",
        ),
        CheckConstraint(
            "run_commits_used >= 0", name="ck_repository_sync_state_run_budget"
        ),
        CheckConstraint(
            "run_file_rows_used >= 0",
            name="ck_repository_sync_state_run_file_budget",
        ),
        CheckConstraint(
            "pulls_status IN ('never', 'ok', 'not_found', 'forbidden', 'error')",
            name="ck_repository_sync_state_pulls_status",
        ),
        CheckConstraint(
            "run_pulls_used >= 0", name="ck_repository_sync_state_run_pulls_budget"
        ),
        CheckConstraint(
            "manifests_status IN ('never', 'ok', 'not_found', 'forbidden', "
            "'empty', 'error')",
            name="ck_repository_sync_state_manifests_status",
        ),
        CheckConstraint(
            "signals_checked_at IS NULL OR signals_head_sha IS NOT NULL",
            name="ck_repository_sync_state_signals_checked",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(Integer, nullable=False)

    # Selection (architecture §4): selected | excluded_limit |
    # ineligible_window. NULL = never part of an inventory.
    selection_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    selection_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    selected_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    selection_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)

    # Commit stream. never | ok | not_found | forbidden | empty | error.
    commits_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="never"
    )
    # Short, secret-free description of the last commit-stream failure.
    commits_last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Newest committed_at ingested, and the default-branch head at the end of
    # the last complete pass (the head check of an incremental pass).
    cursor_committed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cursor_head_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    cursor_pushed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Coverage is resolved (ingested, excluded or unavailable intervals, no
    # gap) over [commits_resolved_from, commits_resolved_to). NULL = nothing
    # resolved yet. Backfill continues below resolved_from down to the
    # window start; incremental passes continue from resolved_to.
    commits_resolved_from: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    commits_resolved_to: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # True once the initial backfill reached the window start or the cap;
    # older ranges are then only reachable by a deliberate future backfill.
    commits_backfill_done: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )

    # The run (job) whose budget run_commits_used counts. A different job
    # starts a fresh budget; a resumed slice of the same job continues it.
    run_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    run_commits_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Changed-file rows stored for this repository by run_job_id (architecture
    # §7.1: at most deep_file_rows_per_repo_run per repository per run), and
    # the last run that ran out of it (revision 0006). The file checkpoint is
    # the data: commits whose files_status is still 'pending'.
    run_file_rows_used: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    file_budget_exhausted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    file_budget_exhausted_job_id: Mapped[str | None] = mapped_column(
        _job_fk(), nullable=True
    )

    # Pull-request stream (revision 0007). Listed newest-updated first down
    # to pulls_cursor_updated_at (the newest stored updated_at after the last
    # complete listing; the active window's start before the first). The
    # checkpoint is the data: an interrupted listing starts over from the
    # top, and pull requests already stored unchanged are skipped (and do
    # not count against the run's budget). pulls_listed_job_id: the job whose
    # listing ended (completely, or at the budget: pulls_listing_complete).
    pulls_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="never", server_default=text("'never'")
    )
    pulls_last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    pulls_cursor_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pulls_listed_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    pulls_listing_complete: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Pull requests stored or refreshed for this repository by run_job_id
    # (architecture decision 5: at most deep_pulls_per_repo_run per run).
    run_pulls_used: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    # Manifest stream (revision 0008). manifests_head_sha: the default-branch
    # head whose tree was fully processed (unchanged head -> nothing to do).
    # manifests_coverage_reason: why that tree's manifests are only partly
    # covered ('tree_truncated', 'manifest_cap'), NULL when fully.
    manifests_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="never", server_default=text("'never'")
    )
    manifests_last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    manifests_head_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    manifests_coverage_reason: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )

    # Code signals (revision 0009), like the job's. The head whose tree the
    # stored signals were compared with, and when that was last confirmed;
    # NULL while a pass is running or after it could not compare. The states
    # hold only if checked_at is set and signals_head_sha = manifests_head_sha.
    signals_head_sha: Mapped[str | None] = mapped_column(
        String(40), nullable=True, deferred=True
    )
    signals_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, deferred=True
    )

    # Outcome of the last pass (architecture §9.1 pass_complete).
    last_pass_complete: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_pass_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    last_pass_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


DETAIL_PENDING = "pending"
DETAIL_FETCHED = "fetched"
DETAIL_UNAVAILABLE = "unavailable"

FILES_PENDING = "pending"
FILES_COMPLETE = "complete"
FILES_NOT_APPLICABLE = "not_applicable"
FILES_EXCLUDED = "excluded"
FILES_UNAVAILABLE = "unavailable"


class Commit(Base):
    """One commit by the developer, in one owner's partition.

    Metadata only: no patch, no file contents, no email addresses. Rows are
    retained; budgets, age and loss of selection never delete them.
    """

    __tablename__ = "commits"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "repository_id", "sha", name="uq_commits_repository_sha"
        ),
        UniqueConstraint("id", "owner_id", name="uq_commits_id_owner"),
        # Target of commit_files' (commit_id, owner_id, repository_id) key: a
        # file row's owner and repository are its commit's (revision 0006).
        UniqueConstraint(
            "id", "owner_id", "repository_id", name="uq_commits_id_owner_repository"
        ),
        _repository_fk("commits"),
        Index(
            "ix_commits_owner_developer_committed",
            "owner_id",
            "developer_id",
            "committed_at",
        ),
        Index("ix_commits_repository_committed", "repository_id", "committed_at"),
        # The detail backlog (architecture §7.2), newest first.
        Index(
            "ix_commits_detail_pending",
            "owner_id",
            "repository_id",
            "committed_at",
            postgresql_where=text("detail_status = 'pending'"),
        ),
        Index(
            "ix_commits_files_pending",
            "owner_id",
            "repository_id",
            "committed_at",
            postgresql_where=text("files_status = 'pending'"),
        ),
        CheckConstraint("sha ~ '^[0-9a-f]{40}$'", name="ck_commits_sha"),
        CheckConstraint(
            "detail_status IN ('pending', 'fetched', 'unavailable')",
            name="ck_commits_detail_status",
        ),
        CheckConstraint(
            "files_status IN ('pending', 'complete', 'not_applicable', "
            "'excluded', 'unavailable')",
            name="ck_commits_files_status",
        ),
        # Detail not fetched yet => files cannot be anything but pending;
        # detail unavailable => files unavailable too.
        CheckConstraint(
            "detail_status <> 'pending' OR files_status = 'pending'",
            name="ck_commits_pending_detail_files",
        ),
        CheckConstraint(
            "detail_status <> 'unavailable' OR files_status = 'unavailable'",
            name="ck_commits_unavailable_detail_files",
        ),
        CheckConstraint(
            "detail_status = 'fetched' OR (additions IS NULL AND deletions IS NULL)",
            name="ck_commits_stats_need_detail",
        ),
        CheckConstraint(
            "files_status <> 'pending' OR files_stored = 0",
            name="ck_commits_pending_files_empty",
        ),
        CheckConstraint(
            "files_status <> 'complete' OR files_expected IS NULL "
            "OR files_stored = files_expected",
            name="ck_commits_complete_files",
        ),
        CheckConstraint(
            "files_status <> 'excluded' OR files_stored > 0",
            name="ck_commits_excluded_files",
        ),
        CheckConstraint(
            "unavailable_attempts >= 0 AND files_stored >= 0",
            name="ck_commits_counts",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # The developer whose work this is (the commits were listed with
    # author=<developer>). Plain FK: a transferred repository must not
    # re-attribute authorship.
    developer_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    sha: Mapped[str] = mapped_column(String(40), nullable=False)
    # Source link (provenance): the commit's page on GitHub.
    html_url: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # GitHub account links; NULL when GitHub could not match the email.
    author_github_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    author_login: Mapped[str | None] = mapped_column(String(39), nullable=True)
    author_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    committer_github_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    committer_login: Mapped[str | None] = mapped_column(String(39), nullable=True)
    committer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Git-supplied dates (can be set freely by the author): provenance only.
    authored_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    committed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    message: Mapped[str] = mapped_column(Text, nullable=False)
    message_truncated: Mapped[bool] = mapped_column(Boolean, nullable=False)
    parent_shas: Mapped[list[str]] = mapped_column(ARRAY(String(40)), nullable=False)

    # Detail (GET /repos/{o}/{r}/commits/{sha}), fetched once per commit.
    detail_status: Mapped[str] = mapped_column(String(16), nullable=False)
    additions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deletions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # not_found | conflict | too_large | server_error | forbidden
    unavailable_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    unavailable_attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # File coverage (architecture §7.3): pending (not ingested yet: detail
    # pending, budget exhausted, or the run ended), complete, not_applicable
    # (no changed files), unavailable (GitHub could not provide them, or more
    # than its 3,000-file ceiling). Rows recorded before file ingestion
    # existed stay pending with reason 'file_ingestion_not_enabled'.
    files_status: Mapped[str] = mapped_column(String(16), nullable=False)
    files_stored: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Exact number of changed files when known (first page not full).
    files_expected: Mapped[int | None] = mapped_column(Integer, nullable=True)
    files_excluded_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    files_status_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    files_status_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    files_status_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Provenance.
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    first_seen_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    last_seen_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)


class CommitFile(Base):
    """One changed file of a commit, as GitHub's commit detail lists it.

    Metadata only: path, change status, line counts, the previous path of a
    rename, and whether GitHub offered a patch. Never the patch or the
    file's contents. A commit's files are written all at once, with its
    ``files_status``, so a commit has either all of its rows or none.
    Retained like commits: removed only with the repository or the commit.
    """

    __tablename__ = "commit_files"
    __table_args__ = (
        # One row per path in a commit. Keyed on a digest so arbitrarily long
        # paths stay indexable.
        UniqueConstraint(
            "owner_id", "commit_id", "path_md5", name="uq_commit_files_commit_path"
        ),
        # Target of commit_file_signals' ownership foreign key.
        UniqueConstraint(
            "id",
            "owner_id",
            "repository_id",
            name="uq_commit_files_id_owner_repository",
        ),
        ForeignKeyConstraint(
            ["commit_id", "owner_id", "repository_id"],
            ["commits.id", "commits.owner_id", "commits.repository_id"],
            ondelete="CASCADE",
            name="fk_commit_files_commit",
        ),
        _repository_fk("commit_files"),
        Index("ix_commit_files_repository", "owner_id", "repository_id"),
        CheckConstraint(
            "(additions IS NULL OR additions >= 0) "
            "AND (deletions IS NULL OR deletions >= 0)",
            name="ck_commit_files_counts",
        ),
        CheckConstraint(
            "is_binary IS NOT TRUE OR NOT patch_available",
            name="ck_commit_files_binary_patch",
        ),
        CheckConstraint("path <> ''", name="ck_commit_files_path"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(Integer, nullable=False)
    commit_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    path_md5: Mapped[str] = mapped_column(
        String(32), Computed("md5(path)", persisted=True), nullable=False
    )
    # The path before a rename or copy, when GitHub reports one.
    previous_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    # GitHub's file status: added, removed, modified, renamed, copied,
    # changed or unchanged (stored as reported).
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    additions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deletions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # GitHub sent a textual patch for the file (the patch is never stored).
    patch_available: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # TRUE: no patch for an added, removed or modified file with no line
    # changes, which is how GitHub presents a binary diff (a mode-only change
    # looks the same). FALSE: a patch was present. NULL: cannot tell (no
    # patch for another reason, e.g. a rename without changes or a diff too
    # large for GitHub to include).
    is_binary: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    first_seen_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


HEAD_SAME = "same"
HEAD_CHANGED = "changed"
HEAD_MOVED = "moved"
HEAD_NOT_PRESENT = "not_present"


class CommitFileSignals(Base):
    """What the code signal scanner found in the lines a commit added to a file.

    Codes from the scanner's fixed list, never patch text. No row: the file was
    never scanned (not eligible, ingested before scanning was enabled, or the
    row could not be saved). Removed only with its file row.
    """

    __tablename__ = "commit_file_signals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["commit_file_id", "owner_id", "repository_id"],
            ["commit_files.id", "commit_files.owner_id", "commit_files.repository_id"],
            ondelete="CASCADE",
            name="fk_commit_file_signals_file",
        ),
        Index("ix_commit_file_signals_repository", "owner_id", "repository_id"),
        CheckConstraint(
            "status IN ('extracted', 'no_patch', 'incomplete_patch', 'oversized', "
            "'budget_skipped', 'failed')",
            name="ck_commit_file_signals_status",
        ),
        CheckConstraint(
            "status = 'extracted' OR cardinality(codes) = 0",
            name="ck_commit_file_signals_codes",
        ),
        CheckConstraint(
            "head_state IS NULL OR head_state IN "
            "('same', 'changed', 'moved', 'not_present')",
            name="ck_commit_file_signals_head_state",
        ),
    )

    commit_file_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(Integer, nullable=False)
    extractor_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    codes: Mapped[list[str]] = mapped_column(ARRAY(String(64)), nullable=False)
    # GitHub's hash of the file at that commit, to recognise it on the head.
    blob_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # same | changed | moved | not_present on the head the repository's state
    # names; NULL = not compared.
    head_state: Mapped[str | None] = mapped_column(String(16), nullable=True)


BODY_STORED = "stored"
BODY_EMPTY = "empty"
BODY_TRUNCATED = "truncated"
BODY_OTHER_AUTHOR = "not_stored_other_author"

REVIEWS_PENDING = "pending"
REVIEWS_COMPLETE = "complete"
REVIEWS_UNAVAILABLE = "unavailable"


class PullRequest(Base):
    """One pull request of a selected repository, in one owner's partition.

    The current metadata as GitHub last listed it (refreshed only when its
    ``updated_at`` changes). The description is stored only for pull
    requests the developer authored (architecture §8); other authors' text
    is never kept. Earlier head SHAs are kept in ``pull_request_heads``.
    """

    __tablename__ = "pull_requests"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "repository_id", "number", name="uq_pull_requests_number"
        ),
        # Target of the heads' and reviews' (pull_request_id, owner_id,
        # repository_id) keys, and of future PR file rows.
        UniqueConstraint(
            "id",
            "owner_id",
            "repository_id",
            name="uq_pull_requests_id_owner_repository",
        ),
        _repository_fk("pull_requests"),
        CheckConstraint("number > 0", name="ck_pull_requests_number"),
        CheckConstraint("state IN ('open', 'closed')", name="ck_pull_requests_state"),
        CheckConstraint(
            "body_status IN ('stored', 'empty', 'truncated', "
            "'not_stored_other_author')",
            name="ck_pull_requests_body_status",
        ),
        # The description is kept for the developer's own pull requests only.
        CheckConstraint(
            "(body IS NOT NULL) = (body_status IN ('stored', 'truncated')) "
            "AND (developer_authored = (body_status <> 'not_stored_other_author'))",
            name="ck_pull_requests_body_owner",
        ),
        CheckConstraint(
            "reviews_status IN ('pending', 'complete', 'unavailable')",
            name="ck_pull_requests_reviews_status",
        ),
        Index(
            "ix_pull_requests_reviews_pending",
            "owner_id",
            "repository_id",
            "gh_updated_at",
            postgresql_where=text("reviews_status = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(Integer, nullable=False)
    github_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    author_github_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    author_login: Mapped[str | None] = mapped_column(String(39), nullable=True)
    developer_authored: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # GitHub's state: open or closed (a merged pull request is closed with
    # merged_at set).
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    gh_created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    gh_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    merged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    base_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    head_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    head_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_status: Mapped[str] = mapped_column(String(24), nullable=False)
    # Reviews of the pull request as of gh_updated_at: pending (to fetch),
    # complete, unavailable (GitHub refused; retried when it next changes).
    reviews_status: Mapped[str] = mapped_column(String(16), nullable=False)
    reviews_status_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reviews_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    first_seen_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    last_seen_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


def _pull_request_fk(table: str) -> ForeignKeyConstraint:
    """A row's owner and repository are its pull request's."""
    return ForeignKeyConstraint(
        ["pull_request_id", "owner_id", "repository_id"],
        [
            "pull_requests.id",
            "pull_requests.owner_id",
            "pull_requests.repository_id",
        ],
        ondelete="CASCADE",
        name=f"fk_{table}_pull_request",
    )


class PullRequestHead(Base):
    """A head SHA a pull request was seen at (snapshots, never overwritten).

    Future pull-request file rows belong to one of these snapshots.
    """

    __tablename__ = "pull_request_heads"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "pull_request_id", "head_sha", name="uq_pull_request_heads_sha"
        ),
        _pull_request_fk("pull_request_heads"),
        _repository_fk("pull_request_heads"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(Integer, nullable=False)
    pull_request_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    head_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    first_seen_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PullRequestReview(Base):
    """A review of a pull request: reviewer, state and submission time only.

    The review's text is never stored. A review's state can change (a
    dismissal); the row is updated to what GitHub last reported.
    """

    __tablename__ = "pull_request_reviews"
    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "pull_request_id",
            "github_id",
            name="uq_pull_request_reviews_github_id",
        ),
        _pull_request_fk("pull_request_reviews"),
        _repository_fk("pull_request_reviews"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(Integer, nullable=False)
    pull_request_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    github_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reviewer_github_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reviewer_login: Mapped[str | None] = mapped_column(String(39), nullable=True)
    # APPROVED, CHANGES_REQUESTED, COMMENTED, DISMISSED or PENDING, as reported.
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    submitted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    first_seen_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


PARSE_PARSED = "parsed"
PARSE_PRESENCE_ONLY = "presence_only"
PARSE_TOO_LARGE = "too_large"
PARSE_INVALID = "invalid"
PARSE_ERROR = "error"


class RepositoryManifest(Base):
    """A dependency or configuration manifest at one blob SHA.

    Content-addressed: a changed file is a new row (new ``blob_sha``) and the
    earlier rows are kept as history, with ``is_current`` false. A manifest
    deleted from the default branch keeps its rows, none current. The file's
    contents are never stored, only what its dependencies say.
    """

    __tablename__ = "repository_manifests"
    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "repository_id",
            "path",
            "blob_sha",
            name="uq_repository_manifests_path_blob",
        ),
        UniqueConstraint(
            "id",
            "owner_id",
            "repository_id",
            name="uq_repository_manifests_id_owner_repository",
        ),
        _repository_fk("repository_manifests"),
        CheckConstraint(
            "parse_status IN ('parsed', 'presence_only', 'too_large', 'invalid', "
            "'error')",
            name="ck_repository_manifests_parse_status",
        ),
        CheckConstraint("size_bytes >= 0", name="ck_repository_manifests_size"),
        # At most one current row per path.
        Index(
            "uq_repository_manifests_current_path",
            "owner_id",
            "repository_id",
            "path",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(Integer, nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    manifest_type: Mapped[str] = mapped_column(String(32), nullable=False)
    blob_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    # The default-branch head the blob was first seen at.
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    # parsed | presence_only (format not parsed by design) | too_large (over
    # 256 KB, not fetched) | invalid (malformed or rejected) | error (GitHub
    # could not provide the blob; retried next run).
    parse_status: Mapped[str] = mapped_column(String(16), nullable=False)
    parse_error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parser_version: Mapped[str] = mapped_column(String(16), nullable=False)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False)
    first_seen_job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    parsed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ManifestDependency(Base):
    """One dependency a manifest blob declares (name, version text, scope)."""

    __tablename__ = "manifest_dependencies"
    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "manifest_id",
            "ecosystem",
            "name",
            "scope",
            name="uq_manifest_dependencies_entry",
        ),
        ForeignKeyConstraint(
            ["manifest_id", "owner_id", "repository_id"],
            [
                "repository_manifests.id",
                "repository_manifests.owner_id",
                "repository_manifests.repository_id",
            ],
            ondelete="CASCADE",
            name="fk_manifest_dependencies_manifest",
        ),
        _repository_fk("manifest_dependencies"),
        Index("ix_manifest_dependencies_name", "owner_id", "ecosystem", "name"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(Integer, nullable=False)
    manifest_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # npm, pypi, conda, cargo, go, maven, packagist, helm, docker,
    # github-actions, github-runner, engine.
    ecosystem: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    version_spec: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The dependency type as the manifest states it (e.g. dependencies,
    # devDependencies, dev, build, optional:docs, compile, test, base_image).
    scope: Mapped[str] = mapped_column(String(64), nullable=False)


COVERAGE_INGESTED = "ingested"
COVERAGE_EXCLUDED_BY_CAP = "excluded_by_cap"
COVERAGE_UNAVAILABLE = "unavailable"


class IngestionCoverageInterval(Base):
    """A half-open time range ``[range_start, range_end)`` of one stream.

    No row = not attempted. ``ingested`` means every item GitHub listed in
    the range is stored. Intervals of one (owner, repository, stream) never
    overlap: the writer holds the repository's sync-state row lock (deep
    work per owner is serial).
    """

    __tablename__ = "ingestion_coverage_intervals"
    __table_args__ = (
        _repository_fk("ingestion_coverage_intervals"),
        Index(
            "ix_ingestion_coverage_intervals_lookup",
            "owner_id",
            "repository_id",
            "stream",
            "range_start",
        ),
        CheckConstraint(
            "stream IN ('commits', 'pulls')", name="ck_coverage_intervals_stream"
        ),
        CheckConstraint(
            "status IN ('ingested', 'excluded_by_cap', 'unavailable')",
            name="ck_coverage_intervals_status",
        ),
        CheckConstraint("range_start < range_end", name="ck_coverage_intervals_range"),
        CheckConstraint(
            "status <> 'unavailable' OR reason IS NOT NULL",
            name="ck_coverage_intervals_unavailable_reason",
        ),
        CheckConstraint(
            "ingested_count >= 0 AND (listed_count IS NULL OR listed_count >= 0) "
            "AND (excluded_count IS NULL OR excluded_count >= 0)",
            name="ck_coverage_intervals_counts",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[int] = mapped_column(Integer, nullable=False)
    stream: Mapped[str] = mapped_column(String(16), nullable=False)
    range_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    range_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # Items GitHub listed in the range; NULL when it was never listed.
    listed_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ingested_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # Exact when the range was listed; NULL when skipped without listing.
    excluded_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # For unavailable: not_found | forbidden | empty_repository |
    # server_error | listing_overflow.
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    job_id: Mapped[str | None] = mapped_column(_job_fk(), nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class RepositoryStorageUsage(Base):
    """Cumulative stored rows of one repository in one owner's partition.

    Updated in the same transaction as every insert, so it equals the data.
    Per developer and per owner usage are sums over this table. Counters for
    later tables (files, pull requests, manifests) are added with them.
    """

    __tablename__ = "repository_storage_usage"
    __table_args__ = (
        _repository_fk("repository_storage_usage"),
        CheckConstraint(
            "commits_rows >= 0 AND coverage_interval_rows >= 0 AND text_bytes >= 0",
            name="ck_repository_storage_usage_counts",
        ),
        CheckConstraint(
            "commit_files_rows >= 0",
            name="ck_repository_storage_usage_commit_files",
        ),
        CheckConstraint(
            "pull_requests_rows >= 0 AND pull_request_heads_rows >= 0 "
            "AND pull_request_reviews_rows >= 0",
            name="ck_repository_storage_usage_pulls",
        ),
        CheckConstraint(
            "manifests_rows >= 0 AND manifest_dependency_rows >= 0",
            name="ck_repository_storage_usage_manifests",
        ),
        CheckConstraint(
            "code_signals_rows >= 0",
            name="ck_repository_storage_usage_code_signals",
        ),
    )

    repository_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("developers.id", ondelete="CASCADE"), primary_key=True
    )
    commits_rows: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    coverage_interval_rows: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0
    )
    commit_files_rows: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    pull_requests_rows: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    pull_request_heads_rows: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    pull_request_reviews_rows: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    manifests_rows: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    manifest_dependency_rows: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    # Server default only: while signals are off no statement names it.
    code_signals_rows: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0"), deferred=True
    )
    # octet_length of stored variable text (commit messages, file paths, PR
    # titles, bodies and branch names), kept equal to what is stored.
    text_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    first_ingested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_ingested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
