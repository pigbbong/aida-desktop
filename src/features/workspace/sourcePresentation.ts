import type { DataSource } from '../../types/domain';

export type DatabaseSourceGroup = {
  key: string;
  name: string;
  format: DataSource["format"];
  /** 테이블 이름 순. */
  sources: DataSource[];
  indexCount: number;
  /** 테이블이 스키마 두 개 이상에 걸쳐 있으면 스키마별 묶음(이름 순), 아니면 null(평평한 목록). */
  schemas: SchemaSourceGroup[] | null;
};

/** 데이터베이스 연결 안의 스키마 하나와 그 테이블들(이름 순). 사이드바에서 여닫이 하나다. */
export type SchemaSourceGroup = {
  key: string;
  name: string;
  sources: DataSource[];
};

export type FolderFileEntry = {
  kind: "folderFile";
  key: string;
  name: string;
  sources: DataSource[];
};

export type FolderDirectoryEntry = {
  kind: "folder";
  key: string;
  name: string;
  children: Array<FolderDirectoryEntry | FolderFileEntry>;
};

export type DataSourceSidebarEntry =
  | { kind: "source"; source: DataSource }
  | { kind: "database"; group: DatabaseSourceGroup }
  | FolderDirectoryEntry;

export function relationalTableName(source: DataSource): string {
  const metadata = source.relationalMetadata;
  // MongoDB 컬렉션: 연결 하나가 데이터베이스 하나라 이름은 컬렉션 이름만이다(desktop이 만드는 표시 이름 "MongoDB <db> · <컬렉션>"과 같다).
  if (metadata && source.modality === "DOCUMENT_COLLECTION") return metadata.table;
  if (!metadata) return source.sourceReference.kind === "DATABASE_CONNECTION" ? source.sourceReference.resource ?? source.displayName : source.displayName;
  return [metadata.catalog, metadata.schema, metadata.table].filter(Boolean).join(".");
}

/** 스키마 묶음 안에서 보이는 테이블 이름(스키마·카탈로그 없이). */
export function schemaTableName(source: DataSource): string {
  return source.relationalMetadata?.table || relationalTableName(source);
}

const byName = (left: string, right: string) => left.localeCompare(right, undefined, { sensitivity: "base", numeric: true });

/**
 * 프로젝트 데이터 찾기(사이드바 검색창): 테이블·파일 이름 또는 컬럼 이름에 찾는 글이 들어 있는 소스(대소문자 무시).
 * 이름은 맞지 않고 컬럼만 맞은 소스는 `columnMatches`에 맞은 컬럼 이름을 둔다(사이드바가 줄에 보여 준다).
 */
export function matchDataSources(sources: DataSource[], query: string): { sources: DataSource[]; columnMatches: Map<string, string[]> } {
  const needle = query.trim().toLocaleLowerCase();
  const columnMatches = new Map<string, string[]>();
  if (!needle) return { sources, columnMatches };
  const matched = sources.filter((source) => {
    const names = [source.displayName, relationalTableName(source)];
    if (names.some((name) => name.toLocaleLowerCase().includes(needle))) return true;
    const columns = source.schema.fields.map((field) => field.name).filter((name) => name.toLocaleLowerCase().includes(needle));
    if (columns.length === 0) return false;
    columnMatches.set(source.id, columns);
    return true;
  });
  return { sources: matched, columnMatches };
}

export function databaseConnectionName(source: DataSource): string {
  const tableName = relationalTableName(source);
  const suffix = tableName ? ` · ${tableName}` : "";
  return suffix && source.displayName.endsWith(suffix)
    ? source.displayName.slice(0, -suffix.length)
    : source.displayName;
}

export function previewSourceName(source: DataSource): string {
  return source.sourceKind === "DATABASE_CONNECTION"
    ? `${databaseConnectionName(source)} · ${relationalTableName(source)}`
    : source.displayName;
}

type MutableFolder = {
  name: string;
  key: string;
  directories: Map<string, MutableFolder>;
  files: Map<string, DataSource[]>;
};

function folderReference(source: DataSource) {
  const reference = source.sourceReference;
  if (reference.kind === "REMOTE_OBJECT") return null;
  if (!reference.folderScopeId || !reference.folderRelativePath) return null;
  const parts = reference.folderRelativePath.replace(/\\/g, "/").split("/").filter((part) => part && part !== "." && part !== "..");
  if (parts.length === 0) return null;
  return {
    scopeId: reference.folderScopeId,
    rootName: reference.folderRootName || "Folder",
    parts,
  };
}

