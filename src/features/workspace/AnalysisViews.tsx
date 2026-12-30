import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  Badge, Button, CircleCheck, DataTable, Disclosure, ImageDown, InlineNotice, KeyValueList, LayoutDashboard, LoadingState, Pagination, RefreshCw,
  type Tone,
} from "../../components/ui";
import { useErrorSentence } from "../../lib/errorMessages";
import { displayValue, formatCount, NULL_DISPLAY } from "../../lib/format";
import {
  columnDisplay, columnLabel, DEFAULT_RESULT_DISPLAY, formatResultCell, measureColumns, resultLayout, resultUnits, timeColumn, withoutTimed,
} from "../../lib/resultDisplay";
import type {
  AnalysisClarificationAnswer,
  AnalysisPlanRecord, AnalysisPlanningRecord, AnalysisProgressStage, AnalysisResultRecord, AnalysisRun, AppLocale, DashboardOffer, DataSource, InsightFinding,
  InsightResultRecord, InvestigationRecord, ResultDisplayPreferences, UnreadableRecord,
} from "../../types/domain";
import { AggregationDetail } from "./AggregationDetail";
import { AnalysisAnswer } from "./AnalysisAnswer";
import { AnswerCheckBar, isSavableRun } from "./AnswerCheckBar";
import { groupCorrections } from "./groupCorrection";
import { correctionChain } from "./correctionChain";
import { executedQueries, usedDataNames } from "./aggregationQuery";
import { appliedPeriodLines } from "./appliedPeriods";
import {
  checkFindingText, chosenReadingLines, codeMappingLines, correctionChangeLines, definitionLines, failedCorrectionOf, followUpLines, overrideLines, recentPeriodLines, reuseLines,
} from "./calculationBasis";
import { ChartSpecRenderer } from "./ChartSpecRenderer";
import { looksFor } from "../../lib/chartLooks";
import { clarificationOf, laterAnswer } from "./clarification";
import { CriteriaPanel, criteriaRows, type CriteriaRow } from "./CriteriaPanel";
import { answeredCount, conversationTurns, missingAnswers, placedAmongTurns, type ConversationTurn, type LiveGroup } from "./analysisGroups";
import { DrawGuard } from "./DrawFailure";
import { UnreadableAnswer } from "./UnreadableRecords";
import { classifyLlmConnectionError, isFixedInSettings } from "./llmConnectionErrors";
import { type Copy, type DataViewCopy } from "./i18n";
import { whyGuideOf } from "./whyGuide";
import { enumLabel } from "./workspaceUtils";

export { ChartSpecRenderer };

/** 실패한 요청. `clarification`은 함께 보낸 답이므로 다시 시도할 때 그것도 다시 보낸다. */
export type FailedAnalysisRequest = { text: string; message: string; clarification?: AnalysisClarificationAnswer; correctionOf?: string };

/** 각 분석 결과 아래 제공하는 후속 동작(ui-foundation §9.3). */
export type ResultActions = {
  busy: boolean;
  /** 새 질문을 보낼 수 있다(다른 분석이 도는 중이면 false: 되묻기 답·제안 질문 버튼을 막는다). */
  canAsk?: boolean;
  /** `chart`는 내보낼, 렌더링된 차트 영역이다. */
  onSaveImage: (run: AnalysisRun, chart: HTMLElement, chooseLocation: boolean) => void;
  /** 이 결과의 차트 모양만 고친다(그 차트에만 반영). 없으면 버튼을 보이지 않는다. */
  onEditChartLook?: (run: AnalysisRun) => void;
  /** 이 실행의 측정값에 대해 AIDA가 한 질문에 답한다: 실행의 요청이 그 답으로 다시 돈다. */
  onAnswerClarification: (run: AnalysisRun, answer: string) => void;
  /** "왜?" 안내가 제안한 비교 집계 질문 하나를 새 질문으로 실행한다. */
  onAskSuggestion: (question: string) => void;
  /** 답 아래 "정정"으로 보내는 말: 고치는 답의 실행 id를 함께 보내 정정으로 읽고 그 답(과 그 답에서 만든 대시보드 카드)에 이어 계산한다. */
  onFixAnswer: (message: string, runId: string) => void;
  /** 이 답을 맞는 답으로 저장하거나 저장을 거둔다. 없으면 버튼을 보이지 않는다. */
  onSaveAnswer?: (run: AnalysisRun, saved: boolean) => void;
  /** 한 묶음(또는 단일 답)의 여러 저장·해제를 한 번에 한다. 없으면 맞아요/정정 줄을 보이지 않는다. */
  onSaveAnswers?: (changes: Array<{ run: AnalysisRun; saved: boolean }>) => void;
  /** 말로 요청한 대시보드: 그 메시지의 결과를 미리 고른 만들기 창을 연다. 없으면 버튼을 보이지 않는다. */
  onOpenDashboardOffer?: (offer: DashboardOffer) => void;
};

type ResultPagesProps = {
  analysisResultPages: Record<string, Record<number, AnalysisResultRecord>>;
  analysisResultPageLoadingKey: string | null;
  analysisResultPageError: { key: string; message: string } | null;
  onAnalysisResultPageChange: (runId: string, page: number) => void;
};

