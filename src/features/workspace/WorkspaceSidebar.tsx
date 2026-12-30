import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  Badge, Button, ChevronDown, Database, Folder, IconButton, ListItem, Menu, MessageSquare, Plus, RefreshCw, TextInput, TreeGroup, type MenuItemSpec,
} from "../../components/ui";
import type { ColumnMetadataCopy, Copy } from "./i18n";
import {
  matchDataSources, relationalTableName, schemaTableName, sidebarDataSourceEntries,
  type DataSourceSidebarEntry, type FolderDirectoryEntry, type FolderFileEntry, type SchemaSourceGroup,
} from "./sourcePresentation";
import { SourceColumns } from "./SourceColumns";
import { isDocumentSource } from "./DocumentFields";
import { enumLabel, projectKindLabel, supportsTextImportSettings } from "./workspaceUtils";
import type { AnalysisTab, AppLocale, DataSource, MetadataCacheStatus, MetadataDraftProgress, SchemaCheck, SidebarSections, SourceSchemaChange, UnreadableRecord, Workspace } from "../../types/domain";

/** tree에서 소스(테이블·파일) 하나의 펼침 키. 그룹 키와 겹치지 않게 접두어를 붙인다. */
export function sourceExpandKey(sourceId: string): string {
  return `source:${sourceId}`;
}

/** 이 수 이상의 테이블·파일이 있는 프로젝트에만 데이터 찾기 칸을 둔다. */
export const DATA_FILTER_MIN_SOURCES = 8;

/** 사용자가 다른 곳에 있는 동안 끝난 실행. 그 채팅을 열 때까지 사이드바에 표시한다. */
export type FinishedElsewhere = { tabId: string; workspaceId: string; failed: boolean };

function countFolderItems(folder: FolderDirectoryEntry): number {
  return folder.children.reduce((total, child) => total + (child.kind === "folder" ? countFolderItems(child) : child.sources.length), 0);
}

type Props = {
  workspaces: Workspace[];
  selectedWorkspace: Workspace | undefined;
  tabs: AnalysisTab[];
  selectedTabId: string | null;
  dataSources: DataSource[];
  dataSourceEntries: DataSourceSidebarEntry[];
  selectedDataSource: DataSource | undefined;
  sidebarSections: SidebarSections;
  workspaceMenuId: string | null;
  dataSourceMenuId: string | null;
  chatMenuId: string | null;
  expandedDatabaseGroups: Set<string>;
  metadataCacheStatus: MetadataCacheStatus | null;
  metadataCacheError: string | null;
  isSaving: boolean;
  /** 실행 중인 분석의 채팅과 프로젝트(앱 전체에 하나). 그 채팅·프로젝트는 지울 수 없다. */
  running?: { tabId: string; workspaceId: string } | null;
  finishedElsewhere?: FinishedElsewhere[];
  locale: AppLocale;
  copy: Copy;
  columnMetadataCopy: ColumnMetadataCopy;
  onToggleSidebarSection: (section: keyof SidebarSections) => void;
  onCreateWorkspace: () => void;
  onSelectWorkspace: (workspaceId: string) => void;
  onToggleWorkspaceMenu: (workspaceId: string) => void;
  onCloseMenus: () => void;
  onRenameWorkspace: (workspace: Workspace) => void;
  onDeleteWorkspace: (workspace: Workspace) => void;
  onCreateChat: () => void;
  onSelectChat: (tabId: string) => void;
  onToggleChatMenu: (tabId: string) => void;
  onRenameChat: (tab: AnalysisTab) => void;
  onDeleteChat: (tab: AnalysisTab) => void;
  onCreateDataSource: () => void;
  onSelectDataSource: (sourceId: string) => void;
  onToggleDataSourceMenu: (sourceId: string) => void;
  onOpenColumnMetadata: (source: DataSource, fieldName?: string) => void;
  onOpenTextImportSettings: (source: DataSource) => void;
  onRefreshDatabaseSchema: (source: DataSource) => void;
  /** 선택한 프로젝트의 마지막 구조 검사(바뀐 소스를 표시). 검사 전에는 undefined. */
  schemaCheck?: SchemaCheck;
  draftProgress?: MetadataDraftProgress | null;
  /** 시간대가 없는 프로젝트의 날짜·시간 컬럼. 하나라도 남아 있으면 안내가 보인다. */
  unzonedTimeColumns?: { columns: number; tables: number };
  onSetTimeZones?: () => void;
  onCheckSourceChanges: () => void;
  /** 저장된 연결 정보가 손상돼 불러오지 못한 데이터: 이름과 제거만 있다. */
  unreadableSources?: UnreadableRecord[];
  onRequestDataSourceRemove: (source: Pick<DataSource, "id" | "displayName">) => void;
  onToggleDatabaseGroup: (groupKey: string) => void;
};

