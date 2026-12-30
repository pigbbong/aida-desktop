import { useEffect, useRef, useState, type FormEvent } from "react";
import { Button, ChevronRight, ChoiceGroup, ConfirmDialog, Dialog, DialogActions, DialogError, focusIsLost, InlineNotice } from "../../components/ui";
import { desktop, type CloudCredentialKind, type CloudProvider } from "../../lib/desktop";
import type { ShownError } from "../../lib/errorMessages";
import type { SavedCloudAccount, WorkspaceState } from "../../types/domain";
import { cloudProviders } from "./CloudConnectionForm";
import type { Copy } from "./i18n";
import { PickerRow } from "./PickerRow";
import { caughtError } from "./workspaceUtils";


/** 계정을 화면에 보일 이름: 서비스 계정의 이메일, 이 PC의 gcloud 로그인은 그 이름. */
export function cloudAccountLabel(copy: Copy, account: SavedCloudAccount): string {
  return account.account ?? copy.cloudLocalLogin;
}

/** 계정의 로그인 방식 한 줄. */
export function cloudAccountMethod(copy: Copy, kind: CloudCredentialKind): string {
  return kind === "SERVICE_ACCOUNT_KEY" ? copy.cloudAccountKeyMethod : copy.cloudAccountLocalMethod;
}

/** 설정 창의 "클라우드 계정" 줄: 저장된 계정 수. 누르면 클라우드 계정 팝업을 연다. */
export function CloudAccountsEntry({ accounts, copy, onOpen }: { accounts: readonly SavedCloudAccount[]; copy: Copy; onOpen: () => void }) {
  return (
    <button type="button" className="model-connection-entry" aria-haspopup="dialog" onClick={onOpen}>
      <strong>{copy.cloudAccounts}</strong>
      <span className="model-connection-entry-summary">{copy.cloudAccountsSummary(accounts.length)}</span>
      <ChevronRight aria-hidden="true" />
    </button>
  );
}

type Busy = { kind: "add" | "replace" | "remove"; accountId: string | null } | null;
type Notice = { tone: "success"; title: string } | null;

/**
 * 클라우드 계정 팝업(설정 > 클라우드 계정, 2026-12-23 사용자 요청). 한 번 로그인한 계정을 여러 프로젝트가 함께 쓴다.
 * 클라우드마다 저장된 계정과 그 계정을 쓰는 프로젝트를 보이고, 계정 추가·키 바꾸기·지우기를 한다. 지금 보이는 클라우드는
 * `cloudProviders`(Google Cloud)뿐이며, 클라우드가 늘면 그 목록과 로그인 방식만 더한다. 키 내용은 화면에 오지 않는다(경로만 넘긴다).
 */
