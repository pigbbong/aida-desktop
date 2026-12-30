import type { ColumnMetadata, DataSource, EventFieldBinding, SemanticType, TextEncoding, WorkspaceAccessModel } from "../../types/domain";
import type { DatabaseTableName, DirectDatabaseProvider } from "../../lib/desktop";
import { columnMetadataTranslations, type Copy } from "./i18n";
import { OutsideError, WrittenError, type ShownError } from "../../lib/errorMessages";

export type DataSourceDialogMode = "files" | "database" | "cloud" | "nosql";

export const eventRoles: EventFieldBinding["role"][] = [
  "timestamp", "severity", "service", "message", "endpoint", "status", "latency", "trace_id",
];

export const semanticTypeOptions: SemanticType[] = [
  "IDENTIFIER", "CATEGORY", "STATUS_CODE", "MONETARY_VALUE", "QUANTITY", "PERCENTAGE",
  "DURATION", "EVENT_TIME", "DATE", "ENTITY_NAME", "EMAIL", "PHONE_NUMBER", "IP_ADDRESS",
  "URL", "FREE_TEXT", "CUSTOM",
];

/** 사용자가 요청할 수 있는 인코딩, 표시 순서대로(tests/fixtures/contracts/text-import-settings.json). */
export const textEncodings: TextEncoding[] = ["AUTO", "UTF_8", "CP949", "EUC_KR", "UTF_16_LE", "UTF_16_BE"];

type Labels = Record<string, string>;

const defaultEncodingLabels = columnMetadataTranslations.en.textEncodingLabels;

export function textEncodingLabel(encoding: TextEncoding, labels: Labels = defaultEncodingLabels): string {
  return labels[encoding] ?? encoding;
}

export function supportsTextImportSettings(source: DataSource): boolean {
  return source.sourceKind === "LOCAL_FILE" && (source.format === "CSV" || source.format === "TSV");
}

export function semanticTypeLabel(semanticType: SemanticType, labels: Labels): string {
  return labels[semanticType] ?? semanticType;
}

export function semanticMetadataSummary(metadata: ColumnMetadata, labels: Labels): string {
  return [metadata.semanticType && semanticTypeLabel(metadata.semanticType, labels), metadata.unit]
    .filter((value): value is string => Boolean(value))
    .join(" · ");
}

/**
 * 사용자용 컬럼 타입(ui-foundation §7/§9.1). 언어와 관계없이 소스가 보고한 타입 이름 그대로 보여 준다:
 * "숫자"로 묶으면 INTEGER와 BIGINT를 구분할 수 없다. 알 수 없거나 없는 타입은 숨긴다.
 */
export function fieldTypeLabel(dataType: string | null | undefined): string | null {
  const shown = dataType?.trim();
  const normalized = shown?.toUpperCase();
  if (!shown || normalized === "UNKNOWN" || normalized === "NULL") return null;
  return shown;
}

/** 닫힌 backend enum을 i18n 라벨로 대응시킨다. 알 수 없는 값은 원래 값으로 대체한다. */
export function enumLabel(labels: Labels, value: string | null | undefined): string | null {
  if (!value) return null;
  return labels[value] ?? value;
}

export function eventBindingsFromSource(source: DataSource): EventFieldBinding[] {
  return source.semanticMetadata.flatMap((entry) => {
    const value = entry.match(/^EVENT_FIELD_([A-Z_]+):(.+)$/);
    if (!value) return [];
    const role = value[1].toLowerCase() as EventFieldBinding["role"];
    return eventRoles.includes(role) ? [{ role, fieldName: value[2] }] : [];
  });
}

/** 실패한 데스크톱 호출의 원래 메시지. 보조 텍스트로만 보여 준다(ui-foundation §8). */
/** ODBC 연결 때 확인해 저장한 DBMS 이름(desktop `provider_dbms_name`) -> 데이터베이스 종류. */
const ODBC_DBMS_PROVIDERS: Record<string, DirectDatabaseProvider> = {
  PostgreSQL: "POSTGRESQL", "Microsoft SQL Server": "SQLSERVER", MySQL: "MYSQL", MariaDB: "MARIADB",
};

/**
 * 프로젝트가 이미 연결한 데이터베이스의 종류(프로젝트는 데이터베이스 하나를 분석한다). 직접 연결은 소스의 provider, ODBC는
 * 연결할 때 고르고 확인해 저장한 DBMS 이름으로 정한다. 종류를 고르기 전에 연결한 예전 ODBC 소스(드라이버 이름 그대로)는 모른다(null).
 */
