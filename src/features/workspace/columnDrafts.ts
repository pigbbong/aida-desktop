import type { ColumnMetadata, ColumnMetadataInput, ColumnValueMeaning, SemanticType, StoredAsChoice } from "../../types/domain";
import { joinTimeZone, splitTimeZone, type TimeZoneChoice } from "./timeZones";

/**
 * 메타데이터 화면에서 컬럼 하나를 고치는 중인 값(저장 전). 화면 전체가 저장 버튼 하나라 컬럼마다 따로 두고,
 * 저장할 때 바뀐 컬럼만 보낸다(`changedColumns`). AI 초안은 고쳐서 저장하면 사용자 것이 된다(따로 확인하는 단계는 없음, 2026-12-01 사용자 결정).
 */
export type ColumnDraft = {
  semanticType: SemanticType | null;
  unit: string;
  description: string;
  /** `typed`: "값 추가"로 직접 적는 줄. 값이 저장값과 같아져도 쓰는 중에 저장값 줄로 옮겨 가지 않는다. 보낼 때 뺀다. */
  valueMeanings: Array<ColumnValueMeaning & { typed?: boolean }>;
  rule: string;
  storedAs: StoredAsChoice;
  zone: { choice: TimeZoneChoice; offset: string };
};

export function draftFrom(metadata: ColumnMetadata | undefined): ColumnDraft {
  return {
    semanticType: metadata?.semanticType ?? null,
    unit: metadata?.unit ?? "",
    description: metadata?.description ?? "",
    valueMeanings: metadata?.valueMeanings ?? [],
    rule: metadata?.rule ?? "",
    storedAs: metadata?.storedAs ?? "",
    zone: splitTimeZone(metadata?.timeZone),
  };
}

/** 저장된 것과 비교할 내용(앞뒤 공백은 desktop이 지우므로, 값의 의미의 순서는 뜻이 없으므로 같은 것으로 본다). */
function comparable(draft: ColumnDraft): string {
  return JSON.stringify({
    semanticType: draft.semanticType, unit: draft.unit.trim(), description: draft.description.trim(), rule: draft.rule.trim(), storedAs: draft.storedAs,
    valueMeanings: draft.valueMeanings.map((entry) => JSON.stringify([entry.value.trim(), entry.meaning.trim()])).sort(),
    zone: joinTimeZone(draft.zone.choice, draft.zone.offset),
  });
}

export function draftChanged(draft: ColumnDraft, saved: ColumnMetadata | undefined): boolean {
  return comparable(draft) !== comparable(draftFrom(saved));
}

export type DraftProblem = "valueMeaningIncomplete" | "timeZoneInvalid";

/**
 * 보낼 입력. 시간대는 시간대를 고를 수 있는 컬럼(`zoneEditable`)만 고른 것을 쓰고, 다른 컬럼은 저장된 것을 그대로 보낸다.
 * 값의 의미는 둘 다 빈 줄을 버리고, 한쪽만 찬 줄이 있으면 문제를 돌려준다.
 */
export function draftInput(fieldName: string, draft: ColumnDraft, saved: ColumnMetadata | undefined, zoneEditable: boolean): ColumnMetadataInput | DraftProblem {
  const filled = draft.valueMeanings.filter((entry) => entry.value.trim() || entry.meaning.trim());
  if (filled.some((entry) => !entry.value.trim() || !entry.meaning.trim())) return "valueMeaningIncomplete";
  const timeZone = zoneEditable ? joinTimeZone(draft.zone.choice, draft.zone.offset) : saved?.timeZone ?? "";
  if (timeZone === null) return "timeZoneInvalid";
  return {
    fieldName, semanticType: draft.semanticType, unit: draft.unit, description: draft.description,
    valueMeanings: filled.map(({ value, meaning }) => ({ value, meaning })), rule: draft.rule,
    ...(draft.storedAs ? { storedAs: draft.storedAs } : {}), ...(timeZone ? { timeZone } : {}),
  };
}

/** 저장값이 이보다 많은 컬럼(이름, 번호 등)은 값마다 줄을 두지 않고 몇 개만 보기로 적는다. */
const MAX_CODE_ROWS = 20;
const MANY_VALUES_SHOWN = 8;

/** 저장값 줄의 뜻이 들어 있는 자리. 직접 적는 줄은 아니다. */
function codeEntry(draft: ColumnDraft, code: string): number {
  return draft.valueMeanings.findIndex((entry) => !entry.typed && entry.value.trim() === code);
}

export function meaningOfCode(draft: ColumnDraft, code: string): string {
  return draft.valueMeanings[codeEntry(draft, code)]?.meaning ?? "";
}

/** 저장값 하나의 뜻을 적는다. 비우면 그 값의 뜻이 없어진다(값만 남은 반쪽 줄을 만들지 않는다). */
export function withCodeMeaning(draft: ColumnDraft, code: string, meaning: string): ColumnDraft {
  const at = codeEntry(draft, code);
  if (at < 0) return meaning ? { ...draft, valueMeanings: [...draft.valueMeanings, { value: code, meaning }] } : draft;
  return {
    ...draft,
    valueMeanings: meaning ? draft.valueMeanings.map((entry, index) => index === at ? { ...entry, meaning } : entry) : draft.valueMeanings.filter((_, index) => index !== at),
  };
}

/**
 * "저장된 값과 뜻"의 줄. 뜻은 앞뒤 공백을 뗀 값으로 저장된다(desktop `update_column_metadata`). 그래서 공백만 다른 저장값("A"와 " A", 길이가
 * 고정된 문자 컬럼)은 따로 적을 수 없고, 저장되는 값 그대로 한 줄로 보인다.
 * 저장값(순서 고정)과, 저장값 줄에 들지 않는 뜻의 자리. 저장값이 많으면 줄 대신 몇 개만 `manyValues`로. */
export function meaningRows(draft: ColumnDraft, observed: readonly string[]): { codes: string[]; others: number[]; manyValues: string[] } {
  const values = [...new Set(observed.map((value) => value.trim()).filter(Boolean))];
  const codes = values.length <= MAX_CODE_ROWS ? values : [];
  const taken = new Set(codes.map((code) => codeEntry(draft, code)));
  return {
    codes,
    others: draft.valueMeanings.flatMap((_, index) => taken.has(index) ? [] : [index]),
    manyValues: codes.length > 0 ? [] : values.slice(0, MANY_VALUES_SHOWN),
  };
}
