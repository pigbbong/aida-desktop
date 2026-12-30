export type DataSourceField = {
  name: string;
  dataType: string;
};

export type DataSourceSchema = {
  structureKind: string;
  fields: DataSourceField[];
  /** 문서형 컬렉션(MongoDB)의 표본 구조. 다른 소스에는 없다. */
  documentStructure?: DocumentStructure;
};

/** 표본에서 본 경로 하나의 타입과 그 비율(0~1). */
export type DocumentFieldType = { type: string; share: number };

/**
 * 문서형 컬렉션 경로 하나(tests/fixtures/contracts/nosql-discovery.json). `presence`는 그 경로가 있는 문서의 비율,
 * `array`면 배열이고 `lengths`는 원소 수, `withinArray`는 그 경로를 담은 배열 경로다. 타입이 둘 이상이면 섞인 값이다.
 */
export type DocumentField = {
  path: string;
  types: DocumentFieldType[];
  presence: number;
  array: boolean;
  lengths?: { min: number; max: number; average: number };
  withinArray?: string;
};

export type DocumentStructure = {
  sampleSize: number;
  fields: DocumentField[];
  truncated: boolean;
};

export type ForeignKeyMetadata = {
  columns: string[];
  referencedTable: string;
  referencedColumns: string[];
};

export type IndexMetadata = {
  name: string;
  definition: string;
};

export type RelationalMetadata = {
  catalog: string;
  schema: string;
  table: string;
  primaryKey: string[];
  foreignKeys: ForeignKeyMetadata[];
  indexes: IndexMetadata[];
};

export type ColumnValueMeaning = {
  value: string;
  meaning: string;
};

export type SemanticType =
  | "IDENTIFIER"
  | "CATEGORY"
  | "STATUS_CODE"
  | "MONETARY_VALUE"
  | "QUANTITY"
  | "PERCENTAGE"
  | "DURATION"
  | "EVENT_TIME"
  | "DATE"
  | "ENTITY_NAME"
  | "EMAIL"
  | "PHONE_NUMBER"
  | "IP_ADDRESS"
  | "URL"
  | "FREE_TEXT"
  | "CUSTOM";

/** USER: 사람이 씀. AI_DRAFT: 아무도 설명하지 않은 컬럼에 GPT가 쓴 초안(내용을 고쳐 저장하면 USER가 된다. 시간대·저장 형식만 고치면 그대로다). */
export type SemanticMetadataOrigin = "USER" | "AI_DRAFT";

/** 코드 대응 하나에 대한 사용자의 결정(계획 W7 C4). 확인하면 코드 컬럼의 값 의미가 되고, 거절하면 분석에 쓰지 않는다. */
export type CodeMapDecision = "CONFIRMED" | "REJECTED";

/**
 * 작은 코드표를 연결할 때 통째로 읽어 데이터로 찾은 대응(`from` 컬럼의 코드 → `to` 컬럼의 값)과 사용자의 결정(없으면 null).
 * 계약: `tests/fixtures/contracts/source-code-maps.json`(Rust `SourceCodeMap`).
 */
export type SourceCodeMap = {
  from: string;
  to: string;
  values: Record<string, string>;
  decision: CodeMapDecision | null;
};

export type ColumnMetadata = {
  fieldName: string;
  semanticType: SemanticType | null;
  unit: string;
  description: string;
  valueMeanings: ColumnValueMeaning[];
  bindingRole: string | null;
  origin: SemanticMetadataOrigin;
  structureFingerprint: string;
  isStale: boolean;
  /** 집계할 때 이 컬럼을 다루는 방법, 사용자의 말로. 규칙이 생기기 전에 저장한 메타데이터에는 없다. */
  rule?: string;
  /** 관찰보다 우선해 고른 값 읽는 방법. 없으면 자동. */
  storedAs?: StoredAsChoice;
  /** 시간 컬럼 값의 저장 방식: "UTC", "LOCAL" 또는 offset "+09:00". 없으면 말하지 않음(tests/fixtures/contracts/column-time-zone.json). */
  timeZone?: string;
  /** 사용자가 지정한 참조(문서 컬렉션): 이 필드의 값이 가리키는 다른 컬렉션의 필드. 없으면 지정하지 않음(tests/fixtures/contracts/column-reference.json). */
  reference?: ColumnReference;
};

/** 컬럼이 가리키는 같은 프로젝트의 다른 소스(문서 컬렉션)와 그 필드. AIDA가 추론하지 않고 사용자가 고른다. */
export type ColumnReference = { sourceId: string; field: string };

