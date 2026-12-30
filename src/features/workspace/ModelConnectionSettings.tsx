import { useState } from "react";
import { Badge, Button, ChevronRight, ConfirmDialog, Dialog, InlineNotice, SelectInput, Switch, TextInput } from "../../components/ui";
import { desktop } from "../../lib/desktop";
import { useErrorSentence } from "../../lib/errorMessages";
import type { AppLocale, LlmAuthMethod, LlmConnectionState, LlmProvider, LlmProviderConnection, WorkspaceState } from "../../types/domain";
import { ChatgptPlanSettings } from "./ChatgptPlanSettings";
import type { Copy } from "./i18n";
import { describeLlmFailure } from "./llmConnectionErrors";
import { LlmModelSelect } from "./LlmModelSelect";
import { activeProvider, providerLabel, providerStates } from "./llmProviders";
import { getErrorMessage } from "./workspaceUtils";

type BusyKind = "save" | "check" | "delete" | "model" | "method" | "use";
type Busy = { kind: BusyKind; provider: LlmProvider | null } | null;
type Failure = { title: string; detail: string };

/**
 * 설정 창의 모델 연결 줄: 제목과 지금 쓰는 API·모델(없으면 "연결 안 됨"). 누르면 모델 연결 팝업을 연다(2026-12-02 사용자 요청).
 * ChatGPT 플랜으로 분석하면 "ChatGPT 플랜 · 모델", 플랜 방식인데 로그인 전이면 "ChatGPT 플랜 · 로그인 필요"다.
 */
export function ModelConnectionEntry({ connection, copy, onOpen }: {
  connection: LlmConnectionState;
  copy: Copy;
  onOpen: () => void;
}) {
  const active = activeProvider(connection);
  const state = providerStates(connection).find((item) => item.provider === active);
  const plan = connection.chatgptPlan;
  // 플랜 방식이어도 분석에 쓰는 provider가 다른 API(예: Claude)일 수 있다: 요약은 실제로 쓰는 것을 따른다.
  const planInUse = connection.authMethod === "CHATGPT_PLAN" && active === "OPENAI" && plan?.signedIn === true;
  const summary = planInUse
    ? [copy.chatgptPlanLabel, plan?.model].filter(Boolean).join(" · ")
    : active ? [providerLabel(copy, active), state?.model].filter(Boolean).join(" · ")
      : connection.authMethod === "CHATGPT_PLAN" && !plan?.signedIn ? copy.chatgptEntrySignedOut : copy.modelConnectionNotSet;
  return (
    <button type="button" className="model-connection-entry" aria-haspopup="dialog" onClick={onOpen}>
      <strong>{copy.modelConnection}</strong>
      <span className="model-connection-entry-summary">{summary}</span>
      <ChevronRight aria-hidden="true" />
    </button>
  );
}

/** 설정의 "메타데이터 AI 초안" 한 줄: 연결된 모델이 새 데이터의 설명 초안을 쓸지. 바로 저장된다. */
export function MetadataDraftEntry({ enabled, connection, copy, disabled, onChange }: {
  enabled: boolean;
  connection: LlmConnectionState;
  copy: Copy;
  disabled: boolean;
  onChange: (enabled: boolean) => void;
}) {
  const summary = !enabled ? copy.metadataDraftOff : activeProvider(connection) ? copy.metadataDraftOn : copy.metadataDraftOnNoModel;
  return (
    <div className="setting-switch-entry">
      <strong id="metadata-draft-label">{copy.metadataDraft}</strong>
      <span id="metadata-draft-summary" className="model-connection-entry-summary">{summary}</span>
      <Switch labelledBy="metadata-draft-label" describedBy="metadata-draft-summary" checked={enabled} disabled={disabled} onChange={onChange} />
    </div>
  );
}

/** 모델 연결 팝업: 아래 설정 영역을 대화상자 안에 보인다. */
export function ModelConnectionDialog({ connection, locale, copy, onStateChange, onClose }: {
  connection: LlmConnectionState;
  locale: AppLocale;
  copy: Copy;
  onStateChange: (state: WorkspaceState) => void;
  onClose: () => void;
}) {
  return (
    <Dialog title={copy.modelConnection} closeLabel={copy.close} size="md" onClose={onClose}>
      <ModelConnectionSettings connection={connection} locale={locale} copy={copy} onStateChange={onStateChange} />
    </Dialog>
  );
}

