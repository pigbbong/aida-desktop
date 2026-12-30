import { arraysChosen, chosenArrays, type ArrayUse } from "./cardArrays";
import type {
  DataSource, MetricAggregateKind, MetricArrayChoice, MetricChart, MetricDefinition, MetricExpression, MetricFieldRef, MetricFilter, MetricFilterOperator,
  MetricGroup, MetricJoin, MetricMeasure, MetricPeriod, MetricRank, MetricTimeGrain,
} from "../../types/domain";

/**
 * 대시보드 카드 편집기의 입력 규칙(화면 쪽). 필드·조합의 최종 검사와 질의 작성은 sidecar(`scripts/metric_builder.py`)가 하고,
 * 여기서는 고를 수 있는 항목만 좁히고 입력 글자(조건 값, 남길 개수, 계산 값 조각)를 정의로 옮긴다. 필드 타입 분류는 sidecar
 * `_kind_of`와 같은 단어 규칙이다(어긋나도 sidecar가 이유와 함께 거절한다).
 */
export type FieldKind = "NUMBER" | "TIME" | "OTHER";

const NUMERIC_WORDS = ["int", "numeric", "decimal", "double", "float", "real", "number", "money", "hugeint"];
const TIME_WORDS = ["date", "time"];

export function fieldKind(dataType: string): FieldKind {
  const lowered = dataType.toLowerCase();
  if (TIME_WORDS.some((word) => lowered.includes(word)) && !lowered.includes("interval")) return "TIME";
  if (NUMERIC_WORDS.some((word) => lowered.includes(word))) return "NUMBER";
  return "OTHER";
}

/** 카드를 만들 수 있는 테이블: 표 모양, 질의할 수 있는 관계형 데이터, 문서형 컬렉션(MongoDB) 중 필드가 있는 것. */
export function builderSources(sources: readonly DataSource[]): DataSource[] {
  return sources.filter((source) => (source.modality === "TABULAR" || source.modality === "QUERYABLE_RELATIONAL" || source.modality === "DOCUMENT_COLLECTION")
    && source.schema.fields.length > 0);
}

/** 질의마다 요금이 붙는 클라우드 제공자. 이 테이블로 만드는 카드는 고치는 동안 계산하지 않고 넣을 때 한 번 계산한다
 *  (넣기 전에는 sidecar `query_cost`의 예상 비용만 본다). 지금 카드를 만들 수 있는 것은 BigQuery이고, 나머지는 붙일 때 같은 규칙을 쓴다. */
const CLOUD_PROVIDERS: ReadonlySet<DataSource["provider"]> = new Set(["BIGQUERY", "GCS", "S3", "AZURE_BLOB"]);

export function computedOnSubmit(source: DataSource | undefined): boolean {
  return !!source && CLOUD_PROVIDERS.has(source.provider);
}

export const AGGREGATES: MetricAggregateKind[] =["COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX"];
export const GRAINS: MetricTimeGrain[] = ["DAY", "WEEK", "MONTH", "QUARTER", "YEAR"];
/** 날짜 조건의 빠른 고르기(sidecar `_RELATIVE`가 받는 것 중 자주 쓰는 것). 그 밖의 길이는 "최근 N 일·개월·시간"으로 적는다. */
export const QUICK_PERIODS = [
  "today", "yesterday", "this_week", "last_week", "last_7_days", "last_30_days",
  "this_month", "last_month", "last_3_months", "last_12_months", "this_year", "last_year",
] as const;
export const RECENT_UNITS = ["days", "months", "hours"] as const;
export type RecentUnit = (typeof RECENT_UNITS)[number];
/** 차트 종류(고르는 목록의 순서). 기준이 없으면 숫자·표만, 있으면 숫자를 뺀 나머지. */
export const CHARTS: MetricChart[] = [
  "TABLE", "METRIC", "BAR", "LINE", "AREA", "COMBO", "PIE", "SCATTER", "HEATMAP", "TREEMAP", "SUNBURST", "FUNNEL", "PARETO", "WATERFALL", "RADAR", "SANKEY",
];
export const MAX_JOINS = 3;
export const MAX_JOIN_KEYS = 4;
export const MAX_FILTERS = 20;
export const MAX_MEASURES = 8;
export const MAX_GROUPS = 3;
export const MAX_EXPRESSION_TOKENS = 40;
const MAX_RANK_COUNT = 2_147_483_647;
const MAX_RECENT = 9999;

