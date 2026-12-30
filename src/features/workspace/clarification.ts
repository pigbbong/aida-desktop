import type { AnalysisClarificationAnswer, AnalysisClarificationQuestion, AnalysisRun } from "../../types/domain";

/** 실행의 측정값에 대해 AIDA가 한 질문(계획 결과 NEEDS_CLARIFICATION). 물었으면. */
export function clarificationOf(run: AnalysisRun): AnalysisClarificationQuestion | null {
  const planning = run.result.planning;
  return planning?.outcome === "NEEDS_CLARIFICATION" && planning.clarification ? planning.clarification : null;
}

/** 채팅에서 아직 답을 기다리는 질문: 가장 최근 차례가 물었을 때만. */
export function openClarification(runs: AnalysisRun[]): { run: AnalysisRun; question: AnalysisClarificationQuestion } | null {
  const latest = runs.reduce<AnalysisRun | null>((last, run) => (!last || run.createdAt.localeCompare(last.createdAt) > 0 ? run : last), null);
  const question = latest ? clarificationOf(latest) : null;
  return latest && question ? { run: latest, question } : null;
}

/**
 * 채팅의 나중 차례가 이 실행의 질문에 준 답(그 차례가 같은 질문에 대한 답과 함께
 * 같은 요청을 실행했다). 아무도 답하지 않았으면 null.
 */
export function laterAnswer(run: AnalysisRun, chronologicalRuns: AnalysisRun[]): string | null {
  const question = clarificationOf(run);
  if (!question) return null;
  const answered = chronologicalRuns.find((other) => other.createdAt.localeCompare(run.createdAt) > 0
    && other.requestText === run.requestText && other.result.planning?.clarificationAnswer?.question === question.question);
  return answered?.result.planning?.clarificationAnswer?.answer ?? null;
}

const normalized = (text: string) => text.toLocaleLowerCase().replace(/[\s.,!?~]+/g, "");

// 답 뒤에 와도 여전히 그 답일 뿐인 것("매출 기준으로", "매출로 봐줘", "revenue please").
const ANSWER_ENDINGS = new Set([
  "", "기준", "기준으로", "기준이요", "기준으로요", "으로", "로", "요", "이요", "으로요", "로요",
  "으로해줘", "로해줘", "기준으로해줘", "으로봐줘", "로봐줘", "기준으로봐줘", "으로부탁해", "로부탁해", "기준으로부탁해",
  "please",
]);

/** 입력한 텍스트가 제시한 답 하나인지, 단독이든 짧은 어미가 붙든. 더 긴 문장은 새 질문이다. */
function namesOnly(typed: string, option: string): boolean {
  const text = typed.startsWith("by") && typed.length > 2 ? typed.slice(2) : typed;
  return option.length > 0 && text.startsWith(option) && ANSWER_ENDINGS.has(text.slice(option.length));
}

/**
 * AIDA가 질문한 직후 입력창 텍스트의 의미: 제시한 답 중 하나이면(단독이든 짧은 어미가 붙든:
 * "매출", "매출 기준으로", "by revenue") 답이며 물었던 질문이 그 답으로 다시 돈다. 다른 문장
 * ("매출 추이 보여줘")은 새 질문이고 물었던 질문은 그대로 둔다.
 */
export function composerAnswer(text: string, open: ReturnType<typeof openClarification>): { requestText: string; clarification: AnalysisClarificationAnswer } | null {
  if (!open) return null;
  const typed = normalized(text);
  const named = open.question.options.some((option) => namesOnly(typed, normalized(option)));
  return named ? { requestText: open.run.requestText, clarification: { question: open.question.question, answer: text.trim() } } : null;
}