function finalizeFolder(node: MutableFolder): FolderDirectoryEntry {
  const directories = Array.from(node.directories.values())
    .sort((left, right) => left.name.localeCompare(right.name, undefined, { sensitivity: "base", numeric: true }))
    .map(finalizeFolder);
  const files: FolderFileEntry[] = Array.from(node.files.entries())
    .sort(([left], [right]) => left.localeCompare(right, undefined, { sensitivity: "base", numeric: true }))
    .map(([name, sources]) => ({
      kind: "folderFile",
      key: `${node.key}/file:${name}`,
      name,
      sources: sources.slice().sort((left, right) => relationalTableName(left).localeCompare(relationalTableName(right), undefined, { sensitivity: "base", numeric: true })),
    }));
  return { kind: "folder", key: node.key, name: node.name, children: [...directories, ...files] };
}

function folderEntries(sources: DataSource[]): FolderDirectoryEntry[] {
  const roots = new Map<string, MutableFolder>();
  for (const source of sources) {
    const reference = folderReference(source);
    if (!reference) continue;
    let root = roots.get(reference.scopeId);
    if (!root) {
      root = { name: reference.rootName, key: `folder:${reference.scopeId}`, directories: new Map(), files: new Map() };
      roots.set(reference.scopeId, root);
    }
    let current = root;
    for (const segment of reference.parts.slice(0, -1)) {
      let child = current.directories.get(segment);
      if (!child) {
        child = { name: segment, key: `${current.key}/dir:${segment}`, directories: new Map(), files: new Map() };
        current.directories.set(segment, child);
      }
      current = child;
    }
    const fileName = reference.parts[reference.parts.length - 1];
    const fileSources = current.files.get(fileName) ?? [];
    fileSources.push(source);
    current.files.set(fileName, fileSources);
  }
  return Array.from(roots.values())
    .sort((left, right) => left.name.localeCompare(right.name, undefined, { sensitivity: "base", numeric: true }))
    .map(finalizeFolder);
}

/** 테이블이 스키마 두 개 이상에 걸쳐 있을 때만 스키마별로 묶는다(스키마가 없는 테이블은 이름 없는 묶음 대신 따로 두지 않고 평평하게). */
function schemaGroups(groupKey: string, sources: DataSource[]): SchemaSourceGroup[] | null {
  const bySchema = new Map<string, DataSource[]>();
  for (const source of sources) {
    const schema = source.relationalMetadata?.schema;
    if (!schema) return null;
    bySchema.set(schema, [...(bySchema.get(schema) ?? []), source]);
  }
  if (bySchema.size < 2) return null;
  return Array.from(bySchema.entries())
    .sort(([left], [right]) => byName(left, right))
    .map(([name, schemaSources]) => ({
      key: `${groupKey}/schema:${name}`,
      name,
      sources: schemaSources.sort((left, right) => byName(schemaTableName(left), schemaTableName(right))),
    }));
}

export function sidebarDataSourceEntries(sources: DataSource[]): DataSourceSidebarEntry[] {
  const standaloneSources: DataSourceSidebarEntry[] = [];
  const connectionGroups = new Map<string, { name: string; format: DataSource["format"]; sources: DataSource[] }>();
  const folderSources: DataSource[] = [];

  for (const source of sources) {
    if (folderReference(source)) {
      folderSources.push(source);
      continue;
    }
    if (source.sourceKind !== "DATABASE_CONNECTION" || source.sourceReference.kind !== "DATABASE_CONNECTION") {
      standaloneSources.push({ kind: "source", source });
      continue;
    }
    const reference = source.sourceReference;
    // 직접 연결(RDB host 연결, Cloud의 BigQuery, NoSQL의 MongoDB)은 연결 참조로 묶는다.
    const isDirectRdb = ["POSTGRESQL", "SQLSERVER", "MYSQL", "MARIADB", "BIGQUERY", "MONGODB"].includes(source.provider);
    const connectionId = isDirectRdb
      ? reference.connectionReferenceId || databaseConnectionName(source)
      : databaseConnectionName(source).toLocaleLowerCase();
    const key = `${source.provider}:${source.format}:${connectionId}`;
    const label = isDirectRdb
      ? source.relationalMetadata?.catalog || databaseConnectionName(source)
      : databaseConnectionName(source);
    const group = connectionGroups.get(key) ?? { name: label, format: source.format, sources: [] };
    group.sources.push(source);
    connectionGroups.set(key, group);
  }

  const databaseEntries = Array.from(connectionGroups.entries()).map(([key, group]) => {
    const uniqueTables = new Map<string, DataSource>();
    for (const source of group.sources) uniqueTables.set(relationalTableName(source), source);
    const groupedSources = Array.from(uniqueTables.values()).sort((left, right) => byName(relationalTableName(left), relationalTableName(right)));
    return {
      kind: "database" as const,
      group: {
        key,
        name: group.name,
        format: group.format,
        sources: groupedSources,
        indexCount: groupedSources.reduce((count, source) => count + (source.relationalMetadata?.indexes.length ?? 0), 0),
        schemas: schemaGroups(key, groupedSources),
      },
    };
  });

  return [...standaloneSources, ...folderEntries(folderSources), ...databaseEntries];
}
