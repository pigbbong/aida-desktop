// 한 메시지의 여러 질문(2026-12-02) 화면 상태: 질문마다의 진행(`analysis-group` event)과 저장된 답(`planning.requestGroup`)을
// 채팅의 차례로 묶는다. 계산은 desktop이 하고, 여기서는 받은 상태를 모아 보여 줄 모양만 만든다.
import type {
  AnalysisGroupEvent, AnalysisGroupStatus, AnalysisProgressEvent, AnalysisProgressStage, AnalysisRequestGroup, AnalysisRun,
} from "../../types/domain";

/** 진행 중이거나 끝난 묶음의 질문 하나. 저장된 답이 생기면 화면은 답을 보이고 이 상태는 쓰지 않는다. */
export type LiveGroupItem = {
  question: string;
  status: AnalysisGroupStatus;
  dependsOn: number[];
  error?: string;
  stage?: AnalysisProgressStage | null;
  runId?: string;
};

/** 이 실행(앱을 켠 동안)에서 본 묶음 하나. 실패한 질문은 event에만 있으므로 여기 남아 다시 시도할 수 있다. */
export type LiveGroup = {
  groupId: string;
  /** 묶음을 시작한 작업 id(취소·진행 단계를 맞춘다). */
  operationId: string;
  tabId: string;
  /** 사용자가 보낸 원래 메시지. */
  text: string;
  total: number;
  skipped: string[];
  items: LiveGroupItem[];
};

/** 화면이 시작한 작업: 그 채팅과 원래 메시지. 질문 하나를 다시 시도하는 작업이면 그 묶음과 번호. */
export type TrackedOperation = { tabId: string; text: string; retry?: { groupId: string; index: number } };

/** 채팅의 차례: 질문 하나의 답, 또는 한 메시지의 여러 질문. */
export type ConversationTurn =
  | { kind: "run"; run: AnalysisRun }
  | {
    kind: "group";
    groupId: string;
    text: string;
    total: number;
    /** 질문 번호마다 저장된 답(없으면 undefined). */
    runs: (AnalysisRun | undefined)[];
    live: LiveGroup | null;
    skipped: string[];
  };

export function requestGroupOf(run: AnalysisRun): AnalysisRequestGroup | null {
  const group = run.result.planning?.requestGroup;
  return group && typeof group.id === "string" && Number.isInteger(group.index) && Number.isInteger(group.total) ? group : null;
}

/** 묶음 event 하나를 반영한다. 화면이 시작하지 않은 작업의 event는 무시한다. */
export function applyGroupEvent(groups: LiveGroup[], event: AnalysisGroupEvent, tracked: TrackedOperation | undefined): LiveGroup[] {
  if (!tracked || event.total < 1 || event.index < 0 || event.index >= event.total) return groups;
  const existing = groups.find((group) => group.groupId === event.groupId);
  const item: LiveGroupItem = {
    question: event.question,
    status: event.status,
    dependsOn: event.dependsOn ?? [],
    error: event.error,
    runId: event.runId,
    stage: event.status === "RUNNING" ? existing?.items[event.index]?.stage ?? null : null,
  };
  if (!existing) {
    const items: LiveGroupItem[] = Array.from({ length: event.total }, () => ({ question: "", status: "QUEUED", dependsOn: [] }));
    items[event.index] = item;
    return [...groups, {
      groupId: event.groupId, operationId: event.operationId, tabId: tracked.tabId, text: tracked.text, total: event.total,
      skipped: event.skipped ?? [], items,
    }];
  }
  return groups.map((group) => group.groupId !== event.groupId ? group : {
    ...group,
    skipped: event.skipped?.length ? event.skipped : group.skipped,
    items: group.items.map((current, index) => index === event.index ? item : current),
  });
}

/** 질문 번호가 붙은 진행 단계를 그 질문에 남긴다. 다시 시도하는 작업은 그 묶음의 질문으로 맞춘다. */
export function applyGroupStage(groups: LiveGroup[], event: AnalysisProgressEvent, tracked: TrackedOperation | undefined): LiveGroup[] {
  const index = tracked?.retry?.index ?? event.questionIndex;
  if (index === undefined) return groups;
  const groupId = tracked?.retry?.groupId;
  return groups.map((group) => (groupId ? group.groupId !== groupId : group.operationId !== event.operationId) ? group : {
    ...group,
    items: group.items.map((item, at) => at === index && item.status === "RUNNING" ? { ...item, stage: event.stage } : item),
  });
}

