#[cfg(target_os = "windows")]
use crate::odbc::OdbcQueryableAdapter;
mod analysis_repository;
mod chart_image_repository;
mod chart_style_repository;
mod chatgpt_repository;
mod cloud_account_repository;
pub(crate) use chatgpt_repository::{is_client_id, ChatgptLogin, REQUEST_SIGN_IN_FIELD};
mod code_map_repository;

mod dashboard_repository;
mod global_metadata_repository;
#[cfg(all(test, target_os = "windows"))]
mod legacy_projects;
mod metric_definition_read;
mod llm_repository;
mod migrations;
mod metadata_draft_repository;
mod note_repository;
mod preference_repository;
pub mod saved_copies;
mod schema_check_repository;
#[cfg(target_os = "windows")]
pub use dashboard_repository::DashboardTileRefreshTarget;
pub(crate) use schema_check_repository::read_odbc_tables;
mod session_repository;
mod settings;
mod source_repository;
mod state_repository;
use crate::queryable::{QueryableDataSourceAdapter, QueryableTable, SqliteQueryableAdapter};
use crate::{
    data_source::{
        classify_event_fields, event_field_bindings, event_log_capabilities, preview_source_page,
        profile_source, search_local_event_source, semantic_metadata_with_event_bindings,
        ColumnMetadata, DataPreview, DataPreviewPresentation, DataSource, DataSourceUpdateMode,
        DetectionEvidence, EventQuery, EventQueryResult, MetadataCacheStatus, RelationalMetadata,
        SemanticMetadataOrigin, SemanticType, SourceMetadataCache, SourceReference, SourceSchema,
        SourceStatistics, TextImportSettings,
    },
    relational_capabilities, relational_table_display_name, AnalysisRun, UnreadableRecord, UnreadableRecordKind,
};
use rusqlite::{params, Connection};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::Mutex,
    time::UNIX_EPOCH,
};

pub struct AppDatabase {
    connection: Mutex<Connection>,
    /// 내부 sidecar 저장 경계. 분석 결과에는 들어가지 않는다.
    pub(crate) database_path: PathBuf,
    /// SQLite 파일의 상위 폴더. 프로젝트별 폴더(차트 이미지)가 이 root 아래에 있다.
    pub(crate) artifact_root: PathBuf,
}

const LOCAL_PROFILE_FORMAT_REVISION: &str = "2";

fn schemas_match_exactly_ignoring_field_order(
    profile_schema: &SourceSchema,
    source_schema: &SourceSchema,
) -> bool {
    if profile_schema.fields.len() != source_schema.fields.len() {
        return false;
    }

    let profile_fields = profile_schema
        .fields
        .iter()
        .map(|field| (&field.name, &field.data_type))
        .collect::<std::collections::BTreeSet<_>>();
    let source_fields = source_schema
        .fields
        .iter()
        .map(|field| (&field.name, &field.data_type))
        .collect::<std::collections::BTreeSet<_>>();
    profile_fields == source_fields
}

fn schema_profile_matches_source(
    profile_format: &str,
    profile_schema: &SourceSchema,
    source: &DataSource,
) -> bool {
    profile_format == source.format
        && schemas_match_exactly_ignoring_field_order(profile_schema, &source.schema)
}

fn semantic_type_for_event_role(role: &str) -> SemanticType {
    match role {
        "timestamp" => SemanticType::EventTime,
        "severity" => SemanticType::Category,
        "service" => SemanticType::EntityName,
        "message" => SemanticType::FreeText,
        "endpoint" => SemanticType::Url,
        "status" => SemanticType::StatusCode,
        "latency" => SemanticType::Duration,
        "trace_id" => SemanticType::Identifier,
        // EventFieldBinding 검증이 이 경우를 막는다. 예전 상태에 알 수 없는 역할이
        // 있어도 저장된 메타데이터를 안전하게 유지한다.
        _ => SemanticType::Custom,
    }
}

/// Tauri `identifier`(tauri.conf.json). 기본 데이터 폴더는 `<Roaming AppData>\<identifier>`이며,
/// Tauri의 `app_data_dir()`이 쓰는 위치와 같다.
pub(crate) const APP_IDENTIFIER: &str = "com.aida.workspace";

