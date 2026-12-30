import type {
  AnalysisPlanRecord, AnalysisResultRecord, AppLocale, ChartSpec, FieldMeaning, RateScale, ResultDisplayPreferences, TimeGrain,
} from "../types/domain";
import { formatMetric, localeTag } from "./format";
import { ownValue } from "./ownValue";

/**
 * 분석 결과가 보여 주는 것과 그 값이 읽히는 방식.
 * 화면 순서: 어떻게 계산했는지 -> 답 -> 차트(요청했을 때만) -> 상세 표(설정) -> 안내.
 */
export const DEFAULT_RESULT_DISPLAY: ResultDisplayPreferences = { showResultTable: false, showDeveloperDetails: false };

export type ResultLayout = {
  /** 답을 어떻게 계산했는지(첫 문단). planner가 주지 않았으면 null(예전 결과). */
  approachText: string | null;
  /** 답 문장. insight가 답하면(또는 예전 결과에 둘 다 없으면) null. */
  answerText: string | null;
  /** 결과가 달랐던 질문의 다른 읽기, 답 뒤에 보인다. 없으면 null. */
  alternative: { approach: string; text: string } | null;
  showChart: boolean;
  /** 요청한 차트를 그릴 수 없었다: 이 이유(한 줄)와 표를 보여 준다. */
  chartUnavailableReason: string | null;
  /** 표를 펼친 채로 보여 준다. 아니면 그린 차트는 표를 접힌 영역(표 view)에 둔다. */
  showTable: boolean;
};

export function resultLayout(result: AnalysisResultRecord, display: ResultDisplayPreferences): ResultLayout {
  const spec = result.chartSpec ?? null;
  const drawable = Boolean(spec && spec.kind !== "table" && spec.rows.length > 0);
  // 예전 결과에는 routing이 없다: 저장할 때의 차트를 계속 보여 준다.
  const chartAsked = result.routing ? result.routing.chart : drawable;
  const chartUnavailableReason = chartAsked && spec?.unavailableReason ? spec.unavailableReason : null;
  const answerText = result.insight ? null : result.answer?.text?.trim() || null;
  const answered = Boolean(answerText || result.insight);
  return {
    approachText: result.answer?.approach?.trim() || null,
    answerText,
    alternative: answerText && result.answer?.alternative?.text ? result.answer.alternative : null,
    showChart: chartAsked && drawable,
    chartUnavailableReason,
    // 표를 펼쳐 두는 경우: 설정, 그릴 수 없었던 차트, 답이 아예 없음(예전 결과). 그 밖에는 결과마다 닫힌 "상세 결과표" 여닫이에 둔다
    // (정형 요약도 값을 문장에 담으므로 펼치지 않는다. 답이 "외 N개"로 줄인 항목도 그 여닫이에서 본다).
    showTable: display.showResultTable || Boolean(chartUnavailableReason) || !answered,
  };
}

/** 모델이 직접 쓴 질의(SQL, MongoDB 집계 파이프라인): 값 컬럼과 시간 컬럼을 선언한다. */
const MODEL_WRITTEN = new Set(["sql", "pipeline"]);

/** 집계 값을 담은 결과 컬럼(천 단위 묶음과 단위로 서식화). 키와 라벨은 저장된 그대로 둔다. */
export function measureColumns(plan: AnalysisPlanRecord, result: AnalysisResultRecord): Set<string> {
  const measures = new Set<string>();
  const operations = [...Object.values(plan.sourceOperations ?? {}).flat(), ...plan.operations];
  for (const operation of operations) {
    const parameters = operation.parameters;
    // 모델이 쓴 질의는 값 컬럼을 선언하고, 차트는 그리는 다른 컬럼을 이름 댄다.
    if (MODEL_WRITTEN.has(operation.operation)) {
      if (typeof parameters.valueColumn === "string") measures.add(parameters.valueColumn);
      for (const column of result.chartSpec?.yFields ?? []) measures.add(column);
    }
    const aggregate = operation.operation === "aggregate" ? parameters : parameters.aggregate;
    if (aggregate && typeof aggregate === "object") {
      const spec = aggregate as Record<string, unknown>;
      const alias = typeof spec.as === "string" && spec.as ? spec.as : `${String(spec.function ?? "").toLowerCase()}_${String(spec.field ?? "")}`;
      measures.add(alias);
    }
    if (["group_by", "timeseries", "compare", "distribution"].includes(operation.operation) && !parameters.aggregate) measures.add("count");
    if (operation.operation === "correlation") measures.add("correlation");
  }
  // 결과가 단위나 비율 척도를 선언한 컬럼도 측정값이다(차트에 그리지 않은 컬럼 포함, scripts/result_meanings.py).
  for (const column of Object.keys(result.chartSpec?.units ?? {})) measures.add(column);
  for (const [column, meaning] of Object.entries(result.chartSpec?.fieldMeanings ?? {})) {
    if (meaning.kind === "MEASURE") measures.add(column);
  }
  return new Set([...measures].filter((column) => result.columns.includes(column)));
}

