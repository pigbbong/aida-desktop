import { useEffect, useMemo } from "react";
import type { AnalysisRun, AnalysisTab, DataSource, Workspace, WorkspaceState } from "../../types/domain";
import { defaultSidebarSections, translations, dataViewTranslations, columnMetadataTranslations } from "./i18n";
import { sidebarDataSourceEntries } from "./sourcePresentation";
import { startupLook } from "./startupLook";

export function useWorkspaceContext(workspaceState: WorkspaceState | null) {
  const selectedTab = useMemo<AnalysisTab | undefined>(
    () => workspaceState?.tabs.find((tab) => tab.id === workspaceState.selectedTabId),
    [workspaceState],
  );
  const selectedAnalysisRuns = useMemo<AnalysisRun[]>(
    () => workspaceState?.analysisRuns.filter((run) => run.tabId === selectedTab?.id) ?? [],
    [workspaceState?.analysisRuns, selectedTab?.id],
  );
  const selectedWorkspace = useMemo<Workspace | undefined>(
    () => workspaceState?.workspaces.find((workspace) => workspace.id === workspaceState.selectedWorkspaceId),
    [workspaceState],
  );
  const selectedDataSource = useMemo<DataSource | undefined>(
    () => workspaceState?.dataSources.find((source) => source.id === workspaceState.selectedDataSourceId),
    [workspaceState],
  );
  const dataSourceEntries = useMemo(
    () => sidebarDataSourceEntries(workspaceState?.dataSources ?? []),
    [workspaceState?.dataSources],
  );
  // 프로젝트를 읽기 전(시작·복구 화면)에는 마지막으로 연 언어.
  const locale = workspaceState?.preferences.locale ?? startupLook().locale;

  useEffect(() => {
    document.documentElement.lang = locale;
  }, [locale]);

  return {
    selectedTab,
    selectedAnalysisRuns,
    selectedWorkspace,
    selectedDataSource,
    dataSourceEntries,
    locale,
    copy: translations[locale],
    dataViewCopy: dataViewTranslations[locale],
    columnMetadataCopy: columnMetadataTranslations[locale],
    sidebarSections: workspaceState?.preferences.sidebarSections ?? defaultSidebarSections,
  };
}
