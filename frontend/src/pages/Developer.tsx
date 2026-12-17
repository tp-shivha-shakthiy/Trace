import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  ApiError,
  deleteFetchedProfile,
  getMyProfile,
  getProfile,
  syncAndWait,
  waitForJob,
} from "../api";
import { ActivityTimeline } from "../components/activity";
import { BarList, MonthlyColumns } from "../components/charts";
import { Icon } from "../components/Icon";
import { InsightCard, SignalSummaryCard } from "../components/intel";
import {
  Avatar,
  Badge,
  EmptyState,
  ErrorState,
  ExternalLink,
  LoadingState,
  MetricCard,
  Notice,
  PageHeader,
  Panel,
} from "../components/ui";
import { fillMonths, findingsFor, repositoryRoute, sortedEntries } from "../lib/derive";
import { eventTypeLabel, formatDate, formatNumber, plural } from "../lib/format";
import { useWorkspace } from "../lib/workspace";
import type { DeveloperProfile } from "../types";

type SyncState =
  | { phase: "idle" }
  | { phase: "syncing"; status: string }
  | { phase: "failed"; message: string };

export default function Developer({ self = false }: { self?: boolean }) {
  const { username = "" } = useParams();
  const navigate = useNavigate();
  const workspace = useWorkspace();
  const [profile, setProfile] = useState<DeveloperProfile | null>(null);
  const [notFound, setNotFound] = useState(false);
  const [connectRequired, setConnectRequired] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [sync, setSync] = useState<SyncState>({ phase: "idle" });
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [searchParams, setSearchParams] = useSearchParams();

  const refresh = useCallback(async () => {
    setLoading(true);
    setNotFound(false);
    setConnectRequired(false);
    setLoadError(null);
    setSync({ phase: "idle" });
    try {
      setProfile(self ? await getMyProfile() : await getProfile(username));
    } catch (err) {
      setProfile(null);
      if (err instanceof ApiError && err.status === 404) {
        setNotFound(true);
      } else if (err instanceof ApiError && err.status === 401 && self) {
        setConnectRequired(true);
      } else {
        setLoadError(err instanceof ApiError ? err.message : "Could not load this profile");
      }
    } finally {
      setLoading(false);
    }
  }, [self, username]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // A finished sync or deletion changes workspace-wide views as well.
  const refreshWorkspace = workspace.refresh;

  // When OAuth lands us here with ?job=<id>, the callback enqueued the sync
  // that populates this page; poll it so the initial sync is visible instead
  // of a profile that already looks synced.
  //
  // The job id is moved out of the URL into component state. Polling depends
  // only on that state, so stripping ``?job=`` from the URL (which changes
  // ``searchParams``) never cancels it. Each polling run owns an
  // AbortController that cleanup aborts, which both stops further requests
  // and discards stale updates; under StrictMode's mount -> cleanup -> mount
  // the first run is aborted before it can update state, leaving exactly one
  // effective poller.
  const [trackedJob, setTrackedJob] = useState<string | null>(() => searchParams.get("job"));
  const urlJob = searchParams.get("job");
  useEffect(() => {
    if (!urlJob) return;
    setTrackedJob(urlJob);
    const params = new URLSearchParams(searchParams);
    params.delete("job");
    setSearchParams(params, { replace: true });
  }, [urlJob, searchParams, setSearchParams]);

  // Latest refresh() without making it a polling dependency: a new refresh
  // identity (e.g. route change) must not restart an in-flight poll.
  const refreshRef = useRef(refresh);
  useEffect(() => {
    refreshRef.current = refresh;
  }, [refresh]);
  const refreshWorkspaceRef = useRef(refreshWorkspace);
  useEffect(() => {
    refreshWorkspaceRef.current = refreshWorkspace;
  }, [refreshWorkspace]);

  useEffect(() => {
    if (!trackedJob) return;
    const controller = new AbortController();
    const { signal } = controller;
    setSync({ phase: "syncing", status: "queued" });
    (async () => {
      try {
        const job = await waitForJob(
          trackedJob,
          (status) => {
            if (!signal.aborted) setSync({ phase: "syncing", status });
          },
          signal,
        );
        if (signal.aborted) return;
        setTrackedJob(null);
        if (job.status === "failed") {
          setSync({
            phase: "failed",
            message: job.error_message || "Sync failed without an error message",
          });
        } else {
          setSync({ phase: "idle" });
          await refreshRef.current();
          void refreshWorkspaceRef.current();
        }
      } catch (err) {
        if (signal.aborted) return;
        setTrackedJob(null);
        setSync({
          phase: "failed",
          message: err instanceof ApiError ? err.message : "Sync failed",
        });
      }
    })();
    return () => {
      controller.abort();
    };
  }, [trackedJob]);

  const syncUsername = profile?.username ?? username;

  const connectHref = self
    ? "/auth/github"
    : `/auth/github?next=/developers/${encodeURIComponent(syncUsername)}`;

  async function runSync() {
    setSync({ phase: "syncing", status: "queued" });
    try {
      const job = await syncAndWait(syncUsername, (status) => setSync({ phase: "syncing", status }));
      if (job.status === "failed") {
        setSync({
          phase: "failed",
          message: job.error_message || "Sync failed without an error message",
        });
      } else {
        setSync({ phase: "idle" });
        await refresh();
        void refreshWorkspace();
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setSync({ phase: "idle" });
        setConnectRequired(true);
        return;
      }
      setSync({
        phase: "failed",
        message: err instanceof ApiError ? err.message : "Sync request failed",
      });
    }
  }

  async function removeFetchedProfile() {
    if (!profile || !window.confirm(`Delete your fetched data for @${profile.username}?`)) {
      return;
    }
    setDeleting(true);
    setDeleteError(null);
    try {
      await deleteFetchedProfile(profile.username);
      void refreshWorkspace();
      navigate("/developers");
    } catch (err) {
      setDeleteError(err instanceof ApiError ? err.message : "Could not delete fetched data");
    } finally {
      setDeleting(false);
    }
  }

  const displayName = self ? "Your profile" : `@${username}`;
  const breadcrumbs = [{ label: "Developers", to: "/developers" }, { label: profile ? `@${profile.username}` : displayName }];

  if (loading) {
    return (
      <>
        <PageHeader breadcrumbs={breadcrumbs} title={displayName} />
        <Panel>
          <LoadingState label={`Loading ${displayName}`} rows={5} />
        </Panel>
      </>
    );
  }

  if (connectRequired) {
    return (
      <>
        <PageHeader breadcrumbs={breadcrumbs} title={displayName} />
        <Panel>
          <EmptyState
            icon="github"
            title="Not connected"
            description="Sign in with GitHub to connect your account, then sync developers. Your own profile includes private repositories, visible only to you."
            actions={
              <>
                <a className="btn btn-primary" href={connectHref}>
                  <Icon name="github" /> Connect GitHub
                </a>
                <Link to="/developers" className="btn">
                  All developers
                </Link>
              </>
            }
          />
        </Panel>
      </>
    );
  }

  if (notFound) {
    return (
      <>
        <PageHeader breadcrumbs={breadcrumbs} title={`@${username || "developer"}`} />
        <Panel>
          <EmptyState
            icon="sync"
            title={`@${username || "developer"} is not synced yet`}
            description="TRACE has not ingested this developer for you. Sync their public GitHub activity to build their domain profile."
            actions={
              <>
                <SyncButton state={sync} onSync={runSync} />
                <Link to="/developers" className="btn">
                  All developers
                </Link>
              </>
            }
          />
          {sync.phase === "failed" && (
            <Notice tone="danger" icon="alert">
              Sync failed: {sync.message}
            </Notice>
          )}
        </Panel>
      </>
    );
  }

  if (loadError || !profile) {
    return (
      <>
        <PageHeader breadcrumbs={breadcrumbs} title={displayName} />
        <Panel>
          <ErrorState message={loadError ?? "Profile unavailable"} onRetry={() => void refresh()} />
        </Panel>
      </>
    );
  }

  return (
    <ProfileView
      profile={profile}
      breadcrumbs={breadcrumbs}
      sync={sync}
      onSync={runSync}
      onDelete={removeFetchedProfile}
      deleting={deleting}
      deleteError={deleteError}
    />
  );
}

function ProfileView({
  profile,
  breadcrumbs,
  sync,
  onSync,
  onDelete,
  deleting,
  deleteError,
}: {
  profile: DeveloperProfile;
  breadcrumbs: Array<{ label: string; to?: string }>;
  sync: SyncState;
  onSync: () => void;
  onDelete: () => void;
  deleting: boolean;
  deleteError: string | null;
}) {
  const findings = useMemo(() => findingsFor(profile), [profile]);
  const months = useMemo(
    () => fillMonths(new Map(profile.summary.events_per_month.map((m) => [m.month, m.events]))),
    [profile],
  );
  const activity = profile.recent_activity.map((event) => ({ event, developer: profile }));
  const { summary } = profile;

  return (
    <>
      <PageHeader breadcrumbs={breadcrumbs} title={profile.name || profile.username} eyebrow="Developer" />

      {profile.is_demo && (
        <Notice
          tone="accent"
          icon="info"
          actions={
            <a href="/auth/github" className="btn btn-sm">
              Connect GitHub
            </a>
          }
        >
          <strong>Demo profile.</strong> This developer is fictional and the data is sample data,
          analysed by TRACE like any real account.
        </Notice>
      )}

      <section className="panel profile-head" aria-label="Profile">
        <Avatar src={profile.avatar_url} name={profile.username} size="lg" />
        <div className="profile-id">
          <div className="row row-wrap">
            {profile.html_url ? (
              <ExternalLink href={profile.html_url}>
                <span className="mono">@{profile.username}</span>
              </ExternalLink>
            ) : (
              <span className="mono muted">@{profile.username}</span>
            )}
            {profile.is_owner && <Badge tone="accent">your profile</Badge>}
            {profile.is_demo && <Badge tone="info">demo</Badge>}
          </div>
          {profile.bio && <p style={{ marginTop: "var(--space-2)" }}>{profile.bio}</p>}
          <div className="profile-meta">
            {profile.company && <span>{profile.company}</span>}
            {profile.location && <span>{profile.location}</span>}
            <span>
              <b>{formatNumber(profile.public_repos)}</b> public repos
            </span>
            <span>
              <b>{formatNumber(profile.followers)}</b> followers
            </span>
            <span>
              <b>{formatNumber(profile.following)}</b> following
            </span>
          </div>
        </div>
        <div className="profile-actions">
          {!profile.is_demo && <SyncButton state={sync} onSync={onSync} />}
          {profile.is_fetched && (
            <button type="button" className="btn btn-danger" onClick={onDelete} disabled={deleting}>
              {deleting ? "Deleting…" : "Delete fetched data"}
            </button>
          )}
        </div>
      </section>

      {sync.phase === "failed" && (
        <Notice tone="danger" icon="alert">
          Sync failed: {sync.message}
        </Notice>
      )}
      {deleteError && (
        <Notice tone="danger" icon="alert">
          {deleteError}
        </Notice>
      )}

      <div className="grid grid-metrics">
        <MetricCard icon="repo" label="Repositories" value={formatNumber(summary.total_repositories)} source="summary.total_repositories" />
        <MetricCard icon="activity" label="Events" value={formatNumber(summary.total_events)} source="summary.total_events" />
        <MetricCard
          icon="insight"
          label="Domains inferred"
          value={profile.intelligence ? profile.intelligence.domains.length : summary.domain_signals.length}
          source={profile.intelligence ? "intelligence.domains" : "summary.domain_signals"}
        />
        <MetricCard icon="sync" label="Last activity" value={<span style={{ fontSize: "var(--text-lg)" }}>{formatDate(summary.last_activity_at)}</span>} source="summary.last_activity_at" />
      </div>

      {profile.is_owner && (
        <Notice
          icon="evidence"
          actions={
            <Link to="/me/assessment" className="btn btn-sm">
              Open assessment <Icon name="arrowRight" />
            </Link>
          }
        >
          <strong>Backend/API engineering evidence.</strong> See which of your commits, changed files,
          pull requests, reviews and manifests support each backend signal, and how complete the data is.
        </Notice>
      )}

      <section className="stack" aria-labelledby="dev-findings">
        <div>
          <h2 id="dev-findings" className="panel-title">
            Engineering findings
          </h2>
          <p className="panel-desc">Domains TRACE inferred from this developer's repositories. Open a finding to inspect its evidence.</p>
        </div>
        {findings.length > 0 ? (
          <div className="grid grid-cards">
            {findings.map((finding) => (
              <InsightCard key={finding.id} finding={finding} showDeveloper={false} />
            ))}
          </div>
        ) : summary.domain_signals.length > 0 ? (
          <div className="grid grid-cards">
            {summary.domain_signals.map((signal) => (
              <SignalSummaryCard key={signal.domain} signal={signal} />
            ))}
          </div>
        ) : (
          <Panel>
            <EmptyState
              compact
              icon="insight"
              title="No domain intelligence yet"
              description="TRACE has no language, topic, or keyword evidence for this developer."
            />
          </Panel>
        )}
      </section>

      <div className="grid grid-main-side">
        <Panel title="Activity" description="Events per month." footer="Source: summary.events_per_month">
          {months.length === 0 ? (
            <p className="muted">No events recorded.</p>
          ) : (
            <MonthlyColumns months={months} caption={`Events per month for ${profile.username}`} />
          )}
        </Panel>
        <Panel title="By event type" footer="Source: summary.activity">
          <BarList items={sortedEntries(summary.activity)} renderLabel={eventTypeLabel} />
        </Panel>
      </div>

      <div className="grid grid-2">
        <Panel title="Languages" description="Repositories using each language." footer="Source: summary.languages (top 10)">
          <BarList items={sortedEntries(summary.languages)} emptyLabel="No language data" />
        </Panel>
        <Panel
          title="Activity by domain"
          description="Events on repositories classified into each domain. A repository can count toward several domains."
          footer="Source: summary.events_by_domain · summary.domains"
        >
          <BarList
            items={sortedEntries(summary.events_by_domain)}
            renderLabel={(domain) => (
              <span>
                {domain}{" "}
                <span className="subtle" style={{ fontSize: "var(--text-xs)" }}>
                  · {plural(summary.domains[domain]?.repository_count ?? 0, "repo")}
                </span>
              </span>
            )}
          />
        </Panel>
      </div>

      <Panel
        title="Repositories"
        flush
        footer={
          profile.repositories.length < summary.total_repositories
            ? `Showing ${profile.repositories.length} of ${summary.total_repositories} (the profile API returns the 20 most starred).`
            : undefined
        }
      >
        {profile.repositories.length === 0 ? (
          <EmptyState compact icon="repo" title="No repositories ingested" />
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>Repository</th>
                  <th className="hide-sm">Language</th>
                  <th className="hide-sm">Domains</th>
                  <th className="num">Events</th>
                  <th className="num hide-sm">Stars</th>
                  <th className="num">Pushed</th>
                </tr>
              </thead>
              <tbody>
                {profile.repositories.map((repo) => (
                  <tr key={repo.full_name}>
                    <td>
                      <div className="row row-wrap" style={{ gap: 6 }}>
                        <Link to={repositoryRoute(repo.full_name)} className="repo-cell-name mono">
                          {repo.full_name}
                        </Link>
                        {repo.is_private && (
                          <Badge tone="warn">
                            <Icon name="lock" className="icon" /> private
                          </Badge>
                        )}
                      </div>
                      {repo.description && <span className="repo-cell-desc">{repo.description}</span>}
                    </td>
                    <td className="hide-sm">{repo.language || "–"}</td>
                    <td className="hide-sm">{repo.domains.length > 0 ? repo.domains.join(", ") : "–"}</td>
                    <td className="num">{formatNumber(repo.event_count)}</td>
                    <td className="num hide-sm">{formatNumber(repo.stargazers_count)}</td>
                    <td className="num">{formatDate(repo.pushed_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      <Panel
        title="Recent activity"
        footer="Source: recent_activity (10 most recent events)"
        actions={
          <Link to={`/activity?developer=${encodeURIComponent(profile.username)}`} className="btn btn-sm btn-ghost">
            Activity view
          </Link>
        }
      >
        {activity.length === 0 ? (
          <p className="muted">No events recorded.</p>
        ) : (
          <ActivityTimeline records={activity} showDeveloper={false} />
        )}
      </Panel>
    </>
  );
}

function SyncButton({ state, onSync }: { state: SyncState; onSync: () => void }) {
  if (state.phase === "syncing") {
    return (
      <span className="badge badge-accent" role="status" style={{ height: 32, padding: "0 12px" }}>
        <span className="spinner" aria-hidden="true" /> Syncing from GitHub · {state.status}
      </span>
    );
  }
  return (
    <button type="button" className="btn btn-primary" onClick={onSync}>
      <Icon name="sync" /> {state.phase === "failed" ? "Retry sync" : "Sync from GitHub"}
    </button>
  );
}
