import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { Button, IconButton } from "./Button";
import { ChevronDown, Ellipsis } from "./icons";

export type MenuItemSpec = {
  key: string;
  label: string;
  onSelect: () => void;
  danger?: boolean;
  disabled?: boolean;
  separatorBefore?: boolean;
};

type Props = {
  /** 트리거와 메뉴의 접근 가능한 이름. 예: "Project actions: Research". */
  label: string;
  open: boolean;
  disabled?: boolean;
  /** 기본 "더 보기" 아이콘 버튼 대신 보이는 텍스트 트리거. */
  buttonText?: string;
  items: MenuItemSpec[];
  onToggle: () => void;
  onClose: () => void;
};

/**
 * "더 보기" 메뉴(ui-foundation §4/§6). 트리거는 항상 보인다. 열림 상태는
 * 호출부가 가지므로 한 번에 메뉴 하나만 열린다. 바깥 클릭은
 * data-actions-* 속성으로 감지한다. 메뉴는 트리거 오른쪽 끝에 맞춰 왼쪽으로 펼치고, 그쪽에 자리가 모자라
 * (화면이나 내용을 자르는 바깥 영역의 왼쪽 끝을 넘으면) 왼쪽 끝에 맞춰 오른쪽으로 펼친다.
 */
export function Menu({ label, open, disabled, buttonText, items, onToggle, onClose }: Props) {
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const [side, setSide] = useState<"end" | "start">("end");

  // 열 때마다 기본 방향으로 그려 보고, 잘리면 반대쪽으로 돌린다(그리기 전에 정해 깜빡이지 않는다).
  useLayoutEffect(() => {
    if (!open) { setSide("end"); return; }
    const menu = menuRef.current;
    const anchor = triggerRef.current;
    if (!menu || !anchor) return;
    const bounds = clipBounds(menu);
    const anchorRect = anchor.getBoundingClientRect();
    const width = menu.getBoundingClientRect().width;
    const roomLeft = anchorRect.right - bounds.left;
    const roomRight = bounds.right - anchorRect.left;
    setSide(width > roomLeft && roomRight > roomLeft ? "start" : "end");
  }, [open]);

  useEffect(() => {
    if (open) menuRef.current?.querySelector<HTMLButtonElement>("[role=menuitem]:not(:disabled)")?.focus();
  }, [open]);

  const moveFocus = (step: number) => {
    const entries = Array.from(menuRef.current?.querySelectorAll<HTMLButtonElement>("[role=menuitem]:not(:disabled)") ?? []);
    if (entries.length === 0) return;
    const index = entries.indexOf(document.activeElement as HTMLButtonElement);
    entries[(index + step + entries.length) % entries.length].focus();
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "ArrowDown") { event.preventDefault(); moveFocus(1); }
    if (event.key === "ArrowUp") { event.preventDefault(); moveFocus(-1); }
    if (event.key === "Escape" || event.key === "Tab") {
      if (event.key === "Escape") event.preventDefault();
      onClose();
      triggerRef.current?.focus();
    }
  };

  return (
    <div className="ui-menu-anchor">
      {buttonText ? (
        <Button ref={triggerRef} variant="secondary" data-actions-trigger aria-haspopup="menu" aria-expanded={open} disabled={disabled} onClick={onToggle}>
          {buttonText}
          <ChevronDown size={16} aria-hidden="true" />
        </Button>
      ) : (
        <IconButton
          ref={triggerRef}
          icon={Ellipsis}
          label={label}
          data-actions-trigger
          aria-haspopup="menu"
          aria-expanded={open}
          disabled={disabled}
          onClick={onToggle}
        />
      )}
      {open && (
        <div ref={menuRef} className={`ui-menu${side === "start" ? " start" : ""}`} role="menu" aria-label={label} data-actions-menu onKeyDown={handleKeyDown}>
          {items.map((item) => (
            <MenuEntry key={item.key} item={item} onChosen={() => triggerRef.current?.focus()} />
          ))}
        </div>
      )}
    </div>
  );
}

/** 메뉴를 자를 수 있는 가장 가까운 바깥 영역(overflow가 visible이 아닌 조상)과 화면이 겹치는 가로 범위. */
function clipBounds(element: HTMLElement): { left: number; right: number } {
  let left = 0;
  let right = document.documentElement.clientWidth || window.innerWidth;
  for (let node = element.parentElement; node && node !== document.body; node = node.parentElement) {
    if (getComputedStyle(node).overflowX !== "visible") {
      const rect = node.getBoundingClientRect();
      left = Math.max(left, rect.left);
      right = Math.min(right, rect.right);
    }
  }
  return { left, right };
}

function MenuEntry({ item, onChosen }: { item: MenuItemSpec; onChosen: () => void }) {
  return (
    <>
      {item.separatorBefore && <div className="ui-menu-separator" role="separator" />}
      <button
        type="button"
        role="menuitem"
        className={`ui-menu-item${item.danger ? " danger" : ""}`}
        disabled={item.disabled}
        onClick={() => {
          // 먼저 트리거로 포커스를 돌려서, 항목이 연 대화상자가 닫힐 때
          // 그곳으로 포커스를 복원하게 한다(ui-foundation §6).
          onChosen();
          item.onSelect();
        }}
      >
        {item.label}
      </button>
    </>
  );
}