/** 질문 하나의 상태를 바꾼다(다시 시도의 시작·실패). */
export function setGroupItem(groups: LiveGroup[], groupId: string, index: number, change: Partial<LiveGroupItem>): LiveGroup[] {
  return groups.map((group) => group.groupId !== groupId ? group : {
    ...group,
    items: group.items.map((item, at) => at === index ? { ...item, ...change } : item),
  });
}

/**
 * 질문 하나를 다시 계산하기 전에 먼저 다시 계산해야 하는 앞 질문 번호(0부터): 이 질문이 기대는데 저장된 답이 없는 질문들.
 * 비어 있으면 지금 다시 계산할 수 있다(desktop도 같은 기준으로 확인해 답이 없으면 계산하지 않는다).
 */
export function missingAnswers(turn: Extract<ConversationTurn, { kind: "group" }>, index: number): number[] {
  return (turn.live?.items[index]?.dependsOn ?? []).filter((earlier) => !turn.runs[earlier]);
}

/** 질문 하나를 다시 계산할 때 보내는 묶음 정보(desktop.runAnalysis의 `requestGroup`). */
export function retryRequestGroup(group: LiveGroup, index: number): AnalysisRequestGroup {
  return {
    id: group.groupId, text: group.text, index, total: group.total, dependsOn: group.items[index]?.dependsOn ?? [],
    ...(group.skipped.length ? { skipped: group.skipped } : {}),
  };
}

/**
 * 채팅의 차례를 시간 순으로 만든다. 같은 묶음의 답은 한 차례로 모아 질문 번호 자리에 두고, 아직 답이 없는 진행 중 묶음은 끝에 둔다.
 * 묶음의 차례 시각은 그 묶음에서 가장 먼저 저장된 답의 시각이다.
 */
export function conversationTurns(runs: AnalysisRun[], liveGroups: LiveGroup[]): ConversationTurn[] {
  const chronological = [...runs].sort((left, right) => left.createdAt.localeCompare(right.createdAt));
  const turns: ConversationTurn[] = [];
  const groupTurns = new Map<string, Extract<ConversationTurn, { kind: "group" }>>();
  for (const run of chronological) {
    const group = requestGroupOf(run);
    if (!group) {
      turns.push({ kind: "run", run });
      continue;
    }
    let turn = groupTurns.get(group.id);
    if (!turn) {
      const live = liveGroups.find((item) => item.groupId === group.id) ?? null;
      const total = Math.max(group.total, live?.total ?? 0);
      turn = { kind: "group", groupId: group.id, text: group.text, total, runs: Array(total).fill(undefined), live, skipped: group.skipped ?? live?.skipped ?? [] };
      groupTurns.set(group.id, turn);
      turns.push(turn);
    }
    // 같은 질문을 다시 계산했으면 나중 답을 보인다.
    if (group.index < turn.runs.length) turn.runs[group.index] = run;
  }
  for (const live of liveGroups) {
    if (groupTurns.has(live.groupId)) continue;
    turns.push({ kind: "group", groupId: live.groupId, text: live.text, total: live.total, runs: Array(live.total).fill(undefined), live, skipped: live.skipped });
  }
  return turns;
}

/** 차례의 시각(가장 먼저 저장된 답). 아직 답이 없는 진행 중 묶음은 없다(맨 끝). */
function turnTime(turn: ConversationTurn): string | null {
  if (turn.kind === "run") return turn.run.createdAt;
  return turn.runs.flatMap((run) => run ? [run.createdAt] : []).sort()[0] ?? null;
}

/** 시각이 있는 다른 항목(불러오지 못한 답)을 차례 사이의 제자리에 끼운다. 시각을 모르는 항목은 맨 앞이다. */
export function placedAmongTurns<T extends { createdAt?: string }>(turns: ConversationTurn[], items: T[]): Array<{ turn: ConversationTurn } | { item: T }> {
  const waiting = [...items].sort((left, right) => (left.createdAt ?? "").localeCompare(right.createdAt ?? ""));
  const placed: Array<{ turn: ConversationTurn } | { item: T }> = [];
  for (const turn of turns) {
    const time = turnTime(turn);
    while (waiting.length > 0 && (time === null || (waiting[0].createdAt ?? "").localeCompare(time) < 0)) placed.push({ item: waiting.shift()! });
    placed.push({ turn });
  }
  return [...placed, ...waiting.map((item) => ({ item }))];
}

/** 묶음에서 답이 저장된 질문 수. */
export function answeredCount(turn: Extract<ConversationTurn, { kind: "group" }>): number {
  return turn.runs.filter(Boolean).length;
}
