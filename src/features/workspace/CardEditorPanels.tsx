import { useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Button, IconButton, Plus, SegmentedControl, SelectInput, TextInput, X } from "../../components/ui";
import type { DataSource, MetricAggregateKind, MetricFilterOperator, MetricGroup, MetricJoin, MetricTimeGrain } from "../../types/domain";
import type { FieldOption } from "./cardEditorText";
import { formulaFunctionName, formulaFunctionNames, formulaSuggestions, formulaText, parseFormula, type FormulaSuggestion } from "./formula";
import type { Copy } from "./i18n";
import {
  aggregateAccepts, AGGREGATES, GRAINS, MAX_JOIN_KEYS, needsValues, operatorsFor, QUICK_PERIODS, RECENT_UNITS, refKey,
  type FilterDraft, type MeasureDraft, type PeriodDraft, type RankDraft, type RecentUnit, type Token,
} from "./metricBuilder";

/** 빈칸 고르기 칸들(문장 아래에 열린다). 각 칸은 그 빈칸의 입력만 바꾸고, 정의 검사와 계산은 편집기가 한다. */

const refValue = (field: FieldOption | undefined) => field ? refKey(field.ref) : "";
/** 필드 목록 한 줄: 원본 컬럼 이름 — 메타데이터 설명(있을 때). */
const fieldText = (field: FieldOption) => field.description ? `${field.label} — ${field.description}` : field.label;

function FieldSelect({ label, fields, value, disabled, placeholder, onChange }: {
  label: string; fields: readonly FieldOption[]; value: string; disabled: boolean; placeholder?: string; onChange: (field: FieldOption) => void;
}) {
  return (
    <SelectInput aria-label={label} value={value} disabled={disabled}
      onChange={(event) => { const field = fields.find((item) => refKey(item.ref) === event.target.value); if (field) onChange(field); }}>
      {(placeholder || !fields.some((field) => refKey(field.ref) === value)) && <option value="" disabled>{placeholder ?? ""}</option>}
      {fields.map((field) => <option key={refKey(field.ref)} value={refKey(field.ref)}>{fieldText(field)}</option>)}
    </SelectInput>
  );
}

function PanelRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="card-editor-row">
      <span className="card-editor-row-label">{label}</span>
      <div className="card-editor-row-body">{children}</div>
    </div>
  );
}

export function TablePanel({ tables, sourceId, copy, disabled, onChange }: {
  tables: readonly DataSource[]; sourceId: string; copy: Copy; disabled: boolean; onChange: (sourceId: string) => void;
}) {
  const known = tables.some((table) => table.id === sourceId);
  return (
    <>
      <PanelRow label={copy.cardEditor.table}>
        <SelectInput aria-label={copy.cardEditor.table} data-autofocus value={known ? sourceId : ""} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
          {!known && <option value="" disabled>{copy.cardEditor.chooseTable}</option>}
          {tables.map((table) => <option key={table.id} value={table.id}>{table.displayName}</option>)}
        </SelectInput>
      </PanelRow>
      <p className="card-editor-hint">{copy.cardEditor.tableChangeHint}</p>
    </>
  );
}

