import { ConfirmDialog } from "../../components/ui";
import type { Copy } from "./i18n";
import type { AnalysisTab, DataSource, Workspace } from "../../types/domain";
import type { ShownError } from "../../lib/errorMessages";

type Props = {
  workspaceTarget: Workspace | null;
  dataSourceTarget: Pick<DataSource, "id" | "displayName"> | null;
  chatTarget: AnalysisTab | null;
  tabCount: number;
  workspaceError: ShownError | null;
  dataSourceError: ShownError | null;
  chatError: ShownError | null;
  isSaving: boolean;
  copy: Copy;
  onCloseWorkspace: () => void;
  onConfirmWorkspace: () => void;
  onCloseDataSource: () => void;
  onConfirmDataSource: () => void;
  onCloseChat: () => void;
  onConfirmChat: () => void;
};

/** 삭제/제거 확인. 각각 무엇이 지워지고 무엇이 남는지 말한다(ui-foundation §6). */
export function ConfirmationDialogs({
  workspaceTarget, dataSourceTarget, chatTarget, tabCount, workspaceError, dataSourceError, chatError, isSaving, copy,
  onCloseWorkspace, onConfirmWorkspace, onCloseDataSource, onConfirmDataSource, onCloseChat, onConfirmChat,
}: Props) {
  const common = { cancelLabel: copy.cancel, closeLabel: copy.close, busy: isSaving };
  return (
    <>
      {workspaceTarget && (
        <ConfirmDialog {...common} title={copy.deleteWorkspaceTitle} subject={workspaceTarget.name} error={workspaceError}
          confirmLabel={copy.delete} onConfirm={onConfirmWorkspace} onCancel={onCloseWorkspace}>
          <p>{copy.deleteWorkspaceDescription}</p>
        </ConfirmDialog>
      )}
      {dataSourceTarget && (
        <ConfirmDialog {...common} title={copy.deleteDataSourceTitle} subject={dataSourceTarget.displayName} error={dataSourceError}
          confirmLabel={copy.remove} onConfirm={onConfirmDataSource} onCancel={onCloseDataSource}>
          <p>{copy.deleteDataSourceDescription}</p>
        </ConfirmDialog>
      )}
      {chatTarget && (
        <ConfirmDialog {...common} title={copy.deleteChatTitle} subject={chatTarget.title} error={chatError}
          confirmLabel={copy.delete} onConfirm={onConfirmChat} onCancel={onCloseChat}>
          <p>{copy.deleteChatDescription}</p>
          {tabCount === 1 && <p>{copy.lastChatDescription}</p>}
        </ConfirmDialog>
      )}
    </>
  );
}
