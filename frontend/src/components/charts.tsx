import type { ReactNode } from "react";
import { formatMonth, formatNumber } from "../lib/format";
import type { EventMonth } from "../types";

/**
 * Single-series monthly event columns. One hue (no legend needed); every
 * column is focusable and exposes its exact value on hover/focus, and the
 * underlying numbers are available to screen readers as a table.
 */
export function MonthlyColumns({
  months,
  caption,
}: {
  months: EventMonth[];
  caption: string;
}) {
  const max = Math.max(1, ...months.map((m) => m.events));
  const showYear = new Set(months.map((m) => m.month.slice(0, 4))).size > 1;
  return (
    <figure style={{ margin: 0 }}>
      <div className="chart-columns" aria-hidden="true">
        {months.map((m) => (
          <div key={m.month} className="chart-col">
            <span className="chart-tip">
              <span className="mono">{formatMonth(m.month, true)}</span> ·{" "}
              {formatNumber(m.events)} events
            </span>
            <div
              className="chart-bar"
              data-zero={m.events === 0}
              style={{ height: `${(m.events / max) * 100}%` }}
            />
          </div>
        ))}
      </div>
      <div className="chart-axis" aria-hidden="true">
        {months.map((m, i) => (
          <span key={m.month}>
            {months.length > 12 && i % 2 === 1 ? "" : formatMonth(m.month, showYear && (i === 0 || m.month.endsWith("-01")))}
          </span>
        ))}
      </div>
      <table className="sr-only">
        <caption>{caption}</caption>
        <thead>
          <tr>
            <th>Month</th>
            <th>Events</th>
          </tr>
        </thead>
        <tbody>
          {months.map((m) => (
            <tr key={m.month}>
              <td>{m.month}</td>
              <td>{m.events}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </figure>
  );
}

/** Horizontal magnitude bars with direct value labels (single hue). */
export function BarList({
  items,
  max,
  emptyLabel = "None recorded",
  renderLabel,
}: {
  items: Array<[string, number]>;
  max?: number;
  emptyLabel?: string;
  renderLabel?: (key: string) => ReactNode;
}) {
  if (items.length === 0) return <p className="muted" style={{ fontSize: "var(--text-sm)" }}>{emptyLabel}</p>;
  const top = max ?? Math.max(1, ...items.map(([, v]) => v));
  return (
    <ul className="bar-list">
      {items.map(([key, value]) => (
        <li key={key} className="bar-item">
          <span className="bar-item-label">{renderLabel ? renderLabel(key) : key}</span>
          <span className="bar-item-value">{formatNumber(value)}</span>
          <span className="bar-track" aria-hidden="true">
            <span className="bar-fill" style={{ width: `${(value / top) * 100}%`, display: "block" }} />
          </span>
        </li>
      ))}
    </ul>
  );
}
