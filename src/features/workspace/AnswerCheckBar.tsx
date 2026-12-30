import { useState } from "react";
import { Button, CircleCheck } from "../../components/ui";
import type { AnalysisRun } from "../../types/domain";
import { executedQueries } from "./aggregationQuery";
import { failedCorrectionOf } from "./calculationBasis";
import { clarificationOf } from "./clarification";
import type { Copy } from "./i18n";
import { whyGuideOf } from "./whyGuide";

/** 한 메시지의 질문 하나(또는 단일 질문): 화면의 번호(1부터)와 그 실행. */
export type CheckItem = { index: number; run: AnalysisRun };

/**
 * 정정 대상으로 보이는 질문: AIDA가 계산한 질문(이어 읽은 질문이면 `planning.followUp.question`)이고, 없으면 사용자가 쓴 글이다.
 * 정정한 답의 요청 글은 "N번 질문(...)만 다시 계산해줘: ..." 같은 정정 문장이라, 그대로 쓰면 다음 정정 문장에 겹쳐 들어간다.
 */
export function answeredQuestion(run: AnalysisRun): string {
  return run.result.planning?.followUp?.question?.trim() || run.requestText;
}

/** 맞는 답으로 저장할 수 있는 답: 질의를 실행해 결과가 있는 답(계산하지 않았거나 고치지 못한 답은 아니다). */
export function isSavableRun(run: AnalysisRun): boolean {
  const { result } = run;
  const planning = result.planning;
  return executedQueries(run.plan, result).length > 0 && result.columns.length > 0 && !failedCorrectionOf(run)
    && planning?.outcome !== "NO_MATCHING_DATA" && planning?.outcome !== "DASHBOARD_ADD" && !clarificationOf(run) && !whyGuideOf(run);
}

/**
 * 답(들) 아래의 "맞아요 / 정정" 한 쌍. 묶음(한 메시지의 여러 질문)이면 묶음 하나에 한 쌍이다.
 * - 맞아요: 저장할 수 있는 답을 모두 맞는 답으로 저장한다(정정본이 있으면 그 답이 최신이므로 그것). 저장한 뒤에는 번호로 하나씩 거둘 수 있다.
 * - 정정: 대상 번호를 고르고 어떻게 계산할지 쓰면 그 질문만 다시 계산하는 말로 보낸다. 나머지 답은 다시 계산하지 않는다
 *   (같은 질문도 다시 돌리면 답이 달라질 수 있어, 이미 확인한 답을 다시 돌리지 않는다).
 */
export function AnswerCheckBar({ items, copy, busy, canAsk, onSave, onFix }: {
  items: CheckItem[];
  copy: Copy;
  busy: boolean;
  canAsk: boolean;
  onSave: (changes: Array<{ run: AnalysisRun; saved: boolean }>) => void;
  onFix: (message: string, runId: string) => void;
}) {
  const [fixing, setFixing] = useState(false);
  const [target, setTarget] = useState<number>(items[0]?.index ?? 1);
  const [text, setText] = useState("");
  const savable = items.filter((item) => isSavableRun(item.run));
  if (savable.length === 0) return null;
  const savedCount = savable.filter((item) => Boolean(item.run.confirmedAt)).length;
  const allSaved = savedCount === savable.length;
  const many = items.length > 1;
  const targetItem = items.find((item) => item.index === target) ?? items[0];
  const send = () => {
    const note = text.trim();
    // 지금 질문할 수 없으면(분석 중, 모델 없음) 보내지 않고 쓴 글과 창을 그대로 둔다(Ctrl+Enter도 같은 길).
    if (!note || !targetItem || !canAsk) return;
    onFix(copy.checkWrongMessage(many ? targetItem.index : null, answeredQuestion(targetItem.run), note), targetItem.run.id);
    setText("");
    setFixing(false);
  };
  return (
    <div className="answer-check" role="group">
      <div className="answer-check-bar">
        <Button variant={allSaved ? "secondary" : "primary"} icon={allSaved ? CircleCheck : undefined} aria-pressed={allSaved} disabled={busy}
          title={copy.checkRightHint}
          onClick={() => onSave(savable.filter((item) => Boolean(item.run.confirmedAt) === allSaved).map((item) => ({ run: item.run, saved: !allSaved })))}>
          {allSaved ? copy.checkRightSaved : copy.checkRight}
        </Button>
        <Button variant="secondary" aria-expanded={fixing} disabled={busy || !canAsk} onClick={() => setFixing((open) => !open)}>{copy.checkWrong}</Button>
        {many && savedCount > 0 && (
          <span className="answer-check-saved text-secondary">
            {copy.checkSavedCount(savedCount, savable.length)}
            {savable.map((item) => (
              <button key={item.run.id} type="button" className="answer-check-chip" aria-pressed={Boolean(item.run.confirmedAt)} disabled={busy}
                aria-label={copy.checkSavedItem(item.index)} onClick={() => onSave([{ run: item.run, saved: !item.run.confirmedAt }])}>{item.index}</button>
            ))}
          </span>
        )}
      </div>
      {fixing && (
        <div className="answer-check-fix">
          <p className="answer-check-title">{copy.checkWrongTitle}</p>
          {many && (
            <div className="answer-check-targets" role="radiogroup" aria-label={copy.checkWrongTarget}>
              <span className="text-secondary">{copy.checkWrongTarget}</span>
              {items.map((item) => (
                <button key={item.run.id} type="button" role="radio" aria-checked={item.index === target} className="answer-check-target"
                  aria-label={`${copy.checkSavedItem(item.index)}: ${answeredQuestion(item.run)}`} onClick={() => setTarget(item.index)}>
                  <span className="answer-check-number">{item.index}</span>
                  <span className="answer-check-question">{answeredQuestion(item.run)}</span>
                </button>
              ))}
            </div>
          )}
          <textarea className="answer-check-input" rows={2} value={text} placeholder={copy.checkWrongPlaceholder} aria-label={copy.checkWrongTitle}
            onChange={(event) => setText(event.target.value)}
            onKeyDown={(event) => { if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) send(); }} />
          <div className="answer-check-actions">
            <Button variant="primary" disabled={!text.trim() || !canAsk} onClick={send}>{copy.checkWrongSend}</Button>
            <Button variant="ghost" onClick={() => setFixing(false)}>{copy.checkWrongCancel}</Button>
            {many && <span className="text-secondary">{copy.checkWrongRest}</span>}
          </div>
        </div>
      )}
    </div>
  );
}