/** "" 자동, "AS_IS" 있는 그대로, 또는 형식(tests/fixtures/contracts/observed-columns.json). */
export type StoredAsChoice = "" | "AS_IS" | "YYYYMMDD" | "YYYY.MM.DD" | "YYYY/MM/DD" | "number with thousands commas";

/** 데이터를 연결할 때 AIDA가 컬럼에 대해 읽은 것. */
export type ObservedColumn = { type?: string; storedAs?: string };

export type ColumnMetadataInput = {
  fieldName: string;
  semanticType: SemanticType | null;
  unit: string;
  description: string;
  valueMeanings: ColumnValueMeaning[];
  rule: string;
  storedAs?: StoredAsChoice;
  timeZone?: string;
  /** 사용자가 AI 초안을 그대로 확인했다(메타데이터 화면의 "확인"): 내용이 같아도 사용자 것이 된다. 없으면 false. tests/fixtures/contracts/column-draft-accept.json. */
  acceptDraft?: boolean;
};

/** 소스의 자유 텍스트 메모와 AIDA가 그것에서 이해한 것(이해하기 전에는 null). */
export type SourceNote = {
  sourceId: string;
  note: string;
  definitions: SourceNoteDefinitions | null;
  updatedAt: string;
};

/** AI가 만든 초안인지, 사용자가 확인했는지. 예전에 저장된 정의에는 없다(초안으로 본다). */
export type NoteDefinitionStatus = "DRAFT" | "CONFIRMED";

/** 지표 계산의 부분 하나: 대상 행(이 지표만 세는 행), 집계, 컬럼, 한 건의 기준(중복 없이 셀 컬럼 조합). */
export type NoteMetricPart = {
  name: string;
  rows: string | null;
  function: "COUNT" | "SUM" | "AVG" | "MIN" | "MAX";
  column: string | null;
  unit: string[];
};

/**
 * 메모에서 이해한 지표. 실행하는 식(expression)은 sidecar가 parts와 formula에서 만든다
 * (tests/fixtures/contracts/note-definitions.json). 예전에 저장된 지표는 expression만 있다.
 */
export type NoteMetric = {
  name: string;
  aliases: string[];
  expression: string;
  description: string;
  parts?: NoteMetricPart[];
  /** 부분 이름을 + - * / 로 잇는 식. 나눗셈은 비율로 계산한다. */
  formula?: string;
  /** 지표의 기간을 자르는 컬럼. */
  timeColumn?: string | null;
  status?: NoteDefinitionStatus;
};

export type SourceNoteDefinitions = {
  metrics: NoteMetric[];
  conditions: { condition: string; description: string; status?: NoteDefinitionStatus }[];
  /** 이해한 내용의 짧은 문장. 메모 아래에 보인다. */
  summary: string[];
  dropped?: number;
  /** 구조로 적을 수 없어 쓰지 않는 지표와 그 이유(비슷한 식으로 바꾸지 않는다). */
  unsupported?: { name: string; reason: string }[];
  /** 사용자가 확인했던 정의가 메모를 다시 이해하면서 바뀌었거나 사라진 것. */
  changes?: { kind: "METRIC" | "CONDITION"; name: string; change: "CHANGED" | "REMOVED" }[];
  noteHash?: string;
};

/** 확인 상태를 바꿀 수 있는 정의의 종류. 지표는 이름, 조건은 그 식으로 찾는다. */
export type NoteDefinitionKind = "METRIC" | "CONDITION";

export type EventFieldBinding = {
  role: "timestamp" | "severity" | "service" | "message" | "endpoint" | "status" | "latency" | "trace_id";
  fieldName: string;
};

export type EventQuery = {
  searchText: string;
  timestampField?: string;
  startTime?: string;
  endTime?: string;
  limit?: number;
};

export type EventQueryResult = {
  sourceId: string;
  columns: DataSourceField[];
  rows: string[][];
  scannedRows: number;
  matchedRows: number;
  truncated: boolean;
  note: string;
};

export type DataSourceKind = "LOCAL_FILE" | "REMOTE_OBJECT" | "DATABASE_CONNECTION";
export type DataSourceUpdateMode = "AUTO" | "STATIC" | "EVENT_STREAM";
export type TextEncoding = "AUTO" | "UTF_8" | "CP949" | "EUC_KR" | "UTF_16_LE" | "UTF_16_BE";

export type TextImportSettings = {
  requestedEncoding: TextEncoding;
  resolvedEncoding: Exclude<TextEncoding, "AUTO">;
};

