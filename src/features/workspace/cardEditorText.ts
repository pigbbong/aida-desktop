import type { DataSource, MetricFieldRef, ObservedColumn } from "../../types/domain";
import { shownType } from "./ColumnList";
import { documentFieldKind } from "./cardArrays";
import { isDocumentSource } from "./DocumentFields";
import type { Copy } from "./i18n";
import {
  fieldKind, filterValues, needsValues, rankOf, refKey, type CardDraft, type FieldKind, type FilterDraft, type MeasureDraft, type PeriodDraft,
} from "./metricBuilder";
import { ownValue } from "../../lib/ownValue";

/**
 * 카드 편집기 문장의 빈칸 글자와 필드 목록. 빈칸 글자는 조사에 기대지 않도록 "필드: 값 아님", "배송비 합계"처럼 끝맺는다
 * (한국어 문장은 빈칸 뒤 고정된 말 "테이블", "조건으로", "값을", "기준으로 나눠"가 잇는다).
 */
/** 고를 수 있는 필드: `label`은 컬럼 이름(이은 테이블이 있으면 테이블 이름을 붙임)으로 문장·제목·식에 쓰고,
 *  `description`은 메타데이터 설명(없으면 빈 글자)으로 고르기 목록에서 이름 옆에 보인다. */
export type FieldOption = { ref: MetricFieldRef; label: string; description: string; kind: FieldKind };

/** 카드가 읽는 테이블(시작 테이블, 이은 순서)의 필드. 이은 테이블이 있으면 이름 앞에 테이블 이름을 붙인다. */
export function cardFields(draft: CardDraft, tables: readonly DataSource[], observed?: Record<string, Record<string, ObservedColumn>>): FieldOption[] {
  const ids = [draft.sourceId, ...draft.joins.map((join) => join.sourceId)];
  const prefixed = ids.length > 1;
  return ids.flatMap((sourceId) => {
    const table = tables.find((item) => item.id === sourceId);
    if (!table) return [];
    const readings = observed?.[sourceId] ?? {};
    return table.schema.fields.map((field) => {
      const description = table.columnMetadata.find((item) => item.fieldName === field.name)?.description.trim() ?? "";
      return {
        ref: { sourceId, field: field.name },
        label: prefixed ? `${table.displayName} · ${field.name}` : field.name,
        description,
        // 문서형 컬렉션은 BSON 타입 이름과 배열 읽는 법으로 분류한다(sidecar `mongo_card`와 같은 규칙).
        kind: isDocumentSource(table) ? documentFieldKind(table, field.name, draft.arrays)
          : fieldKind(shownType(field.dataType, ownValue(readings, field.name), "")),
      };
    });
  });
}

export function labelOf(fields: readonly FieldOption[], ref: MetricFieldRef | null): string {
  if (!ref) return "";
  return fields.find((field) => refKey(field.ref) === refKey(ref))?.label ?? ref.field;
}

export function periodLabel(period: PeriodDraft, fields: readonly FieldOption[], copy: Copy): string {
  const words = copy.cardEditor;
  const span = period.span === "RANGE"
    ? words.rangeLabel(period.start || "…", period.end || "…")
    : period.span === "RECENT"
      ? words.recentLabel(period.recent.trim() || "…", words.units[period.unit])
      : words.periods[period.span] ?? period.span;
  return `${labelOf(fields, period.field)} · ${span}`;
}

export function filterLabel(filter: FilterDraft, fields: readonly FieldOption[], copy: Copy): string {
  const values = needsValues(filter.operator) === "NONE" ? "" : (filterValues(filter).join(", ") || "…");
  return copy.cardEditor.conditionLabel(labelOf(fields, filter.field), copy.cardEditor.operators[filter.operator], values);
}

export function measureLabel(measure: MeasureDraft, fields: readonly FieldOption[], copy: Copy): string {
  if (measure.kind === "EXPRESSION") return measure.name.trim() || copy.cardEditor.calculation;
  const aggregate = copy.cardEditor.aggregates[measure.kind];
  return measure.kind === "COUNT" || !measure.field ? aggregate : copy.cardEditor.measureLabel(aggregate, labelOf(fields, measure.field));
}

export function rankLabel(draft: CardDraft, fields: readonly FieldOption[], copy: Copy): string {
  const rank = rankOf(draft.rank);
  const amount = draft.rank.text.trim() || "…";
  const measure = rank !== null && rank !== "INVALID" ? draft.measures[draft.rank.by] : undefined;
  const by = draft.measures.length > 1 && measure ? measureLabel(measure, fields, copy) : null;
  return copy.cardEditor.rankLabel(draft.rank.direction, amount, by);
}
