import type { AppLocale } from "../types/domain";

/**
 * 모든 view가 공유하는 값 표시 규칙(ui-foundation §9.4): locale 날짜와
 * 개수, 바이트 단위, 빠진 값은 "—" 하나.
 */
export const NULL_DISPLAY = "—";

const localeTags: Record<AppLocale, string> = { en: "en-US", ko: "ko-KR" };

export function localeTag(locale: AppLocale): string {
  return localeTags[locale];
}

/** UI가 계산한 개수와 측정값(행 수, 페이지 범위). */
export function formatCount(value: number, locale: AppLocale): string {
  return value.toLocaleString(localeTag(locale));
}

/** 소수 둘째 자리로는 0으로 보이는 값의 경계와 그때 남기는 유효숫자 수. 답 문장(scripts/answer_text.py `_number`)과 같은 규칙이다. */
const SMALL_NUMBER = 0.005;
const SMALL_NUMBER_DIGITS = 3;

/** 분석 지표 값. 소수 둘째 자리까지, 그보다 작아 0으로 보일 값은 유효숫자 세 자리까지 보인다. */
export function formatMetric(value: number, locale: AppLocale): string {
  return value.toLocaleString(localeTag(locale), value !== 0 && Math.abs(value) < SMALL_NUMBER
    ? { maximumSignificantDigits: SMALL_NUMBER_DIGITS }
    : { maximumFractionDigits: 2 });
}

/** locale 날짜와 시간으로 보여 주는 ISO timestamp. parse할 수 없으면 null. */
export function formatDateTime(iso: string | null | undefined, locale: AppLocale): string | null {
  if (!iso) return null;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return null;
  return date.toLocaleString(localeTag(locale), { dateStyle: "medium", timeStyle: "short" });
}

export function formatBytes(bytes: number | null | undefined, locale: AppLocale): string | null {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes < 0) return null;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const digits = unit === 0 ? 0 : value < 10 ? 1 : 0;
  return `${value.toLocaleString(localeTag(locale), { maximumFractionDigits: digits })} ${units[unit]}`;
}

/**
 * 결과와 미리 보기 값의 셀 텍스트. 데이터 값은 저장된 그대로 보여 주므로
 * (천 단위 묶음 없음) 식별자와 연도가 바뀌지 않는다. 빠진 값은
 * "—"가 된다.
 */
export function displayValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return NULL_DISPLAY;
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return NULL_DISPLAY;
  }
}

export function isMissingValue(value: unknown): boolean {
  return value === null || value === undefined || value === "";
}
