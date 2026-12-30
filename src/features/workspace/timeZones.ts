import { desktop } from "../../lib/desktop";
import type { ColumnMetadata, ColumnMetadataInput, DataSource, ObservedColumn, WorkspaceState } from "../../types/domain";
import { getErrorMessage } from "./workspaceUtils";
import { ownValue } from "../../lib/ownValue";

/**
 * 시간 컬럼 값의 저장 방식(ColumnMetadata.timeZone, tests/fixtures/contracts/column-time-zone.json):
 * "UTC", "LOCAL" 또는 "+09:00" 같은 offset. ""는 말하지 않음이며 planner는 현지 시각으로 읽는다.
 * 타입이 시간대를 담는 컬럼(timestamptz, datetimeoffset, BigQuery TIMESTAMP)은 그것을 따르며 선택이 필요 없다.
 */
export type TimeZoneChoice = "" | "UTC" | "LOCAL" | "OFFSET";

/**
 * "TIME": 시간대 없는 날짜·시간 컬럼, "DECLARED": 타입이 시간대를 담음, null: 날짜·시간 컬럼이 아님.
 * BigQuery의 TIMESTAMP는 절대 시각(UTC)이고 시간대 없는 값은 DATETIME이다(`provider`가 그 구분을 정한다).
 */
export function timeColumnKind(dataType: string | null | undefined, observed?: ObservedColumn, provider?: string): "TIME" | "DECLARED" | null {
  const types = [dataType, observed?.type].map((value) => (value ?? "").toLowerCase());
  if (types.some((type) => type.includes("timestamptz") || type.includes("with time zone") || type.includes("datetimeoffset"))) return "DECLARED";
  if (provider === "BIGQUERY" && (dataType ?? "").trim().toLowerCase() === "timestamp") return "DECLARED";
  return types.some((type) => type.includes("timestamp") || type.includes("datetime")) ? "TIME" : null;
}

/** 데스크톱이 저장할 때 적용하는 것과 같은 규칙: trim, 대문자화, UTC/LOCAL 또는 최대 14:00의 ±HH:MM. */
export function normalizeTimeZone(value: string): string | null {
  const zone = value.trim().toUpperCase();
  if (zone === "" || zone === "UTC" || zone === "LOCAL") return zone;
  const offset = zone.match(/^[+-](\d{2}):(\d{2})$/);
  return offset && Number(offset[1]) <= 14 && Number(offset[2]) < 60 ? zone : null;
}

/** 저장된 시간대에 대한 select 선택과 offset 텍스트. */
export function splitTimeZone(zone: string | undefined): { choice: TimeZoneChoice; offset: string } {
  if (!zone) return { choice: "", offset: "" };
  if (zone === "UTC" || zone === "LOCAL") return { choice: zone, offset: "" };
  return { choice: "OFFSET", offset: zone };
}

/** 선택에 대해 저장할 시간대. offset이 유효하지 않으면 null. */
export function joinTimeZone(choice: TimeZoneChoice, offset: string): string | null {
  if (choice !== "OFFSET") return choice;
  const zone = normalizeTimeZone(offset);
  return zone && /^[+-]/.test(zone) ? zone : null;
}

/** 아직 시간대가 없는 소스의 날짜·시간 컬럼. */
export function unzonedTimeColumns(source: DataSource, observed: Record<string, ObservedColumn> = {}): string[] {
  return source.schema.fields
    .filter((field) => timeColumnKind(field.dataType, ownValue(observed, field.name), source.provider) === "TIME")
    .filter((field) => !source.columnMetadata.find((item) => item.fieldName === field.name)?.timeZone)
    .map((field) => field.name);
}

/** 시간대만 바꾼 갱신으로서의 컬럼 저장 메타데이터(나머지는 모두 유지). */
export function withTimeZone(fieldName: string, current: ColumnMetadata | undefined, timeZone: string): ColumnMetadataInput {
  return {
    fieldName, semanticType: current?.semanticType ?? null, unit: current?.unit ?? "", description: current?.description ?? "",
    valueMeanings: current?.valueMeanings ?? [], rule: current?.rule ?? "",
    ...(current?.storedAs ? { storedAs: current.storedAs } : {}),
    ...(timeZone ? { timeZone } : {}),
  };
}

/** 소스 전체 선택을 보여 주기 위한, 소스의 날짜 컬럼들이 공유하는 시간대. 설정이 없거나 다르면 "". */
export function sharedTimeZone(source: DataSource, observed: Record<string, ObservedColumn> = {}): string {
  const zones = new Set(source.schema.fields
    .filter((field) => timeColumnKind(field.dataType, ownValue(observed, field.name), source.provider) === "TIME")
    .map((field) => source.columnMetadata.find((item) => item.fieldName === field.name)?.timeZone ?? ""));
  return zones.size === 1 ? [...zones][0] : "";
}

/** 중간에 멈춘 저장: `state`는 이미 저장한 컬럼을 담으며(없으면 null), 오류 전에 보여 준다. */
export class PartialTimeZoneSave extends Error {
  constructor(readonly cause: unknown, readonly state: WorkspaceState | null) {
    super(getErrorMessage(cause));
  }
}

/**
 * 주어진 컬럼에 시간대 하나를 저장한다. 각 컬럼의 나머지 메타데이터를 유지한 채 컬럼마다 데스크톱 호출 하나.
 * 마지막 상태를 돌려준다(저장할 것이 없었으면 null). 데스크톱은 저장한 각 컬럼을 사용자 것으로 표시한다.
 * rollback은 없다: 호출이 실패하면 PartialTimeZoneSave가 저장한 뒤의 상태를 담으므로,
 * 호출부가 그것을 보여 주고 다시 시도는 아직 시간대가 없는 컬럼만 대상으로 한다.
 */
export async function applyTimeZone(targets: Array<{ source: DataSource; fields: string[] }>, timeZone: string): Promise<WorkspaceState | null> {
  let state: WorkspaceState | null = null;
  try {
    for (const { source, fields } of targets) {
      for (const fieldName of fields) {
        const current = source.columnMetadata.find((item) => item.fieldName === fieldName);
        state = await desktop.updateColumnMetadata(source.id, withTimeZone(fieldName, current, timeZone));
      }
    }
  } catch (error) {
    throw new PartialTimeZoneSave(error, state);
  }
  return state;
}

/** 설정의 "기준 시간대"에서 고르는 UTC offset(실제 쓰이는 시간대의 offset, 서쪽부터). 저장 형식은 "+09:00". */
export const USER_TIME_ZONE_OFFSETS: string[] = [
  "-12:00", "-11:00", "-10:00", "-09:30", "-09:00", "-08:00", "-07:00", "-06:00", "-05:00", "-04:00", "-03:30", "-03:00", "-02:00", "-01:00",
  "+00:00", "+01:00", "+02:00", "+03:00", "+03:30", "+04:00", "+04:30", "+05:00", "+05:30", "+05:45", "+06:00", "+06:30", "+07:00", "+08:00",
  "+08:45", "+09:00", "+09:30", "+10:00", "+10:30", "+11:00", "+12:00", "+12:45", "+13:00", "+14:00",
];
