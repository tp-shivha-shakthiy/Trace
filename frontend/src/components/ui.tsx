import { useId, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { Icon, type IconName } from "./Icon";

export function PageHeader({
  eyebrow,
  title,
  description,
  actions,
  breadcrumbs,
}: {
  eyebrow?: ReactNode;
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  breadcrumbs?: Array<{ label: string; to?: string }>;
}) {
  return (
    <header className="stack" style={{ gap: "var(--space-3)" }}>
      {breadcrumbs && breadcrumbs.length > 0 && (
        <nav aria-label="Breadcrumb" className="breadcrumbs">
          {breadcrumbs.map((crumb, i) => (
            <span key={`${crumb.label}-${i}`} className="row" style={{ gap: 4 }}>
              {i > 0 && <Icon name="chevronRight" className="icon" />}
              {crumb.to ? (
                <Link to={crumb.to}>{crumb.label}</Link>
              ) : (
                <span aria-current="page">{crumb.label}</span>
              )}
            </span>
          ))}
        </nav>
      )}
      <div className="page-header">
        <div style={{ minWidth: 0 }}>
          {eyebrow && <div className="page-eyebrow">{eyebrow}</div>}
          <h1 className="page-title">{title}</h1>
          {description && <p className="page-desc">{description}</p>}
        </div>
        {actions && <div className="page-actions">{actions}</div>}
      </div>
    </header>
  );
}

export function Panel({
  title,
  description,
  actions,
  footer,
  children,
  flush = false,
  className = "",
  as: Tag = "section",
}: {
  title?: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  footer?: ReactNode;
  children?: ReactNode;
  flush?: boolean;
  className?: string;
  as?: "section" | "article" | "div" | "aside";
}) {
  const headingId = useId();
  return (
    <Tag
      className={`panel ${flush ? "panel-flush" : ""} ${className}`}
      aria-labelledby={title ? headingId : undefined}
    >
      {(title || actions) && (
        <div className="panel-head">
          <div style={{ minWidth: 0 }}>
            {title && (
              <h2 id={headingId} className="panel-title">
                {title}
              </h2>
            )}
            {description && <p className="panel-desc">{description}</p>}
          </div>
          {actions && <div className="row">{actions}</div>}
        </div>
      )}
      <div className="panel-body">{children}</div>
      {footer && <div className="panel-foot">{footer}</div>}
    </Tag>
  );
}

export function MetricCard({
  label,
  value,
  source,
  icon,
}: {
  label: string;
  value: ReactNode;
  /** Where the number comes from (API field). Shown so every metric is traceable. */
  source: string;
  icon?: IconName;
}) {
  return (
    <div className="panel metric">
      <span className="metric-label">
        {icon && <Icon name={icon} />}
        {label}
      </span>
      <span className="metric-value">{value}</span>
      <span className="metric-source" title="API data source">
        {source}
      </span>
    </div>
  );
}

export function Badge({
  children,
  tone,
  title,
}: {
  children: ReactNode;
  tone?: "accent" | "good" | "warn" | "danger" | "info";
  title?: string;
}) {
  return (
    <span className={`badge ${tone ? `badge-${tone}` : ""}`} title={title}>
      {children}
    </span>
  );
}

export function Avatar({
  src,
  name,
  size = "md",
}: {
  src: string | null | undefined;
  name: string;
  size?: "sm" | "md" | "lg";
}) {
  const cls = `avatar ${size === "sm" ? "avatar-sm" : size === "lg" ? "avatar-lg" : ""}`;
  if (src) return <img src={src} alt="" className={cls} loading="lazy" />;
  return (
    <span className={cls} aria-hidden="true">
      {name.replace(/[^a-z0-9]/gi, "").slice(0, 1).toUpperCase() || "?"}
    </span>
  );
}

export function EmptyState({
  icon = "inbox",
  title,
  description,
  actions,
  compact = false,
}: {
  icon?: IconName;
  title: string;
  description?: ReactNode;
  actions?: ReactNode;
  compact?: boolean;
}) {
  return (
    <div className={`state ${compact ? "state-compact" : ""}`}>
      <span className="state-icon">
        <Icon name={icon} />
      </span>
      <p className="state-title">{title}</p>
      {description && <p className="state-desc">{description}</p>}
      {actions && <div className="state-actions">{actions}</div>}
    </div>
  );
}

export function ErrorState({
  title = "Something went wrong",
  message,
  onRetry,
}: {
  title?: string;
  message: string;
  onRetry?: () => void;
}) {
  return (
    <div className="state state-error" role="alert">
      <span className="state-icon">
        <Icon name="alert" />
      </span>
      <p className="state-title">{title}</p>
      <p className="state-desc">{message}</p>
      {onRetry && (
        <div className="state-actions">
          <button type="button" className="btn" onClick={onRetry}>
            <Icon name="refresh" /> Try again
          </button>
        </div>
      )}
    </div>
  );
}

export function LoadingState({ label = "Loading", rows = 3 }: { label?: string; rows?: number }) {
  return (
    <div className="stack" role="status" aria-live="polite" style={{ padding: "var(--space-2) 0" }}>
      <span className="sr-only">{label}…</span>
      {Array.from({ length: rows }, (_, i) => (
        <div
          key={i}
          className="skeleton"
          style={{ height: 14, width: `${88 - ((i * 17) % 40)}%` }}
        />
      ))}
    </div>
  );
}

export function Notice({
  tone,
  icon = "info",
  children,
  actions,
}: {
  tone?: "accent" | "warn" | "danger";
  icon?: IconName;
  children: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <div className={`notice ${tone ? `notice-${tone}` : ""}`} role={tone === "danger" ? "alert" : undefined}>
      <Icon name={icon} />
      <div className="notice-body">{children}</div>
      {actions && <div className="notice-actions">{actions}</div>}
    </div>
  );
}

export function SearchInput({
  value,
  onChange,
  placeholder,
  label,
}: {
  value: string;
  onChange: (value: string) => void;
  placeholder: string;
  label: string;
}) {
  return (
    <label className="search">
      <Icon name="search" />
      <span className="sr-only">{label}</span>
      <input
        className="input"
        type="search"
        value={value}
        placeholder={placeholder}
        onChange={(e) => onChange(e.target.value)}
      />
    </label>
  );
}

export function Select({
  label,
  value,
  onChange,
  options,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  options: Array<{ value: string; label: string }>;
}) {
  return (
    <label>
      <span className="sr-only">{label}</span>
      <select className="select" value={value} onChange={(e) => onChange(e.target.value)}>
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
    </label>
  );
}

export function ExternalLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a href={href} target="_blank" rel="noreferrer" className="row" style={{ display: "inline-flex", gap: 4 }}>
      {children}
      <Icon name="external" className="icon" />
      <span className="sr-only">(opens in a new tab)</span>
    </a>
  );
}

/** Shows a loading skeleton while profiles are still arriving. */
export function PartialDataNotice({
  pending,
  failed,
  onRetry,
}: {
  pending: number;
  failed: Array<{ username: string; message: string }>;
  onRetry: () => void;
}) {
  if (pending === 0 && failed.length === 0) return null;
  if (failed.length === 0) {
    return (
      <Notice icon="sync">
        Loading {pending} more {pending === 1 ? "profile" : "profiles"} — figures below update as
        they arrive.
      </Notice>
    );
  }
  return (
    <Notice
      tone="warn"
      icon="alert"
      actions={
        <button type="button" className="btn btn-sm" onClick={onRetry}>
          Retry
        </button>
      }
    >
      <strong>Partial data.</strong>{" "}
      {failed.length === 1 ? "1 profile" : `${failed.length} profiles`} could not be loaded (
      {failed.map((f) => `@${f.username}`).join(", ")}). Figures exclude them.
    </Notice>
  );
}
