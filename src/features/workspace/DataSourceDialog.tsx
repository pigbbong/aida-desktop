import { useState, type FormEvent } from "react";
import type { ConfiguredOdbcDataSource, DatabaseTableName, DirectDatabaseProvider } from "../../lib/desktop";
import {
  Button, ChoiceGroup, Dialog, DialogActions, DialogError, Disclosure, Field, InlineNotice, SegmentedControl, SelectInput, TextInput,
} from "../../components/ui";
import type { AppLocale, DataSourceUpdateMode, SavedCloudAccount, TextEncoding, WorkspaceState } from "../../types/domain";
import type { ColumnMetadataCopy, Copy } from "./i18n";
import { textEncodingLabel, textEncodings, type DataSourceDialogMode } from "./workspaceUtils";
import { DirectDatabaseConnectionForm, directProviders } from "./DirectDatabaseConnectionForm";
import { CloudConnectionForm } from "./CloudConnectionForm";
import { MongoConnectionForm } from "./MongoConnectionForm";
import { PickerRow } from "./PickerRow";
import type { ShownError } from "../../lib/errorMessages";

type Props = {
  mode: DataSourceDialogMode;
  address: string;
  updateMode: DataSourceUpdateMode;
  textEncoding: TextEncoding;
  databaseDsn: string;
  odbcDataSources: ConfiguredOdbcDataSource[];
  /** 프로젝트가 이미 연결한 데이터베이스의 종류. 있으면 그 종류로 고정한다(프로젝트는 데이터베이스 하나를 분석한다). */
  projectProvider: DirectDatabaseProvider | null;
  /** 프로젝트에 직접 연결로 이미 추가한 테이블. 같은 데이터베이스에 다시 연결할 때 표시한다. */
  projectTables: readonly DatabaseTableName[];
  /** Cloud 프로젝트에 이미 추가한 BigQuery 테이블. 같은 Google Cloud 프로젝트에 다시 연결할 때 표시한다. */
  projectCloudTables: readonly DatabaseTableName[];
  /** NoSQL 프로젝트에 이미 추가한 MongoDB 컬렉션. 같은 데이터베이스에 다시 연결할 때 표시한다. */
  projectCollections: readonly string[];
  /** 저장된 클라우드 계정(Cloud 연결에서 키 파일 없이 고를 수 있다). */
  savedCloudAccounts: readonly SavedCloudAccount[];
  error: ShownError | null;
  isSaving: boolean;
  copy: Copy;
  locale: AppLocale;
  columnMetadataCopy: ColumnMetadataCopy;
  onAddressChange: (address: string) => void;
  onUpdateModeChange: (mode: DataSourceUpdateMode) => void;
  onTextEncodingChange: (encoding: TextEncoding) => void;
  onDatabaseDsnChange: (dsn: string) => void;
  onChooseFile: () => void;
  onClose: () => void;
  onSubmitFile: (event: FormEvent<HTMLFormElement>) => void;
  onSubmitDatabase: (event: FormEvent<HTMLFormElement>, provider: DirectDatabaseProvider) => void;
  onDirectDatabaseAdded: (state: WorkspaceState) => void;
  /** 창을 닫지 않고 상태만 바꾼다(Cloud 테이블 추가가 실패한 뒤 저장된 계정을 맞출 때). */
  onStateRefresh: (state: WorkspaceState) => void;
};

/**
 * 데이터 추가: 종류 전환 하나, 선택기 하나, 종류마다 주요 동작 하나.
 * 선택적 가져오기 설정은 대화상자를 짧게 유지하려고 접어 둔다(ui-foundation §8).
 */