export function JoinPanel({ join, index, tables, takenIds, fields, copy, disabled, onChange }: {
  join: MetricJoin; index: number; tables: readonly DataSource[]; takenIds: readonly string[]; fields: readonly FieldOption[];
  copy: Copy; disabled: boolean; onChange: (join: MetricJoin) => void;
}) {
  const name = useId();
  const words = copy.cardEditor;
  // 앞쪽 필드: 시작 테이블과 이 잇기 앞에서 이은 테이블. 뒤쪽 필드: 이 잇기의 테이블.
  const earlier = new Set(takenIds.slice(0, index + 1));
  const leftFields = fields.filter((field) => earlier.has(field.ref.sourceId));
  const rightFields = fields.filter((field) => field.ref.sourceId === join.sourceId);
  const choices = tables.filter((table) => table.id === join.sourceId || !takenIds.includes(table.id));
  return (
    <>
      <PanelRow label={words.joinTable}>
        <SelectInput aria-label={words.joinTable} data-autofocus value={join.sourceId} disabled={disabled}
          onChange={(event) => onChange({ ...join, sourceId: event.target.value })}>
          {choices.map((table) => <option key={table.id} value={table.id}>{table.displayName}</option>)}
        </SelectInput>
      </PanelRow>
      <PanelRow label={words.joinMatch}>
        {join.on.map((key, at) => (
          <div className="card-editor-inline" key={at}>
            <FieldSelect label={words.joinLeft} fields={leftFields} value={key.left.field ? refKey(key.left) : ""} placeholder={words.chooseField} disabled={disabled}
              onChange={(field) => onChange({ ...join, on: join.on.map((item, i) => i === at ? { ...item, left: field.ref } : item) })} />
            <span aria-hidden="true">=</span>
            <FieldSelect label={words.joinRight} fields={rightFields} value={key.right.field ? refKey(key.right) : ""} placeholder={words.chooseField} disabled={disabled}
              onChange={(field) => onChange({ ...join, on: join.on.map((item, i) => i === at ? { ...item, right: field.ref } : item) })} />
            {join.on.length > 1 && (
              <IconButton icon={X} label={words.removeLabel(`${at + 1}`)} disabled={disabled} onClick={() => onChange({ ...join, on: join.on.filter((_, i) => i !== at) })} />
            )}
          </div>
        ))}
        <div>
          <Button variant="ghost" icon={Plus} disabled={disabled || join.on.length >= MAX_JOIN_KEYS}
            onClick={() => onChange({ ...join, on: [...join.on, { left: { sourceId: takenIds[0], field: "" }, right: { sourceId: join.sourceId, field: "" } }] })}>
            {words.addJoinKey}
          </Button>
        </div>
      </PanelRow>
      <PanelRow label={words.unmatched}>
        <SegmentedControl legend={words.unmatched} name={name} value={join.keepUnmatched ? "KEEP" : "DROP"} disabled={disabled}
          options={[{ value: "KEEP", label: words.unmatchedKeep }, { value: "DROP", label: words.unmatchedDrop }]}
          onChange={(value) => onChange({ ...join, keepUnmatched: value === "KEEP" })} />
      </PanelRow>
      <p className="card-editor-hint">{words.joinHint}</p>
    </>
  );
}

export function PeriodPanel({ period, timeFields, copy, disabled, onChange }: {
  period: PeriodDraft; timeFields: readonly FieldOption[]; copy: Copy; disabled: boolean; onChange: (period: PeriodDraft) => void;
}) {
  const words = copy.cardEditor;
  const field = timeFields.find((item) => refKey(item.ref) === refKey(period.field));
  return (
    <>
      <PanelRow label={words.dateField}>
        <FieldSelect label={words.dateField} fields={timeFields} value={refValue(field)} disabled={disabled} onChange={(next) => onChange({ ...period, field: next.ref })} />
      </PanelRow>
      <PanelRow label={words.quickPeriods}>
        <div className="card-editor-pills" role="group" aria-label={words.quickPeriods}>
          {QUICK_PERIODS.map((span) => (
            <button key={span} type="button" className="card-editor-pill" aria-pressed={period.span === span} disabled={disabled}
              onClick={() => onChange({ ...period, span })}>{words.periods[span]}</button>
          ))}
        </div>
      </PanelRow>
      <PanelRow label={words.recent}>
        <div className="card-editor-inline">
          <button type="button" className="card-editor-pill" aria-pressed={period.span === "RECENT"} disabled={disabled}
            onClick={() => onChange({ ...period, span: "RECENT" })}>{`${words.recent} N`}</button>
          <TextInput aria-label={words.recentLength} className="card-editor-short" inputMode="numeric" value={period.recent} maxLength={4} disabled={disabled}
            onChange={(event) => onChange({ ...period, span: "RECENT", recent: event.target.value })} />
          <SelectInput aria-label={words.recentUnit} className="card-editor-short" value={period.unit} disabled={disabled}
            onChange={(event) => onChange({ ...period, span: "RECENT", unit: event.target.value as RecentUnit })}>
            {RECENT_UNITS.map((unit) => <option key={unit} value={unit}>{words.units[unit]}</option>)}
          </SelectInput>
        </div>
      </PanelRow>
      <PanelRow label={words.dates}>
        <div className="card-editor-inline">
          <TextInput type="date" aria-label={words.start} value={period.start} disabled={disabled} onChange={(event) => onChange({ ...period, span: "RANGE", start: event.target.value })} />
          <span aria-hidden="true">~</span>
          <TextInput type="date" aria-label={words.end} value={period.end} disabled={disabled} onChange={(event) => onChange({ ...period, span: "RANGE", end: event.target.value })} />
        </div>
      </PanelRow>
    </>
  );
}