/** 채팅 세션 하나의 시간 순 요청/응답 차례(ui-foundation §9.3). */
export function AnalysisConversation({
  runs, sources, pendingRequest, pendingStage = null, failedRequest, locale, copy, dataViewCopy, onRetry, onOpenSettings, actions, display = DEFAULT_RESULT_DISPLAY,
  liveGroups = [], onRetryQuestion, unreadableAnswers = [], ...pages
}: {
  runs: AnalysisRun[];
  /** 이 채팅에서 저장된 내용이 손상돼 불러오지 못한 답: 원래 자리에 질문과 안내를 보인다. */
  unreadableAnswers?: UnreadableRecord[];
  sources: DataSource[];
  pendingRequest: string | null;
  /** 실행 중인 요청의 최근 단계. 첫 단계 전에는 null. */
  pendingStage?: AnalysisProgressStage | null;
  failedRequest: FailedAnalysisRequest | null;
  locale: AppLocale;
  copy: Copy;
  dataViewCopy: DataViewCopy;
  onRetry: (text: string) => void;
  /** 모델 연결 문제로 실패했을 때 "설정 열기" 단추가 연다. */
  onOpenSettings?: () => void;
  actions: ResultActions;
  display?: ResultDisplayPreferences;
  /** 이 채팅에서 앱을 켠 동안 본 한 메시지의 여러 질문(진행·실패 상태). */
  liveGroups?: LiveGroup[];
  /** 묶음의 실패한 질문 하나만 다시 계산한다. */
  onRetryQuestion?: (group: LiveGroup, index: number) => void;
} & ResultPagesProps) {
  const chronologicalRuns = [...runs].sort((left, right) => left.createdAt.localeCompare(right.createdAt));
  // 가장 최근 차례의 질문만 아직 답할 수 있다(나중 요청이 앞의 것을 지나갔다).
  const latestRunId = pendingRequest || failedRequest ? null : chronologicalRuns.at(-1)?.id ?? null;
  const turns = conversationTurns(runs, liveGroups);
  const groupRunIds = turns.flatMap((turn) => turn.kind === "group" ? turn.runs.flatMap((run) => run ? [run.id] : []) : []);
  const corrections = groupCorrections(groupRunIds, runs);
  // 답 하나를 여러 번 정정한 사슬: 대신된 답은 접고 마지막 정정 답에 "현재 답"(묶음의 답과 그 정정은 묶음이 맡는다).
  const chain = correctionChain(runs, new Set([...groupRunIds, ...corrections.hidden]));
  const canAsk = actions.canAsk !== false && !actions.busy;
  // 답 하나를 그리지 못해도 질문은 보이고 다른 답은 그대로다.
  const turnOf = (run: AnalysisRun, subQuestion?: { index: number; total: number }) => (
    <DrawGuard key={run.id} part="answer" copy={copy} resetKey={run} frame={(notice) => (
      <article className="analysis-turn">
        {subQuestion
          ? <p className="analysis-subquestion">{copy.groupQuestionLabel(subQuestion.index + 1, subQuestion.total)} · {run.requestText}</p>
          : <div className="analysis-request" aria-label={copy.yourRequest}>{run.requestText}</div>}
        {notice}
      </article>
    )}>
      <AnalysisConversationTurn
        run={run}
        sources={sources}
        locale={locale}
        copy={copy}
        dataViewCopy={dataViewCopy}
        actions={actions}
        display={display}
        isLatest={run.id === latestRunId}
        answeredLater={laterAnswer(run, chronologicalRuns)}
        subQuestion={subQuestion}
        correctsGroupAnswer={corrections.hidden.has(run.id)}
        replacedBy={chain.replacedBy.has(run.id)}
        isCurrentAnswer={chain.current.has(run.id)}
        {...pages}
      />
    </DrawGuard>
  );
  const groupOf = (turn: Extract<ConversationTurn, { kind: "group" }>) => (
    <DrawGuard key={turn.groupId} part="answer" copy={copy} resetKey={runs} frame={(notice) => (
      <article className="analysis-turn">
        <div className="analysis-request" aria-label={copy.yourRequest}>{turn.text}</div>
        {notice}
      </article>
    )}>
      <AnalysisGroupTurn
        turn={turn}
        latestAnswers={corrections.latest}
        sources={sources}
        copy={copy}
        canRetry={canAsk}
        actions={actions}
        onRetryQuestion={onRetryQuestion}
        renderRun={(run, index) => turnOf(run, { index, total: turn.total })}
      />
    </DrawGuard>
  );

  return (
    <div className="analysis-conversation" aria-label={copy.analysisConversation}>
      {placedAmongTurns(turns, unreadableAnswers).map((entry) => "item" in entry
        ? <UnreadableAnswer key={entry.item.id} record={entry.item} copy={copy} canAsk={canAsk} onAskAgain={actions.onAskSuggestion} />
        : entry.turn.kind === "run" ? turnOf(entry.turn.run) : groupOf(entry.turn))}
      {failedRequest && !pendingRequest && (
        <article className="analysis-turn">
          <div className="analysis-request" aria-label={copy.yourRequest}>{failedRequest.text}</div>
          <AnalysisFailureNotice failedRequest={failedRequest} copy={copy} canRetry={canAsk} onRetry={onRetry} onOpenSettings={onOpenSettings} />
        </article>
      )}
      {pendingRequest && (
        <article className="analysis-turn">
          <div className="analysis-request" aria-label={copy.yourRequest}>{pendingRequest}</div>
          <section className="analysis-response analysis-pending" aria-label={copy.analysisResponse}>
            <LoadingState label={pendingStage ? copy.progressStages[pendingStage] : copy.analyzing} lines={2} delayMs={0} />
          </section>
        </article>
      )}
    </div>
  );
}

/**
 * 한 메시지의 여러 질문: 원래 메시지 말풍선 하나 아래 질문 번호 순서로 답을 둔다. 답이 아직 없는 질문은 진행 상태
 * (대기·단계·실패·취소)를 보이고, 실패한 질문만 다시 시도할 수 있다. 상한을 넘어 계산하지 않은 질문은 끝에 알린다.
 */
