import { FormEvent, useEffect, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent } from "react";
import { desktop, type ConfiguredOdbcDataSource, type DirectDatabaseProvider } from "./lib/desktop";
import { Badge, Button, ConfirmDialog, EmptyState, Folder, FolderOpen, IconButton, InlineNotice, LoadingState, Plus, PromptDialog, SelectInput, Settings, Tabs } from "./components/ui";
import { renderChartPng } from "./lib/chartImage";
import { errorSentence, LocaleContext, shownError, type ShownError } from "./lib/errorMessages";
import { formatCount } from "./lib/format";
import { DEFAULT_RESULT_DISPLAY } from "./lib/resultDisplay";
import { AnalysisStart } from "./features/workspace/WorkspaceViews";
import { ProjectDashboardView } from "./features/workspace/ProjectDashboardView";
import { DrawGuard } from "./features/workspace/DrawFailure";
import { StartupRecovery } from "./features/workspace/StartupRecovery";
import { rememberStartupLook, startupLook } from "./features/workspace/startupLook";
import { DashboardCreateDialog, type DashboardTarget } from "./features/workspace/DashboardCreateDialog";
import { CardEditor } from "./features/workspace/CardEditor";
import { cardTitle } from "./features/workspace/DashboardCard";
import { refreshProblemOf, type RefreshProblem } from "./features/workspace/dashboardBoard";
import { WorkspaceSidebar, type FinishedElsewhere } from "./features/workspace/WorkspaceSidebar";
import { useChatScroll } from "./features/workspace/useChatScroll";
import { useWorkspaceStateSync } from "./features/workspace/useWorkspaceStateSync";
import { useAnalysisGroups } from "./features/workspace/useAnalysisGroups";
import { retryRequestGroup, type LiveGroup } from "./features/workspace/analysisGroups";
import { ConfirmationDialogs } from "./features/workspace/ConfirmationDialogs";
import { DataSourceDialog } from "./features/workspace/DataSourceDialog";
import { WorkspaceDialog } from "./features/workspace/WorkspaceDialog";
import { ChatNameDialog } from "./features/workspace/ChatNameDialog";
import { ColumnMetadataDialog } from "./features/workspace/ColumnMetadataDialog";
import { TimeZoneDialog } from "./features/workspace/TimeZoneDialog";
import { USER_TIME_ZONE_OFFSETS, unzonedTimeColumns } from "./features/workspace/timeZones";
import { TextImportSettingsDialog } from "./features/workspace/TextImportSettingsDialog";
import { MetadataDraftEntry, ModelConnectionDialog, ModelConnectionEntry } from "./features/workspace/ModelConnectionSettings";
import { hasModelInUse } from "./features/workspace/llmProviders";
import { AnalysisConversation, type FailedAnalysisRequest, type ResultActions } from "./features/workspace/AnalysisViews";
import { composerAnswer, openClarification } from "./features/workspace/clarification";
import { useWorkspaceActions } from "./features/workspace/useWorkspaceActions";
import { AnalysisCommandComposer } from "./features/workspace/AnalysisCommandComposer";
import { ChartCatalogDialog } from "./features/workspace/ChartCatalogDialog";
import { ChartLookEditDialog } from "./features/workspace/ChartLookEditDialog";
import { ChartSettingsDialog, ChartSettingsEntry } from "./features/workspace/ChartSettingsDialog";
import { CloudAccountsDialog, CloudAccountsEntry } from "./features/workspace/CloudAccountsSettings";
import { useSourceMetadata } from "./features/workspace/useSourceMetadata";
import { useWorkspaceContext } from "./features/workspace/useWorkspaceContext";
import {
  dataSourceDialogModeFor, caughtError, getErrorMessage, isLocalFileAddress, projectCloudTables, projectDatabaseProvider, projectDirectTables, projectMongoCollections, supportsTextImportSettings,
  type DataSourceDialogMode,
} from "./features/workspace/workspaceUtils";
import { tabTitleIsValid } from "./lib/workspace";
import type {
  AnalysisClarificationAnswer, ChartStyleOptions,
  AnalysisProgressStage, MetadataDraftProgress, AnalysisRun, AnalysisTab, AppLocale, AppTheme, DashboardOffer, DashboardSnapshotTrigger, DashboardTile, DataSource, DataSourceUpdateMode, MetricDefinition, ProjectDashboard, SavedChartImage,
  SidebarSections, SidecarHealth, StartupState, TextEncoding, UnreadableRecord,
  Workspace, WorkspaceAccessModel, WorkspaceState,
} from "./types/domain";

type HealthState =
  | { kind: "checking" }
  | { kind: "ready"; value: SidecarHealth }
  | { kind: "error"; message: string };

type WorkspaceDialogMode = "create" | "rename";
type SidebarSectionKey = keyof SidebarSections;

const buildChannel = import.meta.env.VITE_AIDA_BUILD_CHANNEL;

