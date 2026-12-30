import { useContext, useEffect, useId, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode, type RefObject } from "react";
import { LocaleContext, shownError, type ShownError } from "../../lib/errorMessages";
import { Button, IconButton } from "./Button";
import { TextInput } from "./Field";
import { X } from "./icons";

const FOCUSABLE = "button:not(:disabled), input:not(:disabled):not([type=hidden]), select:not(:disabled), textarea:not(:disabled), summary, [href], [tabindex]:not([tabindex='-1'])";

/**
 * 요소가 실제로 포커스를 받을 수 있으면 true: 숨겨지지 않았고 닫힌 <details>의
 * 접힌 내용 안에 있지 않다(그 <summary>는 계속 닿을 수 있다).
 */
function isReachable(element: HTMLElement): boolean {
  for (let node: HTMLElement | null = element; node; node = node.parentElement) {
    if (node.hidden || node.getAttribute("aria-hidden") === "true") return false;
    const parent = node.parentElement;
    if (parent instanceof HTMLDetailsElement && !parent.open && node.tagName !== "SUMMARY") return false;
  }
  return true;
}

function reachable(root: HTMLElement | null, selector: string): HTMLElement[] {
  return Array.from(root?.querySelectorAll<HTMLElement>(selector) ?? []).filter(isReachable);
}

/** 요소가 지금 꺼져 있는지(단추·입력·선택의 disabled). */
function isOff(element: Element): boolean {
  return "disabled" in element && (element as HTMLButtonElement).disabled === true;
}

/**
 * 작업이 끝난 뒤 화면이 포커스를 옮겨도 되는지: 포커스가 갈 곳을 잃었다(body, 문서 밖, 꺼진 요소, 또는 창이 잠시 맡고 있음).
 * 그 사이 사용자가 다른 곳으로 옮겼으면 false다(ui-foundation §6).
 */
export function focusIsLost(): boolean {
  const active = document.activeElement;
  return !active || active === document.body || !document.contains(active) || isOff(active) || active.getAttribute("role") === "dialog";
}

/** ``root`` 안의 첫 조작 요소: data-autofocus가 표시된 요소, 첫 입력(필드·선택), 첫 단추 순. */
function firstControl(root: Element | null): HTMLElement | undefined {
  const scope = root instanceof HTMLElement ? root : null;
  return reachable(scope, "[data-autofocus]:not(:disabled)")[0]
    ?? reachable(scope, "input:not([type=hidden]):not(:disabled), select:not(:disabled), textarea:not(:disabled)")[0]
    ?? reachable(scope, "button:not(:disabled)")[0];
}

/** 창이 열릴 때 포커스를 줄 요소: 본문의 첫 조작 요소. 본문에 조작할 것이 없는 보기 전용 창도 포커스가 창 안에 있어야
 * Escape·Tab이 동작한다(닫기 버튼으로). */
function firstTarget(node: HTMLElement | null): HTMLElement | undefined {
  return reachable(node, "[data-autofocus]:not(:disabled)")[0]
    ?? firstControl(node?.querySelector(".ui-dialog-body") ?? null)
    ?? reachable(node, FOCUSABLE)[0];
}

/**
 * 단계가 바뀌어 새로 나타난 내용(연결 창의 다음 단계 등)에 포커스를 준다: ``shown``이 참이 될 때 포커스가 갈 곳을 잃었으면
 * (``focusIsLost``: 누른 단추가 사라져 창이 잠시 맡고 있음 등) 그 안의 첫 조작 요소로. 사용자가 이미 다른 곳으로 옮겼으면 그대로 둔다.
 * 창은 사라진 요소 대신 어디로 갈지 정하지 않는다: 그 자리는 내용을 그리는 화면이 이 훅이나 자기 효과로 정한다.
 */
export function useFocusOnShow(ref: RefObject<HTMLElement | null>, shown = true) {
  useEffect(() => {
    if (shown && focusIsLost()) firstControl(ref.current)?.focus();
  }, [ref, shown]);
}

type DialogProps = {
  title: string;
  description?: ReactNode;
  /** header 닫기 버튼의 라벨(예: copy.close). */
  closeLabel: string;
  busy?: boolean;
  size?: "sm" | "md" | "lg" | "xl";
  /** 창 높이를 다 쓰고 본문은 스크롤하지 않는다: 내용이 고정할 부분(탭·도구·저장 줄)과 스크롤할 부분을 정한다(스크롤 영역 하나, ui-foundation §3). */
  fill?: boolean;
  closeOnBackdrop?: boolean;
  onClose: () => void;
  onKeyDown?: (event: KeyboardEvent<HTMLElement>) => void;
  children: ReactNode;
};

