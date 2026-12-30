import type { MetricAggregateKind, MetricExpression } from "../../types/domain";
import type { FieldOption } from "./cardEditorText";
import { aggregateAccepts, expressionOf, MAX_EXPRESSION_TOKENS, NUMBER_TEXT, refKey, type Token } from "./metricBuilder";

/**
 * 카드 편집기 계산 값의 식(2026-12-20): 사용자가 `합계([discount_amount]) / 합계([unit_price]) * 100`처럼 적은 글자를
 * 계산 조각(`Token`)으로 읽고, 저장된 식을 다시 글자로 쓰고, 적는 중의 자동완성 후보를 낸다. 저장되는 정의(`MetricExpression`)는
 * 그대로이며 이 모듈은 화면의 입력 방식만 맡는다.
 *
 * 문법: 집계 함수(화면 언어와 상관없이 영어 이름 하나로 통일, 대소문자 무관) 안에 필드 하나(`[이름]` 또는 괄호 없는 이름), 수, `+ - * /`(`× ÷ −`도), 괄호.
 * `Count()`는 행 개수다. 필드는 집계 안에서만 쓴다(계산은 집계한 값끼리 한다).
 * `[ ]` 안에서 이름의 `]`와 `\`는 `\]`, `\\`로 적는다(다시 쓸 때도 그렇게 쓴다).
 */

/** 집계 → 식의 함수 이름(모든 화면 언어에서 같다). 읽을 때 대소문자는 가리지 않는다. */
const FUNCTIONS: Record<MetricAggregateKind, string> = {
  SUM: "Sum", COUNT: "Count", COUNT_DISTINCT: "CountDistinct", AVG: "Avg", MIN: "Min", MAX: "Max",
};
const AGGREGATE_ORDER: MetricAggregateKind[] = ["SUM", "COUNT", "COUNT_DISTINCT", "AVG", "MIN", "MAX"];
/** sidecar `MAX_EXPRESSION_DEPTH`와 같은 식 깊이 상한. */
const MAX_DEPTH = 12;

export type FormulaError =
  | { kind: "EMPTY" }
  | { kind: "UNKNOWN_FUNCTION"; name: string }
  | { kind: "NEEDS_PAREN"; name: string }
  | { kind: "UNKNOWN_FIELD"; name: string }
  | { kind: "FIELD_NOT_ALLOWED"; name: string; aggregate: MetricAggregateKind }
  | { kind: "NEEDS_FIELD"; aggregate: MetricAggregateKind }
  | { kind: "BARE_FIELD"; name: string }
  | { kind: "UNCLOSED_BRACKET" }
  | { kind: "UNCLOSED_PAREN" }
  | { kind: "UNEXPECTED"; text: string }
  | { kind: "MISSING_VALUE" }
  | { kind: "BAD_NUMBER" }
  | { kind: "NO_AGGREGATE" }
  | { kind: "TOO_LONG" };

export type FormulaResult = { tokens: Token[] } | { error: FormulaError; at: number };

const aggregateOf = (name: string): MetricAggregateKind | null => {
  const wanted = name.toLocaleLowerCase();
  return AGGREGATE_ORDER.find((kind) => FUNCTIONS[kind].toLocaleLowerCase() === wanted) ?? null;
};

/** 식에서 필드를 부르는 이름: 카드의 테이블들에서 컬럼 이름이 하나뿐이면 컬럼 이름, 아니면 테이블 이름을 붙인 이름. */
export function formulaName(field: FieldOption, fields: readonly FieldOption[]): string {
  const same = fields.filter((item) => item.ref.field === field.ref.field);
  return same.length === 1 ? field.ref.field : field.label;
}

/** 식에 넣을 필드 글자: `[이름]`, 이름 안의 `\`·`]`는 앞에 `\`를 붙인다. */
const bracketed = (name: string) => `[${name.replace(/[\\\]]/g, "\\$&")}]`;

/** 적은 이름의 필드: 정확히 같은 이름이 먼저이고, 대소문자만 다른 이름은 그런 필드가 하나뿐일 때만 받는다. */
function fieldNamed(name: string, fields: readonly FieldOption[]): FieldOption | null {
  const wanted = name.trim();
  const exact = fields.find((field) => formulaName(field, fields) === wanted) ?? fields.find((field) => field.label === wanted);
  if (exact) return exact;
  const lower = wanted.toLocaleLowerCase();
  const loose = fields.filter((field) => formulaName(field, fields).toLocaleLowerCase() === lower || field.label.toLocaleLowerCase() === lower);
  return loose.length === 1 ? loose[0] : null;
}

