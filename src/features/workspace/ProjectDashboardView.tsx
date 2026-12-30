import { useEffect, useRef, useState, type CSSProperties, type KeyboardEvent, type PointerEvent as ReactPointerEvent } from "react";
import { Button, EmptyState, InlineNotice, LayoutDashboard, Menu, Plus, RefreshCw, SelectInput, type MenuItemSpec } from "../../components/ui";
import { formatDateTime } from "../../lib/format";
import type {
  AppLocale, DashboardSnapshot, DashboardSnapshotSummary, DashboardTile, DashboardTileArrangeInput, DataSource, ProjectDashboard, UnreadableRecord,
} from "../../types/domain";
import { periodEntries } from "./appliedPeriods";
import { cardTitle, DashboardCard } from "./DashboardCard";
import {
  arrangement, BOARD_COLUMNS, cellsAfterDrag, commonPeriodLine, connectionKindOf, hasChartLook, moved, NARROW_BOARD_PX, NARROW_COLUMNS, packTiles, SOURCE_UNREACHABLE, tileCells, type RefreshProblem,
  type Cells,
} from "./dashboardBoard";
import type { Copy } from "./i18n";
import { UnreadableCard } from "./UnreadableRecords";

type Props = {
  dashboards: ProjectDashboard[];
  dashboard: ProjectDashboard | null;
  locale: AppLocale;
  copy: Copy;
  /** 프로젝트의 데이터 소스: 갱신 실패 안내가 연결 종류(데이터베이스·Google Cloud)를 말할 때 읽는다. */
  sources: DataSource[];
  busy: boolean;
  /** 이 대시보드를 지금 갱신하는 중인지. */
  refreshing: boolean;
  /** 방금 누른 갱신의 실패(없으면 null: 안내를 보이지 않는다). */
  refreshProblem: RefreshProblem | null;
  onSelectDashboard: (dashboardId: string) => void;
  /** 새 대시보드 만들기 창을 연다. */
  onCreateDashboard: () => void;
  onRenameDashboard: (dashboard: ProjectDashboard) => void;
  onDeleteDashboard: (dashboard: ProjectDashboard) => void;
  /** "지표 추가 → 채팅 결과에서…": 이 대시보드에 채팅의 결과를 더 넣는 창을 연다. */
  onAddMetrics: (dashboard: ProjectDashboard) => void;
  /** "지표 추가 → 직접 만들기…": 카드 편집기(CardEditor)를 연다. 대시보드가 없으면 null(새 대시보드). */
  onBuildMetric: (dashboard: ProjectDashboard | null) => void;
  /** 직접 만든 카드 메뉴의 "카드 편집": 그 카드의 정의로 카드 편집기를 다시 연다. */
  onEditTileMetric: (tile: DashboardTile) => void;
  /** "갱신": 저장된 계획으로 모든 카드를 지금 다시 계산한다. 대시보드는 이때만 다시 계산한다. */
  onRefresh: (dashboard: ProjectDashboard) => void;
  /** 카드 순서와 크기를 저장한다. 실패하면 false(화면은 저장된 배치로 돌아간다). */
  onArrange: (dashboard: ProjectDashboard, tiles: DashboardTileArrangeInput[]) => Promise<boolean>;
  onRenameTile: (tile: DashboardTile) => void;
  /** 카드 메뉴의 "차트 설정": 그 카드 차트의 모양을 바꾸는 창을 연다(그 카드에만 저장). */
  onEditTileChart: (tile: DashboardTile) => void;
  /** 카드를 빼기 전에 확인을 묻는다. */
  onRemoveTile: (tile: DashboardTile) => void;
  /** 이 대시보드에서 저장된 내용이 손상돼 불러오지 못한 카드: 판의 끝에 자리와 이름을 보이고 뺄 수 있다. */
  unreadableCards?: UnreadableRecord[];
  onRemoveUnreadableCard: (record: UnreadableRecord) => void;
  loadSnapshots: (dashboardId: string) => Promise<DashboardSnapshotSummary[]>;
  loadSnapshot: (snapshotId: string) => Promise<DashboardSnapshot>;
};