/**
 * 모달 대화상자(ui-foundation §6): 열릴 때 data-autofocus가 표시된 요소(또는 첫 필드, 본문에 조작할 것이 없으면 닫기 버튼)에
 * 포커스를 주고, Tab을 안에 가두며, Escape로 닫히고, unmount될 때 이전에
 * 포커스가 있던 요소로 포커스를 돌려준다.
 * 작업 중에 누른 단추가 꺼지거나(busy) 단계가 바뀌어 포커스가 있던 요소가 사라지면 브라우저는 포커스를 창 밖(body)으로 보낸다.
 * 그러면 Tab이 창 밖으로 나가고 Escape가 닿지 않으므로, 포커스를 창 자체에 둔다. 그 단추가 다시 켜지면 돌려준다.
 * 사라졌으면 창은 다음 자리를 정하지 않는다: 그 화면이 자기 효과나 ``useFocusOnShow``로 정한다(``focusIsLost``가 참이다).
 * 창 안에 다른 창(확인 창)이 열려 있으면 가장 안쪽 창만 포커스를 맡는다.
 */
export function Dialog({ title, description, closeLabel, busy = false, size = "sm", fill = false, closeOnBackdrop = false, onClose, onKeyDown, children }: DialogProps) {
  const titleId = useId();
  const descriptionId = useId();
  const dialogRef = useRef<HTMLElement>(null);

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const node = dialogRef.current;
    firstTarget(node)?.focus();
    // 창 안에서 마지막으로 포커스가 있던 요소와, 포커스를 잃은 요소(꺼진 단추, 사라진 단계의 단추: 창이 포커스를 맡은 동안만 있다).
    let last: HTMLElement | null = null;
    let lost: HTMLElement | null = null;
    let timer: number | undefined;
    const regain = () => {
      if (!node || !lost || document.activeElement !== node) return;
      if (document.contains(lost)) {
        if (!isOff(lost) && isReachable(lost)) {
          lost.focus();
          if (document.activeElement === lost) lost = null;
        }
        return;
      }
      lost = null;
    };
    // 내용이 바뀌거나 포커스가 빠질 때: 포커스가 꺼진 단추에 있거나 창 밖(body)으로 떨어졌으면 창이 맡는다.
    // 포커스가 정해진 곳(다른 필드, 창 밖의 요소)으로 옮겨 갔으면 그대로 둔다.
    const check = () => {
      if (!node || !document.contains(node)) return;
      // 안에 열린 창이 포커스를 맡는다(바깥 창이 가져가면 Escape가 작업 중인 안쪽 창 대신 바깥 창을 닫는다).
      if (node.querySelector("[role=dialog]")) return;
      const active = document.activeElement;
      if (active === node) {
        regain();
        return;
      }
      const switchedOff = active instanceof HTMLElement && node.contains(active) && isOff(active) ? active : null;
      if (!switchedOff && active && active !== document.body) return;
      lost = switchedOff ?? last;
      node.focus();
      regain();
    };
    const onFocusIn = (event: FocusEvent) => {
      if (event.target instanceof HTMLElement && event.target !== node) last = event.target;
    };
    const onFocusOut = (event: FocusEvent) => {
      if (event.relatedTarget) return;
      window.clearTimeout(timer);
      timer = window.setTimeout(check, 0);
    };
    const observer = new MutationObserver(check);
    node?.addEventListener("focusin", onFocusIn);
    node?.addEventListener("focusout", onFocusOut);
    if (node) observer.observe(node, { subtree: true, childList: true, attributes: true, attributeFilter: ["disabled"] });
    return () => {
      node?.removeEventListener("focusin", onFocusIn);
      node?.removeEventListener("focusout", onFocusOut);
      observer.disconnect();
      window.clearTimeout(timer);
      if (previous && document.contains(previous)) previous.focus();
    };
  }, []);

  const handleKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      if (!busy) onClose();
      return;
    }
    if (event.key === "Tab") {
      const focusable = reachable(dialogRef.current, FOCUSABLE);
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const inside = focusable.includes(document.activeElement as HTMLElement);
      if (event.shiftKey && (document.activeElement === first || !inside)) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && (document.activeElement === last || !inside)) { event.preventDefault(); first.focus(); }
    }
    onKeyDown?.(event);
  };

  return (
    <div
      className="ui-dialog-backdrop"
      onMouseDown={(event) => {
        if (closeOnBackdrop && !busy && event.target === event.currentTarget) onClose();
      }}
    >
      <section
        ref={dialogRef}
        className={`ui-dialog size-${size}${fill ? " fill" : ""}`}
        role="dialog"
        tabIndex={-1}
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={description ? descriptionId : undefined}
        onKeyDown={handleKeyDown}
      >
        <header className="ui-dialog-header">
          <div>
            <h2 id={titleId}>{title}</h2>
            {description && <p id={descriptionId} className="ui-dialog-description">{description}</p>}
          </div>
          <IconButton icon={X} label={closeLabel} disabled={busy} onClick={onClose} />
        </header>
        <div className="ui-dialog-body">{children}</div>
      </section>
    </div>
  );
}

