import { useEffect, useId, useState } from "react";
import { Badge, Button, Dialog, DialogActions, DialogError, EmptyState, Field, LoadingState, TextInput } from "../../components/ui";
import { formatDateTime } from "../../lib/format";
import type { AppLocale, ProjectChart, ProjectDashboard } from "../../types/domain";
import { kindName } from "./chartCatalog";
import { creationOrder, periodKindOf } from "./dashboardBoard";
import type { Copy } from "./i18n";
import type { ShownError } from "../../lib/errorMessages";

/** 넣을 곳: 기존 대시보드 id 또는 새 대시보드 이름(desktop.addAnalysisRunsToDashboard의 target). */
export type DashboardTarget = { dashboardId: string } | { newDashboardName: string };

type Props = {
  /** 새로 만들기, 또는 이 대시보드에 지표 추가. */
  mode: { kind: "create"; name?: string; runIds?: string[] } | { kind: "add"; dashboard: ProjectDashboard };
  locale: AppLocale;
  copy: Copy;
  busy: boolean;
  /** 프로젝트의 결과 목록을 읽는다(desktop.projectCharts). */
  loadCharts: () => Promise<ProjectChart[]>;
  /** 고른 결과를 넣을 순서대로 넘긴다. 성공하면 부르는 쪽이 창을 닫는다. 실패하면 오류 문장. */
  onSubmit: (runIds: string[], target: DashboardTarget) => Promise<ShownError | null>;
  onClose: () => void;
};

/** 채팅별로 묶은 목록: 받은 순서(저장한 답 먼저, 그 안에서 최근 순)를 따라 묶음과 묶음 안의 순서가 정해진다. */
function byChat(charts: readonly ProjectChart[]): { chatId: string; chatTitle: string; charts: ProjectChart[] }[] {
  const groups = new Map<string, { chatId: string; chatTitle: string; charts: ProjectChart[] }>();
  for (const chart of charts) {
    const group = groups.get(chart.chatId) ?? { chatId: chart.chatId, chatTitle: chart.chatTitle, charts: [] };
    group.charts.push(chart);
    groups.set(chart.chatId, group);
  }
  return [...groups.values()];
}

/**
 * 모니터링 대시보드 만들기·지표 추가 창(2026-12-18): 이름과, 프로젝트의 채팅에서 얻은 결과를 채팅별로 보여 주고 여러 개를 고른다.
 * 결과마다 기간 종류(오늘 기준으로 움직이는 기간·고정 기간)를 표시해, 열 때마다 값이 어떻게 바뀔지 고르기 전에 알 수 있게 한다.
 * 채팅에서 "대시보드 만들어 줘"라고 한 메시지의 결과(`mode.runIds`)는 미리 골라 둔다. 넣는 순서는 숫자 카드가 될 결과가 먼저다
 * (creationOrder): 그 밖에는 고른 순서(미리 고른 결과는 질문 순서로 맨 앞, 뒤에 사용자가 누른 순서). 다시 계산할 수 없는 결과
 * (`blocked`)는 이유와 함께 끄고, 미리 고른 것이라도 넣지 않는다.
 */