export function CloudAccountsDialog({ accounts, copy, onStateChange, onClose }: {
  accounts: readonly SavedCloudAccount[];
  copy: Copy;
  onStateChange: (state: WorkspaceState) => void;
  onClose: () => void;
}) {
  const [adding, setAdding] = useState<CloudProvider | null>(null);
  const [removing, setRemoving] = useState<SavedCloudAccount | null>(null);
  const [busy, setBusy] = useState<Busy>(null);
  const [notice, setNotice] = useState<Notice>(null);
  const [error, setError] = useState<ShownError | null>(null);
  const isBusy = busy !== null;
  const addButtons = useRef(new Map<CloudProvider, HTMLButtonElement>());
  const replaceButtons = useRef(new Map<string, HTMLButtonElement>());
  const sections = useRef(new Map<CloudProvider, HTMLElement>());
  // 작업이 끝난 뒤 focus를 둘 곳(ui-foundation §6). 누른 자리가 사라지거나(추가 폼·지운 계정) 진행 중에 꺼져 focus가 창 밖으로
  // 떨어졌을 때만 옮긴다: 그 사이 사용자가 다른 곳으로 옮겼으면 건드리지 않는다.
  const pendingFocus = useRef<(() => HTMLElement | null | undefined) | null>(null);
  const [focusRequest, setFocusRequest] = useState(0);
  const requestFocus = (target: () => HTMLElement | null | undefined) => {
    pendingFocus.current = target;
    setFocusRequest((count) => count + 1);
  };
  useEffect(() => {
    const target = pendingFocus.current;
    if (!target || busy) return;
    pendingFocus.current = null;
    if (focusIsLost()) target()?.focus();
  }, [focusRequest, busy]);
  // 그 클라우드의 "계정 추가" 단추. 추가 폼이 펼쳐져 있으면(단추가 없음) 입력을 그대로 두고 폼의 고른 방식으로.
  const focusAdd = (provider: CloudProvider) => requestFocus(() => addButtons.current.get(provider)
    ?? sections.current.get(provider)?.querySelector<HTMLElement>(".cloud-account-add-form input[type=radio]:checked"));

  const act = async (next: Exclude<Busy, null>, action: () => Promise<WorkspaceState>, done: string): Promise<boolean> => {
    setBusy(next);
    setNotice(null);
    setError(null);
    try {
      onStateChange(await action());
      setNotice({ tone: "success", title: done });
      return true;
    } catch (actionError) {
      setError(caughtError(actionError));
      return false;
    } finally {
      setBusy(null);
    }
  };

  const replaceKey = async (account: SavedCloudAccount) => {
    setNotice(null);
    setError(null);
    let path: string | null;
    try {
      path = await desktop.pickCloudKeyFile();
    } catch (pickerError) {
      setError(caughtError(pickerError));
      return;
    }
    if (!path) return;
    const keyFile = path;
    requestFocus(() => replaceButtons.current.get(account.id));
    await act({ kind: "replace", accountId: account.id }, () => desktop.replaceCloudAccountKey(account.id, keyFile), copy.cloudAccountKeyReplaced);
  };

  const remove = async (account: SavedCloudAccount) => {
    if (await act({ kind: "remove", accountId: account.id }, () => desktop.removeCloudAccount(account.id), copy.cloudAccountRemoved)) {
      // 지운 계정의 줄은 없어지므로 그 클라우드의 추가 단추(추가 폼이 펼쳐져 있으면 폼)로.
      focusAdd(account.provider);
      setRemoving(null);
    } else {
      // 거절되면 질문은 그대로다: 다시 누를 수 있게 확인 단추로.
      requestFocus(() => [...document.querySelectorAll<HTMLElement>("[role=dialog] [data-autofocus]")].pop());
    }
  };

  return (
    <Dialog title={copy.cloudAccounts} closeLabel={copy.close} size="md" busy={isBusy} onClose={onClose}>
      <div className="cloud-accounts">
        <p className="cloud-accounts-intro">{copy.cloudAccountsIntro}</p>
        {cloudProviders.map((provider) => {
          const name = copy.cloudProviderShortNames[provider] ?? provider;
          const own = accounts.filter((account) => account.provider === provider);
          return (
            <section key={provider} className="cloud-accounts-provider" aria-label={name}
              ref={(node) => { if (node) sections.current.set(provider, node); else sections.current.delete(provider); }}>
              <h3>{name}</h3>
              {own.length === 0 ? <p className="cloud-accounts-empty">{copy.cloudAccountsEmpty(name)}</p> : (
                <ul className="cloud-accounts-list">
                  {own.map((account) => {
                    const inUse = account.projects.length > 0;
                    const label = cloudAccountLabel(copy, account);
                    return (
                      <li key={account.id} className="cloud-account" aria-label={label}>
                        <div className="cloud-account-head">
                          <strong className="cloud-account-name">{label}</strong>
                          <span className="cloud-account-meta">{cloudAccountMethod(copy, account.credentialKind)}</span>
                          <span className="cloud-account-actions">
                            {account.credentialKind === "SERVICE_ACCOUNT_KEY" && (
                              <Button ref={(node) => { if (node) replaceButtons.current.set(account.id, node); else replaceButtons.current.delete(account.id); }}
                                variant="secondary" disabled={isBusy} onClick={() => void replaceKey(account)}>
                                {busy?.kind === "replace" && busy.accountId === account.id ? copy.cloudAccountReplacingKey : copy.cloudAccountReplaceKey}
                              </Button>
                            )}
                            <Button variant="ghost" disabled={isBusy || inUse} onClick={() => { setNotice(null); setError(null); setRemoving(account); }}>
                              {copy.cloudAccountRemove}
                            </Button>
                          </span>
                        </div>
                        <p className="cloud-account-projects">
                          {inUse ? copy.cloudAccountUsedBy(account.projects.map((project) => project.name).join(", ")) : copy.cloudAccountUnused}
                        </p>
                        {inUse && <p className="cloud-account-hint">{copy.cloudAccountInUseHint}</p>}
                      </li>
                    );
                  })}
                </ul>
              )}
              {adding === provider ? (
                <CloudAccountAddForm provider={provider} copy={copy} busy={busy?.kind === "add"} disabled={isBusy}
                  onCancel={() => { focusAdd(provider); setAdding(null); setError(null); }}
                  onSave={async (signIn) => {
                    if (await act({ kind: "add", accountId: null }, () => desktop.saveCloudAccount(signIn), copy.cloudAccountSaved)) {
                      focusAdd(provider);
                      setAdding(null);
                    }
                  }} />
              ) : (
                <div className="cloud-accounts-add">
                  <Button ref={(node) => { if (node) addButtons.current.set(provider, node); else addButtons.current.delete(provider); }}
                    variant="secondary" disabled={isBusy} onClick={() => { setNotice(null); setError(null); setAdding(provider); }}>
                    {copy.cloudAccountAdd(name)}
                  </Button>
                </div>
              )}
            </section>
          );
        })}
        {notice && !removing && <InlineNotice tone={notice.tone} title={notice.title} role="status" />}
        {!removing && <DialogError message={error} />}
      </div>
      {removing && (
        <ConfirmDialog
          title={copy.cloudAccountRemoveTitle}
          subject={cloudAccountLabel(copy, removing)}
          confirmLabel={copy.cloudAccountRemove}
          cancelLabel={copy.cancel}
          closeLabel={copy.close}
          busy={busy?.kind === "remove"}
          error={error}
          onConfirm={() => void remove(removing)}
          onCancel={() => { setRemoving(null); setError(null); }}
        >
          {removing.credentialKind === "SERVICE_ACCOUNT_KEY" ? copy.cloudAccountRemoveKeyBody : copy.cloudAccountRemoveLocalBody}
        </ConfirmDialog>
      )}
    </Dialog>
  );
}

