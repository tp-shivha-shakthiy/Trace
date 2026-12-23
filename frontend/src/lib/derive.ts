/**
 * Pure derivations over API profiles. No fetching, no invented values:
 * every number returned here is a sum, count or selection of API fields.
 */
import type {
  DeveloperProfile,
  DomainIntelligence,
  DomainSignal,
  EventMonth,
  EvidenceSignal,
  RecentActivity,
  RepositoryEvidence,
  RepositorySummary,
} from "../types";

export const STRENGTH_ORDER = { strong: 3, moderate: 2, emerging: 1, inferred: 0 } as const;

// --- Repositories ---------------------------------------------------------

export interface RepositoryRecord {
  repo: RepositorySummary;
  developer: DeveloperProfile;
}

export function allRepositories(profiles: DeveloperProfile[]): RepositoryRecord[] {
  return profiles.flatMap((developer) =>
    developer.repositories.map((repo) => ({ repo, developer })),
  );
}

export function repositoryRoute(fullName: string): string {
  const [owner, ...rest] = fullName.split("/");
  return `/repositories/${encodeURIComponent(owner)}/${encodeURIComponent(rest.join("/"))}`;
}

// --- Findings ---------------------------------------------------------------

export interface Finding {
  /** Stable id: developer + domain name. */
  id: string;
  developer: DeveloperProfile;
  domain: DomainIntelligence;
  /** The V0 signal-model summary for the same domain, when present. */
  summarySignal: DomainSignal | null;
  signalCount: number;
}

export function findingId(username: string, domain: string): string {
  return `${username}::${domain}`;
}

export function evidenceRoute(
  username: string,
  domain: string,
  repo?: string,
  signal?: EvidenceSignal,
): string {
  const params = new URLSearchParams({ developer: username, finding: domain });
  if (repo) params.set("repo", repo);
  if (signal) params.set("signal", `${signal.type}:${signal.value}`);
  return `/evidence?${params.toString()}`;
}

export function findingsFor(developer: DeveloperProfile): Finding[] {
  const domains = developer.intelligence?.domains ?? [];
  return domains.map((domain) => ({
    id: findingId(developer.username, domain.name),
    developer,
    domain,
    summarySignal:
      developer.summary.domain_signals.find(
        (signal) => signal.domain.toLowerCase() === domain.name.toLowerCase(),
      ) ?? null,
    signalCount: domain.repositories.reduce((n, r) => n + r.evidence.length, 0),
  }));
}

export function allFindings(profiles: DeveloperProfile[]): Finding[] {
  return profiles.flatMap(findingsFor).sort(compareFindings);
}

export function compareFindings(a: Finding, b: Finding): number {
  return (
    STRENGTH_ORDER[b.domain.strength] - STRENGTH_ORDER[a.domain.strength] ||
    b.domain.score - a.domain.score ||
    b.domain.repository_count - a.domain.repository_count ||
    a.domain.name.localeCompare(b.domain.name)
  );
}

/** Findings whose evidence cites the given repository. */
export function findingsCitingRepository(findings: Finding[], fullName: string): Finding[] {
  return findings.filter((finding) =>
    finding.domain.repositories.some((r) => r.full_name === fullName),
  );
}

/**
 * Deduplicate evidence across repositories by ``(type, normalized value)``.
 * The first-seen spelling is kept; signals of different types never merge.
 */
export function uniqueEvidence(repositories: RepositoryEvidence[]): EvidenceSignal[] {
  const seen = new Map<string, EvidenceSignal>();
  for (const repo of repositories) {
    for (const signal of repo.evidence) {
      const key = `${signal.type}\u0000${signal.value.trim().toLowerCase()}`;
      if (!seen.has(key)) seen.set(key, signal);
    }
  }
  return Array.from(seen.values());
}

export function countByType(signals: EvidenceSignal[]): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const signal of signals) counts[signal.type] = (counts[signal.type] ?? 0) + 1;
  return counts;
}

// --- Activity ----------------------------------------------------------------

export interface ActivityRecord {
  event: RecentActivity;
  developer: DeveloperProfile;
}

