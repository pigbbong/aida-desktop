import { useEffect, useRef, useState } from "react";
import { Badge, Button, ConfirmDialog, focusIsLost, InlineNotice, TextInput } from "../../components/ui";
import { desktop } from "../../lib/desktop";
import { useErrorSentence } from "../../lib/errorMessages";
import type { AppLocale, ChatgptSignInStart, LlmConnectionState, WorkspaceState } from "../../types/domain";
import type { Copy } from "./i18n";
import { classifyLlmConnectionError, describeLlmFailure } from "./llmConnectionErrors";
import { LlmModelSelect } from "./LlmModelSelect";
import { activeProvider, providerLabel } from "./llmProviders";
import { getErrorMessage } from "./workspaceUtils";

type PlanBusy = "signIn" | "check" | "model" | "signOut" | "usage" | "use";
type Notice = { tone: "success" | "danger"; title: string; detail?: string };

/**
 * 모델 연결의 "ChatGPT 플랜" 방식(2026-12-23 사용자 요청): ChatGPT 구독 계정으로 로그인해 API key 없이 그 플랜으로 분석한다.
 * - 로그인 전: 설명과 [ChatGPT로 로그인]. 누르면 기본 브라우저가 OpenAI 로그인 화면을 열고, 이 화면은 로그인이 끝날 때까지 기다린다
 *   (주소 복사와 로그인 취소를 둔다. 브라우저가 열리지 않았으면 주소를 복사해 열라고 알린다). 창을 닫으면 기다리던 로그인을 멈춘다.
 * - 로그인 뒤: 계정(email), [연결 확인] [사용량 관리] [로그아웃](예/아니요 확인), 플랜이 내놓은 모델 목록.
 *   "사용 중"은 분석 provider가 실제로 OpenAI(플랜)일 때만이다. 다른 API(Claude 등)를 쓰거나 아무것도 쓰지 않으면 그렇다고 알리고
 *   [이 플랜 사용]을 둔다(방식만 고른다고 provider가 바뀌지 않는다: backend `select_llm_auth_method`).
 * - 로그인이 더는 유효하지 않다는 실패를 받으면 backend 상태를 다시 읽는다(갱신 실패로 backend가 로그인을 지웠을 수 있다).
 * token과 비밀번호는 화면에 오지 않는다. API key 방식으로 저절로 바뀌지 않는다.
 */
