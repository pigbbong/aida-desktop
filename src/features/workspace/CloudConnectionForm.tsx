import { useEffect, useRef, useState, type FormEvent } from "react";
import type { Copy } from "./i18n";
import {
  desktop, type CloudAccount, type CloudConnectionRequest, type CloudCredentialKind, type CloudProvider, type CloudSignIn, type DatabaseTableName,
} from "../../lib/desktop";
import type { SavedCloudAccount, WorkspaceState } from "../../types/domain";
import { caughtError } from "./workspaceUtils";
import { Button, ChoiceGroup, DialogActions, DialogError, Field, InlineNotice, SelectInput } from "../../components/ui";
import { DatabaseTableChoice, tableKey } from "./DatabaseTableChoice";
import { PickerRow } from "./PickerRow";
import type { ShownError } from "../../lib/errorMessages";
import { cloudAccountLabel, cloudAccountMethod } from "./CloudAccountsSettings";

type Props = {
  copy: Copy;
  /** Cloud 프로젝트에 이미 있는 BigQuery 테이블(다시 연결하면 체크·잠금으로 보이고 다시 더하지 않는다). */
  addedTables: readonly DatabaseTableName[];
  /** 저장된 클라우드 계정(설정 > 클라우드 계정). 있으면 키 파일 없이 그 계정으로 로그인할 수 있다. */
  savedAccounts: readonly SavedCloudAccount[];
  onAdded: (state: WorkspaceState) => void;
  /** 테이블 추가가 실패한 뒤 다시 읽은 상태(창은 그대로 둔다). 계정은 테이블보다 먼저 저장되므로 실패해도 바뀌었을 수 있다. */
  onStateRefresh: (state: WorkspaceState) => void;
  onClose: () => void;
  onBusyChange: (isBusy: boolean) => void;
};

/** 고를 수 있는 클라우드. 늘릴 때는 여기에 더하고 그 클라우드의 로그인·데이터 고르기를 붙인다. */
export const cloudProviders: CloudProvider[] = ["GOOGLE_CLOUD"];

const MB = 1024 * 1024;
const GB = 1024 * MB;
/** 질문 하나가 BigQuery에서 읽을 수 있는 데이터 상한의 선택지(desktop·sidecar 허용 범위 10MB-10TB 안). 기본 1GB. */
export const queryLimits: ReadonlyArray<{ bytes: number; label: string }> = [
  { bytes: 100 * MB, label: "100 MB" },
  { bytes: GB, label: "1 GB" },
  { bytes: 10 * GB, label: "10 GB" },
  { bytes: 100 * GB, label: "100 GB" },
  { bytes: 1024 * GB, label: "1 TB" },
];
const DEFAULT_QUERY_LIMIT = GB;

/** 로그인 고르기: 저장된 계정, 또는 새 로그인(키 파일 / 이 PC의 gcloud 로그인). */
type SignInChoice = "SAVED" | CloudCredentialKind;

/**
 * Cloud 연결: 클라우드 고르기 → 로그인(저장된 계정, 키 파일 또는 이 PC의 gcloud 로그인) → 프로젝트·조회량 상한 → 테이블 고르기.
 * 저장된 계정이 있으면 그것이 먼저 골라져 있고 키 파일을 다시 고르지 않는다(desktop이 계정의 키를 읽는다). 새로 로그인하면
 * 테이블을 더할 때 그 계정이 저장된다. 키 내용은 화면에 오지 않는다(경로만 넘기고 desktop이 읽는다). 로그인을 바꾸면 확인한 계정과 목록을 버린다.
 */
