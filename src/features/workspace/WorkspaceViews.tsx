import type { ReactNode } from "react";
import { Button, EmptyState, MessageSquare, Plus, Table2 } from "../../components/ui";
import type { WorkspaceAccessModel } from "../../types/domain";
import type { Copy } from "./i18n";

/**
 * 분석이 없는 채팅의 시작 화면. 메시지는 프로젝트에 데이터가
 * 있는지에 따라 다르며(ui-foundation §8 Empty), 입력창이 그 아래에 있다.
 */
export function AnalysisStart({ hasData, dataKind, lastCommand, copy, composer, onAddData }: {
  hasData: boolean;
  dataKind: WorkspaceAccessModel;
  lastCommand: string | null;
  copy: Copy;
  composer: ReactNode;
  onAddData: (() => void) | null;
}) {
  return (
    <div className="analysis-start">
      {hasData ? (
        <EmptyState
          icon={MessageSquare}
          title={copy.analysisStartTitle}
          description={lastCommand ? `${copy.readyToAnalyse}: ${lastCommand}` : copy.analysisStartDescription}
        />
      ) : (
        <EmptyState
          icon={Table2}
          title={copy.analysisNoDataTitle}
          description={copy.analysisNoDataDescription(dataKind)}
          action={onAddData ? <Button variant="primary" icon={Plus} onClick={onAddData}>{copy.addDataSource}</Button> : undefined}
        />
      )}
      {composer}
    </div>
  );
}
