import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { Checkbox, TextInput } from "../../components/ui";
import type { DataSource, ObservedColumn } from "../../types/domain";
import { ownValue } from "../../lib/ownValue";
import type { ColumnDraft } from "./columnDrafts";
import type { ColumnMetadataCopy } from "./i18n";

/** 컬럼에 보여 주는 타입: 선언된 것, 없으면 관찰한 것, 없으면 "아직 모름". */
export function shownType(declared: string, observed: ObservedColumn | undefined, unknown: string): string {
  if (declared && declared.toUpperCase() !== "UNKNOWN") return declared;
  return observed?.type ?? unknown;
}

/** 컬럼 이름 옆의 타입 한 줄: 타입과, 날짜·숫자로 바꿔 읽으면 그 형식(사용자가 고른 것이 관찰한 것보다 먼저). */
export function typeLine(source: DataSource, fieldName: string, observed: ObservedColumn | undefined, text: ColumnMetadataCopy): string {
  const chosen = source.columnMetadata.find((item) => item.fieldName === fieldName)?.storedAs;
  const format = chosen === "AS_IS" ? "" : chosen || observed?.storedAs;
  const declared = source.schema.fields.find((field) => field.name === fieldName)?.dataType ?? "";
  return [shownType(declared, observed, text.typeNotKnown), format ? text.storedAsLabel(format) : ""].filter(Boolean).join(" · ");
}

type Props = {
  source: DataSource;
  /** 연결 시 관찰한 컬럼이 읽히는 방식(첫 관찰 전에는 없음). */
  readings?: Record<string, ObservedColumn>;
  /** 고치는 중인 컬럼(저장 전). 없는 컬럼은 저장된 그대로다. */
  drafts: Record<string, ColumnDraft>;
  selected: string | null;
  /** 형식에 맞는 항목 이름("컬럼"/"필드"). */
  itemNoun: string;
  text: ColumnMetadataCopy;
  onSelect: (fieldName: string) => void;
};

/**
 * 메타데이터 화면의 왼쪽: 컬럼마다 이름·타입과 설명 전체(없으면 "설명 없음"). 고른 컬럼은 오른쪽에서 고친다.
 * 위에는 찾기(이름·설명)와 "설명 없는 것만". 이 필터는 저장된 설명으로 정하므로 쓰는 중인 컬럼이 목록에서 사라지지 않고, 고른 컬럼은 늘 보인다.
 * 위아래 방향키·Home·End로 옮겨 다닌다(목록에서 Tab이 서는 곳은 하나).
 */
export function ColumnList({ source, readings = {}, drafts, selected, itemNoun, text, onSelect }: Props) {
  const [onlyUndescribed, setOnlyUndescribed] = useState(false);
  const [query, setQuery] = useState("");
  const list = useRef<HTMLUListElement>(null);
  const savedDescription = (fieldName: string) => source.columnMetadata.find((item) => item.fieldName === fieldName)?.description.trim() ?? "";
  const description = (fieldName: string) => ownValue(drafts, fieldName)?.description.trim() ?? savedDescription(fieldName);

  const needle = query.trim().toLowerCase();
  const shown = source.schema.fields.filter((field) => {
    if (needle && !field.name.toLowerCase().includes(needle) && !description(field.name).toLowerCase().includes(needle)) return false;
    return !onlyUndescribed || !savedDescription(field.name) || field.name === selected;
  });
  const focusable = shown.some((field) => field.name === selected) ? selected : shown[0]?.name;

  // 사이드바에서 컬럼을 눌러 열었거나 저장하다 고칠 컬럼으로 옮겨 갔을 때 그 줄이 보이게 한다.
  useEffect(() => {
    list.current?.querySelector("[aria-current]")?.scrollIntoView?.({ block: "nearest" });
  }, [selected]);

  const moveByKey = (event: KeyboardEvent<HTMLUListElement>) => {
    const current = shown.findIndex((field) => field.name === focusable);
    const targets: Record<string, number> = { ArrowDown: current + 1, ArrowUp: current - 1, Home: 0, End: shown.length - 1 };
    const next = shown[targets[event.key] ?? -1];
    if (!next) return;
    event.preventDefault();
    onSelect(next.name);
    list.current?.querySelectorAll<HTMLButtonElement>("button")[shown.indexOf(next)]?.focus();
  };

  return (
    <section className="column-list" aria-label={text.columnTable}>
      <TextInput type="search" aria-label={text.searchItems(itemNoun)} placeholder={text.searchItems(itemNoun)} value={query} onChange={(event) => setQuery(event.target.value)} />
      <Checkbox label={text.onlyUndescribed} checked={onlyUndescribed} onChange={setOnlyUndescribed} />
      <ul ref={list} className="column-list-items" onKeyDown={moveByKey}>
        {shown.map((field) => {
          const current = field.name === selected;
          return (
            <li key={field.name}>
              <button type="button" className={`column-list-item${current ? " selected" : ""}`} aria-current={current || undefined}
                tabIndex={field.name === focusable ? 0 : -1} onClick={() => onSelect(field.name)}>
                <span className="column-list-head">
                  <span className="column-list-name">{field.name}</span>{" "}
                  <span className="column-list-type">{typeLine(source, field.name, ownValue(readings, field.name), text)}</span>
                </span>
                <span className="column-list-description">{description(field.name) || text.statusEmpty}</span>
              </button>
            </li>
          );
        })}
      </ul>
      {shown.length < source.schema.fields.length && <p className="ui-table-range" role="status">{text.itemsShown(shown.length, source.schema.fields.length, itemNoun)}</p>}
    </section>
  );
}
