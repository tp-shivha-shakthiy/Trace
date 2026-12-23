/**
 * Evidence Explorer: Finding -> supporting evidence -> original source.
 *
 * Selection lives in the URL (?developer=&finding=&repo=&signal=type:value)
 * so a trace can be shared, reloaded, and navigated with back/forward
 * without losing context.
 *
 * Everything shown is returned by the API or restated from the documented
 * detection logic (lib/methodology.ts). Fields the API does not expose are
 * named as gaps rather than filled in.
 */
import { useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ActivityTimeline } from "../components/activity";
import { Icon } from "../components/Icon";
import { ConfidenceBadge, ScoreMeter, SignalChip, signalIcon, StrengthBadge } from "../components/intel";
import {
  Avatar,
  Badge,
  EmptyState,
  ErrorState,
  LoadingState,
  Notice,
  PageHeader,
  Panel,
  PartialDataNotice,
  SearchInput,
} from "../components/ui";
import {
  allFindings,
  countByType,
  locateSignals,
  repositoryRoute,
  uniqueEvidence,
  type Finding,
  type SourceField,
} from "../lib/derive";
import { formatNumber, formatRelative, plural } from "../lib/format";
import {
  FINDING_LIMITATIONS,
  isSignalType,
  METHODOLOGY_VERSION,
  SCORING_RULES,
  SIGNAL_RULES,
  STRENGTH_RULES,
} from "../lib/methodology";
import { developerRoute, useSession } from "../lib/session";
import { useWorkspace } from "../lib/workspace";
import type { EvidenceSignal, RepositoryEvidence, RepositorySummary } from "../types";

function signalKey(signal: EvidenceSignal): string {
  return `${signal.type}:${signal.value}`;
}

export default function EvidenceExplorer() {
  const { profiles, members, status, error, refresh, pendingCount, failed } = useWorkspace();
  const [params, setParams] = useSearchParams();
  const [query, setQuery] = useState("");

  const findings = useMemo(() => allFindings(profiles), [profiles]);

  const paramDeveloper = params.get("developer");
  const paramFinding = params.get("finding");
  const selected: Finding | undefined =
    findings.find((f) => f.developer.username === paramDeveloper && f.domain.name === paramFinding) ??
    (paramFinding ? undefined : findings[0]);

  const listed = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return findings;
    return findings.filter((f) =>
      `${f.domain.name} ${f.developer.username} ${f.developer.name ?? ""}`.toLowerCase().includes(q),
    );
  }, [findings, query]);

  function selectFinding(finding: Finding) {
    setParams({ developer: finding.developer.username, finding: finding.domain.name });
  }

  function selectEvidence(repo: string | null, signal: EvidenceSignal | null) {
    if (!selected) return;
    const next = new URLSearchParams({
      developer: selected.developer.username,
      finding: selected.domain.name,
    });
    if (repo) next.set("repo", repo);
    if (signal) next.set("signal", signalKey(signal));
    setParams(next, { replace: true });
  }

  const loading = status === "loading" || (profiles.length === 0 && pendingCount > 0);
  const waitingForTarget = !selected && !!paramFinding && pendingCount > 0;
  const showDeveloper = members.length > 1;

  return (
    <>
      <PageHeader
        eyebrow="Intelligence"
        title="Evidence Explorer"
        description="Investigate any finding: follow it to the repositories that support it, the individual signals, and the original repository metadata each signal came from."
      />

      <PartialDataNotice
        pending={profiles.length > 0 ? pendingCount : 0}
        failed={failed.map((f) => ({ username: f.item.username, message: "" }))}
        onRetry={() => void refresh()}
      />

      {status === "error" ? (
        <Panel>
          <ErrorState message={error ?? "Could not load findings"} onRetry={() => void refresh()} />
        </Panel>
      ) : loading ? (
        <Panel>
          <LoadingState label="Loading findings" rows={6} />
        </Panel>
      ) : findings.length === 0 ? (
        <Panel>
          <EmptyState
            icon="evidence"
            title="No findings to investigate"
            description="Findings appear when synced repositories contain evidence that passes TRACE's minimum-evidence rule."
            actions={
              <Link to="/developers" className="btn btn-primary">
                Trace a developer
              </Link>
            }
          />
        </Panel>
      ) : (
        <div className="explorer">
          <aside className="panel explorer-list" aria-label="Findings">
            <div className="explorer-list-head">
              <span className="label">{plural(findings.length, "finding")}</span>
              <SearchInput value={query} onChange={setQuery} placeholder="Filter by domain or developer" label="Filter findings" />
            </div>
            <div className="explorer-list-items">
              {listed.length === 0 && <p className="muted" style={{ padding: "var(--space-3)", fontSize: "var(--text-sm)" }}>No findings match.</p>}
              {listed.map((finding) => (
                <button
                  key={finding.id}
                  type="button"
                  className="finding-option"
                  aria-current={selected?.id === finding.id}
                  onClick={() => selectFinding(finding)}
                >
                  <span className="row spread" style={{ width: "100%" }}>
                    <span style={{ fontWeight: 600 }}>{finding.domain.name}</span>
                    <StrengthBadge strength={finding.domain.strength} />
                  </span>
                  <span className="row spread finding-option-sub" style={{ width: "100%" }}>
                    <span className="truncate">
                      {showDeveloper ? `@${finding.developer.username} · ` : ""}
                      {plural(finding.domain.repository_count, "repo")} · {finding.signalCount} signals
                    </span>
                    <span className="mono">
                      {finding.domain.strength === "inferred" ? "" : finding.domain.score.toFixed(2)}
                    </span>
                  </span>
                </button>
              ))}
            </div>
          </aside>

          <div className="stack" style={{ gap: "var(--space-4)", minWidth: 0 }}>
            {selected ? (
              <FindingDetail
                key={selected.id}
                finding={selected}
                repoParam={params.get("repo")}
                signalParam={params.get("signal")}
                onSelect={selectEvidence}
              />
            ) : waitingForTarget ? (
              <Panel>
                <LoadingState label="Loading finding" rows={5} />
              </Panel>
            ) : (
              <Panel>
                <EmptyState
                  icon="search"
                  title="Finding not found"
                  description={`No ${paramFinding ?? ""} finding exists for @${paramDeveloper ?? "unknown"} in your workspace. It may no longer pass the minimum-evidence rule after a recent sync.`}
                  actions={
                    <button type="button" className="btn" onClick={() => selectFinding(findings[0])}>
                      Open strongest finding
                    </button>
                  }
                />
              </Panel>
            )}
          </div>
        </div>
      )}
    </>
  );
}

