import type { DataSource, MetricArrayChoice, MetricArrayHandling, MetricFieldRef } from "../../types/domain";
import { isDocumentSource } from "./DocumentFields";
import type { CardDraft, FieldKind } from "./metricBuilder";

/**
 * 문서형 컬렉션(MongoDB) 카드의 배열 읽는 법(화면 쪽). 카드가 쓰는 필드가 배열이거나 배열 안에 있으면 그 배열을 어떻게 읽을지
 * 사용자가 고른다. 고를 수 있는 방법은 sidecar(`scripts/mongo_card.py`)가 받는 것만 남긴다:
 * - 배열 안의 필드: 값·기준에 쓰면 펼치기·첫 값, 조건에만 쓰면 포함 여부도.
 * - 배열 자체: 원소 개수는 언제나, 값 목록(원소가 값인 배열)이면 펼치기·첫 값과 조건의 포함 여부도.
 * - 배열 안의 배열(`items.parts.name`): 담은 배열마다 고르며, 바깥 배열은 펼치기만 된다(sidecar와 같다).
 * 최종 검사와 집계 작성은 sidecar가 한다(어긋나면 이유와 함께 거절).
 */
export const ARRAY_HANDLINGS: MetricArrayHandling[] = ["UNWIND", "SIZE", "ANY", "FIRST"];

/** 카드가 쓰는 배열 하나: 고를 수 있는 방법과 지금 고른 것(없거나 더는 맞지 않으면 null). 배열 자체와 그 안의 필드를 함께 쓰면 방법이 없다. */
export type ArrayUse = { path: string; allowed: MetricArrayHandling[]; chosen: MetricArrayHandling | null };

const NUMBER_TYPES = new Set(["int", "long", "double", "decimal"]);

function fieldType(source: DataSource, path: string): string {
  return source.schema.fields.find((field) => field.name === path)?.dataType.toLowerCase() ?? "";
}

/** `array<원소 타입>`의 원소 타입. 원소가 문서·배열이거나 섞였거나 모르면 null(sidecar `_element_type`과 같다). */
export function elementType(dataType: string): string | null {
  const lowered = dataType.toLowerCase();
  if (!lowered.startsWith("array<") || !lowered.endsWith(">")) return null;
  const inner = lowered.slice("array<".length, -1);
  if (["object", "unknown", "null"].includes(inner) || inner.startsWith("array") || inner.startsWith("mixed(")) return null;
  return inner;
}

/** 문서 필드 타입의 분류(sidecar `document_kind`와 같다): 날짜, 숫자, 그 밖. 섞인 타입은 그 밖이다. */
function documentKind(dataType: string): FieldKind {
  if (dataType === "date") return "TIME";
  return NUMBER_TYPES.has(dataType) ? "NUMBER" : "OTHER";
}

/** 문서형 컬렉션 필드의 카드 분류: 배열 자체는 개수로 읽으면 숫자, 값 목록이면 원소의 분류, 아니면 그 밖. */
export function documentFieldKind(source: DataSource, path: string, arrays: readonly MetricArrayChoice[]): FieldKind {
  const type = fieldType(source, path);
  if (!type.startsWith("array")) return documentKind(type);
  if (arrays.some((choice) => choice.path === path && choice.handling === "SIZE")) return "NUMBER";
  const element = elementType(type);
  return element ? documentKind(element) : "OTHER";
}

/** 경로를 담은 가장 안쪽 배열: 표본 구조의 `withinArray`, 없으면 배열 타입인 가장 가까운 부모(sidecar `_arrays`와 같다). */
function containingArray(source: DataSource, path: string): string | null {
  const structure = source.schema.documentStructure;
  if (structure) return structure.fields.find((field) => field.path === path)?.withinArray ?? null;
  const parts = path.split(".");
  for (let size = parts.length - 1; size > 0; size -= 1) {
    const parent = parts.slice(0, size).join(".");
    if (fieldType(source, parent).startsWith("array")) return parent;
  }
  return null;
}

/** 경로를 담은 배열들, 바깥부터(sidecar `_Writer.enclosing`과 같다). */
function enclosingArrays(source: DataSource, path: string): string[] {
  const chain: string[] = [];
  for (let current = containingArray(source, path); current && !chain.includes(current) && chain.length < 8;
    current = containingArray(source, current)) chain.unshift(current);
  return chain;
}

