import type { AnalysisRun, AnalysisTab, ProjectDashboard } from "./analysis";
import type {
  DataSource, GlobalMetadataProfile, GlobalMetadataSettings, LogParserProfile, ObservedColumn, SchemaProfile, SourceNote,
} from "./data-source";

export type WorkspaceAccessModel = "FILES" | "FOLDER" | "CLOUD" | "DATABASE" | "NOSQL";

export type Workspace = {
  id: string;
  name: string;
  accessModel: WorkspaceAccessModel;
  createdAt: string;
};

export type AppTheme = "dark" | "light";
export type AppLocale = "en" | "ko";

export type SidebarSections = {
  workspaces: boolean;
  chatSessions: boolean;
  dataSources: boolean;
  schemaExplorer: boolean;
};

export type AppPreferences = {
  theme: AppTheme;
  locale: AppLocale;
  /** 기준 시간대(tests/fixtures/contracts/user-time-zone.json): ""이면 PC 시간대, 아니면 "+09:00" 같은 UTC offset. */
  userTimeZone?: string;
  sidebarSections: SidebarSections;
  llmConnection: LlmConnectionState;
  /** 분석 결과를 보여 주는 방식(tests/fixtures/contracts/result-display-preferences.json). */
  resultDisplay?: ResultDisplayPreferences;
  /** 연결된 모델이 새 데이터의 설명 초안을 쓰는가(tests/fixtures/contracts/metadata-ai-draft-setting.json). 없으면 켜짐. */
  metadataAiDraft?: boolean;
};

/** "상세 집계 표 함께 보기" and "상세 정보 표시". */
export type ResultDisplayPreferences = {
  showResultTable: boolean;
  showDeveloperDetails: boolean;
};

/** AIDA가 모델 provider에 로그인하는 방식: provider의 API key, 또는 ChatGPT 구독 계정 로그인(OpenAI만). 서로 자동으로 바뀌지 않는다. */
export type LlmAuthMethod = "API_KEY" | "CHATGPT_PLAN";

/**
 * ChatGPT 구독 로그인의 설정 view(tests/fixtures/contracts/chatgpt-plan.json `connectionState.chatgptPlan`).
 * token은 담지 않는다. email은 로그인한 계정의 표시용이다.
 */
export type ChatgptPlanState = {
  signedIn: boolean;
  email: string | null;
  signedInAt: string | null;
  model: string | null;
  /** 마지막 확인에서 플랜이 내놓은 모델(AIDA가 검증한 것 표시). 확인 전에는 비어 있다. */
  models: LlmModelOption[];
  modelsCheckedAt: string | null;
};

/** ChatGPT 로그인 시작의 답: 브라우저에 연 로그인 주소. 브라우저가 열리지 않았으면 화면이 주소를 복사하게 한다. */
export type ChatgptSignInStart = {
  authorizeUrl: string;
  browserOpened: boolean;
};

export type LlmModelOption = {
  id: string;
  /** AIDA 기본 목록에 있음. 실제 키로 확인하기 전까지 잠정적이므로 "검증됨"으로 보이지 않는다. */
  verified: boolean;
};

/** GPT 연결의 설정 view. 키는 담지 않고 마지막 네 글자만 담는다. */
/** API key를 받는 provider(2026-12-01: GPT, Claude). tests/fixtures/contracts/llm-connection.json. */
export type LlmProvider = "OPENAI" | "ANTHROPIC";

/** provider 하나의 키·모델 상태. 비밀은 없다(마지막 네 글자만). */
export type LlmProviderConnection = {
  provider: LlmProvider;
  apiKeyRegistered: boolean;
  apiKeyHint: string | null;
  model: string | null;
  models: LlmModelOption[];
  modelsCheckedAt: string | null;
};

/** 위쪽 필드(provider~modelsCheckedAt)는 지금 쓰는 provider(없으면 OpenAI)의 값이다. activeProvider·providers는 선택 필드. */
export type LlmConnectionState = {
  provider: LlmProvider;
  authMethod: LlmAuthMethod;
  authMethods: { method: LlmAuthMethod; available: boolean }[];
  apiKeyRegistered: boolean;
  apiKeyHint: string | null;
  model: string | null;
  /** 확인 전에는 AIDA 기본 모델, 확인 뒤에는 키의 텍스트 모델(비어 있을 수 있음). */
  models: LlmModelOption[];
  /** 키의 모델 목록을 마지막으로 가져온 때(UTC ISO). 확인 전에는 null. */
  modelsCheckedAt: string | null;
  /** 분석에 쓰는 provider. 키가 없거나 쓰던 키를 지웠으면 null(그때는 질문을 보내지 않는다). 예전 상태에는 없다. */
  activeProvider?: LlmProvider | null;
  /** provider마다의 키·모델 상태(OpenAI, Anthropic 순). 예전 상태에는 없다. */
  providers?: LlmProviderConnection[];
  /** ChatGPT 구독 로그인 상태. 예전 상태에는 없다. */
  chatgptPlan?: ChatgptPlanState | null;
};

