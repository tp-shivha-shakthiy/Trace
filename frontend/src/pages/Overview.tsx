import { useMemo } from "react";
import { Link } from "react-router-dom";
import { ActivityTimeline } from "../components/activity";
import { BarList, MonthlyColumns } from "../components/charts";
import { Icon } from "../components/Icon";
import { InsightCard } from "../components/intel";
import {
  Avatar,
  Badge,
  EmptyState,
  ErrorState,
  LoadingState,
  MetricCard,
  Notice,
  PageHeader,
  Panel,
  PartialDataNotice,
} from "../components/ui";
import {
  allActivity,
  allFindings,
  allRepositories,
  mergeMonths,
  repositoryRoute,
  sortedEntries,
  sumRecords,
} from "../lib/derive";
import { eventTypeLabel, formatNumber, formatRelative } from "../lib/format";
import { developerRoute, useSession } from "../lib/session";
import { useWorkspace } from "../lib/workspace";

export default function Overview() {
  const { me } = useSession();
  const workspace = useWorkspace();
  const { profiles, members, status, error, refresh, pendingCount, failed } = workspace;

  const data = useMemo(() => {
    const repositories = allRepositories(profiles);
    const findings = allFindings(profiles);
    return {
      repositories,
      findings,
      strongest: findings.filter((f) => f.domain.strength !== "inferred"),
      months: mergeMonths(profiles),
      activity: allActivity(profiles).slice(0, 8),
      eventTypes: sortedEntries(sumRecords(profiles.map((p) => p.summary.activity))),
      totalRepos: profiles.reduce((n, p) => n + p.summary.total_repositories, 0),
      totalEvents: profiles.reduce((n, p) => n + p.summary.total_events, 0),
      topRepos: [...repositories]
        .filter((r) => r.repo.event_count > 0)
        .sort((a, b) => b.repo.event_count - a.repo.event_count)
        .slice(0, 8),
    };
  }, [profiles]);

  if (status === "error") {
    return (
      <>
        <OverviewHeader signedIn={!!me} />
        <Panel>
          <ErrorState title="Workspace unavailable" message={error ?? "Unknown error"} onRetry={() => void refresh()} />
        </Panel>
      </>
    );
  }

  const initialLoading = status === "loading" || (profiles.length === 0 && pendingCount > 0);

  return (
    <>
      <OverviewHeader signedIn={!!me} />

      {me === null && (
        <Notice
          tone="accent"
          icon="info"
          actions={
            <a href="/auth/github" className="btn btn-primary btn-sm">
              <Icon name="github" /> Connect GitHub
            </a>
          }
        >
          <strong>You are viewing the demo workspace.</strong> The demo developer is fictional and
          its sample data is analysed by TRACE exactly like a real account. Connect GitHub to build
          intelligence from your own repositories.
        </Notice>
      )}

      <PartialDataNotice
        pending={profiles.length > 0 ? pendingCount : 0}
        failed={failed.map((f) => ({
          username: f.item.username,
          message: f.entry.status === "error" ? f.entry.message : "",
        }))}
        onRetry={() => void refresh()}
      />

      {initialLoading ? (
        <div className="grid grid-metrics">
          {Array.from({ length: 4 }, (_, i) => (
            <div key={i} className="panel metric">
              <LoadingState rows={2} />
            </div>
          ))}
        </div>
      ) : members.length === 0 ? (
        <Panel>
          <EmptyState
            icon="developer"
            title="No developers in this workspace yet"
            description="Trace a GitHub developer to sync their repositories and activity. TRACE then derives domain findings with the evidence behind each one."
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
            <MetricCard icon="developer" label="Developers" value={formatNumber(members.length)} source="GET /developers" />
            <MetricCard
              icon="repo"
              label="Repositories analysed"
              value={formatNumber(data.totalRepos)}
              source="Σ summary.total_repositories"
            />
            <MetricCard
              icon="activity"
              label="Events recorded"
              value={formatNumber(data.totalEvents)}
              source="Σ summary.total_events"
            />
            <MetricCard
              icon="insight"
              label="Domain findings"
              value={formatNumber(data.findings.length)}
              source="Σ intelligence.domains"
            />
          </div>

          <div className="grid grid-main-side">
            <Panel
              title="Activity trend"
              description="Events per month across every developer in the workspace."
              footer="Source: summary.events_per_month (most recent 12 active months per developer)."
            >
              {data.months.length === 0 ? (
                <EmptyState compact icon="activity" title="No events recorded" description="Synced developers have no recorded activity yet." />
              ) : (
                <MonthlyColumns months={data.months} caption="Events per month across the workspace" />
              )}
            </Panel>
            <Panel title="Event mix" description="Recorded events by normalized type." footer="Source: summary.activity">
              <BarList items={data.eventTypes} renderLabel={eventTypeLabel} />
            </Panel>
          </div>

          <section className="stack" aria-labelledby="findings-heading">
            <div className="row spread">
              <div>
                <h2 id="findings-heading" className="panel-title">
                  Strongest findings
                </h2>
                <p className="panel-desc">Domains TRACE identified, demonstrated by recorded work, ranked by evidence strength and score.</p>
              </div>
              {data.findings.length > 0 && (
                <Link to="/insights" className="btn btn-sm">
                  All insights <Icon name="arrowRight" />
                </Link>
              )}
            </div>
            {data.strongest.length === 0 ? (
              <Panel>
                <EmptyState
                  compact
                  icon="insight"
                  title="No findings yet"
                  description="No domain is demonstrated by recorded work yet. Insights also lists domains that are only inferred."
                />
              </Panel>
            ) : (
              <div className="grid grid-cards">
                {data.strongest.slice(0, 3).map((finding) => (
                  <InsightCard key={finding.id} finding={finding} showDeveloper={members.length > 1} />
                ))}
              </div>
            )}
          </section>

          <div className="grid grid-2">
            <Panel
              title="Most active repositories"
              description="Repositories ranked by recorded events."
              footer="Source: repositories[].event_count"
              actions={
                <Link to="/repositories" className="btn btn-sm btn-ghost">
                  View all
                </Link>
              }
            >
              <BarList
                items={data.topRepos.map((r) => [r.repo.full_name, r.repo.event_count])}
                emptyLabel="No repository has recorded events yet."
                renderLabel={(fullName) => (
                  <Link to={repositoryRoute(fullName)} className="mono">
                    {fullName}
                  </Link>
                )}
              />
            </Panel>
            <Panel
              title="Recent activity"
              description="Latest events across the workspace."
              footer="Source: recent_activity (10 most recent per developer)"
              actions={
                <Link to="/activity" className="btn btn-sm btn-ghost">
                  Timeline
                </Link>
              }
            >
              {data.activity.length === 0 ? (
                <p className="muted">No events recorded.</p>
              ) : (
                <ActivityTimeline records={data.activity} showDeveloper={members.length > 1} />
              )}
            </Panel>
          </div>

          <Panel
            title="Synchronization"
            description="When each developer's data was last received from GitHub."
            footer="Source: GET /developers → last_synced_at (latest event received)"
            flush
          >
            <ul className="list-rows">
              {members.map(({ item, entry }) => (
                <li key={item.username}>
                  <Link to={developerRoute(item.username, me)} className="list-row">
                    <Avatar src={item.avatar_url} name={item.username} />
                    <span className="truncate" style={{ flex: 1 }}>
                      <span style={{ fontWeight: 500 }}>{item.name || item.username}</span>{" "}
                      <span className="mono subtle">@{item.username}</span>
                    </span>
                    {item.is_demo && <Badge tone="info">demo</Badge>}
                    {entry.status === "error" && <Badge tone="danger">failed to load</Badge>}
                    <span className="mono subtle hide-sm" style={{ fontSize: "var(--text-xs)" }}>
                      {formatNumber(item.total_events)} events
                    </span>
                    <span
                      className="mono subtle"
                      style={{ fontSize: "var(--text-xs)", minWidth: 96, textAlign: "right" }}
                      title={item.last_synced_at ? new Date(item.last_synced_at).toLocaleString() : undefined}
                    >
                      {item.last_synced_at
                        ? formatRelative(item.last_synced_at)
                        : item.total_events > 0
                          ? "not reported"
                          : "no events yet"}
                    </span>
                  </Link>
                </li>
              ))}
            </ul>
          </Panel>
        </>
      )}
    </>
  );
}

function OverviewHeader({ signedIn }: { signedIn: boolean }) {
  return (
    <PageHeader
      eyebrow="Overview"
      title="Engineering intelligence"
      description={
        signedIn
          ? "What is happening across your synced repositories, which engineering domains TRACE has identified, and the evidence behind each finding."
          : "TRACE turns repository activity into explainable findings. Every finding links to the repository evidence that produced it."
      }
      actions={
        <Link to="/evidence" className="btn">
          <Icon name="evidence" /> Evidence Explorer
        </Link>
      }
    />
  );
}
