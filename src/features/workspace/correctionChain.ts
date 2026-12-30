import type { AnalysisRun } from "../../types/domain";
import { isSavableRun } from "./AnswerCheckBar";

/**
 * 한 답을 "정정"으로 여러 번 고친 사슬에서 무엇이 지금 답인지 정한다(답 하나짜리 차례만, 묶음의 정정은 groupCorrections가 맡는다).
 * 정정 답은 `planning.followUp`(kind CORRECTION, previousRunId)로 고친 답을 가리킨다. 가리킴을 처음 답(정정이 아닌 답)까지 따라가
 * 같은 처음 답에서 나온 답들을 한 사슬로 본다: 중간 답을 다시 정정하거나 처음 답을 다시 정정해 갈라져도 한 사슬이다.
 * 사슬에서 가장 나중의 저장할 수 있는 정정 답(계산해 결과가 있음)이 지금 답이고, 사슬의 나머지 답(처음 답과 다른 정정 답)은 그 답으로 대신된다.
 * 저장할 수 없는 정정(계산 실패 등)은 지금 답이 되지 않고 대신되지도 않는다(그대로 보임).
 * - `replacedBy`: 대신된 답의 id → 사슬의 지금 답. 화면은 이 답을 "정정 전 답" 한 줄로 접는다.
 * - `current`: 다른 답을 대신한 지금 답의 id. 화면은 "현재 답"을 붙인다.
 * `excluded`(묶음의 답과 그 정정)와 채팅에 없는 답은 따라가지 않는다. 기록은 바꾸지 않는다(보이는 방식만).
 */
export function correctionChain(runs: AnalysisRun[], excluded: ReadonlySet<string>): { replacedBy: Map<string, AnalysisRun>; current: Set<string> } {
  const byId = new Map(runs.map((run) => [run.id, run]));
  const correctedOf = (run: AnalysisRun): string | undefined => {
    const followUp = run.result.planning?.followUp;
    const target = followUp?.kind === "CORRECTION" ? followUp.previousRunId : undefined;
    return target && target !== run.id && byId.has(target) && !excluded.has(target) ? target : undefined;
  };
  // 처음 답: 가리킴을 따라 정정이 아닌 답까지(끊긴 기록의 순환은 멈춘다).
  const rootOf = (run: AnalysisRun): string => {
    const seen = new Set<string>([run.id]);
    let at = run;
    for (let target = correctedOf(at); target && !seen.has(target); target = correctedOf(at)) {
      seen.add(target);
      at = byId.get(target)!;
    }
    return at.id;
  };
  const chains = new Map<string, { members: string[]; latest: AnalysisRun | null }>();
  for (const run of [...runs].sort((left, right) => left.createdAt.localeCompare(right.createdAt))) {
    if (excluded.has(run.id) || !correctedOf(run) || !isSavableRun(run)) continue;
    const root = rootOf(run);
    const chain = chains.get(root) ?? { members: [root], latest: null };
    chain.members.push(run.id);
    chain.latest = run;
    chains.set(root, chain);
  }
  const replacedBy = new Map<string, AnalysisRun>();
  const current = new Set<string>();
  for (const { members, latest } of chains.values()) {
    if (!latest) continue;
    current.add(latest.id);
    for (const id of members) if (id !== latest.id) replacedBy.set(id, latest);
  }
  return { replacedBy, current };
}