export type DataSourceProvider =
  | "LOCAL_FILESYSTEM"
  | "S3"
  | "GCS"
  | "AZURE_BLOB"
  | "BIGQUERY"
  | "MONGODB"
  | "POSTGRES"
  | "POSTGRESQL"
  | "SQLSERVER"
  | "MYSQL"
  | "MARIADB"
  | "SQLITE"
  | "ODBC"
  | "GENERIC_REMOTE";

export type SourceReference =
  | {
      kind: "LOCAL_FILE";
      path: string;
      folderScopeId?: string | null;
      folderRootName?: string | null;
      folderRelativePath?: string | null;
    }
  | { kind: "REMOTE_OBJECT"; uri: string; credentialReferenceId: string | null }
  | {
      kind: "DATABASE_CONNECTION";
      connectionReferenceId: string;
      resource: string | null;
      folderScopeId?: string | null;
      folderRootName?: string | null;
      folderRelativePath?: string | null;
    };

export type DetectionEvidence = {
  method: string;
  detail: string;
};

export type SourceStatistics = {
  fieldCount: number;
  relationshipCount: number;
  byteSize: number | null;
  rowEstimate: number | null;
};

export type SourceMetadataCache = {
  sourceFingerprint: string;
  sourceVersion: string;
  profiledAt: string;
  statistics: SourceStatistics;
};

export type MetadataCacheStatus = {
  sourceId: string;
  cache: SourceMetadataCache;
  currentSourceVersion: string | null;
  isStale: boolean;
  canRefresh: boolean;
  detail: string;
};

export type DataSource = {
  id: string;
  workspaceId: string;
  displayName: string;
  sourceKind: DataSourceKind;
  provider: DataSourceProvider;
  format: "CSV" | "TSV" | "JSON" | "JSONL" | "ACCESS_LOG" | "PARQUET" | "SQLITE" | "ODBC" | "POSTGRESQL" | "SQLSERVER" | "MYSQL" | "MARIADB" | "BIGQUERY" | "MONGODB" | "UNKNOWN";
  modality: "TABULAR" | "SEMI_STRUCTURED" | "EVENT_LOG" | "QUERYABLE_RELATIONAL" | "DOCUMENT" | "DOCUMENT_COLLECTION" | "OTHER";
  freshness: "STATIC" | "REMOTE" | "UNKNOWN";
  updateMode: DataSourceUpdateMode;
  textImport?: TextImportSettings;
  schema: DataSourceSchema;
  relationalMetadata: RelationalMetadata | null;
  semanticMetadata: string[];
  columnMetadata: ColumnMetadata[];
  schemaProfileId: string | null;
  globalMetadataProfileId?: string | null;
  globalMetadataBinding?: GlobalMetadataBindingMode | null;
  logParserProfileId: string | null;
  capabilities: string[];
  sourceReference: SourceReference;
  adapterType: string;
  detection: DetectionEvidence;
  metadataCache: SourceMetadataCache;
  createdAt: string;
};

export type GlobalMetadataBindingMode = "LINKED" | "COPIED";

export type GlobalMetadataApplyMode = "AUTO" | "MANUAL";

export type GlobalMetadataProfile = {
  id: string;
  name: string;
  schemaSignature: string;
  schema: DataSourceSchema;
  columnMetadata: ColumnMetadata[];
  createdAt: string;
  updatedAt: string;
};

export type GlobalMetadataSettings = {
  applyMode: GlobalMetadataApplyMode;
  bindingMode: GlobalMetadataBindingMode;
};

export type GlobalMetadataProfileCompatibility = {
  sourceId: string;
  globalMetadataProfileId: string;
  exactMatch: boolean;
  compatible: boolean;
};

export type SchemaProfile = {
  id: string;
  workspaceId: string;
  name: string;
  format: DataSource["format"];
  structureFingerprint: string;
  schema: DataSourceSchema;
  columnMetadata: ColumnMetadata[];
  createdAt: string;
  updatedAt: string;
};

export type SchemaProfileCompatibility = {
  sourceId: string;
  schemaProfileId: string;
  compatible: boolean;
};

export type LogParserProfile = {
  id: string;
  workspaceId: string;
  name: string;
  format: DataSource["format"];
  fieldBindings: EventFieldBinding[];
  createdAt: string;
  updatedAt: string;
};

export type DataPreview = {
  sourceId: string;
  presentation: "TABLE" | "RECORDS" | "EVENT_STREAM";
  page: number;
  pageSize: number;
  columns: DataSourceField[];
  rows: string[][];
  rowEstimate: number | null;
  truncated: boolean;
  note: string | null;
};
