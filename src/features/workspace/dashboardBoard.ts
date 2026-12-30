// 모니터링 대시보드의 판: 판 모양·자유 좌표 없이 카드 순서와 칸 크기만으로 놓는 규칙 격자(2026-12-19 칸 크기).
// 판은 가로 BOARD_COLUMNS(12)칸, 줄 높이가 고정된 격자다. 카드는 가로 칸 수 × 세로 줄 수의 블록이고, 순서대로 판 위에서부터 들어갈
// 수 있는 첫 자리(위 → 아래, 왼쪽 → 오른쪽)에 놓인다(packTiles): 앞 카드가 남긴 빈 자리는 뒤 카드가 맞으면 채운다. 사용자가 크기를
// 정하지 않은 카드는 종류로 정한다(숫자 하나는 3×2, 그 밖은 6×4). 만들기 창은 숫자 카드를 앞에 넣으므로 처음 판은 위에 숫자 줄,
// 아래에 차트 두 장씩이 된다. 편집은 카드 끌어 순서 바꾸기와 모서리 끌어 칸 크기 바꾸기다(저장: arrangeDashboardTiles).
import type { ChartPeriodKind, ChartSpec, DashboardTile, DashboardTileArrangeInput, DataSource, DataSourceProvider, ProjectChart, ProjectDashboard } from "../../types/domain";
import { ownValue } from "../../lib/ownValue";
import type { PeriodEntry } from "./appliedPeriods";

/** 판의 가로 칸 수(backend `DASHBOARD_GRID_COLUMNS`)와 카드 한 장의 세로 줄 상한(`DASHBOARD_TILE_MAX_ROWS`). */
export const BOARD_COLUMNS = 12;
export const MAX_TILE_ROWS = 12;
/** 좁은 판(보이는 폭이 NARROW_BOARD_PX 미만)의 칸 수: 카드의 가로 칸 수도 같은 몫으로 줄어 보인다(저장된 크기는 그대로). */
export const NARROW_COLUMNS = 6;
export const NARROW_BOARD_PX = 720;
/** 다른 카드보다 이만큼(분) 앞선 카드만 자기 기준 시각을 적는다. */
export const STALE_CARD_MINUTES = 60;

/** 데이터베이스에 연결하지 못한 카드의 실패 분류. 갱신한 카드가 모두 이 이유면 안내 제목이 "연결하지 못했습니다"다. */
export const SOURCE_UNREACHABLE = "SOURCE_UNREACHABLE";

/**
 * 갱신 때 닿지 못한 원본의 연결 종류: 판 위 안내가 무엇에 연결하지 못했는지 이 종류로 말한다(문구는 i18n ``unreachableSource``).
 * 연결 타입을 새로 붙이면(다른 클라우드 등) 종류와 문구를 함께 더한다. 표에 없는 provider는 데이터베이스다.
 */
export type ConnectionKind = "DATABASE" | "GOOGLE_CLOUD";
const CONNECTION_KINDS: Partial<Record<DataSourceProvider, ConnectionKind>> = { BIGQUERY: "GOOGLE_CLOUD", GCS: "GOOGLE_CLOUD" };

/** 카드가 읽는 소스(저장 계획, 없으면 카드 정의의 시작 테이블)의 연결 종류. 종류가 여럿이거나 소스 하나라도 찾지 못하면 데이터베이스다. */
export function connectionKindOf(tile: DashboardTile, sources: readonly DataSource[]): ConnectionKind {
  const ids = tile.plan?.sourceIds ?? (tile.definition ? [tile.definition.sourceId] : []);
  const kinds = new Set(ids.map((id): ConnectionKind => {
    const source = sources.find((item) => item.id === id);
    // 찾지 못한 소스는 연결 종류를 알 수 없다: 남은 소스만으로 정하지 않고 데이터베이스(예전 문구)로 둔다.
    return source ? CONNECTION_KINDS[source.provider] ?? "DATABASE" : "DATABASE";
  }));
  return kinds.size === 1 ? [...kinds][0]! : "DATABASE";
}

/** 카드 블록의 크기: 가로 칸 수와 세로 줄 수. */
export type Cells = { width: number; height: number };
/** 판에 놓인 카드 블록: 1부터 세는 시작 칸·줄(CSS grid line)과 보이는 크기. */
export type Placement = Cells & { column: number; row: number };

/**
 * 요청한 차트를 그릴 수 없어 표가 된 숫자 하나(끝이 없는 값의 게이지 등, `unavailableReason`이 있음)의 값 컬럼. 아니면 null.
 * 사용자가 그림을 원한 값 하나이므로 숫자 카드로 보인다. 처음부터 표로 받은 숫자 하나(주문 번호 하나 등)는 표 그대로다.
 */
