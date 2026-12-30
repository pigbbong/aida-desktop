import type {
  AnalysisCheckFinding, AnalysisCorrection, AnalysisPlanningRecord, AnalysisRun, AppliedDefinition, AppliedPeriod, AppLocale, CalculationOverride,
} from "../../types/domain";
import { formatDateTime, localeTag } from "../../lib/format";
import { fieldLabel, periodText } from "./appliedPeriods";
import type { Copy } from "./i18n";

/**
 * 답 아래 계산 근거의 정의·이번 계산 변경·고친 질의의 차이 줄과 "수정 실패" 상태.
 * 모두 sidecar가 남긴 기록(`planning.sqlChecks.definitions`, `planning.correction`)에서만 만든다. 예전 실행에는 기록이 없어 아무것도 보이지 않는다.
 */

/** 결과 검사에서 계산 문제가 남은 실행의 상태. 정상 답이면 null. */
export function failedCorrectionOf(run: AnalysisRun): AnalysisCorrection | null {
  const correction = run.result.planning?.correction;
  return correction?.status === "CORRECTION_FAILED" ? correction : null;
}

/** 남은 지적 하나를 사용자 말로. 모르는 코드는 일반 문구. */
export function checkFindingText(finding: AnalysisCheckFinding, copy: Copy): string {
  const describe = copy.checkFindings[finding.code];
  return describe ? describe(finding) : copy.checkFindingOther;
}

/** AI가 스스로 고른 뜻 줄(`planning.chosenReadings`): 사용자가 적은 메모·정의와 구분해 보인다. 모양이 다른 항목은 뺀다. */
export function chosenReadingLines(planning: AnalysisPlanningRecord | null | undefined, copy: Copy): string[] {
  const readings: unknown[] = Array.isArray(planning?.chosenReadings) ? planning.chosenReadings : [];
  return readings.flatMap((item) => {
    const { term, meaning, other } = (item ?? {}) as Record<string, unknown>;
    return [term, meaning, other].every((text) => typeof text === "string" && text) ? [copy.chosenReading(String(term), String(meaning), String(other))] : [];
  });
}

/** 사용한 정의 줄: 지표는 이름(미확인이면 실제 적용한 대상 조건과 기간 기준과 함께), 조건은 설명 또는 조건, 그리고 AIDA가 넣지 않고 질의에 맡긴 확인 조건. */
export function definitionLines(planning: AnalysisPlanningRecord | null | undefined, copy: Copy): string[] {
  const used = planning?.sqlChecks?.definitions?.used;
  const lines: string[] = [];
  for (const definition of (Array.isArray(used) ? used : []) as AppliedDefinition[]) {
    const line = definition?.kind === "METRIC" ? metricLine(definition, copy)
      : definition?.kind === "CONDITION" ? copy.conditionApplied(definition.overridden ? definition.condition : definition.description || definition.condition)
        : null;
    if (line && !lines.includes(line)) lines.push(line);
  }
  // 확인된 조건이지만 AIDA가 넣지 않고 질의에 맡긴 조건: 데이터베이스마다 뜻이 다를 수 있는 식(sidecar `NOT_PORTABLE`),
  // (MongoDB) 배열 안 필드라 원소마다 적용해야 하는 조건(`ARRAY_FIELD`).
  // 초안이라 적용하지 않은 조건(이유 없음)은 여기 보이지 않는다(정의 확인 화면이 보인다).
  for (const item of planning?.sqlChecks?.definitions?.unappliedConditions ?? []) {
    const shown = item.description || item.condition;
    const line = item.reason === "NOT_PORTABLE" ? copy.conditionNotPortable(shown)
      : item.reason === "ARRAY_FIELD" ? copy.conditionOnArrayField(shown) : null;
    if (line && !lines.includes(line)) lines.push(line);
  }
  // (MongoDB) 사용자가 메타데이터 창에서 지정한 참조로 두 컬렉션을 이은 것.
  for (const item of planning?.sqlChecks?.definitions?.references ?? []) {
    const line = copy.referenceUsed(`${item.collection}.${item.field}`, `${item.toCollection}.${item.toField}`);
    if (!lines.includes(line)) lines.push(line);
  }
  return lines;
}

