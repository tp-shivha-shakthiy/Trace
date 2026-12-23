import { Link } from "react-router-dom";
import { countByType, evidenceRoute, uniqueEvidence, type Finding } from "../lib/derive";
import { plural } from "../lib/format";
import { isSignalType, SIGNAL_RULES } from "../lib/methodology";
import type { Confidence, DomainSignal, DomainStrength, EvidenceSignal } from "../types";
import { Icon, type IconName } from "./Icon";
import { Avatar, Badge } from "./ui";

const STRENGTH_LEVEL: Record<DomainStrength, number> = { inferred: 0, emerging: 1, moderate: 2, strong: 3 };

export function StrengthBadge({ strength }: { strength: DomainStrength }) {
  const level = STRENGTH_LEVEL[strength] ?? 0;
  return (
    <span
      className="badge strength"
      title={
        strength === "inferred"
          ? "Suggested by repository metadata; none of the developer's own work demonstrates it"
          : `Evidence strength: ${strength}`
      }
    >
      <span className="strength-bars" aria-hidden="true">
        {[1, 2, 3].map((n) => (
          <span key={n} data-on={n <= level} />
        ))}
      </span>
      {strength}
    </span>
  );
}

export function ConfidenceBadge({ confidence }: { confidence: Confidence }) {
  const tone = confidence === "high" ? "good" : confidence === "medium" ? "warn" : undefined;
  return (
    <Badge tone={tone} title="Signal-model confidence computed by the backend">
      {confidence} confidence
    </Badge>
  );
}

/** Evidence score in [0, 1] as reported by the API, shown on a 0–100 meter. */
export function ScoreMeter({ score }: { score: number }) {
  const percent = Math.round(Math.min(1, Math.max(0, score)) * 100);
  return (
    <span className="meter" title={`Evidence score ${score.toFixed(2)} (0–1, computed by TRACE)`}>
      <span className="meter-track" aria-hidden="true">
        <span className="meter-fill" style={{ width: `${percent}%`, display: "block" }} />
      </span>
      <span>
        {score.toFixed(2)}
        <span className="sr-only"> evidence score out of 1</span>
      </span>
    </span>
  );
}

export function signalIcon(type: string): IconName {
  if (type === "language") return "code";
  if (type === "topic") return "tag";
  if (type === "keyword") return "text";
  return "dot";
}

export function SignalChip({ signal }: { signal: EvidenceSignal }) {
  const rule = isSignalType(signal.type) ? SIGNAL_RULES[signal.type] : null;
  return (
    <span className="signal" title={rule ? `${rule.label}: ${rule.source}` : signal.type}>
      <Icon name={signalIcon(signal.type)} />
      <span className="signal-type">{signal.type}</span>
      {signal.value}
    </span>
  );
}

export function InsightCard({
  finding,
  showDeveloper = true,
  maxSignals = 6,
}: {
  finding: Finding;
  showDeveloper?: boolean;
  maxSignals?: number;
}) {
  const { domain, developer } = finding;
  const signals = uniqueEvidence(domain.repositories);
  const byType = countByType(signals);
  const shown = signals.slice(0, maxSignals);
  return (
    <article className="panel insight">
      <div className="insight-head">
        <div style={{ minWidth: 0 }}>
          <h3 className="insight-title">{domain.name} domain activity</h3>
          <p className="insight-sub">
            {plural(domain.repository_count, "repository", "repositories")} ·{" "}
            {plural(finding.signalCount, "evidence signal")}
          </p>
        </div>
        <StrengthBadge strength={domain.strength} />
      </div>
      {showDeveloper && (
        <div className="row" style={{ fontSize: "var(--text-sm)" }}>
          <Avatar src={developer.avatar_url} name={developer.username} size="sm" />
          <span className="truncate">{developer.name || developer.username}</span>
          <span className="mono subtle truncate">@{developer.username}</span>
        </div>
      )}
      {shown.length > 0 && (
        <div className="chip-list" aria-label="Evidence signals">
          {shown.map((signal) => (
            <SignalChip key={`${signal.type}:${signal.value}`} signal={signal} />
          ))}
          {signals.length > shown.length && (
            <span className="signal subtle">+{signals.length - shown.length} more</span>
          )}
        </div>
      )}
      <div className="insight-foot">
        <div className="row row-wrap" style={{ gap: "var(--space-3)" }}>
          {domain.strength === "inferred" ? (
            <span className="subtle">Not demonstrated, not scored</span>
          ) : (
            <ScoreMeter score={domain.score} />
          )}
          <span className="subtle" style={{ fontSize: "var(--text-xs)" }}>
            {Object.entries(byType)
              .map(([type, n]) => `${n} ${type}`)
              .join(" · ")}
          </span>
        </div>
        <Link
          className="btn btn-sm"
          to={evidenceRoute(developer.username, domain.name)}
          aria-label={`Investigate evidence for ${domain.name} (${developer.username})`}
        >
          Evidence <Icon name="arrowRight" />
        </Link>
      </div>
    </article>
  );
}

/** Fallback for profiles without the V1 intelligence block. */
export function SignalSummaryCard({ signal }: { signal: DomainSignal }) {
  return (
    <article className="panel insight">
      <div className="insight-head">
        <div>
          <h3 className="insight-title">{signal.domain}</h3>
          <p className="insight-sub">
            {plural(signal.repository_count, "supporting repository", "supporting repositories")}
          </p>
        </div>
        <ConfidenceBadge confidence={signal.confidence} />
      </div>
      <ul className="limitations">
        {signal.evidence.map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>
      <div className="insight-foot">
        <ScoreMeter score={signal.score} />
      </div>
    </article>
  );
}
