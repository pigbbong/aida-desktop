import type { CSSProperties } from "react";
import { Button, InlineNotice, Menu } from "../../components/ui";
import type { UnreadableRecord } from "../../types/domain";
import type { Copy } from "./i18n";

/** 저장된 내용이 손상돼 불러오지 못한 답: 질문은 그대로 보이고, 다시 질문할 수 있다. */
export function UnreadableAnswer({ record, copy, canAsk, onAskAgain }: {
  record: UnreadableRecord;
  copy: Copy;
  canAsk: boolean;
  onAskAgain: (question: string) => void;
}) {
  return (
    <article className="analysis-turn">
      {record.name && <div className="analysis-request" aria-label={copy.yourRequest}>{record.name}</div>}
      <InlineNotice tone="warning" role="status" title={copy.unreadable.answerTitle} detail={copy.unreadable.answerDetail}
        actions={record.name ? <Button variant="secondary" disabled={!canAsk} onClick={() => onAskAgain(record.name)}>{copy.unreadable.askAgain}</Button> : undefined} />
    </article>
  );
}

/** 저장된 내용이 손상돼 불러오지 못한 카드: 판의 자리와 이름을 지키고, 빼기만 할 수 있다. */
export function UnreadableCard({ record, copy, busy, style, menuOpen, onToggleMenu, onCloseMenu, onRemove }: {
  record: UnreadableRecord;
  copy: Copy;
  busy: boolean;
  style: CSSProperties;
  menuOpen: boolean;
  onToggleMenu: () => void;
  onCloseMenu: () => void;
  onRemove: () => void;
}) {
  const title = record.name || copy.unreadable.card;
  return (
    <article className="dashboard-card" style={style} aria-labelledby={`tile-${record.id}`}>
      <div className="dashboard-card-header">
        <h3 id={`tile-${record.id}`} title={title}>{title}</h3>
        <Menu label={copy.cardActions(title)} open={menuOpen} disabled={busy} onToggle={onToggleMenu} onClose={onCloseMenu}
          items={[{ key: "remove", label: copy.removeCard, danger: true, onSelect: () => { onCloseMenu(); onRemove(); } }]} />
      </div>
      <InlineNotice tone="warning" role="status" title={copy.unreadable.cardTitle} detail={copy.unreadable.cardDetail} />
    </article>
  );
}