function AnalysisGroupTurn({ turn, latestAnswers, sources, copy, canRetry, actions, onRetryQuestion, renderRun }: {
  turn: Extract<ConversationTurn, { kind: "group" }>;
  /** 정정해 다시 계산한 묶음 답(묶음 답 id → 최신 정정 답). 맞아요는 이 답을 저장한다. */
  latestAnswers: Map<string, AnalysisRun>;
  sources: DataSource[];
  copy: Copy;
  canRetry: boolean;
  actions: ResultActions;
  onRetryQuestion?: (group: LiveGroup, index: number) => void;
  renderRun: (run: AnalysisRun, index: number) => ReactNode;
}) {
  const errorSentence = useErrorSentence();
  const done = answeredCount(turn);
  const live = turn.live;
  // 답마다 읽은 데이터. 서로 다르면 사용자가 같은 데이터를 센 것으로 읽지 않게 알린다(같으면 알리지 않는다).
  const dataPerAnswer = turn.runs.flatMap((run, index) => {
    const names = run && isSavableRun(run) ? usedDataNames(run.plan, run.selectedSourceIds, sources).join(", ") : "";
    return names ? [{ index: index + 1, names }] : [];
  });
  const dataDiffers = new Set(dataPerAnswer.map((item) => item.names)).size > 1;
  return (
    <section className="analysis-group" aria-label={turn.text}>
      <div className="analysis-turn analysis-group-head">
        <div className="analysis-request" aria-label={copy.yourRequest}>{turn.text}</div>
        {done < turn.total && <p className="analysis-group-progress text-secondary" role="status">{copy.groupProgress(done, turn.total)}</p>}
      </div>
      {turn.runs.map((run, index) => {
        if (run) return renderRun(run, index);
        const item = live?.items[index];
        if (!live || !item || !item.question) return null;
        const label = `${copy.groupQuestionLabel(index + 1, turn.total)} · ${item.question}`;
        const waitsFor = item.dependsOn.length > 0 && item.status === "QUEUED" ? copy.groupQuestionWaitsFor(item.dependsOn.map((at) => at + 1).join(", ")) : null;
        // 앞 질문의 답이 없으면 이 질문은 다시 계산해도 같은 이유로 실패한다: 앞 질문을 먼저 다시 시도하게 한다.
        const missing = missingAnswers(turn, index);
        return (
          <article key={`${turn.groupId}-${index}`} className="analysis-turn">
            <p className="analysis-subquestion">{label}</p>
            <section className="analysis-response analysis-pending" aria-label={copy.analysisResponse}>
              {item.status === "RUNNING" && <LoadingState label={item.stage ? copy.progressStages[item.stage] : copy.analyzing} lines={2} delayMs={0} />}
              {item.status === "QUEUED" && <p className="text-secondary" role="status">{waitsFor ?? copy.groupQuestionQueued}</p>}
              {item.status === "CANCELED" && <p className="text-secondary">{copy.groupQuestionCanceled}</p>}
              {item.status === "FAILED" && (
                <InlineNotice
                  tone="danger"
                  title={copy.groupQuestionFailed}
                  detail={item.error === DEPENDENCY_FAILED_MESSAGE ? copy.groupDependencyFailed : item.error && errorSentence(item.error)}
                  actions={onRetryQuestion && missing.length === 0 ? (
                    <Button variant="secondary" icon={RefreshCw} disabled={!canRetry} onClick={() => onRetryQuestion(live, index)}>{copy.groupRetryQuestion}</Button>
                  ) : onRetryQuestion ? (
                    <span className="text-secondary">{copy.groupRetryEarlierFirst(missing.map((at) => at + 1).join(", "))}</span>
                  ) : undefined}
                />
              )}
            </section>
          </article>
        );
      })}
      {turn.skipped.length > 0 && (
        <InlineNotice tone="info" title={copy.groupSkipped(turn.skipped.length)} detail={turn.skipped.join(" · ")} />
      )}
      {done === turn.total && dataDiffers && (
        <InlineNotice tone="info" title={copy.groupDataDiffers} detail={copy.groupDataDiffersDetail(dataPerAnswer)} />
      )}
      {/* 묶음 전체의 맞아요/정정: 모든 질문이 끝난 뒤, 묶음 하나에 한 쌍. */}
      {done === turn.total && actions.onSaveAnswers && (
        <AnswerCheckBar
          items={turn.runs.flatMap((run, index) => run ? [{ index: index + 1, run: latestAnswers.get(run.id) ?? run }] : [])}
          copy={copy}
          busy={actions.busy}
          canAsk={actions.canAsk !== false}
          onSave={actions.onSaveAnswers}
          onFix={actions.onFixAnswer}
        />
      )}
    </section>
  );
}

/** sidecar 스케줄러가 앞 질문의 답이 없어 계산하지 않은 질문에 남기는 이유(group_schedule.py `DEPENDENCY_FAILED`). 화면 언어로 바꿔 보인다. */
const DEPENDENCY_FAILED_MESSAGE = "This question needs the answer to an earlier question in the same message, which could not be computed.";

/**
 * 분류된 메시지, 보조 세부로 backend 텍스트, 다시 시도가 있는 실패한 실행
 * (ui-foundation §8). 입력창이 있는 모든 view에 보인다.
 * 모델 연결 문제(key 거부·한도 없음·요청 제한 등)로 실패했으면 그 원인을 제목으로, 할 일을 첫 줄로 보이고, key·모델 문제면
 * 다시 시도 옆에 "설정 열기"를 둔다(2026-12-01 사용자 요청). 그 밖의 실패는 지금처럼 일반 제목이다.
 */
export function AnalysisFailureNotice({ failedRequest, copy, showRequest = false, canRetry = true, onRetry, onOpenSettings }: {
  failedRequest: FailedAnalysisRequest;
  copy: Copy;
  /** 다시 시도할 수 있는가(질문할 수 있는 조건과 같다). 아니면 다시 시도를 잠그고 설정 열기는 그대로 둔다. */
  canRetry?: boolean;
  /** 대화(와 그 요청 말풍선)가 보이지 않을 때 요청 텍스트를 다시 보여 준다. */
  showRequest?: boolean;
  onRetry: (text: string) => void;
  onOpenSettings?: () => void;
}) {
  const errorSentence = useErrorSentence();
  const llmKind = classifyLlmConnectionError(failedRequest.message);
  const llm = llmKind === "unknown" ? null : llmKind;
  return (
    <InlineNotice
      tone="danger"
      title={llm ? copy.gptConnectionErrors[llm] : copy.analysisFailedTitle}
      detail={<>
        {showRequest && <>{copy.yourRequest}: {failedRequest.text}<br /></>}
        {llm ? copy.gptConnectionFixes[llm] : copy.analysisFailedHint}<br />{errorSentence(failedRequest.message)}
      </>}
      actions={<>
        <Button variant="secondary" icon={RefreshCw} disabled={!canRetry} onClick={() => onRetry(failedRequest.text)}>{copy.tryAgain}</Button>
        {llm && isFixedInSettings(llm) && onOpenSettings && <Button variant="secondary" onClick={onOpenSettings}>{copy.openSettingsAction}</Button>}
      </>}
    />
  );
}

