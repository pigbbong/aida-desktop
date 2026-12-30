import type { AnalysisRun } from "../../types/domain";
import { isSavableRun } from "./AnswerCheckBar";

/**
 * 묶음(한 메시지의 여러 질문)의 답을 정정해 다시 계산한 답이 그 번호의 최신 답이다.
 * 정정 답은 `planning.followUp`(kind CORRECTION, previousRunId)로 고친 대상을 가리키므로, 묶음의 답에서 시작해 그 고침을 따라간다.
 * - `latest`: 묶음 답의 id → 가장 최근의 저장할 수 있는 정정 답(없으면 항목 없음). 묶음의 "맞아요"는 이 답을 저장한다.
 * - `hidden`: 묶음 답의 정정으로 만든 답의 id. 이 답은 자기 "맞아요/정정"을 따로 두지 않는다(묶음에 한 쌍).
 */
export function groupCorrections(groupRunIds: string[], runs: AnalysisRun[]): { latest: Map<string, AnalysisRun>; hidden: Set<string> } {
  const owner = new Map<string, string>(groupRunIds.map((id) => [id, id]));
  const latest = new Map<string, AnalysisRun>();
  const hidden = new Set<string>();
  for (const run of [...runs].sort((left, right) => left.createdAt.localeCompare(right.createdAt))) {
    const followUp = run.result.planning?.followUp;
    const root = followUp?.kind === "CORRECTION" && followUp.previousRunId ? owner.get(followUp.previousRunId) : undefined;
    if (!root || owner.has(run.id)) continue;
    owner.set(run.id, root);
    hidden.add(run.id);
    if (isSavableRun(run)) latest.set(root, run);
  }
  return { latest, hidden };
}
