import { useCallback, useEffect, useMemo, useRef, type Dispatch, type SetStateAction } from "react";
import type { WorkspaceState } from "../../types/domain";

/**
 * desktop이 돌려준 WorkspaceState를 화면에 반영하는 순서.
 * 분석이 도는 동안에도 채팅·프로젝트를 옮겨 다니므로 응답이 시작 순서대로 오지 않는다. 늦게 온 분석 응답의 snapshot(그때의 선택)이
 * 그 뒤의 선택을 덮으면 화면이 되돌아가고 작성 중 입력도 잃는다.
 * - `request(call, { ownsSaving })`: 시작할 때 세대 번호를 받는다. `ownsSaving`은 그 요청이 `isSaving`을 켠 주인이라는 뜻이다
 *   (`applyMutation`): 자기 `isSaving`을 다른 요청과 겹친 것으로 세지 않는다. 이미 더 나중에 시작한 응답이 반영됐으면 이 응답은 버린다.
 * - `apply(state)`: 대화상자처럼 시작을 따로 알리지 않는 곳의 반영. 반영하는 순간을 가장 새로운 세대로 본다.
 * - 요청이 다른 요청과 겹쳐 돌았거나(진행 중인 요청 또는 `isSaving` 중에 시작·반영) 버린 응답이 있으면, 모두 끝난 뒤 snapshot을 한 번
 *   다시 가져온다(`refetch`). 겹친 요청은 desktop에서 어느 쪽이 먼저 적용됐는지 화면이 알 수 없어서다. 다시 가져온 것도 다른 요청과
 *   겹치면 또 한 번 가져오므로, 마지막 화면은 아무것도 돌지 않을 때 찍은 snapshot이다. 질문한 채팅에 저장된 새 답도 그 snapshot에 있다.
 * 선택만 바꿔 끼우지 않는다: snapshot의 데이터·채팅·대시보드 목록은 선택한 프로젝트에 묶여 있다.
 * 돌려주는 `request`·`apply`는 렌더가 바뀌어도 같은 함수다(React state setter를 대신하므로, effect 의존성으로 써도 렌더마다 effect가
 * 다시 돌지 않는다). 바뀌는 값(setter, isSaving, refetch)은 ref로 읽는다.
 */
export function useWorkspaceStateSync(
  setWorkspaceState: Dispatch<SetStateAction<WorkspaceState | null>>,
  isSaving: boolean,
  refetch: () => Promise<WorkspaceState>,
) {
  const setRef = useRef(setWorkspaceState);
  setRef.current = setWorkspaceState;
  const started = useRef(0);
  const applied = useRef(0);
  const inFlight = useRef(0);
  const dirty = useRef(false);
  const saving = useRef(isSaving);
  saving.current = isSaving;
  const refetchRef = useRef(refetch);
  refetchRef.current = refetch;

  // settle과 request는 서로 부른다: request는 ref로 잡아 settle이 늘 같은 함수를 부르게 한다.
  const requestRef = useRef<(call: () => Promise<WorkspaceState>) => Promise<WorkspaceState>>(() => Promise.reject(new Error("not ready")));
  const settle = useCallback(() => {
    if (!dirty.current || inFlight.current > 0 || saving.current) return;
    dirty.current = false;
    void requestRef.current(refetchRef.current).catch(() => undefined);
  }, []);

  const request = useCallback(async (call: () => Promise<WorkspaceState>, { ownsSaving = false }: { ownsSaving?: boolean } = {}): Promise<WorkspaceState> => {
    const generation = ++started.current;
    const othersSaving = () => saving.current && !ownsSaving;
    if (inFlight.current > 0 || othersSaving()) dirty.current = true;
    inFlight.current += 1;
    try {
      const state = await call();
      // 끝나는 순간 다른 요청이 돌고 있어도 겹친 것이다(그 응답이 이 snapshot보다 앞선 상태일 수 있다).
      if (inFlight.current > 1 || othersSaving()) dirty.current = true;
      if (generation > applied.current) {
        applied.current = generation;
        setRef.current(state);
      } else {
        dirty.current = true;
      }
      return state;
    } catch (error) {
      if (inFlight.current > 1) dirty.current = true;
      throw error;
    } finally {
      inFlight.current -= 1;
      settle();
    }
  }, [settle]);
  requestRef.current = request;

  const apply = useCallback<Dispatch<SetStateAction<WorkspaceState | null>>>((action) => {
    // 지금 상태에 덧붙이는 갱신(함수)은 순서와 상관없이 그대로 둔다.
    if (typeof action === "function") {
      setRef.current(action);
      return;
    }
    if (inFlight.current > 0) dirty.current = true;
    applied.current = ++started.current;
    setRef.current(action);
  }, []);

  // 대화상자·직접 저장(isSaving)이 끝나면 미뤄 둔 다시 가져오기를 한다.
  useEffect(() => {
    if (!isSaving) settle();
  }, [isSaving, settle]);

  return useMemo(() => ({ request, apply }), [request, apply]);
}
