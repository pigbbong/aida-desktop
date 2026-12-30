import type { AnalysisView } from "../types/domain";

/** 채팅의 저장된 활성 view에 있을 수 있는 값(이제 모두 Analysis view를 연다). */
export function isAnalysisView(value: string): value is AnalysisView {
  return value === "analysis" || value === "chart" || value === "data" || value === "query" || value === "evidence";
}

export function workspaceNameIsValid(name: string): boolean {
  return name.trim().length > 0 && name.trim().length <= 80;
}

export function tabTitleIsValid(title: string): boolean {
  return title.trim().length > 0 && title.trim().length <= 80;
}
