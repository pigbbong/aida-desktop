import type { FormEvent } from "react";
import { Button, ChoiceGroup, Dialog, DialogActions, DialogError, Field, TextInput } from "../../components/ui";
import type { Copy } from "./i18n";
import type { WorkspaceAccessModel } from "../../types/domain";
import type { ShownError } from "../../lib/errorMessages";

type Props = {
  mode: "create" | "rename";
  name: string;
  accessModel: WorkspaceAccessModel;
  error: ShownError | null;
  isSaving: boolean;
  copy: Copy;
  onNameChange: (name: string) => void;
  onAccessModelChange: (accessModel: WorkspaceAccessModel) => void;
  onClose: () => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
};

/** 프로젝트를 만들거나 이름을 바꾼다. 새 프로젝트는 보여 줄 첫 데이터 종류도 고른다. */
export function WorkspaceDialog({ mode, name, accessModel, error, isSaving, copy, onNameChange, onAccessModelChange, onClose, onSubmit }: Props) {
  const isCreate = mode === "create";
  return (
    <Dialog
      title={isCreate ? copy.newWorkspace : copy.renameWorkspace}
      description={isCreate ? copy.workspaceNameHint : copy.renameWorkspaceHint}
      closeLabel={copy.close}
      busy={isSaving}
      size={isCreate ? "md" : "sm"}
      closeOnBackdrop
      onClose={onClose}
    >
      <form onSubmit={onSubmit}>
        <Field label={copy.workspaceName} htmlFor="workspace-name">
          <TextInput id="workspace-name" data-autofocus maxLength={80} placeholder={copy.newWorkspace} value={name} onChange={(event) => onNameChange(event.target.value)} />
        </Field>
        {isCreate && (
          <ChoiceGroup<WorkspaceAccessModel>
            legend={copy.projectDataAccess}
            hint={copy.projectDataAccessHint}
            name="initial-session-scope"
            value={accessModel}
            onChange={onAccessModelChange}
            options={[
              { value: "FILES", title: copy.localFilesPreference, description: copy.localFilesPreferenceDescription },
              { value: "DATABASE", title: copy.databasePreference, description: copy.databasePreferenceDescription },
              { value: "CLOUD", title: copy.cloudPreference, description: copy.cloudPreferenceDescription },
              { value: "NOSQL", title: copy.nosqlPreference, description: copy.nosqlPreferenceDescription },
            ]}
          />
        )}
        <DialogError message={error} />
        <DialogActions>
          <Button variant="secondary" disabled={isSaving} onClick={onClose}>{copy.cancel}</Button>
          <Button type="submit" variant="primary" disabled={isSaving}>{isCreate ? copy.createWorkspace : copy.renameWorkspace}</Button>
        </DialogActions>
      </form>
    </Dialog>
  );
}
