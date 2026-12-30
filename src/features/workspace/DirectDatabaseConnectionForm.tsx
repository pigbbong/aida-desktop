import { useState, type FormEvent, type MouseEvent } from "react";
import type { Copy } from "./i18n";
import { desktop, type DatabaseTableName, type DirectDatabaseConnectionConfig, type DirectDatabaseProvider } from "../../lib/desktop";
import type { WorkspaceState } from "../../types/domain";
import { caughtError } from "./workspaceUtils";
import { Button, DialogActions, DialogError, InlineNotice, SelectInput, TextInput } from "../../components/ui";
import { DatabaseTableChoice, tableKey } from "./DatabaseTableChoice";
import { WrittenError, type ShownError } from "../../lib/errorMessages";

type Props = {
  copy: Copy;
  /** 데이터 추가 대화상자에서 먼저 고른 데이터베이스 종류(ODBC도 같은 선택을 쓴다). 바뀌면 대화상자가 폼을 새로 만든다. */
  provider: DirectDatabaseProvider;
  onAdded: (state: WorkspaceState) => void;
  onClose: () => void;
  onBusyChange: (isBusy: boolean) => void;
  /** 프로젝트에 이미 있는 이 데이터베이스의 테이블(프로젝트는 데이터베이스 하나만 쓴다). 다시 연결하면 체크·잠금으로 보이고 다시 더하지 않는다. */
  addedTables: readonly DatabaseTableName[];
};

const providerDefaults: Record<DirectDatabaseProvider, { port: number; sslMode: string }> = {
  POSTGRESQL: { port: 5432, sslMode: "prefer" },
  SQLSERVER: { port: 1433, sslMode: "required" },
  MYSQL: { port: 3306, sslMode: "required" },
  MARIADB: { port: 3306, sslMode: "required" },
};

export const directProviders: DirectDatabaseProvider[] = ["POSTGRESQL", "SQLSERVER", "MYSQL", "MARIADB"];

/** SQL Server는 Windows 인증서 저장소로 검증하므로 CA 파일을 받지 않는다. */
const acceptsCaCertificate = (provider: DirectDatabaseProvider) => provider !== "SQLSERVER";

const tlsModes: Record<DirectDatabaseProvider, string[]> = {
  POSTGRESQL: ["disable", "allow", "prefer", "require", "verify-ca", "verify-full"],
  SQLSERVER: ["required", "trust_server_certificate"],
  MYSQL: ["disabled", "required", "verify_ca", "verify_identity"],
  MARIADB: ["disabled", "required", "verify_ca", "verify_identity"],
};

function initialConfig(provider: DirectDatabaseProvider): DirectDatabaseConnectionConfig {
  return {
    provider,
    host: "",
    port: providerDefaults[provider].port,
    database: "",
    username: "",
    sslMode: providerDefaults[provider].sslMode,
  };
}