type Lexeme =
  | { type: "word"; text: string; at: number }
  | { type: "field"; text: string; at: number }
  | { type: "number"; text: string; at: number }
  | { type: "operator"; operator: "ADD" | "SUB" | "MUL" | "DIV"; at: number }
  | { type: "open" | "close"; at: number };

const OPERATORS: Record<string, "ADD" | "SUB" | "MUL" | "DIV"> = { "+": "ADD", "-": "SUB", "−": "SUB", "*": "MUL", "×": "MUL", "/": "DIV", "÷": "DIV" };
const WORD = /[\p{L}\p{N}_]/u;

function lex(text: string): Lexeme[] | { error: FormulaError; at: number } {
  const items: Lexeme[] = [];
  let at = 0;
  while (at < text.length) {
    const char = text[at];
    if (/\s/.test(char)) { at += 1; continue; }
    if (char === "[") {
      // `\`는 다음 글자를 이름의 글자로 읽는다(`\]`, `\\`).
      let name = "";
      let end = at + 1;
      while (end < text.length && text[end] !== "]") {
        if (text[end] === "\\" && end + 1 < text.length) end += 1;
        name += text[end];
        end += 1;
      }
      if (end >= text.length) return { error: { kind: "UNCLOSED_BRACKET" }, at };
      items.push({ type: "field", text: name, at });
      at = end + 1;
      continue;
    }
    const number = /^\d+(?:\.\d+)?/.exec(text.slice(at));
    if (number) { items.push({ type: "number", text: number[0], at }); at += number[0].length; continue; }
    if (OPERATORS[char]) { items.push({ type: "operator", operator: OPERATORS[char], at }); at += 1; continue; }
    if (char === "(" || char === ")") { items.push({ type: char === "(" ? "open" : "close", at }); at += 1; continue; }
    if (WORD.test(char)) {
      let end = at;
      while (end < text.length && WORD.test(text[end])) end += 1;
      items.push({ type: "word", text: text.slice(at, end), at });
      at = end;
      continue;
    }
    return { error: { kind: "UNEXPECTED", text: char }, at };
  }
  return items;
}

function depthOf(expression: MetricExpression): number {
  if ("aggregate" in expression || "number" in expression) return 1;
  return 1 + Math.max(depthOf(expression.left), depthOf(expression.right));
}