export function DashboardCreateDialog({ mode, locale, copy, busy, loadCharts, onSubmit, onClose }: Props) {
  const nameId = useId();
  const [charts, setCharts] = useState<ProjectChart[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const offered = mode.kind === "create" ? mode.runIds ?? [] : [];
  // 고른 순서를 지킨다(누를 때마다 뒤에 붙고, 끄면 빠진다).
  const [chosen, setChosen] = useState<readonly string[]>(() => [...new Set(offered)]);
  const [name, setName] = useState(mode.kind === "create" ? mode.name ?? "" : "");
  const [error, setError] = useState<ShownError | null>(null);

  useEffect(() => {
    let active = true;
    loadCharts()
      .then((loaded) => { if (active) setCharts(loaded); })
      .catch(() => { if (active) setLoadError(copy.projectChartsLoadFailed); });
    return () => { active = false; };
    // 열 때 한 번 읽는다.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const alreadyThere = new Set(mode.kind === "add" ? mode.dashboard.tiles.map((tile) => tile.sourceRunId).filter((id): id is string => Boolean(id)) : []);
  const toggle = (runId: string, on: boolean) => setChosen((current) => {
    const rest = current.filter((id) => id !== runId);
    return on ? [...rest, runId] : rest;
  });
  const groups = charts ? byChat(charts) : [];
  const visible = groups.flatMap((group) => group.charts);
  const byRun = new Map(visible.map((chart) => [chart.runId, chart]));
  // 목록에 없거나 다시 계산할 수 없는 결과는 넣지 않는다.
  const picked = chosen
    .map((id) => byRun.get(id))
    .filter((chart): chart is ProjectChart => chart !== undefined && !chart.blocked);
  const order = creationOrder(picked);
  const nameMissing = mode.kind === "create" && name.trim().length === 0;

  const submit = async () => {
    if (order.length === 0 || nameMissing) return;
    setError(null);
    const failure = await onSubmit(order, mode.kind === "create" ? { newDashboardName: name.trim() } : { dashboardId: mode.dashboard.id });
    if (failure) setError(failure);
  };

  return (
    <Dialog
      title={mode.kind === "create" ? copy.newDashboard : `${copy.addMetrics}: ${mode.dashboard.name}`}
      description={mode.kind === "create" ? copy.createDashboardDescription : copy.addMetricsDescription}
      closeLabel={copy.close}
      busy={busy}
      size="lg"
      onClose={onClose}
    >
      {mode.kind === "create" && (
        <div className="chart-picker-target">
          <Field label={copy.dashboardName} htmlFor={nameId}>
            <TextInput id={nameId} data-autofocus value={name} maxLength={80} disabled={busy} onChange={(event) => setName(event.target.value)} />
          </Field>
        </div>
      )}
      {loadError ? <DialogError message={loadError} /> : charts === null ? <LoadingState label={copy.projectChartsLoading} /> : charts.length === 0 ? (
        <EmptyState compact headingLevel={3} title={copy.noProjectChartsTitle} description={copy.noProjectChartsHint} />
      ) : (
        <div className="chart-picker-list" role="group" aria-label={copy.chooseResults}>
          {groups.map((group) => (
            <section key={group.chatId} className="chart-picker-chat" aria-label={group.chatTitle}>
              <h3>{group.chatTitle}</h3>
              <ul>
                {group.charts.map((chart) => {
                  const period = periodKindOf(chart);
                  const blocked = chart.blocked ?? null;
                  return (
                    <li key={chart.runId}>
                      <label className={blocked ? "chart-picker-item blocked" : "chart-picker-item"}>
                        <input
                          type="checkbox"
                          checked={!blocked && chosen.includes(chart.runId)}
                          disabled={busy || blocked !== null}
                          onChange={(event) => toggle(chart.runId, event.target.checked)}
                        />
                        <span className="chart-picker-text">
                          <span className="chart-picker-title">{chart.chartTitle || chart.question}</span>
                          <span className="chart-picker-meta">
                            {kindName(chart.chartKind, locale)} · {chart.question} · {formatDateTime(chart.createdAt, locale)}
                          </span>
                          {blocked && <span className="chart-picker-blocked">{copy.chartBlocked[blocked]}</span>}
                        </span>
                        {period !== "NONE" && (
                          <span title={copy.periodKindHints[period]}>
                            <Badge tone={period === "ROLLING" ? "accent" : "neutral"}>{copy.periodKinds[period]}</Badge>
                          </span>
                        )}
                        {chart.saved && <Badge tone="success">{copy.savedAnswerBadge}</Badge>}
                        {alreadyThere.has(chart.runId) && <Badge tone="neutral">{copy.alreadyOnDashboard}</Badge>}
                      </label>
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
        </div>
      )}
      <DialogError message={error} />
      <DialogActions>
        <Button variant="ghost" disabled={busy} onClick={onClose}>{copy.cancel}</Button>
        <Button variant="primary" disabled={busy || order.length === 0 || nameMissing} onClick={() => void submit()}>
          {mode.kind === "create" ? copy.createWithCount(order.length) : copy.addChosenCharts(order.length)}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