export function singleValueColumn(spec: ChartSpec): string | null {
  if (spec.kind !== "table" || !spec.unavailableReason || spec.rows.length !== 1 || spec.columns.length !== 1) return null;
  const column = spec.columns[0];
  // 판의 배치와 제목이 카드를 그리기 전에 부른다: 저장된 행이 손상돼도(행이 객체가 아님) 오류 없이 표로 둔다. 그리는 자리의 보호가 그 카드만 안내로 바꾼다.
  const row: unknown = spec.rows[0];
  const value = typeof row === "object" && row !== null ? ownValue(row as Record<string, unknown>, column) : undefined;
  return typeof value === "number" ? column : null;
}

/** 숫자 하나를 보이는 카드(지표·게이지·값 하나인 표). */
export function isNumberCard(spec: ChartSpec): boolean {
  return spec.kind === "metric" || spec.kind === "gauge" || singleValueColumn(spec) !== null;
}

/** 카드 종류로 정한 기본 크기: 숫자 하나는 3칸 × 2줄, 그 밖(차트·표)은 6칸 × 4줄. */
export function defaultCells(spec: ChartSpec): Cells {
  return isNumberCard(spec) ? { width: 3, height: 2 } : { width: 6, height: 4 };
}

/** 카드가 읽히는 가장 작은 크기: 숫자 하나는 2칸 × 2줄, 차트·표는 3칸 × 3줄. 모서리를 끌어도 이보다 작아지지 않는다. */
export function minimumCells(spec: ChartSpec): Cells {
  return isNumberCard(spec) ? { width: 2, height: 2 } : { width: 3, height: 3 };
}

/** 크기를 카드 종류의 최소와 판의 상한 사이로. */
export function clampedCells(cells: Cells, spec: ChartSpec): Cells {
  const least = minimumCells(spec);
  const clamp = (value: number, low: number, high: number) => Math.min(high, Math.max(low, Math.round(value)));
  return { width: clamp(cells.width, least.width, BOARD_COLUMNS), height: clamp(cells.height, least.height, MAX_TILE_ROWS) };
}

/** 카드가 보이는 크기: 이번에 바꾼 크기, 사용자가 정한 크기, 없으면 종류로 정한 크기(가로·세로 따로). */
export function tileCells(tile: DashboardTile, changed?: Cells): Cells {
  const fallback = defaultCells(tile.chartSpec);
  return clampedCells(changed ?? { width: tile.width ?? fallback.width, height: tile.height ?? fallback.height }, tile.chartSpec);
}

/** 판의 칸 수가 `columns`일 때 보이는 가로 칸 수: 12칸 판에서의 몫과 같게(올림), 판보다 넓지 않게. */
export function shownWidth(width: number, columns: number): number {
  return Math.min(columns, Math.max(1, Math.ceil((width * columns) / BOARD_COLUMNS)));
}

/**
 * 카드 블록을 순서대로 판에 놓는다: 카드마다 위 줄부터, 같은 줄에서는 왼쪽부터 보며 블록이 겹치지 않고 들어가는 첫 자리에 둔다.
 * 그래서 앞 카드가 남긴 빈 자리를 뒤의 작은 카드가 채운다(넓은 카드는 아래로 간다). 같은 입력이면 늘 같은 배치다.
 */
export function packTiles(cells: readonly Cells[], columns: number = BOARD_COLUMNS): Placement[] {
  const taken: boolean[][] = [];
  const free = (row: number, column: number, width: number, height: number) => {
    for (let r = row; r < row + height; r += 1) {
      for (let c = column; c < column + width; c += 1) if (taken[r]?.[c]) return false;
    }
    return true;
  };
  return cells.map((size) => {
    const width = shownWidth(size.width, columns);
    const height = Math.max(1, size.height);
    for (let row = 0; ; row += 1) {
      for (let column = 0; column + width <= columns; column += 1) {
        if (!free(row, column, width, height)) continue;
        for (let r = row; r < row + height; r += 1) {
          taken[r] ??= [];
          for (let c = column; c < column + width; c += 1) taken[r][c] = true;
        }
        return { column: column + 1, row: row + 1, width, height };
      }
    }
  });
}

/** 모서리를 끈 거리(보이는 칸·줄 단위, 소수)로 정한 새 크기: 끌기 전 크기에 가장 가까운 칸 수를 더하고 최소·상한 사이로. */
export function cellsAfterDrag(start: Cells, columnsMoved: number, rowsMoved: number, spec: ChartSpec): Cells {
  return clampedCells({ width: start.width + columnsMoved, height: start.height + rowsMoved }, spec);
}

/** `from` 자리의 카드를 `to` 자리로 옮긴 순서. 범위 밖이면 그대로. */
export function moved<T>(items: readonly T[], from: number, to: number): T[] {
  if (from < 0 || from >= items.length || to < 0 || to >= items.length || from === to) return [...items];
  const next = [...items];
  const [item] = next.splice(from, 1);
  next.splice(to, 0, item);
  return next;
}