/** 시계열 계획의 기간 버킷 컬럼(컬럼 이름이 아니라 연산으로 판단). 답 화면과 대시보드 카드가 같이 쓴다. */
export function timeColumn(plan: AnalysisPlanRecord, result: Pick<AnalysisResultRecord, "columns">): string | null {
  for (const operation of [...plan.operations].reverse()) {
    const declared = operation.parameters.timeColumn;
    if (MODEL_WRITTEN.has(operation.operation) && typeof declared === "string" && result.columns.includes(declared)) return declared;
    const fields = operation.parameters.fields;
    const timed = operation.operation === "timeseries" || (["group_by", "compare"].includes(operation.operation) && operation.parameters.bucket != null);
    if (timed && Array.isArray(fields) && typeof fields[0] === "string" && result.columns.includes(fields[0])) return fields[0];
  }
  return null;
}

/** 컬럼별 표시 이름: 결과의 것, 없으면 차트의 것, 없으면 컬럼 이름. */
export function columnLabel(result: AnalysisResultRecord, column: string): string {
  return ownValue(result.columnLabels, column) || ownValue(result.chartSpec?.fieldLabels, column) || column;
}

/** 보여 줄 숫자: 0~1 비율(FRACTION)은 100을 곱해 %로 읽는다. 결과 값 자체는 바꾸지 않는다. */
export function shownMeasure(value: number, scale: RateScale | undefined): number {
  return scale === "FRACTION" ? value * 100 : value;
}

/** 단위를 붙인 집계 숫자(숫자 자체는 `formatMetric`의 규칙). */
export function formatMeasure(value: number, unit: string | undefined, locale: AppLocale): string {
  const text = formatMetric(value, locale);
  return unit ? `${text}${unitSuffix(unit)}` : text;
}

/** 숫자 바로 뒤에 붙는 ASCII 단위(비율과 비율의 차이). */
const ATTACHED_UNITS = new Set(["%", "%p"]);

/**
 * 숫자 뒤에 오는 단위 글(값 서식과 차트 축 눈금이 같이 쓴다). 원이나 개 같은 단위 단어와 %·%p는 숫자 바로 뒤에 붙고,
 * KRW나 kg 같은 코드는 한 칸 띄운다.
 */
export function unitSuffix(unit: string): string {
  return /^[\x20-\x7e]+$/.test(unit) && !ATTACHED_UNITS.has(unit) ? ` ${unit}` : unit;
}

/** 시간 값 텍스트: YYYY, YYYY-MM, YYYY-MM-DD, 그 뒤에 공백이나 T와 HH[:MM[:SS[.fff]]](DB의 날짜·시각 값 포함). */
const TIME_TEXT = /^(\d{4})(?:-(\d{2})(?:-(\d{2})(?:[ T](\d{2})(?::(\d{2})(?::(\d{2})(?:\.(\d+))?)?)?)?)?)?$/;

/** 시간 라벨이 보여 주는 가장 작은 단위. */
export type TimePrecision = "year" | "month" | "day" | "hour" | "minute" | "second";
const PRECISIONS: TimePrecision[] = ["year", "month", "day", "hour", "minute", "second"];

type TimeParts = {
  year: number; month: number; day: number; hour: number; minute: number; second: number;
  /** 값이 쓰인 단위(0인 시·분·초 제외). */
  precision: TimePrecision;
  /** 숨기면 값이 달라지는 가장 작은 단위. 계획이 준 precision이 이보다 굵어도 이 단위까지는 보인다. */
  needed: TimePrecision;
};

/**
 * 시간 값 텍스트의 부분과 그 값 자체가 필요로 하는 단위(0인 시·분·초는 단위로 치지 않는다).
 * 시간 값이 아니거나 0이 아닌 초 미만 값이 있으면(보이면 잃는다) null.
 */
