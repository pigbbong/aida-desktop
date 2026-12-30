import { useRef, useState, type FormEvent, type MouseEvent } from "react";
import type { Copy } from "./i18n";
import { desktop, type MongoConnectionConfig, type MongoConnectionMode, type MongoTlsMode, type NosqlCollection, type NosqlConnectionRequest } from "../../lib/desktop";
import type { AppLocale, WorkspaceState } from "../../types/domain";
import { caughtError } from "./workspaceUtils";
import { Button, DialogActions, DialogError, InlineNotice, SegmentedControl, SelectInput, TextInput, useFocusOnShow } from "../../components/ui";
import { MongoCollectionChoice } from "./MongoCollectionChoice";
import type { ShownError } from "../../lib/errorMessages";

type Props = {
  copy: Copy;
  locale: AppLocale;
  onAdded: (state: WorkspaceState) => void;
  onClose: () => void;
  onBusyChange: (isBusy: boolean) => void;
  /** 프로젝트에 이미 있는 컬렉션(프로젝트는 데이터베이스 하나만 쓴다). 다시 연결하면 체크·잠금으로 보이고 다시 더하지 않는다. */
  addedCollections: readonly string[];
};

const tlsModes: MongoTlsMode[] = ["DISABLED", "REQUIRED", "TRUST_SERVER_CERTIFICATE"];
const DEFAULT_PORT = 27017;

function initialConfig(): MongoConnectionConfig {
  return { mode: "STANDARD", host: "", port: DEFAULT_PORT, database: "", username: "", authSource: "", tlsMode: "DISABLED" };
}

/**
 * MongoDB 연결(NoSQL 프로젝트의 데이터 추가). 호스트·포트 또는 mongodb+srv 주소, 데이터베이스, 계정, TLS를 받고,
 * 연결 테스트는 서버 버전과 이 계정의 쓰기 권한을 알려 준다(쓰기 권한이 있으면 읽기 전용 계정을 권한다).
 * 첫 제출은 컬렉션 목록만 가져오고(문서를 읽지 않는다), 목록 화면의 제출이 고른 컬렉션의 구조를 읽어 더한다.
 * 비밀번호는 요청에만 담겨 desktop이 Windows 자격 증명 관리자에 둔다.
 */
