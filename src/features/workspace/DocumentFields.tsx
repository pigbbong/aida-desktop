import type { ReactNode } from "react";
import { Badge, Columns3, ListItem } from "../../components/ui";
import type { AppLocale, DataSource, DataSourceField, DocumentField } from "../../types/domain";
import type { ColumnMetadataCopy, Copy } from "./i18n";
import { fieldTypeLabel, semanticMetadataSummary } from "./workspaceUtils";

/** 문서형 컬렉션(MongoDB) 소스인지: 표본 구조가 있는 소스만 경로 tree로 보인다. */
export function isDocumentSource(source: DataSource): boolean {
  return source.schema.documentStructure !== undefined;
}

/** 경로 하나의 표본 사실(있는 비율, 타입, 배열 길이). 구조에 없는 경로면 null. */
export function documentField(source: DataSource, path: string): DocumentField | null {
  return source.schema.documentStructure?.fields.find((field) => field.path === path) ?? null;
}

const isObjectType = (dataType: string) => dataType === "object";
const isArrayType = (dataType: string) => dataType.startsWith("array");
const isMixedType = (dataType: string) => dataType.startsWith("mixed(");
// 이 비율 이상이면 모든 문서에 있다고 보고 비율을 적지 않는다(표본의 반올림 오차).
const ALWAYS_PRESENT = 0.995;

/** 경로의 구조 표시: `{}` 중첩 문서, `[]` 목록, 섞인 타입 배지, 일부 문서에만 있으면 그 비율. 사이드바와 메타데이터 창이 같이 쓴다. */
export function documentFieldBadges(field: DataSourceField, facts: DocumentField | null, copy: Copy, locale: AppLocale): {
  leading: ReactNode;
  notes: string[];
} {
  const text = copy.mongo;
  const notes: string[] = [];
  let leading: ReactNode = undefined;
  if (isObjectType(field.dataType)) {
    leading = <Badge title={text.objectTitle}>{"{}"}</Badge>;
    notes.push(text.objectTitle);
  } else if (isArrayType(field.dataType)) {
    leading = <Badge tone="accent" title={text.arrayTitle}>{"[]"}</Badge>;
    notes.push(facts?.lengths
      ? `${text.arrayTitle} · ${text.arrayLengths(facts.lengths.min, facts.lengths.max, percentFormat(locale, 1).format(facts.lengths.average))}`
      : text.arrayTitle);
  }
  if (isMixedType(field.dataType) && facts) {
    notes.push(text.mixedTitle(facts.types.map((entry) => `${entry.type} ${percentFormat(locale, 0, "percent").format(entry.share)}`).join(", ")));
  }
  if (facts?.withinArray) notes.push(text.withinArray(facts.withinArray));
  if (facts && facts.presence < ALWAYS_PRESENT) notes.push(text.presence(percentFormat(locale, 0, "percent").format(facts.presence)));
  return { leading, notes };
}

function percentFormat(locale: AppLocale, digits: number, style: "percent" | "decimal" = "decimal") {
  return new Intl.NumberFormat(locale, { style, maximumFractionDigits: digits });
}

type TreeNode = { field: DataSourceField; children: TreeNode[] };

/** 점 경로를 부모 경로 아래로 묶는다. 부모 경로가 목록에 없으면(표본이 잘린 경우) 맨 위에 둔다. 원래 순서를 지킨다. */
export function documentTree(fields: readonly DataSourceField[]): TreeNode[] {
  const nodes = new Map(fields.map((field) => [field.name, { field, children: [] as TreeNode[] }]));
  const roots: TreeNode[] = [];
  for (const node of nodes.values()) {
    const cut = node.field.name.lastIndexOf(".");
    const parent = cut > 0 ? nodes.get(node.field.name.slice(0, cut)) : undefined;
    (parent ? parent.children : roots).push(node);
  }
  return roots;
}

type Props = {
  source: DataSource;
  copy: Copy;
  locale: AppLocale;
  columnMetadataCopy: ColumnMetadataCopy;
  onEditColumn: (fieldName: string) => void;
};

