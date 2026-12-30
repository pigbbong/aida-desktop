import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import type {
  AnalysisClarificationAnswer,
  AnalysisGroupEvent, AnalysisProgressEvent, AnalysisRequestGroup, AnalysisResultRecord, AnalysisView, AppLocale, AppTheme, ColumnMetadataInput, ColumnReference, DashboardSnapshot, DashboardSnapshotSummary, DashboardSnapshotTrigger, DashboardTileArrangeInput, DataPreview, EventFieldBinding,
  SavedChartImage,
  EventQuery, EventQueryResult, SchemaProfileCompatibility,
  GlobalMetadataApplyMode, GlobalMetadataBindingMode, GlobalMetadataProfileCompatibility,
  SidebarSections, SidecarHealth, WorkspaceState, WorkspaceAccessModel, DataSourceUpdateMode, MetadataCacheStatus, TextEncoding,
  ChatgptSignInStart, LlmAuthMethod, LlmProvider, MetricDefinition, MetricEstimate, MetricPreview, ProjectChart, ResultDisplayPreferences, MetadataDraftProgress, ChartStyleSettings, ChartStyleOptions,
  StartupState, CloudProvider, CloudCredentialKind, DocumentStructure, DataSourceField,
} from "../types/domain";

export type ConfiguredOdbcDataSource = {
  dsn: string;
  driver: string;
};

export type DirectDatabaseProvider = "POSTGRESQL" | "SQLSERVER" | "MYSQL" | "MARIADB";

export type DirectDatabaseConnectionConfig = {
  provider: DirectDatabaseProvider;
  host: string;
  port: number;
  database: string;
  username: string;
  sslMode: string;
  /** 서버 인증서에 서명한 CA의 선택적 PEM 파일(SQL Server 제외). */
  caCertificatePath?: string;
};

export type DirectDatabaseConnectionRequest = {
  connection: DirectDatabaseConnectionConfig;
  password: string;
};

/** 직접 연결의 테이블 하나(tests/fixtures/contracts/direct-database-table-selection.json). */
export type DatabaseTableName = {
  catalog: string;
  schema: string;
  table: string;
};

export type DirectDatabaseDiscovery = {
  provider: DirectDatabaseProvider;
  tables: DatabaseTableName[];
};

export type DirectDatabaseTestResult = {
  provider: DirectDatabaseProvider;
  connected: boolean;
};

/** Cloud 연결 계약(tests/fixtures/contracts/cloud-connection.json, cloud-accounts.json). 클라우드와 로그인 방식은 `types/workspace.ts`에 있다. */
export type { CloudProvider, CloudCredentialKind } from "../types/domain";

/**
 * 키 파일은 경로만 넘긴다. 내용은 desktop이 읽고 화면으로 돌아오지 않는다. 저장된 계정으로 로그인하면 `accountId`만 넘기고
 * 키 파일은 넘기지 않는다(방식은 그 계정의 방식이어야 한다).
 */
export type CloudSignIn = {
  provider: CloudProvider;
  credentialKind: CloudCredentialKind;
  keyFile?: string;
  accountId?: string;
};

export type CloudProject = {
  id: string;
  name: string;
};

export type CloudAccount = {
  provider: CloudProvider;
  account: string | null;
  projects: CloudProject[];
};

export type LocalCloudLogin = {
  available: boolean;
};

/** 고른 프로젝트와 질의 하나의 조회량 상한(bytes, 10MB-10TB, 기본 1GB). */
export type CloudConnectionRequest = {
  signIn: CloudSignIn;
  projectId: string;
  maxBytesBilled: number;
};

export type CloudDiscovery = {
  provider: "BIGQUERY";
  tables: DatabaseTableName[];
};

/**
 * NoSQL 연결 계약(tests/fixtures/contracts/nosql-connection.json, nosql-discovery.json). 지금은 MongoDB 하나다.
 * 연결 설정에는 비밀번호가 없다. 비밀번호는 요청에만 담겨 Windows 자격 증명 관리자로 간다(인증 없는 연결이면 빈 값).
 */
export type NosqlProvider = "MONGODB";
export type MongoConnectionMode = "STANDARD" | "SRV";
export type MongoTlsMode = "DISABLED" | "REQUIRED" | "TRUST_SERVER_CERTIFICATE";

