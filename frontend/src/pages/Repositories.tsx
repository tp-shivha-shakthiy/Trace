import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Icon } from "../components/Icon";
import {
  Badge,
  EmptyState,
  ErrorState,
  LoadingState,
  PageHeader,
  Panel,
  PartialDataNotice,
  SearchInput,
  Select,
} from "../components/ui";
import { allRepositories, repositoryRoute, type RepositoryRecord } from "../lib/derive";
import { formatDate, formatNumber } from "../lib/format";
import { developerRoute, useSession } from "../lib/session";
import { useWorkspace } from "../lib/workspace";

type SortKey = "events" | "stars" | "pushed" | "name";

const SORTS: Record<SortKey, (a: RepositoryRecord, b: RepositoryRecord) => number> = {
  events: (a, b) => b.repo.event_count - a.repo.event_count,
  stars: (a, b) => b.repo.stargazers_count - a.repo.stargazers_count,
  pushed: (a, b) => (b.repo.pushed_at ?? "").localeCompare(a.repo.pushed_at ?? ""),
  name: (a, b) => a.repo.full_name.localeCompare(b.repo.full_name),
};

export default function Repositories() {
  const { me } = useSession();
  const { profiles, status, error, refresh, pendingCount, failed, members } = useWorkspace();
  const [params, setParams] = useSearchParams();
  const [query, setQuery] = useState(params.get("q") ?? "");

  const language = params.get("language") ?? "";
  const domain = params.get("domain") ?? "";
  const developer = params.get("developer") ?? "";
  const visibility = params.get("visibility") ?? "";
  const sort = (params.get("sort") as SortKey) || "events";

  function setParam(key: string, value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value);
    else next.delete(key);
    setParams(next, { replace: true });
  }

  const records = useMemo(() => allRepositories(profiles), [profiles]);
  const options = useMemo(() => {
    const languages = new Set<string>();
    const domains = new Set<string>();
    for (const { repo } of records) {
      repo.languages.forEach((l) => languages.add(l));
      repo.domains.forEach((d) => domains.add(d));
    }
    return { languages: [...languages].sort(), domains: [...domains].sort() };
  }, [records]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return records
      .filter(({ repo, developer: dev }) => {
        if (developer && dev.username !== developer) return false;
        if (language && !repo.languages.includes(language)) return false;
        if (domain && !repo.domains.includes(domain)) return false;
        if (visibility === "private" && !repo.is_private) return false;
        if (visibility === "public" && repo.is_private) return false;
        if (!q) return true;
        return [repo.full_name, repo.description ?? "", ...repo.topics]
          .join(" ")
          .toLowerCase()
          .includes(q);
      })
      .sort((a, b) => SORTS[sort](a, b) || SORTS.name(a, b));
  }, [records, query, developer, language, domain, visibility, sort]);

  const hasPrivate = records.some((r) => r.repo.is_private);
  const truncated = profiles.filter((p) => p.summary.total_repositories > p.repositories.length);
  const loading = status === "loading" || (profiles.length === 0 && pendingCount > 0);

  return (
    <>
      <PageHeader
        eyebrow="Workspace"
        title="Repositories"
        description="Repositories synced for developers in your workspace, with the domains TRACE classified from their metadata."
      />

      <PartialDataNotice
        pending={profiles.length > 0 ? pendingCount : 0}
        failed={failed.map((f) => ({ username: f.item.username, message: "" }))}
        onRetry={() => void refresh()}
      />

      {status === "error" ? (
        <Panel>
          <ErrorState message={error ?? "Could not load repositories"} onRetry={() => void refresh()} />
        </Panel>
      ) : loading ? (
        <Panel>
          <LoadingState label="Loading repositories" rows={6} />
        </Panel>
      ) : records.length === 0 ? (
        <Panel>
          <EmptyState
            icon="repo"
            title="No repositories synced"
            description="Repositories appear here once a developer in your workspace has been synced from GitHub."
            actions={
              <Link to="/developers" className="btn btn-primary">
                Trace a developer
              </Link>
            }
          />
        </Panel>
      ) : (
        <Panel flush>
          <div className="filter-bar" style={{ padding: "0 var(--space-4) var(--space-3)" }}>
            <SearchInput
              value={query}
              onChange={(v) => {
                setQuery(v);
                setParam("q", v.trim());
              }}
              placeholder="Search name, description, topic"
              label="Search repositories"
            />
            {members.length > 1 && (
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
              label="Language"
              value={language}
              onChange={(v) => setParam("language", v)}
              options={[{ value: "", label: "All languages" }, ...options.languages.map((l) => ({ value: l, label: l }))]}
            />
            <Select
              label="Domain"
              value={domain}
              onChange={(v) => setParam("domain", v)}
              options={[{ value: "", label: "All domains" }, ...options.domains.map((d) => ({ value: d, label: d }))]}
            />
            {hasPrivate && (
              <Select
                label="Visibility"
                value={visibility}
                onChange={(v) => setParam("visibility", v)}
                options={[
                  { value: "", label: "Any visibility" },
                  { value: "public", label: "Public" },
                  { value: "private", label: "Private" },
                ]}
              />
            )}
            <span className="filter-summary" aria-live="polite">
              {filtered.length} of {records.length}
            </span>
          </div>
          {filtered.length === 0 ? (
            <EmptyState compact icon="search" title="No repositories match these filters" />
          ) : (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <SortHeader label="Repository" sortKey="name" current={sort} onSort={(k) => setParam("sort", k)} />
                    <th className="hide-sm">Domains</th>
                    <th className="hide-sm">Language</th>
                    <SortHeader label="Events" sortKey="events" current={sort} onSort={(k) => setParam("sort", k)} numeric />
                    <SortHeader label="Stars" sortKey="stars" current={sort} onSort={(k) => setParam("sort", k)} numeric hideSm />
                    <SortHeader label="Pushed" sortKey="pushed" current={sort} onSort={(k) => setParam("sort", k)} numeric />
                  </tr>
                </thead>
                <tbody>
                  {filtered.map(({ repo, developer: dev }) => (
                    <tr key={`${dev.username}:${repo.full_name}`}>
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
                        {members.length > 1 && (
                          <span className="repo-cell-desc">
                            via <Link to={developerRoute(dev.username, me)}>@{dev.username}</Link>
                          </span>
                        )}
                      </td>
                      <td className="hide-sm">
                        {repo.domains.length > 0 ? (
                          <div className="chip-list">
                            {repo.domains.map((d) => (
                              <span key={d} className="badge">
                                {d}
                              </span>
                            ))}
                          </div>
                        ) : (
                          <span className="subtle">–</span>
                        )}
                      </td>
                      <td className="hide-sm">{repo.language ?? <span className="subtle">–</span>}</td>
                      <td className="num">{formatNumber(repo.event_count)}</td>
                      <td className="num hide-sm">{formatNumber(repo.stargazers_count)}</td>
                      <td className="num">{formatDate(repo.pushed_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {truncated.length > 0 && (
            <div className="panel-foot">
              The profile API returns at most 20 repositories per developer (most starred first).{" "}
              {truncated.map((p) => `@${p.username}: ${p.repositories.length} of ${p.summary.total_repositories}`).join(" · ")}
            </div>
          )}
        </Panel>
      )}
    </>
  );
}

function SortHeader({
  label,
  sortKey,
  current,
  onSort,
  numeric = false,
  hideSm = false,
}: {
  label: string;
  sortKey: SortKey;
  current: SortKey;
  onSort: (key: SortKey) => void;
  numeric?: boolean;
  hideSm?: boolean;
}) {
  const active = current === sortKey;
  return (
    <th
      className={`${numeric ? "num" : ""} ${hideSm ? "hide-sm" : ""}`}
      aria-sort={active ? (sortKey === "name" ? "ascending" : "descending") : "none"}
    >
      <button type="button" className="sort-button" data-active={active} onClick={() => onSort(sortKey)}>
        {label}
        {active && <Icon name="chevronDown" className="icon" />}
      </button>
    </th>
  );
}