function timeParts(value: string): TimeParts | null {
  const match = TIME_TEXT.exec(value);
  if (!match) return null;
  const [, year, month, day, hour, minute, second, fraction] = match;
  if (fraction && /[1-9]/.test(fraction)) return null;
  const parts = {
    year: Number(year), month: month ? Number(month) : 1, day: day ? Number(day) : 1,
    hour: Number(hour ?? 0), minute: Number(minute ?? 0), second: Number(second ?? 0),
  };
  if (parts.month < 1 || parts.month > 12 || parts.day < 1 || parts.day > 31 || parts.hour > 23 || parts.minute > 59 || parts.second > 59) return null;
  const precision: TimePrecision = parts.second ? "second" : parts.minute ? "minute" : parts.hour ? "hour" : day ? "day" : month ? "month" : "year";
  // 숨기면 값이 달라지는 가장 작은 단위(1일, 1월, 0시·분·초는 숨겨도 잃지 않는다).
  const needed: TimePrecision = parts.second ? "second" : parts.minute ? "minute" : parts.hour ? "hour" : parts.day !== 1 ? "day" : parts.month !== 1 ? "month" : "year";
  return { ...parts, precision, needed };
}

/**
 * 한 컬럼의 시간 라벨 단위: 값마다 쓰인 단위 중 가장 작은 것. 자정뿐인 날짜·시각은 날짜로 보인다.
 * 값이 모두 1일이어도 월로 줄이지 않는다: 1일이라는 것은 그 행이 한 달의 집계라는 근거가 아니다(매월 1일의 청구일 등).
 * 월·연으로 줄이는 것은 계획이 기간 단위를 줄 때만 `formatTimeLabel`의 precision으로 한다.
 * 빠진 값은 건너뛰고, 시간 값이 아닌 텍스트가 하나라도 있으면 null.
 */
export function timeLabelPrecision(values: unknown[]): TimePrecision | null {
  const parsed: TimeParts[] = [];
  for (const value of values) {
    if (value === null || value === undefined || value === "") continue;
    const parts = typeof value === "string" ? timeParts(value) : null;
    if (!parts) return null;
    parsed.push(parts);
  }
  if (parsed.length === 0) return null;
  return parsed.reduce<TimePrecision>((finest, parts) => PRECISIONS.indexOf(parts.precision) > PRECISIONS.indexOf(finest) ? parts.precision : finest, "year");
}

/**
 * 날짜로 보일 컬럼과 그 라벨 단위(차트와 표가 같은 규칙을 쓴다): 계획의 시간 컬럼, 그리고 모든 값이 연-월-일
 * 날짜(시각이 붙을 수 있음)인 컬럼(계획이 없는 대시보드 카드도 같다). "2026"이나 "2027-03" 같은 짧은 텍스트는
 * 코드나 이름일 수 있어 계획이 시간 컬럼이라고 할 때만 날짜로 본다.
 */
export function timeLabelColumns(columns: string[], rows: Record<string, unknown>[], timeField: string | null): Map<string, TimePrecision> {
  const found = new Map<string, TimePrecision>();
  for (const column of columns) {
    const values = rows.map((row) => row[column]);
    const fullDates = values.every((value) => value === null || value === undefined || value === "" || (typeof value === "string" && FULL_DATE.test(value)));
    if (column !== timeField && !fullDates) continue;
    const precision = timeLabelPrecision(values);
    if (precision) found.set(column, precision);
  }
  return found;
}

const FULL_DATE = /^\d{4}-\d{2}-\d{2}/;

/** 결과 의미의 시간 단위 -> 라벨 단위. 분기·주는 그 첫날을 말로 쓴다(`formatTimeLabel`의 grain). */
const GRAIN_PRECISIONS: Record<TimeGrain, TimePrecision> = {
  YEAR: "year", QUARTER: "month", MONTH: "month", WEEK: "day", DAY: "day", HOUR: "hour", MINUTE: "minute", INSTANT: "second",
};

