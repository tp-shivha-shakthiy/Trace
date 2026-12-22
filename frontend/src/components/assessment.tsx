/**
 * Backend/API evidence assessment (M2.1) components.
 *
 * Everything shown is returned by GET /api/v1/me/assessments/backend. These
 * components only map API values to labels; they never compute, combine or
 * upgrade a strength or level, and they show no numeric scores. Signals the
 * API does not rate are labelled as such instead of being given a rating.
 */
import { Icon, type IconName } from "./Icon";
import { Badge, EmptyState, ExternalLink, Notice, Panel } from "./ui";
import { formatDate, formatDateTime, formatNumber, plural } from "../lib/format";
import type {
  AssessmentCaveat,
  AssessmentCoverage,
  AssessmentEvidence,
  AssessmentExcluded,
  AssessmentOwnership,
  AssessmentSignal,
  AssessmentStream,
  CoverageState,
  AssessmentSync,
  AssessmentTechnology,
  AssessmentUnclassified,
  BackendAssessment,
  EvidenceRelation,
  EvidenceType,
  SignalStrength,
  TechnologyLevel,
} from "../types";

type Tone = "accent" | "good" | "warn" | "danger" | "info" | undefined;

// ---------------------------------------------------------------- labels

const STRENGTH_LABEL: Record<SignalStrength, { label: string; tone: Tone }> = {
  strong: { label: "Strong evidence", tone: "good" },
  moderate: { label: "Moderate evidence", tone: "accent" },
  limited: { label: "Limited evidence", tone: "info" },
  insufficient: { label: "Insufficient evidence", tone: undefined },
};

const LEVEL_LABEL: Record<TechnologyLevel, { label: string; tone: Tone; short: string }> = {
  corroborated_usage: {
    label: "Corroborated usage",
    tone: "good",
    short: "You authored files following its conventions, in a manifest scope that declares it.",
  },
  authored_manifest_change: {
    label: "In a manifest you edited",
    tone: "info",
    short:
      "You changed a manifest that declares it. Patches are not stored, so this does not show you added or changed this dependency, or that you use it.",
  },
  observed_dependency: {
    label: "Observed dependency",
    tone: undefined,
    short: "Only declared in a manifest. No authored work links you to it.",
  },
};

/** Display order: strongest support first. Presentation only. */
const LEVEL_ORDER: TechnologyLevel[] = [
  "corroborated_usage",
  "authored_manifest_change",
  "observed_dependency",
];

/** Metric keys whose humanized form would mislabel them. */
const METRIC_LABEL: Record<string, string> = {
  authored_manifest_change: "In a manifest you edited",
  observed_only: "Observed only",
  distinct_commits: "Distinct commits (forks once)",
};

const COVERAGE_STATE_LABEL: Record<CoverageState, string> = {
  synced: "Synced",
  not_inventoried: "Not yet inventoried",
  excluded_by_cap: "Not selected: repository cap",
  outside_window: "Not selected: no push in the sync window",
  not_synced: "Selected, not synced yet",
  unavailable: "Unavailable",
};

const STREAM_LABEL: Record<AssessmentStream, string> = {
  commits: "Commits",
  changed_files: "Changed files",
  pulls: "Pull requests",
  reviews: "Reviews",
  manifests: "Manifests",
};

const RELATION_LABEL: Record<EvidenceRelation, { label: string; tone: Tone }> = {
  authored: { label: "authored", tone: "accent" },
  reviewed: { label: "reviewed", tone: "info" },
  observed: { label: "observed", tone: undefined },
};

const EVIDENCE_TYPE: Record<EvidenceType, { label: string; icon: IconName }> = {
  commit_file: { label: "Changed file", icon: "code" },
  manifest_dependency: { label: "Manifest dependency", icon: "layers" },
  pull_request: { label: "Pull request", icon: "pullRequest" },
  review: { label: "Review", icon: "pullRequest" },
};

const SYNC_LABEL: Record<AssessmentSync["state"], string> = {
  none: "No deep sync has run",
  queued: "Deep sync queued",
  paused: "Deep sync paused",
  running: "Deep sync running",
  succeeded: "Deep sync finished",
  interrupted: "Deep sync interrupted",
  failed: "Deep sync failed",
};