/** 필드 하나를 가리키는 글자(지도 열쇠). */
export const refKey = (ref: MetricFieldRef) => `${ref.sourceId}\u0000${ref.field}`;
export const sameRef = (a: MetricFieldRef | null | undefined, b: MetricFieldRef | null | undefined) =>
  !!a && !!b && a.sourceId === b.sourceId && a.field === b.field;

/** 값 종류에 쓸 수 있는 필드 타입(행 개수는 필드 없음). 계산 값 안의 최솟값·최댓값은 숫자 필드만(날짜는 더하거나 나눌 수 없다). */
export function aggregateAccepts(kind: MetricAggregateKind, field: FieldKind, inCalculation = false): boolean {
  if (kind === "COUNT") return true;
  if (kind === "SUM" || kind === "AVG") return field === "NUMBER";
  if (kind === "MIN" || kind === "MAX") return inCalculation ? field === "NUMBER" : field !== "OTHER";
  return true;
}

/** 조건에 쓸 수 있는 비교(크기 비교는 숫자 필드만). 날짜·시각 필드는 날짜 조건으로 좁히므로 조건 필드에서 뺀다. */
export function operatorsFor(field: FieldKind): MetricFilterOperator[] {
  const sized: MetricFilterOperator[] = field === "NUMBER" ? ["GT", "GTE", "LT", "LTE"] : [];
  return ["EQ", "NE", "IN", "NOT_IN", ...sized, "IS_NULL", "NOT_NULL"];
}

export function needsValues(operator: MetricFilterOperator): "NONE" | "ONE" | "MANY" {
  if (operator === "IS_NULL" || operator === "NOT_NULL") return "NONE";
  return operator === "IN" || operator === "NOT_IN" ? "MANY" : "ONE";
}

/** 기준 수에 맞는 차트. */
export function chartsFor(grouped: boolean): MetricChart[] {
  return grouped ? CHARTS.filter((chart) => chart !== "METRIC") : ["METRIC", "TABLE"];
}

/** 기준을 바꿨을 때의 차트: 고른 차트가 맞으면 그대로, 아니면 첫 기준에 맞는 기본(시간 → 선, 그 밖 → 막대, 없음 → 숫자). */
export function chartAfterGrouping(current: MetricChart, groups: readonly MetricGroup[]): MetricChart {
  if (chartsFor(groups.length > 0).includes(current)) return current;
  if (groups.length === 0) return "METRIC";
  return groups[0].grain ? "LINE" : "BAR";
}

// ---- 편집 중인 입력 ---------------------------------------------------------------------------

/** 조건 한 줄: 값은 사용자가 적은 글자 그대로 둔다(보낼 때 나눈다). */
export type FilterDraft = { field: MetricFieldRef; operator: MetricFilterOperator; text: string };
/** 날짜 조건: 빠른 고르기 토큰, "RECENT"(최근 N 단위), "RANGE"(날짜 지정). */
export type PeriodDraft = { field: MetricFieldRef; span: string; recent: string; unit: RecentUnit; start: string; end: string };
/** 계산 값 조각: 집계, 수, 사칙연산, 괄호. 사용자가 적은 식(`formula.ts`)을 이 조각으로 읽고, AIDA가 조각을 식으로 읽는다. */
export type Token =
  | { type: "aggregate"; aggregate: MetricAggregateKind; field: MetricFieldRef | null }
  | { type: "number"; text: string }
  | { type: "operator"; operator: "ADD" | "SUB" | "MUL" | "DIV" }
  | { type: "open" }
  | { type: "close" };
