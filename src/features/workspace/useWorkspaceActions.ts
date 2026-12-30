import type { Dispatch, FormEvent, SetStateAction } from "react";
import { desktop } from "../../lib/desktop";
import type { ShownError } from "../../lib/errorMessages";
import type { Copy } from "./i18n";
import { caughtError } from "./workspaceUtils";
import { workspaceNameIsValid } from "../../lib/workspace";
import type { Workspace, WorkspaceAccessModel, WorkspaceState } from "../../types/domain";

type Options = {
  workspaceName: string;
  workspaceDialogMode: "create" | "rename" | null;
  workspaceTarget: Workspace | null;
  workspaceDeleteTarget: Workspace | null;
  initialSessionAccessModel: WorkspaceAccessModel;
  selectedWorkspaceId: string | undefined;
  isSaving: boolean;
  copy: Copy;
  setWorkspaceName: Dispatch<SetStateAction<string>>;
  setWorkspaceDialogMode: Dispatch<SetStateAction<"create" | "rename" | null>>;
  setWorkspaceTarget: Dispatch<SetStateAction<Workspace | null>>;
  setWorkspaceDeleteTarget: Dispatch<SetStateAction<Workspace | null>>;
  setInitialSessionAccessModel: Dispatch<SetStateAction<WorkspaceAccessModel>>;
  setWorkspaceCreateError: Dispatch<SetStateAction<ShownError | null>>;
  setWorkspaceState: Dispatch<SetStateAction<WorkspaceState | null>>;
  setIsSaving: Dispatch<SetStateAction<boolean>>;
  persistDraft: () => Promise<boolean>;
};

export function useWorkspaceActions({
  workspaceName,
  workspaceDialogMode,
  workspaceTarget,
  workspaceDeleteTarget,
  initialSessionAccessModel,
  selectedWorkspaceId,
  isSaving,
  copy,
  setWorkspaceName,
  setWorkspaceDialogMode,
  setWorkspaceTarget,
  setWorkspaceDeleteTarget,
  setInitialSessionAccessModel,
  setWorkspaceCreateError,
  setWorkspaceState,
  setIsSaving,
  persistDraft,
}: Options) {
  const openWorkspaceDialog = (mode: "create" | "rename", workspace?: Workspace) => {
    setWorkspaceCreateError(null);
    setWorkspaceTarget(workspace ?? null);
    setWorkspaceName(mode === "rename" ? workspace?.name ?? "" : "");
    setInitialSessionAccessModel("FILES");
    setWorkspaceDialogMode(mode);
  };

  const closeWorkspaceDialog = () => {
    setWorkspaceName("");
    setWorkspaceCreateError(null);
    setWorkspaceDialogMode(null);
    setWorkspaceTarget(null);
  };

  const handleWorkspaceSave = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (isSaving) return;
    if (!workspaceNameIsValid(workspaceName)) {
      setWorkspaceCreateError(copy.invalidWorkspaceName);
      return;
    }
    if (workspaceDialogMode === "rename" && !workspaceTarget) return;
    if (!(await persistDraft())) return;
    setIsSaving(true);
    setWorkspaceCreateError(null);
    try {
      const nextState = workspaceDialogMode === "rename"
        ? await desktop.renameWorkspace(workspaceTarget!.id, workspaceName.trim())
        : await desktop.createWorkspace(workspaceName.trim(), initialSessionAccessModel);
      setWorkspaceState(nextState);
      closeWorkspaceDialog();
    } catch (workspaceError) {
      setWorkspaceCreateError(caughtError(workspaceError));
    } finally {
      setIsSaving(false);
    }
  };

  const handleWorkspaceDelete = async () => {
    if (isSaving || !workspaceDeleteTarget) return;
    if (workspaceDeleteTarget.id === selectedWorkspaceId && !(await persistDraft())) return;
    setIsSaving(true);
    setWorkspaceCreateError(null);
    try {
      setWorkspaceState(await desktop.deleteWorkspace(workspaceDeleteTarget.id));
      setWorkspaceDeleteTarget(null);
    } catch (workspaceError) {
      setWorkspaceCreateError(caughtError(workspaceError));
    } finally {
      setIsSaving(false);
    }
  };

  const closeWorkspaceDeleteDialog = () => {
    if (isSaving) return;
    setWorkspaceCreateError(null);
    setWorkspaceDeleteTarget(null);
  };

  return {
    openWorkspaceDialog,
    closeWorkspaceDialog,
    handleWorkspaceSave,
    handleWorkspaceDelete,
    closeWorkspaceDeleteDialog,
  };
}
