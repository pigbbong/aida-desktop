import { useState } from "react";
import type { AnalysisCriteria } from "../../types/domain";
import type { Copy } from "./i18n";

/** 기준 한 줄: 이름과 항목들. */
/** `label`이 비면 이름 없이 한 문장으로 두 열을 다 쓴다(기간·정의 줄처럼 그 자체로 말이 되는 줄). `ariaLabel`: 항목 칸을 가리키는 이름(보조 기술·테스트가 이 줄을 찾는다). */
export type CriteriaRow = { key: string; label: string; items: string[]; ariaLabel?: string; /** 접어 두는 항목(펼치면 이어서 보인다). */ folded?: string[] };

/**
 * 질의에서 코드가 읽어낸 조건·집계·묶음·정렬 줄(`planning.criteria`, sidecar query_criteria.py). 모델의 설명이 아니라 실행한 질의의 사실이다.
 * 읽지 못한 조건과 집계는 풀어 쓰지 않고 개수만 보이며, 계산 단계가 여럿이면 전체가 아님을 알린다.
 */
export function criteriaRows(criteria: AnalysisCriteria | undefined, copy: Copy): CriteriaRow[] {
  if (!criteria) return [];
  const rows: CriteriaRow[] = [];
  // 펼친 배열은 건수·합계가 무엇을 세는지 바꾸므로 맨 앞에 둔다(원소 하나가 한 행).
  if ((criteria.unwound ?? []).length > 0) {
    rows.push({ key: "unwound", label: copy.criteriaUnwound, items: (criteria.unwound ?? []).map(copy.criteriaUnwoundText) });
  }
  // "비어 있지 않음"은 계산을 위해 거의 늘 붙는 조건이라 접어 두고, 값을 가르는 조건(같다·크다·포함)만 먼저 보인다.
  const text = (item: AnalysisCriteria["filters"][number]) => copy.criteriaFilterText(item.field, item.operator, item.value);
  const filters = criteria.filters.filter((item) => item.operator !== "NOT_NULL").map(text);
  const folded = criteria.filters.filter((item) => item.operator === "NOT_NULL").map(text);
  if (criteria.otherFilters > 0) filters.push(copy.criteriaOtherFilters(criteria.otherFilters));
  if (filters.length > 0 || folded.length > 0) rows.push({ key: "filter", label: copy.criteriaFilter, items: filters, folded });
  const aggregates = criteria.aggregates.map((item) => copy.criteriaAggregateText(item.function, item.field, item.distinct, item.expression));
  if ((criteria.otherAggregates ?? 0) > 0) aggregates.push(copy.criteriaOtherAggregates(criteria.otherAggregates ?? 0));
  if (aggregates.length > 0) rows.push({ key: "aggregate", label: copy.criteriaAggregate, items: aggregates });
  if (criteria.groupBy.length > 0) rows.push({ key: "group", label: copy.criteriaGroup, items: [copy.criteriaGroupText(criteria.groupBy)] });
  if (criteria.orderBy.length > 0) rows.push({ key: "order", label: copy.criteriaOrder, items: [copy.criteriaOrderText(criteria.orderBy, criteria.limit)] });
  else if (criteria.limit) rows.push({ key: "order", label: copy.criteriaOrder, items: [copy.criteriaLimitText(criteria.limit)] });
  return rows;
}

/** 답 바로 아래 "기준": 이름 · 값 두 열. 계산 단계가 여럿이면 전체가 아니라는 안내를 붙인다. */
export function CriteriaPanel({ rows, partial, copy }: { rows: CriteriaRow[]; partial: boolean; copy: Copy }) {
  if (rows.length === 0) return null;
  return (
    <section className="criteria" aria-label={copy.criteriaTitle}>
      <h4 className="criteria-title">{copy.criteriaTitle}</h4>
      <dl className="criteria-list">
        {rows.map((row) => (
          <div key={row.key} className="criteria-row">
            {row.label && <dt>{row.label}</dt>}
            <dd aria-label={row.ariaLabel} className={row.label ? undefined : "criteria-sentence"}><CriteriaItems row={row} copy={copy} /></dd>
          </div>
        ))}
      </dl>
      {partial && <p className="criteria-note text-secondary">{copy.criteriaSteps}</p>}
    </section>
  );
}

/** 한 줄의 항목들. 접어 둔 항목이 있으면 "N개 보기"로 펼친다. */
function CriteriaItems({ row, copy }: { row: CriteriaRow; copy: Copy }) {
  const [open, setOpen] = useState(false);
  const folded = row.folded ?? [];
  return (
    <>
      {row.items.map((item) => <span key={item} className="criteria-item">{item}</span>)}
      {open && folded.map((item) => <span key={item} className="criteria-item">{item}</span>)}
      {folded.length > 0 && (
        <button type="button" className="criteria-toggle" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
          {open ? copy.criteriaEmptyHide : copy.criteriaEmptyShow(folded.length)}
        </button>
      )}
    </>
  );
}