/** 끌거나 저장을 기다리는 동안 보이는 배치: 카드 순서와 이번에 바꾼 칸 크기. */
type Preview = { order: string[]; cells: Record<string, Cells> };

/** 줄 높이를 읽지 못할 때(시험 환경 등) 쓰는 값(px). 실제 값은 CSS `--dashboard-row-h`. */
const FALLBACK_ROW_PX = 80;

/** 불러오지 못한 카드의 자리(이름과 안내가 들어가는 크기). */
const UNREADABLE_CELLS: Cells = { width: 4, height: 3 };

/** 기록 메뉴의 상태: 닫힘, 불러오는 중, 목록, 실패. */
type History = { state: "closed" } | { state: "loading" } | { state: "ready"; items: DashboardSnapshotSummary[] } | { state: "failed" };

/**
 * 채팅의 Dashboard view(모니터링 대시보드, 2026-12-18): 질문으로 만든 결과를 저장된 계획으로 다시 계산해 보이는 판.
 * - toolbar: 대시보드 고르기·작업 메뉴, "지표 추가"(직접 만들기·채팅 결과에서), "기록"(지난 계산 보기), 마지막 갱신 시각, "갱신". 그 아래에 방금 누른 갱신의 실패 안내.
 * - 판은 BOARD_COLUMNS칸, 줄 높이가 고정된 규칙 격자다(dashboardBoard): 카드는 가로 칸 × 세로 줄 블록이고 순서대로 들어갈 수 있는
 *   첫 자리에 놓인다(packTiles). 좁은 판에서는 NARROW_COLUMNS칸으로 같은 몫을 보인다.
 * - 편집은 언제나 카드에서 바로 한다: 손잡이를 끌어 순서를, 오른쪽 아래 모서리를 끌어 가로·세로 칸 수를 바꾼다. 손잡이는 카드에
 *   포인터나 포커스가 있을 때 보인다(손잡이의 방향키로도 바뀐다). 카드 메뉴는 차트 설정(모양을 바꿀 수 있는 차트만)·이름 바꾸기·빼기다.
 * - 지난 계산을 고르면 그때 값을 읽기 전용으로 보이고, 머리 띠에서 지금 값으로 돌아간다.
 * 다시 계산은 "갱신"을 누를 때만이다(App이 요청하고 실패를 refreshProblem으로 넘긴다).
 */
