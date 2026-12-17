import { useMemo } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ActivityTimeline } from "../components/activity";
import { BarList, MonthlyColumns } from "../components/charts";
import {
  EmptyState,
  ErrorState,
  LoadingState,
  PageHeader,
  Panel,
  PartialDataNotice,
  Select,
} from "../components/ui";
import { allActivity, mergeMonths, sortedEntries, sumRecords } from "../lib/derive";
import { eventTypeLabel } from "../lib/format";
import { useWorkspace } from "../lib/workspace";

export default function Activity() {
  const { profiles, status, error, refresh, pendingCount, failed } = useWorkspace();
  const [params, setParams] = useSearchParams();
  const developer = params.get("developer") ?? "";
  const eventType = params.get("type") ?? "";
  const repository = params.get("repo") ?? "";

  function setParam(key: string, value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value);
    else next.delete(key);
    setParams(next, { replace: true });
  }

  const scoped = useMemo(
    () => (developer ? profiles.filter((p) => p.username === developer) : profiles),
    [profiles, developer],
  );

  const data = useMemo(() => {
    const records = allActivity(scoped);
    const types = new Set(records.map((r) => r.event.event_type));
    Object.keys(sumRecords(scoped.map((p) => p.summary.activity))).forEach((t) => types.add(t));
    const repos = new Set(records.map((r) => r.event.repository).filter((r): r is string => !!r));
    const filtered = records.filter(
      (r) =>
        (!eventType || r.event.event_type === eventType) &&
        (!repository || r.event.repository === repository),
    );
    return {
      filtered,
      total: records.length,
      types: [...types].sort(),
      repos: [...repos].sort(),
      months: mergeMonths(scoped),
      byType: sortedEntries(sumRecords(scoped.map((p) => p.summary.activity))),
    };
  }, [scoped, eventType, repository]);

  const loading = status === "loading" || (profiles.length === 0 && pendingCount > 0);
  const filtersActive = !!(eventType || repository);

  return (
    <>
      <PageHeader
        eyebrow="Workspace"
        title="Activity"
        description="Chronological repository and developer activity recorded by TRACE during sync."
      />

      <PartialDataNotice
        pending={profiles.length > 0 ? pendingCount : 0}
        failed={failed.map((f) => ({ username: f.item.username, message: "" }))}
        onRetry={() => void refresh()}
      />

      {status === "error" ? (
        <Panel>
          <ErrorState message={error ?? "Could not load activity"} onRetry={() => void refresh()} />
        </Panel>
      ) : loading ? (
        <Panel>
          <LoadingState label="Loading activity" rows={6} />
        </Panel>
      ) : profiles.length === 0 ? (
        <Panel>
          <EmptyState
            icon="activity"
            title="No activity yet"
            description="Activity appears once a developer in your workspace has been synced."
            actions={
              <Link to="/developers" className="btn btn-primary">
                Trace a developer
              </Link>
            }
          />
        </Panel>
      ) : (
        <>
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
              label="Event type"
              value={eventType}
              onChange={(v) => setParam("type", v)}
              options={[{ value: "", label: "All event types" }, ...data.types.map((t) => ({ value: t, label: eventTypeLabel(t) }))]}
            />
            <Select
              label="Repository"
              value={repository}
              onChange={(v) => setParam("repo", v)}
              options={[{ value: "", label: "All repositories" }, ...data.repos.map((r) => ({ value: r, label: r }))]}
            />
            {(filtersActive || developer) && (
              <button type="button" className="btn btn-ghost btn-sm" onClick={() => setParams({}, { replace: true })}>
                Clear filters
              </button>
            )}
          </div>

          <div className="grid grid-main-side">
            <Panel
              title="Events per month"
              description={developer ? `Monthly events for @${developer}.` : "Monthly events across the workspace."}
              footer="Source: summary.events_per_month · not affected by the event-type and repository filters"
            >
              {data.months.length === 0 ? (
                <p className="muted">No events recorded.</p>
              ) : (
                <MonthlyColumns months={data.months} caption="Events per month" />
              )}
            </Panel>
            <Panel title="By event type" footer="Source: summary.activity (all recorded events)">
              <BarList items={data.byType} renderLabel={eventTypeLabel} />
            </Panel>
          </div>

          <Panel
            title="Timeline"
            description={`${data.filtered.length} of ${data.total} recent events`}
            footer="The profile API returns the 10 most recent events per developer; monthly and per-type totals above cover all recorded events."
          >
            {data.filtered.length === 0 ? (
              <EmptyState
                compact
                icon="activity"
                title={filtersActive ? "No recent events match these filters" : "No events recorded"}
              />
            ) : (
              <ActivityTimeline records={data.filtered} showDeveloper={scoped.length > 1} />
            )}
          </Panel>
        </>
      )}
    </>
  );
}