/**
 * 문서형 컬렉션의 필드 tree(ui-foundation §3, 사이드바의 컬럼 줄과 같은 꼴). 중첩 문서·목록의 하위 경로는 한 단계씩 들여 쓰고,
 * 줄에는 마지막 경로 이름과 의미 요약(없으면 타입), 섞인 타입이면 "섞임", 일부 문서에만 있으면 그 비율을 둔다. 누르면 그 경로의 메타데이터 편집기가 열린다.
 */
export function DocumentFieldTree({ source, copy, locale, columnMetadataCopy, onEditColumn }: Props) {
  const renderNode = ({ field, children }: TreeNode): ReactNode => {
    const metadata = source.columnMetadata.find((entry) => entry.fieldName === field.name);
    const summary = metadata ? semanticMetadataSummary(metadata, columnMetadataCopy.semanticTypes) : "";
    const facts = documentField(source, field.name);
    const { leading, notes } = documentFieldBadges(field, facts, copy, locale);
    const mixed = isMixedType(field.dataType);
    // 중첩 문서·목록은 배지가, 섞인 타입은 "섞임"이 타입을 말한다(원래 타입 이름은 tooltip에 남는다).
    const typeLabel = isObjectType(field.dataType) || isArrayType(field.dataType) || mixed ? null : fieldTypeLabel(field.dataType);
    const stale = metadata?.isStale ?? false;
    const partial = facts !== null && facts.presence < ALWAYS_PRESENT;
    const title = [columnMetadataCopy.editColumn(field.name), fieldTypeLabel(field.dataType), summary, ...notes, stale ? columnMetadataCopy.stale : ""]
      .filter(Boolean).join(" · ");
    const shortName = field.name.slice(field.name.lastIndexOf(".") + 1);
    const meta = (
      <>
        {mixed && <Badge tone="warning">{copy.mongo.mixed}</Badge>}
        {partial && ` ${percentFormat(locale, 0, "percent").format(facts.presence)}`}
        {(summary || typeLabel) && ` ${summary || typeLabel}`}
      </>
    );
    return (
      <div key={field.name}>
        <ListItem
          label={shortName}
          title={title}
          icon={leading ? undefined : Columns3}
          leading={<>{stale && <Badge tone="warning" title={columnMetadataCopy.stale}>!</Badge>}{leading}</>}
          meta={mixed || partial || summary || typeLabel ? meta : undefined}
          onSelect={() => onEditColumn(field.name)}
        />
        {children.length > 0 && <div className="ui-tree-children">{children.map(renderNode)}</div>}
      </div>
    );
  };
  return <>{documentTree(source.schema.fields).map(renderNode)}</>;
}

/**
 * 메타데이터 창 "이 컬렉션" 탭의 구조 칸: 표본 크기, 목록(배열) 경로와 원소 수, 타입이 섞인 경로, 일부 문서에만 있는 경로.
 * 모델이 배열을 펼칠지·섞인 값을 어떻게 읽을지 정할 때 쓰는 사실과 같은 것을 사용자도 본다.
 */
export function DocumentStructureSection({ source, copy, locale }: { source: DataSource; copy: Copy; locale: AppLocale }) {
  const structure = source.schema.documentStructure;
  if (!structure) return null;
  const text = copy.mongo;
  const lines = source.schema.fields.flatMap((field) => {
    const facts = documentField(source, field.name);
    const notable = isArrayType(field.dataType) || isMixedType(field.dataType) || (facts !== null && facts.presence < ALWAYS_PRESENT);
    if (!notable) return [];
    return [{ path: field.name, notes: documentFieldBadges(field, facts, copy, locale).notes.filter((note) => note !== text.objectTitle) }];
  });
  return (
    <section className="dialog-section" aria-label={text.structureTitle}>
      <h3>{text.structureTitle}</h3>
      <p className="ui-field-hint">
        {text.structureSample(new Intl.NumberFormat(locale).format(structure.sampleSize))}
        {structure.truncated && ` ${text.structureTruncated}`}
      </p>
      {lines.length > 0 && (
        <ul className="analysis-list">
          {lines.map((line) => <li key={line.path}><code>{line.path}</code> · {line.notes.join(" · ")}</li>)}
        </ul>
      )}
      {lines.length === 0 && <p className="ui-field-hint">{text.structureUniform}</p>}
    </section>
  );
}