/// AIDA의 데이터 폴더를 정하는 유일한 곳. 데이터베이스와 단일 인스턴스
/// lock이 모두 그 결과를 쓴다. 폴더를 만들고 정규화하므로 상대 경로,
/// `.`/`..` 구간, 대소문자가 하나의 실제 폴더로 풀린다.
pub(crate) fn resolve_app_data_dir(override_dir: Option<std::ffi::OsString>) -> Result<PathBuf, String> {
    let directory = match override_dir {
        Some(directory) => PathBuf::from(directory),
        None => default_app_data_dir()?,
    };
    fs::create_dir_all(&directory)
        .map_err(|_| "Unable to create the application data directory.".to_string())?;
    let canonical = fs::canonicalize(&directory)
        .map_err(|_| "Unable to resolve the application data directory.".to_string())?;
    // 같은 폴더가 항상 같게 읽히도록 `\\?\` verbatim 접두어를 뺀다.
    Ok(canonical
        .to_str()
        .and_then(|text| text.strip_prefix(r"\\?\"))
        .filter(|rest| !rest.starts_with("UNC\\"))
        .map(PathBuf::from)
        .unwrap_or(canonical))
}

#[cfg(target_os = "windows")]
fn default_app_data_dir() -> Result<PathBuf, String> {
    use windows::Win32::UI::Shell::{FOLDERID_RoamingAppData, SHGetKnownFolderPath, KF_FLAG_DEFAULT};
    let roaming = unsafe { SHGetKnownFolderPath(&FOLDERID_RoamingAppData, KF_FLAG_DEFAULT, None) }
        .map_err(|_| "Unable to resolve the application data directory.".to_string())?;
    let path = unsafe { roaming.to_string() };
    unsafe { windows::Win32::System::Com::CoTaskMemFree(Some(roaming.0 as *const _)) };
    Ok(PathBuf::from(path.map_err(|_| "Unable to resolve the application data directory.".to_string())?).join(APP_IDENTIFIER))
}

#[cfg(not(target_os = "windows"))]
fn default_app_data_dir() -> Result<PathBuf, String> {
    Err("AIDA resolves its default data folder on Windows only; set AIDA_APP_DATA_DIR.".to_string())
}

/// 저장된 JSON 칸. 읽지 못하면 None(그 항목만 읽지 못한 것으로 둔다).
fn saved_json<T: serde::de::DeserializeOwned>(row: &rusqlite::Row<'_>, index: usize) -> Option<T> {
    serde_json::from_str(&row.get::<_, String>(index).ok()?).ok()
}

/// 읽지 못한 항목의 이름표에 쓰는 글. 글자가 깨져 있어도 읽을 수 있는 만큼 읽는다.
fn saved_text(row: &rusqlite::Row<'_>, index: usize) -> String {
    match row.get_ref(index) {
        Ok(rusqlite::types::ValueRef::Text(bytes)) => String::from_utf8_lossy(bytes).into_owned(),
        _ => String::new(),
    }
}

fn split_unreadable<T>(rows: Vec<Result<T, UnreadableRecord>>) -> (Vec<T>, Vec<UnreadableRecord>) {
    let mut unreadable = Vec::new();
    let readable = rows.into_iter().filter_map(|row| row.map_err(|record| unreadable.push(record)).ok()).collect();
    (readable, unreadable)
}

impl AppDatabase {
    pub fn open_at(database_path: PathBuf) -> Result<Self, String> {
        let artifact_root = database_path
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."))
            .to_path_buf();
        let database = Self {
            connection: Mutex::new(
                Connection::open(&database_path)
                    .map_err(|_| "Unable to open the workspace database.".to_string())?,
            ),
            artifact_root,
            database_path,
        };
        database.migrate()?;
        // 예전 빌드는 분석마다 대시보드 파일 하나를 썼다. 그것들은
        // 프로젝트 대시보드로 대체된다. 정리에 실패하면 다음 시작 때
        // 다시 시도하며, workspace 열기를 막지 않는다.
        let _ = database.remove_legacy_session_dashboards();
        #[cfg(target_os = "windows")]
        {
            // 이전 vault 오류로 미룬 고아 credential 정리를 다시 시도한다.
            let _ = database.cleanup_orphaned_direct_database_connections();
            // 계정 없이 저장된 예전 BigQuery 연결을 저장된 클라우드 계정으로 옮긴다. 옮기지 못한 연결은 예전대로 쓰이고 다음 시작 때 다시 시도한다.
            let _ = database.migrate_cloud_connections_to_accounts();
        }
        Ok(database)
    }

    fn migrate(&self) -> Result<(), String> {
        let connection = self.lock()?;
        connection
            .execute_batch(
                "
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS workspaces (
                    id TEXT PRIMARY KEY NOT NULL,
                    name TEXT NOT NULL,
                    access_model TEXT NOT NULL DEFAULT 'FILES' CHECK (access_model IN ('FILES', 'FOLDER', 'CLOUD', 'DATABASE', 'NOSQL')),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS analysis_tabs (
                    id TEXT PRIMARY KEY NOT NULL,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    active_view TEXT NOT NULL DEFAULT 'analysis',
                    command_text TEXT NOT NULL DEFAULT '',
                    last_command TEXT
                );
                CREATE INDEX IF NOT EXISTS analysis_tabs_workspace_position
                    ON analysis_tabs(workspace_id, position);
                CREATE TABLE IF NOT EXISTS analysis_runs (
                    id TEXT PRIMARY KEY NOT NULL,
                    tab_id TEXT NOT NULL REFERENCES analysis_tabs(id) ON DELETE CASCADE,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    request_text TEXT NOT NULL,
                    selected_source_ids_json TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    repaired INTEGER NOT NULL DEFAULT 0,
                    repair_note TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS analysis_runs_tab_created
                    ON analysis_runs(tab_id, created_at DESC, id DESC);
                CREATE TABLE IF NOT EXISTS data_sources (
                    id TEXT PRIMARY KEY NOT NULL,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    display_name TEXT NOT NULL,
                    source_kind TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT 'LOCAL_FILESYSTEM',
                    format TEXT NOT NULL,
                    modality TEXT NOT NULL,
                    freshness TEXT NOT NULL,
                    update_mode TEXT NOT NULL DEFAULT 'STATIC',
                    text_import_json TEXT NOT NULL DEFAULT 'null',
                    schema_json TEXT NOT NULL,
                    relational_metadata_json TEXT NOT NULL DEFAULT 'null',
                    semantic_metadata_json TEXT NOT NULL,
                    column_metadata_json TEXT NOT NULL DEFAULT '[]',
                    log_parser_profile_id TEXT,
                    global_metadata_profile_id TEXT,
                    global_metadata_binding TEXT CHECK (global_metadata_binding IN ('LINKED', 'COPIED')),
                    capabilities_json TEXT NOT NULL,
                    source_reference_json TEXT NOT NULL,
                    adapter_type TEXT NOT NULL,
                    detection_method TEXT NOT NULL,
                    detection_detail TEXT NOT NULL,
                    metadata_cache_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS data_sources_workspace_created
                    ON data_sources(workspace_id, created_at, id);
                CREATE TABLE IF NOT EXISTS schema_profiles (
                    id TEXT PRIMARY KEY NOT NULL,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    format TEXT NOT NULL,
                    structure_fingerprint TEXT NOT NULL,
                    schema_json TEXT NOT NULL DEFAULT '{\"structureKind\":\"UNKNOWN\",\"fields\":[]}',
                    column_metadata_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(workspace_id, name)
                );
                CREATE INDEX IF NOT EXISTS schema_profiles_workspace_name
                    ON schema_profiles(workspace_id, name);
                CREATE TABLE IF NOT EXISTS global_metadata_profiles (
                    id TEXT PRIMARY KEY NOT NULL,
                    name TEXT NOT NULL,
                    schema_signature TEXT NOT NULL UNIQUE,
                    schema_json TEXT NOT NULL,
                    column_metadata_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS global_metadata_profiles_name
                    ON global_metadata_profiles(name, id);
                CREATE TABLE IF NOT EXISTS log_parser_profiles (
                    id TEXT PRIMARY KEY NOT NULL,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    format TEXT NOT NULL,
                    field_bindings_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(workspace_id, name)
                );
                CREATE INDEX IF NOT EXISTS log_parser_profiles_workspace_name
                    ON log_parser_profiles(workspace_id, name);
                CREATE TABLE IF NOT EXISTS database_connections (
                    id TEXT PRIMARY KEY NOT NULL,
                    provider TEXT NOT NULL,
                    sqlite_path TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS queryable_connections (
                    id TEXT PRIMARY KEY NOT NULL,
                    provider TEXT NOT NULL,
                    locator TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS project_dashboards (
                    id TEXT PRIMARY KEY NOT NULL,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    refresh_mode TEXT NOT NULL DEFAULT 'STATIC' CHECK (refresh_mode IN ('STATIC', 'LIVE')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS project_dashboards_workspace_created
                    ON project_dashboards(workspace_id, created_at, id);
                CREATE TABLE IF NOT EXISTS dashboard_tiles (
                    id TEXT PRIMARY KEY NOT NULL,
                    dashboard_id TEXT NOT NULL REFERENCES project_dashboards(id) ON DELETE CASCADE,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    source_run_id TEXT,
                    request_text TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    chart_spec_json TEXT NOT NULL,
                    snapshot_at TEXT NOT NULL,
                    refresh_error TEXT CHECK (refresh_error IN ('SOURCE_UNAVAILABLE', 'FIELDS_CHANGED', 'REFRESH_FAILED')),
                    scope_json TEXT
                );
                CREATE INDEX IF NOT EXISTS dashboard_tiles_dashboard_position
                    ON dashboard_tiles(dashboard_id, position, id);
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY NOT NULL,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS metadata_drafts (
                    source_id TEXT PRIMARY KEY NOT NULL REFERENCES data_sources(id) ON DELETE CASCADE,
                    structure_fingerprint TEXT NOT NULL,
                    overview TEXT,
                    observed_values_json TEXT,
                    observed_columns_json TEXT,
                    observed_time_ranges_json TEXT,
                    observed_fingerprint TEXT,
                    observation_round INTEGER NOT NULL DEFAULT 0,
                    code_maps_json TEXT,
                    code_map_decisions_json TEXT,
                    failure TEXT,
                    drafted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS source_notes (
                    source_id TEXT PRIMARY KEY NOT NULL REFERENCES data_sources(id) ON DELETE CASCADE,
                    workspace_id TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    definitions_json TEXT,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS answer_preferences (
                    id TEXT PRIMARY KEY NOT NULL,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    tab_id TEXT NOT NULL REFERENCES analysis_tabs(id) ON DELETE CASCADE,
                    run_id TEXT NOT NULL REFERENCES analysis_runs(id) ON DELETE CASCADE,
                    text TEXT NOT NULL,
                    terms_json TEXT NOT NULL DEFAULT '[]',
                    source_ids_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TEXT,
                    use_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS answer_preferences_workspace
                    ON answer_preferences(workspace_id, last_used_at, created_at);
                CREATE TABLE IF NOT EXISTS chart_style_defaults (
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    chart_kind TEXT NOT NULL,
                    option_key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    tab_id TEXT NOT NULL REFERENCES analysis_tabs(id) ON DELETE CASCADE,
                    run_id TEXT NOT NULL REFERENCES analysis_runs(id) ON DELETE CASCADE,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (workspace_id, chart_kind, option_key)
                );
                -- 예전 내 템플릿(2026-12-03). 템플릿 기능은 2026-12-18에 없앴고 더 읽지 않는다. 사용자가 저장한 행은 지우지 않고 둔다.
                CREATE TABLE IF NOT EXISTS dashboard_templates (
                    id TEXT PRIMARY KEY NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    frame_kind TEXT NOT NULL,
                    areas_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS app_chart_style_defaults (
                    chart_kind TEXT NOT NULL,
                    option_key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (chart_kind, option_key)
                );
                CREATE TABLE IF NOT EXISTS llm_usage_events (
                    id TEXT PRIMARY KEY NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    workspace_id TEXT,
                    analysis_run_id TEXT,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    outcome TEXT NOT NULL CHECK (outcome IN ('PLANNED', 'NO_MATCHING_DATA', 'FAILED', 'METADATA_DRAFT')),
                    calls INTEGER NOT NULL,
                    attempts INTEGER NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    stage_seconds_json TEXT
                );
                ",
            )
            .map_err(|error| format!("Unable to initialise the workspace database: {error}"))?;

        let has_workspace_access_model: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('workspaces') WHERE name = 'access_model')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Workspace database schema: {error}"))?;
        if !has_workspace_access_model {
            connection
                .execute(
                    "ALTER TABLE workspaces ADD COLUMN access_model TEXT NOT NULL DEFAULT 'FILES' CHECK (access_model IN ('FILES', 'FOLDER', 'CLOUD', 'DATABASE', 'NOSQL'))",
                    [],
                )
                .map_err(|error| format!("Unable to migrate the Workspace database schema: {error}"))?;
        }

        // 사용자가 맞는 답으로 표시한 실행(풀이 예시로 재사용). 예전 실행은 모두 NULL.
        let has_run_confirmation: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('analysis_runs') WHERE name = 'confirmed_at')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the analysis history schema: {error}"))?;
        if !has_run_confirmation {
            connection
                .execute("ALTER TABLE analysis_runs ADD COLUMN confirmed_at TEXT", [])
                .map_err(|error| format!("Unable to migrate the analysis history schema: {error}"))?;
        }

        let has_tile_scope: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('dashboard_tiles') WHERE name = 'scope_json')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Dashboard database schema: {error}"))?;
        if !has_tile_scope {
            connection
                .execute("ALTER TABLE dashboard_tiles ADD COLUMN scope_json TEXT", [])
                .map_err(|error| format!("Unable to migrate the Dashboard database schema: {error}"))?;
        }

        // 카드의 계산한 질문과 사용자가 정한 크기(2026-12-02, 대시보드 수동 배치). 예전 카드는 둘 다 없다.
        for (column, ddl) in [
            ("question", "ALTER TABLE dashboard_tiles ADD COLUMN question TEXT"),
            ("layout_json", "ALTER TABLE dashboard_tiles ADD COLUMN layout_json TEXT"),
        ] {
            let exists: bool = connection
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM pragma_table_info('dashboard_tiles') WHERE name = ?1)",
                    [column],
                    |row| row.get(0),
                )
                .map_err(|error| format!("Unable to inspect the Dashboard database schema: {error}"))?;
            if !exists {
                connection
                    .execute(ddl, [])
                    .map_err(|error| format!("Unable to migrate the Dashboard database schema: {error}"))?;
            }
        }

        // 대시보드 판의 테마(2026-12-03). 없으면(NULL) 앱 테마를 따른다.
        let has_dashboard_theme: bool = connection
            .query_row("SELECT EXISTS(SELECT 1 FROM pragma_table_info('project_dashboards') WHERE name = 'theme')", [], |row| row.get(0))
            .map_err(|error| format!("Unable to inspect the Dashboard database schema: {error}"))?;
        if !has_dashboard_theme {
            connection
                .execute("ALTER TABLE project_dashboards ADD COLUMN theme TEXT", [])
                .map_err(|error| format!("Unable to migrate the Dashboard database schema: {error}"))?;
        }

        // 대시보드의 틀·자리(2026-12-03, 판 하나에 JSON)와 카드별 자리(카드에 JSON). 예전 대시보드는 둘 다 없다(자유 배치).
        for (table, column, ddl) in [
            ("project_dashboards", "frame_json", "ALTER TABLE project_dashboards ADD COLUMN frame_json TEXT"),
            ("dashboard_tiles", "placement_json", "ALTER TABLE dashboard_tiles ADD COLUMN placement_json TEXT"),
        ] {
            let exists: bool = connection
                .query_row("SELECT EXISTS(SELECT 1 FROM pragma_table_info(?1) WHERE name = ?2)", [table, column], |row| row.get(0))
                .map_err(|error| format!("Unable to inspect the Dashboard database schema: {error}"))?;
            if !exists {
                connection
                    .execute(ddl, [])
                    .map_err(|error| format!("Unable to migrate the Dashboard database schema: {error}"))?;
            }
        }

        // 모니터링 대시보드(2026-12-18): 카드 크기 단계·사용자 카드 이름·새 실패 분류(예전 `refresh_error`의 CHECK가 새 값을 막아
        // 새 칸에 쓴다), 새로 고침 기록. 예전 판 모양·테마·자유 배치 칸(theme, frame_json, layout_json, placement_json)은 더 읽지 않고 남겨 둔다.
        for (column, ddl) in [
            ("size", "ALTER TABLE dashboard_tiles ADD COLUMN size TEXT"),
            ("title", "ALTER TABLE dashboard_tiles ADD COLUMN title TEXT"),
            ("refresh_failure", "ALTER TABLE dashboard_tiles ADD COLUMN refresh_failure TEXT"),
            // 칸 크기(2026-12-19): 가로 칸 수·세로 줄 수. 없으면 예전 크기 단계(size)를 가로 칸으로 읽고, 그것도 없으면 카드 종류로.
            ("grid_width", "ALTER TABLE dashboard_tiles ADD COLUMN grid_width INTEGER"),
            ("grid_height", "ALTER TABLE dashboard_tiles ADD COLUMN grid_height INTEGER"),
            // 지표 빌더(2026-12-19): 직접 만든 카드의 정의(MetricDefinition JSON). 채팅 결과에서 온 카드는 NULL.
            ("definition_json", "ALTER TABLE dashboard_tiles ADD COLUMN definition_json TEXT"),
        ] {
            let exists: bool = connection
                .query_row("SELECT EXISTS(SELECT 1 FROM pragma_table_info('dashboard_tiles') WHERE name = ?1)", [column], |row| row.get(0))
                .map_err(|error| format!("Unable to inspect the Dashboard database schema: {error}"))?;
            if !exists {
                connection
                    .execute(ddl, [])
                    .map_err(|error| format!("Unable to migrate the Dashboard database schema: {error}"))?;
            }
        }
        connection
            .execute_batch(
                "CREATE TABLE IF NOT EXISTS dashboard_snapshots (
                    id TEXT PRIMARY KEY NOT NULL,
                    dashboard_id TEXT NOT NULL REFERENCES project_dashboards(id) ON DELETE CASCADE,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    taken_at TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    card_count INTEGER NOT NULL,
                    failed_count INTEGER NOT NULL,
                    cards_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS dashboard_snapshots_dashboard_taken
                    ON dashboard_snapshots(dashboard_id, taken_at, id);",
            )
            .map_err(|error| format!("Unable to migrate the Dashboard database schema: {error}"))?;

        let has_provider: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('data_sources') WHERE name = 'provider')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Data Source database schema: {error}"))?;
        if !has_provider {
            connection
                .execute(
                    "ALTER TABLE data_sources ADD COLUMN provider TEXT NOT NULL DEFAULT 'LOCAL_FILESYSTEM'",
                    [],
                )
                .map_err(|error| format!("Unable to migrate the Data Source database schema: {error}"))?;
        }
        let has_column_metadata: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('data_sources') WHERE name = 'column_metadata_json')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Data Source database schema: {error}"))?;
        if !has_column_metadata {
            connection
                .execute(
                    "ALTER TABLE data_sources ADD COLUMN column_metadata_json TEXT NOT NULL DEFAULT '[]'",
                    [],
                )
                .map_err(|error| format!("Unable to migrate the Data Source database schema: {error}"))?;
        }
        let has_relational_metadata: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('data_sources') WHERE name = 'relational_metadata_json')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Data Source database schema: {error}"))?;
        if !has_relational_metadata {
            connection
                .execute(
                    "ALTER TABLE data_sources ADD COLUMN relational_metadata_json TEXT NOT NULL DEFAULT 'null'",
                    [],
                )
                .map_err(|error| format!("Unable to migrate the Data Source database schema: {error}"))?;
        }
        let has_update_mode: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('data_sources') WHERE name = 'update_mode')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Data Source database schema: {error}"))?;
        if !has_update_mode {
            connection
                .execute(
                    "ALTER TABLE data_sources ADD COLUMN update_mode TEXT NOT NULL DEFAULT 'AUTO'",
                    [],
                )
                .map_err(|error| {
                    format!("Unable to migrate the Data Source database schema: {error}")
                })?;
        }
        let has_text_import: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('data_sources') WHERE name = 'text_import_json')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Data Source database schema: {error}"))?;
        if !has_text_import {
            connection
                .execute(
                    "ALTER TABLE data_sources ADD COLUMN text_import_json TEXT NOT NULL DEFAULT 'null'",
                    [],
                )
                .map_err(|error| format!("Unable to migrate the Data Source database schema: {error}"))?;
        }
        migrations::migrate_workspace_access_models(&connection)?;
        migrations::merge_folder_projects_into_local(&connection)?;
        let has_schema_profile_id: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('data_sources') WHERE name = 'schema_profile_id')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Data Source database schema: {error}"))?;
        if !has_schema_profile_id {
            connection
                .execute(
                    "ALTER TABLE data_sources ADD COLUMN schema_profile_id TEXT",
                    [],
                )
                .map_err(|error| {
                    format!("Unable to migrate the Data Source database schema: {error}")
                })?;
        }
        let has_global_metadata_profile_id: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('data_sources') WHERE name = 'global_metadata_profile_id')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Data Source database schema: {error}"))?;
        if !has_global_metadata_profile_id {
            connection
                .execute(
                    "ALTER TABLE data_sources ADD COLUMN global_metadata_profile_id TEXT",
                    [],
                )
                .map_err(|error| {
                    format!("Unable to migrate the Data Source database schema: {error}")
                })?;
        }
        let has_global_metadata_binding: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('data_sources') WHERE name = 'global_metadata_binding')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Data Source database schema: {error}"))?;
        if !has_global_metadata_binding {
            connection
                .execute(
                    "ALTER TABLE data_sources ADD COLUMN global_metadata_binding TEXT",
                    [],
                )
                .map_err(|error| {
                    format!("Unable to migrate the Data Source database schema: {error}")
                })?;
        }
        let has_log_parser_profile_id: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('data_sources') WHERE name = 'log_parser_profile_id')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Data Source database schema: {error}"))?;
        if !has_log_parser_profile_id {
            connection
                .execute(
                    "ALTER TABLE data_sources ADD COLUMN log_parser_profile_id TEXT",
                    [],
                )
                .map_err(|error| {
                    format!("Unable to migrate the Data Source database schema: {error}")
                })?;
        }
        let has_metadata_cache: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('data_sources') WHERE name = 'metadata_cache_json')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Data Source database schema: {error}"))?;
        if !has_metadata_cache {
            connection
                .execute(
                    "ALTER TABLE data_sources ADD COLUMN metadata_cache_json TEXT NOT NULL DEFAULT '{}'",
                    [],
                )
                .map_err(|error| {
                    format!("Unable to migrate the Data Source database schema: {error}")
                })?;
        }
        // 토큰 세부를 기록하기 전에 만든 장부는 예전 행을 0으로 읽는다.
        for column in ["cached_input_tokens", "reasoning_tokens"] {
            let exists: bool = connection
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM pragma_table_info('llm_usage_events') WHERE name = ?1)",
                    [column],
                    |row| row.get(0),
                )
                .map_err(|error| format!("Unable to inspect the GPT usage ledger schema: {error}"))?;
            if !exists {
                connection
                    .execute(&format!("ALTER TABLE llm_usage_events ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"), [])
                    .map_err(|error| format!("Unable to migrate the GPT usage ledger schema: {error}"))?;
            }
        }
        let has_schema_profile_schema: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('schema_profiles') WHERE name = 'schema_json')",
                [],
                |row| row.get(0),
            )
            .map_err(|error| format!("Unable to inspect the Schema Profile database schema: {error}"))?;
        if !has_schema_profile_schema {
            connection
                .execute(
                    "ALTER TABLE schema_profiles ADD COLUMN schema_json TEXT NOT NULL DEFAULT '{\"structureKind\":\"UNKNOWN\",\"fields\":[]}'",
                    [],
                )
                .map_err(|error| {
                    format!("Unable to migrate the Schema Profile database schema: {error}")
                })?;
        }
        connection
            .execute(
                "INSERT OR IGNORE INTO queryable_connections (id, provider, locator, created_at)
                 SELECT id, provider, sqlite_path, created_at FROM database_connections",
                [],
            )
            .map_err(|_| "Unable to migrate saved database connection references.".to_string())?;
        migrations::preserve_saved_mysql_tls_verification(&connection)?;
        migrations::add_metadata_draft_overview(&connection)?;
        migrations::allow_metadata_draft_usage(&connection)?;
        migrations::add_failed_run_details(&connection)?;
        migrations::add_cloud_accounts(&connection)?;
        Ok(())
    }

    fn lock(&self) -> Result<std::sync::MutexGuard<'_, Connection>, String> {
        self.connection
            .lock()
            .map_err(|_| "The workspace database is unavailable.".to_string())
    }

    /// 프로젝트의 데이터. 저장된 내용이 손상된 데이터는 빠진다(`data_sources_with_unreadable`).
    fn data_sources_for(connection: &Connection, workspace_id: &str) -> Result<Vec<DataSource>, String> {
        Self::data_sources_with_unreadable(connection, workspace_id).map(|(sources, _)| sources)
    }

    /// 프로젝트의 데이터와, 저장된 내용이 손상돼 읽지 못한 데이터. 하나가 손상돼도 나머지는 읽는다. 손상된 칸을 빈 값으로 채워
    /// 읽지 않는다: 그러면 다음 저장이 남아 있는 원래 내용을 덮어쓴다. 프로파일 cache만 예외다(다시 계산한다).
    fn data_sources_with_unreadable(
        connection: &Connection,
        workspace_id: &str,
    ) -> Result<(Vec<DataSource>, Vec<UnreadableRecord>), String> {
        let failure = |_| "Unable to load Data Sources.".to_string();
        let mut statement = connection
            .prepare(
                "SELECT id, workspace_id, display_name, source_kind, provider, format, modality, freshness, update_mode, text_import_json,
                        schema_json, relational_metadata_json, semantic_metadata_json, column_metadata_json, schema_profile_id, global_metadata_profile_id, global_metadata_binding, log_parser_profile_id, capabilities_json, source_reference_json,
                        adapter_type, detection_method, detection_detail, metadata_cache_json, created_at
                 FROM data_sources WHERE workspace_id = ?1 ORDER BY created_at, id",
            )
            .map_err(failure)?;
        let rows = statement
            .query_map([workspace_id], |row| {
                Ok(match Self::data_source_from_row(row) {
                    Some(source) => Ok(source),
                    None => Err(UnreadableRecord {
                        kind: UnreadableRecordKind::DataSource,
                        id: row.get(0)?,
                        name: saved_text(row, 2),
                        owner_id: None,
                        created_at: Some(saved_text(row, 24)).filter(|text| !text.is_empty()),
                    }),
                })
            })
            .map_err(failure)?
            .collect::<Result<Vec<_>, _>>()
            .map_err(failure)?;
        Ok(split_unreadable(rows))
    }

    fn data_source_from_row(row: &rusqlite::Row<'_>) -> Option<DataSource> {
        Some(DataSource {
            id: row.get(0).ok()?,
            workspace_id: row.get(1).ok()?,
            display_name: row.get(2).ok()?,
            source_kind: row.get(3).ok()?,
            provider: row.get(4).ok()?,
            format: row.get(5).ok()?,
            modality: row.get(6).ok()?,
            freshness: row.get(7).ok()?,
            update_mode: match row.get::<_, String>(8).ok()?.as_str() {
                "STATIC" => DataSourceUpdateMode::Static,
                "EVENT_STREAM" => DataSourceUpdateMode::EventStream,
                _ => DataSourceUpdateMode::Auto,
            },
            text_import: saved_json::<Option<TextImportSettings>>(row, 9)?,
            schema: saved_json::<SourceSchema>(row, 10)?,
            relational_metadata: saved_json::<Option<RelationalMetadata>>(row, 11)?,
            semantic_metadata: saved_json(row, 12)?,
            column_metadata: saved_json(row, 13)?,
            schema_profile_id: row.get(14).ok()?,
            global_metadata_profile_id: row.get(15).ok()?,
            global_metadata_binding: match row.get::<_, Option<String>>(16).ok()?.as_deref() {
                Some("LINKED") => Some(crate::data_source::GlobalMetadataBindingMode::Linked),
                Some("COPIED") => Some(crate::data_source::GlobalMetadataBindingMode::Copied),
                _ => None,
            },
            log_parser_profile_id: row.get(17).ok()?,
            capabilities: saved_json(row, 18)?,
            source_reference: saved_json::<SourceReference>(row, 19)?,
            adapter_type: row.get(20).ok()?,
            detection: DetectionEvidence { method: row.get(21).ok()?, detail: row.get(22).ok()? },
            metadata_cache: saved_json(row, 23).unwrap_or_default(),
            created_at: row.get(24).ok()?,
        })
    }

    /// `saved`에 이름이 나온 소스 중 현재 schema fingerprint가 저장된 것과 다른 것.
    /// 더 이상 없는 소스는 보고하지 않는다(그 실행도 함께 지워진다).
    fn stale_source_ids(
        saved: Option<&std::collections::BTreeMap<String, String>>,
        current: &std::collections::HashMap<String, String>,
    ) -> Vec<String> {
        saved
            .into_iter()
            .flatten()
            .filter(|(source_id, fingerprint)| {
                current
                    .get(source_id.as_str())
                    .is_some_and(|now| now != *fingerprint)
            })
            .map(|(source_id, _)| source_id.clone())
            .collect()
    }

    /// 채팅의 최근 답과, 저장된 내용이 손상돼 읽지 못한 답. 하나가 손상돼도 나머지는 읽는다.
    fn analysis_runs_for(
        connection: &Connection,
        workspace_id: &str,
        tab_id: &str,
    ) -> Result<(Vec<AnalysisRun>, Vec<UnreadableRecord>), String> {
        let failure = |_| "Unable to load persisted analysis results.".to_string();
        let mut statement = connection
            .prepare(
                "SELECT id, tab_id, workspace_id, request_text, selected_source_ids_json, plan_json, result_json, repaired, repair_note, created_at, confirmed_at
                 FROM analysis_runs
                 WHERE workspace_id = ?1 AND tab_id = ?2
                 ORDER BY created_at DESC, id DESC
                 LIMIT 20",
            )
            .map_err(failure)?;
        let rows = statement
            .query_map(params![workspace_id, tab_id], |row| {
                Ok(match Self::analysis_run_from_row(row) {
                    Some(run) => Ok(run),
                    None => Err(UnreadableRecord {
                        kind: UnreadableRecordKind::Answer,
                        id: row.get(0)?,
                        name: saved_text(row, 3),
                        owner_id: Some(tab_id.to_string()),
                        created_at: Some(saved_text(row, 9)).filter(|text| !text.is_empty()),
                    }),
                })
            })
            .map_err(failure)?
            .collect::<Result<Vec<_>, _>>()
            .map_err(failure)?;
        let (mut runs, unreadable) = split_unreadable(rows);
        let current = Self::data_sources_for(connection, workspace_id)?
            .iter()
            .map(|source| (source.id.clone(), Self::schema_fingerprint(source)))
            .collect::<std::collections::HashMap<_, _>>();
        for run in &mut runs {
            run.stale_source_ids = Self::stale_source_ids(run.result.source_schema_fingerprints.as_ref(), &current);
        }
        Ok((runs, unreadable))
    }

    fn analysis_run_from_row(row: &rusqlite::Row<'_>) -> Option<AnalysisRun> {
        Some(AnalysisRun {
            id: row.get(0).ok()?,
            tab_id: row.get(1).ok()?,
            workspace_id: row.get(2).ok()?,
            request_text: row.get(3).ok()?,
            selected_source_ids: saved_json(row, 4)?,
            plan: saved_json(row, 5)?,
            result: saved_json(row, 6)?,
            repaired: row.get(7).ok()?,
            repair_note: row.get(8).ok()?,
            created_at: row.get(9).ok()?,
            confirmed_at: row.get(10).ok()?,
            stale_source_ids: Vec::new(),
        })
    }

    fn source_version_for(
        connection: &Connection,
        source: &DataSource,
    ) -> Result<(String, Option<u64>), String> {
        match &source.source_reference {
            SourceReference::LocalFile { path, .. } => Self::file_version(path),
            SourceReference::RemoteObject { uri, .. } => {
                Ok((format!("REMOTE_REFERENCE:{uri}"), None))
            }
            SourceReference::DatabaseConnection {
                connection_reference_id,
                resource: _,
                ..
            } if source.provider == "SQLITE" => {
                let path = Self::queryable_connection_locator(
                    connection,
                    connection_reference_id,
                    "SQLITE",
                )?;
                Self::file_version(&path)
            }
            SourceReference::DatabaseConnection {
                connection_reference_id,
                resource,
                ..
            } => Ok((
                format!(
                    "DATABASE_REFERENCE:{}:{}:{}",
                    source.provider,
                    connection_reference_id,
                    resource.as_deref().unwrap_or_default(),
                ),
                None,
            )),
        }
    }

    fn file_version(path: &str) -> Result<(String, Option<u64>), String> {
        let metadata = fs::metadata(path).map_err(|_| {
            "The local Data Source could not be inspected for metadata changes.".to_string()
        })?;
        let modified = metadata
            .modified()
            .ok()
            .and_then(|time| time.duration_since(UNIX_EPOCH).ok());
        let modified_seconds = modified.map(|duration| duration.as_secs()).unwrap_or(0);
        let modified_nanos = modified
            .map(|duration| duration.subsec_nanos())
            .unwrap_or(0);
        let location = fs::canonicalize(path)
            .unwrap_or_else(|_| PathBuf::from(path))
            .to_string_lossy()
            .to_string();
        Ok((
            format!(
                "LOCAL_FILE:{LOCAL_PROFILE_FORMAT_REVISION}:{location}:{}:{modified_seconds}:{modified_nanos}",
                metadata.len()
            ),
            Some(metadata.len()),
        ))
    }

    fn metadata_cache_for_source(
        connection: &Connection,
        source: &DataSource,
    ) -> Result<SourceMetadataCache, String> {
        let (source_version, byte_size) = Self::source_version_for(connection, source)?;
        let source_reference = serde_json::to_string(&source.source_reference)
            .map_err(|_| "Unable to fingerprint the Data Source reference.".to_string())?;
        let schema = serde_json::to_string(&source.schema)
            .map_err(|_| "Unable to fingerprint the Data Source schema.".to_string())?;
        let relational_metadata = serde_json::to_string(&source.relational_metadata)
            .map_err(|_| "Unable to fingerprint the Data Source relationships.".to_string())?;
        let fingerprint_input = format!(
            "{}|{}|{}|{}|{}|{}|{}",
            source.source_kind,
            source.provider,
            source.format,
            source.modality,
            source_reference,
            schema,
            relational_metadata,
        );
        let profiled_at: String = connection
            .query_row("SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now')", [], |row| {
                row.get(0)
            })
            .map_err(|_| "Unable to record the Data Source profiling time.".to_string())?;
        Ok(SourceMetadataCache {
            source_fingerprint: Self::stable_fingerprint(&fingerprint_input),
            source_version,
            profiled_at,
            statistics: SourceStatistics {
                field_count: source.schema.fields.len() as u64,
                relationship_count: source
                    .relational_metadata
                    .as_ref()
                    .map(|metadata| metadata.foreign_keys.len() as u64)
                    .unwrap_or(0),
                byte_size,
                // 정확한 기록 수는 제한 없는 scan이 필요할 수 있다. 소스 adapter가
                // 싸게 줄 수 있을 때까지 일부러 비워 둔다.
                row_estimate: None,
            },
        })
    }

    fn stable_fingerprint(input: &str) -> String {
        let mut hash = 0xcbf29ce484222325_u64;
        for byte in input.bytes() {
            hash ^= u64::from(byte);
            hash = hash.wrapping_mul(0x100000001b3);
        }
        format!("fnv1a64:{hash:016x}")
    }

    fn save_data_source(connection: &Connection, source: &DataSource) -> Result<(), String> {
        profile_source(source)?;
        let metadata_cache = Self::metadata_cache_for_source(connection, source)?;
        let schema_json = serde_json::to_string(&source.schema)
            .map_err(|_| "Unable to save Data Source schema metadata.".to_string())?;
        let relational_metadata_json = serde_json::to_string(&source.relational_metadata)
            .map_err(|_| "Unable to save Data Source relational metadata.".to_string())?;
        let semantic_metadata_json = serde_json::to_string(&source.semantic_metadata)
            .map_err(|_| "Unable to save Data Source semantic metadata.".to_string())?;
        let column_metadata_json = serde_json::to_string(&source.column_metadata)
            .map_err(|_| "Unable to save Data Source column metadata.".to_string())?;
        let text_import_json = serde_json::to_string(&source.text_import)
            .map_err(|_| "Unable to save Data Source text import settings.".to_string())?;
        let capabilities_json = serde_json::to_string(&source.capabilities)
            .map_err(|_| "Unable to save Data Source capabilities.".to_string())?;
        let source_reference_json = serde_json::to_string(&source.source_reference)
            .map_err(|_| "Unable to save the Data Source reference.".to_string())?;
        let metadata_cache_json = serde_json::to_string(&metadata_cache)
            .map_err(|_| "Unable to save the Data Source metadata cache.".to_string())?;
        let update_mode = match source.update_mode {
            DataSourceUpdateMode::Auto => "AUTO",
            DataSourceUpdateMode::Static => "STATIC",
            DataSourceUpdateMode::EventStream => "EVENT_STREAM",
        };
        connection
            .execute(
                "INSERT INTO data_sources (
                    id, workspace_id, display_name, source_kind, provider, format, modality, freshness, update_mode, text_import_json,
                    schema_json, relational_metadata_json, semantic_metadata_json, column_metadata_json, schema_profile_id, global_metadata_profile_id, global_metadata_binding, log_parser_profile_id, capabilities_json, source_reference_json,
                    adapter_type, detection_method, detection_detail, metadata_cache_json
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20, ?21, ?22, ?23, ?24)",
                params![
                    &source.id,
                    &source.workspace_id,
                    &source.display_name,
                    &source.source_kind,
                    &source.provider,
                    &source.format,
                    &source.modality,
                    &source.freshness,
                    update_mode,
                    text_import_json,
                    schema_json,
                    relational_metadata_json,
                    semantic_metadata_json,
                    column_metadata_json,
                    &source.schema_profile_id,
                    &source.global_metadata_profile_id,
                    source.global_metadata_binding.as_ref().map(|mode| match mode {
                        crate::data_source::GlobalMetadataBindingMode::Linked => "LINKED",
                        crate::data_source::GlobalMetadataBindingMode::Copied => "COPIED",
                    }),
                    &source.log_parser_profile_id,
                    capabilities_json,
                    source_reference_json,
                    &source.adapter_type,
                    &source.detection.method,
                    &source.detection.detail,
                    metadata_cache_json,
                ],
            )
            .map_err(|_| "Unable to add the Data Source to this Workspace.".to_string())?;
        let selected_key = Self::selected_data_source_setting_key(&source.workspace_id);
        Self::set_setting(connection, &selected_key, &source.id)
    }

    fn update_data_source_profile(
        connection: &Connection,
        source: &DataSource,
    ) -> Result<(), String> {
        profile_source(source)?;
        let metadata_cache = Self::metadata_cache_for_source(connection, source)?;
        let schema_json = serde_json::to_string(&source.schema)
            .map_err(|_| "Unable to save refreshed Data Source schema metadata.".to_string())?;
        let relational_metadata_json = serde_json::to_string(&source.relational_metadata)
            .map_err(|_| "Unable to save refreshed Data Source relational metadata.".to_string())?;
        let semantic_metadata_json = serde_json::to_string(&source.semantic_metadata)
            .map_err(|_| "Unable to save refreshed Data Source semantic metadata.".to_string())?;
        let column_metadata_json = serde_json::to_string(&source.column_metadata)
            .map_err(|_| "Unable to save refreshed Data Source column metadata.".to_string())?;
        let text_import_json = serde_json::to_string(&source.text_import).map_err(|_| {
            "Unable to save refreshed Data Source text import settings.".to_string()
        })?;
        let capabilities_json = serde_json::to_string(&source.capabilities)
            .map_err(|_| "Unable to save refreshed Data Source capabilities.".to_string())?;
        let source_reference_json = serde_json::to_string(&source.source_reference)
            .map_err(|_| "Unable to save the refreshed Data Source reference.".to_string())?;
        let metadata_cache_json = serde_json::to_string(&metadata_cache)
            .map_err(|_| "Unable to save the refreshed Data Source metadata cache.".to_string())?;
        let update_mode = match source.update_mode {
            DataSourceUpdateMode::Auto => "AUTO",
            DataSourceUpdateMode::Static => "STATIC",
            DataSourceUpdateMode::EventStream => "EVENT_STREAM",
        };
        let updated = connection
            .execute(
                "UPDATE data_sources SET
                    display_name = ?1, source_kind = ?2, provider = ?3, format = ?4, modality = ?5,
                    freshness = ?6, update_mode = ?7, text_import_json = ?8, schema_json = ?9, relational_metadata_json = ?10,
                    semantic_metadata_json = ?11, column_metadata_json = ?12, schema_profile_id = ?13,
                    global_metadata_profile_id = ?14, global_metadata_binding = ?15,
                    log_parser_profile_id = ?16, capabilities_json = ?17, source_reference_json = ?18,
                    adapter_type = ?19, detection_method = ?20, detection_detail = ?21,
                    metadata_cache_json = ?22
                 WHERE id = ?23 AND workspace_id = ?24",
                params![
                    &source.display_name,
                    &source.source_kind,
                    &source.provider,
                    &source.format,
                    &source.modality,
                    &source.freshness,
                    update_mode,
                    text_import_json,
                    schema_json,
                    relational_metadata_json,
                    semantic_metadata_json,
                    column_metadata_json,
                    &source.schema_profile_id,
                    &source.global_metadata_profile_id,
                    source.global_metadata_binding.as_ref().map(|mode| match mode {
                        crate::data_source::GlobalMetadataBindingMode::Linked => "LINKED",
                        crate::data_source::GlobalMetadataBindingMode::Copied => "COPIED",
                    }),
                    &source.log_parser_profile_id,
                    capabilities_json,
                    source_reference_json,
                    &source.adapter_type,
                    &source.detection.method,
                    &source.detection.detail,
                    metadata_cache_json,
                    &source.id,
                    &source.workspace_id,
                ],
            )
            .map_err(|_| "Unable to refresh the Data Source metadata cache.".to_string())?;
        if updated == 0 {
            return Err("The requested Data Source does not exist in this Workspace.".to_string());
        }
        Ok(())
    }

    fn metadata_cache_status_for(
        connection: &Connection,
        source: &DataSource,
    ) -> MetadataCacheStatus {
        let can_refresh = matches!(&source.source_reference, SourceReference::LocalFile { .. })
            || source.adapter_type == "direct_queryable"
            || source.adapter_type == source_repository::DOCUMENT_ADAPTER
            || ((source.provider == "SQLITE" || source.provider == "ODBC")
                && matches!(
                    &source.source_reference,
                    SourceReference::DatabaseConnection {
                        resource: Some(_),
                        ..
                    }
                ));
        match Self::source_version_for(connection, source) {
            Ok((current_source_version, _)) => {
                let is_stale = source.metadata_cache.source_version.is_empty()
                    || source.metadata_cache.source_version != current_source_version;
                MetadataCacheStatus {
                    source_id: source.id.clone(),
                    cache: source.metadata_cache.clone(),
                    current_source_version: Some(current_source_version),
                    is_stale,
                    can_refresh,
                    detail: if is_stale {
                        "The source version differs from its cached profile. Refresh metadata before relying on its schema or preview."
                            .to_string()
                    } else if source.adapter_type == "direct_queryable" {
                        "The saved schema comes from the last catalog read. Refresh to re-query the database server after tables or columns change.".to_string()
                    } else if source.provider == "ODBC" && can_refresh {
                        "The cached ODBC catalog can be re-queried before a new analysis when schema or permissions may have changed.".to_string()
                    } else if can_refresh {
                        "The cached profile matches the current local-file version.".to_string()
                    } else {
                        "The cached profile is restored from persistent Workspace state. Connection-backed refresh is not enabled for this source yet."
                            .to_string()
                    },
                }
            }
            Err(error) => MetadataCacheStatus {
                source_id: source.id.clone(),
                cache: source.metadata_cache.clone(),
                current_source_version: None,
                is_stale: true,
                can_refresh,
                detail: error,
            },
        }
    }

    fn carry_forward_compatible_metadata(previous: &DataSource, refreshed: &mut DataSource) {
        let same_structure =
            Self::schema_fingerprint(previous) == Self::schema_fingerprint(refreshed);
        refreshed.update_mode = previous.update_mode.clone();
        let refreshed_fingerprint = Self::schema_fingerprint(refreshed);
        refreshed.column_metadata = previous
            .column_metadata
            .iter()
            .cloned()
            .map(|mut metadata| {
                let field_is_compatible = previous.schema.fields.iter().any(|field| {
                    field.name == metadata.field_name
                        && refreshed.schema.fields.iter().any(|candidate| {
                            candidate.name == field.name && candidate.data_type == field.data_type
                        })
                });
                metadata.is_stale = !field_is_compatible;
                if field_is_compatible {
                    metadata.structure_fingerprint = refreshed_fingerprint.clone();
                }
                metadata
            })
            .collect();
        refreshed.schema_profile_id = same_structure
            .then_some(previous.schema_profile_id.clone())
            .flatten();
        if same_structure && refreshed.modality == "EVENT_LOG" {
            let bindings = event_field_bindings(previous);
            if bindings.iter().all(|binding| {
                refreshed
                    .schema
                    .fields
                    .iter()
                    .any(|field| field.name == binding.field_name)
            }) {
                refreshed.semantic_metadata =
                    semantic_metadata_with_event_bindings(&refreshed.semantic_metadata, &bindings);
                refreshed.log_parser_profile_id = previous.log_parser_profile_id.clone();
            }
        }
    }

    /// parser 연결은 사용자가 명시적으로 저장하거나 적용한다. 확인된 역할을
    /// Column Metadata에 입력한 더 구체적인 필드 주석을 대체하지 않고
    /// 공통 의미 정보에 반영한다.
    fn with_event_binding_overlays(
        source: &DataSource,
        bindings: &[crate::data_source::EventFieldBinding],
    ) -> Vec<ColumnMetadata> {
        let mut metadata = source
            .column_metadata
            .iter()
            .filter(|entry| entry.binding_role.is_none())
            .cloned()
            .collect::<Vec<_>>();
        let manually_annotated_fields = metadata
            .iter()
            .map(|entry| entry.field_name.clone())
            .collect::<std::collections::BTreeSet<_>>();
        let structure_fingerprint = Self::schema_fingerprint(source);
        metadata.extend(bindings.iter().filter_map(|binding| {
            (!manually_annotated_fields.contains(&binding.field_name)).then(|| ColumnMetadata {
                field_name: binding.field_name.clone(),
                semantic_type: Some(semantic_type_for_event_role(&binding.role)),
                unit: String::new(),
                description: String::new(),
                value_meanings: Vec::new(),
                binding_role: Some(binding.role.clone()),
                origin: SemanticMetadataOrigin::User,
                structure_fingerprint: structure_fingerprint.clone(),
                is_stale: false,
                rule: String::new(),
                stored_as: String::new(),
                time_zone: String::new(),
                reference: None,
            })
        }));
        metadata
    }

    fn rediscover_sqlite_source(
        connection: &Connection,
        previous: &DataSource,
    ) -> Result<DataSource, String> {
        let SourceReference::DatabaseConnection {
            connection_reference_id,
            resource: Some(resource),
            ..
        } = &previous.source_reference
        else {
            return Err("The SQLite Data Source has an invalid connection reference.".to_string());
        };
        let path =
            Self::queryable_connection_locator(connection, connection_reference_id, "SQLITE")?;
        let adapter = SqliteQueryableAdapter::open_read_only(Path::new(&path))?;
        let table = adapter
            .discover_tables()?
            .into_iter()
            .find(|table| table.name == *resource)
            .ok_or_else(|| {
                "The SQLite table no longer exists. Reconnect the database to update its catalog."
                    .to_string()
            })?;
        let QueryableTable {
            name,
            fields,
            relational_metadata,
        } = table;
        let event_bindings = classify_event_fields(&fields);
        let is_event_log = event_bindings.is_some();
        let column_count = fields.len();
        let semantic_metadata = if let Some(bindings) = &event_bindings {
            semantic_metadata_with_event_bindings(
                &[
                    "RELATIONAL".to_string(),
                    "READ_ONLY".to_string(),
                    "SQLITE".to_string(),
                ],
                bindings,
            )
        } else {
            vec![
                "RELATIONAL".to_string(),
                "READ_ONLY".to_string(),
                "SQLITE".to_string(),
            ]
        };
        let database_name = Path::new(&path)
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or("SQLite database");
        let table_display_name = relational_table_display_name(&relational_metadata);
        let relationship_count = relational_metadata.foreign_keys.len();
        let index_count = relational_metadata.indexes.len();
        let mut refreshed = DataSource {
            id: previous.id.clone(),
            workspace_id: previous.workspace_id.clone(),
            display_name: format!("{database_name} · {table_display_name}"),
            source_kind: "DATABASE_CONNECTION".to_string(),
            provider: "SQLITE".to_string(),
            format: "SQLITE".to_string(),
            modality: if is_event_log {
                "EVENT_LOG"
            } else {
                "QUERYABLE_RELATIONAL"
            }
            .to_string(),
            freshness: "STATIC".to_string(),
            update_mode: previous.update_mode.clone(),
            text_import: None,
            schema: SourceSchema {
                document_structure: None,
                structure_kind: "RELATIONAL_TABLE".to_string(),
                fields,
            },
            relational_metadata: Some(relational_metadata),
            semantic_metadata,
            column_metadata: Vec::new(),
            schema_profile_id: None,
            global_metadata_profile_id: None,
            global_metadata_binding: None,
            log_parser_profile_id: None,
            capabilities: if is_event_log {
                event_log_capabilities()
            } else {
                relational_capabilities()
            },
            source_reference: previous.source_reference.clone(),
            adapter_type: if is_event_log {
                "sqlite_event_log".to_string()
            } else {
                adapter.adapter_type().to_string()
            },
            detection: DetectionEvidence {
                method: "catalog_discovery".to_string(),
                detail: format!(
                    "Refreshed read-only SQLite catalog metadata for table '{}' with {} columns, {} index(es), and {} foreign-key relationship(s).",
                    name,
                    column_count,
                    index_count,
                    relationship_count,
                ),
            },
            metadata_cache: SourceMetadataCache::default(),
            created_at: previous.created_at.clone(),
        };
        Self::carry_forward_compatible_metadata(previous, &mut refreshed);
        Ok(refreshed)
    }

    pub fn data_preview(&self, source_id: String, page: u64) -> Result<DataPreview, String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let mut source = Self::data_sources_for(&connection, &workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| {
                "The requested Data Source does not exist in this Workspace.".to_string()
            })?;
        let cache_status = Self::metadata_cache_status_for(&connection, &source);
        if cache_status.is_stale && cache_status.can_refresh {
            source = Self::refresh_source_metadata_for(&connection, &workspace_id, &source_id)?;
        }
        if source.adapter_type == "sqlite_queryable" || source.adapter_type == "sqlite_event_log" {
            let SourceReference::DatabaseConnection {
                connection_reference_id,
                resource: Some(table),
                ..
            } = &source.source_reference
            else {
                return Err(
                    "The SQLite Data Source has an invalid connection reference.".to_string(),
                );
            };
            let database_path =
                Self::queryable_connection_locator(&connection, connection_reference_id, "SQLITE")?;
            let source_id = source.id.clone();
            let table = table.clone();
            let source_schema = source.schema.clone();
            let relational_metadata = source
                .relational_metadata
                .clone()
                .ok_or_else(|| "The SQLite Data Source has no relational metadata.".to_string())?;
            drop(connection);
            let mut preview =
                SqliteQueryableAdapter::open_read_only(std::path::Path::new(&database_path))?
                    .preview_table(
                        source_id,
                        &QueryableTable {
                            name: table,
                            fields: source_schema.fields.clone(),
                            relational_metadata,
                        },
                        page,
                    )?;
            preview.columns = source_schema.fields;
            if source.modality == "EVENT_LOG" {
                preview.presentation = DataPreviewPresentation::EventStream;
                preview.note = Some(
                    "Read-only SQLite Event Log preview. Values and rows are bounded.".to_string(),
                );
            }
            return Ok(preview);
        }
        #[cfg(target_os = "windows")]
        if source.adapter_type == "odbc_queryable" {
            let SourceReference::DatabaseConnection {
                connection_reference_id,
                resource: Some(table),
                ..
            } = &source.source_reference
            else {
                return Err("The ODBC Data Source has an invalid connection reference.".to_string());
            };
            let dsn =
                Self::queryable_connection_locator(&connection, connection_reference_id, "ODBC")?;
            let relational_metadata = source
                .relational_metadata
                .clone()
                .ok_or_else(|| "The ODBC Data Source has no relational metadata.".to_string())?;
            let table = QueryableTable {
                name: table.clone(),
                fields: source.schema.fields.clone(),
                relational_metadata,
            };
            let source_id = source.id.clone();
            drop(connection);
            return OdbcQueryableAdapter::open_read_only(&dsn)?
                .preview_table(source_id, &table, page);
        }
        drop(connection);
        preview_source_page(&source, page)
    }

    pub fn search_event_log(
        &self,
        source_id: String,
        event_query: EventQuery,
    ) -> Result<EventQueryResult, String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let source = Self::data_sources_for(&connection, &workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| {
                "The requested Data Source does not exist in this Workspace.".to_string()
            })?;
        if source.modality != "EVENT_LOG" {
            return Err("Bounded search is available only for Event Log Data Sources.".to_string());
        }
        if source.adapter_type == "sqlite_event_log" {
            let SourceReference::DatabaseConnection {
                connection_reference_id,
                resource: Some(table),
                ..
            } = &source.source_reference
            else {
                return Err("The SQLite Event Log has an invalid connection reference.".to_string());
            };
            let database_path =
                Self::queryable_connection_locator(&connection, connection_reference_id, "SQLITE")?;
            let relational_metadata = source
                .relational_metadata
                .clone()
                .ok_or_else(|| "The SQLite Event Log has no table metadata.".to_string())?;
            let timestamp_field = event_field_bindings(&source)
                .into_iter()
                .find(|binding| binding.role == "timestamp")
                .map(|binding| binding.field_name);
            let table = QueryableTable {
                name: table.clone(),
                fields: source.schema.fields.clone(),
                relational_metadata,
            };
            let source_id = source.id.clone();
            drop(connection);
            return SqliteQueryableAdapter::open_read_only(std::path::Path::new(&database_path))?
                .search_event_table(source_id, &table, &event_query, timestamp_field.as_deref());
        }
        drop(connection);
        search_local_event_source(&source, &event_query)
    }
}