function AnalysisConversationTurn({
  run, sources, locale, copy, dataViewCopy, actions, display, isLatest, answeredLater, subQuestion, correctsGroupAnswer,
  replacedBy = false, isCurrentAnswer = false, ...pages
}: {
  run: AnalysisRun;
  sources: DataSource[];
  locale: AppLocale;
  copy: Copy;
  dataViewCopy: DataViewCopy;
  actions: ResultActions;
  display: ResultDisplayPreferences;
  /** 채팅의 가장 최근 차례: 그 되묻기만 아직 답할 수 있다. */
  isLatest: boolean;
  /** 나중 차례가 이 차례의 되묻기에 준 답. 있으면. */
  answeredLater: string | null;
  /** 묶음의 한 답을 정정해 다시 계산한 답이면 자기 맞아요/정정을 두지 않는다(묶음에 한 쌍). */
  correctsGroupAnswer?: boolean;
  /** 나중의 정정 답이 이 답을 대신했다(correctionChain): 한 줄로 접고, 펼쳐도 맞아요/정정은 두지 않는다(이미 저장한 답이면 저장 해제만). */
  replacedBy?: boolean;
  /** 다른 답을 정정해 대신한 마지막 답: "현재 답"을 붙인다. */
  isCurrentAnswer?: boolean;
  /** 한 메시지의 여러 질문 중 하나면 그 번호(0부터)와 질문 수: 요청 말풍선 대신 질문 줄을 보인다. */
  subQuestion?: { index: number; total: number };
} & ResultPagesProps) {
  const chartRef = useRef<HTMLDivElement>(null);
  const [showReplaced, setShowReplaced] = useState(false);
  const result = run.result;
  const details = display.showDeveloperDetails;
  const sourceNames = selectedSourceNames(run, sources);
  // 집계 설명: 답이 읽은 데이터(테이블·컬렉션·파일). 집계 쿼리: 답을 만든 질의(result-display.md).
  const dataNames = usedDataNames(run.plan, run.selectedSourceIds, sources);
  const queries = executedQueries(run.plan, result);
  const staleNames = sourceNamesFor(run.staleSourceIds ?? [], sources);
  // GPT가 요청에 맞는 프로젝트 데이터를 찾지 못했다: 빈 질의 결과가 아니라 답이다.
  const noMatchingData = result.planning?.outcome === "NO_MATCHING_DATA";
  // GPT가 요청이 뜻하는 측정값을 물었다. 아무것도 실행하지 않았다(답은 버튼이나 입력창에서 온다).
  const clarification = clarificationOf(run);
  // 원인·이유를 묻는 질문: 아무것도 실행하지 않았고 비교 집계 질문만 제안한다.
  const whyGuide = whyGuideOf(run);
  // 앞 답을 대시보드에 넣어 달라는 말뿐: 계산하지 않았고 추가 결과만 알린다.
  const dashboardOnly = result.planning?.outcome === "DASHBOARD_ADD";
  // 예전 답이 말로 만든 대시보드(읽기 전용 알림). 지금은 만들지 않고 만들기 창을 제안한다(dashboardOffer).
  const dashboardAdded = result.planning?.dashboardAdded;
  const dashboardOffer = result.planning?.dashboardOffer;
  const dashboardAddFailed = Boolean(result.planning?.dashboardAddError);
  const chosenAnswer = result.planning?.clarificationAnswer?.answer;
  // 결과 검사에서 계산 문제가 남았다: 결과를 정상 답처럼 보여 주지 않는다(답 문장·차트·확인·대시보드 추가 없음).
  const failedCorrection = failedCorrectionOf(run);
  const layout = resultLayout(result, display);
  const periodLines = appliedPeriodLines(result.planning, locale, copy);
  // 계산 근거: 사용한 정의(미확인 표시), 이번 계산 변경, 고친 질의에서 달라진 기준, 저장한 답으로 계산했는지.
  // 되묻지 않고 답하므로(2026-11-25 "답 먼저") 어떤 기준으로 계산했는지를 늘 보인다: 이어 계산한 질문, "최근"의 기간, 코드표 대응.
  const basisLines = [
    ...followUpLines(result.planning, copy).map((line) => ({ line, label: copy.basisLabel })),
    ...recentPeriodLines(result.planning, locale, copy).map((line) => ({ line, label: copy.basisLabel })),
    ...codeMappingLines(result.planning, copy).map((line) => ({ line, label: copy.basisLabel })),
    // 사용자가 저장한 답으로 계산한 것은 늘 알린다. 저장 없이 다시 쓴 예전 기록은 상세 정보를 켠 경우에만.
    ...(details || result.planning?.reuse?.reusedFrom?.confirmed ? reuseLines(result.planning, locale, copy) : []).map((line) => ({ line, label: copy.reuseLabel })),
    ...definitionLines(result.planning, copy).map((line) => ({ line, label: copy.definitionUsedLabel })),
    ...overrideLines(result.planning, copy).map((line) => ({ line, label: copy.overrideLabel })),
    ...correctionChangeLines(result.planning, locale, copy).map((line) => ({ line, label: copy.correctionChangesLabel })),
  ];
  // 기준 줄: 데이터·방법·기간(AIDA가 계산)·질의에서 읽은 조건/집계/묶음/정렬·정의와 이번 계산 변경.
  // AI가 스스로 고른 뜻은 사용자가 확인할 것이라 맨 앞에 둔다.
  const chosenLines = chosenReadingLines(result.planning, copy);
  const criteriaList: CriteriaRow[] = [
    ...(chosenLines.length > 0 ? [{ key: "chosen", label: copy.chosenReadingLabel, items: chosenLines }] : []),
    ...(dataNames.length > 0 ? [{ key: "data", label: copy.criteriaData, items: [dataNames.join(", ")], ariaLabel: copy.dataUsed }] : []),
    ...(layout.approachText ? [{ key: "method", label: copy.criteriaMethod, items: [layout.approachText] }] : []),
    ...periodLines.map((line, index) => ({ key: `period-${index}`, label: "", items: [line], ariaLabel: copy.appliedPeriodLabel })),
    ...criteriaRows(result.planning?.criteria, copy),
    ...basisLines.map(({ line, label }, index) => ({ key: `basis-${index}`, label: "", items: [line], ariaLabel: label })),
  ];
  const answerText = failedCorrection ? null : layout.answerText;
  const showChart = layout.showChart && !failedCorrection;
  const table = (
    <AnalysisResultTable
      runId={run.id}
      plan={run.plan}
      result={result}
      loadedPages={pages.analysisResultPages[run.id] ?? {}}
      loadingKey={pages.analysisResultPageLoadingKey}
      error={pages.analysisResultPageError}
      locale={locale}
      copy={copy}
      dataViewCopy={dataViewCopy}
      onPageChange={pages.onAnalysisResultPageChange}
    />
  );
  const hasRows = result.columns.length > 0;
  // 저장할 수 있는 답: 질의를 실행해 결과가 있는 답(계산하지 않았거나 고치지 못한 답은 아니다).
  const savable = isSavableRun(run);
  const saved = Boolean(run.confirmedAt);
  const request = subQuestion
    ? <p className="analysis-subquestion">{copy.groupQuestionLabel(subQuestion.index + 1, subQuestion.total)} · {run.requestText}</p>
    : <div className="analysis-request" aria-label={copy.yourRequest}>{run.requestText}</div>;

  // 정정으로 대신된 답: 질문은 남기고 답은 한 줄로 접는다(기록은 그대로, 펼쳐 볼 수 있음).
  if (replacedBy && !showReplaced) {
    return (
      <article className="analysis-turn">
        {request}
        <section className="analysis-response analysis-replaced" aria-label={copy.analysisResponse}>
          <Badge>{copy.answerReplaced}</Badge>
          {saved && <Badge tone="success">{copy.checkRightSaved}</Badge>}
          <span className="analysis-replaced-detail">{copy.answerReplacedDetail}</span>
          <Button variant="ghost" aria-expanded={false} onClick={() => setShowReplaced(true)}>{copy.showReplacedAnswer}</Button>
        </section>
      </article>
    );
  }

  return (
    <article className="analysis-turn">
      {request}
      <section className="analysis-response" aria-label={copy.analysisResponse}>
        <p className="analysis-summary">
          <strong>{copy.analysisResultTitle}</strong>
          {isCurrentAnswer && <Badge tone="success">{copy.currentAnswer}</Badge>}
          {replacedBy && (
            <>
              <Badge>{copy.answerReplaced}</Badge>
              <Button variant="ghost" aria-expanded onClick={() => setShowReplaced(false)}>{copy.hideReplacedAnswer}</Button>
            </>
          )}
          {details && !noMatchingData && !clarification && !whyGuide && !dashboardOnly && <span className="analysis-summary-meta">{copy.rowsScanned(formatCount(result.scannedRows, locale), result.scannedRows)}</span>}
        </p>
        {staleNames && <InlineNotice tone="warning" title={copy.resultSourceSchemaChanged} detail={copy.resultSourceSchemaChangedDetail(staleNames)} />}
        {chosenAnswer && <p className="text-secondary" aria-label={copy.clarificationChosenLabel}>{copy.clarificationChosen(chosenAnswer)}</p>}
        {/* 1. 답 먼저. 어떤 기준으로 계산했는지는 답 아래 "기준"에 있다. */}
        {answerText && <AnalysisAnswer result={result} text={answerText} copy={copy} />}
        {answerText && layout.alternative && (
          <p className="analysis-alternative" aria-label={copy.alternativeReading}>
            <strong>{copy.alternativeReading}</strong> {layout.alternative.approach} {layout.alternative.text}
          </p>
        )}
        <InsightAnswer insight={result.insight} investigation={result.investigation} copy={copy} details={details} />
        {/* 2. 차트, 요청이 원했을 때만. */}
        {!failedCorrection && layout.chartUnavailableReason && <InlineNotice tone="info" title={copy.chartUnavailableTitle} detail={layout.chartUnavailableReason} />}
        {showChart && <div ref={chartRef}><ChartSpecRenderer spec={result.chartSpec!} copy={copy} locale={locale} timeField={timeColumn(run.plan, result)} /></div>}
        {/* 3. 기준(질의에서 읽은 사실)과 맞아요/정정, 그 아래 상세 표: 설정에 따라, 답만으로 결과를 다 전하지 못할 때마다, 차트 아래에서는 접힌 채로. */}
        {!noMatchingData && !clarification && !whyGuide && !dashboardOnly && (
          <CriteriaPanel rows={criteriaList} partial={(result.planning?.criteria?.steps ?? 1) > 1} copy={copy} />
        )}
        {!subQuestion && !correctsGroupAnswer && !replacedBy && actions.onSaveAnswers && (
          <AnswerCheckBar items={[{ index: 1, run }]} copy={copy} busy={actions.busy} canAsk={actions.canAsk !== false}
            onSave={actions.onSaveAnswers} onFix={actions.onFixAnswer} />
        )}
        {/* 대신된 답을 새로 저장하거나 정정하지는 않지만, 정정 전에 저장해 둔 답이면 그 저장을 거둘 수 있어야 한다(저장한 답은 다시 쓰일 수 있다). */}
        {replacedBy && saved && (actions.onSaveAnswers || actions.onSaveAnswer) && (
          <div className="answer-check-bar">
            <Button variant="secondary" icon={CircleCheck} aria-pressed disabled={actions.busy} title={copy.savedAnswerHint}
              onClick={() => actions.onSaveAnswers ? actions.onSaveAnswers([{ run, saved: false }]) : actions.onSaveAnswer?.(run, false)}>
              {copy.checkRightSaved}
            </Button>
          </div>
        )}
        {failedCorrection ? (
          <>
            <InlineNotice
              tone="warning"
              title={copy.correctionFailedTitle}
              detail={[...(failedCorrection.remaining ?? []).map((finding) => checkFindingText(finding, copy)), copy.correctionFailedHint].join(". ")}
            />
            {hasRows && <Disclosure summary={copy.correctionFailedResult}>{table}</Disclosure>}
            <AggregationDetail queries={queries} copy={copy} />
          </>
        ) : clarification ? (
          <InlineNotice
            tone="info"
            title={clarification.question}
            detail={isLatest ? copy.clarificationHint : answeredLater ? copy.clarificationAnsweredBelow(answeredLater) : copy.clarificationPassed}
            actions={isLatest ? clarification.options.map((option) => (
              <Button key={option} variant="secondary" disabled={actions.busy || actions.canAsk === false} onClick={() => actions.onAnswerClarification(run, option)}>{option}</Button>
            )) : undefined}
          />
        ) : dashboardOnly ? null : whyGuide ? (
          <InlineNotice
            tone="info"
            title={copy.whyUnsupportedTitle}
            detail={whyGuide.suggestions.length > 0 ? copy.whyUnsupportedHint : copy.whyUnsupportedNoSuggestion}
            actions={whyGuide.suggestions.length > 0 ? whyGuide.suggestions.map((suggestion) => (
              <Button key={suggestion} variant="secondary" disabled={actions.busy || actions.canAsk === false} onClick={() => actions.onAskSuggestion(suggestion)}>{suggestion}</Button>
            )) : undefined}
          />
        ) : noMatchingData ? (
          <InlineNotice tone="info" title={copy.noMatchingDataTitle} detail={result.planning?.cannotAnswerReason || copy.noMatchingDataHint} />
        ) : (
          <>
            {/* 상세 결과표: 설정이나 답만으로 결과를 전하지 못할 때는 펼쳐 두고, 아니면 결과마다 닫힌 여닫이로 둔다(답이 "외 N개"로 줄인 항목도 여기서 본다). */}
            {!hasRows ? <p className="text-secondary">{copy.noRowsMatchedAnalysis}</p> : layout.showTable ? table : (
              <Disclosure summary={copy.resultTableSection(formatCount(resultRowCount(result), locale))} className="result-table-section">{table}</Disclosure>
            )}
            {/* 집계 쿼리: 늘 보이고 닫혀 있다. */}
            <AggregationDetail queries={queries} copy={copy} />
          </>
        )}
        {/* 말로 요청한 대시보드 추가의 결과: 계산한 결과가 함께 있으면 대시보드 탭에서 볼 수 있어 알리지 않는다. 앞 답만 넣은 메시지는 보일 것이 이 알림뿐이다. */}
        {dashboardAdded && result.planning?.outcome === "DASHBOARD_ADD" && (
          <InlineNotice
            tone="success"
            title={(dashboardAdded.created ? copy.dashboardCreatedByRequest : copy.dashboardAddedByRequest)(dashboardAdded.dashboardName)}
            role="status"
            detail={dashboardAdded.questions?.length ? (
              // 어느 저장한 답을 담았는지: 말한 기준으로 AIDA가 골랐으므로 사용자가 확인할 수 있어야 한다.
              <>
                {copy.dashboardUsedSavedAnswers(dashboardAdded.questions.length)}
                {dashboardAdded.questions.map((question, index) => <span key={index} className="ui-notice-line">{question}</span>)}
              </>
            ) : undefined}
          />
        )}
        {/* 말로 요청한 대시보드: 에이전트가 판을 짜지 않는다. 그 메시지의 결과를 미리 고른 만들기 창을 열어 사용자가 이름·결과를 확인하고 만든다. */}
        {dashboardOffer && dashboardOffer.runIds.length > 0 && (
          <InlineNotice
            tone="info"
            role="status"
            title={copy.dashboardOffered(dashboardOffer.runIds.length)}
            detail={dashboardOffer.questions?.length ? (
              <>
                {copy.dashboardOfferHint}
                {dashboardOffer.questions.map((question, index) => <span key={index} className="ui-notice-line">{question}</span>)}
              </>
            ) : copy.dashboardOfferHint}
            actions={actions.onOpenDashboardOffer ? (
              <Button variant="secondary" icon={LayoutDashboard} disabled={actions.busy} onClick={() => actions.onOpenDashboardOffer?.(dashboardOffer)}>
                {copy.createDashboardFromOffer}
              </Button>
            ) : undefined}
          />
        )}
        {dashboardAddFailed && <InlineNotice tone="warning" title={copy.dashboardAddByRequestFailed} detail={copy.dashboardAddByRequestFailedHint} />}
        {/* 정정 답이 대시보드 카드를 덮어썼다: 사용자는 대시보드를 열기 전에는 알 수 없으므로 어느 대시보드의 카드가 바뀌었는지 알린다. */}
        {result.planning?.dashboardCorrected && (
          <InlineNotice tone="success" role="status" title={copy.dashboardCardsCorrected(result.planning.dashboardCorrected.dashboards.map((board) => board.dashboardName))} />
        )}
        {/* 4. 필요할 때만 안내. */}
        <PlanningNotes planning={result.planning} copy={copy} details={details} />
        {details && run.repaired && <InlineNotice tone="info" title={copy.planRepaired} detail={run.repairNote ?? undefined} />}
        <div className="analysis-actions">
          {/* 맞는 답으로 저장은 아래 맞아요/정정 줄이 한다(onSaveAnswers가 없는 화면에서만 예전 버튼). */}
          {savable && !replacedBy && actions.onSaveAnswer && !actions.onSaveAnswers && (
            <Button variant={saved ? "secondary" : "ghost"} icon={saved ? CircleCheck : undefined} aria-pressed={saved} disabled={actions.busy}
              title={saved ? copy.savedAnswerHint : copy.saveAnswerHint} onClick={() => actions.onSaveAnswer?.(run, !saved)}>
              {saved ? copy.savedAnswer : copy.saveAnswer}
            </Button>
          )}
          {showChart && (
            <>
              <Button variant="secondary" icon={ImageDown} disabled={actions.busy}
                onClick={() => chartRef.current && actions.onSaveImage(run, chartRef.current, false)}>
                {copy.saveImage}
              </Button>
              <Button variant="ghost" disabled={actions.busy}
                onClick={() => chartRef.current && actions.onSaveImage(run, chartRef.current, true)}>
                {copy.saveImageAs}
              </Button>
              {actions.onEditChartLook && looksFor(result.chartSpec!.kind).length > 0 && (
                <Button variant="ghost" disabled={actions.busy} onClick={() => actions.onEditChartLook?.(run)}>{copy.editChartLook}</Button>
              )}
            </>
          )}
        </div>
        {details && (
          <Disclosure summary={copy.executionDetails}>
            <KeyValueList entries={[
              { key: "sources", label: copy.dataUsed, value: sourceNames || NULL_DISPLAY },
              {
                key: "operations",
                label: copy.operations,
                value: run.plan.operations.map((operation) => enumLabel(copy.capabilities, operation.operation.toUpperCase())).join(", ") || copy.none,
              },
              { key: "coverage", label: copy.coverage, value: enumLabel(copy.coverageLabels, result.coverage) ?? NULL_DISPLAY },
              { key: "page-size", label: copy.pageSize, value: formatCount(run.plan.resultLimit, locale) },
              // 엔진이 보고한 세부는 원래 키 그대로 둔다(내부용, 기본은 접힘).
              ...Object.entries(result.executionDetail).map(([key, value]) => ({ key: `detail-${key}`, label: key, value: displayValue(value) })),
            ]} />
          </Disclosure>
        )}
      </section>
    </article>
  );
}

