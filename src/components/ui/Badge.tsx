import type { ReactNode } from "react";

export type Tone = "neutral" | "accent" | "success" | "warning" | "danger" | "info";

/** 작은 형식/상태 라벨. 상태 색조는 항상 텍스트와 함께 온다(ui-foundation §2.6). */
export function Badge({ tone = "neutral", title, children }: { tone?: Tone; title?: string; children: ReactNode }) {
  return <span className={`ui-badge tone-${tone}`} title={title}>{children}</span>;
}
