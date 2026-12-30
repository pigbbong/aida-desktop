import type { AnalysisRun, AnalysisWhyGuide } from "../../types/domain";

/**
 * "왜?" 질문의 지원 범위 안내(계획 결과 WHY_UNSUPPORTED).
 * AIDA는 원인을 추정하지 않으므로 아무것도 실행하지 않았고, 사용자가 고를 비교 집계 질문만 남는다. 안내가 아니면 null.
 */
export function whyGuideOf(run: AnalysisRun): AnalysisWhyGuide | null {
  const planning = run.result.planning;
  if (planning?.outcome !== "WHY_UNSUPPORTED") return null;
  return { suggestions: planning.whyGuide?.suggestions ?? [] };
}