export function ProjectDashboardView({
  dashboards, dashboard, locale, copy, sources, busy, refreshing, refreshProblem, onSelectDashboard, onCreateDashboard, onRenameDashboard,
  onDeleteDashboard, onAddMetrics, onBuildMetric, onEditTileMetric, onRefresh, onArrange, onRenameTile, onEditTileChart, onRemoveTile,
  unreadableCards = [], onRemoveUnreadableCard, loadSnapshots, loadSnapshot,
}: Props) {
  const grid = useRef<HTMLDivElement>(null);
  // 판의 보이는 칸 수: 판 폭이 좁으면 NARROW_COLUMNS. 폭을 재지 못하면(시험 환경) 넓은 판.
  const [columns, setColumns] = useState(BOARD_COLUMNS);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [dragId, setDragId] = useState<string | null>(null);
  const [viewing, setViewing] = useState<DashboardSnapshot | null>(null);
  const [history, setHistory] = useState<History>({ state: "closed" });
  // "dashboard"는 toolbar 메뉴, "add"는 지표 추가 메뉴, "history"는 기록 메뉴, 다른 id는 카드 메뉴다.
  const [menuId, setMenuId] = useState<string | null>(null);
  useEffect(() => setPreview(null), [dashboard]);
  // 다른 대시보드로 가면 지난 기록 보기를 닫는다.
  const dashboardId = dashboard?.id;
  // 기록 요청마다 번호를 붙여, 마지막 요청의 응답만 쓴다. 대시보드를 바꾸거나 지금 값으로 돌아가면 번호가 올라가
  // 늦게 온 응답(다른 대시보드의 기록, 먼저 누른 기록)은 버린다.
  const historyRequest = useRef(0);
  useEffect(() => { historyRequest.current += 1; setViewing(null); setHistory({ state: "closed" }); setMenuId(null); }, [dashboardId]);
  useEffect(() => {
    if (!menuId) return;
    const close = (event: PointerEvent) => {
      if (event.target instanceof Element && event.target.closest("[data-actions-menu], [data-actions-trigger]")) return;
      setMenuId(null);
    };
    document.addEventListener("pointerdown", close, true);
    return () => document.removeEventListener("pointerdown", close, true);
  }, [menuId]);
  const closeMenu = () => setMenuId(null);
  const hasGrid = Boolean(dashboard && dashboard.tiles.length + unreadableCards.length > 0) || Boolean(viewing && viewing.cards.length > 0);
  useEffect(() => {
    const element = grid.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    const measure = () => {
      const width = element.getBoundingClientRect().width;
      setColumns(width > 0 && width < NARROW_BOARD_PX ? NARROW_COLUMNS : BOARD_COLUMNS);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [hasGrid]);

  if (!dashboard) {
    return (
      <section className="view-body centered">
        <EmptyState
          icon={LayoutDashboard}
          title={copy.noDashboardsTitle}
          description={copy.noDashboardsHint}
          action={(
            <div className="dashboard-empty-actions">
              <Button variant="primary" icon={Plus} disabled={busy} onClick={onCreateDashboard}>{copy.newDashboard}</Button>
              <Button variant="secondary" disabled={busy} onClick={() => onBuildMetric(null)}>{copy.buildFirstMetric}</Button>
            </div>
          )}
        />
      </section>
    );
  }

  const readOnly = viewing !== null;
  const sourceTiles = viewing ? viewing.cards : dashboard.tiles;
  const byId = new Map(sourceTiles.map((tile) => [tile.id, tile]));
  const tiles = preview && !readOnly
    ? preview.order.map((id) => byId.get(id)).filter((tile): tile is DashboardTile => tile !== undefined)
    : sourceTiles;
  const cellsOf = (tile: DashboardTile): Cells => tileCells(tile, readOnly ? undefined : preview?.cells[tile.id]);
  // 지난 기록에는 그때 읽을 수 있던 카드만 있다.
  const unreadable = readOnly ? [] : unreadableCards;
  const placements = packTiles([...tiles.map(cellsOf), ...unreadable.map(() => UNREADABLE_CELLS)], columns);

  const sameCells = (a: Cells, b: Cells) => a.width === b.width && a.height === b.height;
  const save = (next: Preview) => {
    const unchanged = next.order.join("\n") === dashboard.tiles.map((tile) => tile.id).join("\n")
      && Object.entries(next.cells).every(([id, cells]) => { const tile = byId.get(id); return !tile || sameCells(tileCells(tile), cells); });
    if (unchanged) { setPreview(null); return; }
    setPreview(next);
    const ordered = next.order.map((id) => byId.get(id)).filter((tile): tile is DashboardTile => tile !== undefined);
    void onArrange(dashboard, arrangement(ordered, next.cells)).then((saved) => { if (!saved) setPreview(null); });
  };
  const current = (): Preview => ({ order: tiles.map((tile) => tile.id), cells: preview?.cells ?? {} });
  const reorder = (from: number, to: number) => { const base = current(); save({ ...base, order: moved(base.order, from, to) }); };
  const resize = (tile: DashboardTile, cells: Cells) => { const base = current(); save({ ...base, cells: { ...base.cells, [tile.id]: cells } }); };

  /** 포인터 아래의 카드 자리(카드 사이 빈틈이면 null). */
  const indexAt = (x: number, y: number): number | null => {
    const cards = Array.from(grid.current?.querySelectorAll<HTMLElement>("[data-tile-id]") ?? []);
    const hit = cards.findIndex((card) => {
      const rect = card.getBoundingClientRect();
      return x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
    });
    return hit >= 0 ? hit : null;
  };
  /** 손잡이를 끌어 순서 바꾸기: 끄는 동안 포인터 아래 카드 자리로 옮겨 보이고, 놓으면 저장한다. */
  const startMove = (event: ReactPointerEvent<HTMLButtonElement>, id: string) => {
    if (busy || readOnly) return;
    event.preventDefault();
    const handle = event.currentTarget;
    handle.setPointerCapture?.(event.pointerId);
    const base = current();
    let latest = base;
    setDragId(id);
    const move = (moveEvent: PointerEvent) => {
      const target = indexAt(moveEvent.clientX, moveEvent.clientY);
      const from = latest.order.indexOf(id);
      if (target === null || target === from) return;
      latest = { ...latest, order: moved(latest.order, from, target) };
      setPreview(latest);
    };
    const end = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", end);
      window.removeEventListener("pointercancel", end);
      setDragId(null);
      if (latest !== base) save(latest);
    };
    // 창에서 받는다: 포인터 캡처가 잡히지 않는 환경에서도 끄는 동안의 움직임과 놓기를 놓치지 않는다.
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", end);
    window.addEventListener("pointercancel", end);
  };
  /**
   * 모서리를 끌어 칸 크기 바꾸기: 끈 가로·세로 거리를 보이는 칸·줄 수로 바꿔(좁은 판의 칸은 12칸 판의 몫으로 되돌림) 새 크기를 바로
   * 보이고, 놓으면 저장한다. 크기는 카드 종류의 최소와 판의 상한 사이다.
   */
  const startResize = (event: ReactPointerEvent<HTMLButtonElement>, tile: DashboardTile) => {
    const element = grid.current;
    const width = element?.getBoundingClientRect().width ?? 0;
    if (busy || readOnly || !element || !(width > 0)) return;
    event.preventDefault();
    const handle = event.currentTarget;
    handle.setPointerCapture?.(event.pointerId);
    const style = getComputedStyle(element);
    const gap = parseFloat(style.rowGap) || 0;
    const rowPx = (parseFloat(style.gridAutoRows) || FALLBACK_ROW_PX) + gap;
    const columnPx = width / columns;
    const toBoard = BOARD_COLUMNS / columns;
    const startX = event.clientX;
    const startY = event.clientY;
    const startCells = cellsOf(tile);
    const base = current();
    let latest = base;
    setDragId(tile.id);
    const move = (moveEvent: PointerEvent) => {
      const cells = cellsAfterDrag(
        startCells,
        Math.round((moveEvent.clientX - startX) / columnPx) * toBoard,
        Math.round((moveEvent.clientY - startY) / rowPx),
        tile.chartSpec,
      );
      if (sameCells(latest.cells[tile.id] ?? startCells, cells)) return;
      latest = { ...base, cells: { ...base.cells, [tile.id]: cells } };
      setPreview(latest);
    };
    const end = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", end);
      window.removeEventListener("pointercancel", end);
      setDragId(null);
      if (latest !== base) save(latest);
    };
    // 창에서 받는다: 포인터 캡처가 잡히지 않는 환경에서도 끄는 동안의 움직임과 놓기를 놓치지 않는다.
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", end);
    window.addEventListener("pointercancel", end);
  };
  const moveByKey = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const step = event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : event.key === "ArrowRight" || event.key === "ArrowDown" ? 1 : 0;
    if (!step) return;
    event.preventDefault();
    if (!busy && index + step >= 0 && index + step < tiles.length) reorder(index, index + step);
  };
  /** 크기 손잡이의 방향키: ←→는 가로 한 칸, ↑↓는 세로 한 줄. */
  const resizeByKey = (event: KeyboardEvent<HTMLButtonElement>, tile: DashboardTile) => {
    const steps: Record<string, [number, number]> = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
    const step = steps[event.key];
    if (!step) return;
    event.preventDefault();
    if (busy) return;
    const now = cellsOf(tile);
    const next = cellsAfterDrag(now, step[0], step[1], tile.chartSpec);
    if (!sameCells(next, now)) resize(tile, next);
  };

  const openHistory = () => {
    if (menuId === "history") { closeMenu(); return; }
    setMenuId("history");
    setHistory({ state: "loading" });
    const request = ++historyRequest.current;
    loadSnapshots(dashboard.id)
      .then((items) => { if (request === historyRequest.current) setHistory({ state: "ready", items }); })
      .catch(() => { if (request === historyRequest.current) setHistory({ state: "failed" }); });
  };
  const showSnapshot = (summary: DashboardSnapshotSummary) => {
    closeMenu();
    const request = ++historyRequest.current;
    loadSnapshot(summary.id)
      .then((snapshot) => { if (request === historyRequest.current) setViewing(snapshot); })
      .catch(() => { if (request === historyRequest.current) setHistory({ state: "failed" }); });
  };
  const backToLatest = () => {
    historyRequest.current += 1;
    setViewing(null);
  };
  const historyItems: MenuItemSpec[] = history.state === "ready"
    ? history.items.length > 0
      ? history.items.map((item) => ({
        key: item.id,
        label: copy.snapshotItem(formatDateTime(item.takenAt, locale) ?? item.takenAt, copy.snapshotTriggers[item.trigger] ?? item.trigger, item.failedCount),
        onSelect: () => showSnapshot(item),
      }))
      : [{ key: "empty", label: copy.snapshotHistoryEmpty, disabled: true, onSelect: () => undefined }]
    : [{
      key: "state", label: history.state === "failed" ? copy.snapshotHistoryFailed : copy.snapshotHistoryLoading, disabled: true, onSelect: () => undefined,
    }];

  const periodsOf = (tile: DashboardTile) => periodEntries(tile.scope?.periods, locale, copy);
  const commonPeriod = commonPeriodLine(sourceTiles.map(periodsOf), copy);
  const latestSnapshot = sourceTiles.map((tile) => tile.snapshotAt).sort().at(-1);
  const calculatedAt = viewing ? viewing.takenAt : dashboard.refreshedAt;
  const calculatedLabel = calculatedAt ? formatDateTime(calculatedAt, locale) ?? calculatedAt : null;
  // 방금 누른 갱신의 실패 안내: 모두 연결 실패면 "연결하지 못했습니다"와 몇 장이 언제의 마지막 값인지(가장 오래된 값의 시각),
  // 그 밖의 실패가 섞이면 갱신하지 못한 카드 수와 카드별 이유. 갱신에 성공했으면(refreshProblem 없음) 아무것도 보이지 않는다.
  const failures = refreshProblem?.failures ?? [];
  const failedSince = failures.map((tile) => tile.snapshotAt).sort()[0];
  const failedSinceLabel = formatDateTime(failedSince, locale) ?? failedSince ?? "";
  const allUnreachable = failures.length > 0 && failures.every((tile) => tile.refreshError === SOURCE_UNREACHABLE);
  // 연결하지 못한 곳은 카드가 읽는 소스의 연결 종류로 말한다(데이터베이스, Google Cloud).
  const unreachableOf = (tile: DashboardTile) => copy.unreachableSource[connectionKindOf(tile, sources)];
  const unreachableKinds = new Set(failures.map((tile) => connectionKindOf(tile, sources)));
  const unreachableTitle = copy.unreachableSource[unreachableKinds.size === 1 ? [...unreachableKinds][0]! : "DATABASE"];
  const reasonOf = (tile: DashboardTile) => tile.refreshError === SOURCE_UNREACHABLE ? unreachableOf(tile)
    : copy.tileErrors[tile.refreshError ?? ""] ?? copy.tileErrors.REFRESH_FAILED;

  // 카드 메뉴: 카드 편집(직접 만든 카드만)·차트 설정(모양을 바꿀 수 있는 차트만)·이름 바꾸기·빼기. 순서와 크기는 카드에서 끌어 바꾼다.
  // "지표 추가" 메뉴: 직접 만들기(테이블에서 고르기)·채팅 결과에서(질문으로 얻은 결과 고르기).
  const addItems: MenuItemSpec[] = [
    { key: "build", label: copy.buildMetricEllipsis, onSelect: () => { closeMenu(); onBuildMetric(dashboard); } },
    { key: "chats", label: copy.addFromChatsEllipsis, onSelect: () => { closeMenu(); onAddMetrics(dashboard); } },
  ];
  const cardMenu = (tile: DashboardTile): MenuItemSpec[] => [
    ...(tile.definition
      ? [{ key: "edit", label: copy.editCard, onSelect: () => { closeMenu(); onEditTileMetric(tile); } }]
      : []),
    ...(hasChartLook(tile.chartSpec)
      ? [{ key: "chart", label: copy.cardChartSettings, onSelect: () => { closeMenu(); onEditTileChart(tile); } }]
      : []),
    { key: "rename", label: copy.renameCard, onSelect: () => { closeMenu(); onRenameTile(tile); } },
    { key: "remove", label: copy.removeCard, danger: true, separatorBefore: true, onSelect: () => { closeMenu(); onRemoveTile(tile); } },
  ];

  return (
    <section className="view-body">
      <div className="dashboard-toolbar">
        <SelectInput
          aria-label={copy.selectDashboard}
          className="dashboard-select"
          value={dashboard.id}
          disabled={busy}
          onChange={(event) => onSelectDashboard(event.target.value)}
        >
          {dashboards.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </SelectInput>
        <Menu
          label={`${copy.dashboardActions}: ${dashboard.name}`}
          open={menuId === "dashboard"}
          disabled={busy}
          items={[
            { key: "new", label: copy.newDashboardEllipsis, onSelect: () => { closeMenu(); onCreateDashboard(); } },
            { key: "rename", label: copy.renameDashboard, onSelect: () => { closeMenu(); onRenameDashboard(dashboard); } },
            { key: "delete", label: copy.deleteDashboard, danger: true, separatorBefore: true, onSelect: () => { closeMenu(); onDeleteDashboard(dashboard); } },
          ]}
          onToggle={() => setMenuId((open) => open === "dashboard" ? null : "dashboard")}
          onClose={closeMenu}
        />
        <Menu
          label={`${copy.addMetrics}: ${dashboard.name}`}
          buttonText={copy.addMetrics}
          open={menuId === "add"}
          disabled={busy || readOnly}
          items={addItems}
          onToggle={() => setMenuId((open) => open === "add" ? null : "add")}
          onClose={closeMenu}
        />
        <Menu
          label={copy.snapshotHistoryLabel}
          buttonText={copy.snapshotHistory}
          open={menuId === "history"}
          disabled={busy}
          items={historyItems}
          onToggle={openHistory}
          onClose={closeMenu}
        />
        <span className="dashboard-status dashboard-toolbar-push" role="status">
          {refreshing ? copy.refreshingDashboard : calculatedLabel ? copy.refreshedAt(calculatedLabel) : copy.neverRefreshed}
        </span>
        <Button
          variant="secondary"
          icon={RefreshCw}
          disabled={busy || refreshing || readOnly || dashboard.tiles.length === 0}
          onClick={() => onRefresh(dashboard)}
        >
          {copy.refreshDashboard}
        </Button>
      </div>
      {viewing && (
        <InlineNotice
          tone="info"
          role="status"
          title={copy.viewingSnapshot(calculatedLabel ?? viewing.takenAt)}
          actions={<Button variant="secondary" onClick={backToLatest}>{copy.backToLatest}</Button>}
        />
      )}
      {refreshProblem && !refreshing && !viewing && (refreshProblem.requestFailed ? (
        <InlineNotice tone="warning" role="alert" title={copy.dashboardRefreshFailed} />
      ) : failures.length > 0 && (
        <InlineNotice
          tone="warning"
          role="alert"
          title={allUnreachable ? unreachableTitle : copy.refreshFailedCards(failures.length)}
          detail={allUnreachable
            ? copy.unreachableCards(failures.length, failedSinceLabel)
            : `${failures.map((tile) => `${cardTitle(tile)}: ${reasonOf(tile)}`).join(" · ")} ${copy.lastValuesKept}`}
        />
      ))}
      {sourceTiles.length + unreadable.length === 0 ? (
        <EmptyState
          icon={LayoutDashboard}
          title={copy.dashboardEmptyTitle}
          description={copy.dashboardEmptyDescription}
          action={readOnly ? undefined : (
            <div className="dashboard-empty-actions">
              <Button variant="primary" icon={Plus} disabled={busy} onClick={() => onBuildMetric(dashboard)}>{copy.buildMetricEllipsis}</Button>
              <Button variant="secondary" disabled={busy} onClick={() => onAddMetrics(dashboard)}>{copy.addFromChatsEllipsis}</Button>
            </div>
          )}
        />
      ) : (
        <section className={`dashboard-board${refreshing ? " refreshing" : ""}`} aria-busy={refreshing || undefined} aria-labelledby="dashboard-board-title">
          <header className="dashboard-board-header">
            <h2 id="dashboard-board-title">{dashboard.name}</h2>
            {commonPeriod && <p className="dashboard-board-meta"><span aria-label={copy.appliedPeriodLabel}>{commonPeriod}</span></p>}
          </header>
          <div
            ref={grid}
            className={dragId ? "dashboard-grid editing" : "dashboard-grid"}
            style={{ "--board-columns": columns } as CSSProperties}
            aria-label={copy.dashboardViewsLabel(dashboard.name)}
          >
            {tiles.map((tile, index) => {
              const cells = cellsOf(tile);
              const place = placements[index];
              const title = cardTitle(tile);
              return (
                <DashboardCard
                  key={tile.id}
                  tile={tile}
                  locale={locale}
                  copy={copy}
                  busy={busy}
                  className={["dashboard-card", dragId === tile.id ? "dragging" : ""].filter(Boolean).join(" ")}
                  style={{ gridColumn: `${place.column} / span ${place.width}`, gridRow: `${place.row} / span ${place.height}` }}
                  data={{ "tile-id": tile.id, width: cells.width, height: cells.height, index }}
                  latestSnapshot={latestSnapshot}
                  move={readOnly ? undefined : {
                    label: copy.moveCardHandle(title), hint: copy.moveCardHint,
                    onPointerDown: (event) => startMove(event, tile.id), onKeyDown: (event) => moveByKey(event, index),
                  }}
                  resize={readOnly ? undefined : {
                    label: copy.resizeCard(title), hint: copy.resizeCardHint,
                    onPointerDown: (event) => startResize(event, tile), onKeyDown: (event) => resizeByKey(event, tile),
                  }}
                  menu={readOnly ? undefined : {
                    open: menuId === tile.id,
                    items: cardMenu(tile),
                    onToggle: () => setMenuId((open) => open === tile.id ? null : tile.id),
                    onClose: closeMenu,
                  }}
                />
              );
            })}
            {unreadable.map((record, index) => {
              const place = placements[tiles.length + index];
              return (
                <UnreadableCard key={record.id} record={record} copy={copy} busy={busy}
                  style={{ gridColumn: `${place.column} / span ${place.width}`, gridRow: `${place.row} / span ${place.height}` }}
                  menuOpen={menuId === record.id} onToggleMenu={() => setMenuId((open) => open === record.id ? null : record.id)} onCloseMenu={closeMenu}
                  onRemove={() => onRemoveUnreadableCard(record)} />
              );
            })}
          </div>
        </section>
      )}
    </section>
  );
}
