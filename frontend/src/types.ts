// Types mirroring the TRACE API response schemas (app/schemas.py).

export type Confidence = "high" | "medium" | "low";
/** "inferred": suggested by repository metadata only; not a strength, score 0. */
export type DomainStrength = "inferred" | "emerging" | "moderate" | "strong";

export interface EvidenceSignal {
  type: string;
  value: string;
}

export interface RepositoryEvidence {
  /** Repository identity (owner/name); `name` is display-only. */
  full_name: string;
  name: string;
  evidence: EvidenceSignal[];
}

export interface DomainIntelligence {
  name: string;
  strength: DomainStrength;
  score: number;
  repository_count: number;
  repositories: RepositoryEvidence[];
}

export interface DeveloperIntelligence {
  domains: DomainIntelligence[];
}

export interface DomainSignal {
  domain: string;
  score: number;
  confidence: Confidence;
  evidence: string[];
  repository_count: number;
}

export interface DomainAggregate {
  repository_count: number;
  repository_names: string[];
}

export interface EventMonth {
  month: string;
  events: number;
}

export interface DeveloperSummary {
  total_repositories: number;
  total_events: number;
  languages: Record<string, number>;
  domains: Record<string, DomainAggregate>;
  domain_signals: DomainSignal[];
  events_by_domain: Record<string, number>;
  activity: Record<string, number>;
  events_per_month: EventMonth[];
  last_activity_at: string | null;
}

export interface RepositorySummary {
  full_name: string;
  name: string;
  html_url: string | null;
  description: string | null;
  language: string | null;
  languages: string[];
  topics: string[];
  domains: string[];
  is_private: boolean;
  stargazers_count: number;
  forks_count: number;
  pushed_at: string | null;
  event_count: number;
}

export interface RecentActivity {
  event_type: string;
  resource_id: string | null;
  repository: string | null;
  occurred_at: string;
}

export interface DeveloperProfile {
  username: string;
  name: string | null;
  avatar_url: string | null;
  html_url: string | null;
  bio: string | null;
  location: string | null;
  company: string | null;
  public_repos: number;
  followers: number;
  following: number;
  is_owner: boolean;
  is_fetched: boolean;
  is_demo: boolean;
  summary: DeveloperSummary;
  repositories: RepositorySummary[];
  recent_activity: RecentActivity[];
  intelligence?: DeveloperIntelligence | null;
}

export interface MeIdentity {
  username: string;
  name: string | null;
  avatar_url: string | null;
  html_url: string | null;
}

export interface DeveloperListItem {
  username: string;
  name: string | null;
  avatar_url: string | null;
  html_url: string | null;
  public_repos: number;
  total_events: number;
  last_synced_at: string | null;
  is_demo: boolean;
}

export interface SyncCreated {
  job_id: string;
  developer_username: string;
  status: string;
}

export interface SyncJob {
  id: string;
  developer_username: string;
  developer_id: number | null;
  status: string;
  error_message: string | null;
  events_fetched: number;
  events_persisted: number;
  events_duplicates: number;
  repositories_synced: number;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}
// --- M2.1 Backend/API evidence assessment -----------------------------------
// GET /api/v1/me/assessments/backend (owner only). Mirrors
// BackendAssessmentResponse in app/schemas.py. The per-stream coverage blocks
// are untyped dicts in the schema; their shape below follows stream_coverage()
// in app/services/backend_assessment.py.

export type AssessmentStatus = "not_available" | "insufficient_evidence" | "assessed";
export type SignalStrength = "strong" | "moderate" | "limited" | "insufficient";
export type TechnologyLevel =
  | "observed_dependency"
  | "authored_manifest_change"
  | "corroborated_usage";
export type AssessmentStream = "commits" | "changed_files" | "pulls" | "reviews" | "manifests";
export type AssessmentSignalKey =
  | "frameworks"
  | "api"
  | "persistence"
  | "testing"
  | "pull_requests"
  | "ownership";
export type DeepSyncState =
  | "none"
  | "queued"
  | "paused"
  | "running"
  | "succeeded"
  | "interrupted"
  | "failed";

export interface AssessmentPeriod {
  start: string | null;
  end: string | null;
}

export interface AssessmentSync {
  state: DeepSyncState;
  job_id: string | null;
  created_at: string | null;
  finished_at: string | null;
  deep_incomplete: boolean | null;
  paused_reason: string | null;
  provisional: boolean;
}

export interface AssessmentCaveat {
  stream: AssessmentStream;
  repository: string;
  issue: string;
}