type Role = "condition" | "value";

function roleRefs(draft: CardDraft): { ref: MetricFieldRef; role: Role }[] {
  const refs: { ref: MetricFieldRef | null; role: Role }[] = [
    { ref: draft.period?.field ?? null, role: "condition" },
    ...draft.filters.map((filter) => ({ ref: filter.field, role: "condition" as const })),
    ...draft.measures.flatMap((measure) => (measure.kind === "EXPRESSION"
      ? (measure.tokens ?? []).flatMap((token) => token.type === "aggregate" ? [token.field] : [])
      : [measure.field]).map((ref) => ({ ref, role: "value" as const }))),
    ...draft.groups.map((group) => ({ ref: group.field, role: "value" as const })),
  ];
  return refs.flatMap((item) => item.ref && item.ref.field ? [{ ref: item.ref, role: item.role }] : []);
}

/** 카드가 쓰는 배열마다 고를 수 있는 방법과 지금 고른 것. 문서형 컬렉션이 아니면 빈 목록. 처음 쓰인 순서다. */
export function arrayUses(draft: CardDraft, source: DataSource | undefined): ArrayUse[] {
  if (!source || source.id !== draft.sourceId || !isDocumentSource(source)) return [];
  const uses = new Map<string, { itself: Set<Role>; elements: Set<Role>; outer: boolean }>();
  const entry = (path: string) => {
    const found = uses.get(path) ?? { itself: new Set<Role>(), elements: new Set<Role>(), outer: false };
    uses.set(path, found);
    return found;
  };
  for (const { ref, role } of roleRefs(draft)) {
    if (ref.sourceId !== source.id) continue;
    const chain = enclosingArrays(source, ref.field);
    const itself = fieldType(source, ref.field).startsWith("array");
    // 가장 안쪽 배열(배열 자체를 쓰면 그 배열)만 고를 방법이 여럿이고, 그 바깥 배열은 펼치기만 된다. 바깥부터 적는다.
    const outers = itself ? chain : chain.slice(0, -1);
    for (const outer of outers) entry(outer).outer = true;
    if (itself) entry(ref.field).itself.add(role);
    else if (chain.length > 0) entry(chain[chain.length - 1]).elements.add(role);
  }
  return [...uses.entries()].map(([path, use]) => {
    const direct = use.itself.size > 0 || use.elements.size > 0;
    const handlings = direct ? allowedHandlings(source, path, use.itself, use.elements) : ARRAY_HANDLINGS;
    const allowed = use.outer ? handlings.filter((handling) => handling === "UNWIND") : handlings;
    const chosen = draft.arrays.find((choice) => choice.path === path)?.handling ?? null;
    return { path, allowed, chosen: chosen && allowed.includes(chosen) ? chosen : null };
  });
}

function allowedHandlings(source: DataSource, path: string, itself: ReadonlySet<Role>, elements: ReadonlySet<Role>): MetricArrayHandling[] {
  if (itself.size > 0 && elements.size > 0) return [];
  const asValue = itself.has("value") || elements.has("value");
  if (itself.size > 0) {
    const valueList = elementType(fieldType(source, path)) !== null;
    return ARRAY_HANDLINGS.filter((handling) => handling === "SIZE" || (valueList && (handling !== "ANY" || !asValue)));
  }
  return ARRAY_HANDLINGS.filter((handling) => handling !== "SIZE" && (handling !== "ANY" || !asValue));
}

/** 하나라도 읽는 법이 정해지지 않았으면 false(미리 보기·넣기를 막는다). */
export function arraysChosen(uses: readonly ArrayUse[]): boolean {
  return uses.every((use) => use.chosen !== null);
}

/** 정의에 담을 배열 선택: 지금 쓰는 배열의 것만(쓰지 않게 된 배열의 지난 선택은 버린다). */
export function chosenArrays(uses: readonly ArrayUse[]): MetricArrayChoice[] {
  return uses.flatMap((use) => use.chosen ? [{ path: use.path, handling: use.chosen }] : []);
}

/** 배열 하나의 선택을 바꾼 목록(같은 배열의 지난 선택은 바꾼다). */
export function withArrayChoice(arrays: readonly MetricArrayChoice[], path: string, handling: MetricArrayHandling): MetricArrayChoice[] {
  return [...arrays.filter((choice) => choice.path !== path), { path, handling }];
}
