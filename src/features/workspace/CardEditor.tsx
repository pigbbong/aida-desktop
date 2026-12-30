import { Fragment, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Button, DataTable, Dialog, DialogActions, DialogError, EmptyState, InlineNotice, LoadingState, Pagination, Plus, SelectInput, Tabs, TextInput } from "../../components/ui";
import { useErrorSentence, type ShownError } from "../../lib/errorMessages";
import { formatBytes, formatCount } from "../../lib/format";
import { lookOptionsOf } from "../../lib/chartLooks";
import type {
  AppLocale, ChartKind, ChartStyleOptions, DashboardTile, DataSource, MetricChart, MetricDefinition, MetricEstimate, MetricPreview, ObservedColumn,
  QueryCostEstimate,
} from "../../types/domain";
import { ChartLookControls } from "./ChartLookControls";
import { arrayUses, withArrayChoice } from "./cardArrays";
import { isDocumentSource } from "./DocumentFields";
import { kindName } from "./chartCatalog";
import { cardFields, filterLabel, labelOf, measureLabel, periodLabel, rankLabel, type FieldOption } from "./cardEditorText";
import { FilterPanel, GroupPanel, JoinPanel, MeasurePanel, PeriodPanel, RankPanel, TablePanel } from "./CardEditorPanels";
import { DashboardCard, tableCells } from "./DashboardCard";
import type { CloudMoment, Copy } from "./i18n";
import {
  builderSources, chartAfterGrouping, chartsFor, CHARTS, computedOnSubmit, definitionOf, draftFromDefinition, emptyDraft, keptMeasures, MAX_FILTERS, MAX_GROUPS, MAX_JOINS,
  MAX_MEASURES, periodDraft, refKey, resultCount, withoutSource, type CardDraft, type DraftCheck,
} from "./metricBuilder";
import { getErrorMessage } from "./workspaceUtils";
import { ownValue } from "../../lib/ownValue";

/** 결과를 다시 부르기 전 기다리는 시간: 고르는 동안 매번 계산하지 않는다. */
const PREVIEW_DELAY_MS = 400;
const TABLE_PAGE_ROWS = 50;

export type CardEditorMode =
  | { kind: "create" }
  | { kind: "add"; dashboardName: string }
  | { kind: "edit"; tile: DashboardTile & { definition: MetricDefinition } };

type Props = {
  mode: CardEditorMode;
  sources: readonly DataSource[];
  /** 연결할 때 관찰한 컬럼 타입(소스별). 파일처럼 타입을 선언하지 않는 소스는 이것으로 숫자·날짜 필드를 안다(sidecar와 같은 규칙). */
  observedColumns?: Record<string, Record<string, ObservedColumn>>;
  locale: AppLocale;
  copy: Copy;
  busy: boolean;
  /** desktop.previewDashboardMetric: 정의로 실제 값을 계산한다(모델 호출 없음). */
  loadPreview: (definition: MetricDefinition) => Promise<MetricPreview>;
  /** desktop.estimateDashboardMetric: 클라우드 테이블의 카드를 넣을 때 드는 예상 비용(실행하지 않음). */
  loadEstimate: (definition: MetricDefinition) => Promise<MetricEstimate>;
  /** 미리 본 정의를 카드로 넣거나 고치고, 고른 모양을 그 카드에 남긴다. 성공하면 부르는 쪽이 창을 닫는다. 실패하면 오류 문장. */
  onSubmit: (definition: MetricDefinition, looks: ChartStyleOptions, newDashboardName?: string) => Promise<ShownError | null>;
  onClose: () => void;
};

type PreviewState =
  | { state: "idle" }
  | { state: "loading"; key: string; last: MetricPreview | null }
  | { state: "ready"; key: string; preview: MetricPreview }
  | { state: "failed"; key: string; message: string };

type EstimateState =
  | { state: "idle" }
  | { state: "loading"; key: string }
  | { state: "ready"; key: string; estimate: QueryCostEstimate | null }
  | { state: "failed"; key: string; message: string };

type Slot =
  | { kind: "table" } | { kind: "join"; index: number } | { kind: "period" } | { kind: "filter"; index: number }
  | { kind: "measure"; index: number } | { kind: "group"; index: number } | { kind: "rank" };