/**
 * 모델 연결 설정 영역(모델 연결 팝업의 내용): 연결 방식(API key / ChatGPT 플랜). ChatGPT 플랜이면 `ChatgptPlanSettings`를 보인다.
 * API key 방식은 API마다 한 줄(GPT API, Claude API, 이후 provider), 사용 중인 API의 모델 목록.
 * 줄마다 key(마지막 네 글자만, 없으면 "등록 안 됨")와 "사용 중" 표시, 단추 [연결 확인] [삭제] [이 API 사용](등록됐고 쓰지 않는 줄에만),
 * key 붙여넣기 칸(없으면 "등록하고 연결 확인", 있으면 "키 재등록하고 연결 확인")이 있다(2026-12-01·12-02 사용자 요청).
 * 재등록과 삭제는 예/아니요 확인을 거친다.
 * 저장하면 그 API의 연결을 바로 확인하고, 그 API에서 고른 모델이 없거나 쓸 수 없으면 추천(기본, 없으면 목록 첫) 모델을 고른다.
 * 어떤 key도 없으면 첫 설정 안내를 보인다. 오류는 원인별 제목과 할 일 한 줄로 보인다.
 */
export function ModelConnectionSettings({ connection, locale, copy, onStateChange }: {
  connection: LlmConnectionState;
  locale: AppLocale;
  copy: Copy;
  onStateChange: (state: WorkspaceState) => void;
}) {
  const [busy, setBusy] = useState<Busy>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  // 연결 확인이 성공한 뒤 다음 동작까지 보인다.
  const [verified, setVerified] = useState<string[] | null>(null);
  const [confirmingDelete, setConfirmingDelete] = useState<LlmProvider | null>(null);

  const providers = providerStates(connection);
  const active = activeProvider(connection);
  const activeState = providers.find((state) => state.provider === active) ?? null;
  const isBusy = busy !== null;

  const errorSentence = useErrorSentence();
  const run = async (kind: BusyKind, provider: LlmProvider | null, failureTitle: string, action: () => Promise<WorkspaceState>): Promise<WorkspaceState | null> => {
    setBusy({ kind, provider });
    setFailure(null);
    // 연결 확인 성공 안내는 다음 동작까지만 보인다(확인 흐름은 끝난 뒤 다시 정한다).
    setVerified(null);
    try {
      const state = await action();
      onStateChange(state);
      return state;
    } catch (error) {
      // 알려진 실패는 자기 제목과 할 일을 받고, backend 텍스트는 세부로 남는다(ui-foundation §8).
      setFailure(describeLlmFailure(copy, errorSentence, failureTitle, getErrorMessage(error)));
      return null;
    } finally {
      setBusy(null);
    }
  };

  /** 그 API의 연결을 확인하고, 고른 모델이 그 key의 목록에 없으면 추천(기본) 모델을 고른다. */
  const check = async (provider: LlmProvider) => {
    const state = await run("check", provider, copy.gptConnectionCheckFailed, () => desktop.verifyLlmConnection(provider));
    if (!state) return;
    const checked = providerStates(state.preferences.llmConnection).find((item) => item.provider === provider);
    if (!checked) return;
    const lines = [`${providerLabel(copy, provider)} · ${copy.gptConnectionVerified(checked.models.length)}`];
    const usable = checked.model !== null && checked.models.some((option) => option.id === checked.model);
    const recommended = checked.models.find((option) => option.verified) ?? checked.models[0];
    if (!usable && recommended) {
      const picked = await run("model", provider, copy.gptModelSelectFailed, () => desktop.selectLlmModel(recommended.id, provider));
      if (picked) lines.push(copy.gptModelRecommended(recommended.id));
    }
    setVerified(lines);
  };

  const saveKey = async (provider: LlmProvider, pasted: string) => {
    // 저장하면 바로 연결을 확인한다(따로 "연결 확인"을 누르지 않아도 되게).
    if (await run("save", provider, copy.gptApiKeySaveFailed, () => desktop.saveLlmApiKey(pasted, provider))) await check(provider);
  };

  const deleteKey = async (provider: LlmProvider) => {
    if (await run("delete", provider, copy.gptApiKeyDeleteFailed, () => desktop.deleteLlmApiKey(provider))) setConfirmingDelete(null);
  };

  const changeMethod = (method: LlmAuthMethod) => {
    if (method === connection.authMethod) return;
    void run("method", null, copy.actionFailed, () => desktop.selectLlmAuthMethod(method));
  };

  const firstTime = !providers.some((state) => state.apiKeyRegistered);
  const deleting = providers.find((state) => state.provider === confirmingDelete) ?? null;

  return (
    <section className="model-connection" aria-label={copy.modelConnection}>
      <label htmlFor="llm-auth-method">{copy.modelConnectionMethod}</label>
      <SelectInput id="llm-auth-method" value={connection.authMethod} disabled={isBusy}
        onChange={(event) => changeMethod(event.target.value as LlmAuthMethod)}>
        {connection.authMethods.map((option) => (
          <option key={option.method} value={option.method} disabled={!option.available}>
            {option.method === "API_KEY" ? copy.modelConnectionApiKey : copy.modelConnectionChatgptPlan}
          </option>
        ))}
      </SelectInput>

      {connection.authMethod === "CHATGPT_PLAN" ? (
        <ChatgptPlanSettings connection={connection} locale={locale} copy={copy} disabled={isBusy} onStateChange={onStateChange} />
      ) : (
        <>
        {firstTime && (
          <ol className="model-connection-setup" aria-label={copy.gptSetupTitle}>
            <li>
              <strong>{copy.gptSetupStep1}</strong>
              <span className="model-connection-hint">{copy.gptSetupStep1Hint}</span>
            </li>
            <li><strong>{copy.gptSetupStep2}</strong></li>
            <li><span className="model-connection-hint">{copy.gptSetupStep3}</span></li>
          </ol>
        )}

        <div className="model-connection-providers" role="list">
          {providers.map((state) => (
            <ProviderRow key={state.provider} state={state} inUse={state.provider === active} copy={copy} busy={busy}
              onSave={(pasted) => void saveKey(state.provider, pasted)}
              onCheck={() => void check(state.provider)}
              onDelete={() => { setFailure(null); setConfirmingDelete(state.provider); }}
              onUse={() => void run("use", state.provider, copy.llmUseFailed, () => desktop.selectLlmProvider(state.provider))} />
          ))}
        </div>

        {activeState ? (
          <LlmModelSelect model={activeState.model} models={activeState.models} modelsCheckedAt={activeState.modelsCheckedAt} locale={locale} copy={copy} disabled={isBusy}
            words={{ notCheckedHint: copy.gptModelsDefaultHint, emptyTitle: copy.gptModelsEmpty, emptyDetail: copy.gptModelsEmptyDetail }}
            onSelect={(model) => void run("model", activeState.provider, copy.gptModelSelectFailed, () => desktop.selectLlmModel(model, activeState.provider))} />
        ) : (
          !firstTime && <p className="model-connection-hint model-connection-wide">{copy.llmNoActive}</p>
        )}
        <p className="model-connection-hint model-connection-wide">{copy.gptApiKeyHint}</p>
        </>
      )}

      {verified && (
        <div className="model-connection-notice">
          <InlineNotice tone="success" title={verified[0]} detail={verified.length > 1 ? verified.slice(1).join(" ") : undefined} role="status" />
        </div>
      )}
      {failure && (
        <div className="model-connection-notice">
          <InlineNotice tone="danger" title={failure.title} detail={failure.detail} />
        </div>
      )}
      {deleting && (
        <ConfirmDialog
          title={copy.llmKeyDeleteTitle(providerLabel(copy, deleting.provider))}
          subject={deleting.apiKeyHint ? copy.gptApiKeyRegistered(deleting.apiKeyHint) : providerLabel(copy, deleting.provider)}
          confirmLabel={copy.yes}
          cancelLabel={copy.no}
          closeLabel={copy.close}
          busy={busy?.kind === "delete"}
          error={busy === null && failure ? `${failure.title}: ${failure.detail}` : null}
          onConfirm={() => void deleteKey(deleting.provider)}
          onCancel={() => setConfirmingDelete(null)}
        >
          {copy.llmKeyDeleteBody}
        </ConfirmDialog>
      )}
    </section>
  );
}