function metricLine(metric: Extract<AppliedDefinition, { kind: "METRIC" }>, copy: Copy): string {
  if (metric.status === "CONFIRMED") return copy.definitionUsed(metric.name);
  const details = (metric.parts ?? []).filter((part) => part.rows).map((part) => copy.definitionRowsDetail(part.name, part.rows!));
  if (metric.timeColumn) details.push(copy.definitionTimeDetail(metric.timeColumn));
  return copy.definitionUsedDraft(metric.name, details.join(", "));
}

/** 이번 계산 변경 줄(원래 값 → 바뀐 값, 질문의 근거 표현)과, 변경이 있으면 저장된 정의가 그대로라는 줄. */
export function overrideLines(planning: AnalysisPlanningRecord | null | undefined, copy: Copy): string[] {
  const overrides = planning?.sqlChecks?.definitions?.overrides;
  if (!Array.isArray(overrides) || overrides.length === 0) return [];
  const lines = (overrides as CalculationOverride[]).map((override) => overrideLine(override, copy));
  return [...lines, copy.overrideStoredUnchanged];
}

function overrideLine(override: CalculationOverride, copy: Copy): string {
  const value = (raw: unknown, empty: string) => Array.isArray(raw) ? (raw.length ? raw.join(" + ") : empty) : typeof raw === "string" && raw ? raw : empty;
  if (override.kind === "CONDITION") {
    return override.action === "DROP" ? copy.overrideDropCondition(override.target, override.quote)
      : copy.overrideReplaceCondition(override.target, value(override.value, copy.overrideNone), override.quote);
  }
  const part = override.part ?? "";
  const [subject, empty] = override.component === "TIME_COLUMN" ? [copy.overrideTimeColumn(override.target), copy.overrideNone]
    : override.component === "PART_ROWS" ? [copy.overridePartRows(override.target, part), copy.overrideAllRows]
      : [copy.overrideUnit(override.target, part), copy.overrideNoUnit];
  return copy.overrideComponent(subject, value(override.original, empty), value(override.action === "DROP" ? null : override.value, empty), override.quote);
}

/**
 * 같은 질문의 이전 계산 방식을 다시 쓴 답의 줄(sidecar `planning.reuse.reusedFrom`, 계획 W8). 모델이 새로 계획하지 않았고,
 * 데이터와 기간은 이번에 다시 계산했다는 것. 다시 쓴 것은 계산 방식이지 그 답이 맞다는 확인이 아니다. 예전 실행에는 없다.
 */
export function reuseLines(planning: AnalysisPlanningRecord | null | undefined, locale: AppLocale, copy: Copy): string[] {
  const reused = planning?.reuse?.reusedFrom;
  if (!reused) return [];
  return [copy.reusedEarlierCalculation(formatDateTime(storedTimestampIso(reused.askedAt), locale), reused.confirmed === true)];
}

/**
 * 이번 말을 같은 채팅의 이전 질문으로 읽은 줄(sidecar `planning.followUp`, 2026-11-25 "답 먼저"): 직전 답을 고쳐 다시 계산했는지와
 * 실제로 계산한 질문, 그리고 메모에 더한 계속 지킬 규칙. 새 질문이면 없다.
 * 이전 질문에 이어 계산한 것(FOLLOW_UP)은 내부에서만 이어받고 줄로 보이지 않는다(2026-12-02 사용자 요청).
 */
