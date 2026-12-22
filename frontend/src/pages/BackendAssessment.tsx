/**
 * Backend/API evidence assessment (M2.1) for the signed-in developer.
 *
 * One request: GET /api/v1/me/assessments/backend. The page renders what the
 * API returns; it never recomputes a strength or level. The evidence focus
 * lives in the URL (?signal=<key> or ?technology=<key>) so a view can be
 * reloaded and shared, like the Evidence Explorer.
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ApiError, getBackendAssessment } from "../api";
import {
  AssessmentStatusPanel,
  caveatKey,
  CoveragePanel,
  EvidencePanel,
  ExcludedPanel,
  UnclassifiedPanel,
  LimitationsPanel,
  OwnershipPanel,
  SignalCard,
  TechnologyPanel,
  type EvidenceGroup,
} from "../components/assessment";
import { Icon } from "../components/Icon";
import { EmptyState, ErrorState, LoadingState, PageHeader, Panel } from "../components/ui";
import type { AssessmentCaveat, BackendAssessment as Assessment } from "../types";

type LoadState =
  | { phase: "loading" }
  | { phase: "signed-out" }
  | { phase: "error"; message: string }
  | { phase: "ready"; assessment: Assessment; refreshing: boolean };

const BREADCRUMBS = [
  { label: "Your profile", to: "/me" },
  { label: "Backend/API assessment" },
];

export default function BackendAssessment() {
  const [state, setState] = useState<LoadState>({ phase: "loading" });

  const load = useCallback(async (signal?: AbortSignal) => {
    setState((prev) =>
      prev.phase === "ready" ? { ...prev, refreshing: true } : { phase: "loading" },
    );
    try {
      const assessment = await getBackendAssessment(signal);
      if (signal?.aborted) return;
      setState({ phase: "ready", assessment, refreshing: false });
    } catch (err) {
      if (signal?.aborted) return;
      if (err instanceof ApiError && err.status === 401) {
        setState({ phase: "signed-out" });
      } else {
        setState({
          phase: "error",
          message: err instanceof ApiError ? err.message : "Could not load your assessment",
        });
      }
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const header = (
    <PageHeader
      breadcrumbs={BREADCRUMBS}
      eyebrow="Assessment"
      title="Backend/API engineering evidence"
      description="Built from your own deep-sync records: commits, changed files, pull requests, reviews and dependency manifests."
    />
  );

  if (state.phase === "loading") {
    return (
      <>
        {header}
        <Panel>
          <LoadingState label="Loading your assessment" rows={5} />
        </Panel>
      </>
    );
  }

  if (state.phase === "signed-out") {
    return (
      <>
        {header}
        <Panel>
          <EmptyState
            icon="github"
            title="Not connected"
            description="The assessment is built only from your own GitHub records and is visible only to you. Sign in with GitHub to see it."
            actions={
              <a className="btn btn-primary" href="/auth/github?next=/me/assessment">
                <Icon name="github" /> Connect GitHub
              </a>
            }
          />
        </Panel>
      </>
    );
  }

  if (state.phase === "error") {
    return (
      <>
        {header}
        <Panel>
          <ErrorState message={state.message} onRetry={() => void load()} />
        </Panel>
      </>
    );
  }

  return (
    <>
      {header}
      <AssessmentView
        assessment={state.assessment}
        refreshing={state.refreshing}
        onRefresh={() => void load()}
      />
    </>
  );
}

function AssessmentView({
  assessment,
  refreshing,
  onRefresh,
}: {
  assessment: Assessment;
  refreshing: boolean;
  onRefresh: () => void;
}) {
  const [params, setParams] = useSearchParams();
  const signalKey = params.get("signal");
  const technologyKey = params.get("technology");

  const evidenceById = useMemo(
    () => new Map(assessment.evidence.map((item) => [item.id, item])),
    [assessment],
  );

  // Every caveat appears on each signal that relies on its stream; list each once.
  const caveats = useMemo(() => {
    const seen = new Map<string, AssessmentCaveat>();
    for (const s of assessment.signals) for (const c of s.caveats) seen.set(caveatKey(c), c);
    return [...seen.values()];
  }, [assessment]);

  const focusedSignal = assessment.signals.find((s) => s.key === signalKey) ?? null;
  const focusedTechnology = assessment.technologies.find((t) => t.key === technologyKey) ?? null;

  function focus(next: { signal?: string; technology?: string } | null) {
    const p = new URLSearchParams();
    if (next?.signal) p.set("signal", next.signal);
    if (next?.technology) p.set("technology", next.technology);
    setParams(p, { replace: true });
  }

  const close = () => focus(null);

  if (assessment.assessment_status === "not_available") {
    return (
      <>
        <AssessmentStatusPanel assessment={assessment} onRefresh={onRefresh} refreshing={refreshing} />
        <Panel>
          <EmptyState
            icon="sync"
            title="No deep-sync records yet"
            description={
              assessment.sync.state === "none"
                ? "This assessment needs deep-sync records of your own repositories, and TRACE has none stored for your account. A deep sync is queued when you sync your own account and deep sync is enabled on this server."
                : "This assessment needs deep-sync records of your own repositories. The deep sync shown above has not stored any yet; refresh once it has made progress."
            }
            actions={
              <Link to="/me" className="btn">
                Go to your profile
              </Link>
            }
          />
        </Panel>
        <LimitationsPanel limitations={assessment.limitations} />
      </>
    );
  }

  return (
    <>
      <AssessmentStatusPanel assessment={assessment} onRefresh={onRefresh} refreshing={refreshing} />

      <section className="stack" aria-labelledby="assessment-signals">
        <div>
          <h2 id="assessment-signals" className="panel-title">
            Signals
          </h2>
          <p className="panel-desc">
            Strength says how well your stored records support a signal: limited, moderate or strong.
            It is not a skill level, and some signals are descriptive and not rated.
          </p>
        </div>
        <div className="grid grid-cards">
          {assessment.signals.map((signal) => (
            <SignalCard
              key={signal.key}
              signal={signal}
              selected={focusedSignal?.key === signal.key}
              onInspect={() => focus({ signal: signal.key })}
            />
          ))}
        </div>
        {focusedSignal && (
          <EvidencePanel
            title={focusedSignal.title}
            groups={[
              { label: "Evidence", ids: focusedSignal.evidence_ids },
              {
                label: "Corroborating pull requests (do not raise strength)",
                ids: focusedSignal.corroboration_ids,
                corroborating: true,
              },
            ]}
            total={focusedSignal.evidence_total}
            evidenceById={evidenceById}
            onClose={close}
          />
        )}
      </section>

      <TechnologyPanel
        technologies={assessment.technologies}
        selectedKey={focusedTechnology?.key ?? null}
        onInspect={(key) => focus({ technology: key })}
      />
      {focusedTechnology && (
        <EvidencePanel
          title={focusedTechnology.label}
          groups={technologyGroups(focusedTechnology.repositories)}
          total={null}
          evidenceById={evidenceById}
          onClose={close}
        />
      )}

      <CoveragePanel coverage={assessment.coverage} caveats={caveats} />
      <OwnershipPanel ownership={assessment.ownership} />
      <ExcludedPanel
        excluded={assessment.excluded}
        total={assessment.excluded_total}
        byReason={assessment.excluded_by_reason}
      />
      <UnclassifiedPanel
        unclassified={assessment.unclassified}
        total={assessment.unclassified_total}
        byReason={assessment.unclassified_by_reason}
      />
      <LimitationsPanel limitations={assessment.limitations} />
    </>
  );
}

function technologyGroups(
  repositories: Assessment["technologies"][number]["repositories"],
): EvidenceGroup[] {
  const unique = (ids: string[]) => [...new Set(ids)];
  return [
    { label: "Authored usage", ids: unique(repositories.flatMap((r) => r.usage_ids)) },
    { label: "Manifests you edited", ids: unique(repositories.flatMap((r) => r.manifest_change_ids)) },
    { label: "Declared dependencies (observed only)", ids: unique(repositories.flatMap((r) => r.dependency_ids)) },
  ];
}