export function projectDatabaseProvider(sources: DataSource[]): DirectDatabaseProvider | null {
  for (const source of sources) {
    if (source.sourceKind !== "DATABASE_CONNECTION") continue;
    if (source.provider in PROVIDER_LABEL_KEYS) return source.provider as DirectDatabaseProvider;
    if (source.provider === "ODBC") {
      const name = source.semanticMetadata.find((entry) => entry in ODBC_DBMS_PROVIDERS);
      if (name) return ODBC_DBMS_PROVIDERS[name];
    }
  }
  return null;
}

const PROVIDER_LABEL_KEYS: Record<DirectDatabaseProvider, true> = { POSTGRESQL: true, SQLSERVER: true, MYSQL: true, MARIADB: true };

/** 프로젝트에 직접 연결로 추가한 테이블 이름. 프로젝트는 데이터베이스 하나만 쓰므로 다시 연결한 같은 데이터베이스의 테이블이다. */
export function projectDirectTables(sources: DataSource[]): DatabaseTableName[] {
  return connectionTables(sources, (provider) => provider in PROVIDER_LABEL_KEYS);
}

/** Cloud 프로젝트에 추가한 BigQuery 테이블 이름(Cloud 프로젝트는 Google Cloud 프로젝트 하나만 쓴다). */
export function projectCloudTables(sources: DataSource[]): DatabaseTableName[] {
  return connectionTables(sources, (provider) => provider === "BIGQUERY");
}

/** NoSQL 프로젝트에 추가한 MongoDB 컬렉션 이름(프로젝트는 데이터베이스 하나만 쓴다). */
export function projectMongoCollections(sources: DataSource[]): string[] {
  return connectionTables(sources, (provider) => provider === "MONGODB").map((name) => name.table);
}

function connectionTables(sources: DataSource[], matches: (provider: string) => boolean): DatabaseTableName[] {
  return sources.flatMap((source) => source.sourceKind === "DATABASE_CONNECTION" && matches(source.provider) && source.relationalMetadata
    ? [{ catalog: source.relationalMetadata.catalog, schema: source.relationalMetadata.schema, table: source.relationalMetadata.table }]
    : []);
}

export function getErrorMessage(error: unknown): string {
  if (error instanceof Error) return error.message;
  if (typeof error === "string") return error;
  if (typeof error === "object" && error !== null && "message" in error && typeof error.message === "string") {
    return error.message;
  }
  try {
    const serialized = JSON.stringify(error);
    if (serialized && serialized !== "{}") return serialized;
  } catch {
    // 아래의 일반 데스크톱 bridge 오류로 넘어간다.
  }
  return "The desktop service did not respond.";
}

/** 잡은 오류를 화면에 둘 값으로: 화면이 쓴 문장이면 그대로, 아니면 바깥 오류로 담는다. */
export function caughtError(error: unknown): ShownError {
  return error instanceof WrittenError ? error.message : new OutsideError(getErrorMessage(error));
}

export function isLocalFileAddress(address: string): boolean {
  return /^(?:[a-zA-Z]:[\\/]|\\\\)/.test(address.trim());
}

export function dataSourceDialogModeFor(accessModel: WorkspaceAccessModel): DataSourceDialogMode {
  // Local 프로젝트는 로컬 파일만, RDB 프로젝트는 데이터베이스 연결만, Cloud 프로젝트는 클라우드 계정의 데이터만 추가한다(데스크톱도 강제한다).
  switch (accessModel) {
    case "FILES": return "files";
    case "FOLDER": return "files"; // 예전 로컬 폴더 프로젝트는 Local 프로젝트다
    case "CLOUD": return "cloud";
    case "DATABASE": return "database";
    case "NOSQL": return "nosql";
  }
}

/** 프로젝트가 분석하는 데이터의 종류: 새 프로젝트 대화상자의 선택지와 같은 이름(로컬 파일 / 데이터베이스 / 클라우드). */
export function projectKindLabel(accessModel: WorkspaceAccessModel, copy: Copy): string {
  return accessModel === "DATABASE" ? copy.databasePreference : accessModel === "CLOUD" ? copy.cloudPreference
    : accessModel === "NOSQL" ? copy.nosqlPreference : copy.localFilesPreference;
}