/** 저장 요청: 지금 순서와, 카드마다 사용자가 정한 칸 크기(정하지 않았으면 null). `changed`는 이번에 바꾼 크기. */
export function arrangement(tiles: readonly DashboardTile[], changed: Readonly<Record<string, Cells>> = {}): DashboardTileArrangeInput[] {
  return tiles.map((tile) => {
    const cells = changed[tile.id];
    return { tileId: tile.id, width: cells?.width ?? tile.width ?? null, height: cells?.height ?? tile.height ?? null };
  });
}

/** 결과 화면의 "모양 편집"처럼 모양을 바꿀 수 있는 카드 차트인지(표, 숫자 카드, 요청한 모양으로 그리지 못한 것은 아니다). */
export function hasChartLook(spec: ChartSpec): boolean {
  return spec.kind !== "table" && spec.kind !== "metric" && !spec.unavailableReason;
}

/**
 * 사용자가 누른 "갱신"의 실패: 요청 자체가 실패했거나(requestFailed), 연결하지 못했거나 오류로 갱신하지 못한 카드들(failures).
 * 화면은 갱신 직후 판 위에 한 번 알리고, 카드에는 적지 않는다(마지막 값은 그대로 보인다).
 */
export type RefreshProblem = { dashboardId: string; requestFailed: boolean; failures: DashboardTile[] };

/** 갱신을 마친 대시보드에서 갱신하지 못한 카드를 모은다. 모두 갱신했으면 null(안내 없음). */
export function refreshProblemOf(dashboard: ProjectDashboard): RefreshProblem | null {
  const failures = dashboard.tiles.filter((tile) => tile.refreshError);
  return failures.length > 0 ? { dashboardId: dashboard.id, requestFailed: false, failures } : null;
}

/** 결과의 기간 종류(예전 payload는 기간 없음으로). */
export function periodKindOf(chart: ProjectChart): ChartPeriodKind {
  return chart.periodKind ?? "NONE";
}

/** 만들기 창에서 고른 결과를 넣을 순서: 숫자 카드가 될 결과를 먼저, 그 안에서는 고른 순서. */
export function creationOrder(chosen: readonly ProjectChart[]): string[] {
  const numbers = chosen.filter((chart) => chart.chartKind === "metric" || chart.chartKind === "gauge");
  const others = chosen.filter((chart) => !numbers.includes(chart));
  return [...numbers, ...others].map((chart) => chart.runId);
}

/**
 * 대시보드 머리에 한 번 적을 공통 기간 줄: **모든** 카드에 있는 기간만 적는다(한 카드라도 다른 기간이거나 기간이 없으면 판 전체의
 * 기간이 아니다). 같은 기간인지는 실제 경계(`key`)로 보고, 상대 기간 이름과 기준 컬럼은 각각 모든 카드가 같을 때만 붙인다.
 */
export function commonPeriodLine(
  entriesByTile: readonly (readonly PeriodEntry[])[],
  copy: { relativePeriodRange: (name: string, range: string) => string; appliedPeriod: (range: string, field: string) => string; boardPeriod: (range: string) => string },
): string | null {
  const [first, ...rest] = entriesByTile;
  if (!first) return null;
  const keys = [...new Set(first.map((entry) => entry.key))].filter((key) => rest.every((entries) => entries.some((other) => other.key === key)));
  const lines = keys.map((key) => {
    const own = first.filter((entry) => entry.key === key);
    // 첫 카드의 이름·컬럼 중 모든 카드가 이 기간에 함께 쓴 것.
    const shared = (pick: (entry: PeriodEntry) => string | null) =>
      own.map(pick).find((value) => value !== null && entriesByTile.every((entries) => entries.some((other) => other.key === key && pick(other) === value)));
    const name = shared((entry) => entry.name);
    const field = shared((entry) => entry.field);
    const range = name ? copy.relativePeriodRange(name, own[0].range) : own[0].range;
    return field !== undefined && field !== null ? copy.appliedPeriod(range, field) : copy.boardPeriod(range);
  });
  return lines.length > 0 ? [...new Set(lines)].join(" · ") : null;
}

/** 카드 기준 시각이 가장 최근 카드보다 STALE_CARD_MINUTES 넘게 앞서는지(그때만 카드에 따로 적는다). */
export function staleSnapshot(snapshotAt: string, latest: string | undefined): boolean {
  const card = Date.parse(snapshotAt);
  const newest = latest ? Date.parse(latest) : Number.NaN;
  if (Number.isNaN(card) || Number.isNaN(newest)) return snapshotAt !== latest;
  return newest - card > STALE_CARD_MINUTES * 60 * 1000;
}
