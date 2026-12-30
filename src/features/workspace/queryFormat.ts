import { formatDialect, mariadb, mysql, postgresql, sql, sqlite, transactsql, duckdb, bigquery, type DialectOptions } from "sql-formatter";
import type { ExecutedQuery } from "./aggregationQuery";

/**
 * "집계 쿼리"에 보일 질의 글을 읽기 좋게 줄바꿈·들여쓰기한다.
 * 표시 전용이다: 저장된 질의와 실행은 바꾸지 않고, 질의를 해석해 뜻을 바꾸지 않는다.
 *
 * 엔진에 매이지 않게 질의 형태(form)와 엔진 이름으로 정리기를 고른다.
 * - statement: 엔진별 정리기. SQL 계열은 sql-formatter의 해당 문법을 쓴다.
 * - document: 문서형 질의(필터·파이프라인 등)는 공통으로 들여쓴 JSON. 엔진별 정리기를 등록하면 그것이 우선한다.
 * 새 엔진(NoSQL 등)은 registerQueryFormatter로 정리기 하나를 더하면 되고 화면 코드는 바꾸지 않는다.
 * 정리기가 없거나 실패하면 받은 글을 그대로 보인다(화면이 깨지거나 질의가 사라지지 않게).
 */

/** 질의 글 하나를 받아 보기 좋은 글을 돌려준다. 못 하면 throw해도 된다(원문으로 대체). */
export type QueryFormatter = (text: string) => string;

const statementFormatters = new Map<string, QueryFormatter>();
const documentFormatters = new Map<string, QueryFormatter>();

/** 엔진 이름(대소문자 무시)들에 정리기를 등록한다. 같은 이름을 다시 등록하면 바꾼다. */
export function registerQueryFormatter(form: ExecutedQuery["form"], engines: readonly string[], formatter: QueryFormatter): void {
  const registry = form === "document" ? documentFormatters : statementFormatters;
  for (const engine of engines) registry.set(engine.toLowerCase(), formatter);
}

function sqlFormatter(dialect: DialectOptions): QueryFormatter {
  return (text) => formatDialect(text, { dialect, tabWidth: 2, keywordCase: "preserve", linesBetweenQueries: 1 });
}

// 엔진 이름은 sidecar가 계획·실행 기록에 남기는 값(scripts/sql_guard.py _DIALECTS의 키, ODBC 실행기의 dialect)과 그 별칭이다.
registerQueryFormatter("statement", ["postgresql", "postgres"], sqlFormatter(postgresql));
registerQueryFormatter("statement", ["mysql"], sqlFormatter(mysql));
registerQueryFormatter("statement", ["mariadb"], sqlFormatter(mariadb));
registerQueryFormatter("statement", ["sqlserver", "tsql"], sqlFormatter(transactsql));
registerQueryFormatter("statement", ["sqlite"], sqlFormatter(sqlite));
registerQueryFormatter("statement", ["duckdb"], sqlFormatter(duckdb));
registerQueryFormatter("statement", ["bigquery"], sqlFormatter(bigquery));
// ODBC는 연결된 DB의 문법을 모르므로 표준 SQL 규칙으로만 정리한다.
registerQueryFormatter("statement", ["odbc"], sqlFormatter(sql));

const JSON_WHITESPACE = new Set([" ", "\t", "\n", "\r"]);
const JSON_DELIMITERS = new Set([...JSON_WHITESPACE, ",", ":", "[", "]", "{", "}", '"']);

/**
 * 문서형 질의의 공통 정리: JSON이면 두 칸 들여쓰기로 다시 쓴다(`JSON.stringify(_, null, 2)`와 같은 모양).
 * 객체로 읽었다 다시 쓰지 않고 글자 단위로 줄바꿈·들여쓰기만 더한다. JS 객체는 정수 모양 키를 숫자순으로 늘어놓고
 * 큰 정수의 값을 바꾸므로, 키 순서가 뜻인 질의(MongoDB `$sort`)와 숫자를 받은 그대로 보이기 위해서다. 문자열·숫자는 원문 그대로 옮긴다.
 */
function indentJson(text: string): string {
  JSON.parse(text); // 올바른 JSON인지 검사만 한다(아니면 throw → 원문 표시).
  const newline = (depth: number) => `\n${"  ".repeat(depth)}`;
  let out = "";
  let depth = 0;
  let index = 0;
  while (index < text.length) {
    const char = text[index];
    if (JSON_WHITESPACE.has(char)) {
      index += 1;
    } else if (char === '"') {
      let end = index + 1;
      while (text[end] !== '"') end += text[end] === "\\" ? 2 : 1;
      out += text.slice(index, end + 1);
      index = end + 1;
    } else if (char === "{" || char === "[") {
      let next = index + 1;
      while (JSON_WHITESPACE.has(text[next])) next += 1;
      if (text[next] === (char === "{" ? "}" : "]")) {
        out += char + text[next];
        index = next + 1;
      } else {
        depth += 1;
        out += char + newline(depth);
        index += 1;
      }
    } else if (char === "}" || char === "]") {
      depth -= 1;
      out += newline(depth) + char;
      index += 1;
    } else if (char === ",") {
      out += `,${newline(depth)}`;
      index += 1;
    } else if (char === ":") {
      out += ": ";
      index += 1;
    } else {
      let end = index;
      while (end < text.length && !JSON_DELIMITERS.has(text[end])) end += 1;
      out += text.slice(index, end);
      index = end;
    }
  }
  return out;
}

/** 화면에 보일 질의 글. 엔진 이름이 없거나 등록되지 않은 문장은 그대로 둔다.
 *  MongoDB 집계는 어느 컬렉션의 집계인지 보이도록 셸의 모양(`db.<컬렉션>.aggregate([...])`)으로 감싼다(값은 확장 JSON 그대로). */
export function formatQuery(query: ExecutedQuery): string {
  const engine = query.engine?.toLowerCase() ?? "";
  const formatter = query.form === "document"
    ? documentFormatters.get(engine) ?? indentJson
    : statementFormatters.get(engine);
  if (!formatter) return query.text;
  let formatted: string;
  try {
    formatted = formatter(query.text).trim() || query.text;
  } catch {
    formatted = query.text;
  }
  return engine === "mongodb" && query.collection ? `db.${mongoCollectionAccess(query.collection)}.aggregate(${formatted})` : formatted;
}

/** 셸에서 컬렉션을 가리키는 글: 이름이 식별자 모양이면 점으로, 아니면 getCollection("…")으로. */
function mongoCollectionAccess(collection: string): string {
  return /^[A-Za-z_][A-Za-z0-9_]*$/.test(collection) ? collection : `getCollection(${JSON.stringify(collection)})`;
}
