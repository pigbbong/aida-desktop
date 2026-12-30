import { localeTag } from "../../lib/format";
import type { AnalysisPlanningRecord, AppliedPeriod, AppLocale } from "../../types/domain";
import type { Copy } from "./i18n";

/**
 * AIDA가 질의의 기간 참조에서 계산해 적용한 기간(`planning.sqlChecks.definitions.periods`)을 답 아래 한 줄씩으로.
 * 기간은 사용자 현지 시각의 [start, end)다. 하루 단위로 떨어지면 끝 날짜를 포함하는 날짜 범위로, 아니면 시각 범위로
 * 쓴다. 상대 기간("이번 달", "최근 7일")은 그 이름과 실제 범위를 함께 쓰고, 기준 시각 줄을 더한다.
 * 예전 실행과 기간 참조가 없는 질의에는 기록이 없어 아무것도 보이지 않는다.
 */
export function appliedPeriodLines(planning: AnalysisPlanningRecord | null | undefined, locale: AppLocale, copy: Copy): string[] {
  const periods = planning?.sqlChecks?.definitions?.periods;
  const lines = periodLines(periods, locale, copy);
  const hasRelative = Array.isArray(periods) && periods.some((period) => typeof period?.relative === "string");
  const asOf = hasRelative ? localMoment(planning?.requestedAt) : null;
  if (asOf) lines.push(copy.requestedAtLine(momentText(asOf, locale)));
  return lines;
}

/** 기간 기록 목록을 한 줄씩으로(대시보드 카드도 쓴다). 형식이 맞지 않는 기록과 같은 줄은 건너뛴다. */
export function periodLines(periods: unknown, locale: AppLocale, copy: Copy): string[] {
  return periodEntries(periods, locale, copy).map((entry) => entry.line);
}

/**
 * 기간 기록 하나: 같은 기간인지 가리는 `key`(실제 시작·끝, 비교 기간은 연산자와 값), 이름 없는 범위 글, 상대 기간 이름, 기준 컬럼,
 * 이들을 모두 적은 한 줄. 화면 글자가 아니라 `key`로 비교해야 "지난달"과 날짜로 적은 같은 기간이 하나로 읽힌다.
 */
export type PeriodEntry = { key: string; range: string; name: string | null; field: string; line: string };

export function periodEntries(periods: unknown, locale: AppLocale, copy: Copy): PeriodEntry[] {
  if (!Array.isArray(periods)) return [];
  const entries: PeriodEntry[] = [];
  for (const period of periods as Partial<AppliedPeriod>[]) {
    const parts = periodParts(period, locale, copy);
    if (!parts) continue;
    const field = fieldLabel(String(period.field ?? ""));
    const line = copy.appliedPeriod(named(parts, copy), field);
    if (!entries.some((entry) => entry.line === line)) entries.push({ ...parts, field, line });
  }
  return entries;
}

/** 기간 기록 하나의 범위 글(상대 기간이면 이름과 함께, 비교로 쓴 기간이면 "…까지"·"… 제외" 같은 글). 형식이 맞지 않으면 null. */
export function periodText(period: Partial<AppliedPeriod> | null | undefined, locale: AppLocale, copy: Copy): string | null {
  const parts = periodParts(period, locale, copy);
  return parts ? named(parts, copy) : null;
}

const named = (parts: { range: string; name: string | null }, copy: Copy): string =>
  parts.name ? copy.relativePeriodRange(parts.name, parts.range) : parts.range;

function periodParts(period: Partial<AppliedPeriod> | null | undefined, locale: AppLocale, copy: Copy): Pick<PeriodEntry, "key" | "range" | "name"> | null {
  if (period?.comparison) {
    const text = comparisonText(period.comparison, locale, copy);
    return text ? { key: `${period.comparison.operator}|${period.comparison.value}`, range: text, name: null } : null;
  }
  const start = localMoment(period?.start);
  const end = localMoment(period?.end);
  if (!start || !end || end <= start) return null;
  const name = typeof period?.relative === "string" ? relativeName(period.relative, copy) : null;
  return { key: `${start.getTime()}~${end.getTime()}`, range: periodRange(start, end, locale, copy), name };
}

/** 상대 기간 토큰의 사용자 언어 이름("이번 달", "최근 7일"). 모르는 토큰이면 null(범위만 보인다). */
export function relativeName(token: string, copy: Copy): string | null {
  const named = copy.relativePeriodNames[token as keyof Copy["relativePeriodNames"]];
  if (named) return named;
  const length = /^last_(\d+)_(days|hours|months)$/.exec(token);
  return length ? copy.lastPeriod(Number(length[1]), length[2] as "days" | "hours" | "months") : null;
}