export type MeasureDraft =
  | { kind: MetricAggregateKind; field: MetricFieldRef | null }
  /** 계산 값: `text`는 사용자가 적은 식(null이면 아직 고치지 않아 저장된 식을 글자로 보임), `tokens`는 그 식을 읽은 조각(읽지 못하면 null). */
  | { kind: "EXPRESSION"; name: string; text: string | null; tokens: Token[] | null };
/** 남길 개수: 전부, 또는 큰 쪽·작은 쪽에서 적은 글자("20"은 개수, "20%"는 비율)만큼. `by`는 크기를 잴 값의 순서(-1은 그 값이 빠져 다시 골라야 함). */
export type RankDraft = { direction: "ALL" | "TOP" | "BOTTOM"; text: string; by: number };

export type CardDraft = {
  sourceId: string;
  joins: MetricJoin[];
  period: PeriodDraft | null;
  filters: FilterDraft[];
  measures: MeasureDraft[];
  groups: MetricGroup[];
  rank: RankDraft;
  chart: MetricChart;
  /** 문서형 컬렉션 카드의 배열 읽는 법(`cardArrays`). 지금 쓰지 않는 배열의 지난 선택이 남아 있을 수 있다(정의에는 쓰는 것만 담는다). */
  arrays: MetricArrayChoice[];
};

export function emptyDraft(sourceId: string): CardDraft {
  return { sourceId, joins: [], period: null, filters: [], measures: [{ kind: "COUNT", field: null }], groups: [],
    rank: { direction: "ALL", text: "20", by: 0 }, chart: "METRIC", arrays: [] };
}

export function periodDraft(field: MetricFieldRef): PeriodDraft {
  return { field, span: "last_30_days", recent: "6", unit: "months", start: "", end: "" };
}

const RECENT = /^last_(\d{1,4})_(days|months|hours)$/;

function periodDraftOf(period: MetricPeriod): PeriodDraft {
  const base = periodDraft(period.field);
  if ("start" in period) return { ...base, span: "RANGE", start: period.start, end: period.end };
  if ((QUICK_PERIODS as readonly string[]).includes(period.relative)) return { ...base, span: period.relative };
  const recent = RECENT.exec(period.relative);
  return recent ? { ...base, span: "RECENT", recent: recent[1], unit: recent[2] as RecentUnit } : { ...base, span: period.relative };
}

const PRECEDENCE = { ADD: 1, SUB: 1, MUL: 2, DIV: 2 } as const;

/** 저장된 식을 조각으로(다시 열 때): 낮은 순위 연산이 높은 순위 안에 있거나 같은 순위의 오른쪽이면 괄호로 감싼다. */
export function tokensOf(expression: MetricExpression, parent = 0, right = false): Token[] {
  if ("aggregate" in expression) return [{ type: "aggregate", aggregate: expression.aggregate, field: expression.field }];
  if ("number" in expression) return [{ type: "number", text: expression.number }];
  const precedence = PRECEDENCE[expression.operator];
  const inner: Token[] = [
    ...tokensOf(expression.left, precedence, false),
    { type: "operator", operator: expression.operator },
    ...tokensOf(expression.right, precedence, true),
  ];
  return precedence < parent || (right && precedence === parent) ? [{ type: "open" }, ...inner, { type: "close" }] : inner;
}