export function App() {
  const [workspaceState, setWorkspaceStateRaw] = useState<WorkspaceState | null>(null);
  // 저장 파일을 열지 못했으면 그 이유와 고를 수 있는 사본(복구 화면).
  const [startup, setStartup] = useState<StartupState | null>(null);
  const checkedProjectsRef = useRef(new Set<string>());
  const [workspaceName, setWorkspaceName] = useState("");
  const [workspaceDialogMode, setWorkspaceDialogMode] = useState<WorkspaceDialogMode | null>(null);
  const [workspaceTarget, setWorkspaceTarget] = useState<Workspace | null>(null);
  const [workspaceDeleteTarget, setWorkspaceDeleteTarget] = useState<Workspace | null>(null);
  // 저장 전 새 채팅을 연 프로젝트. 채팅은 첫 메시지를 보낼 때 만들어진다(handleRun). 채팅이 없는 프로젝트도 새 채팅 화면이다.
  const [newChatWorkspaceId, setNewChatWorkspaceId] = useState<string | null>(null);
  const [isTimeZoneDialogOpen, setIsTimeZoneDialogOpen] = useState(false);
  const [chatDeleteTarget, setChatDeleteTarget] = useState<AnalysisTab | null>(null);
  const [chatMenuId, setChatMenuId] = useState<string | null>(null);
  const [chatDialogError, setChatDialogError] = useState<ShownError | null>(null);
  const [initialSessionAccessModel, setInitialSessionAccessModel] = useState<WorkspaceAccessModel>("FILES");
  const [dataSourceDeleteTarget, setDataSourceDeleteTarget] = useState<Pick<DataSource, "id" | "displayName"> | null>(null);
  const [dataSourceMenuId, setDataSourceMenuId] = useState<string | null>(null);
  const [textImportSettingsSource, setTextImportSettingsSource] = useState<DataSource | null>(null);
  const [expandedDatabaseGroups, setExpandedDatabaseGroups] = useState<Set<string>>(() => new Set());
  const [columnMetadataSource, setColumnMetadataSource] = useState<DataSource | null>(null);
  const [columnMetadataField, setColumnMetadataField] = useState<string | undefined>(undefined);
  const [workspaceMenuId, setWorkspaceMenuId] = useState<string | null>(null);
  const [workspaceCreateError, setWorkspaceCreateError] = useState<ShownError | null>(null);
  const [dataSourceDeleteError, setDataSourceDeleteError] = useState<ShownError | null>(null);
  // 채팅은 Analysis 또는 프로젝트의 대시보드(Dashboard 탭)를 보여 준다.
  // 둘 다 저장하지 않는 화면 상태다: 재시작하면 Analysis가 열린다.
  const [workbenchView, setWorkbenchView] = useState<"analysis" | "dashboard">("analysis");
  const [selectedDashboardId, setSelectedDashboardId] = useState<string | null>(null);
  const [dashboardPrompt, setDashboardPrompt] = useState<
    | { kind: "rename"; dashboard: ProjectDashboard }
    | { kind: "renameTile"; tile: DashboardTile }
    | null
  >(null);
  // 대시보드 만들기(채팅의 제안에서 열면 그 메시지의 결과를 미리 고른다) 또는 지표 추가 창.
  const [dashboardDialog, setDashboardDialog] = useState<
    | { kind: "create"; name?: string; runIds?: string[] }
    | { kind: "add"; dashboard: ProjectDashboard }
    | null
  >(null);
  // 카드 편집기: 새 대시보드의 첫 카드, 이 대시보드에 새 카드로 넣기, 또는 직접 만든 카드의 카드 편집.
  const [metricBuilder, setMetricBuilder] = useState<
    | { kind: "create" }
    | { kind: "add"; dashboard: ProjectDashboard }
    | { kind: "edit"; tile: DashboardTile & { definition: MetricDefinition } }
    | null
  >(null);
  const [dashboardDeleteTarget, setDashboardDeleteTarget] = useState<ProjectDashboard | null>(null);
  const [tileRemoveTarget, setTileRemoveTarget] = useState<{ id: string; title: string } | null>(null);
  // 지금 갱신 중인 대시보드들. 같은 대시보드의 갱신은 겹쳐 시작하지 않는다(다른 대시보드에 갔다 돌아와 다시 눌러도).
  const [refreshingDashboardIds, setRefreshingDashboardIds] = useState<ReadonlySet<string>>(() => new Set());
  const refreshingRef = useRef(new Set<string>());
  // 사용자가 누른 갱신의 실패(요청 실패, 또는 연결·오류로 갱신하지 못한 카드). 성공하면 없다. 대시보드 화면을 떠나면 지운다.
  const [refreshProblem, setRefreshProblem] = useState<RefreshProblem | null>(null);
  // 안내 차례 번호: 갱신을 시작하거나 대시보드 화면을 떠날 때마다 올린다. 응답은 자기 차례가 아직 마지막일 때만 안내를 바꾼다
  // (떠난 뒤 늦게 온 응답이 안내를 되살리거나, 먼저 시작한 갱신의 늦은 응답이 나중 갱신의 안내를 지우지 않게).
  const refreshNoticeTurnRef = useRef(0);
  const [resultNotice, setResultNotice] = useState<
    // runId는 "폴더 열기"를 이미지를 저장한 채팅에 묶는다.
    | { kind: "image"; saved: SavedChartImage; inChatFolder: boolean; runId: string }
    | null
  >(null);

  useEffect(() => {
    if (!workspaceMenuId && !dataSourceMenuId && !chatMenuId) return;

    const closeActionMenusOnOutsidePointerDown = (event: PointerEvent) => {
      if (!(event.target instanceof Element)) return;
      if (event.target.closest("[data-actions-menu], [data-actions-trigger]")) return;

      setWorkspaceMenuId(null);
      setDataSourceMenuId(null);
      setChatMenuId(null);
    };

    const closeActionMenusOnEscape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape") return;
      setWorkspaceMenuId(null);
      setDataSourceMenuId(null);
      setChatMenuId(null);
    };

    document.addEventListener("pointerdown", closeActionMenusOnOutsidePointerDown, true);
    document.addEventListener("keydown", closeActionMenusOnEscape);
    return () => {
      document.removeEventListener("pointerdown", closeActionMenusOnOutsidePointerDown, true);
      document.removeEventListener("keydown", closeActionMenusOnEscape);
    };
  }, [workspaceMenuId, dataSourceMenuId, chatMenuId]);
  const [isDataSourceDialogOpen, setIsDataSourceDialogOpen] = useState(false);
  const [dataSourceDialogMode, setDataSourceDialogMode] = useState<DataSourceDialogMode>("files");
  const [dataAddress, setDataAddress] = useState("");
  const [dataSourceUpdateMode, setDataSourceUpdateMode] = useState<DataSourceUpdateMode>("AUTO");
  const [dataSourceTextEncoding, setDataSourceTextEncoding] = useState<TextEncoding>("AUTO");
  const [databaseDsn, setDatabaseDsn] = useState("");
  const [odbcDataSources, setOdbcDataSources] = useState<ConfiguredOdbcDataSource[]>([]);
  const odbcCatalogRequestRef = useRef(0);
  const [dataSourceError, setDataSourceError] = useState<ShownError | null>(null);
  const [commandDraft, setCommandDraft] = useState("");
  // 실행 중인 질문(앱 전체에 하나). 실행 중에도 다른 채팅·프로젝트로 옮겨 가고 설정을 바꿀 수 있다. 답은 질문한 채팅에 저장된다.
  // `groupId`: 한 메시지의 여러 질문 중 실패한 질문 하나를 다시 계산하는 중(그 묶음 안에 진행을 보인다).
  const [pendingAnalysisRequest, setPendingAnalysisRequest] = useState<{ id: string; tabId: string; workspaceId: string; text: string; groupId?: string } | null>(null);
  // 사용자가 다른 곳에 있는 동안 끝난 실행: 그 채팅을 열 때까지 사이드바에 "새 답"(실패면 "실패")으로 표시한다.
  const [finishedElsewhere, setFinishedElsewhere] = useState<FinishedElsewhere[]>([]);
  // 실행 중인 요청에 대해 보고된 최근 단계(analysis-progress event, operation id로 맞춤).
  const [analysisStage, setAnalysisStage] = useState<{ id: string; stage: AnalysisProgressStage } | null>(null);
  const [draftProgress, setDraftProgress] = useState<MetadataDraftProgress | null>(null);
  const [health, setHealth] = useState<HealthState>({ kind: "checking" });
  const [error, setError] = useState<ShownError | null>(null);
  const [failedAnalysisRequest, setFailedAnalysisRequest] = useState<(FailedAnalysisRequest & { tabId: string }) | null>(null);
  const [isSaving, setIsSaving] = useState(false);
  // desktop 응답의 반영 순서(useWorkspaceStateSync): 늦게 온 응답이 그 뒤의 선택을 덮지 않고, 겹친 요청 뒤에는 snapshot을 다시 가져온다.
  // 아래 코드의 setWorkspaceState는 이 순서를 따르는 반영이다.
  const stateSync = useWorkspaceStateSync(setWorkspaceStateRaw, isSaving, () => desktop.bootstrap());
  const setWorkspaceState = stateSync.apply;
  // 한 메시지의 여러 질문: 질문 하나가 저장될 때마다 snapshot을 다시 가져와 답을 끝나는 대로 채운다.
  const analysisGroups = useAnalysisGroups(() => { void stateSync.request(() => desktop.bootstrap()).catch(() => undefined); });
  const handleGroupProgress = analysisGroups.handleProgress;
  // 차트 종류 팝업(입력창 옆 버튼).
  const [chartCatalogOpen, setChartCatalogOpen] = useState(false);
  // 결과 차트 하나의 모양 편집(그 결과에만 저장).
  const [chartEditRunId, setChartEditRunId] = useState<string | null>(null);
  // 대시보드 카드 하나의 차트 설정(그 카드에만 저장).
  const [chartEditTileId, setChartEditTileId] = useState<string | null>(null);
  const [isSettingsOpen, setIsSettingsOpen] = useState(false);
  const [isModelConnectionOpen, setIsModelConnectionOpen] = useState(false);
  const [isChartSettingsOpen, setIsChartSettingsOpen] = useState(false);
  const [isCloudAccountsOpen, setIsCloudAccountsOpen] = useState(false);
  const [editingTabId, setEditingTabId] = useState<string | null>(null);
  const [tabTitleDraft, setTabTitleDraft] = useState("");
  const [pointerDrag, setPointerDrag] = useState<{ tabId: string; pointerId: number } | null>(null);
  const [dropTarget, setDropTarget] = useState<string | null>(null);
  const dropTargetRef = useRef<string | null>(null);
  const draftSaveRef = useRef<Promise<boolean> | null>(null);
  const commandDraftRef = useRef("");
  const canceledAnalysisOperationsRef = useRef(new Set<string>());
  const activeAnalysisOperationRef = useRef<string | null>(null);
  const selectedTabIdRef = useRef<string | null>(null);
  // 사용자가 다른 채팅·프로젝트로 옮겨 가는 중(선택 응답을 기다림). 그 사이 끝난 답도 "보지 못한 답"이다.
  const navigatingRef = useRef(false);

  const {
    selectedTab: storedTab,
    selectedAnalysisRuns: storedRuns,
    selectedWorkspace,
    selectedDataSource,
    dataSourceEntries,
    locale,
    copy,
    dataViewCopy,
    columnMetadataCopy,
    sidebarSections,
  } = useWorkspaceContext(workspaceState);
  // 새 채팅 화면에서는 저장된 선택 채팅을 보이지 않는다: 화면과 입력은 아직 없는 채팅의 것이다.
  const isNewChat = Boolean(selectedWorkspace) && (newChatWorkspaceId === selectedWorkspace?.id || !storedTab);
  const selectedTab = isNewChat ? null : storedTab;
  const selectedAnalysisRuns = isNewChat ? [] : storedRuns;
  const {
    metadataCacheStatus,
    metadataCacheError,
    analysisResultPages,
    analysisResultPageLoadingKey,
    analysisResultPageError,
    loadAnalysisResultPage,
  } = useSourceMetadata({ selectedDataSource, requestState: stateSync.request });
  const projectDashboards = workspaceState?.projectDashboards ?? [];
  const selectedDashboard = projectDashboards.find((dashboard) => dashboard.id === selectedDashboardId) ?? projectDashboards[0] ?? null;
  // 대시보드는 사용자가 "갱신"을 누를 때만 다시 계산한다(열거나 고르거나 만들 때는 저장된 마지막 값을 보인다).
  // 갱신 실패 안내는 그 화면에 있는 동안만: 대시보드 화면을 떠나면 지운다.
  useEffect(() => {
    if (workbenchView === "dashboard") return;
    refreshNoticeTurnRef.current += 1;
    setRefreshProblem(null);
  }, [workbenchView]);
  const activePendingAnalysisRequest = pendingAnalysisRequest && pendingAnalysisRequest.tabId === selectedTab?.id
    ? pendingAnalysisRequest
    : null;
  const activeFailedRequest = failedAnalysisRequest && failedAnalysisRequest.tabId === selectedTab?.id ? failedAnalysisRequest : null;
  // 저장된 내용이 손상돼 불러오지 못한 항목: 자리마다 이름과 안내로 보인다.
  const unreadableOf = (kind: UnreadableRecord["kind"], ownerId?: string) =>
    (workspaceState?.unreadableRecords ?? []).filter((record) => record.kind === kind && (ownerId === undefined || record.ownerId === ownerId));
  const unreadableAnswers = selectedTab ? unreadableOf("ANSWER", selectedTab.id) : [];
  const isEmptyAnalysisSession = (Boolean(selectedTab) || isNewChat)
    && selectedAnalysisRuns.length === 0
    && unreadableAnswers.length === 0
    && !activePendingAnalysisRequest
    && !activeFailedRequest;
  // 다른 채팅에서 분석이 도는 중: 이 채팅에서는 쓰기만 하고 보내지는 못한다(한 번에 하나씩 실행).
  const runningElsewhere = pendingAnalysisRequest && !activePendingAnalysisRequest ? pendingAnalysisRequest : null;
  selectedTabIdRef.current = selectedTab?.id ?? null;
  const latestRunId = selectedAnalysisRuns.reduce<AnalysisRun | null>(
    (latest, run) => (!latest || run.createdAt.localeCompare(latest.createdAt) > 0 ? run : latest), null,
  )?.id ?? null;
  const chatScroll = useChatScroll({
    tabId: selectedTab?.id ?? null,
    active: Boolean(selectedTab) && workbenchView === "analysis",
    latestRunId,
    pendingId: activePendingAnalysisRequest?.id ?? null,
  });
  const updateCommandDraft = (value: string) => {
    commandDraftRef.current = value;
    setCommandDraft(value);
  };

  const load = async () => {
    setError(null);
    try {
      await stateSync.request(() => desktop.bootstrap());
      setStartup(null);
    } catch (loadError) {
      // 저장 파일을 열지 못한 것이면 사본을 고르는 복구 화면을, 그 밖의 실패는 이유와 다시 시도를 보인다.
      const opened = await Promise.resolve(desktop.startupState()).catch(() => null);
      if (opened?.status === "RECOVERY") setStartup(opened);
      else setError(caughtError(loadError));
    }
  };

  // 다음에 저장 파일을 읽기 전 화면도 같은 언어·테마로 보이게 남겨 둔다.
  const shownLocale = workspaceState?.preferences.locale;
  const shownTheme = workspaceState?.preferences.theme;
  useEffect(() => {
    if (shownLocale && shownTheme) rememberStartupLook({ locale: shownLocale, theme: shownTheme });
  }, [shownLocale, shownTheme]);

  useEffect(() => {
    void load();
    void desktop
      .sidecarHealth()
      .then((value) => setHealth({ kind: "ready", value }))
      .catch((healthError: unknown) =>
        setHealth({ kind: "error", message: getErrorMessage(healthError) }),
      );
  }, []);

  // 입력창의 주인: 저장된 채팅이면 그 채팅(저장된 입력을 복원), 저장 전 새 채팅이면 그 프로젝트(빈 입력에서 시작).
  // 주인이 바뀌면 입력을 바꾼다: 채팅이 없는 프로젝트끼리 옮겨도 앞 프로젝트에 쓰던 글이 남지 않는다.
  const composerOwner = selectedTab ? `chat:${selectedTab.id}` : isNewChat ? `new:${selectedWorkspace?.id}` : null;
  useEffect(() => {
    updateCommandDraft(selectedTab?.commandText ?? "");
  }, [composerOwner, selectedTab?.commandText]);

  // 채팅을 열면 그 채팅의 "새 답"·"실패" 표시를 지운다.
  useEffect(() => {
    if (selectedTab) setFinishedElsewhere((current) => current.some((entry) => entry.tabId === selectedTab.id)
      ? current.filter((entry) => entry.tabId !== selectedTab.id)
      : current);
  }, [selectedTab?.id]);

  useEffect(() => {
    let active = true;
    let unlisten: (() => void) | undefined;
    // 초안이 도는 동안 보이며, 끝남 event가 지운다.
    Promise.resolve(desktop.onMetadataDraftProgress((event) => {
      setDraftProgress(event.done < event.total ? event : null);
    })).then((stop) => {
      if (active) unlisten = stop; else stop?.();
    }).catch(() => undefined);
    return () => {
      active = false;
      unlisten?.();
    };
  }, []);

  useEffect(() => {
    let active = true;
    let unlisten: (() => void) | undefined;
    // 진행 보고는 최선 노력이다: event 채널이 없어도 요청은 여전히 "분석 중"을 보여 준다.
    Promise.resolve(desktop.onAnalysisProgress((event) => {
      if (event.operationId === activeAnalysisOperationRef.current) setAnalysisStage({ id: event.operationId, stage: event.stage });
      handleGroupProgress(event);
    })).then((stop) => {
      if (active) unlisten = stop; else stop?.();
    }).catch(() => undefined);
    return () => {
      active = false;
      unlisten?.();
    };
  }, []);

  // 각 프로젝트의 구조는 실행마다 그 프로젝트를 열 때 한 번 백그라운드로 검사한다: 느린 데이터베이스가
  // 화면을 붙잡으면 안 되므로, 답에서는 검사 자체의 결과만 가져온다.
  const openedProjectId = workspaceState?.selectedWorkspaceId ?? null;
  const openedProjectHasData = (workspaceState?.dataSources.length ?? 0) > 0;
  useEffect(() => {
    if (!openedProjectId || !openedProjectHasData || checkedProjectsRef.current.has(openedProjectId)) return;
    checkedProjectsRef.current.add(openedProjectId);
    Promise.resolve(desktop.checkSourceChanges())
      .then((checked) => {
        if (!checked || checked.selectedWorkspaceId !== openedProjectId) return;
        setWorkspaceState((current) => (current?.selectedWorkspaceId === openedProjectId ? { ...current, schemaCheck: checked.schemaCheck } : current));
      })
      .catch(() => undefined);
  }, [openedProjectId, openedProjectHasData]);

  const applyMutation = async (mutation: () => Promise<WorkspaceState>) => {
    setIsSaving(true);
    setError(null);
    try {
      await stateSync.request(mutation, { ownsSaving: true });
      return true;
    } catch (mutationError) {
      setError(caughtError(mutationError));
      return false;
    } finally {
      setIsSaving(false);
    }
  };

  const updateDropTarget = (target: string | null) => {
    dropTargetRef.current = target;
    setDropTarget((current) => (current === target ? current : target));
  };

  useEffect(() => {
    if (!pointerDrag) return;

    const targetAtPointer = (clientX: number, clientY: number) => {
      const element = document.elementFromPoint(clientX, clientY);
      const tab = element?.closest<HTMLElement>("[data-analysis-tab-id]");
      const tabId = tab?.dataset.analysisTabId;
      if (tabId && tabId !== pointerDrag.tabId) return tabId;
      return element?.closest(".add-tab") ? "end" : null;
    };

    const handlePointerMove = (event: PointerEvent) => {
      if (event.pointerId !== pointerDrag.pointerId) return;
      updateDropTarget(targetAtPointer(event.clientX, event.clientY));
    };

    const completePointerDrag = (event: PointerEvent) => {
      if (event.pointerId !== pointerDrag.pointerId) return;
      const beforeTabId = targetAtPointer(event.clientX, event.clientY) ?? dropTargetRef.current;
      setPointerDrag(null);
      updateDropTarget(null);
      if (beforeTabId === "end") {
        void applyMutation(() => desktop.reorderTabs(pointerDrag.tabId));
      } else if (beforeTabId && beforeTabId !== pointerDrag.tabId) {
        void applyMutation(() => desktop.reorderTabs(pointerDrag.tabId, beforeTabId));
      }
    };

    window.addEventListener("pointermove", handlePointerMove);
    window.addEventListener("pointerup", completePointerDrag);
    window.addEventListener("pointercancel", completePointerDrag);
    return () => {
      window.removeEventListener("pointermove", handlePointerMove);
      window.removeEventListener("pointerup", completePointerDrag);
      window.removeEventListener("pointercancel", completePointerDrag);
    };
  }, [pointerDrag]);

  const persistDraft = async () => {
    if (draftSaveRef.current) return draftSaveRef.current;
    const currentDraft = commandDraftRef.current;
    if (!selectedTab || currentDraft === selectedTab.commandText) {
      return true;
    }
    const save = stateSync.request(() => desktop.updateTabState(selectedTab.id, currentDraft, selectedTab.activeView))
      .then(() => true)
      .catch((persistError: unknown) => { setError(caughtError(persistError)); return false; });
    draftSaveRef.current = save;
    try { return await save; }
    finally { draftSaveRef.current = null; }
  };

  const {
    openWorkspaceDialog,
    closeWorkspaceDialog,
    handleWorkspaceSave,
    handleWorkspaceDelete,
    closeWorkspaceDeleteDialog,
  } = useWorkspaceActions({
    workspaceName,
    workspaceDialogMode,
    workspaceTarget,
    workspaceDeleteTarget,
    initialSessionAccessModel,
    selectedWorkspaceId: selectedWorkspace?.id,
    isSaving,
    copy,
    setWorkspaceName,
    setWorkspaceDialogMode,
    setWorkspaceTarget,
    setWorkspaceDeleteTarget,
    setInitialSessionAccessModel,
    setWorkspaceCreateError,
    setWorkspaceState,
    setIsSaving,
    persistDraft,
  });

  const handleWorkspaceSelect = async (workspaceId: string) => {
    if (isSaving || workspaceId === selectedWorkspace?.id) return;
    if (!(await persistDraft())) return;
    setNewChatWorkspaceId(null);
    setWorkspaceMenuId(null);
    setChatMenuId(null);
    setWorkbenchView("analysis");
    setSelectedDashboardId(null);
    navigatingRef.current = true;
    try { await applyMutation(() => desktop.selectWorkspace(workspaceId)); }
    finally { navigatingRef.current = false; }
  };

  const openDataSourceDialog = (accessModel = selectedWorkspace?.accessModel) => {
    if (!accessModel) return;
    odbcCatalogRequestRef.current += 1;
    setDataSourceError(null);
    setDataAddress("");
    setDataSourceUpdateMode("AUTO");
    setDataSourceTextEncoding("AUTO");
    setDatabaseDsn("");
    setOdbcDataSources([]);
    const mode = dataSourceDialogModeFor(accessModel);
    setDataSourceDialogMode(mode);
    setIsDataSourceDialogOpen(true);
    if (mode === "database") loadConfiguredOdbcDataSources();
  };

  const closeDataSourceDialog = () => {
    odbcCatalogRequestRef.current += 1;
    setDataSourceError(null);
    setIsDataSourceDialogOpen(false);
  };

  const chooseLocalDataSourceFile = async () => {
    setIsSaving(true);
    setDataSourceError(null);
    try {
      const selectedPath = await desktop.pickLocalDataSourceFile();
      if (selectedPath) setDataAddress(selectedPath);
    } catch (filePickerError) {
      setDataSourceError(caughtError(filePickerError));
    } finally {
      setIsSaving(false);
    }
  };

  const loadConfiguredOdbcDataSources = () => {
    const requestId = ++odbcCatalogRequestRef.current;
    setOdbcDataSources([]);
    void desktop
      .configuredOdbcDataSources()
      .then((sources) => {
        if (odbcCatalogRequestRef.current === requestId) setOdbcDataSources(sources);
      })
      .catch((odbcError: unknown) => {
        if (odbcCatalogRequestRef.current === requestId) setDataSourceError(caughtError(odbcError));
      });
  };

  const handleLocalFileDataSourceSave = async (event: FormEvent) => {
    event.preventDefault();
    const path = dataAddress.trim();
    if (!path || !isLocalFileAddress(path)) {
      setDataSourceError(copy.noLocalFileSelected);
      return;
    }
    setIsSaving(true);
    setDataSourceError(null);
    try {
      setWorkspaceState(await desktop.addLocalDataSource(path, dataSourceUpdateMode, dataSourceTextEncoding));
      closeDataSourceDialog();
      setDataAddress("");
    } catch (dataSourceSaveError) {
      setDataSourceError(caughtError(dataSourceSaveError));
    } finally {
      setIsSaving(false);
    }
  };

  const handleOdbcDataSourceSave = async (event: FormEvent, provider: DirectDatabaseProvider) => {
    event.preventDefault();
    const dsn = databaseDsn.trim();
    if (!dsn) {
      setDataSourceError(copy.odbcDsnHint);
      return;
    }
    setIsSaving(true);
    setDataSourceError(null);
    try {
      setWorkspaceState(await desktop.addOdbcDataSource(dsn, provider));
      closeDataSourceDialog();
      setDatabaseDsn("");
    } catch (dataSourceSaveError) {
      setDataSourceError(caughtError(dataSourceSaveError));
    } finally {
      setIsSaving(false);
    }
  };

  const handleDataSourceSelect = (sourceId: string) => {
    if (sourceId === selectedDataSource?.id) return;
    setDataSourceMenuId(null);
    void applyMutation(() => desktop.selectDataSource(sourceId));
  };

  // ODBC 소스와, 마지막 구조 검사가 바뀌었다고 표시한 소스는 새로 고칠 수 있다.
  const refreshDatabaseSchema = (source: DataSource) => {
    if (source.provider !== "ODBC" && !workspaceState?.schemaCheck?.sources[source.id]) return;
    setDataSourceMenuId(null);
    void applyMutation(() => desktop.refreshSourceMetadata(source.id));
  };

  const toggleDatabaseGroup = (groupKey: string) => {
    setExpandedDatabaseGroups((current) => {
      const next = new Set(current);
      if (next.has(groupKey)) {
        next.delete(groupKey);
      } else {
        next.add(groupKey);
      }
      return next;
    });
  };

  const requestDataSourceRemove = (source: Pick<DataSource, "id" | "displayName">) => {
    setDataSourceMenuId(null);
    setDataSourceDeleteError(null);
    setDataSourceDeleteTarget(source);
  };

  const openTextImportSettings = (source: DataSource) => {
    if (!supportsTextImportSettings(source)) return;
    setDataSourceMenuId(null);
    setTextImportSettingsSource(source);
  };

  const openColumnMetadataDialog = (source: DataSource, fieldName?: string) => {
    setDataSourceMenuId(null);
    setColumnMetadataField(fieldName);
    setColumnMetadataSource(source);
  };

  const closeDataSourceDeleteDialog = () => {
    if (isSaving) return;
    setDataSourceDeleteError(null);
    setDataSourceDeleteTarget(null);
  };

  const handleDataSourceDelete = async () => {
    if (!dataSourceDeleteTarget) return;
    setIsSaving(true);
    setDataSourceDeleteError(null);
    try {
      setWorkspaceState(await desktop.removeDataSource(dataSourceDeleteTarget.id));
      setDataSourceDeleteTarget(null);
    } catch (dataSourceDeleteError) {
      setDataSourceDeleteError(caughtError(dataSourceDeleteError));
    } finally {
      setIsSaving(false);
    }
  };

  const closeChatDeleteDialog = () => {
    if (isSaving) return;
    setChatDialogError(null);
    setChatDeleteTarget(null);
  };

  const handleTabSelect = async (tabId: string) => {
    if (isSaving || editingTabId) return;
    setWorkbenchView("analysis");
    if (tabId === selectedTab?.id) return;
    if (!(await persistDraft())) return;
    setNewChatWorkspaceId(null);
    setChatMenuId(null);
    navigatingRef.current = true;
    try { await applyMutation(() => desktop.selectTab(tabId)); }
    finally { navigatingRef.current = false; }
  };

  /** 채팅을 Dashboard 탭으로 바꾼다. 선택적으로 특정 대시보드로. */
  const openDashboardView = async () => {
    if (isSaving || !(await persistDraft())) return;
    setWorkbenchView("dashboard");
  };

  /** 공유 이름 대화상자: 대시보드 이름 바꾸기, 카드 이름 바꾸기. */
  const submitDashboardName = async (name: string) => {
    const prompt = dashboardPrompt;
    if (!prompt) return;
    const saved = prompt.kind === "rename"
      ? await applyMutation(() => desktop.renameProjectDashboard(prompt.dashboard.id, name))
      : await applyMutation(() => desktop.renameDashboardTile(prompt.tile.id, name));
    if (saved) setDashboardPrompt(null);
  };

  /**
   * "갱신": 대시보드를 저장된 계획으로 다시 계산한다(sidecar 한 번에 모든 카드). 분석처럼 화면을 막지 않는다: 계산하는 동안 다른 채팅·
   * 대시보드로 가도 되고, 응답은 stateSync가 순서대로 반영한다. 같은 대시보드를 이미 갱신 중이면 다시 시작하지 않는다.
   * 요청이 실패하거나 갱신하지 못한 카드가 있으면 안내를 남기고(refreshProblemOf), 모두 갱신했으면 아무것도 남기지 않는다.
   * 안내는 마지막으로 시작한 갱신의 것만, 그동안 대시보드 화면을 떠나지 않았을 때만 남긴다(refreshNoticeTurnRef).
   */
  const refreshDashboard = async (dashboardId: string, trigger: DashboardSnapshotTrigger) => {
    if (refreshingRef.current.has(dashboardId)) return;
    refreshingRef.current.add(dashboardId);
    setRefreshingDashboardIds(new Set(refreshingRef.current));
    setRefreshProblem((current) => current?.dashboardId === dashboardId ? null : current);
    refreshNoticeTurnRef.current += 1;
    const turn = refreshNoticeTurnRef.current;
    const noticeIfLatest = (problem: RefreshProblem | null) => {
      if (refreshNoticeTurnRef.current === turn) setRefreshProblem(problem);
    };
    try {
      const nextState = await stateSync.request(() => desktop.refreshProjectDashboard(dashboardId, trigger));
      const refreshed = nextState.projectDashboards?.find((dashboard) => dashboard.id === dashboardId);
      noticeIfLatest(refreshed ? refreshProblemOf(refreshed) : null);
    } catch {
      noticeIfLatest({ dashboardId, requestFailed: true, failures: [] });
    } finally {
      refreshingRef.current.delete(dashboardId);
      setRefreshingDashboardIds(new Set(refreshingRef.current));
    }
  };

  /** 만들기 창·지표 추가 창에서 고른 결과를 넣는다(카드는 채팅에서 얻은 마지막 결과를 보이고, 다시 계산은 "갱신"으로). 실패하면 창에 보일 문장. */
  const submitDashboardDialog = async (runIds: string[], target: DashboardTarget): Promise<ShownError | null> => {
    setIsSaving(true);
    setError(null);
    try {
      const knownDashboards = new Set(projectDashboards.map((dashboard) => dashboard.id));
      const nextState = await stateSync.request(() => desktop.addAnalysisRunsToDashboard(runIds, target), { ownsSaving: true });
      const dashboards = nextState.projectDashboards ?? [];
      const added = "dashboardId" in target
        ? dashboards.find((dashboard) => dashboard.id === target.dashboardId)
        : dashboards.find((dashboard) => !knownDashboards.has(dashboard.id));
      setDashboardDialog(null);
      if (added) {
        setSelectedDashboardId(added.id);
        setWorkbenchView("dashboard");
      }
      return null;
    } catch (addError) {
      return caughtError(addError);
    } finally {
      setIsSaving(false);
    }
  };

  /** 카드 편집기의 "카드로 넣기"·"카드 저장": desktop이 정의로 다시 계산해 저장하고, 고른 모양을 그 카드에 남긴다. 성공하면 창을 닫는다. */
  const submitMetric = async (definition: MetricDefinition, looks: ChartStyleOptions, newDashboardName?: string): Promise<ShownError | null> => {
    if (!metricBuilder) return null;
    const metricLocale = workspaceState?.preferences.locale ?? "en";
    setIsSaving(true);
    setError(null);
    try {
      const knownDashboards = new Set(projectDashboards.map((dashboard) => dashboard.id));
      // 편집기의 "모양" 탭에서 고른 모양은 정의와 같은 저장에서 남긴다: 고친 카드는 늘 그 모양으로(지운 모양도 반영),
      // 새 카드는 고른 것이 있을 때만. 모양을 받지 않는 차트(숫자·표)는 backend가 모양만 건너뛴다.
      const nextState = await stateSync.request(() => metricBuilder.kind === "edit"
        ? desktop.updateDashboardTileMetric(metricBuilder.tile.id, definition, metricLocale, looks)
        : desktop.addDashboardMetric(definition, metricLocale, metricBuilder.kind === "add"
          ? { dashboardId: metricBuilder.dashboard.id }
          : { newDashboardName: newDashboardName ?? "" }, Object.keys(looks).length > 0 ? looks : undefined), { ownsSaving: true });
      // 새로 만든 대시보드를 고른다.
      const created = metricBuilder.kind === "create"
        ? (nextState.projectDashboards ?? []).find((dashboard) => !knownDashboards.has(dashboard.id))
        : undefined;
      if (created) setSelectedDashboardId(created.id);
      setMetricBuilder(null);
      return null;
    } catch (saveError) {
      return caughtError(saveError);
    } finally {
      setIsSaving(false);
    }
  };

  /** 채팅의 "대시보드 만들기": 그 메시지의 결과와 말한 이름을 미리 채운 만들기 창. */
  const openDashboardOffer = async (offer: DashboardOffer) => {
    if (isSaving || !(await persistDraft())) return;
    setDashboardDialog({ kind: "create", name: offer.dashboardName, runIds: offer.runIds });
  };

  /** 답 아래 "맞는 답으로 저장": 저장 상태는 desktop이 실행 기록에 남긴다. */
  const saveAnswer = async (run: AnalysisRun, saved: boolean) => {
    setIsSaving(true);
    setError(null);
    try {
      await stateSync.request(() => desktop.setAnalysisRunConfirmed(run.id, saved), { ownsSaving: true });
    } catch (saveError) {
      setError(caughtError(saveError));
    } finally {
      setIsSaving(false);
    }
  };

  // 한 묶음의 맞는 답을 한 번에 저장하거나 거둔다: 하나씩 차례로(상태 갱신이 겹치지 않게).
  const saveAnswers = async (changes: Array<{ run: AnalysisRun; saved: boolean }>) => {
    setIsSaving(true);
    setError(null);
    try {
      for (const change of changes) await stateSync.request(() => desktop.setAnalysisRunConfirmed(change.run.id, change.saved), { ownsSaving: true });
    } catch (saveError) {
      setError(caughtError(saveError));
    } finally {
      setIsSaving(false);
    }
  };

  const saveChartImage = async (run: AnalysisRun, chart: HTMLElement, chooseLocation: boolean) => {
    const title = run.result.chartSpec?.title || run.requestText;
    setError(null);
    try {
      const png = await renderChartPng(chart, title);
      // 실행별로 저장하므로, 이미지를 렌더링하는 동안 채팅을 바꿔도 원래 채팅의 폴더를 유지한다.
      const saved = await desktop.saveChartImage(run.id, png, title, chooseLocation);
      if (saved) setResultNotice({ kind: "image", saved, inChatFolder: !chooseLocation, runId: run.id });
    } catch (saveError) {
      setError(`${copy.imageExportFailed} ${errorSentence(getErrorMessage(saveError), locale)}`);
    }
  };

  const deleteDashboard = async () => {
    if (!dashboardDeleteTarget) return;
    const deleted = await applyMutation(() => desktop.deleteProjectDashboard(dashboardDeleteTarget.id));
    if (deleted) {
      if (selectedDashboard?.id === dashboardDeleteTarget.id) setSelectedDashboardId(null);
      setDashboardDeleteTarget(null);
    }
  };

  const removeTile = async () => {
    if (!tileRemoveTarget) return;
    if (await applyMutation(() => desktop.removeDashboardTile(tileRemoveTarget.id))) setTileRemoveTarget(null);
  };

  /** "새 채팅"과 앱 이름(홈): 지금 채팅의 입력을 저장하고 저장 전 새 채팅 화면을 연다. 채팅은 첫 메시지를 보낼 때 만들어진다. */
  const openNewChat = async () => {
    if (isSaving || !selectedWorkspace || !(await persistDraft())) return;
    setChatMenuId(null);
    setWorkbenchView("analysis");
    setNewChatWorkspaceId(selectedWorkspace.id);
  };

  const handleChatDelete = async () => {
    if (isSaving || !chatDeleteTarget || chatDeleteTarget.id === pendingAnalysisRequest?.tabId || !(await persistDraft())) return;
    setIsSaving(true);
    setChatDialogError(null);
    try {
      setWorkspaceState(await desktop.closeTab(chatDeleteTarget.id));
      setChatDeleteTarget(null);
    } catch (deleteError) {
      setChatDialogError(caughtError(deleteError));
    } finally {
      setIsSaving(false);
    }
  };

  const handleRun = async (retryText?: string, answer?: AnalysisClarificationAnswer, correctionOf?: string) => {
    const typedText = (retryText ?? commandDraft).trim();
    if (isSaving || pendingAnalysisRequest || (!selectedTab && !isNewChat) || !selectedWorkspace || typedText.length === 0) return;
    // 질문을 이해할 모델이 없으면 보내지 않는다(입력창이 이유와 "모델 연결"을 보인다). 막는 근거는 backend `run_analysis`다.
    if (!workspaceState || !hasModelInUse(workspaceState.preferences.llmConnection)) return;
    // AIDA가 어느 측정값인지 물은 직후 입력한 것: 제시한 답 중 하나를 말하면 그것이 답이 되고,
    // 물었던 질문이 그 답으로 다시 돈다. 그 밖은 새 질문이다.
    const typedAnswer = retryText === undefined && !answer ? composerAnswer(typedText, openClarification(selectedAnalysisRuns)) : null;
    const requestText = typedAnswer?.requestText ?? typedText;
    const clarification = answer ?? typedAnswer?.clarification;
    const operationId = crypto.randomUUID();
    const workspaceId = selectedWorkspace.id;
    let tabId = selectedTab?.id;
    if (!tabId) {
      // 새 채팅의 첫 메시지: 이제 채팅을 만들고(이름 없이, 첫 답이 제목을 붙인다) 그 채팅에서 분석한다.
      // 만든 채팅의 snapshot과 새 채팅 화면 닫기를 한 번에 반영한다(사이에 앞 채팅이 보이거나 답이 "다른 채팅"으로 표시되지 않게).
      setIsSaving(true);
      try {
        const created = await desktop.createTab();
        tabId = created.selectedTabId ?? undefined;
        setNewChatWorkspaceId(null);
        setWorkspaceState(created);
      } catch (createError) {
        setError(caughtError(createError));
        return;
      } finally {
        setIsSaving(false);
      }
      if (!tabId) return;
      selectedTabIdRef.current = tabId;
    }
    activeAnalysisOperationRef.current = operationId;
    setAnalysisStage(null);
    setPendingAnalysisRequest({ id: operationId, tabId, workspaceId, text: requestText });
    analysisGroups.track(operationId, { tabId, text: requestText });
    setFailedAnalysisRequest(null);
    updateCommandDraft("");
    setError(null);
    // 실행은 앱을 붙잡지 않는다(isSaving을 쓰지 않음): 그동안 다른 채팅·프로젝트·설정을 쓸 수 있다.
    const markIfAway = (failed: boolean) => {
      if (selectedTabIdRef.current === tabId && !navigatingRef.current) return;
      setFinishedElsewhere((current) => [...current.filter((entry) => entry.tabId !== tabId), { tabId, workspaceId, failed }]);
    };
    try {
      // AIDA의 질문에 대한 답은 있을 때만 함께 보낸다(일반 요청은 인자 세 개를 유지한다).
      // 답이 저장된 뒤의 snapshot이다. 그사이 사용자가 옮겨 갔으면 그 이동의 응답이 더 나중 세대라 이 snapshot은 화면을 덮지 않고,
      // 모두 끝난 뒤 다시 가져온 snapshot이 지금 화면과 질문한 채팅의 새 답을 함께 담는다(useWorkspaceStateSync).
      await stateSync.request(() => (correctionOf
        ? desktop.runAnalysis(tabId, requestText, operationId, undefined, undefined, correctionOf)
        : clarification
          ? desktop.runAnalysis(tabId, requestText, operationId, clarification)
          : desktop.runAnalysis(tabId, requestText, operationId)));
      if (!canceledAnalysisOperationsRef.current.has(operationId)) markIfAway(false);
    } catch (runError) {
      if (!canceledAnalysisOperationsRef.current.has(operationId)) {
        // 다시 시도와 함께 요청을 계속 보여 준다. 그 채팅에 있으면 입력창이 편집하도록 요청을 다시 받는다.
        setFailedAnalysisRequest({ tabId, text: requestText, message: getErrorMessage(runError), clarification, correctionOf });
        if (selectedTabIdRef.current === tabId && !navigatingRef.current) updateCommandDraft(requestText);
        markIfAway(true);
      }
    } finally {
      canceledAnalysisOperationsRef.current.delete(operationId);
      analysisGroups.untrack(operationId);
      setPendingAnalysisRequest((current) => current?.id === operationId ? null : current);
      if (activeAnalysisOperationRef.current === operationId) activeAnalysisOperationRef.current = null;
    }
  };

  // 한 메시지의 여러 질문 중 실패한 질문 하나만 다시 계산한다: 다시 나누지 않고 같은 묶음으로 저장된다(desktop.runAnalysis의 requestGroup).
  const handleRetryQuestion = async (group: LiveGroup, index: number) => {
    const item = group.items[index];
    if (isSaving || pendingAnalysisRequest || !selectedWorkspace || !item) return;
    if (!workspaceState || !hasModelInUse(workspaceState.preferences.llmConnection)) return;
    const operationId = crypto.randomUUID();
    const tabId = group.tabId;
    activeAnalysisOperationRef.current = operationId;
    setAnalysisStage(null);
    setPendingAnalysisRequest({ id: operationId, tabId, workspaceId: selectedWorkspace.id, text: item.question, groupId: group.groupId });
    analysisGroups.track(operationId, { tabId, text: group.text, retry: { groupId: group.groupId, index } });
    analysisGroups.setItem(group.groupId, index, { status: "RUNNING", stage: null, error: undefined });
    setError(null);
    try {
      await stateSync.request(() => desktop.runAnalysis(tabId, item.question, operationId, undefined, retryRequestGroup(group, index)));
      analysisGroups.setItem(group.groupId, index, { status: "SAVED" });
    } catch (runError) {
      const canceled = canceledAnalysisOperationsRef.current.has(operationId);
      analysisGroups.setItem(group.groupId, index, canceled ? { status: "CANCELED" } : { status: "FAILED", error: getErrorMessage(runError) });
    } finally {
      canceledAnalysisOperationsRef.current.delete(operationId);
      analysisGroups.untrack(operationId);
      setPendingAnalysisRequest((current) => current?.id === operationId ? null : current);
      if (activeAnalysisOperationRef.current === operationId) activeAnalysisOperationRef.current = null;
    }
  };

  const handleCancelAnalysis = async () => {
    if (!pendingAnalysisRequest) return;
    const operationId = pendingAnalysisRequest.id;
    canceledAnalysisOperationsRef.current.add(operationId);
    activeAnalysisOperationRef.current = null;
    setPendingAnalysisRequest(null);
    try {
      await desktop.cancelAnalysis(operationId);
    } catch (cancelError) {
      setError(caughtError(cancelError));
    }
  };

  const startTabRename = (tab: AnalysisTab) => {
    setChatMenuId(null);
    setChatDialogError(null);
    setEditingTabId(tab.id);
    setTabTitleDraft(tab.title);
  };

  const saveTabRename = async (tab: AnalysisTab) => {
    if (isSaving) return;
    if (!tabTitleIsValid(tabTitleDraft)) {
      setChatDialogError(copy.invalidTabName);
      return;
    }
    if (!(await persistDraft())) return;
    setIsSaving(true);
    setChatDialogError(null);
    try {
      setWorkspaceState(await desktop.renameTab(tab.id, tabTitleDraft.trim()));
      setEditingTabId(null);
    } catch (renameError) {
      setChatDialogError(caughtError(renameError));
    } finally {
      setIsSaving(false);
    }
  };

  const handleTabTitleKeyDown = (event: ReactKeyboardEvent<HTMLInputElement>, tab: AnalysisTab) => {
    if (event.key === "Enter") {
      event.preventDefault();
      void saveTabRename(tab);
    }
    if (event.key === "Escape") {
      setEditingTabId(null);
    }
  };

  const handleTabPointerDown = (event: ReactPointerEvent<HTMLElement>, tabId: string) => {
    if (event.button > 0 || isSaving) return;
    updateDropTarget(null);
    setPointerDrag({ tabId, pointerId: event.pointerId });
  };


  const handlePreferenceChange = (theme: AppTheme, locale: AppLocale) => {
    void applyMutation(() => desktop.updatePreferences(theme, locale));
  };

  const toggleSidebarSection = (section: SidebarSectionKey) => {
    const nextSections: SidebarSections = {
      ...sidebarSections,
      [section]: !sidebarSections[section],
    };
    void applyMutation(() => desktop.updateSidebarSections(nextSections));
  };

  if (!workspaceState) {
    return (
      <LocaleContext.Provider value={locale}>
        <main className="startup-screen" data-theme={startupLook().theme}>
          {startup ? (
            <StartupRecovery startup={startup} locale={locale} copy={copy} onChange={setStartup} onReady={() => { setStartup(null); void load(); }} />
          ) : (
            <section className="startup-panel">
              <h1>{copy.openingWorkspace}</h1>
              {error ? (
                <InlineNotice
                  tone="danger"
                  title={copy.loadFailed}
                  detail={shownError(error, locale)}
                  actions={<Button variant="secondary" onClick={() => void load()}>{copy.tryAgain}</Button>}
                />
              ) : (
                <LoadingState label={copy.loadingState} />
              )}
            </section>
          )}
        </main>
      </LocaleContext.Provider>
    );
  }

  const { preferences } = workspaceState;
  const chartEditRun = chartEditRunId ? workspaceState.analysisRuns.find((run) => run.id === chartEditRunId) ?? null : null;
  const chartEditTile = chartEditTileId
    ? projectDashboards.flatMap((dashboard) => dashboard.tiles).find((tile) => tile.id === chartEditTileId) ?? null
    : null;
  // 결과 표시 설정은 설정 화면에서 뺐다(2026-12-01 사용자 요청). 저장된 값(기본: 둘 다 꺼짐)은 그대로 따른다.
  const resultDisplay = preferences.resultDisplay ?? DEFAULT_RESULT_DISPLAY;
  const hasData = workspaceState.dataSources.length > 0;
  // 분석에 쓰는 모델이 없다: 질문을 보내지 않고 모델 연결로 안내한다(모델 없이 답하는 planner는 없다).
  const noModel = !hasModelInUse(preferences.llmConnection);
  // 시간대가 없는 프로젝트의 날짜·시간 컬럼(사용자가 달리 말하기 전까지 현지 시각으로 읽는다).
  const unzonedTargets = workspaceState.dataSources
    .map((source) => ({ source, fields: unzonedTimeColumns(source, workspaceState.observedColumns?.[source.id]) }))
    .filter((target) => target.fields.length > 0);
  const openAddData = selectedWorkspace && !isSaving ? () => openDataSourceDialog() : null;
  const closeMenus = () => {
    setWorkspaceMenuId(null);
    setDataSourceMenuId(null);
    setChatMenuId(null);
  };
  const composer = (centered: boolean) => (
    <AnalysisCommandComposer
      copy={copy}
      value={commandDraft}
      disabled={isSaving || Boolean(activePendingAnalysisRequest)}
      sendBlocked={noModel ? copy.noModelToAsk : runningElsewhere ? copy.runningInOtherChat : null}
      blockedAction={noModel ? { label: copy.modelConnection, onClick: () => setIsModelConnectionOpen(true) } : null}
      hasData={hasData}
      isRunning={Boolean(activePendingAnalysisRequest)}
      centered={centered}
      onChange={updateCommandDraft}
      onBlur={() => void persistDraft()}
      onSubmit={() => void handleRun()}
      onCancel={() => void handleCancelAnalysis()}
      onOpenChartCatalog={() => setChartCatalogOpen(true)}
    />
  );
  const resultActions: ResultActions = {
    busy: isSaving,
    // 질문을 시작하는 답 아래 동작(정정, 추천 질문, 되묻기 답, 다시 시도)도 입력창과 같은 조건이다.
    canAsk: !pendingAnalysisRequest && !noModel,
    onSaveImage: (run, chart, chooseLocation) => void saveChartImage(run, chart, chooseLocation),
    onOpenDashboardOffer: (offer) => void openDashboardOffer(offer),
    onEditChartLook: (run) => setChartEditRunId(run.id),
    onAnswerClarification: (run, answer) => {
      const question = run.result.planning?.clarification?.question;
      if (question) void handleRun(run.requestText, { question, answer });
    },
    onAskSuggestion: (question) => void handleRun(question),
    onFixAnswer: (message, runId) => void handleRun(message, undefined, runId),
    onSaveAnswer: (run, saved) => void saveAnswer(run, saved),
    onSaveAnswers: (changes) => void saveAnswers(changes),
  };
  const notices = (error || resultNotice) && (
    <div className="workbench-notices">
      {resultNotice?.kind === "image" && (
        <InlineNotice
          tone="success"
          title={resultNotice.inChatFolder ? copy.imageSaved(resultNotice.saved.fileName) : copy.imageSavedTo(resultNotice.saved.path)}
          actions={resultNotice.inChatFolder
            ? <Button variant="ghost" icon={FolderOpen} onClick={() => void desktop.openChartImageFolder(resultNotice.runId).catch((openError: unknown) => setError(caughtError(openError)))}>{copy.openChartFolder}</Button>
            : undefined}
          dismissLabel={copy.dismiss}
          onDismiss={() => setResultNotice(null)}
        />
      )}
      {error && <InlineNotice tone="danger" title={copy.actionFailed} detail={shownError(error, locale)} dismissLabel={copy.dismiss} onDismiss={() => setError(null)} />}
    </div>
  );
  const editingTab = editingTabId ? workspaceState.tabs.find((tab) => tab.id === editingTabId) : undefined;

  return (
    <LocaleContext.Provider value={locale}>
    <main className="workspace-app" data-theme={preferences.theme}>
      <header className="app-bar">
        <div className="app-brand">
          {/* 홈: 지금 프로젝트의 새 채팅 화면(ui-foundation §3). */}
          <button type="button" className="app-brand-home" aria-label={copy.goHome} title={copy.goHome} onClick={() => void openNewChat()}>
            <span className="app-brand-mark" aria-hidden="true">A</span>
            <span>{copy.appName}</span>
          </button>
          {buildChannel && <Badge>{buildChannel}</Badge>}
        </div>
        <div className="app-bar-spacer" />
        {/* 엔진 상태는 문제가 있을 때만 보여 준다(ui-foundation §3). */}
        {health.kind === "error" && (
          <div className="app-bar-status">
            <Badge tone="danger" title={`${copy.engineUnavailableHint} ${errorSentence(health.message, locale)}`}>{copy.engineUnavailable}</Badge>
          </div>
        )}
        <div className="settings-control" data-actions-menu>
          <IconButton
            icon={Settings}
            label={copy.settings}
            aria-expanded={isSettingsOpen}
            onClick={() => setIsSettingsOpen((value) => !value)}
          />
          {isSettingsOpen && (
            <section
              className="settings-popover"
              aria-label={copy.settings}
              onKeyDown={(event) => {
                if (event.key === "Escape") setIsSettingsOpen(false);
              }}
            >
              <h2>{copy.settings}</h2>
              <label htmlFor="theme-select">{copy.theme}</label>
              <SelectInput
                id="theme-select"
                value={preferences.theme}
                disabled={isSaving}
                onChange={(event) => handlePreferenceChange(event.target.value as AppTheme, preferences.locale)}
              >
                <option value="dark">{copy.dark}</option>
                <option value="light">{copy.light}</option>
              </SelectInput>
              <label htmlFor="language-select">{copy.language}</label>
              <SelectInput
                id="language-select"
                value={preferences.locale}
                disabled={isSaving}
                onChange={(event) => handlePreferenceChange(preferences.theme, event.target.value as AppLocale)}
              >
                <option value="en">{copy.english}</option>
                <option value="ko">{copy.korean}</option>
              </SelectInput>
              <label htmlFor="user-time-zone-select">{copy.userTimeZone}</label>
              <SelectInput
                id="user-time-zone-select"
                value={preferences.userTimeZone ?? ""}
                disabled={isSaving}
                onChange={(event) => void applyMutation(() => desktop.updateUserTimeZone(event.target.value))}
              >
                <option value="">{copy.userTimeZoneFollowPc}</option>
                {USER_TIME_ZONE_OFFSETS.map((offset) => <option key={offset} value={offset}>{`UTC${offset}`}</option>)}
              </SelectInput>
              <ModelConnectionEntry connection={preferences.llmConnection} copy={copy} onOpen={() => setIsModelConnectionOpen(true)} />
              <MetadataDraftEntry enabled={preferences.metadataAiDraft !== false} connection={preferences.llmConnection} copy={copy} disabled={isSaving}
                onChange={(enabled) => void applyMutation(() => desktop.updateMetadataAiDraft(enabled))} />
              <CloudAccountsEntry accounts={workspaceState.cloudAccounts ?? []} copy={copy} onOpen={() => setIsCloudAccountsOpen(true)} />
              <ChartSettingsEntry copy={copy} onOpen={() => setIsChartSettingsOpen(true)} />
            </section>
          )}
        </div>
      </header>

      {isChartSettingsOpen && <ChartSettingsDialog copy={copy} locale={locale} onClose={() => setIsChartSettingsOpen(false)} />}

      {isCloudAccountsOpen && (
        <CloudAccountsDialog
          accounts={workspaceState.cloudAccounts ?? []}
          copy={copy}
          onStateChange={setWorkspaceState}
          onClose={() => setIsCloudAccountsOpen(false)}
        />
      )}

      {isModelConnectionOpen && (
        <ModelConnectionDialog
          connection={preferences.llmConnection}
          locale={locale}
          copy={copy}
          onStateChange={setWorkspaceState}
          onClose={() => setIsModelConnectionOpen(false)}
        />
      )}

      {workspaceDialogMode && (
        <WorkspaceDialog
          mode={workspaceDialogMode}
          name={workspaceName}
          accessModel={initialSessionAccessModel}
          error={workspaceCreateError}
          isSaving={isSaving}
          copy={copy}
          onNameChange={setWorkspaceName}
          onAccessModelChange={setInitialSessionAccessModel}
          onClose={closeWorkspaceDialog}
          onSubmit={(event) => void handleWorkspaceSave(event)}
        />
      )}

      {isDataSourceDialogOpen && (
        <DataSourceDialog
          mode={dataSourceDialogMode}
          address={dataAddress}
          updateMode={dataSourceUpdateMode}
          textEncoding={dataSourceTextEncoding}
          databaseDsn={databaseDsn}
          odbcDataSources={odbcDataSources}
          projectProvider={projectDatabaseProvider(workspaceState.dataSources)}
          projectTables={projectDirectTables(workspaceState.dataSources)}
          projectCloudTables={projectCloudTables(workspaceState.dataSources)}
          projectCollections={projectMongoCollections(workspaceState.dataSources)}
          savedCloudAccounts={workspaceState.cloudAccounts ?? []}
          error={dataSourceError}
          isSaving={isSaving}
          copy={copy}
          locale={locale}
          columnMetadataCopy={columnMetadataCopy}
          onAddressChange={setDataAddress}
          onUpdateModeChange={setDataSourceUpdateMode}
          onTextEncodingChange={setDataSourceTextEncoding}
          onDatabaseDsnChange={setDatabaseDsn}
          onChooseFile={() => void chooseLocalDataSourceFile()}
          onClose={closeDataSourceDialog}
          onSubmitFile={(event) => void handleLocalFileDataSourceSave(event)}
          onSubmitDatabase={(event, provider) => void handleOdbcDataSourceSave(event, provider)}
          onDirectDatabaseAdded={(state) => {
            setWorkspaceState(state);
            closeDataSourceDialog();
          }}
          onStateRefresh={setWorkspaceState}
        />
      )}

      <ConfirmationDialogs
        workspaceTarget={workspaceDeleteTarget}
        dataSourceTarget={dataSourceDeleteTarget}
        chatTarget={chatDeleteTarget}
        tabCount={workspaceState.tabs.length}
        workspaceError={workspaceCreateError}
        dataSourceError={dataSourceDeleteError}
        chatError={chatDialogError}
        isSaving={isSaving}
        copy={copy}
        onCloseWorkspace={closeWorkspaceDeleteDialog}
        onConfirmWorkspace={() => void handleWorkspaceDelete()}
        onCloseDataSource={closeDataSourceDeleteDialog}
        onConfirmDataSource={() => void handleDataSourceDelete()}
        onCloseChat={closeChatDeleteDialog}
        onConfirmChat={() => void handleChatDelete()}
      />

      {tileRemoveTarget && (
        <ConfirmDialog
          title={copy.removeCardTitle}
          subject={tileRemoveTarget.title}
          confirmLabel={copy.removeCard}
          cancelLabel={copy.cancel}
          closeLabel={copy.close}
          busy={isSaving}
          onConfirm={() => void removeTile()}
          onCancel={() => { if (!isSaving) setTileRemoveTarget(null); }}
        >
          <p>{copy.removeCardDescription}</p>
        </ConfirmDialog>
      )}

      {dashboardDeleteTarget && (
        <ConfirmDialog
          title={copy.deleteDashboardTitle}
          subject={dashboardDeleteTarget.name}
          confirmLabel={copy.delete}
          cancelLabel={copy.cancel}
          closeLabel={copy.close}
          busy={isSaving}
          onConfirm={() => void deleteDashboard()}
          onCancel={() => { if (!isSaving) setDashboardDeleteTarget(null); }}
        >
          <p>{copy.deleteDashboardDescription}</p>
        </ConfirmDialog>
      )}

      {dashboardPrompt && (
        <PromptDialog
          title={dashboardPrompt.kind === "rename" ? copy.renameDashboard : copy.renameCard}
          label={dashboardPrompt.kind === "rename" ? copy.dashboardName : copy.cardName}
          initialValue={dashboardPrompt.kind === "rename" ? dashboardPrompt.dashboard.name : cardTitle(dashboardPrompt.tile)}
          submitLabel={copy.save}
          cancelLabel={copy.cancel}
          closeLabel={copy.close}
          maxLength={dashboardPrompt.kind === "rename" ? 80 : 160}
          busy={isSaving}
          onSubmit={(name) => void submitDashboardName(name)}
          onCancel={() => setDashboardPrompt(null)}
        />
      )}

      {dashboardDialog && (
        <DashboardCreateDialog
          mode={dashboardDialog.kind === "create"
            ? { kind: "create", name: dashboardDialog.name, runIds: dashboardDialog.runIds }
            : { kind: "add", dashboard: dashboardDialog.dashboard }}
          locale={locale}
          copy={copy}
          busy={isSaving}
          loadCharts={desktop.projectCharts}
          onSubmit={submitDashboardDialog}
          onClose={() => setDashboardDialog(null)}
        />
      )}

      {metricBuilder && (
        <CardEditor
          mode={metricBuilder.kind === "add" ? { kind: "add", dashboardName: metricBuilder.dashboard.name } : metricBuilder}
          sources={workspaceState.dataSources}
          observedColumns={workspaceState.observedColumns}
          locale={locale}
          copy={copy}
          busy={isSaving}
          loadPreview={(definition) => desktop.previewDashboardMetric(definition, locale)}
          loadEstimate={(definition) => desktop.estimateDashboardMetric(definition, locale)}
          onSubmit={submitMetric}
          onClose={() => setMetricBuilder(null)}
        />
      )}

      {textImportSettingsSource && (
        <TextImportSettingsDialog
          source={textImportSettingsSource}
          isSaving={isSaving}
          setIsSaving={setIsSaving}
          setWorkspaceState={setWorkspaceState}
          copy={copy}
          columnMetadataCopy={columnMetadataCopy}
          onClose={() => setTextImportSettingsSource(null)}
        />
      )}

      {columnMetadataSource && (
        <ColumnMetadataDialog
          source={columnMetadataSource}
          initialField={columnMetadataField}
          workspaceState={workspaceState}
          isSaving={isSaving}
          setIsSaving={setIsSaving}
          setWorkspaceState={setWorkspaceState}
          copy={copy}
          columnMetadataCopy={columnMetadataCopy}
          onClose={() => setColumnMetadataSource(null)}
          onOpenTextImport={() => {
            // 텍스트 파일 읽기 설정은 따로 된 대화상자다: 이 화면을 닫고 연다.
            const target = columnMetadataSource;
            setColumnMetadataSource(null);
            openTextImportSettings(target);
          }}
        />
      )}

      {isTimeZoneDialogOpen && unzonedTargets.length > 0 && (
        <TimeZoneDialog
          targets={unzonedTargets}
          isSaving={isSaving}
          setIsSaving={setIsSaving}
          setWorkspaceState={setWorkspaceState}
          copy={copy}
          text={columnMetadataCopy}
          onClose={() => setIsTimeZoneDialogOpen(false)}
        />
      )}

      {chartCatalogOpen && <ChartCatalogDialog copy={copy} locale={locale} onClose={() => setChartCatalogOpen(false)} />}

      {chartEditRun?.result.chartSpec && (
        <ChartLookEditDialog chart={chartEditRun.result.chartSpec} copy={copy} locale={locale}
          save={(looks) => desktop.updateAnalysisRunChartLooks(chartEditRun.id, looks)}
          onSaved={setWorkspaceState} onClose={() => setChartEditRunId(null)} />
      )}

      {chartEditTile && (
        <ChartLookEditDialog chart={chartEditTile.chartSpec} copy={copy} locale={locale}
          save={(looks) => desktop.updateDashboardTileChartLooks(chartEditTile.id, looks)}
          onSaved={setWorkspaceState} onClose={() => setChartEditTileId(null)} />
      )}

      {editingTab && (
        <ChatNameDialog
          value={tabTitleDraft}
          error={chatDialogError}
          isSaving={isSaving}
          copy={copy}
          onChange={setTabTitleDraft}
          onClose={() => { if (!isSaving) setEditingTabId(null); }}
          onSubmit={() => void saveTabRename(editingTab)}
        />
      )}

      <WorkspaceSidebar
        workspaces={workspaceState.workspaces}
        selectedWorkspace={selectedWorkspace}
        tabs={workspaceState.tabs}
        selectedTabId={selectedTab?.id ?? null}
        dataSources={workspaceState.dataSources}
        dataSourceEntries={dataSourceEntries}
        selectedDataSource={selectedDataSource}
        sidebarSections={sidebarSections}
        workspaceMenuId={workspaceMenuId}
        dataSourceMenuId={dataSourceMenuId}
        chatMenuId={chatMenuId}
        expandedDatabaseGroups={expandedDatabaseGroups}
        metadataCacheStatus={metadataCacheStatus}
        metadataCacheError={metadataCacheError}
        isSaving={isSaving}
        running={pendingAnalysisRequest ? { tabId: pendingAnalysisRequest.tabId, workspaceId: pendingAnalysisRequest.workspaceId } : null}
        finishedElsewhere={finishedElsewhere}
        locale={locale}
        copy={copy}
        columnMetadataCopy={columnMetadataCopy}
        onToggleSidebarSection={toggleSidebarSection}
        onCreateWorkspace={() => openWorkspaceDialog("create")}
        onSelectWorkspace={(workspaceId) => void handleWorkspaceSelect(workspaceId)}
        onToggleWorkspaceMenu={(workspaceId) => {
          setDataSourceMenuId(null);
          setChatMenuId(null);
          setWorkspaceMenuId((id) => (id === workspaceId ? null : workspaceId));
        }}
        onCloseMenus={closeMenus}
        onRenameWorkspace={(workspace) => {
          setWorkspaceMenuId(null);
          openWorkspaceDialog("rename", workspace);
        }}
        onDeleteWorkspace={(workspace) => {
          setWorkspaceMenuId(null);
          setWorkspaceCreateError(null);
          setWorkspaceDeleteTarget(workspace);
        }}
        onCreateChat={() => void openNewChat()}
        onSelectChat={(tabId) => void handleTabSelect(tabId)}
        onToggleChatMenu={(tabId) => {
          setWorkspaceMenuId(null);
          setDataSourceMenuId(null);
          setChatMenuId((id) => id === tabId ? null : tabId);
        }}
        onRenameChat={startTabRename}
        onDeleteChat={(tab) => {
          setChatMenuId(null);
          setChatDialogError(null);
          setChatDeleteTarget(tab);
        }}
        onCreateDataSource={() => openDataSourceDialog()}
        onSelectDataSource={handleDataSourceSelect}
        onToggleDataSourceMenu={(sourceId) => {
          setWorkspaceMenuId(null);
          setChatMenuId(null);
          setDataSourceMenuId((id) => id === sourceId ? null : sourceId);
        }}
        onOpenColumnMetadata={openColumnMetadataDialog}
        onOpenTextImportSettings={openTextImportSettings}
        onRefreshDatabaseSchema={refreshDatabaseSchema}
        schemaCheck={workspaceState?.schemaCheck}
        draftProgress={draftProgress}
        unzonedTimeColumns={{ columns: unzonedTargets.reduce((total, target) => total + target.fields.length, 0), tables: unzonedTargets.length }}
        onSetTimeZones={() => setIsTimeZoneDialogOpen(true)}
        onCheckSourceChanges={() => void applyMutation(() => desktop.checkSourceChanges())}
        unreadableSources={unreadableOf("DATA_SOURCE")}
        onRequestDataSourceRemove={requestDataSourceRemove}
        onToggleDatabaseGroup={toggleDatabaseGroup}
      />

      <section className="workbench">
        {selectedTab || isNewChat ? (
          <>
            <header className="view-header">
              <h1 className="view-header-title" title={selectedTab?.title ?? copy.newChatTitle}>{selectedTab?.title ?? copy.newChatTitle}</h1>
              <Tabs
                label={copy.chatViews}
                current={workbenchView}
                disabled={isSaving}
                items={[{ id: "analysis", label: copy.analysis }, { id: "dashboard", label: copy.dashboard }]}
                onSelect={(view) => void (view === "dashboard" ? openDashboardView() : setWorkbenchView("analysis"))}
              />
              {hasData && (
                <span className="view-header-meta">
                  {copy.dataInUse(formatCount(workspaceState.dataSources.length, locale), workspaceState.dataSources.length)}
                </span>
              )}
            </header>
            {workbenchView === "dashboard" ? (
              <>
                <DrawGuard part="view" copy={copy} resetKey={workspaceState} frame={(notice) => <section className="view-body">{notice}</section>}>
                  <ProjectDashboardView
                    dashboards={projectDashboards}
                    dashboard={selectedDashboard}
                    locale={locale}
                    copy={copy}
                    sources={workspaceState.dataSources}
                    busy={isSaving}
                    refreshing={selectedDashboard !== null && refreshingDashboardIds.has(selectedDashboard.id)}
                    refreshProblem={refreshProblem !== null && refreshProblem.dashboardId === selectedDashboard?.id ? refreshProblem : null}
                    onSelectDashboard={setSelectedDashboardId}
                    onCreateDashboard={() => setDashboardDialog({ kind: "create" })}
                    onRenameDashboard={(dashboard) => setDashboardPrompt({ kind: "rename", dashboard })}
                    onDeleteDashboard={setDashboardDeleteTarget}
                    onAddMetrics={(dashboard) => setDashboardDialog({ kind: "add", dashboard })}
                    onBuildMetric={(dashboard) => setMetricBuilder(dashboard ? { kind: "add", dashboard } : { kind: "create" })}
                    onEditTileMetric={(tile) => { if (tile.definition) setMetricBuilder({ kind: "edit", tile: { ...tile, definition: tile.definition } }); }}
                    onRefresh={(dashboard) => void refreshDashboard(dashboard.id, "MANUAL")}
                    onArrange={(dashboard, tiles) => applyMutation(() => desktop.arrangeDashboardTiles(dashboard.id, tiles))}
                    onRenameTile={(tile) => setDashboardPrompt({ kind: "renameTile", tile })}
                    onEditTileChart={(tile) => setChartEditTileId(tile.id)}
                    onRemoveTile={(tile) => setTileRemoveTarget({ id: tile.id, title: cardTitle(tile) })}
                    unreadableCards={selectedDashboard ? unreadableOf("DASHBOARD_CARD", selectedDashboard.id) : []}
                    onRemoveUnreadableCard={(record) => setTileRemoveTarget({ id: record.id, title: record.name || copy.unreadable.card })}
                    loadSnapshots={desktop.projectDashboardSnapshots}
                    loadSnapshot={desktop.projectDashboardSnapshot}
                  />
                </DrawGuard>
                {notices}
              </>
            ) : (
              <>
                <section ref={chatScroll.bodyRef} onScroll={chatScroll.onScroll} className={`view-body${isEmptyAnalysisSession ? " centered" : ""}`}>
                  {isEmptyAnalysisSession ? (
                    <AnalysisStart
                      hasData={hasData}
                      dataKind={selectedWorkspace?.accessModel ?? "FILES"}
                      lastCommand={selectedTab?.lastCommand ?? null}
                      copy={copy}
                      composer={composer(true)}
                      onAddData={openAddData}
                    />
                  ) : (
                    <DrawGuard part="view" copy={copy} resetKey={workspaceState}>
                      <AnalysisConversation
                        runs={selectedAnalysisRuns}
                        unreadableAnswers={unreadableAnswers}
                        sources={workspaceState.dataSources}
                        // 묶음을 시작한 실행(첫 묶음 event 뒤)과 질문 하나의 다시 시도는 묶음 차례 안에 진행을 보인다.
                        pendingRequest={activePendingAnalysisRequest && !activePendingAnalysisRequest.groupId && !analysisGroups.isGroupOperation(activePendingAnalysisRequest.id)
                          ? activePendingAnalysisRequest.text : null}
                        pendingStage={activePendingAnalysisRequest && analysisStage?.id === activePendingAnalysisRequest.id ? analysisStage.stage : null}
                        display={resultDisplay}
                        failedRequest={activeFailedRequest}
                        locale={locale}
                        copy={copy}
                        dataViewCopy={dataViewCopy}
                        onRetry={(text) => void handleRun(text, activeFailedRequest?.clarification, activeFailedRequest?.correctionOf)}
                        liveGroups={analysisGroups.groups.filter((group) => group.tabId === selectedTab?.id)}
                        onRetryQuestion={(group, index) => void handleRetryQuestion(group, index)}
                        onOpenSettings={() => setIsModelConnectionOpen(true)}
                        actions={resultActions}
                        analysisResultPages={analysisResultPages}
                        analysisResultPageLoadingKey={analysisResultPageLoadingKey}
                        analysisResultPageError={analysisResultPageError}
                        onAnalysisResultPageChange={(runId, page) => void loadAnalysisResultPage(runId, page)}
                      />
                    </DrawGuard>
                  )}
                </section>
                {notices}
                {!isEmptyAnalysisSession && composer(false)}
              </>
            )}
          </>
        ) : (
          <>
            <div className="no-session-body">
              <EmptyState
                icon={Folder}
                title={copy.noProject}
                description={copy.noProjectDescription}
                action={<Button variant="primary" icon={Plus} disabled={isSaving} onClick={() => openWorkspaceDialog("create")}>{copy.createWorkspace}</Button>}
              />
            </div>
            {notices}
          </>
        )}
      </section>
    </main>
    </LocaleContext.Provider>
  );
}