function momentText(moment: Date, locale: AppLocale): string {
  return new Intl.DateTimeFormat(localeTag(locale), { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" }).format(moment);
}

/**
 * 비교로 쓴 기간의 글: 비교한 값을 그 정밀도(연·월·일·시·분)대로 쓰고 연산자의 뜻을 붙인다("2021. 12. 31.까지", "2026. 10. 3. 제외",
 * "정확히 2026. 10. 3. 오후 3:00"). 경계를 계산해 다시 쓰지 않는다: 값이 사용자가 말한 기준이다(sidecar `sql_periods`, 단위 값은 그 단위 전체).
 * 연산자나 값을 읽을 수 없으면 null(줄을 만들지 않는다).
 */
function comparisonText(comparison: NonNullable<AppliedPeriod["comparison"]>, locale: AppLocale, copy: Copy): string | null {
  // 저장된 기록이라 모르는 연산자가 올 수 있다: 없으면 줄을 만들지 않는다.
  const phrase = (copy.periodComparison as Partial<Record<string, (value: string) => string>>)[comparison.operator];
  const value = comparisonValue(comparison.value, locale, copy);
  return phrase && value ? phrase(value) : null;
}

/**
 * 비교 값("2021", "2021-12", "2021-12-31", "2021-12-31T15", "2021-12-31T15:00", "2021-12-31T15:00:30")을 그 정밀도대로 사용자 형식으로
 * (sidecar `sql_periods`의 값 글과 같은 문법). 시까지만 적은 값은 그 한 시간 전체라 단위임을 드러낸다("오후 3시대"):
 * 분까지 적은 한 시점("오후 3:00")과 다르다. 초를 적은 값은 초까지 쓴다.
 */
function comparisonValue(text: string, locale: AppLocale, copy: Copy): string | null {
  const match = /^(\d{4})(?:-(\d{2})(?:-(\d{2})(?:[T ](\d{2})(?::(\d{2})(?::(\d{2}))?)?)?)?)?$/.exec(text.trim());
  if (!match) return null;
  const [, year, month, day, hour, minute, second] = match;
  const moment = new Date(Date.UTC(Number(year), Number(month ?? 1) - 1, Number(day ?? 1), Number(hour ?? 0), Number(minute ?? 0), Number(second ?? 0)));
  const options: Intl.DateTimeFormatOptions = second !== undefined ? { dateStyle: "medium", timeStyle: "medium" }
    : minute !== undefined ? { dateStyle: "medium", timeStyle: "short" }
      : hour !== undefined ? { year: "numeric", month: "short", day: "numeric", hour: "numeric" }
        : day !== undefined ? { dateStyle: "medium" }
          : month !== undefined ? { year: "numeric", month: "long" }
            : { year: "numeric" };
  const formatted = new Intl.DateTimeFormat(localeTag(locale), { ...options, timeZone: "UTC" }).format(moment);
  return hour !== undefined && minute === undefined ? copy.periodHourUnit(formatted) : formatted;
}

/** "2026-10-01T00:00" 같은 현지 시각을 시간대 없이 읽는다(UTC 달력에 그대로 두고 UTC로 포맷한다). */
function localMoment(text: unknown): Date | null {
  const match = typeof text === "string" ? /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(text) : null;
  if (!match) return null;
  const [, year, month, day, hour, minute] = match.map(Number);
  return new Date(Date.UTC(year, month - 1, day, hour, minute));
}

function periodRange(start: Date, end: Date, locale: AppLocale, copy: Copy): string {
  const midnight = (moment: Date) => moment.getUTCHours() === 0 && moment.getUTCMinutes() === 0;
  if (midnight(start) && midnight(end)) {
    const date = new Intl.DateTimeFormat(localeTag(locale), { dateStyle: "medium", timeZone: "UTC" });
    const last = new Date(end.getTime() - 24 * 60 * 60 * 1000);
    return last.getTime() === start.getTime() ? date.format(start) : `${date.format(start)} ~ ${date.format(last)}`;
  }
  const moment = new Intl.DateTimeFormat(localeTag(locale), { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" });
  return `${moment.format(start)} ~ ${copy.appliedPeriodEndExcluded(moment.format(end))}`;
}

/**
 * 기준 필드를 사용자 용어로: 카탈로그 이름의 마지막 두 마디(`money_entries.completed_at`). 질의가 현지 시각으로 옮긴
 * 컬럼은 sidecar가 "<컬럼> (shifted to local time from <원본 필드>)"로 기록하므로 원본 필드를 보여 준다
 * (scripts/sql_planning.py `_traced`).
 */
export function fieldLabel(raw: string): string {
  const shifted = /\bfrom ([^()]+)\)\s*$/.exec(raw);
  const field = (shifted ? shifted[1] : raw.split(" (")[0]).trim();
  return field.split(".").slice(-2).join(".");
}