const insightTones: Record<string, Tone> = {
  sufficient: "success",
  needs_follow_up: "warning",
  limited: "warning",
  failed: "danger",
  cancelled: "neutral",
};

/**
 * 모델이 찾지 못한 용어와 값은 항상 보여 준다(result-display.md §안내). 어느 모델이
 * 계획했는지와 그 가정은 내부용이며 "상세 정보 표시"에서만 나온다.
 */
function PlanningNotes({ planning, copy, details }: { planning?: AnalysisPlanningRecord | null; copy: Copy; details: boolean }) {
  if (!planning || planning.planner !== "LLM") return null;
  const assumptions = details ? textList(planning.assumptions) : [];
  // 저장값을 보고도 모델이 맞추지 못한 값만 보여 준다.
  const missingValues = (Array.isArray(planning.valueChecks) ? planning.valueChecks : [])
    .filter((check) => check.resolution === "NOT_FOUND")
    .flatMap((check) => textList(check.values));
  const unmatched = [...new Set([...textList(planning.unmatchedTerms), ...missingValues.map(copy.valueNotInData)])];
  if (!details && unmatched.length === 0) return null;
  return (
    <section className="analysis-section" aria-label={copy.planningAssumptions}>
      {details && <p className="analysis-summary-meta">{copy.plannedByModel(planning.model)}</p>}
      {assumptions.length > 0 && <TextBlock title={copy.planningAssumptions} items={assumptions} />}
      {unmatched.length > 0 && <InlineNotice tone="warning" title={copy.planningUnmatched} detail={unmatched.join(", ")} />}
    </section>
  );
}