/**
 * 프로젝트 tree(ui-foundation §3): 프로젝트, 이어서 선택한 프로젝트의 채팅과 데이터를 들여 쓴 그룹으로.
 * 데이터의 테이블·파일도 여닫이라서 펼치면 그 하위 항목으로 컬럼이 한 줄씩 보인다(SourceColumns). 펼친 상태는 expandedDatabaseGroups에
 * "source:<id>" 키로 둔다. 펼치면 그 소스를 선택해서 메타데이터 캐시 상태 검사가 그 소스로 옮겨 간다.
 * 데이터베이스 연결의 테이블은 이름 순이고, 스키마 두 개 이상에 걸치면 스키마별 여닫이로 묶는다(처음엔 닫힘).
 * 테이블·파일이 많으면(DATA_FILTER_MIN_SOURCES) 위에 찾기 칸을 둔다: 이름이나 컬럼 이름으로 거르고, 거르는 동안 묶음은 펼쳐 보인다.
 * 실행 중인 채팅(과 그 프로젝트)에는 "분석 중", 다른 곳에 있는 동안 끝난 채팅에는 "새 답"·"실패"를 단다.
 */
export function WorkspaceSidebar(props: Props) {
  const {
    workspaces, selectedWorkspace, tabs, selectedTabId, dataSources, dataSourceEntries, selectedDataSource, sidebarSections,
    workspaceMenuId, dataSourceMenuId, chatMenuId, expandedDatabaseGroups, isSaving, copy, columnMetadataCopy,
    onToggleSidebarSection, onCreateWorkspace, onSelectWorkspace, onToggleWorkspaceMenu, onCloseMenus, onRenameWorkspace,
    onDeleteWorkspace, onCreateChat, onSelectChat, onToggleChatMenu, onRenameChat, onDeleteChat, onCreateDataSource,
    onSelectDataSource, onToggleDataSourceMenu, onOpenColumnMetadata, onOpenTextImportSettings, onRefreshDatabaseSchema,
    onRequestDataSourceRemove, onToggleDatabaseGroup, schemaCheck, draftProgress, unzonedTimeColumns, onSetTimeZones, onCheckSourceChanges,
    running = null, finishedElsewhere = [], unreadableSources = [],
  } = props;
  // 데이터 찾기: 프로젝트를 바꾸면 비운다.
  const [dataQuery, setDataQuery] = useState("");
  useEffect(() => setDataQuery(""), [selectedWorkspace?.id]);
  const filtering = dataSources.length >= DATA_FILTER_MIN_SOURCES && dataQuery.trim().length > 0;
  const matched = useMemo(() => matchDataSources(dataSources, filtering ? dataQuery : ""), [dataSources, dataQuery, filtering]);
  const shownEntries = useMemo(() => (filtering ? sidebarDataSourceEntries(matched.sources) : dataSourceEntries), [filtering, matched, dataSourceEntries]);
  // 거르는 동안에는 연결·폴더·스키마 묶음을 펼쳐서 맞은 테이블이 바로 보이게 한다(사용자의 펼침 상태는 그대로 둔다).
  const isOpen = (key: string) => filtering || expandedDatabaseGroups.has(key);
  const finishedOf = (tabId: string) => finishedElsewhere.find((entry) => entry.tabId === tabId);
  // 데이터베이스 테이블(SQLite 파일과 연결)만 구조 변경을 검사한다.

  // 영역의 header에도 보인다: 영역은 자주 닫혀 있고, 프로젝트를 열 때도 검사가 돈다.
  const changedSources = Object.keys(schemaCheck?.sources ?? {}).length;
  const formatBadge = (format: DataSource["format"]) => <Badge>{enumLabel(copy.formats, format)}</Badge>;

  const sourceMenuItems = (source: DataSource): MenuItemSpec[] => [
    { key: "metadata", label: columnMetadataCopy.columnMetadata, onSelect: () => onOpenColumnMetadata(source) },
    ...(supportsTextImportSettings(source)
      ? [{ key: "text-import", label: copy.textImportSettings, onSelect: () => onOpenTextImportSettings(source) }]
      : []),
    ...((source.id === selectedDataSource?.id && source.provider === "ODBC") || schemaCheck?.sources[source.id]
      ? [{ key: "refresh", label: copy.refreshDatabaseSchema, onSelect: () => onRefreshDatabaseSchema(source) }]
      : []),
    { key: "remove", label: copy.removeDataSource, danger: true, separatorBefore: true, onSelect: () => onRequestDataSourceRemove(source) },
  ];

  const changeText = (change: SourceSchemaChange): string => {
    if (change.kind === "MISSING") return copy.sourceMissing;
    const parts = [
      change.addedColumns.length ? copy.changeAdded(change.addedColumns.join(", ")) : "",
      change.removedColumns.length ? copy.changeRemoved(change.removedColumns.join(", ")) : "",
      change.retypedColumns.length ? copy.changeRetyped(change.retypedColumns.join(", ")) : "",
      change.keysChanged ? copy.changeKeys : "",
    ].filter(Boolean);
    return change.sampled ? copy.sourceMaybeChanged(parts.join(", ")) : copy.sourceChanged(parts.join(", "));
  };

  // MongoDB 연결 묶음의 개수는 컬렉션으로 센다.
  const countOf = (sources: readonly DataSource[]) => `${sources.length} ${sources.every(isDocumentSource) ? copy.collections : copy.tables}`;
  const renderSource = (source: DataSource, nested: boolean, underSchema = false) => {
    const label = underSchema ? schemaTableName(source) : nested ? relationalTableName(source) : source.displayName;
    const columnMatch = matched.columnMatches.get(source.id);
    const indexCount = source.relationalMetadata?.indexes.length ?? 0;
    const change = schemaCheck?.sources[source.id];
    const changeMark = change ? <Badge tone="warning" title={changeText(change)}>!</Badge> : null;
    const expandKey = sourceExpandKey(source.id);
    const isSelected = source.id === selectedDataSource?.id;
    const toggle = () => {
      if (!isSelected) onSelectDataSource(source.id);
      onToggleDatabaseGroup(expandKey);
    };
    return (
      <TreeGroup
        key={source.id}
        id={`source-schema-${source.id}`}
        label={label}
        title={change ? `${label} - ${changeText(change)}` : undefined}
        leading={nested ? changeMark ?? undefined : <>{changeMark}{formatBadge(source.format)}</>}
        meta={columnMatch ? copy.dataFilterColumnMatch(columnMatch.join(", "))
          : nested && source.sourceKind === "DATABASE_CONNECTION" && indexCount > 0 ? `${indexCount} ${copy.indexCount}` : undefined}
        selected={isSelected}
        expanded={expandedDatabaseGroups.has(expandKey)}
        onToggle={toggle}
        actions={(
          <Menu
            label={`${columnMetadataCopy.sourceActions}: ${source.displayName}`}
            open={dataSourceMenuId === source.id}
            disabled={isSaving}
            items={sourceMenuItems(source)}
            onToggle={() => onToggleDataSourceMenu(source.id)}
            onClose={onCloseMenus}
          />
        )}
      >
        <SourceColumns source={source} copy={copy} locale={props.locale} columnMetadataCopy={columnMetadataCopy}
          metadataCacheStatus={isSelected ? props.metadataCacheStatus : null}
          metadataCacheError={isSelected ? props.metadataCacheError : null}
          onEditColumn={(fieldName) => onOpenColumnMetadata(source, fieldName)} />
      </TreeGroup>
    );
  };

  const renderUnreadableSource = (record: UnreadableRecord) => {
    const label = record.name || copy.unreadable.data;
    return (
      <ListItem
        key={record.id}
        label={label}
        title={`${label} - ${copy.unreadable.dataHint}`}
        disabled
        leading={<Badge tone="warning" title={copy.unreadable.dataHint}>!</Badge>}
        onSelect={() => undefined}
        actions={(
          <Menu
            label={`${columnMetadataCopy.sourceActions}: ${label}`}
            open={dataSourceMenuId === record.id}
            disabled={isSaving}
            items={[{ key: "remove", label: copy.removeDataSource, danger: true, onSelect: () => onRequestDataSourceRemove({ id: record.id, displayName: label }) }]}
            onToggle={() => onToggleDataSourceMenu(record.id)}
            onClose={onCloseMenus}
          />
        )}
      />
    );
  };

  const renderFolderFile = (entry: FolderFileEntry): ReactNode => {
    if (entry.sources.length === 1) return renderSource(entry.sources[0], false);
    return (
      <TreeGroup
        key={entry.key}
        id={`folder-file-${entry.key}`}
        label={entry.name}
        leading={formatBadge(entry.sources[0].format)}
        meta={`${entry.sources.length} ${copy.folderFileTables}`}
        expanded={isOpen(entry.key)}
        onToggle={() => onToggleDatabaseGroup(entry.key)}
      >
        {entry.sources.map((source) => renderSource(source, true))}
      </TreeGroup>
    );
  };

  const renderFolder = (entry: FolderDirectoryEntry): ReactNode => (
    <TreeGroup
      key={entry.key}
      id={`folder-contents-${entry.key}`}
      label={entry.name}
      icon={Folder}
      meta={`${countFolderItems(entry)} ${copy.folderItems}`}
      expanded={isOpen(entry.key)}
      onToggle={() => onToggleDatabaseGroup(entry.key)}
    >
      {entry.children.map((child) => child.kind === "folder" ? renderFolder(child) : renderFolderFile(child))}
    </TreeGroup>
  );

  const renderEntry = (entry: DataSourceSidebarEntry): ReactNode => {
    if (entry.kind === "source") return renderSource(entry.source, false);
    if (entry.kind === "folder") return renderFolder(entry);
    return (
      <TreeGroup
        key={entry.group.key}
        id={`database-source-group-${entry.group.key}`}
        label={entry.group.name}
        icon={Database}
        meta={countOf(entry.group.sources)}
        expanded={isOpen(entry.group.key)}
        onToggle={() => onToggleDatabaseGroup(entry.group.key)}
      >
        {entry.group.schemas
          ? entry.group.schemas.map(renderSchema)
          : entry.group.sources.map((source) => renderSource(source, true))}
      </TreeGroup>
    );
  };

  const renderSchema = (schema: SchemaSourceGroup): ReactNode => (
    <TreeGroup
      key={schema.key}
      id={`database-schema-${schema.key}`}
      label={schema.name}
      meta={countOf(schema.sources)}
      expanded={isOpen(schema.key)}
      onToggle={() => onToggleDatabaseGroup(schema.key)}
    >
      {schema.sources.map((source) => renderSource(source, true, true))}
    </TreeGroup>
  );

  const addDataLabel = copy.addDataSourceButtonLabel;

  return (
    <aside className="sidebar" aria-label={copy.projectNavigation}>
      <section className="sidebar-section">
        <SectionHeader
          id="sidebar-workspaces-content"
          title={copy.workspaces}
          expanded={sidebarSections.workspaces}
          onToggle={() => onToggleSidebarSection("workspaces")}
          action={<IconButton icon={Plus} label={copy.createWorkspace} disabled={isSaving} onClick={onCreateWorkspace} />}
        />
        {sidebarSections.workspaces && (
          <div id="sidebar-workspaces-content">
            {workspaces.length === 0 ? (
              <p className="sidebar-hint">{copy.noProjectSidebarHint}</p>
            ) : (
              <nav className="ui-list" aria-label={copy.workspaces}>
                {workspaces.map((workspace) => {
                  const isSelected = workspace.id === selectedWorkspace?.id;
                  const isRunningHere = running?.workspaceId === workspace.id;
                  // 프로젝트가 닫혀 있으면(채팅 목록이 안 보이면) 그 안의 실행·새 답을 프로젝트 줄에 단다.
                  const finishedHere = !isSelected && finishedElsewhere.find((entry) => entry.workspaceId === workspace.id);
                  return (
                    <div key={workspace.id}>
                      <ListItem
                        label={workspace.name}
                        title={`${workspace.name} - ${projectKindLabel(workspace.accessModel, copy)}`}
                        meta={!isSelected && isRunningHere ? <Badge tone="info">{copy.chatRunning}</Badge>
                          : finishedHere ? <Badge tone={finishedHere.failed ? "danger" : "success"}>{finishedHere.failed ? copy.chatFailed : copy.chatNewAnswer}</Badge>
                          : undefined}
                        selected={isSelected}
                        disabled={isSaving}
                        aria-expanded={isSelected}
                        onSelect={() => onSelectWorkspace(workspace.id)}
                        actions={(
                          <Menu
                            label={`${copy.workspaceActions}: ${workspace.name}`}
                            open={workspaceMenuId === workspace.id}
                            disabled={isSaving}
                            items={[
                              { key: "rename", label: copy.renameWorkspace, onSelect: () => onRenameWorkspace(workspace) },
                              { key: "delete", label: isRunningHere ? copy.deleteWhileRunning(copy.deleteWorkspace) : copy.deleteWorkspace, danger: true, separatorBefore: true, disabled: isRunningHere, onSelect: () => onDeleteWorkspace(workspace) },
                            ]}
                            onToggle={() => onToggleWorkspaceMenu(workspace.id)}
                            onClose={onCloseMenus}
                          />
                        )}
                      />
                      {isSelected && (
                        <div className="project-children">
                          <div className="sidebar-group">
                            <SectionHeader
                              id="sidebar-chat-sessions-content"
                              title={copy.analysisTabs}
                              level={3}
                              expanded={sidebarSections.chatSessions}
                              onToggle={() => onToggleSidebarSection("chatSessions")}
                              action={<IconButton icon={Plus} label={copy.createTab} disabled={isSaving} onClick={onCreateChat} />}
                            />
                            {sidebarSections.chatSessions && (
                              <section id="sidebar-chat-sessions-content" aria-label={copy.analysisTabs}>
                                {tabs.length === 0 ? (
                                  <p className="sidebar-hint"><strong>{copy.noChat}</strong>{copy.noChatDescription}</p>
                                ) : (
                                  <ul className="ui-list">
                                    {tabs.map((tab) => {
                                      const isRunningChat = running?.tabId === tab.id;
                                      const finished = finishedOf(tab.id);
                                      return (
                                      <li key={tab.id}>
                                        <ListItem
                                          label={tab.title}
                                          icon={MessageSquare}
                                          meta={isRunningChat ? <Badge tone="info">{copy.chatRunning}</Badge>
                                            : finished ? <Badge tone={finished.failed ? "danger" : "success"}>{finished.failed ? copy.chatFailed : copy.chatNewAnswer}</Badge>
                                            : undefined}
                                          selected={tab.id === selectedTabId}
                                          disabled={isSaving}
                                          aria-current={tab.id === selectedTabId ? "page" : undefined}
                                          onSelect={() => onSelectChat(tab.id)}
                                          actions={(
                                            <Menu
                                              label={`${copy.chatActions}: ${tab.title}`}
                                              open={chatMenuId === tab.id}
                                              disabled={isSaving}
                                              items={[
                                                { key: "rename", label: copy.renameTab, disabled: isSaving, onSelect: () => onRenameChat(tab) },
                                                { key: "delete", label: isRunningChat ? copy.deleteWhileRunning(copy.closeTab) : copy.closeTab, danger: true, separatorBefore: true, disabled: isSaving || isRunningChat, onSelect: () => onDeleteChat(tab) },
                                              ]}
                                              onToggle={() => onToggleChatMenu(tab.id)}
                                              onClose={onCloseMenus}
                                            />
                                          )}
                                        />
                                      </li>
                                      );
                                    })}
                                  </ul>
                                )}
                              </section>
                            )}
                          </div>
                          <div className="sidebar-group">
                            <SectionHeader
                              id="sidebar-data-sources-content"
                              title={copy.projectData}
                              level={3}
                              expanded={sidebarSections.dataSources}
                              onToggle={() => onToggleSidebarSection("dataSources")}
                              action={(
                                <>
                                  {changedSources > 0 && <Badge tone="warning" title={copy.sourcesChanged(changedSources)}>{changedSources}</Badge>}
                                  {dataSources.length > 0 && (
                                    <IconButton icon={RefreshCw} label={copy.checkSourceChanges} disabled={isSaving} onClick={onCheckSourceChanges} />
                                  )}
                                  <IconButton icon={Plus} label={addDataLabel} disabled={isSaving} onClick={onCreateDataSource} />
                                </>
                              )}
                            />
                            {sidebarSections.dataSources && (
                              <div id="sidebar-data-sources-content">
                                {dataSources.length >= DATA_FILTER_MIN_SOURCES && (
                                  <div className="sidebar-filter">
                                    <TextInput
                                      type="search"
                                      aria-label={copy.dataFilterLabel}
                                      placeholder={copy.dataFilterPlaceholder}
                                      value={dataQuery}
                                      onChange={(event) => setDataQuery(event.target.value)}
                                      onKeyDown={(event) => { if (event.key === "Escape" && dataQuery) { event.preventDefault(); setDataQuery(""); } }}
                                    />
                                    {filtering && (
                                      <p className="sidebar-hint" role="status">
                                        {matched.sources.length > 0 ? copy.dataFilterCount(matched.sources.length, dataSources.length) : copy.dataFilterNoMatch}
                                      </p>
                                    )}
                                  </div>
                                )}
                                {dataSources.length + unreadableSources.length === 0 ? (
                                  <p className="sidebar-hint"><strong>{copy.noDataSources}</strong>{copy.dataSourcesDescription(selectedWorkspace?.accessModel ?? "FILES")}</p>
                                ) : shownEntries.length + unreadableSources.length > 0 && (
                                  <nav className="ui-list" aria-label={copy.projectData}>
                                    {shownEntries.map(renderEntry)}
                                    {unreadableSources.map(renderUnreadableSource)}
                                  </nav>
                                )}
                                {draftProgress && (
                                  <p className="sidebar-hint" role="status">{copy.draftProgress(draftProgress.done, draftProgress.total)}</p>
                                )}
                                {unzonedTimeColumns && unzonedTimeColumns.columns > 0 && onSetTimeZones && (
                                  <div className="sidebar-hint sidebar-time-zones" role="status">
                                    <p>{copy.unzonedTimeColumns(unzonedTimeColumns.columns, unzonedTimeColumns.tables)}</p>
                                    <Button variant="secondary" disabled={isSaving} onClick={onSetTimeZones}>{copy.setTimeZones}</Button>
                                  </div>
                                )}
                                {schemaCheck && schemaCheck.newTables.length > 0 && (
                                  <p className="sidebar-hint">{copy.newTablesFound(schemaCheck.newTables.length, schemaCheck.newTables.join(", "))}</p>
                                )}
                                {schemaCheck && schemaCheck.unreachable > 0 && (
                                  <p className="sidebar-hint">{copy.unreachableConnections(schemaCheck.unreachable)}</p>
                                )}
                              </div>
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  );
                })}
              </nav>
            )}
          </div>
        )}
      </section>
    </aside>
  );
}

function SectionHeader({ id, title, level = 2, expanded, onToggle, action }: {
  id: string;
  title: string;
  level?: 2 | 3;
  expanded: boolean;
  onToggle: () => void;
  action?: ReactNode;
}) {
  const Heading = level === 3 ? "h3" : "h2";
  return (
    <div className={level === 3 ? "sidebar-group-header" : "sidebar-section-header"}>
      <Heading>
        <button type="button" className="sidebar-section-toggle" aria-expanded={expanded} aria-controls={id} onClick={onToggle}>
          <ChevronDown size={16} aria-hidden="true" />
          <span className="truncate">{title}</span>
        </button>
      </Heading>
      {action}
    </div>
  );
}