/** 적은 식을 계산 조각으로 읽는다. 틀린 곳은 종류와 글자 위치(0부터)로 알린다. */
export function parseFormula(text: string, fields: readonly FieldOption[]): FormulaResult {
  if (!text.trim()) return { error: { kind: "EMPTY" }, at: 0 };
  const lexed = lex(text);
  if (!Array.isArray(lexed)) return lexed;
  const tokens: Token[] = [];
  const positions: number[] = [];
  const push = (token: Token, where: number) => { tokens.push(token); positions.push(where); };
  let at = 0;
  let depth = 0;
  let aggregates = 0;
  const end = text.length;
  const here = () => lexed[at]?.at ?? end;
  const fail = (error: FormulaError, where = here()): FormulaResult => ({ error, at: where });

  // 값 자리: 집계 함수, 수(앞에 - 하나 허용), 여는 괄호.
  const value = (): FormulaResult | null => {
    const item = lexed[at];
    if (!item) return fail({ kind: "MISSING_VALUE" });
    const signed = item.type === "operator" && item.operator === "SUB" && lexed[at + 1]?.type === "number";
    if (item.type === "number" || signed) {
      const number = signed ? `-${(lexed[at + 1] as { text: string }).text}` : (item as { text: string }).text;
      if (!NUMBER_TEXT.test(number)) return fail({ kind: "BAD_NUMBER" }, item.at);
      push({ type: "number", text: number }, item.at);
      at += signed ? 2 : 1;
      return null;
    }
    if (item.type === "open") {
      push({ type: "open" }, item.at);
      at += 1;
      depth += 1;
      const inner = sum();
      if (inner) return inner;
      if (lexed[at]?.type !== "close") return fail({ kind: "UNCLOSED_PAREN" }, item.at);
      push({ type: "close" }, lexed[at].at);
      at += 1;
      depth -= 1;
      return null;
    }
    if (item.type === "field") return fail({ kind: "BARE_FIELD", name: item.text }, item.at);
    if (item.type === "word") {
      const aggregate = aggregateOf(item.text);
      if (!aggregate) {
        // 괄호가 이어지면 함수 호출로 적은 것이므로(같은 이름의 컬럼이 있어도) 없는 함수다. 괄호 없이 적은 필드 이름만 집계 밖 필드다.
        const called = lexed[at + 1]?.type === "open";
        return !called && fieldNamed(item.text, fields) ? fail({ kind: "BARE_FIELD", name: item.text }, item.at) : fail({ kind: "UNKNOWN_FUNCTION", name: item.text }, item.at);
      }
      if (lexed[at + 1]?.type !== "open") return fail({ kind: "NEEDS_PAREN", name: item.text }, item.at);
      const open = lexed[at + 1];
      at += 2;
      const argument = lexed[at];
      if (!argument) return fail({ kind: "UNCLOSED_PAREN" }, open.at);
      if (argument.type === "close") {
        if (aggregate !== "COUNT") return fail({ kind: "NEEDS_FIELD", aggregate }, item.at);
        push({ type: "aggregate", aggregate, field: null }, item.at);
        aggregates += 1;
        at += 1;
        return null;
      }
      if (argument.type !== "field" && argument.type !== "word") return fail({ kind: "NEEDS_FIELD", aggregate }, argument.at);
      const field = fieldNamed(argument.text, fields);
      if (!field) return fail({ kind: "UNKNOWN_FIELD", name: argument.text }, argument.at);
      if (!aggregateAccepts(aggregate, field.kind, true)) return fail({ kind: "FIELD_NOT_ALLOWED", name: argument.text, aggregate }, argument.at);
      at += 1;
      if (lexed[at]?.type !== "close") return fail(lexed[at] ? { kind: "UNEXPECTED", text: text.slice(here(), here() + 1) } : { kind: "UNCLOSED_PAREN" }, lexed[at] ? here() : open.at);
      push({ type: "aggregate", aggregate, field: field.ref }, item.at);
      aggregates += 1;
      at += 1;
      return null;
    }
    return fail(item.type === "close" ? { kind: "UNEXPECTED", text: ")" } : { kind: "MISSING_VALUE" }, item.at);
  };
  // 값과 연산이 번갈아 온다(우선순위는 expressionOf가 읽는다).
  const sum = (): FormulaResult | null => {
    const first = value();
    if (first) return first;
    while (lexed[at]?.type === "operator") {
      const item = lexed[at] as Extract<Lexeme, { type: "operator" }>;
      push({ type: "operator", operator: item.operator }, item.at);
      at += 1;
      const next = value();
      if (next) return next;
    }
    return null;
  };

  const problem = sum();
  if (problem) return problem;
  if (at < lexed.length) {
    const item = lexed[at];
    if (item.type === "close" && depth === 0) return fail({ kind: "UNEXPECTED", text: ")" }, item.at);
    return fail({ kind: "UNEXPECTED", text: text.slice(item.at, item.at + 1) }, item.at);
  }
  if (aggregates === 0) return fail({ kind: "NO_AGGREGATE" }, 0);
  // 조각 수가 넘으면 처음 넘친 조각, 깊이가 넘으면 깊이가 처음 넘친 곳(읽히는 가장 짧은 앞부분의 끝)을 알린다.
  if (tokens.length > MAX_EXPRESSION_TOKENS) return fail({ kind: "TOO_LONG" }, positions[MAX_EXPRESSION_TOKENS]);
  const expression = expressionOf(tokens);
  if (!expression || depthOf(expression) > MAX_DEPTH) {
    const over = tokens.findIndex((_, end) => {
      const prefix = expressionOf(tokens.slice(0, end + 1));
      return prefix !== null && depthOf(prefix) > MAX_DEPTH;
    });
    return fail({ kind: "TOO_LONG" }, positions[over < 0 ? tokens.length - 1 : over]);
  }
  return { tokens };
}