export function FilterPanel({ filter, conditionFields, copy, disabled, onChange }: {
  filter: FilterDraft; conditionFields: readonly FieldOption[]; copy: Copy; disabled: boolean; onChange: (filter: FilterDraft) => void;
}) {
  const words = copy.cardEditor;
  const field = conditionFields.find((item) => refKey(item.ref) === refKey(filter.field));
  const kind = field?.kind ?? "OTHER";
  const values = needsValues(filter.operator);
  return (
    <div className="card-editor-inline">
      <FieldSelect label={words.conditionField} fields={conditionFields} value={refValue(field)} disabled={disabled}
        onChange={(next) => onChange({ ...filter, field: next.ref, operator: operatorsFor(next.kind).includes(filter.operator) ? filter.operator : "EQ" })} />
      <SelectInput aria-label={words.operator} value={filter.operator} disabled={disabled}
        onChange={(event) => onChange({ ...filter, operator: event.target.value as MetricFilterOperator })}>
        {operatorsFor(kind).map((operator) => <option key={operator} value={operator}>{words.operators[operator]}</option>)}
      </SelectInput>
      {values !== "NONE" && (
        <TextInput aria-label={words.value} data-autofocus value={filter.text} disabled={disabled} maxLength={2000}
          placeholder={values === "MANY" ? words.manyValues : undefined} inputMode={kind === "NUMBER" ? "decimal" : undefined}
          onChange={(event) => onChange({ ...filter, text: event.target.value })} />
      )}
    </div>
  );
}

/** 값 하나: 집계(종류와 필드) 또는 이름을 붙인 계산 값(식을 직접 적음). */
export function MeasurePanel({ measure, fields, copy, disabled, onChange }: {
  measure: MeasureDraft; fields: readonly FieldOption[]; copy: Copy; disabled: boolean; onChange: (measure: MeasureDraft) => void;
}) {
  const name = useId();
  const words = copy.cardEditor;
  const mode = (
    <PanelRow label={words.valueMode}>
      <SegmentedControl legend={words.valueMode} name={name} value={measure.kind === "EXPRESSION" ? "CALCULATION" : "SUMMARY"} disabled={disabled}
        options={[{ value: "SUMMARY", label: words.summary }, { value: "CALCULATION", label: words.calculation }]}
        onChange={(value) => onChange(value === "SUMMARY" ? { kind: "COUNT", field: null } : { kind: "EXPRESSION", name: "", text: "", tokens: null })} />
    </PanelRow>
  );
  if (measure.kind !== "EXPRESSION") {
    const accepted = fields.filter((field) => aggregateAccepts(measure.kind as MetricAggregateKind, field.kind));
    const field = accepted.find((item) => measure.field && refKey(item.ref) === refKey(measure.field));
    return (
      <>
        {mode}
        <PanelRow label={words.aggregate}>
        <div className="card-editor-inline">
          <SelectInput aria-label={words.aggregate} data-autofocus value={measure.kind} disabled={disabled}
            onChange={(event) => {
              const kind = event.target.value as MetricAggregateKind;
              const keep = measure.field && fields.some((item) => refKey(item.ref) === refKey(measure.field!) && aggregateAccepts(kind, item.kind));
              onChange({ kind, field: kind === "COUNT" ? null : keep ? measure.field : null });
            }}>
            {AGGREGATES.map((kind) => <option key={kind} value={kind}>{words.aggregates[kind]}</option>)}
          </SelectInput>
          {measure.kind !== "COUNT" && (
            <FieldSelect label={words.conditionField} fields={accepted} value={refValue(field)} placeholder={words.chooseField} disabled={disabled}
              onChange={(next) => onChange({ ...measure, field: next.ref })} />
          )}
        </div>
        </PanelRow>
      </>
    );
  }
  return (
    <>
      {mode}
      <PanelRow label={words.calculationName}>
        <TextInput aria-label={words.calculationName} data-autofocus value={measure.name} maxLength={60} disabled={disabled}
          onChange={(event) => onChange({ ...measure, name: event.target.value })} />
      </PanelRow>
      <PanelRow label={words.formula}>
        <FormulaInput measure={measure} fields={fields} copy={copy} disabled={disabled} onChange={onChange} />
      </PanelRow>
    </>
  );
}

/** 두 조각 줄이 같은 식인지(집계는 같은 필드를 가리키는지까지). */
const sameTokens = (left: readonly Token[], right: readonly Token[]) => left.length === right.length && left.every((token, at) => {
  const other = right[at];
  if (token.type !== other.type) return false;
  if (token.type === "aggregate" && other.type === "aggregate") {
    return token.aggregate === other.aggregate && (token.field ? !!other.field && refKey(token.field) === refKey(other.field) : !other.field);
  }
  if (token.type === "number" && other.type === "number") return token.text === other.text;
  if (token.type === "operator" && other.type === "operator") return token.operator === other.operator;
  return true;
});

