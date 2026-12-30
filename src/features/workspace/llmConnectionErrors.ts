import type { Copy } from "./i18n";

/**
 * 설정·채팅 제목을 위해 LLM 연결 오류를 분류한다.
 *
 * 데스크톱 bridge는 오류를 텍스트로만 돌려준다. 아래 문장은 AIDA가 직접 쓰는 고정
 * 메시지이며(scripts/llm_provider.py `_MESSAGES`, Rust LLM 설정과 Credential Manager 코드),
 * provider 자신의 문구가 아니므로 앞부분으로 종류를 알 수 있다. 2026-12-01부터 문장의 회사·모델 계열 이름은
 * provider마다 채워진다("OpenAI"/"GPT", "Anthropic"/"Claude", 이후 추가될 provider). 그래서 그 자리를 `{vendor}`·`{family}`로
 * 비운 문장 틀로 맞춘다 — provider가 늘어도 여기를 고칠 필요가 없다.
 * ChatGPT 구독 로그인(2026-12-23)의 문장은 OpenAI만 쓰므로 이름이 고정이다.
 * 바뀌었거나 알 수 없는 텍스트는 "unknown"으로 대체되어 동작의 일반 제목과 메시지 세부를 보여 준다.
 */
export type LlmConnectionErrorKind =
  | "authentication"
  | "modelAccess"
  | "rateLimit"
  | "quota"
  | "timeout"
  | "unavailable"
  | "keyChanged"
  | "keyMissing"
  | "keyFormat"
  | "credentialStore"
  | "notConfigured"
  | "signInRequired"
  | "signInChanged"
  | "planUsageLimit"
  | "planNotEligible"
  | "unknown";

/** 문장 앞부분의 틀. `{vendor}`·`{family}`는 이름 한 단어(문자로 시작)에 맞는다. */
const MESSAGE_TEMPLATES: ReadonlyArray<readonly [string, LlmConnectionErrorKind]> = [
  ["{vendor} rejected the API key.", "authentication"],
  ["The selected {family} model is not available", "modelAccess"],
  ["{vendor} is limiting requests", "rateLimit"],
  ["The {vendor} account has no remaining quota", "quota"],
  ["{vendor} did not answer in time.", "timeout"],
  ["{vendor} could not be reached", "unavailable"],
  ["The {vendor} API key changed while it was being checked.", "keyChanged"],
  ["Register an {vendor} API key in Settings first.", "keyMissing"],
  ["Register the {vendor} API key again", "keyMissing"],
  ["The {vendor} API key is unavailable in Windows Credential Manager.", "keyMissing"],
  ["Paste an {vendor} API key", "keyFormat"],
  ["Windows Credential Manager could not", "credentialStore"],
  ["The {family} connection is not configured.", "notConfigured"],
  ["The ChatGPT sign-in is no longer valid.", "signInRequired"],
  ["The ChatGPT sign-in is unavailable in Windows Credential Manager.", "signInRequired"],
  ["Sign in with ChatGPT in Settings", "signInRequired"],
  ["The ChatGPT sign-in changed while", "signInChanged"],
  ["The ChatGPT plan usage limit was reached.", "planUsageLimit"],
  ["This ChatGPT account cannot use its plan in other apps.", "planNotEligible"],
];

const NAME = "[A-Za-z][A-Za-z0-9.-]*";

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

const MESSAGE_PATTERNS: ReadonlyArray<readonly [RegExp, LlmConnectionErrorKind]> = MESSAGE_TEMPLATES.map(([template, kind]) => [
  new RegExp(`^${escapeRegExp(template).replace(/\\\{(vendor|family)\\\}/g, NAME)}`),
  kind,
] as const);

/** key·모델 문제처럼 설정에서 고치는 실패. 채팅의 실패 안내가 이때 "설정 열기" 단추를 둔다(2026-12-01). */
const FIXED_IN_SETTINGS: ReadonlySet<LlmConnectionErrorKind> = new Set(["authentication", "keyFormat", "keyMissing", "notConfigured", "modelAccess", "keyChanged", "signInRequired"]);

export function isFixedInSettings(kind: LlmConnectionErrorKind): boolean {
  return FIXED_IN_SETTINGS.has(kind);
}

export function classifyLlmConnectionError(message: string): LlmConnectionErrorKind {
  const text = message.trim();
  return MESSAGE_PATTERNS.find(([pattern]) => pattern.test(text))?.[1] ?? "unknown";
}

/** 설정의 동작이 실패했을 때 보일 제목과 할 일. 알려진 실패는 자기 제목과 할 일, 모르는 실패는 동작의 제목을 받는다(ui-foundation §8). */
export function describeLlmFailure(copy: Copy, sentence: (outside: string) => string, failureTitle: string, message: string): { title: string; detail: string } {
  const kind = classifyLlmConnectionError(message);
  return kind === "unknown"
    ? { title: failureTitle, detail: sentence(message) }
    : { title: copy.gptConnectionErrors[kind], detail: `${copy.gptConnectionFixes[kind]} ${sentence(message)}` };
}