/** 저장된 식(조각)을 다시 글자로: 영어 함수 이름, 필드는 `[이름]`. */
export function formulaText(tokens: readonly Token[], fields: readonly FieldOption[]): string {
  const parts = tokens.map((token) => {
    switch (token.type) {
      case "aggregate": {
        const name = FUNCTIONS[token.aggregate];
        if (!token.field) return `${name}()`;
        const field = fields.find((item) => refKey(item.ref) === refKey(token.field!));
        return `${name}(${bracketed(field ? formulaName(field, fields) : token.field.field)})`;
      }
      case "number": return token.text;
      case "operator": return ` ${{ ADD: "+", SUB: "-", MUL: "*", DIV: "/" }[token.operator]} `;
      case "open": return "(";
      case "close": return ")";
    }
  });
  return parts.join("").trim();
}

export type FormulaSuggestion = {
  /** 목록에 보일 글자와 보조 설명(필드는 메타데이터 설명, 함수는 그 집계 — 화면이 집계 이름으로 보인다). */
  label: string;
  detail: string;
  aggregate?: MetricAggregateKind;
  /** `text[from, caret)`를 바꿀 글자와, 바꾼 뒤 커서가 갈 위치(넣은 글자 기준). */
  from: number;
  insert: string;
  caretAfter: number;
};

/** 아직 닫히지 않은 `[`의 위치(없으면 -1). `[ ]` 안의 `\\` 다음 글자는 이름의 글자다. */
function openBracket(text: string): number {
  let start = -1;
  for (let at = 0; at < text.length; at += 1) {
    if (start < 0) { if (text[at] === "[") start = at; }
    else if (text[at] === "\\") at += 1;
    else if (text[at] === "]") start = -1;
  }
  return start;
}

/** 커서 앞에서 적는 중인 것의 후보: `[` 안이면 필드, 낱말이면 함수(그 언어 이름 먼저)와, 집계 괄호 안이면 필드. */
export function formulaSuggestions(
  text: string, caret: number, fields: readonly FieldOption[], limit = 8,
): FormulaSuggestion[] {
  const before = text.slice(0, caret);
  // `[`부터 `from`까지를 바꿀 필드 후보: 이름이나 설명에 적은 글자가 들어 있는 필드.
  const fieldsFor = (query: string, from: number) => {
    const wanted = query.toLocaleLowerCase();
    return fields
      .filter((field) => formulaName(field, fields).toLocaleLowerCase().includes(wanted) || field.description.toLocaleLowerCase().includes(wanted))
      .map((field): FormulaSuggestion => {
        const insert = bracketed(formulaName(field, fields));
        return { label: formulaName(field, fields), detail: field.description, from, insert, caretAfter: insert.length };
      });
  };
  const bracket = openBracket(before);
  if (bracket >= 0) {
    return fieldsFor(before.slice(bracket + 1).replace(/\\(.)/g, "$1"), bracket).slice(0, limit);
  }
  const word = /[\p{L}\p{N}_]*$/u.exec(before)![0];
  const from = caret - word.length;
  // 집계 괄호 바로 안(낱말을 적는 중이거나 아직 비어 있음)이면 필드가 먼저다.
  const insideCall = /[\p{L}_]+\(\s*$/u.test(text.slice(0, from));
  if (!word) return insideCall ? fieldsFor("", from).slice(0, limit) : [];
  const query = word.toLocaleLowerCase();
  const functions = AGGREGATE_ORDER.map((kind) => ({ kind, name: FUNCTIONS[kind] }))
    .filter(({ name }) => name.toLocaleLowerCase().startsWith(query))
    .map(({ kind, name }): FormulaSuggestion => ({ label: `${name}()`, detail: "", aggregate: kind, from, insert: `${name}(`, caretAfter: name.length + 1 }));
  return [...(insideCall ? fieldsFor(word, from) : []), ...functions].slice(0, limit);
}

/** 함수 이름 안내(집계 순서). */
export function formulaFunctionNames(): string[] {
  return AGGREGATE_ORDER.map((kind) => FUNCTIONS[kind]);
}

/** 집계의 식 함수 이름(오류 문구에 쓴다). */
export const formulaFunctionName = (aggregate: MetricAggregateKind): string => FUNCTIONS[aggregate];
