"""Pydantic request/response schemas for the public API."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: str
    database: str
    # Alembic revision check: current, pending, unchecked, missing, outdated
    # or unrecognized (see app/schema_version.py).
    schema_status: str
    version: str
    # Commit of the running deploy (Render's RENDER_GIT_COMMIT); null when
    # the platform does not report one.
    commit: str | None = None


class SyncRequest(BaseModel):
    username: str = Field(min_length=1, max_length=39)


class SyncCreatedResponse(BaseModel):
    job_id: str
    developer_username: str
    status: str


class SyncJobResponse(BaseModel):
    id: str
    developer_username: str
    developer_id: int | None
    status: str
    error_message: str | None
    events_fetched: int
    events_persisted: int
    events_duplicates: int
    repositories_synced: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    # Most items one sync reads (per_page * max_pages). A succeeded job that
    # reached a limit is truncated: GitHub may hold more than was stored.
    # None while queued/running and for failed jobs: coverage is unknown.
    repositories_limit: int | None = None
    events_limit: int | None = None
    repositories_truncated: bool | None = None
    events_truncated: bool | None = None


class DomainAggregateResponse(BaseModel):
    repository_count: int
    repository_names: list[str]


class DomainSignalResponse(BaseModel):
    domain: str
    score: float
    confidence: str
    evidence: list[str]
    repository_count: int


class EventMonthResponse(BaseModel):
    month: str
    events: int


class DeveloperSummaryResponse(BaseModel):
    total_repositories: int
    total_events: int
    languages: dict[str, int]
    domains: dict[str, DomainAggregateResponse]
    domain_signals: list[DomainSignalResponse]
    events_by_domain: dict[str, int]
    activity: dict[str, int]
    events_per_month: list[EventMonthResponse]
    last_activity_at: datetime | None


class RepositorySummaryResponse(BaseModel):
    full_name: str
    name: str
    html_url: str | None
    description: str | None
    language: str | None
    languages: list[str]
    topics: list[str]
    domains: list[str]
    is_private: bool = False
    stargazers_count: int
    forks_count: int
    pushed_at: datetime | None
    event_count: int


class RecentActivityResponse(BaseModel):
    event_type: str
    resource_id: str | None
    repository: str | None
    occurred_at: datetime


class EvidenceSignalResponse(BaseModel):
    type: str
    value: str


class RepositoryEvidenceResponse(BaseModel):
    # Repository identity (owner/name); ``name`` is display-only.
    full_name: str
    name: str
    evidence: list[EvidenceSignalResponse]


class DomainIntelligenceResponse(BaseModel):
    name: str
    strength: str
    score: float
    repository_count: int
    repositories: list[RepositoryEvidenceResponse]


class DeveloperIntelligenceResponse(BaseModel):
    domains: list[DomainIntelligenceResponse] = Field(default_factory=list)


class SyncCoverageResponse(BaseModel):
    """How much of GitHub the newest successful sync behind a profile read."""

    # True only when the latest attempt succeeded without reaching a limit.
    # A truncated snapshot, or a newer queued/running/failed attempt, is not
    # complete.
    complete: bool
    # None when unknown (no successful sync behind the profile yet).
    repositories_truncated: bool | None
    events_truncated: bool | None
    repositories_limit: int
    events_limit: int
    # The successful sync the stored data comes from, if any.
    job_id: str | None
    synced_at: datetime | None
    latest_attempt_job_id: str | None = None
    latest_attempt_status: str | None = None


class DeveloperProfileResponse(BaseModel):
    username: str
    name: str | None
    avatar_url: str | None
    html_url: str | None
    bio: str | None
    location: str | None
    company: str | None
    public_repos: int
    followers: int
    following: int
    # True only on the authenticated owner's own profile (GET /me/profile),
    # which is the only response that may include private data.
    is_owner: bool = False
    is_fetched: bool = False
    # True for the built-in sample profile, which is visible without signing in.
    is_demo: bool = False
    summary: DeveloperSummaryResponse
    repositories: list[RepositorySummaryResponse]
    recent_activity: list[RecentActivityResponse]
    intelligence: DeveloperIntelligenceResponse | None = None
    # None when no successful sync stands behind the data (e.g. the demo).
    sync_coverage: SyncCoverageResponse | None = None


class MeResponse(BaseModel):
    username: str
    name: str | None
    avatar_url: str | None
    html_url: str | None


class DeveloperListItemResponse(BaseModel):
    username: str
    name: str | None
    avatar_url: str | None
    html_url: str | None
    public_repos: int
    total_events: int
    last_synced_at: datetime | None
    is_demo: bool = False


# --- M2.1 Backend/API Engineering evidence assessment ------------------------
# GET /api/v1/me/assessments/backend (owner only). Evidence items carry stable
# ids that signals and technologies reference, so a client (e.g. an Evidence
# Explorer) can trace every signal to its records and their GitHub sources.


class AssessmentPeriodResponse(BaseModel):
    start: datetime | None
    end: datetime | None


class AssessmentOverallPeriodResponse(AssessmentPeriodResponse):
    history_days: int


class AssessmentSyncResponse(BaseModel):
    # none | queued | paused | running | succeeded | interrupted | failed
    state: str
    job_id: str | None
    created_at: datetime | None
    finished_at: datetime | None
    deep_incomplete: bool | None
    paused_reason: str | None
    provisional: bool


class AssessmentCaveatResponse(BaseModel):
    # commits | changed_files | pulls | reviews | manifests
    stream: str
    repository: str
    issue: str


class AssessmentSignalResponse(BaseModel):
    # frameworks | api | persistence | testing | pull_requests | ownership
    key: str
    title: str
    # strong | moderate | limited | insufficient (implementation signals only)
    strength: str | None
    # observed_dependency | authored_manifest_change | corroborated_usage
    # (frameworks signal only)
    level: str | None
    summary: str
    why: str
    metrics: dict[str, int]
    period: AssessmentPeriodResponse
    evidence_ids: list[str]
    evidence_total: int
    # Merged authored pull requests linked to the evidence; never raise strength.
    corroboration_ids: list[str]
    streams: list[str]
    caveats: list[AssessmentCaveatResponse]
    cannot_infer: list[str]


class AssessmentTechnologyRepositoryResponse(BaseModel):
    repository: str
    level: str
    dependency_ids: list[str]
    manifest_change_ids: list[str]
    usage_ids: list[str]


class AssessmentTechnologyResponse(BaseModel):
    key: str
    label: str
    kind: str
    level: str
    level_explanation: str
    repositories: list[AssessmentTechnologyRepositoryResponse]


class AssessmentEvidenceResponse(BaseModel):
    id: str
    # commit_file | manifest_dependency | pull_request | review
    type: str
    # authored | reviewed | observed
    relation: str
    repository: str
    repository_id: int
    sha: str | None
    path: str | None
    change_status: str | None
    occurred_at: datetime | None
    url: str | None
    rules: list[str]
    explanations: list[str]
    shared_sha_repositories: list[str]
    number: int | None
    title: str | None
    state: str | None


class AssessmentExcludedResponse(BaseModel):
    id: str
    # commit | commit_file
    type: str
    repository: str
    sha: str
    path: str | None
    reason: str
    detail: str | None
    url: str | None
    committed_at: datetime | None


class AssessmentUnclassifiedResponse(BaseModel):
    """A file that may be backend work but is not counted as evidence."""

    id: str
    repository: str
    path: str
    # application | test
    file_kind: str
    # entry_point_not_classified | backend_directory_not_classified |
    # backend_directory_without_dependency | test_without_backend_scope
    reason: str
    detail: str
    authored_commits: int
    last_sha: str
    last_changed_at: datetime
    url: str | None


class AssessmentOwnershipResponse(BaseModel):
    repository: str
    is_fork: bool
    is_private: bool
    authored_paths: dict[str, int]
    authored_commits: int
    # Commits of this repository also found in another one (e.g. its fork's
    # origin) and counted there.
    shared_commits_counted_elsewhere: int
    first_authored_at: datetime | None
    last_authored_at: datetime | None
    shared_sha_repositories: list[str]


class AssessmentCoverageResponse(BaseModel):
    """One repository's coverage, one independent block per stream."""

    repository: str
    selection_status: str | None
    # synced | not_inventoried | excluded_by_cap | outside_window | not_synced
    # | unavailable. Only "synced" is deep-sync coverage.
    coverage_state: str
    commits: dict
    changed_files: dict
    pulls: dict
    reviews: dict
    manifests: dict


