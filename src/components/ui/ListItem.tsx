import type { AriaAttributes, ReactNode } from "react";
import { ChevronDown, ChevronRight, type LucideIcon } from "./icons";

type ListItemProps = {
  label: string;
  /** 전체 텍스트 tooltip. 기본값은 라벨. */
  title?: string;
  icon?: LucideIcon;
  /** 형식 배지 같은 짧은 앞 요소. */
  leading?: ReactNode;
  meta?: ReactNode;
  selected?: boolean;
  disabled?: boolean;
  /** 뒤쪽 컨트롤(보통 Menu). */
  actions?: ReactNode;
  onSelect: () => void;
} & Pick<AriaAttributes, "aria-current" | "aria-pressed" | "aria-expanded" | "aria-controls">;

/** sidebar나 tree의 한 행: 선택 버튼과 선택적 뒤쪽 동작. */
export function ListItem({ label, title, icon: Icon, leading, meta, selected = false, disabled, actions, onSelect, ...aria }: ListItemProps) {
  return (
    <div className={`ui-list-item${selected ? " selected" : ""}`}>
      <button type="button" className="ui-list-item-main" disabled={disabled} title={title ?? label} onClick={onSelect} {...aria}>
        {Icon && <Icon size={16} aria-hidden="true" />}
        {leading}
        <span className="ui-list-item-label">{label}</span>
        {meta && <span className="ui-list-item-meta">{meta}</span>}
      </button>
      {actions}
    </div>
  );
}

/** 자식이 아래에 들여 쓰이는 접을 수 있는 tree 노드. selected·actions는 노드 자체가 고를 수 있는 항목일 때(예: 테이블) 쓴다. */
export function TreeGroup({ id, label, title, leading, icon, meta, selected, actions, expanded, onToggle, children }: {
  id: string;
  label: string;
  title?: string;
  leading?: ReactNode;
  icon?: LucideIcon;
  meta?: ReactNode;
  selected?: boolean;
  actions?: ReactNode;
  expanded: boolean;
  onToggle: () => void;
  children: ReactNode;
}) {
  return (
    <div className="ui-tree-group">
      <ListItem
        label={label}
        title={title}
        icon={expanded ? ChevronDown : ChevronRight}
        leading={<>{icon && iconElement(icon)}{leading}</>}
        meta={meta}
        selected={selected}
        actions={actions}
        aria-expanded={expanded}
        aria-controls={id}
        onSelect={onToggle}
      />
      {expanded && <div id={id} className="ui-tree-children">{children}</div>}
    </div>
  );
}

function iconElement(Icon: LucideIcon) {
  return <Icon size={16} aria-hidden="true" />;
}
