import { useState, type CSSProperties, type KeyboardEvent, type PointerEvent as ReactPointerEvent } from "react";
import { CornerRightDown, DataTable, GripVertical, Menu, Pagination, type MenuItemSpec } from "../../components/ui";
import { formatCount, formatDateTime } from "../../lib/format";
import { columnDisplay, formatResultCell, resultUnits, timeColumn, withoutTimed } from "../../lib/resultDisplay";
import type { AppLocale, ChartSpec, DashboardTile, DashboardTileScope } from "../../types/domain";
import { ChartSpecRenderer } from "./AnalysisViews";
import { DrawGuard } from "./DrawFailure";
import { singleValueColumn, staleSnapshot } from "./dashboardBoard";
import type { Copy } from "./i18n";
import { enumLabel } from "./workspaceUtils";
import { ownValue } from "../../lib/ownValue";

/** 결과 의미가 없는 예전 카드의 시간 컬럼: 저장된 계획에서 답 화면과 같은 규칙으로. 계획이 없으면 없음. */
function tileTimeField(tile: DashboardTile): string | null {
  return tile.plan ? timeColumn(tile.plan, tile.chartSpec) : null;
}

/** 결과 표처럼 보여 주는 표 카드의 셀: 숫자는 단위와 함께 천 단위로 묶는다. */
export function tableCells(tile: DashboardTile, locale: AppLocale): unknown[][] {
  const { columns, rows } = tile.chartSpec;
  const display = columnDisplay(tile.chartSpec, tileTimeField(tile));
  // 숫자 컬럼이라도 결과 의미가 시간·주기라고 한 컬럼(연도, 시각 번호)은 측정값이 아니다.
  const measures = withoutTimed(new Set(columns.filter((column) => rows.every((row) => row[column] === null || typeof row[column] === "number"))), display);
  const context = { measures, units: resultUnits(tile.chartSpec), ...display };
  return rows.map((row) => columns.map((column) => formatResultCell(row[column], column, context, locale)));
}

/** 표 카드 한 페이지의 행 수. 카드는 결과의 행을 모두 지니므로(행 수 상한 없음) 화면은 페이지로 나눠 그린다. */
const CARD_PAGE_ROWS = 100;

/** 표 카드: 행을 페이지로 나눠 보이고, 두 페이지 이상이면 아래에 페이지 번호를 둔다. */
function CardTable({ tile, title, locale, copy }: { tile: DashboardTile; title: string; locale: AppLocale; copy: Copy }) {
  const [page, setPage] = useState(0);
  const total = tile.chartSpec.rows.length;
  const pages = Math.max(1, Math.ceil(total / CARD_PAGE_ROWS));
  const current = Math.min(page, pages - 1);
  const pageTile = { ...tile, chartSpec: { ...tile.chartSpec, rows: tile.chartSpec.rows.slice(current * CARD_PAGE_ROWS, (current + 1) * CARD_PAGE_ROWS) } };
  return (
    <div className="dashboard-card-table">
      <DataTable
        ariaLabel={copy.tableLabel(title)}
        columns={tile.chartSpec.columns.map((column) => ({ key: column, label: ownValue(tile.chartSpec.fieldLabels, column) || column }))}
        rows={tableCells(pageTile, locale)}
        footer={pages > 1 ? (
          <Pagination page={current} totalPages={pages} label={copy.cardEditor.tablePages}
            previousLabel={copy.cardEditor.previousPages} nextLabel={copy.cardEditor.nextPages} onChange={setPage} />
        ) : undefined}
      />
    </div>
  );
}

function scopeNote(scope: DashboardTileScope | null | undefined, copy: Copy, locale: AppLocale): string | null {
  if (!scope) return null;
  const parts: string[] = [];
  if (scope.truncated) {
    const shown = formatCount(scope.shownRows, locale);
    parts.push(scope.totalRows !== null && scope.totalRows > scope.shownRows
      ? copy.cardRowsOf(shown, formatCount(scope.totalRows, locale))
      : copy.cardRowsFirst(shown));
  }
  if (scope.coverage !== "FULL") {
    const coverage = enumLabel(copy.coverageLabels, scope.coverage);
    if (coverage) parts.push(`${copy.coverage}: ${coverage}`);
  }
  return parts.length > 0 ? parts.join(" ") : null;
}

/** 값 하나인 표 카드(그릴 수 없었던 게이지 등)는 숫자 카드로 보인다. 그 밖의 카드는 그대로. */
function shownSpec(spec: ChartSpec): ChartSpec {
  const column = singleValueColumn(spec);
  // 표 카드의 제목은 질문 문장이다: 숫자 카드로 보일 때는 그 값의 이름을 제목으로.
  return column ? { ...spec, kind: "metric", yFields: [column], xField: null, title: ownValue(spec.fieldLabels, column) || spec.title } : spec;
}

/** 손잡이(옮기기·크기) 하나: 접근 가능한 이름, 도움말, 포인터·키보드 입력. */
export type CardHandle = {
  label: string;
  hint: string;
  onPointerDown: (event: ReactPointerEvent<HTMLButtonElement>) => void;
  onKeyDown: (event: KeyboardEvent<HTMLButtonElement>) => void;
};