/**
 * 계산 값의 식 입력: 적는 대로 읽어 틀린 곳(종류와 글자 위치)을 알리고, 커서 앞 낱말에 맞는 함수·필드를 추천한다.
 * 위·아래 화살표로 고르고 Enter·Tab으로 넣으며 Esc로 닫는다. 읽은 조각만 정의에 들어간다.
 */
function FormulaInput({ measure, fields, copy, disabled, onChange }: {
  measure: Extract<MeasureDraft, { kind: "EXPRESSION" }>; fields: readonly FieldOption[]; copy: Copy; disabled: boolean;
  onChange: (measure: MeasureDraft) => void;
}) {
  const words = copy.cardEditor;
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const moveCaret = useRef<number | null>(null);
  // 추천은 적거나 칸에 들어올 때 열리고 Esc·칸을 떠날 때 닫힌다. 커서 위치는 따로 따라간다.
  const [showing, setShowing] = useState(false);
  const [caret, setCaret] = useState(0);
  const [active, setActive] = useState(0);
  // 적은 글자는 적을 때 읽은 조각을 지금 필드로도 그대로 읽을 때만 보인다. 잇기 등으로 읽을 수 없거나 다른 필드로 읽히면
  // 조각(정의에 들어가는 것)을 지금 이름으로 다시 쓴다.
  const reread = measure.text === null ? null : parseFormula(measure.text, fields);
  const typed = measure.text !== null && (measure.tokens === null || (reread !== null && "tokens" in reread && sameTokens(reread.tokens, measure.tokens))) ? measure.text : null;
  const text = typed ?? formulaText(measure.tokens ?? [], fields);
  const parsed = parseFormula(text, fields);
  const suggestions = !showing || disabled ? [] : formulaSuggestions(text, caret, fields);
  const open = suggestions.length > 0;
  // 추천이 열려 있으면 낱말을 적는 중이므로 틀린 곳은 추천이 닫힌 뒤에 알린다.
  const error = !open && "error" in parsed && parsed.error.kind !== "EMPTY" ? words.formulaError(parsed.error, parsed.at, formulaFunctionName) : null;
  const current = Math.min(active, suggestions.length - 1);
  const sample = fields.find((field) => field.kind === "NUMBER");
  const example = formulaText(
    sample
      ? [{ type: "aggregate", aggregate: "SUM", field: sample.ref }, { type: "operator", operator: "DIV" }, { type: "aggregate", aggregate: "COUNT", field: null }]
      : [{ type: "aggregate", aggregate: "COUNT", field: null }],
    fields,
  );

  // 추천을 넣은 뒤 커서를 넣은 글자 뒤로 옮긴다.
  useLayoutEffect(() => {
    if (moveCaret.current === null || !input.current) return;
    input.current.setSelectionRange(moveCaret.current, moveCaret.current);
    moveCaret.current = null;
  });

  const change = (next: string, cursor: number) => {
    const result = parseFormula(next, fields);
    onChange({ ...measure, text: next, tokens: "tokens" in result ? result.tokens : null });
    setCaret(cursor);
    setShowing(true);
    setActive(0);
  };
  const accept = (suggestion: FormulaSuggestion) => {
    let rest = text.slice(caret);
    // 이미 있는 닫는 ]·여는 ( 를 두 번 넣지 않는다.
    const last = suggestion.insert.slice(-1);
    if ((last === "]" || last === "(") && rest.startsWith(last)) rest = rest.slice(1);
    const cursor = suggestion.from + suggestion.caretAfter;
    moveCaret.current = cursor;
    change(text.slice(0, suggestion.from) + suggestion.insert + rest, cursor);
    input.current?.focus();
  };
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (!open) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const step = event.key === "ArrowDown" ? 1 : -1;
      setActive((current + step + suggestions.length) % suggestions.length);
    } else if (event.key === "Enter" || event.key === "Tab") {
      event.preventDefault();
      accept(suggestions[current]);
    } else if (event.key === "Escape") {
      // 추천만 닫고 편집기는 닫지 않는다.
      event.preventDefault();
      event.stopPropagation();
      setShowing(false);
    }
  };
  const detail = (suggestion: FormulaSuggestion) => {
    if (!suggestion.aggregate) return suggestion.detail;
    const label = words.aggregates[suggestion.aggregate];
    return label === suggestion.label.replace(/\(\)$/, "") ? "" : label;
  };

  return (
    <div className="card-editor-formula">
      <TextInput ref={input} aria-label={words.formula} className="card-editor-formula-input" value={text} maxLength={1000} disabled={disabled}
        placeholder={words.formulaExample(example)} spellCheck={false} autoComplete="off"
        role="combobox" aria-autocomplete="list" aria-expanded={open} aria-controls={`${id}-list`}
        aria-activedescendant={open ? `${id}-${current}` : undefined} aria-invalid={error ? true : undefined}
        aria-describedby={`${id}-help${error ? ` ${id}-error` : ""}`}
        onChange={(event) => change(event.target.value, event.target.selectionStart ?? event.target.value.length)}
        onSelect={(event) => setCaret(event.currentTarget.selectionStart ?? text.length)}
        onFocus={() => setShowing(true)}
        onKeyDown={onKeyDown}
        onBlur={() => setShowing(false)} />
      {open && (
        <ul className="card-editor-suggestions" id={`${id}-list`} role="listbox" aria-label={words.formulaSuggestions}>
          {suggestions.map((suggestion, at) => (
            <li key={`${suggestion.insert}-${at}`} id={`${id}-${at}`} role="option" aria-selected={at === current}
              className="card-editor-suggestion" onMouseDown={(event) => { event.preventDefault(); accept(suggestion); }}
              onMouseEnter={() => setActive(at)}>
              <span className="card-editor-suggestion-label">{suggestion.label}</span>
              {detail(suggestion) && <span className="card-editor-suggestion-detail">{detail(suggestion)}</span>}
            </li>
          ))}
        </ul>
      )}
      {error && <p className="card-editor-formula-error" id={`${id}-error`} role="status">{error}</p>}
      <p className="card-editor-hint" id={`${id}-help`}>{words.formulaHint(formulaFunctionNames())}</p>
    </div>
  );
}