/**
 * API 한 줄: 이름, key(마지막 네 글자 또는 "등록 안 됨"), "사용 중", [연결 확인] [삭제] [이 API 사용], key 붙여넣기 칸.
 * 이미 key가 있으면 새 key는 "기존 key를 지우고 새로 등록할지" 예/아니요로 확인한 뒤에만 보낸다. 아니요면 칸에 그대로 둔다.
 */
function ProviderRow({ state, inUse, copy, busy, onSave, onCheck, onDelete, onUse }: {
  state: LlmProviderConnection;
  inUse: boolean;
  copy: Copy;
  busy: Busy;
  onSave: (pasted: string) => void;
  onCheck: () => void;
  onDelete: () => void;
  onUse: () => void;
}) {
  const [apiKey, setApiKey] = useState("");
  const [confirmingReplace, setConfirmingReplace] = useState(false);
  const label = providerLabel(copy, state.provider);
  const inputId = `llm-api-key-${state.provider.toLowerCase()}`;
  const isBusy = busy !== null;
  const mine = busy?.provider === state.provider;
  const send = () => {
    setConfirmingReplace(false);
    if (!apiKey.trim() || isBusy) return;
    const pasted = apiKey;
    // 붙여 넣은 키는 보낸 뒤 저장 성공 여부와 상관없이 즉시 컴포넌트 상태를 떠난다.
    setApiKey("");
    onSave(pasted);
  };
  const save = () => {
    if (!apiKey.trim() || isBusy) return;
    if (state.apiKeyRegistered) setConfirmingReplace(true);
    else send();
  };
  return (
    <div className="model-connection-provider" role="listitem" aria-label={label}>
      <div className="model-connection-provider-head">
        <strong>{label}</strong>
        <span className="model-connection-key-state">
          {state.apiKeyRegistered && state.apiKeyHint ? copy.gptApiKeyRegistered(state.apiKeyHint) : copy.llmKeyNotRegistered}
        </span>
        {inUse && <Badge tone="success">{copy.llmInUse}</Badge>}
        {state.apiKeyRegistered && (
          <span className="model-connection-provider-actions">
            <Button variant="secondary" disabled={isBusy} onClick={onCheck}>
              {mine && busy?.kind === "check" ? copy.gptApiKeyChecking : copy.gptApiKeyCheck}
            </Button>
            <Button variant="ghost" disabled={isBusy} onClick={onDelete}>{copy.gptApiKeyDelete}</Button>
            {!inUse && <Button variant="primary" disabled={isBusy} onClick={onUse}>{copy.llmUseThis}</Button>}
          </span>
        )}
      </div>
      <div className="model-connection-key">
        <label className="sr-only" htmlFor={inputId}>{copy.llmKeyInputLabel(label)}</label>
        <TextInput id={inputId} type="password" autoComplete="off" spellCheck={false} value={apiKey} disabled={isBusy}
          placeholder={state.apiKeyRegistered ? copy.gptApiKeyReplacePlaceholder : copy.gptApiKeyPlaceholder}
          onChange={(event) => setApiKey(event.target.value)}
          onKeyDown={(event) => { if (event.key === "Enter" && !event.nativeEvent.isComposing) save(); }} />
        <Button variant={state.apiKeyRegistered ? "secondary" : "primary"} disabled={isBusy || !apiKey.trim()} onClick={save}>
          {state.apiKeyRegistered ? copy.gptApiKeyReregisterAndCheck : copy.gptApiKeyRegisterAndCheck}
        </Button>
      </div>
      {confirmingReplace && (
        <ConfirmDialog
          title={copy.llmKeyReplaceTitle(label)}
          subject={state.apiKeyHint ? copy.gptApiKeyRegistered(state.apiKeyHint) : label}
          confirmLabel={copy.yes}
          cancelLabel={copy.no}
          closeLabel={copy.close}
          danger={false}
          onConfirm={send}
          onCancel={() => setConfirmingReplace(false)}
        >
          {copy.llmKeyReplaceBody}
        </ConfirmDialog>
      )}
    </div>
  );
}