/** 연결할 수 있는 클라우드(tests/fixtures/contracts/cloud-connection.json). 지금은 Google Cloud(BigQuery)만 있다. */
export type CloudProvider = "GOOGLE_CLOUD";

/** 서비스 계정 키 파일, 또는 이 PC의 gcloud 로그인. 서로 자동으로 바꾸지 않는다. */
export type CloudCredentialKind = "SERVICE_ACCOUNT_KEY" | "LOCAL_GCLOUD_LOGIN";

/**
 * 저장된 클라우드 계정(tests/fixtures/contracts/cloud-accounts.json). 한 번 로그인한 계정을 여러 프로젝트가 함께 쓴다.
 * 비밀은 없다: 키는 Windows 자격 증명 관리자에 있고 화면으로 오지 않는다.
 */
export type SavedCloudAccount = {
  id: string;
  provider: CloudProvider;
  credentialKind: CloudCredentialKind;
  /** 서비스 계정의 client_email. 이 PC의 gcloud 로그인은 null. */
  account: string | null;
  createdAt: string;
  /** 이 계정을 쓰는 프로젝트(이름 순). 있으면 계정을 지울 수 없다. */
  projects: Array<{ workspaceId: string; name: string }>;
};

/** 저장된 내용이 손상돼 읽지 못한 항목(tests/fixtures/contracts/unreadable-records.json). 저장된 채로 두고 이름만 알린다. */
export type UnreadableRecord = {
  kind: "ANSWER" | "DATA_SOURCE" | "DASHBOARD_CARD" | "SAVED_PROFILE";
  id: string;
  /** 읽을 수 있던 이름(답이면 질문). 없으면 "". */
  name: string;
  /** 답이면 채팅, 카드면 대시보드의 id. */
  ownerId?: string;
  createdAt?: string;
};

/** 자동으로 보관한 저장 파일의 사본. */
export type SavedCopy = {
  id: string;
  takenAt: string;
  trigger: "DAILY" | "BEFORE_UPDATE";
  projectCount: number;
  chatCount: number;
  dashboardCount: number;
};

/** 앱을 켤 때 저장 파일을 열었는지(tests/fixtures/contracts/startup-state.json). RECOVERY면 사본을 고르기 전까지 프로젝트가 없다. */
export type StartupState = {
  status: "READY" | "RECOVERY";
  reason?: "DAMAGED" | "MISSING" | "UNAVAILABLE" | "UPDATE_FAILED" | "FOLDER_UNAVAILABLE";
  copies: SavedCopy[];
};

export type WorkspaceState = {
  workspaces: Workspace[];
  selectedWorkspaceId: string | null;
  selectedTabId: string | null;
  tabs: AnalysisTab[];
  analysisRuns: AnalysisRun[];
  /** 선택한 프로젝트의 대시보드. */
  projectDashboards?: ProjectDashboard[];
  dataSources: DataSource[];
  schemaProfiles: SchemaProfile[];
  logParserProfiles: LogParserProfile[];
  globalMetadataProfiles?: GlobalMetadataProfile[];
  globalMetadataSettings?: GlobalMetadataSettings;
  selectedDataSourceId: string | null;
  preferences: AppPreferences;
  /** 선택한 프로젝트 소스에 대한 메모. 메모가 생기기 전에 저장한 상태에는 없다. */
  sourceNotes?: SourceNote[];
  /** 선택한 프로젝트의 마지막 수동 구조 검사. 검사 전에는 없다. */
  schemaCheck?: SchemaCheck;
  /** 연결 시 관찰한 저장값, `{sourceId: {field: [value]}}`. 관찰한 것이 없으면 없다. */
  observedValues?: Record<string, Record<string, string[]>>;
  /** 연결 시 관찰한, 소스와 필드별로 컬럼이 읽히는 방식. */
  observedColumns?: Record<string, Record<string, ObservedColumn>>;
  /** 선택한 프로젝트에서 읽지 못한 항목. 없으면 필드도 없다. */
  unreadableRecords?: UnreadableRecord[];
  /** 저장된 클라우드 계정(모든 프로젝트 공통). 계정 저장 전에 만든 상태에는 없다. */
  cloudAccounts?: SavedCloudAccount[];
};

/** 등록된 테이블이나 파일에서 바뀐 것: MISSING(사라짐) 또는 CHANGED(tests/fixtures/contracts/schema-check.json). */
export type SourceSchemaChange = {
  kind: "CHANGED" | "MISSING";
  addedColumns: string[];
  removedColumns: string[];
  retypedColumns: string[];
  keysChanged: boolean;
  /** 필드는 파일 문서의 표본에서 온다: 사실이 아니라 변화의 신호다. */
  sampled?: boolean;
};

/** "변경 확인"의 결과: id별 바뀐 소스, 검사한 데이터베이스에 새로 생긴 테이블, 읽을 수 없는 연결. */
/** 선택한 프로젝트의 백그라운드 AI 초안: `total`개 소스 중 `done`개. done === total이면 끝났다. */
export type MetadataDraftProgress = { done: number; total: number };

export type SchemaCheck = {
  checkedAt: string;
  sources: Record<string, SourceSchemaChange>;
  newTables: string[];
  unreachable: number;
};
