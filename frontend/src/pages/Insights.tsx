import { useMemo } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Icon } from "../components/Icon";
import { InsightCard, SignalSummaryCard } from "../components/intel";
import {
  EmptyState,
  ErrorState,
  LoadingState,
  Notice,
  PageHeader,
  Panel,
  PartialDataNotice,
  Select,
} from "../components/ui";
import { allFindings, STRENGTH_ORDER } from "../lib/derive";
import { METHODOLOGY_VERSION, STRENGTH_RULES } from "../lib/methodology";
import { useWorkspace } from "../lib/workspace";
import type { DomainStrength } from "../types";

export default function Insights() {
  const { profiles, status, error, refresh, pendingCount, failed } = useWorkspace();
  const [params, setParams] = useSearchParams();
  const developer = params.get("developer") ?? "";
  const strength = params.get("strength") ?? "";
  const domain = params.get("domain") ?? "";

  function setParam(key: string, value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value);
    else next.delete(key);
    setParams(next, { replace: true });
  }

  const findings = useMemo(() => allFindings(profiles), [profiles]);
  const domains = useMemo(() => [...new Set(findings.map((f) => f.domain.name))].sort(), [findings]);
  const filtered = findings.filter(
    (f) =>
      (!developer || f.developer.username === developer) &&
      (!strength || f.domain.strength === strength) &&
      (!domain || f.domain.name === domain),
  );
  const counts = findings.reduce<Record<string, number>>((acc, f) => {
    acc[f.domain.strength] = (acc[f.domain.strength] ?? 0) + 1;
    return acc;
  }, {});
  // Profiles that predate the V1 intelligence block only carry summary signals.
  const legacy = profiles.filter((p) => !p.intelligence && p.summary.domain_signals.length > 0);
  const loading = status === "loading" || (profiles.length === 0 && pendingCount > 0);

  return (
    <>
      <PageHeader
        eyebrow="Intelligence"
        title="Engineering Insights"
        description="Structured findings TRACE derived from repository evidence. Each finding is a technical domain with a computed evidence score, a strength level, and the repositories and signals that support it."
        actions={
          <Link to="/evidence" className="btn">
            <Icon name="evidence" /> Evidence Explorer
          </Link>
        }
      />

      <PartialDataNotice
        pending={profiles.length > 0 ? pendingCount : 0}
        failed={failed.map((f) => ({ username: f.item.username, message: "" }))}
        onRetry={() => void refresh()}
      />

      {status === "error" ? (
        <Panel>
          <ErrorState message={error ?? "Could not load insights"} onRetry={() => void refresh()} />
        </Panel>
      ) : loading ? (
        <Panel>
          <LoadingState label="Loading insights" rows={6} />
        </Panel>
      ) : findings.length === 0 && legacy.length === 0 ? (
        <Panel>
          <EmptyState
            icon="insight"
            title="No findings yet"
            description="Findings appear when synced repositories contain language, topic or keyword evidence that passes TRACE's minimum-evidence rule."
            actions={
              <Link to="/developers" className="btn btn-primary">
                Trace a developer
              </Link>
            }
          />
        </Panel>
      ) : (
        <>
          <div className="grid grid-metrics">
            {(["strong", "moderate", "emerging", "inferred"] as DomainStrength[]).map((level) => (
              <button
                key={level}
                type="button"
                className="panel metric"
                style={{ textAlign: "left", cursor: "pointer", borderColor: strength === level ? "var(--accent-border)" : undefined }}
                aria-pressed={strength === level}
                onClick={() => setParam("strength", strength === level ? "" : level)}
              >
                <span className="metric-label" style={{ textTransform: "capitalize" }}>
                  {level} findings
                </span>
                <span className="metric-value">{counts[level] ?? 0}</span>
                <span className="metric-source">{STRENGTH_RULES.find((r) => r.strength === level)?.text}</span>
              </button>
            ))}
          </div>

          <div className="filter-bar">
            {profiles.length > 1 && (
              <Select
                label="Developer"
                value={developer}
                onChange={(v) => setParam("developer", v)}
                options={[
                  { value: "", label: "All developers" },
                  ...profiles.map((p) => ({ value: p.username, label: `@${p.username}` })),
                ]}
              />
            )}
            <Select
              label="Domain"
              value={domain}
              onChange={(v) => setParam("domain", v)}
              options={[{ value: "", label: "All domains" }, ...domains.map((d) => ({ value: d, label: d }))]}
            />
            <Select
              label="Strength"
              value={strength}
              onChange={(v) => setParam("strength", v)}
              options={[
                { value: "", label: "Any strength" },
                ...Object.keys(STRENGTH_ORDER).map((s) => ({ value: s, label: s })),
              ]}
            />
            <span className="filter-summary" aria-live="polite">
              {filtered.length} of {findings.length} findings · {METHODOLOGY_VERSION}
            </span>
          </div>

          {filtered.length === 0 ? (
            findings.length > 0 && (
              <Panel>
                <EmptyState compact icon="search" title="No findings match these filters" />
              </Panel>
            )
          ) : (
            <div className="grid grid-cards">
              {filtered.map((finding) => (
                <InsightCard key={finding.id} finding={finding} showDeveloper={profiles.length > 1} maxSignals={8} />
              ))}
            </div>
          )}

          {legacy.length > 0 && (
            <section className="stack">
              <Notice icon="info">
                These profiles returned summary signals without the V1 evidence breakdown, so their
                findings cannot be traced to individual signals.
              </Notice>
              <div className="grid grid-cards">
                {legacy.flatMap((p) =>
                  p.summary.domain_signals.map((signal) => (
                    <SignalSummaryCard key={`${p.username}-${signal.domain}`} signal={signal} />
                  )),
                )}
              </div>
            </section>
          )}
        </>
      )}
    </>
  );
}