export function GroupPanel({ group, fields, copy, disabled, onChange }: {
  group: MetricGroup; fields: readonly FieldOption[]; copy: Copy; disabled: boolean; onChange: (group: MetricGroup) => void;
}) {
  const words = copy.cardEditor;
  const field = fields.find((item) => refKey(item.ref) === refKey(group.field));
  return (
    <div className="card-editor-inline">
      <FieldSelect label={words.groupField} fields={fields} value={refValue(field)} disabled={disabled}
        onChange={(next) => onChange({ field: next.ref, grain: next.kind === "TIME" ? group.grain ?? "MONTH" : null })} />
      {field?.kind === "TIME" && (
        <SelectInput aria-label={words.grain} value={group.grain ?? "MONTH"} disabled={disabled}
          onChange={(event) => onChange({ ...group, grain: event.target.value as MetricTimeGrain })}>
          {GRAINS.map((grain) => <option key={grain} value={grain}>{words.grains[grain]}</option>)}
        </SelectInput>
      )}
    </div>
  );
}

export function RankPanel({ rank, measureLabels, copy, disabled, onChange }: {
  rank: RankDraft; measureLabels: readonly string[]; copy: Copy; disabled: boolean; onChange: (rank: RankDraft) => void;
}) {
  const name = useId();
  const words = copy.cardEditor;
  return (
    <>
      <PanelRow label={words.keep}>
        <SegmentedControl legend={words.keep} name={name} value={rank.direction} disabled={disabled}
          options={[{ value: "ALL", label: words.keepAll }, { value: "TOP", label: words.keepTop }, { value: "BOTTOM", label: words.keepBottom }]}
          onChange={(direction) => onChange({ ...rank, direction })} />
      </PanelRow>
      {rank.direction !== "ALL" && (
        <PanelRow label={words.keepAmount}>
        <div className="card-editor-inline">
          <TextInput aria-label={words.keepAmount} data-autofocus className="card-editor-short" value={rank.text} maxLength={12} disabled={disabled}
            onChange={(event) => onChange({ ...rank, text: event.target.value })} />
          {(measureLabels.length > 1 || rank.by < 0) && (
            <SelectInput aria-label={words.keepBy} value={rank.by < 0 ? "" : String(rank.by)} disabled={disabled}
              onChange={(event) => onChange({ ...rank, by: Number(event.target.value) })}>
              {rank.by < 0 && <option value="" disabled>{words.chooseValue}</option>}
              {measureLabels.map((label, at) => <option key={at} value={at}>{label}</option>)}
            </SelectInput>
          )}
        </div>
        </PanelRow>
      )}
      <p className="card-editor-hint">{words.keepHint}</p>
    </>
  );
}

