import type { ReactNode } from "react";
import { ChevronRight } from "./icons";

/** "Details" 같은 접힌 보조 내용(기본 details/summary). */
export function Disclosure({ summary, defaultOpen = false, className, children }: {
  summary: ReactNode;
  defaultOpen?: boolean;
  className?: string;
  children: ReactNode;
}) {
  return (
    <details className={`ui-disclosure${className ? ` ${className}` : ""}`} open={defaultOpen || undefined}>
      <summary><ChevronRight size={16} aria-hidden="true" />{summary}</summary>
      <div className="ui-disclosure-body">{children}</div>
    </details>
  );
}

export type KeyValueEntry = { key: string; label: ReactNode; value: ReactNode; title?: string };

/** 메타데이터와 세부 정보를 위한 라벨/값 목록. "stacked"는 좁은 패널을 위해 각 값을 라벨 아래에 둔다. */
export function KeyValueList({ entries, ariaLabel, layout = "columns" }: { entries: KeyValueEntry[]; ariaLabel?: string; layout?: "columns" | "stacked" }) {
  return (
    <dl className={`ui-key-value${layout === "stacked" ? " stacked" : ""}`} aria-label={ariaLabel}>
      {entries.map((entry) => (
        <div key={entry.key}>
          <dt>{entry.label}</dt>
          <dd title={entry.title}>{entry.value}</dd>
        </div>
      ))}
    </dl>
  );
}