/**
 * 계정 추가: 로그인 방식(키 파일 / 이 PC의 gcloud 로그인)을 고르고 저장한다. desktop이 그 로그인으로 먼저 확인한다.
 * 이 PC의 로그인이 없으면 그 선택지에 안내를 보이고 추가하지 않는다.
 */
function CloudAccountAddForm({ provider, copy, busy, disabled, onCancel, onSave }: {
  provider: CloudProvider;
  copy: Copy;
  busy: boolean;
  disabled: boolean;
  onCancel: () => void;
  onSave: (signIn: { provider: CloudProvider; credentialKind: CloudCredentialKind; keyFile?: string }) => Promise<void>;
}) {
  const [credentialKind, setCredentialKind] = useState<CloudCredentialKind>("SERVICE_ACCOUNT_KEY");
  const [keyFile, setKeyFile] = useState("");
  const [localLogin, setLocalLogin] = useState<boolean | null>(null);
  const [pickError, setPickError] = useState<ShownError | null>(null);
  const form = useRef<HTMLFormElement>(null);
  const submitButton = useRef<HTMLButtonElement>(null);
  const wasBusy = useRef(false);

  useEffect(() => {
    let current = true;
    desktop.detectLocalCloudLogin()
      .then((login) => { if (current) setLocalLogin(login.available); })
      .catch(() => { if (current) setLocalLogin(false); });
    return () => { current = false; };
  }, []);

  // 열면 첫 선택지로 focus를 옮긴다(키보드로 바로 고를 수 있게).
  useEffect(() => {
    form.current?.querySelector<HTMLInputElement>("input[type=radio]:checked")?.focus();
  }, []);

  // 저장이 실패하면 폼은 그대로다: 진행 중에 꺼진 추가 단추에서 focus가 떨어졌으면 그 단추로 돌린다.
  useEffect(() => {
    if (busy) { wasBusy.current = true; return; }
    if (!wasBusy.current) return;
    wasBusy.current = false;
    if (focusIsLost()) submitButton.current?.focus();
  }, [busy]);

  const chooseKeyFile = async () => {
    setPickError(null);
    try {
      const path = await desktop.pickCloudKeyFile();
      if (path) setKeyFile(path);
    } catch (pickerError) {
      setPickError(caughtError(pickerError));
    }
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    void onSave(credentialKind === "SERVICE_ACCOUNT_KEY" ? { provider, credentialKind, keyFile } : { provider, credentialKind });
  };

  const canSave = credentialKind === "SERVICE_ACCOUNT_KEY" ? keyFile.trim() !== "" : localLogin === true;
  return (
    <form ref={form} className="cloud-account-add-form" autoComplete="off" onSubmit={submit}>
      <ChoiceGroup<CloudCredentialKind>
        legend={copy.cloudSignInMethod}
        name={`cloud-account-sign-in-${provider}`}
        value={credentialKind}
        disabled={disabled}
        onChange={setCredentialKind}
        options={[
          { value: "SERVICE_ACCOUNT_KEY", title: copy.cloudServiceAccountKey, description: copy.cloudServiceAccountKeyDescription },
          { value: "LOCAL_GCLOUD_LOGIN", title: copy.cloudLocalLogin, description: copy.cloudLocalLoginDescription },
        ]}
      />
      {credentialKind === "SERVICE_ACCOUNT_KEY" ? (
        <PickerRow path={keyFile} emptyLabel={copy.cloudNoKeyFile} buttonLabel={keyFile ? copy.changeLocalFile : copy.cloudChooseKeyFile}
          label={copy.cloudKeyFile} disabled={disabled} onChoose={() => void chooseKeyFile()} />
      ) : localLogin === false && <InlineNotice tone="warning" title={copy.cloudLocalLoginMissing} />}
      <DialogError message={pickError} />
      <DialogActions>
        <Button variant="secondary" disabled={disabled} onClick={onCancel}>{copy.cancel}</Button>
        <Button ref={submitButton} type="submit" variant="primary" disabled={disabled || !canSave}>{busy ? copy.cloudAccountSaving : copy.cloudAccountSave}</Button>
      </DialogActions>
    </form>
  );
}