/** why 질문의 답: 요약, 발견, 중요한 한계. 상태와 단계는 내부용이다. */
function InsightAnswer({ insight, investigation, copy, details }: { insight?: InsightResultRecord | null; investigation?: InvestigationRecord | null; copy: Copy; details: boolean }) {
  if (!insight) return null;
  const summary = firstText(insight.summary, insight.conclusion, insight.headline);
  const findings = Array.isArray(insight.findings) ? insight.findings : [];
  const limitations = textList(insight.limitations);
  // 예전 심층 해석 모드만 썼다. 그때 저장된 결과는 계속 보여 준다.
  const hypotheses = textList(insight.hypotheses);
  const implications = textList(insight.implications);
  const nextQuestions = textList(insight.nextQuestions);
  const terminationReason = firstText(insight.terminationReason, investigation?.terminationReason);
  const steps = Array.isArray(investigation?.steps) ? investigation.steps : [];
  const status = insight.status ? copy.insightStatuses[insight.status] : undefined;

  return (
    <section className="analysis-section" aria-label={copy.insight}>
      {details && status && <Badge tone={insightTones[insight.status!] ?? "neutral"}>{status}</Badge>}
      {/* insight 텍스트가 답이며, sidecar가 쓴 그대로 보여 준다. */}
      {summary && <p className="analysis-answer" aria-label={copy.answer}>{summary}</p>}
      {findings.length > 0 && <TextBlock title={copy.findings} items={findings.map((finding) => findingText(finding, copy))} />}
      {limitations.length > 0 && <TextBlock title={copy.limitations} items={limitations} />}
      {(hypotheses.length > 0 || implications.length > 0 || nextQuestions.length > 0) && (
        <div className="analysis-deep" aria-label={copy.interpretationExtras}>
          {hypotheses.length > 0 && <TextBlock title={copy.hypotheses} note={copy.hypothesesNote} items={hypotheses} />}
          {implications.length > 0 && <TextBlock title={copy.implications} items={implications} />}
          {nextQuestions.length > 0 && <TextBlock title={copy.nextQuestions} items={nextQuestions} />}
        </div>
      )}
      {details && (steps.length > 0 || terminationReason) && (
        <Disclosure summary={copy.investigationSteps}>
          {steps.length > 0 && (
            <ol className="analysis-list">
              {steps.map((step, index) => <li key={step.id ?? step.stepId ?? index}>{stepRequestText(step) ?? copy.stepLabel(index + 1)}</li>)}
            </ol>
          )}
          {terminationReason && <KeyValueList entries={[{ key: "stop", label: copy.stopReason, value: terminationReason }]} />}
        </Disclosure>
      )}
    </section>
  );
}

