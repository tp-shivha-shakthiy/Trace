import { useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Icon } from "../components/Icon";
import { StrengthBadge } from "../components/intel";
import {
  Avatar,
  Badge,
  EmptyState,
  ErrorState,
  LoadingState,
  Notice,
  PageHeader,
  Panel,
  SearchInput,
} from "../components/ui";
import { findingsFor } from "../lib/derive";
import { formatNumber, formatRelative } from "../lib/format";
import { developerRoute, useSession } from "../lib/session";
import { useWorkspace } from "../lib/workspace";

export default function Developers() {
  const { me } = useSession();
  const navigate = useNavigate();
  const { members, status, error, refresh } = useWorkspace();
  const [username, setUsername] = useState("");
  const [filter, setFilter] = useState("");

  function submit(event: React.FormEvent) {
    event.preventDefault();
    const name = username.trim();
    if (name) navigate(developerRoute(name, me));
  }

  const visible = useMemo(() => {
    const q = filter.trim().toLowerCase();
    if (!q) return members;
    return members.filter(({ item }) =>
      `${item.username} ${item.name ?? ""}`.toLowerCase().includes(q),
    );
  }, [members, filter]);

  return (
    <>
      <PageHeader
        eyebrow="Workspace"
        title="Developers"
        description="Developers whose GitHub activity you have synced. Each profile is private to you; demo profiles are visible to everyone."
      />

      <Panel
        title="Trace a developer"
        description={
          me
            ? "Enter a GitHub username. If TRACE has not synced it yet, you can sync its public activity from the profile page."
            : "Connect GitHub to sync developers. Without signing in you can explore the demo profile."
        }
      >
        {me ? (
          <form className="trace-form" onSubmit={submit} role="search">
            <label className="search">
              <Icon name="github" />
              <span className="sr-only">GitHub username</span>
              <input
                className="input"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="GitHub username, e.g. octocat"
                autoComplete="off"
                spellCheck={false}
              />
            </label>
            <button type="submit" className="btn btn-primary" disabled={!username.trim()}>
              Trace <Icon name="arrowRight" />
            </button>
          </form>
        ) : me === null ? (
          <a href="/auth/github" className="btn btn-primary">
            <Icon name="github" /> Connect GitHub
          </a>
        ) : (
          <LoadingState rows={1} />
        )}
      </Panel>

      {status === "error" ? (
        <Panel>
          <ErrorState message={error ?? "Could not load developers"} onRetry={() => void refresh()} />
        </Panel>
      ) : status === "loading" ? (
        <Panel>
          <LoadingState label="Loading developers" rows={4} />
        </Panel>
      ) : members.length === 0 ? (
        <Panel>
          <EmptyState
            icon="developer"
            title="No developers synced yet"
            description="Trace a GitHub username above to build its profile."
          />
        </Panel>
      ) : (
        <section className="stack" aria-label="Developer profiles">
          {members.length > 6 && (
            <div className="filter-bar">
              <SearchInput value={filter} onChange={setFilter} placeholder="Filter developers" label="Filter developers" />
            </div>
          )}
          {me === null && (
            <Notice icon="info">
              Signed-out visitors see demo profiles only. Profiles you sync after connecting GitHub are
              visible only to you.
            </Notice>
          )}
          <div className="grid grid-cards">
            {visible.map(({ item, entry }) => {
              const profile = entry.status === "ready" ? entry.profile : null;
              const findings = profile ? findingsFor(profile) : [];
              const top = [...findings].sort((a, b) => b.domain.score - a.domain.score).slice(0, 3);
              return (
                <Link key={item.username} to={developerRoute(item.username, me)} className="panel card-link">
                  <div className="row">
                    <Avatar src={item.avatar_url} name={item.username} size="md" />
                    <div style={{ minWidth: 0, flex: 1 }}>
                      <div className="card-title truncate">{item.name || item.username}</div>
                      <div className="mono subtle truncate" style={{ fontSize: "var(--text-xs)" }}>
                        @{item.username}
                      </div>
                    </div>
                    {item.is_demo && <Badge tone="info">demo</Badge>}
                    {me && item.username.toLowerCase() === me.username.toLowerCase() && (
                      <Badge tone="accent">you</Badge>
                    )}
                  </div>
                  <div className="card-stats">
                    <span>
                      <b>{formatNumber(profile?.summary.total_repositories ?? item.public_repos)}</b>{" "}
                      {profile ? "repositories" : "public repos"}
                    </span>
                    <span>
                      <b>{formatNumber(item.total_events)}</b> events
                    </span>
                    {profile && (
                      <span>
                        <b>{findings.length}</b> findings
                      </span>
                    )}
                  </div>
                  {entry.status === "loading" ? (
                    <LoadingState rows={1} />
                  ) : entry.status === "error" ? (
                    <span className="badge badge-danger">Profile failed to load</span>
                  ) : top.length > 0 ? (
                    <div className="chip-list">
                      {top.map((f) => (
                        <span key={f.id} className="chip">
                          {f.domain.name}
                          <StrengthBadge strength={f.domain.strength} />
                        </span>
                      ))}
                    </div>
                  ) : (
                    <span className="subtle" style={{ fontSize: "var(--text-sm)" }}>
                      No domain findings yet
                    </span>
                  )}
                  <span className="mono subtle" style={{ fontSize: "var(--text-xs)" }}>
                    {item.last_synced_at ? `last data received ${formatRelative(item.last_synced_at)}` : "sync time not reported"}
                  </span>
                </Link>
              );
            })}
          </div>
          {visible.length === 0 && <EmptyState compact icon="search" title="No developers match" />}
        </section>
      )}
    </>
  );
}