export function draftFromDefinition(definition: MetricDefinition): CardDraft {
  const rank = definition.rank;
  return {
    sourceId: definition.sourceId,
    joins: definition.joins,
    period: definition.period ? periodDraftOf(definition.period) : null,
    filters: definition.filters.map((filter) => ({
      field: filter.field, operator: filter.operator,
      text: filter.values.map(String).join(needsValues(filter.operator) === "MANY" ? ", " : ""),
    })),
    measures: definition.measures.map((measure): MeasureDraft => measure.kind === "EXPRESSION"
      ? { kind: "EXPRESSION", name: measure.name, text: null, tokens: tokensOf(measure.expression) }
      : { kind: measure.kind, field: measure.field }),
    groups: definition.groups,
    rank: rank ? { direction: rank.direction, text: "count" in rank ? String(rank.count) : `${rank.percent}%`, by: rank.by } : { direction: "ALL", text: "20", by: 0 },
    chart: definition.chart,
    arrays: definition.arrays ?? [],
  };
}

// ---- 입력 → 정의 ------------------------------------------------------------------------------

/** 적은 값 글자를 보낼 값으로: 여러 값은 쉼표로 나눈다. 수도 글자로 보낸다(큰 정수의 자리를 잃지 않게, sidecar가 수로 읽는다). */
export function filterValues(draft: FilterDraft): string[] {
  const kind = needsValues(draft.operator);
  if (kind === "NONE") return [];
  const parts = kind === "MANY" ? draft.text.split(",") : [draft.text];
  return parts.map((part) => part.trim()).filter((part) => part.length > 0);
}

const RANK_TEXT = /^\s*(\d+(?:\.\d{1,4})?)\s*(%?)\s*$/;

/** 남길 개수 글자를 읽는다: "20" → 20개, "12.5%" → 12.5%. 전부면 null, 읽지 못하면 "INVALID". */
export function rankOf(draft: RankDraft): MetricRank | null | "INVALID" {
  if (draft.direction === "ALL") return null;
  const match = RANK_TEXT.exec(draft.text);
  if (!match) return "INVALID";
  const number = Number(match[1]);
  if (match[2]) return number > 0 && number <= 100 ? { direction: draft.direction, by: draft.by, percent: number } : "INVALID";
  return Number.isInteger(number) && number >= 1 && number <= MAX_RANK_COUNT ? { direction: draft.direction, by: draft.by, count: number } : "INVALID";
}

/** 계산 값의 수: 정수·소수 부분 각각 38자리까지(sidecar와 같은 상한). */
export const NUMBER_TEXT = /^-?\d{1,38}(?:\.\d{1,38})?$/;

/** 계산 값 조각을 식으로 읽는다(곱셈·나눗셈이 덧셈·뺄셈보다 먼저, 같은 순위는 왼쪽부터). 읽지 못하면 null. */
export function expressionOf(tokens: readonly Token[]): MetricExpression | null {
  let at = 0;
  const peek = () => tokens[at];
  const factor = (): MetricExpression | null => {
    const token = tokens[at++];
    if (!token) return null;
    if (token.type === "aggregate") return { aggregate: token.aggregate, field: token.field };
    if (token.type === "number") return NUMBER_TEXT.test(token.text.trim()) ? { number: token.text.trim() } : null;
    if (token.type === "open") {
      const inner = sum();
      if (!inner || peek()?.type !== "close") return null;
      at += 1;
      return inner;
    }
    return null;
  };
  const chain = (next: () => MetricExpression | null, operators: readonly string[]) => (): MetricExpression | null => {
    let left = next();
    while (left) {
      const token = peek();
      if (token?.type !== "operator" || !operators.includes(token.operator)) break;
      at += 1;
      const right = next();
      if (!right) return null;
      left = { operator: token.operator, left, right };
    }
    return left;
  };
  const product = chain(factor, ["MUL", "DIV"]);
  const sum = chain(product, ["ADD", "SUB"]);
  const expression = sum();
  return expression && at === tokens.length ? expression : null;
}

function hasAggregate(expression: MetricExpression): boolean {
  if ("aggregate" in expression) return true;
  if ("number" in expression) return false;
  return hasAggregate(expression.left) || hasAggregate(expression.right);
}