export interface AssessmentSignal {
  key: AssessmentSignalKey;
  title: string;
  /** Set only for the api, persistence and testing signals. */
  strength: SignalStrength | null;
  /** Set only for the frameworks signal. */
  level: TechnologyLevel | null;
  summary: string;
  why: string;
  metrics: Record<string, number>;
  period: AssessmentPeriod;
  /** At most 50; `evidence_total` is the full count. */
  evidence_ids: string[];
  evidence_total: number;
  corroboration_ids: string[];
  streams: AssessmentStream[];
  caveats: AssessmentCaveat[];
  cannot_infer: string[];
}

export interface AssessmentTechnologyRepository {
  repository: string;
  level: TechnologyLevel;
  dependency_ids: string[];
  manifest_change_ids: string[];
  usage_ids: string[];
}

export interface AssessmentTechnology {
  key: string;
  label: string;
  kind: string;
  level: TechnologyLevel;
  level_explanation: string;
  repositories: AssessmentTechnologyRepository[];
}

export type EvidenceType = "commit_file" | "manifest_dependency" | "pull_request" | "review";
export type EvidenceRelation = "authored" | "reviewed" | "observed";

export interface AssessmentEvidence {
  id: string;
  type: EvidenceType;
  relation: EvidenceRelation;
  repository: string;
  repository_id: number;
  sha: string | null;
  path: string | null;
  change_status: string | null;
  occurred_at: string | null;
  url: string | null;
  rules: string[];
  explanations: string[];
  shared_sha_repositories: string[];
  number: number | null;
  title: string | null;
  state: string | null;
}

export interface AssessmentExcluded {
  id: string;
  type: "commit" | "commit_file";
  repository: string;
  sha: string;
  path: string | null;
  reason: string;
  detail: string | null;
  url: string | null;
  committed_at: string | null;
}

/** A file that may be backend work but is not counted as evidence. */
export interface AssessmentUnclassified {
  id: string;
  repository: string;
  path: string;
  file_kind: "application" | "test";
  reason: string;
  detail: string;
  authored_commits: number;
  last_sha: string;
  last_changed_at: string;
  url: string | null;
}

export interface AssessmentOwnership {
  repository: string;
  is_fork: boolean;
  is_private: boolean;
  authored_paths: Record<string, number>;
  authored_commits: number;
  /** This repository's commits also found in another one and counted there. */
  shared_commits_counted_elsewhere: number;
  first_authored_at: string | null;
  last_authored_at: string | null;
  shared_sha_repositories: string[];
}

export type CoverageState =
  | "synced"
  | "not_inventoried"
  | "excluded_by_cap"
  | "outside_window"
  | "not_synced"
  | "unavailable";

export interface CommitsCoverage {
  /** never | ok | not_found | forbidden | ... ; null before the first pass. */
  status: string | null;
  as_of: string | null;
  resolved_from: string | null;
  pass_complete: boolean | null;
  window_complete: boolean | null;
  history_complete: boolean | null;
  reasons: Record<string, string[]> | null;
  retained: number;
}

export interface AssessmentCoverage {
  repository: string;
  selection_status: string | null;
  /** Only "synced" is deep-sync coverage. */
  coverage_state: CoverageState;
  commits: CommitsCoverage;
  changed_files: { commits_by_files_status: Record<string, number> };
  pulls: {
    status: string | null;
    listing_complete: boolean | null;
    updated_through: string | null;
    retained: number;
    note: string;
  };
  reviews: { pulls_by_reviews_status: Record<string, number> };
  manifests: {
    status: string | null;
    partial_reason: string | null;
    current: number;
    not_parsed: string[];
    presence_only_types: string[];
  };
}

export interface BackendAssessment {
  developer: string;
  rules_version: string;
  assessment_status: AssessmentStatus;
  provisional: boolean;
  sync: AssessmentSync;
  period: AssessmentPeriod & { history_days: number };
  coverage: AssessmentCoverage[];
  signals: AssessmentSignal[];
  technologies: AssessmentTechnology[];
  evidence: AssessmentEvidence[];
  /** At most 100; `excluded_total` is the full count. */
  excluded: AssessmentExcluded[];
  excluded_total: number;
  excluded_by_reason: Record<string, number>;
  /** Reported only, never counted. At most 100; see `unclassified_total`. */
  unclassified: AssessmentUnclassified[];
  unclassified_total: number;
  unclassified_by_reason: Record<string, number>;
  ownership: AssessmentOwnership[];
  limitations: string[];
}