export type MongoConnectionConfig = {
  mode: MongoConnectionMode;
  host: string;
  /** 호스트 연결(STANDARD)에만 있다. SRV 주소는 DNS가 포트를 준다. */
  port?: number;
  database: string;
  username: string;
  authSource: string;
  tlsMode: MongoTlsMode;
  caCertificatePath?: string;
};

export type NosqlConnectionRequest = {
  provider: NosqlProvider;
  connection: MongoConnectionConfig;
  password: string;
};

export type NosqlTestResult = {
  provider: NosqlProvider;
  serverVersion: string;
  /** 이 계정이 데이터를 쓸 수 있는지. AIDA는 읽기만 하지만, 화면은 읽기 전용 계정을 권한다. */
  writeAccess: boolean;
  collectionCount: number;
};

export type NosqlCollection = {
  name: string;
  kind: string;
  documentEstimate: number | null;
  fields?: DataSourceField[];
  documentStructure?: DocumentStructure;
  indexes?: string[][];
};

export type NosqlDiscovery = {
  provider: NosqlProvider;
  database: string;
  collections: NosqlCollection[];
};

export const desktop = {
  bootstrap: () => invoke<WorkspaceState>("bootstrap_state"),
  /** 저장 파일을 열었는지와, 열지 못했으면 고를 수 있는 사본. */
  startupState: () => invoke<StartupState>("startup_state"),
  /** 저장 파일을 다시 열어 본다(다른 프로그램이 잡고 있던 경우 등). */
  retryStartup: () => invoke<StartupState>("retry_startup"),
  /** 고른 사본으로 연다. 지금 파일은 지우지 않고 따로 둔다. */
  restoreSavedCopy: (copyId: string) => invoke<StartupState>("restore_saved_copy", { copyId }),
  /** 빈 저장 파일로 시작한다. 지금 파일은 지우지 않고 따로 둔다. */
  startEmpty: () => invoke<StartupState>("start_empty"),
  createWorkspace: (name: string, accessModel: WorkspaceAccessModel) =>
    invoke<WorkspaceState>("create_workspace", { name, accessModel }),
  selectWorkspace: (workspaceId: string) =>
    invoke<WorkspaceState>("select_workspace", { workspaceId }),
  renameWorkspace: (workspaceId: string, name: string) =>
    invoke<WorkspaceState>("rename_workspace", { workspaceId, name }),
  deleteWorkspace: (workspaceId: string) =>
    invoke<WorkspaceState>("delete_workspace", { workspaceId }),
  pickLocalDataSourceFile: () => invoke<string | null>("pick_local_data_source_file"),
  pickCertificateFile: () => invoke<string | null>("pick_certificate_file"),
  addLocalDataSource: (
    path: string,
    updateMode: DataSourceUpdateMode = "STATIC",
    requestedEncoding: TextEncoding = "AUTO",
  ) => invoke<WorkspaceState>("add_local_data_source", { path, updateMode, requestedEncoding }),
  addRemoteDataSource: (uri: string, displayName = "", updateMode: DataSourceUpdateMode = "STATIC") =>
    invoke<WorkspaceState>("add_remote_data_source", { uri, displayName, updateMode }),
  configuredOdbcDataSources: () =>
    invoke<ConfiguredOdbcDataSource[]>("configured_odbc_data_sources"),
  /** `provider`: 사용자가 고른 DBMS. ODBC 드라이버가 알려 준 DBMS와 다르면 desktop이 연결을 거부한다. */
  addOdbcDataSource: (dsn: string, provider?: DirectDatabaseProvider) =>
    invoke<WorkspaceState>("add_odbc_data_source", { dsn, provider: provider ?? null }),
  /** MongoDB 연결 확인(서버 버전, 이 계정의 쓰기 권한, 컬렉션 수). */
  testNosqlConnection: (request: NosqlConnectionRequest) =>
    invoke<NosqlTestResult>("test_nosql_connection", { request }),
  /** MongoDB 컬렉션 목록(이름, 종류, 문서 수 추정). 문서는 읽지 않는다. */
  discoverNosqlCollections: (request: NosqlConnectionRequest) =>
    invoke<NosqlDiscovery>("discover_nosql_collections", { request }),
  /** 고른 컬렉션의 구조를 표본으로 읽고 NoSQL 프로젝트에 더한다. */
  addNosqlSources: (request: NosqlConnectionRequest, collections: string[]) =>
    invoke<WorkspaceState>("add_nosql_sources", { request, collections }),
  testDirectDatabaseConnection: (request: DirectDatabaseConnectionRequest) =>
    invoke<DirectDatabaseTestResult>("test_direct_database_connection", { request }),
  /** 연결해 읽을 수 있는 테이블 목록만 가져온다(아무것도 저장하지 않는다). */
  discoverDirectDatabaseSources: (request: DirectDatabaseConnectionRequest) =>
    invoke<DirectDatabaseDiscovery>("discover_direct_database_sources", { request }),
  /** `tables`가 있으면 그 테이블만 더한다. 이미 있는 테이블은 다시 더하지 않는다. */
  addDirectDatabaseSources: (request: DirectDatabaseConnectionRequest, tables?: DatabaseTableName[]) =>
    invoke<WorkspaceState>("add_direct_database_sources", { request, tables: tables ?? null }),
  pickCloudKeyFile: () => invoke<string | null>("pick_cloud_key_file"),
  /** 이 PC에 gcloud 로그인 파일이 있는지(네트워크 없음). */
  detectLocalCloudLogin: () => invoke<LocalCloudLogin>("detect_local_cloud_login"),
  /** 로그인을 확인하고 BigQuery를 쓸 수 있는 프로젝트 목록을 가져온다(아무것도 저장하지 않는다). */
  checkCloudAccount: (signIn: CloudSignIn) => invoke<CloudAccount>("check_cloud_account", { signIn }),
  /** 고른 프로젝트의 BigQuery 테이블 목록(아무것도 저장하지 않는다). */
  discoverCloudSources: (request: CloudConnectionRequest) =>
    invoke<CloudDiscovery>("discover_cloud_sources", { request }),
  /** Cloud 프로젝트에 고른 테이블을 더한다. `tables`가 없으면 발견한 테이블 모두. */
  addCloudSources: (request: CloudConnectionRequest, tables?: DatabaseTableName[]) =>
    invoke<WorkspaceState>("add_cloud_sources", { request, tables: tables ?? null }),
  /** 클라우드 계정을 저장한다(설정 > 클라우드 계정). desktop이 먼저 그 로그인으로 확인하고, 같은 계정이 있으면 그것을 쓴다. */
  saveCloudAccount: (signIn: CloudSignIn) => invoke<WorkspaceState>("save_cloud_account", { signIn }),
  /** 저장된 계정의 키를 같은 서비스 계정의 새 키 파일로 바꾼다(경로만 넘긴다). */
  replaceCloudAccountKey: (accountId: string, keyFile: string) =>
    invoke<WorkspaceState>("replace_cloud_account_key", { accountId, keyFile }),
  /** 쓰는 프로젝트가 없는 저장된 계정을 지운다(키도 함께). */
  removeCloudAccount: (accountId: string) => invoke<WorkspaceState>("remove_cloud_account", { accountId }),
  selectDataSource: (sourceId: string) =>
    invoke<WorkspaceState>("select_data_source", { sourceId }),
  metadataCacheStatus: (sourceId: string) =>
    invoke<MetadataCacheStatus>("metadata_cache_status", { sourceId }),
  refreshSourceMetadata: (sourceId: string) =>
    invoke<WorkspaceState>("refresh_source_metadata", { sourceId }),
  dataPreview: (sourceId: string, page = 0) => invoke<DataPreview>("data_preview", { sourceId, page }),
  searchEventLog: (sourceId: string, eventQuery: EventQuery) =>
    invoke<EventQueryResult>("search_event_log", { sourceId, eventQuery }),
  updateColumnMetadata: (sourceId: string, columnMetadata: ColumnMetadataInput) =>
    invoke<WorkspaceState>("update_column_metadata", { sourceId, columnMetadata }),
  /** 문서 컬렉션 필드가 가리키는 다른 컬렉션의 필드를 저장하거나(null이면) 지운다. 그 필드의 다른 메타데이터는 그대로다. */
  setColumnReference: (sourceId: string, fieldName: string, reference: ColumnReference | null) =>
    invoke<WorkspaceState>("set_column_reference", { sourceId, fieldName, reference }),
  /** 프로젝트의 데이터베이스를 다시 읽고(카탈로그만) 구조가 바뀐 소스를 표시한다. */
  checkSourceChanges: () => invoke<WorkspaceState>("check_source_changes"),
  /** 소스 메모를 저장한다. GPT 연결이 있으면 AIDA가 한 번 이해한다(지표, 조건). */
  updateSourceNote: (sourceId: string, note: string) => invoke<WorkspaceState>("update_source_note", { sourceId, note }),
  updateTextImportSettings: (sourceId: string, requestedEncoding: TextEncoding) =>
    invoke<WorkspaceState>("update_text_import_settings", { sourceId, requestedEncoding }),
  saveSchemaProfile: (sourceId: string, name: string) =>
    invoke<WorkspaceState>("save_schema_profile", { sourceId, name }),
  applySchemaProfile: (sourceId: string, schemaProfileId: string) =>
    invoke<WorkspaceState>("apply_schema_profile", { sourceId, schemaProfileId }),
  schemaProfileCompatibility: (sourceId: string, schemaProfileId: string) =>
    invoke<SchemaProfileCompatibility>("schema_profile_compatibility", { sourceId, schemaProfileId }),
  updateGlobalMetadataSettings: (applyMode: GlobalMetadataApplyMode, bindingMode: GlobalMetadataBindingMode) =>
    invoke<WorkspaceState>("update_global_metadata_settings", { applyMode, bindingMode }),
  globalMetadataProfileCompatibility: (sourceId: string, globalMetadataProfileId: string) =>
    invoke<GlobalMetadataProfileCompatibility>("global_metadata_profile_compatibility", { sourceId, globalMetadataProfileId }),
  applyGlobalMetadataProfile: (sourceId: string, globalMetadataProfileId: string) =>
    invoke<WorkspaceState>("apply_global_metadata_profile", { sourceId, globalMetadataProfileId }),
  saveGlobalMetadataProfile: (sourceId: string, name: string, globalMetadataProfileId?: string) =>
    invoke<WorkspaceState>("save_global_metadata_profile", { sourceId, name, globalMetadataProfileId }),
  saveLogParserProfile: (sourceId: string, name: string, fieldBindings: EventFieldBinding[]) =>
    invoke<WorkspaceState>("save_log_parser_profile", { sourceId, name, fieldBindings }),
  applyLogParserProfile: (sourceId: string, logParserProfileId: string, fieldBindings: EventFieldBinding[]) =>
    invoke<WorkspaceState>("apply_log_parser_profile", { sourceId, logParserProfileId, fieldBindings }),
  removeDataSource: (sourceId: string) =>
    invoke<WorkspaceState>("remove_data_source", { sourceId }),
  createTab: (title?: string) => invoke<WorkspaceState>("create_tab", { title }),
  selectTab: (tabId: string) => invoke<WorkspaceState>("select_tab", { tabId }),
  closeTab: (tabId: string) => invoke<WorkspaceState>("close_tab", { tabId }),
  renameTab: (tabId: string, title: string) =>
    invoke<WorkspaceState>("rename_tab", { tabId, title }),
  reorderTabs: (tabId: string, beforeTabId?: string) =>
    invoke<WorkspaceState>("reorder_tabs", { tabId, beforeTabId }),
  updatePreferences: (theme: AppTheme, locale: AppLocale) =>
    invoke<WorkspaceState>("update_preferences", { theme, locale }),
  /** AIDA 전체 차트 모양 설정(차트 종류 팝업): {차트 종류: 모양 옵션}. 모든 프로젝트의 차트에 기본값으로 쓰인다. */
  chartStyleSettings: () => invoke<ChartStyleSettings>("chart_style_settings"),
  /** 한 차트 종류의 AIDA 전체 설정을 통째로 바꾼다(빈 옵션이면 기본 모양으로). 바뀐 뒤의 전체 설정을 돌려준다. */
  saveChartStyleSettings: (chartKind: string, options: ChartStyleOptions) =>
    invoke<ChartStyleSettings>("save_chart_style_settings", { chartKind, options }),
  /** 결과 하나의 차트 모양만 바꾼다(그 차트에만 반영, 배치 옵션은 그대로). */
  updateAnalysisRunChartLooks: (runId: string, looks: ChartStyleOptions) =>
    invoke<WorkspaceState>("update_analysis_run_chart_looks", { runId, looks }),
  /** OpenAI API key를 Windows Credential Manager에 저장하거나 교체한다. 키는 다시 돌아오지 않는다. */
  // provider를 빼면 지금 쓰는 provider(없으면 OpenAI). tests/fixtures/contracts/llm-connection.json.
  saveLlmApiKey: (apiKey: string, provider?: LlmProvider) => invoke<WorkspaceState>("save_llm_api_key", { apiKey, provider }),
  deleteLlmApiKey: (provider?: LlmProvider) => invoke<WorkspaceState>("delete_llm_api_key", { provider }),
  selectLlmModel: (model: string, provider?: LlmProvider) => invoke<WorkspaceState>("select_llm_model", { model, provider }),
  /** 분석에 쓸 provider를 바꾼다(키가 등록된 provider만). */
  selectLlmProvider: (provider: LlmProvider) => invoke<WorkspaceState>("select_llm_provider", { provider }),
  selectLlmAuthMethod: (authMethod: LlmAuthMethod) => invoke<WorkspaceState>("select_llm_auth_method", { authMethod }),
  /** "해석 모드" 켜기/끄기: 켜져 있을 때만 why 질문을 분해하고 해석한다. 모델은 바꾸지 않는다. */
  /** 등록된 키로 OpenAI에 모델 목록 호출 한 번. 모델 목록을 새로 고친다. */
  verifyLlmConnection: (provider?: LlmProvider) => invoke<WorkspaceState>("verify_llm_connection", { provider }),
  // ChatGPT 구독 로그인(tests/fixtures/contracts/chatgpt-plan.json). 시작하면 기본 브라우저로 OpenAI 로그인 화면을 열고,
  // finish는 그 로그인이 끝날 때까지(최대 10분) 기다린 뒤 로그인 상태와 플랜 모델 목록을 담은 상태를 돌려준다. token은 화면에 오지 않는다.
  beginChatgptSignIn: () => invoke<ChatgptSignInStart>("begin_chatgpt_sign_in"),
  finishChatgptSignIn: () => invoke<WorkspaceState>("finish_chatgpt_sign_in"),
  /** 진행 중인 로그인을 멈춘다(기다리던 finish는 취소 오류로 끝난다). */
  cancelChatgptSignIn: () => invoke<void>("cancel_chatgpt_sign_in"),
  /** OpenAI에 로그인 해제를 요청하고 이 PC의 로그인을 지운다. 연결 방법은 바꾸지 않는다. */
  signOutChatgpt: () => invoke<WorkspaceState>("sign_out_chatgpt"),
  /** 로그인한 플랜이 내놓는 모델 목록을 다시 확인한다. */
  verifyChatgptConnection: () => invoke<WorkspaceState>("verify_chatgpt_connection"),
  selectChatgptModel: (model: string) => invoke<WorkspaceState>("select_chatgpt_model", { model }),
  /** ChatGPT 사용량 화면을 기본 브라우저로 연다. */
  openChatgptUsage: () => invoke<void>("open_chatgpt_usage"),
  updateSidebarSections: (sections: SidebarSections) =>
    invoke<WorkspaceState>("update_sidebar_sections", sections),
  /** 기준 시간대를 바꾼다. ""은 PC 시간대를 따른다. */
  updateUserTimeZone: (timeZone: string) =>
    invoke<WorkspaceState>("update_user_time_zone", { timeZone }),
  /** 연결된 모델이 새 데이터의 설명 초안을 쓰게 할지. 꺼도 있는 설명은 그대로다. */
  updateMetadataAiDraft: (enabled: boolean) =>
    invoke<WorkspaceState>("update_metadata_ai_draft", { enabled }),
  updateResultDisplay: (display: ResultDisplayPreferences) =>
    invoke<WorkspaceState>("update_result_display", display),
  /** 실행 중인 분석의 단계. handler는 모든 event를 받고 자기 operationId와 맞춘다. */
  onAnalysisProgress: (handler: (event: AnalysisProgressEvent) => void): Promise<UnlistenFn> =>
    listen<AnalysisProgressEvent>("analysis-progress", (event) => handler(event.payload)),
  /** 한 메시지의 여러 질문의 질문마다 진행(대기·실행·저장·실패·취소). */
  onAnalysisGroup: (handler: (event: AnalysisGroupEvent) => void): Promise<UnlistenFn> =>
    listen<AnalysisGroupEvent>("analysis-group", (event) => handler(event.payload)),
  /** 선택한 프로젝트의 백그라운드 AI 메타데이터 초안 진행. */
  onMetadataDraftProgress: (handler: (event: MetadataDraftProgress) => void): Promise<UnlistenFn> =>
    listen<MetadataDraftProgress>("metadata-draft-progress", (event) => handler(event.payload)),
  updateTabState: (
    tabId: string,
    commandText: string,
    activeView: AnalysisView,
    lastCommand?: string,
  ) =>
    invoke<WorkspaceState>("update_tab_state", {
      tabId,
      commandText,
      activeView,
      lastCommand,
    }),
  renameProjectDashboard: (dashboardId: string, name: string) =>
    invoke<WorkspaceState>("rename_project_dashboard", { dashboardId, name }),
  deleteProjectDashboard: (dashboardId: string) => invoke<WorkspaceState>("delete_project_dashboard", { dashboardId }),
  /** 이 답을 맞는 답으로 저장하거나 저장을 거둔다. 저장한 답은 같은 질문에 다시 쓰고, 비슷한 질문의 예시와 차트 목록에서 먼저 온다. */
  setAnalysisRunConfirmed: (runId: string, confirmed: boolean) =>
    invoke<WorkspaceState>("set_analysis_run_confirmed", { runId, confirmed }),
  /** 만들기 창과 "지표 추가" 목록: 선택한 프로젝트의 모든 채팅에서 대시보드에 넣을 수 있는 결과(저장한 답 먼저, 최근 것부터). */
  projectCharts: () => invoke<ProjectChart[]>("project_charts"),
  /** 고른 결과들을 기존 대시보드나 새 대시보드에 고른 순서대로 한 번에 넣는다(모두 넣거나 하나도 넣지 않음). */
  addAnalysisRunsToDashboard: (runIds: string[], target: { dashboardId: string } | { newDashboardName: string }) =>
    invoke<WorkspaceState>("add_analysis_runs_to_dashboard", {
      runIds,
      dashboardId: "dashboardId" in target ? target.dashboardId : null,
      newDashboardName: "newDashboardName" in target ? target.newDashboardName : null,
    }),
  /** 지표 빌더 미리 보기: 고른 정의로 결과와 차트를 계산한다(모델 호출 없음, 저장하지 않음). */
  previewDashboardMetric: (definition: MetricDefinition, locale: AppLocale) =>
    invoke<MetricPreview>("preview_dashboard_metric", { definition, locale }),
  /** 카드로 넣을 때 실행할 질의의 예상 비용(실행하지 않아 요금 없음). 질의마다 요금이 붙지 않는 소스는 `estimate`가 null. */
  estimateDashboardMetric: (definition: MetricDefinition, locale: AppLocale) =>
    invoke<MetricEstimate>("estimate_dashboard_metric", { definition, locale }),
  /** 카드 편집기로 만든 카드를 기존 대시보드나 새 대시보드의 맨 뒤 카드로 넣는다(backend가 다시 계산해 저장).
   *  `looks`는 편집기에서 고른 차트 모양으로 카드와 한 번에 저장된다(모양을 받지 않는 차트면 무시). */
  addDashboardMetric: (definition: MetricDefinition, locale: AppLocale, target: { dashboardId: string } | { newDashboardName: string }, looks?: ChartStyleOptions) =>
    invoke<WorkspaceState>("add_dashboard_metric", {
      definition,
      locale,
      dashboardId: "dashboardId" in target ? target.dashboardId : null,
      newDashboardName: "newDashboardName" in target ? target.newDashboardName : null,
      looks: looks ?? null,
    }),
  /** "카드 편집": 카드 편집기로 만든 카드의 정의를 바꾸고 다시 계산한다(자리·크기·이름·차트 모양 유지). */
  updateDashboardTileMetric: (tileId: string, definition: MetricDefinition, locale: AppLocale, looks?: ChartStyleOptions) =>
    invoke<WorkspaceState>("update_dashboard_tile_metric", { tileId, definition, locale, looks: looks ?? null }),
  removeDashboardTile: (tileId: string) => invoke<WorkspaceState>("remove_dashboard_tile", { tileId }),
  /** 카드 정리: 카드 순서와 칸 크기(가로 칸·세로 줄)를 한 번에 저장한다(카드를 빠짐없이 한 번씩, 순서대로). */
  arrangeDashboardTiles: (dashboardId: string, tiles: DashboardTileArrangeInput[]) =>
    invoke<WorkspaceState>("arrange_dashboard_tiles", { dashboardId, tiles }),
  /** 카드 하나의 차트 모양만 바꾼다(카드 메뉴의 "차트 설정"). 카드를 만든 결과와 다른 카드는 그대로다. */
  updateDashboardTileChartLooks: (tileId: string, looks: ChartStyleOptions) =>
    invoke<WorkspaceState>("update_dashboard_tile_chart_looks", { tileId, looks }),
  /** 카드 이름을 바꾼다(빈 이름이면 차트 제목으로 돌아간다). */
  renameDashboardTile: (tileId: string, title: string) => invoke<WorkspaceState>("rename_dashboard_tile", { tileId, title }),
  /** 모든 카드의 저장된 계획을 다시 계산하고 기록을 남긴다(LLM 호출 없음). `trigger`는 기록에 남는 계기. */
  refreshProjectDashboard: (dashboardId: string, trigger: DashboardSnapshotTrigger) =>
    invoke<WorkspaceState>("refresh_project_dashboard", { dashboardId, trigger }),
  /** 대시보드의 새로 고침 기록 목록(최근 것부터). */
  projectDashboardSnapshots: (dashboardId: string) => invoke<DashboardSnapshotSummary[]>("project_dashboard_snapshots", { dashboardId }),
  /** 지난 새로 고침 하나(그때 카드들 그대로). */
  projectDashboardSnapshot: (snapshotId: string) => invoke<DashboardSnapshot>("project_dashboard_snapshot", { snapshotId }),
  /** 채팅의 차트 폴더에 PNG를 저장하거나 위치를 묻는다. 대화상자를 취소하면 null. */
  /** `runId`를 만든 채팅의 차트 폴더나, 저장 대화상자에서 고른 경로에 저장한다. */
  saveChartImage: (runId: string, png: Uint8Array, title: string, chooseLocation: boolean) =>
    invoke<SavedChartImage | null>("save_chart_image", { runId, png: Array.from(png), title, chooseLocation }),
  openChartImageFolder: (runId: string) => invoke<void>("open_chart_image_folder", { runId }),
  /**
   * 질문 하나. `clarification`(측정값에 대한 AIDA 질문에 사용자가 한 답)이 있으면 같은
   * 질문을 그 답으로 계획한다.
   */
  /** 질문 하나를 다시 계산할 때는 그 묶음 정보(`requestGroup`)를 함께 보낸다: 다시 나누지 않고 같은 묶음으로 저장한다.
   *  답 아래 "정정"으로 보내는 말은 고치는 답의 실행 id(`correctionOf`)를 함께 보낸다: 정정으로 읽고 그 답에 이어 계산한다. */
  runAnalysis: (
    tabId: string,
    requestText: string,
    operationId: string,
    clarification?: AnalysisClarificationAnswer,
    requestGroup?: AnalysisRequestGroup,
    correctionOf?: string,
  ) =>
    invoke<WorkspaceState>("run_analysis", {
      tabId,
      requestText,
      operationId,
      clarification: clarification ?? null,
      requestGroup: requestGroup ?? null,
      correctionOf: correctionOf ?? null,
    }),
  analysisResultPage: (runId: string, page: number) =>
    invoke<AnalysisResultRecord>("analysis_result_page", { runId, page }),
  cancelAnalysis: (operationId: string) => invoke<void>("cancel_analysis", { operationId }),
  sidecarHealth: () => invoke<SidecarHealth>("sidecar_health"),
};
