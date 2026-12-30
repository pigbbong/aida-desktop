import { useEffect, useLayoutEffect, useRef } from "react";

/** 대화 영역 안에서 차례 하나의 위쪽에 남길 여백(--space-4와 같은 값). */
const TURN_TOP_GAP = 16;

function prefersReducedMotion(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function scrollBodyTo(body: HTMLElement, top: number, smooth: boolean) {
  const behavior: ScrollBehavior = smooth && !prefersReducedMotion() ? "smooth" : "auto";
  if (typeof body.scrollTo === "function") body.scrollTo({ top, behavior });
  else body.scrollTop = top;
}

/** 대화의 마지막 차례(질문과 답, 또는 실행 중인 질문)의 위쪽이 화면 위에 오도록 내린다. */
function scrollToLastTurn(body: HTMLElement, smooth: boolean) {
  const turns = body.querySelectorAll<HTMLElement>(".analysis-turn");
  const last = turns[turns.length - 1];
  if (!last) return;
  const offset = last.getBoundingClientRect().top - body.getBoundingClientRect().top;
  scrollBodyTo(body, Math.max(0, body.scrollTop + offset - TURN_TOP_GAP), smooth);
}

/**
 * 채팅 대화 영역(view-body)의 스크롤(ui-foundation §3, 2026-11-30 사용자 보고: 새 답이 와도 화면이 내려가지 않고, 대시보드에 갔다 오면 맨 위로 돌아감).
 * - 채팅을 처음 열면 마지막 차례로 내려간다. 다시 열면(다른 채팅·대시보드에 갔다 오면) 떠날 때의 위치로 돌아간다(앱을 켜 둔 동안만 기억).
 *   떠나 있는 동안 그 채팅에 답이 왔으면 그 답으로 내려간다.
 * - 질문을 보내면 실행 중인 차례로, 답이 오면 그 차례의 위쪽으로 내려간다. 사용자가 보고 있는 채팅의 일일 때만이다.
 * 그 밖에는 사용자가 둔 위치를 건드리지 않는다.
 */
export function useChatScroll({ tabId, active, latestRunId, pendingId }: {
  tabId: string | null;
  /** 대화 영역이 화면에 있다(분석 view). */
  active: boolean;
  /** 이 채팅의 가장 최근 답. */
  latestRunId: string | null;
  /** 이 채팅에서 실행 중인 질문(없으면 null). */
  pendingId: string | null;
}) {
  const bodyRef = useRef<HTMLElement | null>(null);
  const positions = useRef(new Map<string, number>());
  const seen = useRef(new Map<string, { run: string | null; pending: string | null }>());
  const tabRef = useRef(tabId);
  tabRef.current = tabId;

  // 채팅을 열 때(채팅 바꾸기, 대시보드에서 돌아오기): 기억한 위치, 없으면 마지막 차례.
  useLayoutEffect(() => {
    const body = bodyRef.current;
    if (!active || !tabId || !body) return;
    const saved = positions.current.get(tabId);
    const before = seen.current.get(tabId);
    // 떠나 있는 동안 답이 왔으면 그 답으로, 아니면 떠날 때의 위치로.
    const answeredWhileAway = before !== undefined && latestRunId !== null && latestRunId !== before.run;
    if (saved !== undefined && !answeredWhileAway) body.scrollTop = saved;
    else scrollToLastTurn(body, false);
    seen.current.set(tabId, { run: latestRunId, pending: pendingId });
    // 여는 순간에만 맞춘다(답·실행 변화는 아래 effect가 맡는다).
  }, [tabId, active]);

  // 보고 있는 채팅에 실행 중인 질문이 생기거나 새 답이 오면 그 차례로.
  useEffect(() => {
    const body = bodyRef.current;
    if (!active || !tabId || !body) return;
    const before = seen.current.get(tabId);
    seen.current.set(tabId, { run: latestRunId, pending: pendingId });
    if (!before) return;
    const newPending = pendingId !== null && pendingId !== before.pending;
    const newAnswer = latestRunId !== null && latestRunId !== before.run;
    if (newPending || newAnswer) scrollToLastTurn(body, true);
  }, [tabId, active, latestRunId, pendingId]);

  const onScroll = () => {
    const body = bodyRef.current;
    if (body && tabRef.current) positions.current.set(tabRef.current, body.scrollTop);
  };

  return { bodyRef, onScroll };
}
