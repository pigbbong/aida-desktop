import type { LlmConnectionState, LlmProvider, LlmProviderConnection } from "../../types/domain";
import type { Copy } from "./i18n";

/**
 * 설정 화면이 provider를 다루는 곳(2026-12-01: GPT·Claude). 화면은 provider마다 줄 하나를 그리므로
 * 새 provider는 backend 상태(`providers`)에 들어오면 줄이 생기고, 이름은 i18n `llmProviderLabels`에 더하면 된다
 * (없으면 코드 그대로 보인다). 추가 절차: `.claude/skills/llm-provider-add/SKILL.md`.
 */
export function providerLabel(copy: Copy, provider: string): string {
  return copy.llmProviderLabels[provider] ?? provider;
}

/** provider별 키·모델 상태. 예전 상태(providers 없음)는 위쪽 필드로 provider 하나를 만든다. */
export function providerStates(connection: LlmConnectionState): LlmProviderConnection[] {
  if (connection.providers && connection.providers.length > 0) return connection.providers;
  return [{
    provider: connection.provider,
    apiKeyRegistered: connection.apiKeyRegistered,
    apiKeyHint: connection.apiKeyHint,
    model: connection.model,
    models: connection.models,
    modelsCheckedAt: connection.modelsCheckedAt,
  }];
}

/** 분석에 쓰는 provider. 예전 상태(activeProvider 없음)는 key가 있으면 그 provider. */
export function activeProvider(connection: LlmConnectionState): LlmProvider | null {
  if (connection.activeProvider !== undefined) return connection.activeProvider;
  return connection.apiKeyRegistered ? connection.provider : null;
}

/**
 * 질문할 수 있는가(쓰는 모델이 있음). 질문을 시작하는 모든 화면(입력창, 정정, 추천 질문, 되묻기 답, 다시 시도)이 이 하나를 쓴다.
 * 모델이 없으면 보내지 않는다: 막는 근거는 backend(`run_analysis`, `sidecar::analyze`)이고 화면은 미리 알린다(2026-12-23).
 */
export function hasModelInUse(connection: LlmConnectionState): boolean {
  return activeProvider(connection) !== null;
}