/** 결과를 보여 주는 컬럼 규칙 하나(차트, 답의 표, 대시보드 카드가 같이 쓴다). */
export type ColumnDisplay = {
  /** 예전 결과에서만: 계획의 시간 컬럼(값 하나씩 날짜로 읽는다). 의미가 있으면 null. */
  time: string | null;
  /** 날짜로 보일 컬럼과 그 라벨 단위. */
  times: Map<string, TimePrecision>;
  /** 분기·주처럼 단위 자체를 말로 쓰는 컬럼. */
  grains: Map<string, TimeGrain>;
  /** 비율 컬럼의 척도(0~1은 보일 때 100을 곱한다). */
  scales: Map<string, RateScale>;
  /** 시각·요일·월 번호 같은 주기 컬럼. 숫자여도 측정값이 아니다(천 단위 묶음·단위 없음). */
  cycles: Set<string>;
  /** 저장된 값의 뜻이 적힌 컬럼(F → 여자). 숫자 코드여도 측정값이 아니다. */
  codes: Map<string, Record<string, string>>;
};

/**
 * 결과 컬럼의 표시 규칙. sidecar가 정한 결과 의미(`fieldMeanings`, scripts/result_meanings.py)가 있으면 그것만 쓴다:
 * 화면은 값 모양을 다시 추측하지 않는다. 의미를 기록하기 전의 결과·카드만 예전 규칙(계획의 시간 컬럼과 연-월-일
 * 컬럼, `timeLabelColumns`)을 쓴다. 이 규칙은 sidecar가 의미를 정할 때 쓰는 근거(계획의 시간 컬럼, 날짜 값)와 같다.
 */
export function columnDisplay(
  source: { columns: string[]; rows: Record<string, unknown>[]; fieldMeanings?: Record<string, FieldMeaning> },
  planTimeField: string | null,
): ColumnDisplay {
  const meanings = source.fieldMeanings;
  if (!meanings) {
    return { time: planTimeField, times: timeLabelColumns(source.columns, source.rows, planTimeField), grains: new Map(), scales: new Map(), cycles: new Set(), codes: new Map() };
  }
  const display: ColumnDisplay = { time: null, times: new Map(), grains: new Map(), scales: new Map(), cycles: new Set(), codes: new Map() };
  for (const [column, meaning] of Object.entries(meanings)) {
    if (meaning.kind === "TIME" && meaning.grain) {
      display.times.set(column, GRAIN_PRECISIONS[meaning.grain]);
      display.grains.set(column, meaning.grain);
    }
    if (meaning.kind === "CYCLE") display.cycles.add(column);
    if (meaning.kind === "MEASURE") display.scales.set(column, meaning.scale);
    if (meaning.kind === "CODE") display.codes.set(column, meaning.values);
  }
  return display;
}

/**
 * 메타데이터의 "저장된 값"과 맞춰 볼 글(sidecar result_meanings.code_text와 같은 규칙, tests/fixtures/contracts/value-codes.json).
 * 숫자는 지수 없이 쓴 십진수다: 두 언어 모두 실수를 같은 값으로 되돌아오는 가장 짧은 숫자들로 쓰므로 지수 표기만 풀면 같은 글이다.
 */
export function codeKey(value: unknown): string | null {
  if (typeof value === "string") return value.replace(/^ +| +$/g, "");
  if (typeof value === "boolean") return String(value);
  return typeof value === "number" && Number.isFinite(value) ? plainNumber(value) : null;
}

/** 지수 표기를 푼 숫자 글: 1e-7 → "0.0000001", 1.5e21 → "1500000000000000000000". */
function plainNumber(value: number): string {
  const [digits, exponent] = String(value).split("e");
  if (exponent === undefined) return digits;
  const sign = digits.startsWith("-") ? "-" : "";
  const [whole, fraction = ""] = digits.replace("-", "").split(".");
  const point = whole.length + Number(exponent);
  const all = whole + fraction;
  if (point <= 0) return `${sign}0.${"0".repeat(-point)}${all}`;
  return point >= all.length ? `${sign}${all.padEnd(point, "0")}` : `${sign}${all.slice(0, point)}.${all.slice(point)}`;
}

/** 값 하나의 뜻(메타데이터에 적힌 값만). */
export function codeText(value: unknown, names: Record<string, string> | undefined): string | null {
  const key = names ? codeKey(value) : null;
  return key === null ? null : ownValue(names, key) ?? null;
}

/**
 * 측정값 컬럼에서 시간·주기·코드 컬럼을 뺀다. 값이 숫자라는 것(연도 2026, 시각 13, 코드 1)은 측정값이라는 근거가 아니다:
 * 결과 의미가 시간이나 주기, 코드라고 한 컬럼은 천 단위 묶음과 단위 없이 보인다.
 */