export function followUpLines(planning: AnalysisPlanningRecord | null | undefined, copy: Copy): string[] {
  const followUp = planning?.followUp;
  if (!followUp) return [];
  const lines: string[] = [];
  if (followUp.kind === "CORRECTION") lines.push(copy.followUpCorrected(followUp.question, followUp.change ?? null));
  // 메모에 실제로 더했을 때만 더했다고 말한다. 저장하지 못했으면 그렇다고 알리고, 결과가 없으면 읽은 규칙만 적는다.
  if (followUp.rule) {
    const say = followUp.ruleSaved === "ADDED" ? copy.followUpRuleAdded : followUp.ruleSaved === "ALREADY_IN_NOTE" ? copy.followUpRuleAlreadyInNote
      : followUp.ruleSaved === "FAILED" ? copy.followUpRuleNotSaved : copy.followUpRuleRead;
    lines.push(say(followUp.rule));
  }
  return lines;
}

/** 길이 없는 "최근"으로 계산한 기간의 줄(sidecar `definitions.recentPeriods`): 최근 N일, 또는 데이터가 일찍 끝나 그 마지막 날까지 N일. */
export function recentPeriodLines(planning: AnalysisPlanningRecord | null | undefined, locale: AppLocale, copy: Copy): string[] {
  return (planning?.sqlChecks?.definitions?.recentPeriods ?? []).map((period) => period.latest
    ? copy.recentPeriodMoved(fieldLabel(period.field), period.days, formatDate(period.latest, locale))
    : copy.recentPeriodUsed(fieldLabel(period.field), period.days));
}

/** 코드표의 대응을 함께 보고 계산한 필드의 줄(sidecar `definitions.codeMappings`). 사용자가 확인하는 단계는 없다. */
export function codeMappingLines(planning: AnalysisPlanningRecord | null | undefined, copy: Copy): string[] {
  return (planning?.sqlChecks?.definitions?.codeMappings ?? []).map((mapping) => copy.codeMappingUsed(fieldLabel(mapping.field), mapping.codeTable));
}

/** 날짜 글("YYYY-MM-DD")을 사용자 locale의 날짜로. 읽을 수 없으면 그대로. */
function formatDate(value: string, locale: AppLocale): string {
  const date = new Date(`${value}T00:00:00`);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleDateString(localeTag(locale), { dateStyle: "medium" });
}

/** 저장 시각(SQLite `CURRENT_TIMESTAMP`, UTC "YYYY-MM-DD HH:MM:SS")을 ISO로. 다른 형식은 그대로 둔다. */
function storedTimestampIso(value: string | undefined): string | undefined {
  return value && /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(value) ? `${value.replace(" ", "T")}Z` : value;
}

/** 결과 검사로 다시 쓴 질의가 첫 질의와 달라진 기준(테이블, 기간, 비교 조건과 그 연산자) 줄. */
export function correctionChangeLines(planning: AnalysisPlanningRecord | null | undefined, locale: AppLocale, copy: Copy): string[] {
  const changes = planning?.correction?.changes;
  if (!changes) return [];
  const lines: string[] = [];
  const list = (items: string[]) => items.length ? items.join(", ") : copy.overrideNone;
  if (changes.tables) {
    const names = (items: unknown[]) => list(items.filter((item): item is string => typeof item === "string").map(fieldLabel));
    lines.push(copy.correctionChangedTables(names(changes.tables.before), names(changes.tables.after)));
  }
  if (changes.periods) {
    const ranges = (items: unknown[]) => list(items.map((item) => periodText(item as Partial<AppliedPeriod>, locale, copy)).filter((text): text is string => Boolean(text)));
    lines.push(copy.correctionChangedPeriods(ranges(changes.periods.before), ranges(changes.periods.after)));
  }
  if (changes.filters) {
    const filters = (items: unknown[]) => list(items.map((item) => {
      const filter = item as { field?: unknown; operator?: unknown; values?: unknown };
      const values = Array.isArray(filter.values) ? filter.values.map(String).join(", ") : "";
      return copy.filterCondition(fieldLabel(String(filter.field ?? "")), typeof filter.operator === "string" ? filter.operator : "=", values);
    }));
    lines.push(copy.correctionChangedFilters(filters(changes.filters.before), filters(changes.filters.after)));
  }
  return lines;
}
