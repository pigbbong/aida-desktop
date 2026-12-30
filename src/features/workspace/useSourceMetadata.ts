import { useEffect, useRef, useState } from "react";
import { desktop } from "../../lib/desktop";
import type { AnalysisResultRecord, DataSource, MetadataCacheStatus, WorkspaceState } from "../../types/domain";
import { getErrorMessage } from "./workspaceUtils";

/**
 * 선택한 소스의 메타데이터 캐시 상태(오래된 로컬 캐시는
 * 자동으로 새로 고침)와 필요할 때 가져오는 저장된 분석 결과 페이지.
 * 자동 새로 고침은 "그 소스·그 버전"마다 한 번이다. 캐시 상태는 3초마다 다시 읽어 매번 새 객체가 오지만, 새로 고칠 대상이 같으면
 * 진행 중인 새로 고침을 끊지 않는다. 늦게 온 응답이 그 뒤의 선택을 덮지 않는 것은 `requestState`(App의 응답 순서 규칙)가 맡는다.
 */
export function useSourceMetadata({
  selectedDataSource,
  requestState,
}: {
  selectedDataSource: DataSource | undefined;
  /** desktop 상태 요청을 응답 순서 규칙에 따라 반영한다(useWorkspaceStateSync.request, 고정 함수). */
  requestState: (call: () => Promise<WorkspaceState>) => Promise<WorkspaceState>;
}) {
  const [metadataCacheStatus, setMetadataCacheStatus] = useState<MetadataCacheStatus | null>(null);
  const [metadataCacheError, setMetadataCacheError] = useState<string | null>(null);
  const [analysisResultPages, setAnalysisResultPages] = useState<Record<string, Record<number, AnalysisResultRecord>>>({});
  const [analysisResultPageLoadingKey, setAnalysisResultPageLoadingKey] = useState<string | null>(null);
  const [analysisResultPageError, setAnalysisResultPageError] = useState<{ key: string; message: string } | null>(null);
  const metadataRefreshAttemptRef = useRef<string | null>(null);
  const selectedSourceIdRef = useRef<string | undefined>(selectedDataSource?.id);
  selectedSourceIdRef.current = selectedDataSource?.id;

  useEffect(() => {
    if (!selectedDataSource) {
      setMetadataCacheStatus(null);
      setMetadataCacheError(null);
      metadataRefreshAttemptRef.current = null;
      return;
    }
    let active = true;
    const checkMetadataCache = () => {
      void desktop.metadataCacheStatus(selectedDataSource.id)
        .then((status) => { if (active) setMetadataCacheStatus(status); })
        .catch((statusError: unknown) => {
          if (!active) return;
          setMetadataCacheStatus(null);
          setMetadataCacheError(getErrorMessage(statusError));
        });
    };
    checkMetadataCache();
    const metadataPoll = window.setInterval(checkMetadataCache, 3_000);
    return () => {
      active = false;
      window.clearInterval(metadataPoll);
    };
  }, [selectedDataSource?.id, selectedDataSource?.metadataCache.sourceVersion]);

  // 새로 고칠 대상: 선택한 소스의 캐시가 오래됐고 새로 고칠 수 있을 때 "소스:버전". polling이 같은 상태를 다시 읽어도 같은 값이다.
  const refreshTarget = selectedDataSource && metadataCacheStatus?.sourceId === selectedDataSource.id
    && metadataCacheStatus.isStale && metadataCacheStatus.canRefresh
    ? `${selectedDataSource.id}:${metadataCacheStatus.currentSourceVersion ?? "unavailable"}`
    : null;
  useEffect(() => {
    const sourceId = selectedDataSource?.id;
    if (!refreshTarget || !sourceId || metadataRefreshAttemptRef.current === refreshTarget) return;
    metadataRefreshAttemptRef.current = refreshTarget;
    setMetadataCacheError(null);
    // 진행 중 요청은 effect 정리로 버리지 않는다. 성공 응답의 반영 여부는 requestState가 정하고(그 뒤 다른 선택이 반영됐으면 버리고
    // snapshot을 다시 가져온다), 오류는 그 소스를 아직 보고 있을 때만 보인다.
    void requestState(() => desktop.refreshSourceMetadata(sourceId))
      .catch((refreshError: unknown) => {
        if (selectedSourceIdRef.current === sourceId) setMetadataCacheError(getErrorMessage(refreshError));
      });
  }, [refreshTarget, selectedDataSource?.id, requestState]);

  const loadAnalysisResultPage = async (runId: string, page: number) => {
    if (page === 0 || analysisResultPages[runId]?.[page]) return;
    const key = `${runId}:${page}`;
    setAnalysisResultPageLoadingKey(key);
    setAnalysisResultPageError(null);
    try {
      const result = await desktop.analysisResultPage(runId, page);
      setAnalysisResultPages((pages) => ({ ...pages, [runId]: { ...pages[runId], [page]: result } }));
    } catch (pageError) {
      setAnalysisResultPageError({ key, message: getErrorMessage(pageError) });
    } finally {
      setAnalysisResultPageLoadingKey((current) => current === key ? null : current);
    }
  };

  return {
    metadataCacheStatus,
    metadataCacheError,
    analysisResultPages,
    analysisResultPageLoadingKey,
    analysisResultPageError,
    loadAnalysisResultPage,
  };
}