function FindingDetail({
  finding,
  repoParam,
  signalParam,
  onSelect,
}: {
  finding: Finding;
  repoParam: string | null;
  signalParam: string | null;
  onSelect: (repo: string | null, signal: EvidenceSignal | null) => void;
}) {
  const { me } = useSession();
  const { members } = useWorkspace();
  const { domain, developer } = finding;
  const repositories = domain.repositories;

  const activeRepo: RepositoryEvidence | undefined =
    repositories.find((r) => r.full_name === repoParam) ?? repositories[0];
  const activeSignal: EvidenceSignal | null =
    (signalParam && activeRepo?.evidence.find((s) => signalKey(s) === signalParam)) || null;

  const [expanded, setExpanded] = useState<Set<string>>(
    () => new Set(repositories.length <= 3 ? repositories.map((r) => r.full_name) : activeRepo ? [activeRepo.full_name] : []),
  );
  useEffect(() => {
    if (activeRepo) setExpanded((prev) => (prev.has(activeRepo.full_name) ? prev : new Set(prev).add(activeRepo.full_name)));
  }, [activeRepo]);

  function toggle(fullName: string) {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(fullName)) next.delete(fullName);
      else next.add(fullName);
      return next;
    });
  }

  const signals = uniqueEvidence(repositories);
  const typeCounts = countByType(signals);
  const presentTypes = new Set(signals.map((s) => s.type));
  const repoSummary = (fullName: string): RepositorySummary | undefined =>
    developer.repositories.find((r) => r.full_name === fullName);
  const lastSync = members.find((m) => m.item.username === developer.username)?.item.last_synced_at ?? null;

  return (
    <>
      {/* Trace path keeps the investigation context visible at every depth. */}
      <nav className="trace-path" aria-label="Evidence trace">
        <span className="trace-step" data-active={!activeSignal && !repoParam}>
          <Icon name="insight" /> {domain.name}
        </span>
        <Icon name="chevronRight" />
        <span className="trace-step" data-active={!!activeRepo && !activeSignal}>
          <Icon name="repo" /> <span className="mono">{activeRepo?.name ?? "repository"}</span>
        </span>
        <Icon name="chevronRight" />
        <span className="trace-step" data-active={!!activeSignal}>
          <Icon name={activeSignal ? signalIcon(activeSignal.type) : "dot"} />
          {activeSignal ? (
            <>
              <span className="signal-type">{activeSignal.type}</span> {activeSignal.value}
            </>
          ) : (
            "all signals"
          )}
        </span>
        <Icon name="chevronRight" />
        <span className="trace-step">
          <Icon name="layers" />
          {activeSignal && isSignalType(activeSignal.type) ? SIGNAL_RULES[activeSignal.type].source : "Repository metadata"}
        </span>
      </nav>

      <Panel>
        <div className="stack">
          <div className="row row-wrap spread" style={{ alignItems: "flex-start" }}>
            <div style={{ minWidth: 0 }}>
              <div className="label">Technical domain · {METHODOLOGY_VERSION}</div>
              <h2 style={{ fontSize: "var(--text-xl)", marginTop: 4 }}>{domain.name} domain activity</h2>
            </div>
            <div className="row row-wrap">
              <StrengthBadge strength={domain.strength} />
              {domain.strength !== "inferred" && <ScoreMeter score={domain.score} />}
            </div>
          </div>
          <p className="muted">
            TRACE found {domain.name} evidence in {plural(domain.repository_count, "repository", "repositories")} belonging to{" "}
            <Link to={developerRoute(developer.username, me)}>@{developer.username}</Link>:{" "}
            {Object.entries(typeCounts)
              .map(([type, n]) => `${n} ${type} ${n === 1 ? "signal" : "signals"}`)
              .join(", ")}
            .{" "}
            {domain.strength === "inferred" ? (
              <>
                This is <b>inferred</b> from what the repositories are about. None of it shows the developer&apos;s own work
                in this domain, so it has no score.
              </>
            ) : (
              <>
                The evidence score of {domain.score.toFixed(2)} maps to <b>{domain.strength}</b> strength.
              </>
            )}
          </p>
          <div className="row row-wrap" style={{ gap: "var(--space-2) var(--space-4)", fontSize: "var(--text-sm)" }}>
            <span className="row">
              <Avatar src={developer.avatar_url} name={developer.username} size="sm" />
              <span>{developer.name || developer.username}</span>
              {developer.is_demo && <Badge tone="info">demo</Badge>}
            </span>
            <span className="subtle" title="The API recomputes intelligence on every read; it has no stored detection time.">
              <Icon name="sync" className="icon" /> Computed on read from data last received{" "}
              <span className="mono">{lastSync ? formatRelative(lastSync) : "(time not reported)"}</span>
            </span>
          </div>
          {finding.summarySignal && finding.summarySignal.evidence.length > 0 && (
            <div className="stack" style={{ gap: "var(--space-2)", paddingTop: "var(--space-3)", borderTop: "1px solid var(--border)" }}>
              <div className="row row-wrap">
                <span className="label">Backend signal summary</span>
                <ConfidenceBadge confidence={finding.summarySignal.confidence} />
              </div>
              <ul className="limitations">
                {finding.summarySignal.evidence.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </Panel>

      <div className="evidence-grid">
        <Panel
          title="Supporting evidence"
          description={`${plural(repositories.length, "repository", "repositories")} · select a signal to see where it came from`}
        >
          {repositories.map((repo) => {
            const isOpen = expanded.has(repo.full_name);
            const summary = repoSummary(repo.full_name);
            const panelId = `evidence-${repo.full_name.replace(/[^a-z0-9]/gi, "-")}`;
            return (
              <div key={repo.full_name} className="evidence-repo" data-selected={activeRepo?.full_name === repo.full_name}>
                <button
                  type="button"
                  className="evidence-repo-head"
                  aria-expanded={isOpen}
                  aria-controls={panelId}
                  onClick={() => {
                    toggle(repo.full_name);
                    onSelect(repo.full_name, null);
                  }}
                >
                  <Icon name="chevronRight" className="icon chevron" />
                  <span style={{ minWidth: 0, flex: 1 }}>
                    <span className="mono truncate" style={{ display: "block", fontWeight: 500 }}>
                      {repo.full_name}
                    </span>
                    <span className="subtle" style={{ fontSize: "var(--text-xs)" }}>
                      {plural(repo.evidence.length, "signal")}
                      {summary ? ` · ${formatNumber(summary.event_count)} events` : ""}
                    </span>
                  </span>
                  {summary?.is_private && (
                    <Badge tone="warn">
                      <Icon name="lock" className="icon" /> private
                    </Badge>
                  )}
                </button>
                {isOpen && (
                  <ul id={panelId} className="evidence-signals">
                    {repo.evidence.map((signal) => {
                      const rule = isSignalType(signal.type) ? SIGNAL_RULES[signal.type] : null;
                      const pressed =
                        activeRepo?.full_name === repo.full_name && activeSignal !== null && signalKey(activeSignal) === signalKey(signal);
                      return (
                        <li key={signalKey(signal)}>
                          <button
                            type="button"
                            className="evidence-signal-btn"
                            aria-pressed={pressed}
                            onClick={() => onSelect(repo.full_name, pressed ? null : signal)}
                          >
                            <span className="signal-type">{signal.type}</span>
                            <span className="truncate">{signal.value}</span>
                            {rule && <span className="evidence-signal-weight">{signalWeightLabel(signal, summary)}</span>}
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
            );
          })}
        </Panel>

        <div className="source-panel">
          {activeRepo && (
            <SourcePanel
              repoEvidence={activeRepo}
              summary={repoSummary(activeRepo.full_name)}
              signal={activeSignal}
              finding={finding}
            />
          )}
        </div>
      </div>

      <div className="grid grid-2">
        <Panel title="Detection logic" description={`How TRACE ${METHODOLOGY_VERSION} turns signals into this finding.`} footer="Restated from app/services/domains.py · the API does not expose per-signal contributions.">
          <div className="stack" style={{ gap: "var(--space-4)" }}>
            <div className="stack" style={{ gap: "var(--space-2)" }}>
              <span className="label">Signal types</span>
              <ul className="rule-list">
                {Object.values(SIGNAL_RULES).map((rule) => (
                  <li key={rule.type} data-active={presentTypes.has(rule.type)}>
                    <span className="rule-key">
                      {rule.type} · {rule.weight}
                    </span>
                    <span>{rule.description}</span>
                  </li>
                ))}
              </ul>
            </div>
            <div className="stack" style={{ gap: "var(--space-2)" }}>
              <span className="label">Scoring</span>
              <ul className="rule-list">
                {SCORING_RULES.map((rule) => (
                  <li key={rule.key}>
                    <span className="rule-key">{rule.key}</span>
                    <span>{rule.text}</span>
                  </li>
                ))}
              </ul>
            </div>
            <div className="stack" style={{ gap: "var(--space-2)" }}>
              <span className="label">Strength</span>
              <ul className="rule-list">
                {STRENGTH_RULES.map((rule) => (
                  <li key={rule.strength} data-active={rule.strength === domain.strength}>
                    <span className="rule-key">
                      {rule.strength}
                      {rule.strength === domain.strength ? " ←" : ""}
                    </span>
                    <span>{rule.text}</span>
                  </li>
                ))}
              </ul>
            </div>
          </div>
        </Panel>

        <Panel title="Limitations" description="What this finding does and does not establish.">
          <ul className="limitations">
            {FINDING_LIMITATIONS.map((line) => (
              <li key={line}>{line}</li>
            ))}
            {repositories.some((r) => !repoSummary(r.full_name)) && (
              <li>
                Some supporting repositories are beyond the 20 the profile API returns, so their source metadata cannot be
                shown here.
              </li>
            )}
          </ul>
          <hr className="divider" style={{ margin: "var(--space-4) 0" }} />
          <span className="label">Not exposed by the API</span>
          <ul className="limitations" style={{ marginTop: "var(--space-2)" }}>
            <li>Per-signal and per-repository score contributions.</li>
            <li>Event identifiers linked to individual evidence signals.</li>
            <li>A stored detection timestamp or history of how the finding changed.</li>
          </ul>
        </Panel>
      </div>
    </>
  );
}

/** Documented weight for a signal; keyword weight depends on which field matched. */
function signalWeightLabel(signal: EvidenceSignal, summary: RepositorySummary | undefined): string {
  if (signal.type === "language") return "byte share";
  if (signal.type === "topic") return "+0.50";
  if (signal.type === "keyword" && summary) {
    const [name, description] = locateSignals([signal], summary).slice(2);
    if (name.matched) return "+0.25 name";
    if (description.matched) return "+0.20 description";
  }
  return "keyword";
}

function SourcePanel({
  repoEvidence,
  summary,
  signal,
  finding,
}: {
  repoEvidence: RepositoryEvidence;
  summary: RepositorySummary | undefined;
  signal: EvidenceSignal | null;
  finding: Finding;
}) {
  const shownSignals = signal ? [signal] : repoEvidence.evidence;
  const rule = signal && isSignalType(signal.type) ? SIGNAL_RULES[signal.type] : null;
  const activity = finding.developer.recent_activity
    .filter((event) => event.repository === repoEvidence.full_name)
    .map((event) => ({ event, developer: finding.developer }));

  if (!summary) {
    return (
      <Panel title="Original source" description={repoEvidence.full_name}>
        <Notice tone="warn" icon="alert">
          This repository's metadata was not included in the profile response (the API returns the 20 most-starred
          repositories), so the signal cannot be located in its source fields.
        </Notice>
      </Panel>
    );
  }

  const fields = locateSignals(shownSignals, summary);
  const relevant = signal ? fields.filter((f) => fieldIsRelevant(f, signal.type)) : fields;
  const located = relevant.some((f) => f.matched);

  return (
    <Panel
      title="Original source"
      description={signal ? "Where this signal appears in the repository metadata." : "Repository metadata, with every signal for this finding highlighted."}
      footer={`Source: repositories[] for @${finding.developer.username}`}
    >
      <div className="stack" style={{ gap: "var(--space-4)" }}>
        {signal && (
          <div className="stack" style={{ gap: "var(--space-2)" }}>
            <SignalChip signal={signal} />
            {rule && (
              <p style={{ fontSize: "var(--text-sm)" }} className="muted">
                {rule.description} <span className="mono subtle">({rule.weight})</span>
              </p>
            )}
            {!located && (
              <Notice tone="warn" icon="alert">
                The signal value was not found verbatim in the returned metadata. Matching may have used a normalized form.
              </Notice>
            )}
          </div>
        )}

        <div className="row row-wrap spread">
          <Link to={repositoryRoute(summary.full_name)} className="mono" style={{ fontWeight: 500 }}>
            {summary.full_name}
          </Link>
          {summary.html_url ? (
            <a href={summary.html_url} target="_blank" rel="noreferrer" className="btn btn-sm">
              <Icon name="github" /> Open on GitHub <span className="sr-only">(opens in a new tab)</span>
            </a>
          ) : (
            <span className="subtle" style={{ fontSize: "var(--text-xs)" }}>
              No GitHub URL recorded{finding.developer.is_demo ? " (demo data)" : ""}
            </span>
          )}
        </div>

        <div>
          {relevant.map((field) => (
            <SourceFieldView key={field.key} field={field} />
          ))}
        </div>

        {signal?.type === "topic" && summary.html_url && (
          <a href={`https://github.com/topics/${encodeURIComponent(signal.value)}`} target="_blank" rel="noreferrer" style={{ fontSize: "var(--text-sm)" }}>
            GitHub topic page for <span className="mono">{signal.value}</span> <span className="sr-only">(opens in a new tab)</span>
          </a>
        )}

        <div className="stack" style={{ gap: "var(--space-2)", paddingTop: "var(--space-3)", borderTop: "1px solid var(--border)" }}>
          <span className="label">Activity on this repository</span>
          <p style={{ fontSize: "var(--text-sm)" }} className="muted">
            <b style={{ color: "var(--text)" }}>{formatNumber(summary.event_count)}</b> recorded events. Activity amplifies
            existing evidence by 0.20 × min(1, {summary.event_count}/50) ={" "}
            <span className="mono">{(0.2 * Math.min(1, summary.event_count / 50)).toFixed(2)}</span> before the 1.50 repository cap; it
            never creates evidence on its own.
          </p>
          {activity.length > 0 && <ActivityTimeline records={activity} showDeveloper={false} linkRepositories={false} />}
        </div>
      </div>
    </Panel>
  );
}

function fieldIsRelevant(field: SourceField, type: string): boolean {
  if (type === "language") return field.key === "languages";
  if (type === "topic") return field.key === "topics";
  if (type === "keyword") return field.key === "name" || field.key === "description";
  return true;
}

function SourceFieldView({ field }: { field: SourceField }) {
  return (
    <div className="source-field" data-match={field.matched}>
      <span className="label">
        {field.label}
        {field.matched ? " · match" : ""}
      </span>
      {field.items ? (
        field.items.length === 0 ? (
          <span className="subtle source-value">none recorded</span>
        ) : (
          <div className="chip-list">
            {field.items.map((item) =>
              item.match ? (
                <mark key={item.value} className="chip mono">
                  {item.value}
                </mark>
              ) : (
                <span key={item.value} className="chip mono">
                  {item.value}
                </span>
              ),
            )}
          </div>
        )
      ) : field.segments && field.segments.some((s) => s.text) ? (
        <span className={`source-value ${field.key === "name" ? "mono" : ""}`}>
          {field.segments.map((segment, i) => (segment.match ? <mark key={i}>{segment.text}</mark> : <span key={i}>{segment.text}</span>))}
        </span>
      ) : (
        <span className="subtle source-value">none recorded</span>
      )}
    </div>
  );
}