function TextBlock({ title, note, items }: { title: string; note?: string; items: string[] }) {
  return (
    <div className="analysis-section">
      <h4 className="analysis-section-title">{title}</h4>
      {note && <p className="analysis-summary-meta">{note}</p>}
      <ul className="analysis-list">{items.map((item, index) => <li key={index}>{item}</li>)}</ul>
    </div>
  );
}

function firstText(...values: unknown[]): string | null {
  return values.find((value): value is string => typeof value === "string" && value.trim().length > 0)?.trim() ?? null;
}

function textList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.map((item) => typeof item === "string" ? item : item && typeof item === "object" ? firstText((item as Record<string, unknown>).text, (item as Record<string, unknown>).statement, (item as Record<string, unknown>).reason) : null).filter((item): item is string => Boolean(item));
}

function findingText(finding: InsightFinding, copy: Copy): string {
  return firstText(finding.statement, finding.text, finding.conclusion, finding.message) ?? copy.unspecifiedFinding;
}

function stepRequestText(step: { request?: string | Record<string, unknown>; requestText?: string }): string | null {
  if (typeof step.request === "string") return firstText(step.requestText, step.request);
  if (step.request && typeof step.request === "object") {
    return firstText(step.requestText, step.request.question, step.request.requestText);
  }
  return firstText(step.requestText);
}