function humanize(key: string): string {
  const text = key.replace(/_/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function shortSha(sha: string | null): string | null {
  return sha ? sha.slice(0, 7) : null;
}

function AssessmentStrengthBadge({ strength }: { strength: SignalStrength }) {
  const { label, tone } = STRENGTH_LABEL[strength];
  return <Badge tone={tone}>{label}</Badge>;
}

function LevelBadge({ level }: { level: TechnologyLevel }) {
  const { label, tone, short } = LEVEL_LABEL[level];
  return (
    <Badge tone={tone} title={short}>
      {label}
    </Badge>
  );
}

// ---------------------------------------------------------------- status

/** Why the assessment is provisional, from the sync fields the API returns. */
function provisionalReason(sync: AssessmentSync): string {
  switch (sync.state) {
    case "none":
      return "No deep sync has run for your account yet.";
    case "queued":
      return "A deep sync is queued and has not started.";
    case "paused":
      return `The deep sync is paused${sync.paused_reason ? ` (${sync.paused_reason})` : ""} and will resume later.`;
    case "running":
      return "A deep sync is still running; records may change.";
    case "interrupted":
      return "The last deep sync was interrupted before it finished.";
    case "failed":
      return "The last deep sync failed. Records from earlier passes are kept but may be incomplete.";
    case "succeeded":
      return sync.deep_incomplete === true
        ? "The last deep sync finished but reported incomplete data (limits, budgets or unavailable records)."
        : "The last deep sync did not report whether its data is complete.";
  }
}

export function AssessmentStatusPanel({
  assessment,
  onRefresh,
  refreshing,
}: {
  assessment: BackendAssessment;
  onRefresh: () => void;
  refreshing: boolean;
}) {
  const { sync, period } = assessment;
  const synced = assessment.coverage.filter((c) => c.coverage_state === "synced").length;
  const notSynced = assessment.coverage.length - synced;
  const hasCaveats = assessment.signals.some((s) => s.caveats.length > 0);
  return (
    <Panel
      title="About this assessment"
      description="Which of your stored GitHub records show Backend/API engineering work, and how well each signal is supported. It describes evidence, not skill or seniority."
      actions={
        <button type="button" className="btn btn-sm" onClick={onRefresh} disabled={refreshing}>
          <Icon name="refresh" /> {refreshing ? "Refreshing…" : "Refresh"}
        </button>
      }
      footer={`Rules ${assessment.rules_version} · Source: GET /api/v1/me/assessments/backend`}
    >
      <div className="stack">
        {assessment.provisional ? (
          <Notice tone="warn" icon="alert">
            <strong>Provisional.</strong> {provisionalReason(sync)} The signals below reflect only
            the records stored so far.
          </Notice>
        ) : hasCaveats ? (
          <Notice tone="accent" icon="info">
            <strong>Sync finished, with coverage caveats.</strong> The last deep sync finished every
            selected repository, but some records it reached are unavailable or unread. See the
            coverage caveats below. The limitations below still apply.
          </Notice>
        ) : (
          <Notice tone="accent" icon="info">
            <strong>Complete for the covered data.</strong> The last deep sync finished and reported
            no missing data. The limitations below still apply.
          </Notice>
        )}
        {assessment.assessment_status === "insufficient_evidence" && (
          <Notice icon="info">
            <strong>No implementation evidence.</strong> TRACE has deep-sync records for you, but
            none of them qualify as API, persistence or testing evidence. This is not evidence that
            you lack these abilities: the work may be in repositories, branches or periods TRACE
            does not cover. Check the coverage caveats below: changed-file lists that are still
            pending or unavailable also leave these signals without evidence.
          </Notice>
        )}
        <dl className="assessment-facts">
          <div>
            <dt className="label">Sync</dt>
            <dd>
              {SYNC_LABEL[sync.state]}
              {sync.finished_at
                ? ` · ${formatDateTime(sync.finished_at)}`
                : sync.created_at
                  ? ` · queued ${formatDateTime(sync.created_at)}`
                  : ""}
            </dd>
          </div>
          <div>
            <dt className="label">Commits covered</dt>
            <dd>
              {period.start ? `${formatDate(period.start)} – ${formatDate(period.end)}` : "None"}{" "}
              <span className="subtle">(window: {period.history_days} days)</span>
            </dd>
          </div>
          <div>
            <dt className="label">Repositories</dt>
            <dd>
              {formatNumber(synced)} with deep-sync coverage
              {notSynced > 0 && <span className="subtle"> · {formatNumber(notSynced)} not synced</span>}
            </dd>
          </div>
        </dl>
      </div>
    </Panel>
  );
}

// --------------------------------------------------------------- signals

function SignalRating({ signal }: { signal: AssessmentSignal }) {
  if (signal.strength) return <AssessmentStrengthBadge strength={signal.strength} />;
  if (signal.level) return <LevelBadge level={signal.level} />;
  if (signal.key === "frameworks") {
    // No aggregate level: each technology has its own. The counts per level are in the metrics.
    if ((signal.metrics.technologies ?? 0) > 0) {
      return (
        <Badge title="Each technology has its own level; see the counts and the technologies below.">
          Rated per technology
        </Badge>
      );
    }
    return <Badge title="No recognised backend technology, so there is no level.">No level</Badge>;
  }
  return (
    <Badge title="The assessment does not rate this signal; it reports what the records show.">
      Not rated
    </Badge>
  );
}

export function caveatKey(c: AssessmentCaveat): string {
  return `${c.stream}|${c.repository}|${c.issue}`;
}

const COVERAGE_CAVEATS_ID = "coverage-caveats";

/** Moves to the one full caveat list. Not a link: the app's routes use the URL hash. */
function showCoverageCaveats() {
  const list = document.getElementById(COVERAGE_CAVEATS_ID);
  list?.focus({ preventScroll: true });
  list?.scrollIntoView?.({ block: "start" });
}

/** The streams a signal's caveats are about, in the API's order, each once. */
function caveatStreams(caveats: AssessmentCaveat[]): string {
  return [...new Set(caveats.map((c) => STREAM_LABEL[c.stream].toLowerCase()))].join(", ");
}

export function SignalCard({
  signal,
  selected,
  onInspect,
}: {
  signal: AssessmentSignal;
  selected: boolean;
  onInspect: () => void;
}) {
  const metrics = Object.entries(signal.metrics);
  const hasEvidence = signal.evidence_ids.length + signal.corroboration_ids.length > 0;
  return (
    <article
      className={`panel insight ${selected ? "is-selected" : ""}`}
      aria-label={signal.title}
      data-signal={signal.key}
    >
      <div className="insight-head">
        <div style={{ minWidth: 0 }}>
          <h3 className="insight-title">{signal.title}</h3>
          <p className="insight-sub">{signal.summary}</p>
        </div>
        <SignalRating signal={signal} />
      </div>

      {metrics.length > 0 && (
        <dl className="assessment-metrics" aria-label="Counts">
          {metrics.map(([key, value]) => (
            <div key={key}>
              <dt>{METRIC_LABEL[key] ?? humanize(key)}</dt>
              <dd className="mono">{formatNumber(value)}</dd>
            </div>
          ))}
        </dl>
      )}

      {signal.why && (
        <details>
          <summary>{signal.strength || signal.level ? "Why this rating" : "How this is determined"}</summary>
          <p className="muted">{signal.why}</p>
        </details>
      )}

      {signal.cannot_infer.length > 0 && (
        <details>
          <summary>What this cannot show</summary>
          <ul className="plain-list muted">
            {signal.cannot_infer.map((text) => (
              <li key={text}>{text}</li>
            ))}
          </ul>
        </details>
      )}

      {signal.caveats.length > 0 && (
        <Notice
          tone="warn"
          icon="alert"
          actions={
            <button
              type="button"
              className="btn btn-sm"
              onClick={showCoverageCaveats}
              aria-label={`Show coverage caveats for ${signal.title}`}
            >
              Show
            </button>
          }
        >
          <strong>{plural(signal.caveats.length, "coverage caveat")}</strong>{" "}
          {signal.caveats.length === 1 ? "applies" : "apply"} to this signal ({caveatStreams(signal.caveats)}), listed
          under Coverage by stream.
        </Notice>
      )}

      <div className="insight-foot">
        <span className="subtle" style={{ fontSize: "var(--text-xs)" }}>
          {signal.evidence_total > signal.evidence_ids.length
            ? `${formatNumber(signal.evidence_ids.length)} of ${formatNumber(signal.evidence_total)} evidence items listed`
            : plural(signal.evidence_total, "evidence item")}
          {signal.corroboration_ids.length > 0 && ` · ${plural(signal.corroboration_ids.length, "corroborating PR")}`}
        </span>
        <button
          type="button"
          className="btn btn-sm"
          onClick={onInspect}
          disabled={!hasEvidence}
          aria-pressed={selected}
          aria-label={`Inspect evidence for ${signal.title}`}
        >
          Evidence <Icon name="arrowRight" />
        </button>
      </div>
    </article>
  );
}

// ---------------------------------------------------------- technologies

export function TechnologyPanel({
  technologies,
  selectedKey,
  onInspect,
}: {
  technologies: AssessmentTechnology[];
  selectedKey: string | null;
  onInspect: (key: string) => void;
}) {
  return (
    <Panel
      title="Technologies"
      description="Backend technologies found in your current manifests. A declared dependency alone is observed, not proof that you use it."
      flush
      footer="Source: technologies[] · level_explanation is the API's wording"
    >
      {technologies.length === 0 ? (
        <EmptyState compact icon="layers" title="No recognised backend technologies" description="None of your current manifests declare a technology the assessment recognises." />
      ) : (
        <div className="stack" style={{ padding: "var(--space-4) var(--space-5)" }}>
          {LEVEL_ORDER.map((level) => {
            const group = technologies.filter((t) => t.level === level);
            if (group.length === 0) return null;
            return (
              <section key={level} aria-label={LEVEL_LABEL[level].label} className="stack" style={{ gap: "var(--space-2)" }}>
                <div className="row row-wrap">
                  <LevelBadge level={level} />
                  <span className="subtle" style={{ fontSize: "var(--text-sm)" }}>
                    {LEVEL_LABEL[level].short}
                  </span>
                </div>
                <div className="table-wrap">
                  <table className="table">
                    <thead>
                      <tr>
                        <th>Technology</th>
                        <th>Repositories</th>
                        <th className="hide-sm">Why this level</th>
                        <th />
                      </tr>
                    </thead>
                    <tbody>
                      {group.map((tech) => (
                        <tr key={tech.key} data-technology={tech.key} aria-selected={selectedKey === tech.key}>
                          <td>
                            <strong>{tech.label}</strong>{" "}
                            <span className="subtle" style={{ fontSize: "var(--text-xs)" }}>
                              {humanize(tech.kind)}
                            </span>
                          </td>
                          <td>
                            <ul className="plain-list">
                              {tech.repositories.map((r) => (
                                <li key={r.repository}>
                                  <span className="mono">{r.repository}</span>{" "}
                                  {r.level !== tech.level && <LevelBadge level={r.level} />}
                                </li>
                              ))}
                            </ul>
                          </td>
                          <td className="hide-sm muted">{tech.level_explanation}</td>
                          <td className="num">
                            <button
                              type="button"
                              className="btn btn-sm"
                              onClick={() => onInspect(tech.key)}
                              aria-pressed={selectedKey === tech.key}
                              aria-label={`Inspect evidence for ${tech.label}`}
                            >
                              Evidence
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            );
          })}
        </div>
      )}
    </Panel>
  );
}

// -------------------------------------------------------------- evidence

function EvidenceItem({ item }: { item: AssessmentEvidence }) {
  const type = EVIDENCE_TYPE[item.type];
  const relation = RELATION_LABEL[item.relation];
  const sha = shortSha(item.sha);
  const isPull = item.type === "pull_request" || item.type === "review";
  return (
    <li className="evidence-item" data-evidence-id={item.id}>
      <div className="row row-wrap" style={{ gap: 6 }}>
        <Icon name={type.icon} />
        <span className="section-title">{type.label}</span>
        <Badge tone={relation.tone}>{relation.label}</Badge>
        <span className="mono subtle">{item.repository}</span>
        {item.occurred_at && <span className="subtle">· {formatDate(item.occurred_at)}</span>}
      </div>
      <div className="row row-wrap" style={{ gap: 6 }}>
        {isPull ? (
          <span>
            <span className="mono">#{item.number}</span> {item.title}
            {item.state && <span className="subtle"> · {item.state.toLowerCase()}</span>}
          </span>
        ) : (
          <>
            {item.path && <span className="mono">{item.path}</span>}
            {item.change_status && <span className="subtle">({item.change_status})</span>}
            {sha && <span className="mono subtle">@ {sha}</span>}
          </>
        )}
        {item.url && <ExternalLink href={item.url}>GitHub</ExternalLink>}
      </div>
      {item.explanations.length > 0 && (
        <ul className="plain-list muted">
          {item.explanations.map((text) => (
            <li key={text}>{text}</li>
          ))}
        </ul>
      )}
      {item.shared_sha_repositories.length > 0 && (
        <p className="subtle" style={{ fontSize: "var(--text-xs)" }}>
          The same commit is also in {item.shared_sha_repositories.join(", ")} (counted once toward
          strength).
        </p>
      )}
    </li>
  );
}

export interface EvidenceGroup {
  label: string;
  ids: string[];
  /** Corroborating pull requests: listed, but not part of `total`. */
  corroborating?: boolean;
}

export function EvidencePanel({
  title,
  groups,
  total,
  evidenceById,
  onClose,
}: {
  title: string;
  groups: EvidenceGroup[];
  /** The API's full count of evidence items; corroborating pull requests are not in it. */
  total: number | null;
  evidenceById: Map<string, AssessmentEvidence>;
  onClose: () => void;
}) {
  const count = (wanted: boolean) =>
    groups.filter((g) => Boolean(g.corroborating) === wanted).reduce((n, g) => n + g.ids.length, 0);
  const listed = count(false);
  const corroborating = count(true);
  const plus = corroborating > 0 ? ` Plus ${plural(corroborating, "corroborating PR")}, counted separately.` : "";
  return (
    <Panel
      title={`Evidence: ${title}`}
      description="Each record is a stored GitHub item, with the rule that matched it and a link to its source."
      actions={
        <button type="button" className="btn btn-sm btn-ghost" onClick={onClose} aria-label="Close evidence">
          <Icon name="close" />
        </button>
      }
      footer={
        total !== null && total > listed
          ? `Showing ${formatNumber(listed)} of ${formatNumber(total)} evidence items (the API lists at most 50 per signal).${plus}`
          : `Source: evidence[] referenced by id.${plus}`
      }
    >
      {listed + corroborating === 0 ? (
        <p className="muted">No evidence records.</p>
      ) : (
        <div className="stack">
          {groups
            .filter((g) => g.ids.length > 0)
            .map((group) => (
              <section key={group.label} aria-label={group.label} className="stack" style={{ gap: "var(--space-2)" }}>
                <h3 className="label">{group.label}</h3>
                <ul className="evidence-list">
                  {group.ids.map((id) => {
                    const item = evidenceById.get(id);
                    return item ? (
                      <EvidenceItem key={id} item={item} />
                    ) : (
                      <li key={id} className="evidence-item muted">
                        Record <span className="mono">{id}</span> was not included in the response.
                      </li>
                    );
                  })}
                </ul>
              </section>
            ))}
        </div>
      )}
    </Panel>
  );
}

// -------------------------------------------------------------- coverage

function Flag({ value, yes, no }: { value: boolean | null; yes: string; no: string }) {
  if (value === null) return <Badge>unknown</Badge>;
  return value ? <Badge tone="good">{yes}</Badge> : <Badge tone="warn">{no}</Badge>;
}

function StreamStatus({ status }: { status: string | null }) {
  if (status === null) return <Badge>not synced</Badge>;
  return <Badge tone={status === "ok" ? "good" : status === "never" ? undefined : "warn"}>{status}</Badge>;
}

function Counts({ counts }: { counts: Record<string, number> }) {
  const nonZero = Object.entries(counts).filter(([, n]) => n > 0);
  if (nonZero.length === 0) return <span className="subtle">none</span>;
  return (
    <span>
      {nonZero.map(([key, n], i) => (
        <span key={key}>
          {i > 0 && " · "}
          {formatNumber(n)} {key.replace(/_/g, " ")}
        </span>
      ))}
    </span>
  );
}

export function CoveragePanel({
  coverage,
  caveats,
}: {
  coverage: AssessmentCoverage[];
  caveats: AssessmentCaveat[];
}) {
  return (
    <Panel
      title="Coverage by stream"
      description="Each evidence stream is synced and reported separately. One complete stream says nothing about the others."
      flush
      footer="Source: coverage[] · caveats from signals[].caveats"
    >
      {coverage.length === 0 ? (
        <EmptyState compact icon="sync" title="No repositories covered yet" />
      ) : (
        <div className="table-wrap">
          <table className="table coverage-table">
            <thead>
              <tr>
                <th>Repository</th>
                <th>Commits</th>
                <th>Changed files (commits)</th>
                <th>Pull requests</th>
                <th>Reviews (pull requests)</th>
                <th>Manifests</th>
              </tr>
            </thead>
            <tbody>
              {coverage.map((row) => (
                <tr key={row.repository} data-repository={row.repository}>
                  <td>
                    <span className="mono">{row.repository}</span>
                    {row.coverage_state !== "synced" ? (
                      <div className="subtle" style={{ fontSize: "var(--text-xs)" }}>
                        {COVERAGE_STATE_LABEL[row.coverage_state] ?? humanize(row.coverage_state)}
                      </div>
                    ) : (
                      row.selection_status &&
                      row.selection_status !== "selected" && (
                        <div className="subtle" style={{ fontSize: "var(--text-xs)" }}>
                          {humanize(row.selection_status)}
                        </div>
                      )
                    )}
                  </td>
                  <td>
                    <div className="stack" style={{ gap: 4 }}>
                      <StreamStatus status={row.commits.status} />
                      <Flag value={row.commits.window_complete} yes="window complete" no="window incomplete" />
                      <span className="subtle">{formatNumber(row.commits.retained)} retained</span>
                    </div>
                  </td>
                  <td>
                    <Counts counts={row.changed_files.commits_by_files_status} />
                  </td>
                  <td>
                    <div className="stack" style={{ gap: 4 }}>
                      <StreamStatus status={row.pulls.status} />
                      <Flag value={row.pulls.listing_complete} yes="listing complete" no="listing incomplete" />
                      <span className="subtle">{formatNumber(row.pulls.retained)} retained</span>
                    </div>
                  </td>
                  <td>
                    <Counts counts={row.reviews.pulls_by_reviews_status} />
                  </td>
                  <td>
                    <div className="stack" style={{ gap: 4 }}>
                      <StreamStatus status={row.manifests.status} />
                      <span className="subtle">{formatNumber(row.manifests.current)} current</span>
                      {row.manifests.presence_only_types.length > 0 && (
                        <span className="subtle">present only: {row.manifests.presence_only_types.join(", ")}</span>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {caveats.length > 0 && (
        <div
          id={COVERAGE_CAVEATS_ID}
          role="group"
          aria-label="Coverage caveats"
          tabIndex={-1}
          style={{ padding: "var(--space-4) var(--space-5)", scrollMarginTop: 72 }}
        >
          <Notice tone="warn" icon="alert">
            <strong>{plural(caveats.length, "coverage caveat")}.</strong> Signals that rely on these
            streams may be missing evidence.
            <ul className="plain-list">
              {caveats.map((c) => (
                <li key={caveatKey(c)}>
                  {STREAM_LABEL[c.stream]} · <span className="mono">{c.repository}</span>: {c.issue}
                </li>
              ))}
            </ul>
          </Notice>
        </div>
      )}
    </Panel>
  );
}

export function ExcludedPanel({
  excluded,
  total,
  byReason,
}: {
  excluded: AssessmentExcluded[];
  total: number;
  byReason: Record<string, number>;
}) {
  if (total === 0) return null;
  return (
    <Panel
      title="Excluded records"
      description="Commits and changed files the rules set aside: merge commits, commits with missing or uncertain parent data, commits not verified as yours, removed, binary or rename-only files, and generic paths without a matching dependency. They never count as evidence. Vendored, lock and generated files are skipped without being listed."
      footer={
        total > excluded.length
          ? `Listing ${formatNumber(excluded.length)} of ${formatNumber(total)} (the API lists at most 100: the newest of every reason, merge commits last). Source: excluded[], excluded_by_reason`
          : "Source: excluded[], excluded_by_reason"
      }
    >
      <div className="stack">
        <div className="chip-list" aria-label="Excluded by reason">
          {Object.entries(byReason).map(([reason, n]) => (
            <span key={reason} className="chip">
              {humanize(reason)} <span className="chip-count">{formatNumber(n)}</span>
            </span>
          ))}
        </div>
        <details>
          <summary>Show excluded records</summary>
          <ul className="evidence-list">
            {excluded.map((x) => (
              <li key={x.id} className="evidence-item">
                <div className="row row-wrap" style={{ gap: 6 }}>
                  <Badge>{humanize(x.reason)}</Badge>
                  <span className="mono subtle">{x.repository}</span>
                  {x.path && <span className="mono">{x.path}</span>}
                  <span className="mono subtle">@ {shortSha(x.sha)}</span>
                  {x.committed_at && <span className="subtle">· {formatDate(x.committed_at)}</span>}
                  {x.url && <ExternalLink href={x.url}>GitHub</ExternalLink>}
                </div>
                {x.detail && <p className="muted">{x.detail}</p>}
              </li>
            ))}
          </ul>
        </details>
      </div>
    </Panel>
  );
}

export function UnclassifiedPanel({
  unclassified,
  total,
  byReason,
}: {
  unclassified: AssessmentUnclassified[];
  total: number;
  byReason: Record<string, number>;
}) {
  if (total === 0) return null;
  return (
    <Panel
      title="Unclassified files"
      description="Files you changed that may be backend work, but that no rule can confirm. They are not evidence and do not affect any signal or strength. Some may be frontend code kept in a backend folder. Other files no rule recognises are not listed here."
      footer={
        total > unclassified.length
          ? `Listing ${formatNumber(unclassified.length)} of ${formatNumber(total)} (the API lists at most 100). Source: unclassified[], unclassified_by_reason`
          : "Source: unclassified[], unclassified_by_reason"
      }
    >
      <div className="stack">
        <div className="chip-list" aria-label="Unclassified by reason">
          {Object.entries(byReason).map(([reason, n]) => (
            <span key={reason} className="chip">
              {humanize(reason)} <span className="chip-count">{formatNumber(n)}</span>
            </span>
          ))}
        </div>
        <details>
          <summary>Show unclassified files</summary>
          <ul className="evidence-list">
            {unclassified.map((u) => (
              <li key={u.id} className="evidence-item">
                <div className="row row-wrap" style={{ gap: 6 }}>
                  <Badge>{humanize(u.reason)}</Badge>
                  {u.file_kind === "test" && <Badge>Test</Badge>}
                  <span className="mono subtle">{u.repository}</span>
                  <span className="mono">{u.path}</span>
                  <span className="subtle">
                    · {plural(u.authored_commits, "commit")}, last {formatDate(u.last_changed_at)}
                  </span>
                  {u.url && <ExternalLink href={u.url}>GitHub</ExternalLink>}
                </div>
                <p className="muted">{u.detail}</p>
              </li>
            ))}
          </ul>
        </details>
      </div>
    </Panel>
  );
}

export function OwnershipPanel({ ownership }: { ownership: AssessmentOwnership[] }) {
  if (ownership.length === 0) return null;
  return (
    <Panel
      title="Authored backend paths by repository"
      description="Only commits GitHub attributes to your account are stored, so nothing here is credited from other contributors."
      flush
      footer="Source: ownership[]"
    >
      <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th>Repository</th>
              <th className="num">API paths</th>
              <th className="num">Persistence paths</th>
              <th className="num">Test paths</th>
              <th className="num">Commits</th>
              <th className="num hide-sm">Authored</th>
            </tr>
          </thead>
          <tbody>
            {ownership.map((row) => (
              <tr key={row.repository}>
                <td>
                  <div className="row row-wrap" style={{ gap: 6 }}>
                    <span className="mono">{row.repository}</span>
                    {row.is_fork && <Badge>fork</Badge>}
                    {row.is_private && (
                      <Badge tone="warn">
                        <Icon name="lock" className="icon" /> private
                      </Badge>
                    )}
                  </div>
                  {row.shared_sha_repositories.length > 0 && (
                    <span className="repo-cell-desc">
                      Shares commits with {row.shared_sha_repositories.join(", ")}
                      {row.shared_commits_counted_elsewhere > 0 &&
                        ` · ${formatNumber(row.shared_commits_counted_elsewhere)} counted there`}
                    </span>
                  )}
                </td>
                <td className="num">{formatNumber(row.authored_paths.api ?? 0)}</td>
                <td className="num">{formatNumber(row.authored_paths.persistence ?? 0)}</td>
                <td className="num">{formatNumber(row.authored_paths.testing ?? 0)}</td>
                <td className="num">{formatNumber(row.authored_commits)}</td>
                <td className="num hide-sm">
                  {formatDate(row.first_authored_at)} – {formatDate(row.last_authored_at)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}

export function LimitationsPanel({ limitations }: { limitations: string[] }) {
  return (
    <Panel title="Limitations" footer="Source: limitations[]">
      <ul className="plain-list muted">
        {limitations.map((text) => (
          <li key={text}>{text}</li>
        ))}
      </ul>
    </Panel>
  );
}