export function DialogActions({ children }: { children: ReactNode }) {
  return <div className="ui-dialog-actions">{children}</div>;
}

/** 대화상자 안의 오류. 바깥에서 받은 오류는 화면 언어의 문장으로 바꿔 보인다. */
export function DialogError({ message }: { message: ShownError | null | undefined }) {
  const locale = useContext(LocaleContext);
  return message ? <p className="ui-dialog-error" role="alert">{shownError(message, locale)}</p> : null;
}

type ConfirmDialogProps = {
  title: string;
  /** 동작이 적용되는 항목의 이름. */
  subject: string;
  /** 무엇이 지워지고 무엇이 남는지(ui-foundation §6). */
  children: ReactNode;
  error?: ShownError | null;
  confirmLabel: string;
  cancelLabel: string;
  closeLabel: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
};

/** 파괴적 동작의 확인. Enter는 확인, Escape는 취소. */
export function ConfirmDialog({ title, subject, children, error, confirmLabel, cancelLabel, closeLabel, danger = true, busy = false, onConfirm, onCancel }: ConfirmDialogProps) {
  return (
    <Dialog
      title={title}
      closeLabel={closeLabel}
      busy={busy}
      onClose={onCancel}
      onKeyDown={(event) => {
        // 포커스된 버튼은 기본 Enter 동작을 유지한다(취소는 취소로 남는다).
        if (event.key !== "Enter" || event.nativeEvent.isComposing || event.repeat || busy) return;
        if (event.target instanceof HTMLButtonElement) return;
        event.preventDefault();
        onConfirm();
      }}
    >
      <p className="ui-dialog-subject">{subject}</p>
      <div className="ui-dialog-text">{children}</div>
      <DialogError message={error} />
      <DialogActions>
        <Button variant="secondary" disabled={busy} onClick={onCancel}>{cancelLabel}</Button>
        <Button variant={danger ? "danger" : "primary"} disabled={busy} data-autofocus onClick={onConfirm}>{confirmLabel}</Button>
      </DialogActions>
    </Dialog>
  );
}

type PromptDialogProps = {
  title: string;
  label: string;
  initialValue: string;
  submitLabel: string;
  cancelLabel: string;
  closeLabel: string;
  maxLength?: number;
  busy?: boolean;
  /** 이름 입력 아래에 더 받을 값(예: 고르기)이 있으면 넣는다. */
  children?: ReactNode;
  onSubmit: (value: string) => void;
  onCancel: () => void;
};

/** 이름 하나를 받는 입력 대화상자. window.prompt를 대신한다(ui-foundation §6/§7). */
export function PromptDialog({ title, label, initialValue, submitLabel, cancelLabel, closeLabel, maxLength = 120, busy = false, children, onSubmit, onCancel }: PromptDialogProps) {
  const [value, setValue] = useState(initialValue);
  const inputId = useId();
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (value.trim()) onSubmit(value.trim());
  };
  return (
    <Dialog title={title} closeLabel={closeLabel} busy={busy} onClose={onCancel}>
      <form onSubmit={submit}>
        <div className="ui-field">
          <label className="ui-field-label" htmlFor={inputId}>{label}</label>
          <TextInput id={inputId} data-autofocus maxLength={maxLength} value={value} disabled={busy} onChange={(event) => setValue(event.target.value)} />
        </div>
        {children}
        <DialogActions>
          <Button variant="secondary" disabled={busy} onClick={onCancel}>{cancelLabel}</Button>
          <Button type="submit" variant="primary" disabled={busy || !value.trim()}>{submitLabel}</Button>
        </DialogActions>
      </form>
    </Dialog>
  );
}
