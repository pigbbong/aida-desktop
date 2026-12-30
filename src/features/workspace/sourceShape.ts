import type { DataSource } from "../../types/domain";
import { supportsTextImportSettings } from "./workspaceUtils";

/**
 * 메타데이터 화면이 데이터 형식에 맞춰 쓰는 말과 영역(2026-12-01 사용자 요청: RDB만이 아니라 다른 형식에도 맞춰 조정).
 * - 말: 항목은 "컬럼"(표) / "필드"(문서·로그), 담는 것은 "테이블" / "파일" / "컬렉션" / "로그"(i18n `shapeNouns`).
 * - 영역: 형식에만 있는 설정(로그의 이벤트 필드 역할, 텍스트 파일의 읽기 설정)을 "이 테이블" 탭에 더한다.
 * 새 형식(예: NoSQL 문서 저장소, 클라우드 객체)은 규칙 하나를 `registerSourceShape`로 앞에 더하면 된다. 위에서부터 처음 맞는 규칙을 쓴다.
 */
export type SourceShapeKind = "TABLE" | "FILE" | "DOCUMENT" | "COLLECTION" | "LOG";

/** 형식에만 있는 "이 테이블" 탭의 영역. */
export type SourceShapeSection = "eventRoles" | "textImport";

export type SourceShape = {
  kind: SourceShapeKind;
  /** 필드 이름이 중첩 경로(`a.b.c`)일 수 있다(문서형). 화면은 이름을 줄이지 않고 경로 그대로 보인다. */
  fieldPaths: boolean;
  sections: SourceShapeSection[];
};

type ShapeRule = SourceShape & { matches: (source: DataSource) => boolean };

const rules: ShapeRule[] = [
  { kind: "LOG", fieldPaths: false, sections: ["eventRoles"], matches: (source) => source.modality === "EVENT_LOG" },
  {
    kind: "COLLECTION", fieldPaths: true, sections: [],
    matches: (source) => source.modality === "DOCUMENT_COLLECTION"
      || ((source.modality === "DOCUMENT" || source.modality === "SEMI_STRUCTURED") && source.sourceKind === "DATABASE_CONNECTION"),
  },
  { kind: "DOCUMENT", fieldPaths: true, sections: [], matches: (source) => source.modality === "DOCUMENT" || source.modality === "SEMI_STRUCTURED" },
  {
    kind: "TABLE", fieldPaths: false, sections: [],
    matches: (source) => source.sourceKind === "DATABASE_CONNECTION" || source.modality === "QUERYABLE_RELATIONAL",
  },
  { kind: "FILE", fieldPaths: false, sections: ["textImport"], matches: () => true },
];

/** 새 형식의 규칙을 기존 규칙보다 먼저 보도록 더한다. */
export function registerSourceShape(rule: ShapeRule): void {
  rules.unshift(rule);
}

/** 이 소스의 형식. 영역은 이 소스가 실제로 지원하는 것만 남긴다(예: 텍스트 읽기 설정은 로컬 CSV·TSV만). */
export function sourceShape(source: DataSource): SourceShape {
  const rule = rules.find((candidate) => candidate.matches(source)) ?? rules[rules.length - 1];
  const sections = rule.sections.filter((section) => section !== "textImport" || supportsTextImportSettings(source));
  return { kind: rule.kind, fieldPaths: rule.fieldPaths, sections };
}