export function DataSourceDialog({
  mode, address, updateMode, textEncoding, databaseDsn, odbcDataSources, projectProvider, projectTables, projectCloudTables, projectCollections, savedCloudAccounts, error, isSaving, copy, locale, columnMetadataCopy,
  onAddressChange, onUpdateModeChange, onTextEncodingChange, onDatabaseDsnChange, onChooseFile,
  onClose, onSubmitFile, onSubmitDatabase, onDirectDatabaseAdded, onStateRefresh,
}: Props) {
  const [databaseMethod, setDatabaseMethod] = useState<"direct" | "odbc">("direct");
  // 데이터베이스 종류를 먼저 고르고 연결 방법(직접 연결, ODBC)을 고른다. ODBC 연결도 이 종류와 드라이버가 알려 준 종류를 대조한다.
  const [provider, setProvider] = useState<DirectDatabaseProvider>(projectProvider ?? "POSTGRESQL");
  const [isDirectDatabaseBusy, setIsDirectDatabaseBusy] = useState(false);
  const dialogBusy = isSaving || isDirectDatabaseBusy;

  // 프로젝트 종류가 받는 것을 정한다: Local 프로젝트는 로컬 파일, RDB 프로젝트는 데이터베이스 연결, Cloud 프로젝트는 클라우드 계정의 데이터,
  // NoSQL 프로젝트는 MongoDB 컬렉션.
  const description = mode === "files" ? copy.localFileDescription : mode === "cloud" ? copy.cloudSourceDescription
    : mode === "nosql" ? copy.nosqlSourceDescription : copy.databaseSourceDescription;
  const cancel = <Button variant="secondary" disabled={dialogBusy} onClick={onClose}>{copy.cancel}</Button>;

  return (
    <Dialog title={copy.addDataTitle} closeLabel={copy.close} busy={dialogBusy} size="md" closeOnBackdrop onClose={onClose}>
      <p className="ui-dialog-text">{description}</p>

      {mode === "files" && (
        <form onSubmit={onSubmitFile}>
          <PickerRow
            path={address}
            emptyLabel={copy.noLocalFileSelected}
            buttonLabel={address ? copy.changeLocalFile : copy.chooseLocalFile}
            label={copy.selectedFile}
            disabled={isSaving}
            onChoose={onChooseFile}
          />
          <Disclosure summary={copy.importSettings}>
            <Field label={copy.localFilePath} htmlFor="local-file-data-source-path" hint={copy.localFilePathHint}>
              <TextInput id="local-file-data-source-path" value={address} onChange={(event) => onAddressChange(event.target.value)} />
            </Field>
            <Field label={copy.textEncoding} htmlFor="local-file-text-encoding" hint={copy.textEncodingHint}>
              <SelectInput id="local-file-text-encoding" value={textEncoding} disabled={isSaving} onChange={(event) => onTextEncodingChange(event.target.value as TextEncoding)}>
                {textEncodings.map((encoding) => <option key={encoding} value={encoding}>{textEncodingLabel(encoding, columnMetadataCopy.textEncodingLabels)}</option>)}
              </SelectInput>
            </Field>
            <ChoiceGroup<DataSourceUpdateMode>
              legend={copy.sourceHandling}
              name="initial-handling"
              value={updateMode}
              onChange={onUpdateModeChange}
              options={[
                { value: "AUTO", title: copy.autoDetectSourceHandling, description: copy.autoDetectSourceHandlingDescription },
                { value: "STATIC", title: copy.staticDatasetSourceHandling, description: copy.staticDatasetSourceHandlingDescription },
                { value: "EVENT_STREAM", title: copy.eventStreamSourceHandling, description: copy.eventStreamSourceHandlingDescription },
              ]}
            />
          </Disclosure>
          <DialogError message={error} />
          <DialogActions>
            {cancel}
            <Button type="submit" variant="primary" disabled={isSaving || !address.trim()}>{copy.addFile}</Button>
          </DialogActions>
        </form>
      )}

      {mode === "cloud" && (
        <CloudConnectionForm copy={copy} addedTables={projectCloudTables} savedAccounts={savedCloudAccounts} onAdded={onDirectDatabaseAdded} onStateRefresh={onStateRefresh} onClose={onClose}
          onBusyChange={setIsDirectDatabaseBusy} />
      )}

      {mode === "nosql" && (
        <MongoConnectionForm copy={copy} locale={locale} addedCollections={projectCollections} onAdded={onDirectDatabaseAdded} onClose={onClose}
          onBusyChange={setIsDirectDatabaseBusy} />
      )}

      {mode === "database" && (
        <>
          <Field label={copy.directDatabaseProvider} htmlFor="direct-database-provider"
            hint={projectProvider ? copy.databaseProjectProvider(copy.providers[projectProvider] ?? projectProvider) : undefined}>
            <SelectInput id="direct-database-provider" data-autofocus value={provider} disabled={dialogBusy || projectProvider !== null}
              onChange={(event) => setProvider(event.target.value as DirectDatabaseProvider)}>
              {directProviders.map((item) => <option key={item} value={item}>{copy.providers[item] ?? item}</option>)}
            </SelectInput>
          </Field>
          <SegmentedControl<"direct" | "odbc">
            legend={copy.databaseConnectionMethod}
            name="database-method"
            value={databaseMethod}
            disabled={dialogBusy}
            onChange={setDatabaseMethod}
            options={[
              { value: "direct", label: copy.directDatabaseTitle },
              { value: "odbc", label: copy.odbcTitle },
            ]}
          />
          {databaseMethod === "direct" ? (
            <DirectDatabaseConnectionForm key={provider} copy={copy} provider={provider} onAdded={onDirectDatabaseAdded} onClose={onClose}
              onBusyChange={setIsDirectDatabaseBusy} addedTables={projectTables} />
          ) : (
            <form onSubmit={(event) => onSubmitDatabase(event, provider)}>
              <Field label={copy.odbcDsn} htmlFor="odbc-data-source-name" hint={`${copy.databaseConnectionDescription} ${copy.odbcDsnHint}`}>
                <TextInput id="odbc-data-source-name" list="configured-odbc-data-sources" value={databaseDsn} onChange={(event) => onDatabaseDsnChange(event.target.value)} />
              </Field>
              <datalist id="configured-odbc-data-sources">
                {odbcDataSources.map((source) => <option key={source.dsn} value={source.dsn}>{source.driver}</option>)}
              </datalist>
              <InlineNotice tone="info" title={copy.odbcAddsAllTables} />
              <DialogError message={error} />
              <DialogActions>
                {cancel}
                <Button type="submit" variant="primary" disabled={isSaving || !databaseDsn.trim()}>{copy.connectAndAdd}</Button>
              </DialogActions>
            </form>
          )}
        </>
      )}
    </Dialog>
  );
}