export type Missing =
  | "JOIN_KEYS" | "PERIOD_DATES" | "PERIOD_LENGTH" | "FILTER_VALUE" | "MEASURE_FIELD"
  | "CALCULATION_NAME" | "CALCULATION" | "CALCULATION_NAMES" | "RANK" | "RANK_BY" | "OTHER_TABLE" | "ARRAY_CHOICE";

/** 값 목록에서 `keep`이 남기는 값만 두고, 크기를 잴 값(`rank.by`)은 같은 값을 계속 가리키게 옮긴다. 그 값이 빠졌으면 -1(다시 고르기). */
export function keptMeasures(draft: CardDraft, keep: (measure: MeasureDraft, at: number) => boolean): Pick<CardDraft, "measures" | "rank"> {
  const kept = draft.measures.flatMap((measure, at) => keep(measure, at) ? [at] : []);
  const measures = kept.map((at) => draft.measures[at]);
  const by = kept.indexOf(draft.rank.by);
  if (measures.length === 0) return { measures: [{ kind: "COUNT", field: null }], rank: { ...draft.rank, by: -1 } };
  return { measures, rank: { ...draft.rank, by } };
}

/** 테이블 하나(`gone`)가 카드에서 빠지거나 다른 테이블로 바뀌었을 때, 그 테이블의 필드를 쓰던 빈칸(날짜 조건·조건·값·계산 값·기준·
 *  뒤 잇기의 앞쪽 키)을 함께 뺀다. 빼기와 바꾸기가 같은 규칙을 써서 남은 정의가 카드에 없는 테이블을 가리키지 않는다. */
export function withoutSource(draft: CardDraft, gone: string): CardDraft {
  const keeps = (ref: { sourceId: string } | null | undefined) => !ref || ref.sourceId !== gone;
  const { measures, rank } = keptMeasures(draft, (measure) => measure.kind === "EXPRESSION"
    ? (measure.tokens ?? []).every((token) => token.type !== "aggregate" || keeps(token.field))
    : keeps(measure.field));
  const groups = draft.groups.filter((group) => keeps(group.field));
  return {
    ...draft,
    joins: draft.joins.map((join) => ({ ...join, on: join.on.filter((key) => keeps(key.left)) })),
    period: draft.period && keeps(draft.period.field) ? draft.period : null,
    filters: draft.filters.filter((filter) => keeps(filter.field)),
    measures,
    rank,
    groups,
    chart: chartAfterGrouping(draft.chart, groups),
  };
}

/** 기준이 있는 카드의 실제 결과 수: 묶음 수(`steps.groups`)에 남길 개수를 sidecar SQL과 같은 규칙으로 건다
 *  (개수 N은 min(N, 묶음 수), 비율 p%는 (순위 - 1) × 100 < 묶음 수 × p 인 순위 수). 차트·표가 지닌 행(상한 5,000)과 다를 수 있다. */
export function resultCount(groups: number, rank: MetricRank | null): number {
  if (!rank) return groups;
  if ("count" in rank) return Math.min(rank.count, groups);
  // p는 소수 넷째 자리까지라 만 배 한 정수로 센다: (순위 - 1) < 묶음 수 × p만 / 1,000,000.
  const scaled = groups * Math.round(rank.percent * 10_000);
  return scaled <= 0 ? 0 : Math.min(groups, Math.floor((scaled - 1) / 1_000_000) + 1);
}

/** 빈칸이 쓰는 모든 필드 참조. */
function draftRefs(draft: CardDraft): (MetricFieldRef | null)[] {
  return [
    ...draft.joins.flatMap((join) => join.on.flatMap((key) => [key.left, key.right])),
    draft.period?.field ?? null,
    ...draft.filters.map((filter) => filter.field),
    ...draft.measures.flatMap((measure) => measure.kind === "EXPRESSION"
      ? (measure.tokens ?? []).flatMap((token) => token.type === "aggregate" ? [token.field] : [])
      : [measure.field]),
    ...draft.groups.map((group) => group.field),
  ];
}