export function ChatgptPlanSettings({ connection, locale, copy, disabled, onStateChange }: {
  connection: LlmConnectionState;
  locale: AppLocale;
  copy: Copy;
  disabled: boolean;
  onStateChange: (state: WorkspaceState) => void;
}) {
  const plan = connection.chatgptPlan ?? null;
  const signedIn = plan?.signedIn === true;
  const active = activeProvider(connection);
  const inUse = signedIn && active === "OPENAI";
  const [busy, setBusy] = useState<PlanBusy | null>(null);
  const [waiting, setWaiting] = useState<ChatgptSignInStart | null>(null);
  const [copied, setCopied] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [confirmingSignOut, setConfirmingSignOut] = useState(false);
  // 사용자가 멈춘 로그인은 실패로 알리지 않는다. 창이 닫히면 진행 중인 로그인을 멈춘다.
  const canceled = useRef(false);
  const signingIn = useRef(false);
  useEffect(() => () => {
    if (signingIn.current) {
      canceled.current = true;
      void desktop.cancelChatgptSignIn();
    }
  }, []);

  // 누른 버튼이 사라져 focus가 문서 처음으로 떨어지면 키보드 사용자가 길을 잃는다. 기다리는 동안은 [주소 복사]로,
  // 취소·실패로 로그인 전 화면에 돌아오면 [ChatGPT로 로그인]으로 옮긴다. 사용자가 이미 다른 곳으로 옮긴 focus는 건드리지 않는다.
  const signInButton = useRef<HTMLButtonElement>(null);
  const copyButton = useRef<HTMLButtonElement>(null);
  const inSignInFlow = useRef(false);
  const signInFlow = busy === "signIn" || waiting !== null;
  useEffect(() => {
    // 창이 포커스를 잠시 맡고 있어도(누른 버튼이 사라짐) 잃은 것이다(focusIsLost).
    const focusLost = focusIsLost();
    if (waiting && focusLost) copyButton.current?.focus();
    else if (!signInFlow && inSignInFlow.current && focusLost) signInButton.current?.focus();
    inSignInFlow.current = signInFlow;
  }, [waiting, signInFlow]);

  const sentence = useErrorSentence();
  const isBusy = disabled || busy !== null;
  const failed = (title: string, error: unknown) => {
    const message = getErrorMessage(error);
    setNotice({ tone: "danger", ...describeLlmFailure(copy, sentence, title, message) });
    // 로그인이 끝났다는 실패면 화면이 예전 계정을 보이지 않게 backend 상태를 다시 읽는다. 일시 오류는 로그인을 그대로 둔다.
    if (classifyLlmConnectionError(message) === "signInRequired") {
      desktop.bootstrap().then(onStateChange, () => undefined);
    }
  };

  const act = async (kind: PlanBusy, failureTitle: string, action: () => Promise<WorkspaceState>): Promise<WorkspaceState | null> => {
    setBusy(kind);
    setNotice(null);
    try {
      const state = await action();
      onStateChange(state);
      return state;
    } catch (error) {
      failed(failureTitle, error);
      return null;
    } finally {
      setBusy(null);
    }
  };

  /** 모델 목록을 확인했으면 그 수를, 아니면 로그인만 알린다. */
  const planSummary = (state: WorkspaceState, title: (count: number) => string) => {
    const checked = state.preferences.llmConnection.chatgptPlan;
    return checked?.modelsCheckedAt ? title(checked.models.length) : copy.chatgptAccountUnknown;
  };

  const signIn = async () => {
    setBusy("signIn");
    setNotice(null);
    setCopied(false);
    canceled.current = false;
    signingIn.current = true;
    try {
      setWaiting(await desktop.beginChatgptSignIn());
      const state = await desktop.finishChatgptSignIn();
      onStateChange(state);
      setNotice({ tone: "success", title: planSummary(state, copy.chatgptSignedIn) });
    } catch (error) {
      if (!canceled.current) failed(copy.chatgptSignInFailed, error);
    } finally {
      signingIn.current = false;
      setWaiting(null);
      setBusy(null);
    }
  };

  const cancelSignIn = () => {
    canceled.current = true;
    void desktop.cancelChatgptSignIn();
  };

  const copyAddress = async () => {
    if (!waiting) return;
    try {
      await navigator.clipboard.writeText(waiting.authorizeUrl);
      setCopied(true);
    } catch {
      // 복사하지 못하면 주소 칸에서 직접 고를 수 있다.
      setCopied(false);
    }
  };

  const check = async () => {
    const state = await act("check", copy.gptConnectionCheckFailed, () => desktop.verifyChatgptConnection());
    if (state) setNotice({ tone: "success", title: planSummary(state, copy.chatgptVerified) });
  };

  const openUsage = async () => {
    setBusy("usage");
    setNotice(null);
    try {
      await desktop.openChatgptUsage();
    } catch (error) {
      failed(copy.chatgptUsageFailed, error);
    } finally {
      setBusy(null);
    }
  };

  const signOut = async () => {
    if (await act("signOut", copy.chatgptSignOutFailed, () => desktop.signOutChatgpt())) setConfirmingSignOut(false);
  };

  const notices = notice && (
    <div className="model-connection-notice">
      <InlineNotice tone={notice.tone} title={notice.title} detail={notice.detail} role={notice.tone === "success" ? "status" : undefined} />
    </div>
  );

  if (!signedIn) {
    return (
      <>
        <div className="model-connection-providers" role="list">
          <div className="model-connection-provider" role="listitem" aria-label={copy.chatgptPlanLabel}>
            <div className="model-connection-provider-head">
              <strong>{copy.chatgptPlanLabel}</strong>
              <span className="model-connection-key-state">{copy.modelConnectionNotSet}</span>
              {!waiting && (
                <span className="model-connection-provider-actions">
                  <Button ref={signInButton} variant="primary" disabled={isBusy} onClick={() => void signIn()}>{copy.chatgptSignIn}</Button>
                </span>
              )}
            </div>
            <p className="model-connection-provider-note">{copy.chatgptPlanIntro}</p>
            {waiting && (
              <>
                <InlineNotice tone={waiting.browserOpened ? "info" : "warning"} title={copy.chatgptSigningInTitle}
                  detail={waiting.browserOpened ? copy.chatgptSigningInDetail : `${copy.chatgptBrowserNotOpened} ${copy.chatgptSigningInDetail}`} role="status" />
                <div className="model-connection-key">
                  <label htmlFor="chatgpt-sign-in-address">{copy.chatgptSignInAddress}</label>
                  <TextInput id="chatgpt-sign-in-address" readOnly spellCheck={false} value={waiting.authorizeUrl}
                    onFocus={(event) => event.currentTarget.select()} />
                  <Button ref={copyButton} variant="secondary" onClick={() => void copyAddress()}>{copied ? copy.chatgptAddressCopied : copy.chatgptCopyAddress}</Button>
                  <Button variant="ghost" onClick={cancelSignIn}>{copy.chatgptCancelSignIn}</Button>
                </div>
              </>
            )}
          </div>
        </div>
        <p className="model-connection-hint model-connection-wide">{copy.chatgptPlanHint}</p>
        {notices}
      </>
    );
  }

  return (
    <>
      <div className="model-connection-providers" role="list">
        <div className="model-connection-provider" role="listitem" aria-label={copy.chatgptPlanLabel}>
          <div className="model-connection-provider-head">
            <strong>{copy.chatgptPlanLabel}</strong>
            <span className="model-connection-key-state">{plan?.email ?? copy.chatgptAccountUnknown}</span>
            {inUse && <Badge tone="success">{copy.llmInUse}</Badge>}
            <span className="model-connection-provider-actions">
              <Button variant="secondary" disabled={isBusy} onClick={() => void check()}>
                {busy === "check" ? copy.gptApiKeyChecking : copy.gptApiKeyCheck}
              </Button>
              <Button variant="secondary" disabled={isBusy} onClick={() => void openUsage()}>{copy.chatgptUsage}</Button>
              <Button variant="ghost" disabled={isBusy} onClick={() => { setNotice(null); setConfirmingSignOut(true); }}>{copy.chatgptSignOut}</Button>
              {!inUse && (
                <Button variant="primary" disabled={isBusy}
                  onClick={() => void act("use", copy.llmUseFailed, () => desktop.selectLlmProvider("OPENAI"))}>{copy.chatgptUseThis}</Button>
              )}
            </span>
          </div>
          {!inUse && (
            <p className="model-connection-provider-note">
              {active ? copy.chatgptOtherInUse(providerLabel(copy, active)) : copy.chatgptNoneInUse}
            </p>
          )}
        </div>
      </div>
      <LlmModelSelect model={plan?.model ?? null} models={plan?.models ?? []} modelsCheckedAt={plan?.modelsCheckedAt ?? null} locale={locale} copy={copy} disabled={isBusy}
        words={{ notCheckedHint: copy.chatgptModelsNotChecked, emptyTitle: copy.chatgptModelsEmpty, emptyDetail: copy.chatgptModelsEmptyDetail }}
        onSelect={(model) => void act("model", copy.gptModelSelectFailed, () => desktop.selectChatgptModel(model))} />
      <p className="model-connection-hint model-connection-wide">{copy.chatgptPlanHint}</p>
      {!confirmingSignOut && notices}
      {confirmingSignOut && (
        <ConfirmDialog
          title={copy.chatgptSignOutTitle}
          subject={plan?.email ?? copy.chatgptPlanLabel}
          confirmLabel={copy.yes}
          cancelLabel={copy.no}
          closeLabel={copy.close}
          busy={busy === "signOut"}
          error={busy === null && notice?.tone === "danger" ? `${notice.title}: ${notice.detail ?? ""}` : null}
          onConfirm={() => void signOut()}
          onCancel={() => setConfirmingSignOut(false)}
        >
          {copy.chatgptSignOutBody}{" "}
          {/* 로그아웃은 ChatGPT 로그인만 지운다(backend `clear_chatgpt_sign_in`). 다른 provider를 쓰고 있으면 그대로 그 provider로 분석한다. */}
          {inUse ? copy.chatgptSignOutPlanInUse : active ? copy.chatgptSignOutKeepsOther(providerLabel(copy, active)) : copy.chatgptSignOutNoneInUse}
        </ConfirmDialog>
      )}
    </>
  );
}