class BackendAssessmentResponse(BaseModel):
    developer: str
    rules_version: str
    # not_available | insufficient_evidence | assessed
    assessment_status: str
    provisional: bool
    sync: AssessmentSyncResponse
    period: AssessmentOverallPeriodResponse
    coverage: list[AssessmentCoverageResponse]
    signals: list[AssessmentSignalResponse]
    technologies: list[AssessmentTechnologyResponse]
    evidence: list[AssessmentEvidenceResponse]
    excluded: list[AssessmentExcludedResponse]
    excluded_total: int
    excluded_by_reason: dict[str, int]
    # Reported only: never part of a signal, metric, strength or ownership.
    unclassified: list[AssessmentUnclassifiedResponse]
    unclassified_total: int
    unclassified_by_reason: dict[str, int]
    ownership: list[AssessmentOwnershipResponse]
    limitations: list[str]


class MlAssessmentResponse(BackendAssessmentResponse):
    """The experimental Applied ML assessment: the same shape, other signal keys.

    modelling | training | evaluation | data_preparation | inference, beside
    frameworks (ML libraries), pull_requests and ownership. Strength is at most
    moderate; notebooks are listed in ``unclassified``. It describes metadata, not
    verified work, and must not feed comparisons, rankings or aggregate summaries.
    """

    experimental: Literal[True] = True


class MlFileStateResponse(BaseModel):
    """What a file looked like when its repository was last compared, not now."""

    # same | changed | moved | not_present | renamed_by_you | unknown
    state: str
    as_of_sha: str | None
    checked_at: datetime | None


class MlCodeEvidenceResponse(AssessmentEvidenceResponse):
    # Why a file change counts; empty for other evidence.
    basis: list[Literal["metadata", "code"]]
    # Only with the basis ``code``.
    file_state: MlFileStateResponse | None
    partly_scanned: bool | None


class MlLearningEvidenceResponse(BaseModel):
    """Code in learning material: never rated and in no count."""

    id: str
    repository: str
    path: str
    categories: list[str]
    detail: str
    authored_commits: int
    last_sha: str
    last_changed_at: datetime
    url: str | None


class MlCodeScanResponse(BaseModel):
    """How many of the developer's Python changes in one repository were scanned."""

    repository: str
    python_changes: int
    # extracted | no_patch | incomplete_patch | oversized | budget_skipped |
    # failed | outdated_version | not_scanned
    changes_by_status: dict[str, int]
    compared_with_sha: str | None
    compared_at: datetime | None


class MlCodeAssessmentResponse(MlAssessmentResponse):
    """The ML assessment while ``CODE_SIGNALS_ENABLED`` is true.

    Adds what the code scanner found. That gives ``limited`` at most; higher
    strengths come from metadata only.
    """

    evidence: list[MlCodeEvidenceResponse]
    learning_evidence: list[MlLearningEvidenceResponse]
    learning_evidence_total: int
    code_scan: list[MlCodeScanResponse]