/** 미리 보기할 수 있는 정의, 또는 아직 덜 채운 빈칸. */
export type DraftCheck = { definition: MetricDefinition } | { missing: Missing };

/** `arrays`는 카드가 쓰는 배열과 고른 읽는 법(`cardArrays.arrayUses`, 테이블 카드는 빈 목록). 하나라도 정하지 않았으면 덜 채운 빈칸이다. */
export function definitionOf(draft: CardDraft, arrays: readonly ArrayUse[] = []): DraftCheck {
  // 카드에 없는 테이블의 필드를 쓰는 빈칸은 계산 전에 막고 다시 고르게 한다.
  const tables = new Set([draft.sourceId, ...draft.joins.map((join) => join.sourceId)]);
  if (draftRefs(draft).some((ref) => ref !== null && !tables.has(ref.sourceId))) return { missing: "OTHER_TABLE" };
  if (draft.joins.some((join) => join.on.length === 0 || join.on.some((key) => !key.left.field || !key.right.field))) return { missing: "JOIN_KEYS" };
  let period: MetricPeriod | null = null;
  if (draft.period) {
    const { field, span, start, end, recent, unit } = draft.period;
    if (span === "RANGE") {
      if (!start || !end || start > end) return { missing: "PERIOD_DATES" };
      period = { field, start, end };
    } else if (span === "RECENT") {
      const length = Number(recent.trim());
      if (!/^\d+$/.test(recent.trim()) || length < 1 || length > MAX_RECENT) return { missing: "PERIOD_LENGTH" };
      period = { field, relative: `last_${length}_${unit}` };
    } else {
      period = { field, relative: span };
    }
  }
  const filters: MetricFilter[] = [];
  for (const item of draft.filters) {
    const values = filterValues(item);
    if (needsValues(item.operator) !== "NONE" && values.length === 0) return { missing: "FILTER_VALUE" };
    filters.push({ field: item.field, operator: item.operator, values });
  }
  const measures: MetricMeasure[] = [];
  for (const measure of draft.measures) {
    if (measure.kind === "EXPRESSION") {
      if (!measure.name.trim()) return { missing: "CALCULATION_NAME" };
      const expression = measure.tokens ? expressionOf(measure.tokens) : null;
      if (!expression || !hasAggregate(expression)) return { missing: "CALCULATION" };
      measures.push({ kind: "EXPRESSION", name: measure.name.trim(), expression });
    } else {
      if (measure.kind !== "COUNT" && !measure.field) return { missing: "MEASURE_FIELD" };
      measures.push({ kind: measure.kind, field: measure.field });
    }
  }
  const names = measures.flatMap((measure) => measure.kind === "EXPRESSION" ? [measure.name.toLocaleLowerCase()] : []);
  if (new Set(names).size !== names.length) return { missing: "CALCULATION_NAMES" };
  // 남길 개수는 기준이 있을 때만 보이고 쓰인다. 기준이 없으면 숨은 입력값이 계산을 막지 않는다.
  const rank = draft.groups.length > 0 ? rankOf(draft.rank) : null;
  if (rank === "INVALID") return { missing: "RANK" };
  if (rank && (rank.by < 0 || rank.by >= measures.length)) return { missing: "RANK_BY" };
  if (!arraysChosen(arrays)) return { missing: "ARRAY_CHOICE" };
  // 배열을 쓰지 않는 카드(테이블 카드 포함)는 `arrays` 없이 예전 정의 모양 그대로다.
  const chosen = chosenArrays(arrays);
  return { definition: { sourceId: draft.sourceId, joins: draft.joins, period, filters, measures, groups: draft.groups, rank, chart: draft.chart,
    ...(chosen.length > 0 ? { arrays: chosen } : {}) } };
}
