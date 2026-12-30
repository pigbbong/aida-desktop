import { useState, type Dispatch, type FormEvent, type SetStateAction } from "react";
import { Button, Dialog, DialogActions, DialogError, Field, SelectInput } from "../../components/ui";
import { desktop } from "../../lib/desktop";
import type { DataSource, TextEncoding, WorkspaceState } from "../../types/domain";
import type { ColumnMetadataCopy, Copy } from "./i18n";
import { caughtError, textEncodingLabel, textEncodings } from "./workspaceUtils";
import type { ShownError } from "../../lib/errorMessages";

/** 고른 텍스트 인코딩으로 CSV/TSV 소스의 profile을 다시 만든다. */
export function TextImportSettingsDialog({ source, isSaving, setIsSaving, setWorkspaceState, copy, columnMetadataCopy: text, onClose }: {
  source: DataSource;
  isSaving: boolean;
  setIsSaving: (saving: boolean) => void;
  setWorkspaceState: Dispatch<SetStateAction<WorkspaceState | null>>;
  copy: Copy;
  columnMetadataCopy: ColumnMetadataCopy;
  onClose: () => void;
}) {
  const [requestedEncoding, setRequestedEncoding] = useState<TextEncoding>(source.textImport?.requestedEncoding ?? "AUTO");
  const [error, setError] = useState<ShownError | null>(null);
  const labels = text.textEncodingLabels;
  const current = source.textImport;

  const save = async (event: FormEvent) => {
    event.preventDefault();
    setIsSaving(true);
    setError(null);
    let saved = false;
    try {
      setWorkspaceState(await desktop.updateTextImportSettings(source.id, requestedEncoding));
      saved = true;
    } catch (saveError) {
      setError(caughtError(saveError));
    } finally {
      setIsSaving(false);
    }
    if (saved) onClose();
  };

  return (
    <Dialog title={copy.textImportSettings} description={text.textImportDescription} closeLabel={copy.close} busy={isSaving} onClose={() => { if (!isSaving) onClose(); }}>
      <p className="ui-dialog-subject">{source.displayName}</p>
      <form onSubmit={(event) => void save(event)}>
        <Field
          label={copy.textEncoding}
          htmlFor="text-import-encoding"
          hint={<span aria-live="polite">{current
            ? (current.requestedEncoding === "AUTO"
              ? text.autoResolvedAs(textEncodingLabel(current.resolvedEncoding, labels))
              : text.currentlyUses(textEncodingLabel(current.resolvedEncoding, labels)))
            : text.profiledOnSave}</span>}
        >
          <SelectInput id="text-import-encoding" value={requestedEncoding} disabled={isSaving} onChange={(event) => setRequestedEncoding(event.target.value as TextEncoding)}>
            {textEncodings.map((encoding) => <option key={encoding} value={encoding}>{textEncodingLabel(encoding, labels)}</option>)}
          </SelectInput>
        </Field>
        <DialogError message={error} />
        <DialogActions>
          <Button variant="secondary" disabled={isSaving} onClick={onClose}>{copy.cancel}</Button>
          <Button type="submit" variant="primary" disabled={isSaving}>{text.saveImportSettings}</Button>
        </DialogActions>
      </form>
    </Dialog>
  );
}