export function CloudConnectionForm({ copy, addedTables, savedAccounts, onAdded, onStateRefresh, onClose, onBusyChange }: Props) {
  const [provider, setProvider] = useState<CloudProvider>("GOOGLE_CLOUD");
  const accountsOf = (cloud: CloudProvider) => savedAccounts.filter((account) => account.provider === cloud);
  const [choice, setChoice] = useState<SignInChoice>(() => accountsOf("GOOGLE_CLOUD").length > 0 ? "SAVED" : "SERVICE_ACCOUNT_KEY");
  const [accountId, setAccountId] = useState(() => accountsOf("GOOGLE_CLOUD")[0]?.id ?? "");
  const [keyFile, setKeyFile] = useState("");
  const [localLogin, setLocalLogin] = useState<boolean | null>(null);
  const [account, setAccount] = useState<CloudAccount | null>(null);
  const [projectId, setProjectId] = useState("");
  const [maxBytesBilled, setMaxBytesBilled] = useState(DEFAULT_QUERY_LIMIT);
  const [tables, setTables] = useState<DatabaseTableName[] | null>(null);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [isBusy, setIsBusy] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [error, setError] = useState<ShownError | null>(null);
  const reconnecting = addedTables.length > 0;
  // "로그인 바꾸기"를 누른 버튼은 로그인 단계로 바뀌며 사라지므로, 그 단계의 골라진 로그인 방식으로 focus를 옮긴다.
  const signInForm = useRef<HTMLFormElement>(null);
  const [focusSignIn, setFocusSignIn] = useState(false);
  useEffect(() => {
    if (!focusSignIn || account) return;
    setFocusSignIn(false);
    signInForm.current?.querySelector<HTMLInputElement>("input[type=radio]:checked")?.focus();
  }, [focusSignIn, account]);

  // 이 PC의 gcloud 로그인이 있는지(파일만 본다). 없으면 그 선택지에 안내를 보인다.
  useEffect(() => {
    let current = true;
    desktop.detectLocalCloudLogin()
      .then((login) => { if (current) setLocalLogin(login.available); })
      .catch(() => { if (current) setLocalLogin(false); });
    return () => { current = false; };
  }, []);

  // 저장된 계정 목록은 창이 열린 동안에도 바뀐다(테이블 추가가 실패한 뒤 다시 읽은 상태, 다른 곳에서 지운 계정).
  // 고른 계정이 목록에 남아 있으면 그대로, 없으면 첫 계정을 쓰고, 계정이 하나도 없으면 "저장된 계정"을 고를 수 없다.
  const providerAccounts = accountsOf(provider);
  const savedAccount = providerAccounts.find((account) => account.id === accountId) ?? providerAccounts[0] ?? null;
  const signInChoice: SignInChoice = choice === "SAVED" && savedAccount === null ? "SERVICE_ACCOUNT_KEY" : choice;
  const signIn = (): CloudSignIn => {
    if (signInChoice === "SAVED" && savedAccount) {
      return { provider, credentialKind: savedAccount.credentialKind, accountId: savedAccount.id };
    }
    return signInChoice === "LOCAL_GCLOUD_LOGIN" ? { provider, credentialKind: signInChoice } : { provider, credentialKind: "SERVICE_ACCOUNT_KEY", keyFile };
  };
  const request = (): CloudConnectionRequest => ({ signIn: signIn(), projectId, maxBytesBilled });

  const run = async (status: string, action: () => Promise<void>) => {
    setIsBusy(true);
    onBusyChange(true);
    setError(null);
    setStatusMessage(status);
    try {
      await action();
      setStatusMessage(null);
    } catch (actionError) {
      setStatusMessage(null);
      setError(caughtError(actionError));
    } finally {
      setIsBusy(false);
      onBusyChange(false);
    }
  };

  const resetSignIn = () => {
    setAccount(null);
    setProjectId("");
    setTables(null);
    setStatusMessage(null);
    setError(null);
  };

  const chooseKeyFile = async () => {
    try {
      const path = await desktop.pickCloudKeyFile();
      if (path) {
        setKeyFile(path);
        resetSignIn();
      }
    } catch (pickerError) {
      setError(caughtError(pickerError));
    }
  };

  const checkAccount = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    void run(copy.cloudCheckingAccount, async () => {
      const found = await desktop.checkCloudAccount(signIn());
      setAccount(found);
      setProjectId(found.projects[0]?.id ?? "");
    });
  };

  const discover = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    void run(copy.databaseDiscoveringTables, async () => {
      const discovery = await desktop.discoverCloudSources(request());
      setTables(discovery.tables);
      setSelected(new Set(reconnecting ? [] : discovery.tables.map(tableKey)));
    });
  };

  const add = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const chosen = (tables ?? []).filter((name) => selected.has(tableKey(name)))
      .map(({ catalog, schema, table }) => ({ catalog, schema, table }));
    void run(copy.databaseAddingTables, async () => {
      try {
        onAdded(await desktop.addCloudSources(request(), chosen));
      } catch (addError) {
        // desktop은 확인한 로그인을 계정으로 저장(또는 같은 계정의 키를 갱신)한 뒤 테이블을 더한다: 테이블에서 실패해도 저장된 계정은
        // 바뀌었을 수 있으므로 상태를 다시 읽어 설정의 계정 목록과 맞춘다. 다시 읽지 못해도 보일 오류는 테이블 추가의 것이다.
        await desktop.bootstrap().then(onStateRefresh, () => undefined);
        throw addError;
      }
    });
  };

  if (tables) {
    return (
      <DatabaseTableChoice copy={copy} tables={tables} addedTables={addedTables} selected={selected} isBusy={isBusy} error={error}
        onSelectedChange={setSelected} onCancel={onClose}
        onBack={() => { setTables(null); setError(null); }}
        onSubmit={add} />
    );
  }

  const status = statusMessage && <InlineNotice tone="info" title={statusMessage} role="status" />;
  const cancel = <Button variant="secondary" disabled={isBusy} onClick={onClose}>{copy.cancel}</Button>;

  // 두 단계의 폼은 key로 구분한다: 같은 자리의 요소를 재사용하면 "로그인 바꾸기" 버튼이 클릭 처리 중에 "로그인"(submit)이 되어
  // 클릭의 기본 동작으로 로그인 폼이 바로 제출된다(같은 로그인으로 되돌아감).
  if (account) {
    return (
      <form key="account" autoComplete="off" onSubmit={discover}>
        <InlineNotice tone="success" title={account.account ? copy.cloudSignedInAs(account.account) : copy.cloudSignedIn} role="status" />
        {account.projects.length === 0 ? <InlineNotice tone="warning" title={copy.cloudNoProjects} /> : (
          <div className="form-grid">
            <label htmlFor="cloud-project">{copy.cloudProject}</label>
            <SelectInput id="cloud-project" data-autofocus value={projectId} disabled={isBusy} onChange={(event) => setProjectId(event.target.value)}>
              {account.projects.map((project) => (
                <option key={project.id} value={project.id}>{project.name === project.id ? project.id : `${project.name} (${project.id})`}</option>
              ))}
            </SelectInput>
            <label htmlFor="cloud-query-limit">{copy.cloudQueryLimit}</label>
            <SelectInput id="cloud-query-limit" value={maxBytesBilled} disabled={isBusy} onChange={(event) => setMaxBytesBilled(Number(event.target.value))}>
              {queryLimits.map((limit) => <option key={limit.bytes} value={limit.bytes}>{limit.label}</option>)}
            </SelectInput>
          </div>
        )}
        <p className="ui-field-hint">{copy.cloudQueryLimitHint}</p>
        {status}
        <DialogError message={error} />
        <DialogActions>
          {cancel}
          <Button variant="secondary" disabled={isBusy} onClick={() => { resetSignIn(); setFocusSignIn(true); }}>{copy.cloudChangeSignIn}</Button>
          <Button type="submit" variant="primary" disabled={isBusy || !projectId}>
            {isBusy ? copy.databaseDiscoveringTables : copy.cloudChooseTables}
          </Button>
        </DialogActions>
      </form>
    );
  }

  const canSignIn = signInChoice === "SAVED" ? savedAccount !== null : signInChoice === "SERVICE_ACCOUNT_KEY" ? keyFile.trim() !== "" : localLogin === true;
  return (
    <form key="sign-in" ref={signInForm} autoComplete="off" onSubmit={checkAccount}>
      <Field label={copy.cloudProvider} htmlFor="cloud-provider">
        <SelectInput id="cloud-provider" value={provider} disabled={isBusy} onChange={(event) => {
          const next = event.target.value as CloudProvider;
          setProvider(next);
          setChoice(accountsOf(next).length > 0 ? "SAVED" : "SERVICE_ACCOUNT_KEY");
          setAccountId(accountsOf(next)[0]?.id ?? "");
          resetSignIn();
        }}>
          {cloudProviders.map((item) => <option key={item} value={item}>{copy.cloudProviderNames[item]}</option>)}
        </SelectInput>
      </Field>
      <ChoiceGroup<SignInChoice>
        legend={copy.cloudSignInMethod}
        name="cloud-sign-in"
        value={signInChoice}
        disabled={isBusy}
        onChange={(next) => { setChoice(next); resetSignIn(); }}
        options={[
          ...(providerAccounts.length > 0
            ? [{ value: "SAVED" as const, title: copy.cloudSavedAccount, description: copy.cloudSavedAccountDescription }]
            : []),
          { value: "SERVICE_ACCOUNT_KEY", title: copy.cloudServiceAccountKey, description: copy.cloudServiceAccountKeyDescription },
          { value: "LOCAL_GCLOUD_LOGIN", title: copy.cloudLocalLogin, description: copy.cloudLocalLoginDescription },
        ]}
      />
      {signInChoice === "SAVED" ? (
        <Field label={copy.cloudSavedAccountLabel} htmlFor="cloud-saved-account">
          <SelectInput id="cloud-saved-account" value={savedAccount?.id ?? ""} disabled={isBusy} onChange={(event) => { setAccountId(event.target.value); resetSignIn(); }}>
            {providerAccounts.map((account) => (
              <option key={account.id} value={account.id}>{`${cloudAccountLabel(copy, account)} · ${cloudAccountMethod(copy, account.credentialKind)}`}</option>
            ))}
          </SelectInput>
        </Field>
      ) : signInChoice === "SERVICE_ACCOUNT_KEY" ? (
        <>
          <PickerRow path={keyFile} emptyLabel={copy.cloudNoKeyFile} buttonLabel={keyFile ? copy.changeLocalFile : copy.cloudChooseKeyFile}
            label={copy.cloudKeyFile} disabled={isBusy} onChoose={() => void chooseKeyFile()} />
          <p className="ui-field-hint">{copy.cloudCredentialNote}</p>
        </>
      ) : localLogin === false && <InlineNotice tone="warning" title={copy.cloudLocalLoginMissing} />}
      {status}
      <DialogError message={error} />
      <DialogActions>
        {cancel}
        <Button type="submit" variant="primary" disabled={isBusy || !canSignIn}>
          {isBusy ? copy.cloudCheckingAccount : copy.cloudCheckAccount}
        </Button>
      </DialogActions>
    </form>
  );
}
