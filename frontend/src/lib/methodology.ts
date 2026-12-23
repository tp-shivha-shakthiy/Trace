/**
 * TRACE Intelligence V1 detection logic, as documented.
 *
 * Source of truth: app/services/domains.py and docs/intelligence_v1.md. The
 * API does not expose the methodology or per-signal weights, so this module
 * restates the documented rules for display only. It never recomputes or
 * adjusts a score; scores and strengths always come from the API.
 *
 * Keep in sync with the backend constants when the model changes (see
 * docs/frontend_redesign.md, "Backend gaps").
 */
import type { DomainStrength } from "../types";

export const METHODOLOGY_VERSION = "Intelligence V1";

export type SignalType = "language" | "topic" | "keyword";

export interface SignalRule {
  type: SignalType;
  label: string;
  source: string;
  weight: string;
  description: string;
}

export const SIGNAL_RULES: Record<SignalType, SignalRule> = {
  language: {
    type: "language",
    label: "Language",
    source: "Repository language breakdown",
    weight: "byte share × 1.0, limited",
    description:
      "The repository's language breakdown maps to this domain. A general-purpose language counts at most as much as the topics and keywords for the same domain, and never demonstrates one by itself.",
  },
  topic: {
    type: "topic",
    label: "Topic",
    source: "Repository GitHub topics",
    weight: "+0.50",
    description:
      "An explicit GitHub topic on the repository matches a curated keyword for this domain.",
  },
  keyword: {
    type: "keyword",
    label: "Keyword",
    source: "Repository name or description",
    weight: "+0.25 name · +0.20 description",
    description:
      "A curated domain keyword appears in the repository name or description. Terms already counted as topics are not counted again.",
  },
};

export const SCORING_RULES: Array<{ key: string; text: string }> = [
  { key: "keyword cap", text: "Topic and keyword contribution is capped at 0.80 per repository per domain." },
  {
    key: "activity",
    text: "Event volume only amplifies existing evidence: +0.20 × min(1, events / 50). Activity alone never creates a domain.",
  },
  {
    key: "own work",
    text: "Only repositories with a recorded push, pull request or commit of the developer's own are scored. A fork needs ≥ 3 changed code files in ≥ 2 commits. Its name and description count only beside a changed language of the same domain. When changed files are known, only languages the developer changed count.",
  },
  { key: "copies", text: "Repositories that share most of the developer's commits count as one." },
  { key: "repo cap", text: "A single repository contributes at most 1.50 to a domain." },
  { key: "score", text: "Developer score = min(1.0, round(Σ repository intensity / 3.0, 2))." },
  {
    key: "minimum",
    text: "A domain needs language evidence, topic evidence, or ≥ 2 distinct keywords with intensity ≥ 0.40.",
  },
];

export const STRENGTH_RULES: Array<{ strength: DomainStrength; text: string }> = [
  { strength: "strong", text: "score ≥ 0.70 across ≥ 2 repositories, or score ≥ 0.85" },
  { strength: "moderate", text: "score ≥ 0.40" },
  { strength: "emerging", text: "score < 0.40 and passes the minimum-evidence rule" },
  { strength: "inferred", text: "suggested by repository metadata only; no recorded work demonstrates it" },
];

export const FINDING_LIMITATIONS: string[] = [
  "Derived only from repository metadata (languages, topics, name, description), event counts and, for your own synced account, which files you changed — never from source code.",
  "Strength describes the depth of observable GitHub evidence, not verified expertise or seniority.",
  "Language contribution depends on byte share, which the API does not return, so per-signal weights cannot be shown exactly.",
  "Intelligence is recomputed on every profile read from persisted data; it reflects the most recent sync, not a stored detection.",
  "Repositories that were never synced, or activity outside the sync window, are invisible to TRACE.",
];

export function isSignalType(value: string): value is SignalType {
  return value === "language" || value === "topic" || value === "keyword";
}