export function MongoConnectionForm({ copy, locale, onAdded, onClose, onBusyChange, addedCollections }: Props) {
  const text = copy.mongo;
  const [config, setConfig] = useState(initialConfig);
  const [password, setPassword] = useState("");
  const [isBusy, setIsBusy] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [writeAccess, setWriteAccess] = useState(false);
  const [error, setError] = useState<ShownError | null>(null);
  const [collections, setCollections] = useState<NosqlCollection[] | null>(null);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const reconnecting = addedCollections.length > 0;
  // 컬렉션 고르기에서 [뒤로]를 누르면 누른 단추가 사라진다: 연결 양식이 다시 나타날 때 포커스를 양식으로(ui-foundation §6).
  const formRef = useRef<HTMLFormElement>(null);
  useFocusOnShow(formRef, collections === null);

  const clearStatus = () => {
    setStatusMessage(null);
    setWriteAccess(false);
    setError(null);
  };
  // 주소·계정이 바뀌면 입력한 비밀번호는 다른 연결의 것일 수 있어 지운다(RDB 연결 화면과 같다).
  const updateConfig = (next: MongoConnectionConfig) => {
    setConfig(next);
    setPassword("");
    clearStatus();
  };
  const changeMode = (mode: MongoConnectionMode) => updateConfig(mode === "SRV"
    ? { ...config, mode, port: undefined, tlsMode: config.tlsMode === "DISABLED" ? "REQUIRED" : config.tlsMode }
    : { ...config, mode, port: DEFAULT_PORT });

  const request = (): NosqlConnectionRequest => ({ provider: "MONGODB", connection: config, password });

  const run = async (busyMessage: string, work: () => Promise<void>) => {
    setIsBusy(true);
    onBusyChange(true);
    setError(null);
    setWriteAccess(false);
    setStatusMessage(busyMessage);
    try {
      await work();
    } catch (connectionError) {
      setStatusMessage(null);
      setError(caughtError(connectionError));
    } finally {
      setIsBusy(false);
      onBusyChange(false);
    }
  };

  const testConnection = (event: MouseEvent<HTMLButtonElement>) => {
    if (!event.currentTarget.form?.reportValidity()) return;
    void run(copy.databaseTestingConnection, async () => {
      const result = await desktop.testNosqlConnection(request());
      setStatusMessage(text.testSucceeded(result.serverVersion, result.collectionCount));
      setWriteAccess(result.writeAccess);
    });
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!event.currentTarget.reportValidity()) return;
    if (collections) {
      // 다시 연결하며 새 컬렉션을 고르지 않으면 이미 추가한 컬렉션을 보내 연결 설정·비밀번호만 갱신한다(backend는 컬렉션이 하나 이상 있어야 한다).
      const listed = collections.map((collection) => collection.name);
      const chosen = selected.size > 0 ? [...selected] : addedCollections.filter((name) => listed.includes(name));
      void run(text.adding, async () => {
        const state = await desktop.addNosqlSources(request(), chosen);
        setPassword("");
        onAdded(state);
      });
      return;
    }
    void run(text.discovering, async () => {
      const discovery = await desktop.discoverNosqlCollections(request());
      setCollections(discovery.collections);
      const added = new Set(addedCollections);
      setSelected(new Set(reconnecting ? [] : discovery.collections.map((collection) => collection.name).filter((name) => !added.has(name))));
      setStatusMessage(null);
    });
  };

  if (collections) {
    return (
      <MongoCollectionChoice copy={copy} locale={locale} collections={collections} addedCollections={addedCollections} selected={selected} isBusy={isBusy}
        busyMessage={statusMessage} error={error} onSelectedChange={setSelected}
        onCancel={() => { setPassword(""); onClose(); }}
        onBack={() => { setCollections(null); clearStatus(); }}
        onSubmit={submit} />
    );
  }

  const fieldProps = { autoComplete: "off", disabled: isBusy };
  const isSrv = config.mode === "SRV";
  const succeeded = statusMessage !== null && !isBusy;
  return (
    <form ref={formRef} autoComplete="off" onSubmit={submit}>
      <SegmentedControl<MongoConnectionMode>
        legend={text.connectionMode}
        name="mongo-connection-mode"
        value={config.mode}
        disabled={isBusy}
        onChange={changeMode}
        options={[{ value: "STANDARD", label: text.modeStandard }, { value: "SRV", label: text.modeSrv }]}
      />
      <div className="form-grid">
        <label htmlFor="mongo-host">{isSrv ? text.srvHost : text.host}</label>
        <TextInput id="mongo-host" data-autofocus {...fieldProps} required maxLength={255} value={config.host}
          placeholder={isSrv ? "cluster0.example.mongodb.net" : "localhost"}
          onChange={(event) => updateConfig({ ...config, host: event.target.value })} />
        {!isSrv && (
          <>
            <label htmlFor="mongo-port">{copy.directDatabasePort}</label>
            <TextInput id="mongo-port" type="number" inputMode="numeric" min={1} max={65535} required value={config.port ?? DEFAULT_PORT} disabled={isBusy}
              onChange={(event) => updateConfig({ ...config, port: Number(event.target.value) })} />
          </>
        )}
        <label htmlFor="mongo-database">{copy.directDatabaseName}</label>
        <TextInput id="mongo-database" {...fieldProps} required maxLength={64} value={config.database}
          onChange={(event) => updateConfig({ ...config, database: event.target.value })} />
        <label htmlFor="mongo-username">{text.usernameOptional}</label>
        <TextInput id="mongo-username" {...fieldProps} maxLength={255} value={config.username}
          onChange={(event) => updateConfig({ ...config, username: event.target.value })} />
        <label htmlFor="mongo-password">{copy.directDatabasePassword}</label>
        <TextInput id="mongo-password" type="password" {...fieldProps} required={config.username.trim() !== ""} value={password}
          onChange={(event) => {
            setPassword(event.target.value);
            clearStatus();
          }} />
        <label htmlFor="mongo-auth-source">{text.authSource}</label>
        <TextInput id="mongo-auth-source" {...fieldProps} maxLength={64} value={config.authSource} placeholder="admin"
          onChange={(event) => updateConfig({ ...config, authSource: event.target.value })} />
        <label htmlFor="mongo-tls">{text.tls}</label>
        <SelectInput id="mongo-tls" value={config.tlsMode} disabled={isBusy}
          onChange={(event) => updateConfig({ ...config, tlsMode: event.target.value as MongoTlsMode })}>
          {tlsModes.filter((mode) => !isSrv || mode !== "DISABLED").map((mode) => <option key={mode} value={mode}>{text.tlsModes[mode]}</option>)}
        </SelectInput>
      </div>

      {isSrv && <p className="ui-field-hint">{text.srvHostHint} {text.srvNeedsTls}</p>}
      {config.tlsMode === "TRUST_SERVER_CERTIFICATE" && <InlineNotice tone="info" title={text.trustNote} />}
      <p className="ui-field-hint">{text.passwordHint} {text.authSourceHint}</p>
      <p className="ui-field-hint">{copy.directDatabaseCredentialNote}</p>
      <p className="ui-field-hint">{text.chooseCollections}</p>
      {statusMessage && <InlineNotice tone={succeeded ? "success" : "info"} title={statusMessage} role="status" />}
      {succeeded && writeAccess && <InlineNotice tone="warning" title={text.writeAccessWarning} />}
      <DialogError message={error} />

      <DialogActions>
        <Button variant="secondary" disabled={isBusy} onClick={() => { setPassword(""); onClose(); }}>{copy.cancel}</Button>
        <Button variant="secondary" disabled={isBusy} onClick={testConnection}>
          {isBusy && statusMessage === copy.databaseTestingConnection ? copy.databaseTestingConnection : copy.databaseTestConnection}
        </Button>
        <Button type="submit" variant="primary" disabled={isBusy}>
          {isBusy && statusMessage === text.discovering ? text.discovering : text.connectAndChoose}
        </Button>
      </DialogActions>
    </form>
  );
}
