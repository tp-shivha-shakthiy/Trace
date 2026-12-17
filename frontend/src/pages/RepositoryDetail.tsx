import { useMemo } from "react";
import { Link, useParams } from "react-router-dom";
import { ActivityTimeline } from "../components/activity";
import { Icon } from "../components/Icon";
import { ScoreMeter, SignalChip, StrengthBadge } from "../components/intel";
import {
  Avatar,
  Badge,
  EmptyState,
  ExternalLink,
  LoadingState,
  PageHeader,
  Panel,
} from "../components/ui";
import { allActivity, allFindings, allRepositories, evidenceRoute, findingsCitingRepository } from "../lib/derive";
import { formatDate, formatNumber } from "../lib/format";
import { developerRoute, useSession } from "../lib/session";
import { useWorkspace } from "../lib/workspace";

export default function RepositoryDetail() {
  const { owner = "", name = "" } = useParams();
  const fullName = `${owner}/${name}`;
  const { me } = useSession();
  const { profiles, status, pendingCount } = useWorkspace();

  const data = useMemo(() => {
    const records = allRepositories(profiles).filter((r) => r.repo.full_name === fullName);
    const findings = findingsCitingRepository(allFindings(profiles), fullName);
    const activity = allActivity(profiles).filter((a) => a.event.repository === fullName);
    return { records, findings, activity };
  }, [profiles, fullName]);

  const breadcrumbs = [{ label: "Repositories", to: "/repositories" }, { label: fullName }];
  const stillLoading = status === "loading" || pendingCount > 0;

  if (data.records.length === 0) {
    return (
      <>
        <PageHeader breadcrumbs={breadcrumbs} title={<span className="mono">{fullName}</span>} />
        <Panel>
          {stillLoading ? (
            <LoadingState label="Loading repository" rows={5} />
          ) : (
            <EmptyState
              icon="repo"
              title="Repository not in your workspace"
              description="TRACE only shows repositories synced for developers you can access. It may not be synced, or it is beyond the 20 repositories the profile API returns per developer."
              actions={
                <Link to="/repositories" className="btn">
                  All repositories
                </Link>
              }
            />
          )}
        </Panel>
      </>
    );
  }

  const { repo } = data.records[0];

  return (
    <>
      <PageHeader
        breadcrumbs={breadcrumbs}
        eyebrow="Repository"
        title={<span className="mono">{fullName}</span>}
        description={repo.description ?? undefined}
        actions={
          repo.html_url ? (
            <a href={repo.html_url} target="_blank" rel="noreferrer" className="btn">
              <Icon name="github" /> View on GitHub <span className="sr-only">(opens in a new tab)</span>
            </a>
          ) : undefined
        }
      />

      <div className="row row-wrap" style={{ gap: "var(--space-2)" }}>
        {repo.is_private ? (
          <Badge tone="warn">
            <Icon name="lock" className="icon" /> private
          </Badge>
        ) : (
          <Badge>public</Badge>
        )}
        <Badge>
          <Icon name="activity" className="icon" /> {formatNumber(repo.event_count)} events
        </Badge>
        <Badge>
          <Icon name="star" className="icon" /> {formatNumber(repo.stargazers_count)}
        </Badge>
        <Badge>
          <Icon name="fork" className="icon" /> {formatNumber(repo.forks_count)}
        </Badge>
        <Badge>pushed {formatDate(repo.pushed_at)}</Badge>
      </div>

      <div className="grid grid-main-side">
        <div className="stack" style={{ gap: "var(--space-4)" }}>
          <Panel
            title="Findings citing this repository"
            description="Domain findings whose evidence includes signals from this repository."
          >
            {data.findings.length === 0 ? (
              <EmptyState
                compact
                icon="insight"
                title="Not cited by any finding"
                description="This repository's metadata did not contribute evidence to any developer domain finding."
              />
            ) : (
              <ul className="stack">
                {data.findings.map((finding) => {
                  const evidence = finding.domain.repositories.find((r) => r.full_name === fullName);
                  return (
                    <li key={finding.id} className="evidence-repo" style={{ padding: "var(--space-3) var(--space-4)" }}>
                      <div className="row row-wrap spread">
                        <div className="row row-wrap">
                          <span style={{ fontWeight: 600 }}>{finding.domain.name}</span>
                          <StrengthBadge strength={finding.domain.strength} />
                          <ScoreMeter score={finding.domain.score} />
                          {data.records.length > 1 || profiles.length > 1 ? (
                            <span className="mono subtle" style={{ fontSize: "var(--text-xs)" }}>
                              @{finding.developer.username}
                            </span>
                          ) : null}
                        </div>
                        <Link className="btn btn-sm" to={evidenceRoute(finding.developer.username, finding.domain.name, fullName)}>
                          Trace evidence <Icon name="arrowRight" />
                        </Link>
                      </div>
                      {evidence && (
                        <div className="chip-list" style={{ marginTop: "var(--space-2)" }}>
                          {evidence.evidence.map((signal) => (
                            <SignalChip key={`${signal.type}:${signal.value}`} signal={signal} />
                          ))}
                        </div>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </Panel>

          <Panel
            title="Recent activity"
            description="Events on this repository among each developer's most recent events."
            footer="Source: recent_activity (10 most recent per developer) — older events are counted in the total but not listed."
          >
            {data.activity.length === 0 ? (
              <p className="muted">No recent events on this repository.</p>
            ) : (
              <ActivityTimeline records={data.activity} linkRepositories={false} showDeveloper={profiles.length > 1} />
            )}
          </Panel>
        </div>

        <div className="stack" style={{ gap: "var(--space-4)" }}>
          <Panel title="Metadata" description="The fields TRACE uses as evidence.">
            <dl className="stack" style={{ margin: 0 }}>
              <MetaRow label="Primary language">{repo.language ?? "–"}</MetaRow>
              <MetaRow label="Languages">
                {repo.languages.length ? (
                  <div className="chip-list">
                    {repo.languages.map((l) => (
                      <span key={l} className="chip">
                        {l}
                      </span>
                    ))}
                  </div>
                ) : (
                  "–"
                )}
              </MetaRow>
              <MetaRow label="Topics">
                {repo.topics.length ? (
                  <div className="chip-list">
                    {repo.topics.map((t) => (
                      <span key={t} className="chip mono">
                        {t}
                      </span>
                    ))}
                  </div>
                ) : (
                  "–"
                )}
              </MetaRow>
              <MetaRow label="Classified domains">
                {repo.domains.length ? (
                  <div className="chip-list">
                    {repo.domains.map((d) => (
                      <span key={d} className="badge badge-accent">
                        {d}
                      </span>
                    ))}
                  </div>
                ) : (
                  "–"
                )}
              </MetaRow>
              {repo.html_url && (
                <MetaRow label="Source">
                  <ExternalLink href={repo.html_url}>
                    <span className="mono">{repo.html_url.replace(/^https?:\/\//, "")}</span>
                  </ExternalLink>
                </MetaRow>
              )}
            </dl>
          </Panel>

          <Panel title="Developers" description="Workspace developers this repository was synced for." flush>
            <ul className="list-rows">
              {data.records.map(({ developer }) => (
                <li key={developer.username}>
                  <Link to={developerRoute(developer.username, me)} className="list-row">
                    <Avatar src={developer.avatar_url} name={developer.username} size="sm" />
                    <span className="truncate">{developer.name || developer.username}</span>
                    <span className="mono subtle">@{developer.username}</span>
                  </Link>
                </li>
              ))}
            </ul>
          </Panel>
        </div>
      </div>
    </>
  );
}

function MetaRow({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="stack" style={{ gap: 4 }}>
      <dt className="label">{label}</dt>
      <dd style={{ margin: 0, fontSize: "var(--text-sm)" }}>{children}</dd>
    </div>
  );
}