export function withoutTimed(measures: Set<string>, display: Pick<ColumnDisplay, "times" | "cycles"> & Partial<Pick<ColumnDisplay, "codes">>): Set<string> {
  return new Set([...measures].filter((column) => !display.times.has(column) && !display.cycles.has(column) && !display.codes?.has(column)));
}

/** 시간 컬럼의 값 하나를 그 컬럼 단위의 글로. 연 단위 컬럼의 연도 숫자(2026)도 연도다. 그 밖의 값은 null. */
export function timeCellText(value: unknown, locale: AppLocale, precision: TimePrecision, grain?: TimeGrain): string | null {
  if (typeof value === "string") return formatTimeLabel(value, locale, precision, grain);
  if (typeof value === "number" && grain === "YEAR" && Number.isInteger(value) && value >= 1 && value <= 9999) {
    return formatTimeLabel(String(value).padStart(4, "0"), locale, precision, grain);
  }
  return null;
}

/**
 * 시간 값 텍스트를 locale의 말로. 그 밖은 그대로. `precision`이 없으면 그 값 자체가 필요로 하는 단위로 보인다
 * (자정뿐인 날짜·시각은 날짜만). 컬럼 전체의 단위는 `columnDisplay`로 정한다. `grain`이 분기면 분기 첫날을 "2026년 2분기",
 * 주면 "… 주"로 쓴다(답 문장 scripts/result_meanings.py `time_text`와 같은 말).
 */
export function formatTimeLabel(value: string, locale: AppLocale, precision?: TimePrecision, grain?: TimeGrain): string {
  const parts = timeParts(value);
  if (!parts) return value;
  const date = new Date(Date.UTC(parts.year, parts.month - 1, parts.day, parts.hour, parts.minute, parts.second));
  if (Number.isNaN(date.getTime())) return value;
  // 컬럼 단위가 이 값에 필요한 단위보다 굵으면 값을 잃지 않도록 값의 단위를 쓴다.
  const level = Math.max(PRECISIONS.indexOf(precision ?? parts.precision), PRECISIONS.indexOf(parts.needed));
  const options: Intl.DateTimeFormatOptions = { timeZone: "UTC", year: "numeric" };
  if (level >= 1) options.month = locale === "ko" ? "long" : "short";
  if (level >= 2) options.day = "numeric";
  if (level >= 3) { options.hour = "2-digit"; options.hourCycle = "h23"; }
  if (level >= 4) options.minute = "2-digit";
  if (level >= 5) options.second = "2-digit";
  if (grain === "QUARTER" && level === 1 && [1, 4, 7, 10].includes(parts.month)) {
    const quarter = (parts.month - 1) / 3 + 1;
    return locale === "ko" ? `${parts.year}년 ${quarter}분기` : `${parts.year} Q${quarter}`;
  }
  const text = new Intl.DateTimeFormat(localeTag(locale), options).format(date);
  if (grain === "WEEK" && level === 2) return locale === "ko" ? `${text} 주` : `Week of ${text}`;
  return text;
}

/**
 * 보이는 표 셀 하나: 뜻이 적힌 코드는 그 뜻으로, 측정값은 단위와 함께 묶고, 시간 컬럼은 날짜로, 나머지는 저장된 그대로.
 * `times`·`grains`·`scales`(`columnDisplay`)가 있으면 그 컬럼은 컬럼 단위로 같은 모양의 날짜, 0~1 비율은 %가 된다.
 */
export function formatResultCell(
  value: unknown,
  column: string,
  context: {
    measures: Set<string>; time: string | null; units: Record<string, string>;
    times?: Map<string, TimePrecision>; grains?: Map<string, TimeGrain>; scales?: Map<string, RateScale>;
    codes?: Map<string, Record<string, string>>;
  },
  locale: AppLocale,
): unknown {
  const named = codeText(value, context.codes?.get(column));
  if (named !== null) return named;
  if (typeof value === "number" && Number.isFinite(value) && context.measures.has(column)) {
    return formatMeasure(shownMeasure(value, context.scales?.get(column)), context.units[column], locale);
  }
  const precision = context.times?.get(column);
  const timed = precision ? timeCellText(value, locale, precision, context.grains?.get(column)) : null;
  if (timed !== null) return timed;
  if (typeof value === "string" && column === context.time) return formatTimeLabel(value, locale);
  return value;
}

/** 결과 차트의 컬럼별 단위(sidecar가 답의 단위를 거기에 넣는다). */
export function resultUnits(spec: ChartSpec | null | undefined): Record<string, string> {
  return spec?.units ?? {};
}
