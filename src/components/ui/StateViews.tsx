import { useEffect, useState, type ReactNode } from "react";
import { IconButton } from "./Button";
import { CircleAlert, CircleCheck, Info, TriangleAlert, X, type LucideIcon } from "./icons";
import type { Tone } from "./Badge";

/** view가 왜 비어 있는지와 다음에 무엇을 할지(ui-foundation §8 Empty). */
export function EmptyState({ icon: Icon, title, description, action, compact = false, headingLevel = 2 }: {
  icon?: LucideIcon;
  title: string;
  description?: ReactNode;
  action?: ReactNode;
  compact?: boolean;
  headingLevel?: 2 | 3;
}) {
  const Heading = headingLevel === 3 ? "h3" : "h2";
  return (
    <div className={`ui-empty-state${compact ? " compact" : ""}`}>
      {Icon && !compact && <Icon className="ui-empty-state-icon" size={20} aria-hidden="true" />}
      <Heading>{title}</Heading>
      {description && <p>{description}</p>}
      {action && <div className="ui-empty-state-action">{action}</div>}
    </div>
  );
}

/**
 * 빠른 로딩이 깜빡이지 않도록 300ms 뒤에만 나타나는 로딩 자리 표시
 * (ui-foundation §8 Loading). 라벨은 항상 읽어 준다.
 */
export function LoadingState({ label, lines = 3, delayMs = 300 }: { label: string; lines?: number; delayMs?: number }) {
  const [visible, setVisible] = useState(delayMs === 0);
  useEffect(() => {
    if (delayMs === 0) return;
    const timer = window.setTimeout(() => setVisible(true), delayMs);
    return () => window.clearTimeout(timer);
  }, [delayMs]);
  return (
    <div className="ui-loading-state" role="status" aria-live="polite">
      <span className={visible ? "ui-loading-label" : "sr-only"}>{label}</span>
      {visible && Array.from({ length: lines }, (_, index) => <span key={index} className="ui-skeleton-line" aria-hidden="true" />)}
    </div>
  );
}

const toneIcons: Record<Exclude<Tone, "neutral" | "accent">, LucideIcon> = {
  info: Info,
  success: CircleCheck,
  warning: TriangleAlert,
  danger: CircleAlert,
};

/**
 * 인라인 상태 메시지. title은 사용자용(i18n) 메시지이고, detail은
 * backend 오류 같은 보조 텍스트를 담는다(ui-foundation §8).
 */
export function InlineNotice({ tone = "info", title, detail, actions, dismissLabel, onDismiss, role }: {
  tone?: Exclude<Tone, "neutral" | "accent">;
  title: ReactNode;
  detail?: ReactNode;
  actions?: ReactNode;
  dismissLabel?: string;
  onDismiss?: () => void;
  role?: "alert" | "status";
}) {
  const Icon = toneIcons[tone];
  return (
    <div className={`ui-notice tone-${tone}`} role={role ?? (tone === "danger" ? "alert" : "status")}>
      <Icon size={16} aria-hidden="true" />
      <div className="ui-notice-content">
        <p className="ui-notice-title">{title}</p>
        {detail && <p className="ui-notice-detail">{detail}</p>}
      </div>
      {(actions || onDismiss) && (
        <div className="ui-notice-actions">
          {actions}
          {onDismiss && dismissLabel && <IconButton icon={X} label={dismissLabel} onClick={onDismiss} />}
        </div>
      )}
    </div>
  );
}