/** 표 아래에 범위 요약 하나와 페이지 이동이 있는 페이지 단위 결과 행(§9.1). */
export function AnalysisResultTable({
  runId, plan, result, loadedPages, loadingKey, error, locale, copy, dataViewCopy, onPageChange,
}: {
  runId: string;
  plan: AnalysisPlanRecord;
  result: AnalysisResultRecord;
  loadedPages: Record<number, AnalysisResultRecord>;
  loadingKey: string | null;
  error: { key: string; message: string } | null;
  locale: AppLocale;
  copy: Copy;
  dataViewCopy: DataViewCopy;
  onPageChange: (runId: string, page: number) => void;
}) {
  const [requestedPage, setRequestedPage] = useState(0);
  useEffect(() => setRequestedPage(0), [runId]);
  const pageSize = Math.max(1, result.rowLimit);
  const discoveredRowCount = Object.values(loadedPages).find((resultPage) => resultPage.rowCount && resultPage.rowCount > 0)?.rowCount;
  const reportedRowCount = result.rowCount && result.rowCount > 0 ? result.rowCount : discoveredRowCount;
  const rowCount = reportedRowCount && reportedRowCount >= result.rows.length
    ? reportedRowCount
    : result.truncated ? result.rows.length + 1 : result.rows.length;
  const totalPages = Math.max(1, Math.ceil(rowCount / pageSize));
  const page = Math.min(requestedPage, totalPages - 1);
  const currentResult = page === 0 ? result : loadedPages[page];
  const rows = currentResult?.rows ?? [];
  const pageKey = `${runId}:${page}`;
  const errorSentence = useErrorSentence();
  const isLoading = loadingKey === pageKey;
  const pageError = error?.key === pageKey ? error.message : null;
  const start = rows.length > 0 ? page * pageSize + 1 : 0;
  const end = page * pageSize + rows.length;

  // 이 페이지의 날짜·비율 컬럼은 차트와 같은 규칙(결과 의미, 예전 결과는 계획의 시간 컬럼)으로 보인다.
  const display = columnDisplay({ columns: result.columns, rows, fieldMeanings: result.chartSpec?.fieldMeanings }, timeColumn(plan, result));
  // 시간·주기 컬럼(연도 2026, 시각 13)은 숫자여도 측정값으로 묶지 않는다.
  const measures = withoutTimed(measureColumns(plan, result), display);
  const cellContext = { measures, units: resultUnits(result.chartSpec), ...display };

  const selectPage = (pageNumber: number) => {
    setRequestedPage(pageNumber);
    if (pageNumber !== 0 && !loadedPages[pageNumber]) onPageChange(runId, pageNumber);
  };

  return (
    <>
      <DataTable
        ariaLabel={copy.analysisResultTable}
        columns={result.columns.map((column) => ({ key: column, label: columnLabel(result, column), numeric: measures.has(column) || undefined }))}
        rows={rows.map((row) => result.columns.map((column) => formatResultCell(row[column], column, cellContext, locale)))}
        footer={(
          <>
            <span className="ui-table-range">
              {rows.length > 0
                ? copy.rangeSummary(formatCount(start, locale), formatCount(end, locale), formatCount(rowCount, locale))
                : copy.rowsSummary(formatCount(rowCount, locale), rowCount)}
            </span>
            <Pagination
              page={page}
              totalPages={totalPages}
              label={copy.resultPagesLabel}
              previousLabel={dataViewCopy.previousPageRange}
              nextLabel={dataViewCopy.nextPageRange}
              onChange={selectPage}
            />
          </>
        )}
      />
      {isLoading && <LoadingState label={copy.loadingResultPage} lines={1} />}
      {pageError && <InlineNotice tone="danger" title={copy.actionFailed} detail={errorSentence(pageError)} />}
    </>
  );
}

function selectedSourceNames(run: AnalysisRun, sources: DataSource[]): string {
  return sourceNamesFor(run.selectedSourceIds, sources);
}

function sourceNamesFor(sourceIds: string[], sources: DataSource[]): string {
  return sourceIds
    .map((sourceId) => sources.find((source) => source.id === sourceId)?.displayName ?? sourceId)
    .join(", ");
}

/** 여닫이 이름에 쓰는 결과 행 수: 실행이 보고한 전체 행 수, 없으면 저장된 행 수. */
function resultRowCount(result: AnalysisResultRecord): number {
  return result.rowCount && result.rowCount >= result.rows.length ? result.rowCount : result.rows.length;
}