const sameSlot = (a: Slot | null, b: Slot) => !!a && a.kind === b.kind && ("index" in a ? a.index : -1) === ("index" in b ? b.index : -1);

/** 이은 테이블을 빼면 그 테이블의 필드를 쓰던 빈칸도 함께 뺀다(남은 정의가 없는 테이블을 가리키지 않게). */
function withoutJoin(draft: CardDraft, index: number): CardDraft {
  return withoutSource({ ...draft, joins: draft.joins.filter((_, at) => at !== index) }, draft.joins[index].sourceId);
}

/** 이은 테이블을 다른 테이블로 바꾼다: 앞 테이블의 필드를 쓰던 빈칸은 빼기와 같은 규칙으로 빼고, 이 잇기의 뒤쪽 키는 새 테이블에서 다시 고른다. */
function withJoinTable(draft: CardDraft, index: number, sourceId: string): CardDraft {
  const before = draft.joins[index];
  if (before.sourceId === sourceId) return draft;
  const joins = draft.joins.map((join, at) => at === index
    ? { ...join, sourceId, on: join.on.map((key) => ({ ...key, right: { sourceId, field: "" } })) }
    : join);
  return withoutSource({ ...draft, joins }, before.sourceId);
}

/** 넣기 전 예상 비용 한 줄(종류마다 단위가 다르다). 상한을 넘으면 넣을 수 없다는 경고다. */
function estimateLine(estimate: QueryCostEstimate, words: Copy["cardEditor"], locale: AppLocale): { text: string; over: boolean } {
  switch (estimate.kind) {
    case "BYTES_READ": {
      const size = formatBytes(estimate.amount, locale) ?? "";
      const limit = estimate.limit === null ? null : formatBytes(estimate.limit, locale);
      return estimate.exceedsLimit && limit
        ? { text: words.estimateOver(size, limit), over: true }
        : { text: words.estimateRead(size), over: false };
    }
  }
}

function SlotButton({ label, step, open, onClick, describedBy }: { label: string; step?: string | null; open: boolean; onClick: () => void; describedBy?: string }) {
  return (
    <span className="card-editor-slot-wrap">
      <button type="button" className="card-editor-slot" aria-expanded={open} aria-describedby={describedBy} onClick={onClick}>{label}</button>
      {step && <span className="card-editor-step">{step}</span>}
    </span>
  );
}

/**
 * 대시보드 카드 편집기(2026-12-19): 한 문장의 빈칸(테이블·잇기·날짜·조건·값·기준·남길 개수)을 채우면 고를 때마다 실제 값으로 결과를 다시
 * 계산한다(sidecar가 코드로 쓴 읽기 전용 SELECT, 모델 호출 없음). 빈칸 아래 작은 숫자는 그 단계까지 남은 행 수다(원본 행은 보이지 않음).
 * 가운데는 카드와 같은 모양의 결과, 오른쪽 검사판은 차트 종류·모양·표. 넣을 수 있는 것은 지금 정의의 결과가 나온 뒤뿐이다.
 * 넣은 카드는 정의를 저장해 카드 메뉴의 "카드 편집"으로 같은 문장으로 다시 연다.
 * 클라우드 테이블(질의마다 요금)은 고치는 동안 계산하지 않는다: 결과·단계 수·모양·표 없이 차트 종류만 고르고, 넣기 버튼 옆에
 * 예상 조회량(실행 없는 추정)을 보인다. 계산은 넣거나 저장할 때 한 번이다(모양은 넣은 뒤 카드 메뉴의 "차트 설정").
 */