export function DirectDatabaseConnectionForm({ copy, provider, onAdded, onClose, onBusyChange, addedTables }: Props) {
  const [config, setConfig] = useState(() => initialConfig(provider));
  const [password, setPassword] = useState("");
  const [isBusy, setIsBusy] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [error, setError] = useState<ShownError | null>(null);
  // 연결해 찾은 테이블 목록(있으면 고르는 화면)과 새로 더할 테이블. 처음 연결하면 모두 고른 상태로, 다시 연결하면
  // 이미 추가한 테이블은 체크·잠금으로 두고 나머지는 고르지 않은 상태로 시작한다(지난번 고른 그대로).
  // 다시 연결인지는 프로젝트에 직접 연결한 테이블이 있는지로 정한다(프로젝트는 데이터베이스 하나만 쓴다). 이번 목록과 겹치는지와는
  // 따로다: 이미 추가한 테이블이 지워졌거나 권한이 바뀌어 목록에 하나도 없어도 다시 연결이다.
  const [tables, setTables] = useState<DatabaseTableName[] | null>(null);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const reconnecting = addedTables.length > 0;

  const updateConfig = (next: DirectDatabaseConnectionConfig) => {
    setConfig(next);
    setPassword("");
    setStatusMessage(null);
    setError(null);
  };

  const testConnection = async (event: MouseEvent<HTMLButtonElement>) => {
    const form = event.currentTarget.form;
    if (!form?.reportValidity()) return;
    setIsBusy(true);
    onBusyChange(true);
    setError(null);
    setStatusMessage(copy.databaseTestingConnection);
    try {
      const result = await desktop.testDirectDatabaseConnection({ connection: config, password });
      if (!result.connected) throw new WrittenError(copy.databaseConnectionNotEstablished);
      setStatusMessage(copy.databaseConnectionSucceeded);
    } catch (connectionError) {
      setStatusMessage(null);
      setError(caughtError(connectionError));
    } finally {
      setIsBusy(false);
      onBusyChange(false);
    }
  };

  // 첫 제출은 테이블 목록을 가져오고(아무것도 저장하지 않는다), 목록 화면의 제출이 고른 테이블만 더한다.
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!event.currentTarget.reportValidity()) return;
    const request = { connection: config, password };
    setIsBusy(true);
    onBusyChange(true);
    setError(null);
    setStatusMessage(tables ? copy.databaseAddingTables : copy.databaseDiscoveringTables);
    try {
      if (tables) {
        const chosen = tables.filter((name) => selected.has(tableKey(name)))
          .map(({ catalog, schema, table }) => ({ catalog, schema, table }));
        const state = await desktop.addDirectDatabaseSources(request, chosen);
        setPassword("");
        onAdded(state);
      } else {
        const discovery = await desktop.discoverDirectDatabaseSources(request);
        setTables(discovery.tables);
        setSelected(new Set(reconnecting ? [] : discovery.tables.map(tableKey)));
        setStatusMessage(null);
      }
    } catch (connectionError) {
      setStatusMessage(null);
      setError(caughtError(connectionError));
    } finally {
      setIsBusy(false);
      onBusyChange(false);
    }
  };

  // CA 파일은 서버 검증 방식만 바꾸므로 입력한 비밀번호는 유지한다.
  const changeCaCertificate = (path: string) => {
    setConfig({ ...config, caCertificatePath: path.trim() ? path : undefined });
    setStatusMessage(null);
    setError(null);
  };

  const browseCaCertificate = async () => {
    try {
      const path = await desktop.pickCertificateFile();
      if (path) changeCaCertificate(path);
    } catch (pickerError) {
      setError(caughtError(pickerError));
    }
  };

  const fieldProps = { autoComplete: "off", disabled: isBusy };
  if (tables) {
    return (
      <DatabaseTableChoice copy={copy} tables={tables} addedTables={addedTables} selected={selected} isBusy={isBusy} error={error}
        onSelectedChange={setSelected}
        onCancel={() => { setPassword(""); onClose(); }}
        onBack={() => { setTables(null); setStatusMessage(null); setError(null); }}
        onSubmit={(event) => void submit(event)} />
    );
  }
  return (
    <form autoComplete="off" onSubmit={(event) => void submit(event)}>
      <div className="form-grid">
        <label htmlFor="direct-database-host">{copy.directDatabaseHost}</label>
        <TextInput id="direct-database-host" data-autofocus {...fieldProps} required maxLength={255} value={config.host}
          onChange={(event) => updateConfig({ ...config, host: event.target.value })} />
        <label htmlFor="direct-database-port">{copy.directDatabasePort}</label>
        <TextInput id="direct-database-port" type="number" inputMode="numeric" min={1} max={65535} required value={config.port} disabled={isBusy}
          onChange={(event) => updateConfig({ ...config, port: Number(event.target.value) })} />
        <label htmlFor="direct-database-name">{copy.directDatabaseName}</label>
        <TextInput id="direct-database-name" {...fieldProps} required maxLength={255} value={config.database}
          onChange={(event) => updateConfig({ ...config, database: event.target.value })} />
        <label htmlFor="direct-database-username">{copy.directDatabaseUsername}</label>
        <TextInput id="direct-database-username" {...fieldProps} required maxLength={255} value={config.username}
          onChange={(event) => updateConfig({ ...config, username: event.target.value })} />
        <label htmlFor="direct-database-password">{copy.directDatabasePassword}</label>
        <TextInput id="direct-database-password" type="password" {...fieldProps} required value={password}
          onChange={(event) => {
            setPassword(event.target.value);
            setStatusMessage(null);
            setError(null);
          }} />
        <label htmlFor="direct-database-tls">{copy.directDatabaseTls}</label>
        {/* TLS 모드 값은 드라이버 자신의 옵션 이름이다. */}
        <SelectInput id="direct-database-tls" value={config.sslMode} disabled={isBusy}
          onChange={(event) => updateConfig({ ...config, sslMode: event.target.value })}>
          {tlsModes[config.provider].map((mode) => <option key={mode} value={mode}>{mode}</option>)}
        </SelectInput>
        {acceptsCaCertificate(config.provider) && (
          <>
            <label htmlFor="direct-database-ca">{copy.directDatabaseCaCertificate}</label>
            <div className="form-inline-field">
              <TextInput id="direct-database-ca" {...fieldProps} maxLength={1024} value={config.caCertificatePath ?? ""}
                placeholder={copy.directDatabaseCaCertificatePlaceholder}
                onChange={(event) => changeCaCertificate(event.target.value)} />
              <Button variant="secondary" disabled={isBusy} onClick={() => void browseCaCertificate()}>{copy.directDatabaseCaCertificateBrowse}</Button>
            </div>
          </>
        )}
      </div>

      {config.provider === "SQLSERVER" && config.sslMode === "trust_server_certificate" && (
        <InlineNotice tone="info" title={copy.directDatabaseTrustCertificateNote} />
      )}
      {(config.provider === "MYSQL" || config.provider === "MARIADB") && config.sslMode === "required" && (
        <InlineNotice tone="info" title={copy.directDatabaseUnverifiedTlsNote} />
      )}
      {acceptsCaCertificate(config.provider) && <p className="ui-field-hint">{copy.directDatabaseCaCertificateHint}</p>}
      <p className="ui-field-hint">{copy.directDatabaseCredentialNote}</p>
      {config.provider === "SQLSERVER" && <p className="ui-field-hint">{copy.directDatabaseSqlServerDriverNote}</p>}
      <p className="ui-field-hint">{copy.directDatabaseChooseTables}</p>
      {statusMessage && <InlineNotice tone={statusMessage === copy.databaseConnectionSucceeded ? "success" : "info"} title={statusMessage} role="status" />}
      <DialogError message={error} />

      <DialogActions>
        <Button variant="secondary" disabled={isBusy} onClick={() => { setPassword(""); onClose(); }}>{copy.cancel}</Button>
        <Button variant="secondary" disabled={isBusy} onClick={(event) => void testConnection(event)}>
          {isBusy && statusMessage === copy.databaseTestingConnection ? copy.databaseTestingConnection : copy.databaseTestConnection}
        </Button>
        <Button type="submit" variant="primary" disabled={isBusy}>
          {isBusy && statusMessage === copy.databaseDiscoveringTables ? copy.databaseDiscoveringTables : copy.databaseConnectAndAddTables}
        </Button>
      </DialogActions>
    </form>
  );
}
