import { Badge, Columns3, ListItem } from "../../components/ui";
import { useErrorSentence } from "../../lib/errorMessages";
import type { AppLocale, DataSource, MetadataCacheStatus } from "../../types/domain";
import { DocumentFieldTree, isDocumentSource } from "./DocumentFields";
import type { ColumnMetadataCopy, Copy } from "./i18n";
import { fieldTypeLabel, semanticMetadataSummary } from "./workspaceUtils";

type Props = {
  source: DataSource;
  /** 선택한 소스의 캐시 상태·오류만 들어온다(App이 선택한 소스만 검사). 다른 소스는 null. */
  metadataCacheStatus: MetadataCacheStatus | null;
  metadataCacheError: string | null;
  copy: Copy;
  locale: AppLocale;
  columnMetadataCopy: ColumnMetadataCopy;
  /** 이 컬럼에서 메타데이터 편집기를 연다. */
  onEditColumn: (fieldName: string) => void;
};

/**
 * 프로젝트 데이터 tree에서 펼친 테이블·파일의 하위 항목: 컬럼마다 tree 한 줄(ui-foundation §3).
 * 줄에는 컬럼 이름과, 의미 메타데이터가 있으면 그 요약(없으면 타입)을 둔다. 누르면 그 컬럼의 메타데이터 편집기가 열린다.
 * 캐시가 오래됐거나 검사에 실패했을 때만 맨 위에 한 줄 알린다. 문서형 컬렉션(MongoDB)은 경로 tree로 보인다(DocumentFieldTree).
 */
export function SourceColumns({ source, metadataCacheStatus, metadataCacheError, copy, locale, columnMetadataCopy, onEditColumn }: Props) {
  const errorSentence = useErrorSentence();
  const cacheStatus = metadataCacheStatus?.sourceId === source.id ? metadataCacheStatus : null;
  return (
    <div role="group" className="source-columns" aria-label={copy.schemaColumns(source.displayName)}>
      {cacheStatus?.isStale && <p className="sidebar-hint" role="status"><Badge tone="warning">{copy.cacheStale}</Badge></p>}
      {metadataCacheError && <p className="sidebar-hint" role="alert">{copy.actionFailed} {errorSentence(metadataCacheError)}</p>}
      {isDocumentSource(source) ? (
        <DocumentFieldTree source={source} copy={copy} locale={locale} columnMetadataCopy={columnMetadataCopy} onEditColumn={onEditColumn} />
      ) : source.schema.fields.map((field) => {
        const metadata = source.columnMetadata.find((entry) => entry.fieldName === field.name);
        const summary = metadata ? semanticMetadataSummary(metadata, columnMetadataCopy.semanticTypes) : "";
        const typeLabel = fieldTypeLabel(field.dataType);
        const stale = metadata?.isStale ?? false;
        const title = [columnMetadataCopy.editColumn(field.name), typeLabel, summary, stale ? columnMetadataCopy.stale : ""].filter(Boolean).join(" · ");
        return (
          <ListItem
            key={field.name}
            label={field.name}
            title={title}
            icon={Columns3}
            leading={stale ? <Badge tone="warning" title={columnMetadataCopy.stale}>!</Badge> : undefined}
            meta={summary || typeLabel || undefined}
            onSelect={() => onEditColumn(field.name)}
          />
        );
      })}
    </div>
  );
}