export function CardEditor({ mode, sources, observedColumns, locale, copy, busy, loadPreview, loadEstimate, onSubmit, onClose }: Props) {
  const words = copy.cardEditor;
  const tables = useMemo(() => builderSources(sources), [sources]);
  const [draft, setDraft] = useState<CardDraft>(() => mode.kind === "edit" ? draftFromDefinition(mode.tile.definition) : emptyDraft(tables[0]?.id ?? ""));
  const [slot, setSlot] = useState<Slot | null>(null);
  const [tab, setTab] = useState<"chart" | "look" | "table">("chart");
  const [looks, setLooks] = useState<ChartStyleOptions>(() => mode.kind === "edit" ? lookOptionsOf(mode.tile.chartSpec.kind, mode.tile.chartSpec.options) : {});
  const [page, setPage] = useState(0);
  const [preview, setPreview] = useState<PreviewState>({ state: "idle" });
  const [estimate, setEstimate] = useState<EstimateState>({ state: "idle" });
  const [error, setError] = useState<ShownError | null>(null);
  const [name, setName] = useState("");
  const request = useRef(0);

  const ids = [draft.sourceId, ...draft.joins.map((join) => join.sourceId)];
  // 저장된 정의의 테이블이 프로젝트에서 빠졌으면 그 정의로 계산하지 않고 테이블을 다시 고르게 한다.
  const tablesPresent = ids.every((id) => tables.some((table) => table.id === id));
  const fields = useMemo(() => cardFields(draft, tables, observedColumns), [draft, tables, observedColumns]);
  const timeFields = fields.filter((field) => field.kind === "TIME");
  const conditionFields = fields.filter((field) => field.kind !== "TIME");
  const startTable = tables.find((table) => table.id === draft.sourceId);
  // 문서형 컬렉션 카드가 쓰는 배열과 고른 읽는 법(테이블 카드는 빈 목록). 컬렉션 사이 잇기는 아직 없다.
  const arrays = useMemo(() => arrayUses(draft, startTable), [draft, startTable]);
  const documentCard = !!startTable && isDocumentSource(startTable);
  const check: DraftCheck | { missing: "SOURCE" } = tablesPresent ? definitionOf(draft, arrays) : { missing: "SOURCE" };
  const definition = "definition" in check ? check.definition : null;
  const key = definition ? JSON.stringify(definition) : null;
  // 한 프로젝트는 데이터베이스(클라우드 프로젝트) 하나만 쓰므로 시작 테이블로 정한다.
  const cloud = computedOnSubmit(tables.find((table) => table.id === draft.sourceId));

  // 정의가 바뀌면 잠시 뒤 다시 계산한다(클라우드는 예상 비용만 묻는다). 늦게 온 앞 요청의 답은 버린다.
  useEffect(() => {
    request.current += 1;
    if (!definition || !key) { setPreview({ state: "idle" }); setEstimate({ state: "idle" }); return; }
    const ticket = request.current;
    if (cloud) {
      setEstimate({ state: "loading", key });
      const timer = window.setTimeout(() => {
        loadEstimate(definition)
          .then((loaded) => { if (request.current === ticket) setEstimate({ state: "ready", key, estimate: loaded.estimate }); })
          .catch((failure) => { if (request.current === ticket) setEstimate({ state: "failed", key, message: getErrorMessage(failure) }); });
      }, PREVIEW_DELAY_MS);
      return () => window.clearTimeout(timer);
    }
    // 기다리는 동안 직전에 나온 결과를 흐리게 남긴다(저장은 지금 정의의 결과가 나온 뒤에만).
    setPreview((current) => ({ state: "loading", key, last: current.state === "ready" ? current.preview : current.state === "loading" ? current.last : null }));
    const timer = window.setTimeout(() => {
      loadPreview(definition)
        .then((loaded) => { if (request.current === ticket) { setPreview({ state: "ready", key, preview: loaded }); setPage(0); } })
        .catch((failure) => { if (request.current === ticket) setPreview({ state: "failed", key, message: getErrorMessage(failure) }); });
    }, PREVIEW_DELAY_MS);
    return () => window.clearTimeout(timer);
    // 정의 글자(key)가 같으면 다시 부르지 않는다.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, cloud]);

  const update = (change: Partial<CardDraft>) => { setError(null); setDraft((current) => ({ ...current, ...change })); };
  const toggle = (next: Slot) => setSlot((current) => sameSlot(current, next) ? null : next);
  const ready = preview.state === "ready" && preview.key === key ? preview.preview : null;
  // 결과를 기다리는 동안에도 지난 결과를 흐리게 남겨 둔다(빈칸 아래 숫자와 가운데 결과가 깜빡이지 않게).
  const shown = preview.state === "ready" ? preview.preview : preview.state === "loading" ? preview.last : null;
  const steps = shown?.steps ?? null;
  const chartKind: ChartKind | null = shown?.result.chartSpec?.kind ?? null;
  const rows = shown?.result.chartSpec?.rows ?? shown?.result.rows ?? [];
  // 결과 수는 지닌 행(차트 상한까지)이 아니라 실제 결과 수다. 세지 못했으면 지닌 행 수.
  const total = shown && shown.definition.groups.length > 0 && shown.steps?.groups !== undefined
    ? resultCount(shown.steps.groups, shown.definition.rank)
    : rows.length;
  const count = (value: number | undefined) => value === undefined ? null : formatCount(value, locale);

  const add = {
    join: () => {
      const other = tables.find((table) => !ids.includes(table.id));
      if (!other) return;
      update({ joins: [...draft.joins, { sourceId: other.id, on: [{ left: { sourceId: draft.sourceId, field: "" }, right: { sourceId: other.id, field: "" } }], keepUnmatched: true }] });
      setSlot({ kind: "join", index: draft.joins.length });
    },
    period: () => { if (timeFields[0]) { update({ period: periodDraft(timeFields[0].ref) }); setSlot({ kind: "period" }); } },
    filter: () => {
      if (!conditionFields[0]) return;
      update({ filters: [...draft.filters, { field: conditionFields[0].ref, operator: "EQ", text: "" }] });
      setSlot({ kind: "filter", index: draft.filters.length });
    },
    measure: () => {
      const number = fields.find((field) => field.kind === "NUMBER");
      update({ measures: [...draft.measures, number ? { kind: "SUM", field: number.ref } : { kind: "COUNT", field: null }] });
      setSlot({ kind: "measure", index: draft.measures.length });
    },
    calculation: () => {
      update({ measures: [...draft.measures, { kind: "EXPRESSION", name: `${words.calculation} ${draft.measures.filter((m) => m.kind === "EXPRESSION").length + 1}`, text: "", tokens: null }] });
      setSlot({ kind: "measure", index: draft.measures.length });
    },
    group: () => {
      const field = conditionFields.find((item) => !draft.groups.some((group) => refKey(group.field) === refKey(item.ref))) ?? timeFields[0];
      if (!field) return;
      const groups = [...draft.groups, { field: field.ref, grain: field.kind === "TIME" ? "MONTH" as const : null }];
      update({ groups, chart: chartAfterGrouping(draft.chart, groups) });
      setSlot({ kind: "group", index: draft.groups.length });
    },
  };

  const remove = (target: Slot) => {
    setSlot(null);
    if (target.kind === "join") { setError(null); setDraft((current) => withoutJoin(current, target.index)); return; }
    if (target.kind === "period") update({ period: null });
    if (target.kind === "filter") update({ filters: draft.filters.filter((_, at) => at !== target.index) });
    if (target.kind === "measure") {
      update(keptMeasures(draft, (_, at) => at !== target.index));
    }
    if (target.kind === "group") {
      const groups = draft.groups.filter((_, at) => at !== target.index);
      update({ groups, chart: chartAfterGrouping(draft.chart, groups) });
    }
  };
  const removable = (target: Slot) => target.kind === "join" || target.kind === "period" || target.kind === "filter" || target.kind === "group"
    || (target.kind === "measure" && draft.measures.length > 1);

  const panel = (): ReactNode => {
    if (!slot) return null;
    switch (slot.kind) {
      case "table":
        return <TablePanel tables={tables} sourceId={draft.sourceId} copy={copy} disabled={busy}
          onChange={(sourceId) => { setError(null); setDraft(emptyDraft(sourceId)); setSlot(null); }} />;
      case "join": {
        const join = draft.joins[slot.index];
        return join && <JoinPanel join={join} index={slot.index} tables={tables} takenIds={ids} fields={fields} copy={copy} disabled={busy}
          onChange={(next) => {
            setError(null);
            setDraft((current) => {
              const replaced = withJoinTable(current, slot.index, next.sourceId);
              return next.sourceId === current.joins[slot.index].sourceId
                ? { ...replaced, joins: replaced.joins.map((item, at) => at === slot.index ? next : item) }
                : replaced;
            });
          }} />;
      }
      case "period":
        return draft.period && <PeriodPanel period={draft.period} timeFields={timeFields} copy={copy} disabled={busy} onChange={(period) => update({ period })} />;
      case "filter": {
        const filter = draft.filters[slot.index];
        return filter && <FilterPanel filter={filter} conditionFields={conditionFields} copy={copy} disabled={busy}
          onChange={(next) => update({ filters: draft.filters.map((item, at) => at === slot.index ? next : item) })} />;
      }
      case "measure": {
        const measure = draft.measures[slot.index];
        return measure && <MeasurePanel key={slot.index} measure={measure} fields={fields} copy={copy} disabled={busy}
          onChange={(next) => update({ measures: draft.measures.map((item, at) => at === slot.index ? next : item) })} />;
      }
      case "group": {
        const group = draft.groups[slot.index];
        return group && <GroupPanel group={group} fields={fields} copy={copy} disabled={busy}
          onChange={(next) => {
            const groups = draft.groups.map((item, at) => at === slot.index ? next : item);
            update({ groups, chart: chartAfterGrouping(draft.chart, groups) });
          }} />;
      }
      case "rank":
        return <RankPanel rank={draft.rank} measureLabels={draft.measures.map((measure) => measureLabel(measure, fields, copy))} copy={copy} disabled={busy}
          onChange={(rank) => update({ rank })} />;
    }
  };

  // ---- 문장 ----
  const tableName = tables.find((table) => table.id === draft.sourceId)?.displayName ?? words.chooseTable;
  const slotButton = (target: Slot, label: string, step?: string | null) => (
    <SlotButton key={`${target.kind}-${"index" in target ? target.index : ""}`} label={label} step={step} open={sameSlot(slot, target)} onClick={() => toggle(target)} />
  );
  // 컬렉션은 문서를 센다(펼친 뒤의 단계는 원소가 행이라 그대로 행으로 센다).
  const tableSlot = slotButton({ kind: "table" }, tableName, count(steps?.rows) && (documentCard ? words.stepDocuments : words.stepRows)(count(steps?.rows)!));
  const joinSlots = draft.joins.map((join, index) => slotButton({ kind: "join", index },
    tables.find((table) => table.id === join.sourceId)?.displayName ?? join.sourceId,
    index === draft.joins.length - 1 && count(steps?.joinedRows) ? words.stepRows(count(steps?.joinedRows)!) : null));
  const conditionCount = (draft.period ? 1 : 0) + draft.filters.length;
  const kept = count(steps?.keptRows) && words.stepRows(count(steps?.keptRows)!);
  const conditionSlots = [
    ...(draft.period ? [slotButton({ kind: "period" }, periodLabel(draft.period, fields, copy), draft.filters.length === 0 ? kept : null)] : []),
    ...draft.filters.map((filter, index) => slotButton({ kind: "filter", index }, filterLabel(filter, fields, copy), index === draft.filters.length - 1 ? kept : null)),
  ];
  const measureSlots = draft.measures.map((measure, index) => slotButton({ kind: "measure", index }, measureLabel(measure, fields, copy)));
  const groupSlots = draft.groups.map((group, index) => slotButton({ kind: "group", index },
    words.groupLabel(labelOf(fields, group.field), group.grain ? words.grainWords[group.grain] : null),
    index === draft.groups.length - 1 && count(steps?.groups) ? words.stepGroups(count(steps?.groups)!) : null));
  const rankSlot = draft.groups.length > 0 && slotButton({ kind: "rank" }, rankLabel(draft, fields, copy),
    shown ? words.stepResults(formatCount(total, locale)) : null);
  // 쉼표·마침표로 시작하는 말은 앞 빈칸에 붙여 쓴다.
  const word = (text: string) => text ? <span className={`card-editor-word${/^[,.]/.test(text) ? " tight" : ""}`}>{text}</span> : null;
  // 같은 자리의 빈칸 여럿은 언어의 나열 말(영어 "and", 한국어 쉼표)로 잇는다.
  const joinWith = (items: ReactNode[], between: string) => items.map((item, at) => (
    <Fragment key={at}>{at > 0 && word(between)}{item}</Fragment>
  ));

  const sentence = locale === "ko" ? (
    <>
      {tableSlot}{word(draft.joins.length > 0 ? words.words.tableJoined : documentCard ? words.words.collectionAlone : words.words.tableAlone)}
      {draft.joins.length > 0 && <>{joinWith(joinSlots, words.words.and)}{word(words.words.joinTail)}</>}
      {conditionCount > 0 && <>{joinWith(conditionSlots, words.words.and)}{word(words.words.conditionTail)}</>}
      {joinWith(measureSlots, words.words.and)}{word(words.words.valueTail)}
      {draft.groups.length > 0 && <>{joinWith(groupSlots, words.words.and)}{word(words.words.groupTail)}{rankSlot}</>}
      {word(words.words.end)}
    </>
  ) : (
    <>
      {word(words.words.from)}{tableSlot}
      {draft.joins.length > 0 && <>{word(`, ${words.words.joined}`)}{joinWith(joinSlots, words.words.and)}</>}
      {conditionCount > 0 && <>{word(`, ${words.words.where}`)}{joinWith(conditionSlots, words.words.and)}</>}
      {word(`, ${words.words.show}`)}{joinWith(measureSlots, words.words.and)}
      {draft.groups.length > 0 && <>{word(words.words.by)}{joinWith(groupSlots, words.words.and)}{word(`, ${words.words.keeping}`)}{rankSlot}</>}
      {word(words.words.end)}
    </>
  );

  const otherTables = tables.filter((table) => !ids.includes(table.id));
  const addButtons: { key: string; label: string; disabled: boolean; onClick: () => void }[] = [
    { key: "filter", label: words.add.filter, disabled: conditionFields.length === 0 || draft.filters.length >= MAX_FILTERS, onClick: add.filter },
    ...(draft.period ? [] : [{ key: "period", label: words.add.period, disabled: timeFields.length === 0, onClick: add.period }]),
    { key: "measure", label: words.add.measure, disabled: draft.measures.length >= MAX_MEASURES, onClick: add.measure },
    { key: "calculation", label: words.add.calculation, disabled: draft.measures.length >= MAX_MEASURES, onClick: add.calculation },
    { key: "group", label: words.add.group, disabled: fields.length === 0 || draft.groups.length >= MAX_GROUPS, onClick: add.group },
    ...(documentCard ? [] : [{ key: "join", label: words.add.join, disabled: otherTables.length === 0 || draft.joins.length >= MAX_JOINS, onClick: add.join }]),
  ];

  // ---- 결과·검사판 ----
  const shownLooks = chartKind ? lookOptionsOf(chartKind, looks) : looks;
  const previewTile: DashboardTile | null = shown ? {
    id: "card-editor-preview", dashboardId: "", position: 0, sourceRunId: null, requestText: shown.title,
    chartSpec: { ...(shown.result.chartSpec ?? { kind: "table", title: shown.title, columns: shown.result.columns, rows: shown.result.rows, xField: null, yFields: [], reason: "" }),
      ...(shown.result.chartSpec ? { options: { ...shown.result.chartSpec.options, ...shownLooks } } : {}) },
    snapshotAt: new Date().toISOString(), refreshError: null, plan: shown.plan, definition: shown.definition,
    title: mode.kind === "edit" ? mode.tile.title : undefined,
  } : null;
  const errorSentence = useErrorSentence();
  const missing = "missing" in check ? (check.missing === "SOURCE" ? words.chooseTable : words.missing[check.missing]) : null;
  const totalPages = Math.max(1, Math.ceil(rows.length / TABLE_PAGE_ROWS));
  const pageTile = previewTile ? { ...previewTile, chartSpec: { ...previewTile.chartSpec, rows: rows.slice(page * TABLE_PAGE_ROWS, (page + 1) * TABLE_PAGE_ROWS) } } : null;
  const grouped = draft.groups.length > 0;
  const chartChoices = chartsFor(grouped);
  const chartName = (chart: MetricChart) => chart === "TABLE" ? words.tableName : kindName(chart.toLowerCase() as ChartKind, locale);
  const nameMissing = mode.kind === "create" && name.trim().length === 0;
  const moment: CloudMoment = mode.kind === "create" ? "create" : mode.kind === "add" ? "add" : "save";
  const estimated = estimate.state === "ready" && estimate.key === key && estimate.estimate ? estimateLine(estimate.estimate, words, locale) : null;
  const estimateText = !cloud || !definition ? null
    : estimate.state === "loading" ? words.estimating
    : estimate.state === "failed" && estimate.key === key ? words.estimateFailed(errorSentence(estimate.message))
    : estimated?.text ?? null;
  // 클라우드는 결과 없이 넣는다(넣을 때 한 번 계산). 지금 정의의 추정이 끝난 뒤에만 넣는다: 상한 안이면 넣고, 넘으면
  // 넣어도 거절되므로 막고, 추정하지 못했으면 이유를 보인 채 넣게 둔다(넣을 때의 실행이 다시 검사한다).
  const estimateSettled = (estimate.state === "ready" || estimate.state === "failed") && estimate.key === key;
  const submittable = cloud ? !!definition && estimateSettled && !estimated?.over : !!ready;
  const tabIds = cloud ? (["chart"] as const) : (["chart", "look", "table"] as const);
  const shownTab = cloud ? "chart" : tab;
  const submit = async () => {
    if (!definition || !submittable || nameMissing) return;
    setError(null);
    // 클라우드는 결과가 없어 고른 차트로 모양을 거른다(고친 카드는 기존 모양 유지, 새 카드는 모양 없음).
    const kind = ready?.result.chartSpec?.kind ?? (cloud ? draft.chart.toLowerCase() as ChartKind : undefined);
    const failure = await onSubmit(definition, kind ? lookOptionsOf(kind, looks) : {}, mode.kind === "create" ? name.trim() : undefined);
    if (failure) setError(failure);
  };

  const title = mode.kind === "create" ? words.newTitle : mode.kind === "add" ? words.newTitleIn(mode.dashboardName)
    : words.editTitle(mode.tile.title?.trim() || mode.tile.chartSpec.title);

  return (
    <Dialog title={title} description={cloud ? words.cloudDescription(moment) : words.description} closeLabel={copy.close} busy={busy} size="xl" fill onClose={onClose}>
      {tables.length === 0 ? (
        <p className="card-editor-hint">{words.noTables}</p>
      ) : (
        <div className="card-editor">
          <section className="card-editor-sentence-box" aria-label={words.sentenceLabel}>
            <p className="card-editor-sentence">{sentence}</p>
            {arrays.length > 0 && (
              <div className="card-editor-arrays" role="group" aria-label={words.arraysLabel}>
                {arrays.map((use) => use.allowed.length === 0 ? (
                  <InlineNotice key={use.path} tone="warning" title={words.arrayBothUses(use.path)} />
                ) : (
                  <div key={use.path} className="card-editor-array">
                    <label htmlFor={`card-editor-array-${use.path}`}>{words.arrayRead(use.path)}</label>
                    <SelectInput id={`card-editor-array-${use.path}`} value={use.chosen ?? ""} disabled={busy}
                      onChange={(event) => update({ arrays: withArrayChoice(draft.arrays, use.path, event.target.value as typeof use.allowed[number]) })}>
                      {use.chosen === null && <option value="" disabled>{words.arrayChoose}</option>}
                      {use.allowed.map((handling) => <option key={handling} value={handling}>{words.arrayHandlings[handling]}</option>)}
                    </SelectInput>
                    {use.chosen && <span className="card-editor-hint">{words.arrayHints[use.chosen]}</span>}
                  </div>
                ))}
              </div>
            )}
            <div className="card-editor-adds">
              {addButtons.map((item) => (
                <Button key={item.key} variant="ghost" icon={Plus} disabled={busy || item.disabled} aria-label={words.addLabel(item.label)} onClick={item.onClick}>{item.label}</Button>
              ))}
            </div>
            {slot && (
              <div className="card-editor-panel">
                {panel()}
                <div className="card-editor-panel-actions">
                  {removable(slot) && <Button variant="ghost" disabled={busy} onClick={() => remove(slot)}>{words.remove}</Button>}
                  <Button variant="secondary" disabled={busy} onClick={() => setSlot(null)}>{words.done}</Button>
                </div>
              </div>
            )}
          </section>

          <div className="card-editor-body">
            <section className="card-editor-result" aria-label={words.result} aria-busy={preview.state === "loading" || undefined}>
              {missing ? (
                <p className="card-editor-hint">{missing}</p>
              ) : cloud ? (
                busy ? <LoadingState label={words.calculating} /> : <EmptyState headingLevel={3} title={words.cloudResultTitle} description={words.cloudResult(moment)} />
              ) : preview.state === "failed" && preview.key === key ? (
                <DialogError message={words.failed(errorSentence(preview.message))} />
              ) : previewTile ? (
                <div className={preview.state === "loading" ? "card-editor-stale" : undefined}>
                  <DashboardCard tile={previewTile} locale={locale} copy={copy} busy={busy} className="dashboard-card card-editor-card" latestSnapshot={previewTile.snapshotAt} />
                  <p className="card-editor-hint">{words.resultSummary(formatCount(total, locale), total, rows.length < total ? formatCount(rows.length, locale) : null)}</p>
                </div>
              ) : (
                <LoadingState label={words.calculating} />
              )}
            </section>

            <aside className="card-editor-inspector" aria-label={words.inspector}>
              <Tabs label={words.inspector} current={shownTab} onSelect={setTab}
                items={tabIds.map((id) => ({ id, label: words.tabs[id] }))} />
              <div className="card-editor-inspector-body">
                {shownTab === "chart" && (
                  <fieldset className="card-editor-charts" disabled={busy}>
                    <legend className="sr-only">{words.tabs.chart}</legend>
                    {CHARTS.map((chart) => {
                      const allowed = chartChoices.includes(chart);
                      return (
                        <label key={chart} className={`card-editor-chart${allowed ? "" : " disabled"}`} title={allowed ? undefined : chart === "METRIC" ? words.chartOneValue : words.chartNeedsGroup}>
                          <input type="radio" name="card-editor-chart" checked={draft.chart === chart} disabled={!allowed} onChange={() => update({ chart })} />
                          {chartName(chart)}
                        </label>
                      );
                    })}
                  </fieldset>
                )}
                {shownTab === "look" && (chartKind
                  ? <ChartLookControls kind={chartKind} looks={shownLooks} idPrefix="card-editor-look" copy={copy} locale={locale} disabled={busy}
                      onChange={setLooks} />
                  : <p className="card-editor-hint">{words.calculating}</p>)}
                {shownTab === "table" && (pageTile ? (
                  <DataTable
                    ariaLabel={copy.tableLabel(shown!.title)}
                    columns={pageTile.chartSpec.columns.map((column) => ({ key: column, label: ownValue(pageTile.chartSpec.fieldLabels, column) || column }))}
                    rows={tableCells(pageTile, locale)}
                    footer={<Pagination page={page} totalPages={totalPages} label={words.tablePages} previousLabel={words.previousPages} nextLabel={words.nextPages} onChange={setPage} />}
                  />
                ) : <p className="card-editor-hint">{words.calculating}</p>)}
              </div>
            </aside>
          </div>

          {mode.kind === "create" && (
            <label className="card-editor-name">
              <span>{words.dashboardName}</span>
              <TextInput value={name} maxLength={80} disabled={busy} onChange={(event) => setName(event.target.value)} />
            </label>
          )}
        </div>
      )}
      <DialogError message={error} />
      <DialogActions>
        {estimateText && (
          <p className={`card-editor-estimate${estimated?.over ? " over" : ""}`} role="status">{estimateText}</p>
        )}
        <Button variant="ghost" disabled={busy} onClick={onClose}>{copy.cancel}</Button>
        <Button variant="primary" disabled={busy || !submittable || nameMissing} onClick={() => void submit()}>
          {mode.kind === "create" ? words.create : mode.kind === "add" ? words.addCard : words.save}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
