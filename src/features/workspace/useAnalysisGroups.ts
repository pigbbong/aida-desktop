// 한 메시지의 여러 질문(2026-12-02): desktop이 보내는 질문별 진행(`analysis-group`)과 질문 번호가 붙은 단계(`analysis-progress`)를
// 화면 상태로 모은다(단계 event는 App의 구독이 `handleProgress`로 넘긴다). 질문 하나가 저장될 때마다 `onSaved`를 불러 snapshot을 다시 가져온다(답이 끝나는 대로 채워진다).
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { desktop } from "../../lib/desktop";
import type { AnalysisProgressEvent } from "../../types/domain";
import { applyGroupEvent, applyGroupStage, setGroupItem, type LiveGroup, type LiveGroupItem, type TrackedOperation } from "./analysisGroups";

/** 저장 event가 몰려 올 때 snapshot을 한 번만 가져오도록 모으는 시간. */
const SAVED_REFRESH_DELAY_MS = 250;

export function useAnalysisGroups(onSaved: () => void) {
  const [groups, setGroups] = useState<LiveGroup[]>([]);
  const tracked = useRef(new Map<string, TrackedOperation>());
  const onSavedRef = useRef(onSaved);
  onSavedRef.current = onSaved;
  const refreshTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    let active = true;
    const stops: (() => void)[] = [];
    const keep = (stop: (() => void) | undefined) => {
      if (!stop) return;
      if (active) stops.push(stop); else stop();
    };
    // 진행 보고는 최선 노력이다: event 채널이 없어도 실행이 끝나면 snapshot에 답이 모두 담긴다.
    Promise.resolve(desktop.onAnalysisGroup((event) => {
      const operation = tracked.current.get(event.operationId);
      if (!operation) return;
      setGroups((current) => applyGroupEvent(current, event, operation));
      if (event.status === "SAVED") {
        if (refreshTimer.current) clearTimeout(refreshTimer.current);
        refreshTimer.current = setTimeout(() => {
          refreshTimer.current = null;
          onSavedRef.current();
        }, SAVED_REFRESH_DELAY_MS);
      }
    })).then(keep).catch(() => undefined);
    return () => {
      active = false;
      stops.forEach((stop) => stop());
      if (refreshTimer.current) clearTimeout(refreshTimer.current);
    };
  }, []);

  const track = useCallback((operationId: string, operation: TrackedOperation) => {
    tracked.current.set(operationId, operation);
  }, []);
  const untrack = useCallback((operationId: string) => {
    tracked.current.delete(operationId);
  }, []);
  const setItem = useCallback((groupId: string, index: number, change: Partial<LiveGroupItem>) => {
    setGroups((current) => setGroupItem(current, groupId, index, change));
  }, []);
  /** 질문 번호가 붙은 진행 단계(App의 `analysis-progress` 구독이 넘긴다: 구독을 하나로 둔다). */
  const handleProgress = useCallback((event: AnalysisProgressEvent) => {
    const operation = tracked.current.get(event.operationId);
    if (!operation || (event.questionIndex === undefined && !operation.retry)) return;
    setGroups((current) => applyGroupStage(current, event, operation));
  }, []);
  /** 작업이 묶음을 시작했는지(첫 묶음 event가 왔는지). */
  const isGroupOperation = useCallback((operationId: string) => groups.some((group) => group.operationId === operationId), [groups]);

  return useMemo(() => ({ groups, track, untrack, setItem, isGroupOperation, handleProgress }), [groups, track, untrack, setItem, isGroupOperation, handleProgress]);
}
