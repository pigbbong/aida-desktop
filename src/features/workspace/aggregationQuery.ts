import type { AnalysisPlanRecord, AnalysisResultRecord, DataSource } from "../../types/domain";

/**
 * 집계 설명과 집계 쿼리.
 * 답이 어떤 데이터를 읽어 어떤 질의로 계산했는지 사용자가 직접 확인하게 한다. 엔진 종류에 매이지 않는다:
 * 질의는 SQL 문장이든 다른 엔진의 질의 문서(객체·배열)든 연산 파라미터에 기록된 그대로 보여 주고,
 * 데이터 이름은 관계형이면 테이블, 그 밖(파일, 이후 문서 저장소의 컬렉션 등)이면 소스 표시 이름을 쓴다.
 * 표시만 하며 질의를 해석하거나 다시 만들지 않는다.
 */

/** 실행한 질의 하나. text는 화면에 그대로 보일 글(문서 질의는 들여쓴 JSON)이다. */
export type ExecutedQuery = {
  /** 질의 언어·엔진 이름(postgresql, duckdb, mongodb 등). 모르면 null. */
  engine: string | null;
  text: string;
  /** "statement": 문장 하나(SQL 등). "document": 구조화된 질의 문서(필터·파이프라인 등). */
  form: "statement" | "document";
  /** 문서형 질의가 읽은 컬렉션(MongoDB 집계). 없으면 없음. */
  collection?: string;
};

/** 연산 파라미터에서 질의로 읽는 키, 앞의 것이 우선이다. statement는 SQL, 나머지는 문서형 질의 엔진이 쓸 자리다. */
const QUERY_KEYS = ["statement", "query", "pipeline", "command"] as const;
/** 연산 파라미터에서 엔진 이름을 읽는 키. */
const PLAN_ENGINE_KEYS = ["engine", "dialect"] as const;
/** 실행 기록에서 엔진 이름을 읽는 키. 거기의 engine은 실행기 이름(direct-database 등)이라 질의 언어인 dialect·provider 뒤에 둔다. */
const DETAIL_ENGINE_KEYS = ["dialect", "provider", "engine"] as const;

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function firstText(record: Record<string, unknown> | null | undefined, keys: readonly string[]): string | null {
  for (const key of keys) {
    const value = text(record?.[key]);
    if (value) return value;
  }
  return null;
}

/**
 * 글자로 저장되는 문서 질의(MongoDB 집계, sidecar `stored_pipeline`)인지: 비어 있지 않은 JSON 배열 글자면 true.
 * 객체 키 순서가 정렬 순서이고 큰 정수는 JS 숫자로 바꾸면 값이 바뀌므로, 검사만 하고 글은 받은 그대로 쓴다
 * (들여쓰기는 queryFormat.ts가 글자 단위로 한다).
 */
function isDocumentText(value: string): boolean {
  try {
    const parsed: unknown = JSON.parse(value);
    return Array.isArray(parsed) && parsed.length > 0;
  } catch {
    return false;
  }
}

function queryOf(parameters: Record<string, unknown>): Pick<ExecutedQuery, "text" | "form"> | null {
  for (const key of QUERY_KEYS) {
    const value = parameters[key];
    const statement = text(value);
    if (statement && key === "pipeline" && isDocumentText(statement)) return { text: statement, form: "document" };
    if (statement) return { text: statement, form: "statement" };
    if (value !== null && typeof value === "object" && Object.keys(value).length > 0) {
      return { text: JSON.stringify(value, null, 2), form: "document" };
    }
  }
  return null;
}

/**
 * 답을 만든 질의. 계획의 연산마다 기록된 질의를 순서대로 모은다(지금은 SQL 연산 하나, 결과 검사로 고쳤으면 고친 질의).
 * 계획에 질의가 없는 예전 구조화 연산은 엔진이 보고한 실행 문장(executionDetail.statement)을 쓴다. 둘 다 없으면 빈 목록.
 */
export function executedQueries(plan: AnalysisPlanRecord | null | undefined, result: AnalysisResultRecord | null | undefined): ExecutedQuery[] {
  const detail = result?.executionDetail ?? {};
  const detailEngine = firstText(detail, DETAIL_ENGINE_KEYS);
  const queries: ExecutedQuery[] = [];
  for (const operation of plan?.operations ?? []) {
    const parameters = operation?.parameters ?? {};
    const query = queryOf(parameters);
    const collection = query?.form === "document" ? text(parameters.collection) : null;
    if (query) queries.push({ ...query, engine: firstText(parameters, PLAN_ENGINE_KEYS) ?? detailEngine, ...(collection ? { collection } : {}) });
  }
  if (queries.length > 0) return queries;
  const reported = text(detail.statement);
  return reported ? [{ engine: detailEngine, text: reported, form: "statement" }] : [];
}

const ENGINE_NAMES: Record<string, string> = {
  postgresql: "PostgreSQL", postgres: "PostgreSQL", mysql: "MySQL", mariadb: "MariaDB", sqlserver: "SQL Server", tsql: "SQL Server",
  sqlite: "SQLite", duckdb: "DuckDB", odbc: "ODBC", mongodb: "MongoDB", bigquery: "BigQuery",
};

/** 엔진의 사용자용 이름. 모르는 엔진은 기록된 이름 그대로. */
export function engineName(engine: string | null): string | null {
  if (!engine) return null;
  return ENGINE_NAMES[engine.toLowerCase()] ?? engine;
}

/**
 * 답이 읽은 데이터의 이름 목록(계획의 소스, 없으면 선택한 소스). 관계형 소스는 테이블 이름으로 쓰고,
 * 읽은 테이블들의 스키마가 서로 다르면 어느 스키마인지 보이게 schema.table로 쓴다. 그 밖의 소스는 표시 이름.
 * 프로젝트에서 사라진 소스는 ID 그대로 둔다(무엇을 읽었는지 기록이 남게).
 */
export function usedDataNames(plan: AnalysisPlanRecord | null | undefined, selectedSourceIds: string[], sources: DataSource[]): string[] {
  const ids = plan?.sourceIds?.length ? plan.sourceIds : selectedSourceIds;
  const used = [...new Set(ids)].map((id) => ({ id, source: sources.find((source) => source.id === id) }));
  const schemas = new Set(used.map(({ source }) => source?.relationalMetadata?.schema).filter((schema): schema is string => Boolean(schema)));
  const names = used.map(({ id, source }) => {
    const table = source?.relationalMetadata?.table;
    if (!source) return id;
    if (!table) return source.displayName;
    const schema = source.relationalMetadata?.schema;
    return schemas.size > 1 && schema ? `${schema}.${table}` : table;
  });
  return [...new Set(names)];
}