type Props = {
  tile: DashboardTile;
  locale: AppLocale;
  copy: Copy;
  busy: boolean;
  className: string;
  style?: CSSProperties;
  /** 시험·확인용 data-* 속성(순서와 크기). */
  data?: Record<string, string | number>;
  latestSnapshot: string | undefined;
  /** 옮기기 손잡이. 지난 기록을 볼 때는 없다(읽기 전용 카드). */
  move?: CardHandle;
  /** 크기 손잡이(오른쪽 아래 모서리). */
  resize?: CardHandle;
  menu?: { open: boolean; items: MenuItemSpec[]; onToggle: () => void; onClose: () => void };
};

/** 카드 제목: 사용자가 붙인 이름, 없으면 차트 제목(값 하나인 표는 값의 이름). */
export function cardTitle(tile: DashboardTile): string {
  return tile.title?.trim() || shownSpec(tile.chartSpec).title;
}

/**
 * 모니터링 대시보드의 카드 하나: 손잡이·제목·메뉴, 이어 계산한 질문, 이번 계산 실패(이유와 마지막 값의 시각), 차트(카드 높이를 채움) 또는 표,
 * 범위 줄과 한참 앞선 카드의 기준 시각, 오른쪽 아래 크기 손잡이. 실패한 카드도 마지막으로 계산에 성공한 값을 그대로 보인다.
 * 자리와 크기는 부르는 쪽이 className·style로 정한다.
 */
export function DashboardCard({ tile, locale, copy, busy, className, style, data, latestSnapshot, move, resize, menu }: Props) {
  const spec = shownSpec(tile.chartSpec);
  const title = cardTitle(tile);
  const note = scopeNote(tile.scope, copy, locale);
  const lastValue = formatDateTime(tile.snapshotAt, locale) ?? tile.snapshotAt;
  const dataAttributes = Object.fromEntries(Object.entries(data ?? {}).map(([key, value]) => [`data-${key}`, value]));
  return (
    <article
      className={[className, spec.kind === "metric" ? "metric-card" : ""].filter(Boolean).join(" ")}
      style={style}
      aria-labelledby={`tile-${tile.id}`}
      {...dataAttributes}
    >
      <div className="dashboard-card-header">
        {move && (
          <button
            type="button"
            className="dashboard-drag-handle"
            aria-label={move.label}
            title={move.hint}
            aria-disabled={busy || undefined}
            onPointerDown={move.onPointerDown}
            onKeyDown={move.onKeyDown}
          >
            <GripVertical size={16} aria-hidden="true" />
          </button>
        )}
        <h3 id={`tile-${tile.id}`} title={tile.question ?? tile.requestText}>{title}</h3>
        {menu && <Menu label={copy.cardActions(title)} open={menu.open} disabled={busy} items={menu.items} onToggle={menu.onToggle} onClose={menu.onClose} />}
      </div>
      {/* 앞 답에 이어 계산한 카드: 제목에 없는 대상(예: 앞에서 찾은 캠프)을 AIDA가 계산한 질문으로 보인다. */}
      {tile.question && <p className="dashboard-card-question" aria-label={copy.cardQuestionLabel} title={tile.question}>{tile.question}</p>}
      {/* 갱신 실패는 카드가 아니라 갱신 직후 판 위에 한 번 알린다(ProjectDashboardView). 카드는 마지막 값을 그대로 보인다. */}
      {/* 이 카드를 그리지 못해도 제목·메뉴·손잡이는 남아 카드를 옮기거나 뺄 수 있다. */}
      <DrawGuard part="card" copy={copy} resetKey={tile}>
        {spec.kind === "table" ? (
          <CardTable tile={tile} title={title} locale={locale} copy={copy} />
        ) : (
          <ChartSpecRenderer spec={spec} copy={copy} locale={locale} showTitle={false} timeField={tileTimeField(tile)} fill />
        )}
      </DrawGuard>
      {note && <p className="dashboard-note">{note}</p>}
      {/* 판 머리가 마지막 갱신 시각을 보인다: 그보다 한참 앞선 값을 보이는 카드(갱신하지 못한 카드 포함)만 자기 기준 시각을 적는다. */}
      {staleSnapshot(tile.snapshotAt, latestSnapshot) && (
        <p className="dashboard-note" title={tile.snapshotAt}>{copy.dataAsOf(lastValue)}</p>
      )}
      {resize && (
        <button
          type="button"
          className="dashboard-resize"
          aria-label={resize.label}
          title={resize.hint}
          // 저장하는 동안 disabled로 두면 키보드 포커스가 빠져 다음 방향키가 닿지 않는다: 포커스는 두고 입력만 받지 않는다.
          aria-disabled={busy || undefined}
          onPointerDown={resize.onPointerDown}
          onKeyDown={resize.onKeyDown}
        >
          <CornerRightDown size={14} aria-hidden="true" />
        </button>
      )}
    </article>
  );
}