export function allActivity(profiles: DeveloperProfile[]): ActivityRecord[] {
  return profiles
    .flatMap((developer) => developer.recent_activity.map((event) => ({ event, developer })))
    .sort((a, b) => b.event.occurred_at.localeCompare(a.event.occurred_at));
}

/** Sum monthly totals across profiles, filling gaps between first and last month. */
export function mergeMonths(profiles: DeveloperProfile[]): EventMonth[] {
  const totals = new Map<string, number>();
  for (const profile of profiles) {
    for (const { month, events } of profile.summary.events_per_month) {
      totals.set(month, (totals.get(month) ?? 0) + events);
    }
  }
  return fillMonths(totals);
}

export function fillMonths(totals: Map<string, number>): EventMonth[] {
  const months = Array.from(totals.keys()).sort();
  if (months.length === 0) return [];
  const result: EventMonth[] = [];
  let [year, month] = months[0].split("-").map(Number);
  const last = months[months.length - 1];
  for (let guard = 0; guard < 240; guard += 1) {
    const key = `${year}-${String(month).padStart(2, "0")}`;
    result.push({ month: key, events: totals.get(key) ?? 0 });
    if (key >= last) break;
    month += 1;
    if (month > 12) {
      month = 1;
      year += 1;
    }
  }
  return result;
}

export function sumRecords(records: Array<Record<string, number>>): Record<string, number> {
  const total: Record<string, number> = {};
  for (const record of records) {
    for (const [key, value] of Object.entries(record)) total[key] = (total[key] ?? 0) + value;
  }
  return total;
}

export function sortedEntries(record: Record<string, number>): Array<[string, number]> {
  return Object.entries(record).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

// --- Evidence source location -------------------------------------------------

export interface SourceSegment {
  text: string;
  match: boolean;
}

export interface SourceField {
  key: "languages" | "topics" | "name" | "description";
  label: string;
  /** For list fields, the items; for text fields, highlighted segments. */
  items?: Array<{ value: string; match: boolean }>;
  segments?: SourceSegment[];
  matched: boolean;
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Split `text` into segments, marking whole-word matches of any of `terms`. */
export function highlightTerms(text: string, terms: string[]): SourceSegment[] {
  const usable = terms.map((t) => t.trim()).filter(Boolean);
  if (!text || usable.length === 0) return [{ text, match: false }];
  const pattern = new RegExp(`\\b(?:${usable.map(escapeRegExp).join("|")})\\b`, "gi");
  const segments: SourceSegment[] = [];
  let last = 0;
  for (const found of text.matchAll(pattern)) {
    const start = found.index ?? 0;
    if (start > last) segments.push({ text: text.slice(last, start), match: false });
    segments.push({ text: found[0], match: true });
    last = start + found[0].length;
  }
  if (last < text.length) segments.push({ text: text.slice(last), match: false });
  return segments.length ? segments : [{ text, match: false }];
}

/**
 * Locate where an evidence signal appears in the repository metadata the API
 * returned. This only *points at* the source field; it does not re-derive the
 * signal. Unlocated signals are reported as such by the caller.
 */
export function locateSignals(signals: EvidenceSignal[], repo: RepositorySummary): SourceField[] {
  const valuesOf = (type: string) =>
    new Set(signals.filter((s) => s.type === type).map((s) => s.value.trim().toLowerCase()));
  const languages = valuesOf("language");
  const topics = valuesOf("topic");
  const keywords = signals.filter((s) => s.type === "keyword").map((s) => s.value);
  const name = highlightTerms(repo.name, keywords);
  const description = highlightTerms(repo.description ?? "", keywords);
  const languageItems = repo.languages.map((v) => ({ value: v, match: languages.has(v.toLowerCase()) }));
  const topicItems = repo.topics.map((v) => ({ value: v, match: topics.has(v.toLowerCase()) }));
  return [
    {
      key: "languages",
      label: "Languages",
      items: languageItems,
      matched: languageItems.some((i) => i.match),
    },
    {
      key: "topics",
      label: "Topics",
      items: topicItems,
      matched: topicItems.some((i) => i.match),
    },
    {
      key: "name",
      label: "Repository name",
      segments: name,
      matched: name.some((s) => s.match),
    },
    {
      key: "description",
      label: "Description",
      segments: description,
      matched: description.some((s) => s.match),
    },
  ];
}
