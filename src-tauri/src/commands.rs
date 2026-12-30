use crate::data_source::{
    ColumnMetadataUpdate, DataPreview, DataSourceUpdateMode, EventFieldBinding, EventQuery,
    EventQueryResult, GlobalMetadataBindingMode, MetadataCacheStatus, TextEncoding,
};
#[cfg(target_os = "windows")]
use crate::odbc::{configured_data_sources, ConfiguredOdbcDataSource};
use crate::{
    sidecar::AnalysisCancellationRegistry, AppDatabase, DashboardSnapshot, DashboardSnapshotSummary, DashboardSnapshotTrigger, DashboardTileArrangeInput, DashboardTileRefreshError,
    GlobalMetadataApplyMode, ProjectChart, SavedChartImage,
    SchemaProfileCompatibility, SchemaProfileFieldBinding, WorkspaceAccessModel, WorkspaceState,
};
#[cfg(target_os = "windows")]
use crate::{
    direct_database_safe_config, validate_direct_database_config,
    DatabaseTableName, DirectDatabaseConnectionRequest, DirectDatabaseDiscovery, DirectDatabaseProvider, DirectDatabaseTestResult,
};
use std::sync::atomic::{AtomicBool, Ordering};
use tauri::{AppHandle, Emitter, Manager, State};

/// provider에 동시에 보내는 초안 batch 수.
const METADATA_DRAFT_LANES: usize = 3;
pub(crate) const METADATA_DRAFT_PROGRESS_EVENT: &str = "metadata-draft-progress";

/// 선택한 프로젝트의 백그라운드 초안 진행: `total`개 소스 중 `done`개 초안 완료(또는 시도).
#[derive(Clone, Debug, serde::Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct MetadataDraftProgress {
    pub done: usize,
    pub total: usize,
}

/// 데이터를 연결할 때(그리고 시작할 때나 프로젝트를 바꿀 때 아직 초안이 없는 소스에 대해) 백그라운드로
/// 만드는 AI 메타데이터 초안. 질문이 기다리는 동안에는 만들지 않는다. 실행기는 한 번에 하나이며, 도는 중에
/// 온 시작 요청은 끝난 뒤 대기 중인 소스를 다시 찾게 한다.
#[derive(Default)]
pub(crate) struct MetadataDraftRunner {
    running: AtomicBool,
    again: AtomicBool,
    /// 지금 도는 lane들의 작업 id. 초안을 끄면 이것들을 멈춘다.
    operations: std::sync::Mutex<std::collections::HashSet<String>>,
}

impl MetadataDraftRunner {
    fn track(&self, operation_id: &str) {
        if let Ok(mut operations) = self.operations.lock() {
            operations.insert(operation_id.to_string());
        }
    }

    /// 끝난 lane을 잊는다. 끝나는 순간 온 멈춤 표시도 함께 지운다.
    fn finish(&self, operation_id: &str, cancellation: &AnalysisCancellationRegistry) {
        if let Ok(mut operations) = self.operations.lock() {
            operations.remove(operation_id);
            cancellation.discard(operation_id);
        }
    }

    /// 도는 lane을 모두 멈춘다. 이미 데이터를 읽고 모델에 묻기 직전인 작업도 보내지 않게 한다.
    fn stop_all(&self, cancellation: &AnalysisCancellationRegistry) {
        if let Ok(operations) = self.operations.lock() {
            for operation_id in operations.iter() {
                let _ = cancellation.cancel(operation_id);
            }
        }
    }
}

pub(crate) fn start_metadata_drafts(app: &AppHandle) {
    let Some(runner) = app.try_state::<MetadataDraftRunner>() else { return };
    runner.again.store(true, Ordering::SeqCst);
    if runner.running.swap(true, Ordering::SeqCst) {
        return;
    }
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let runner = app.state::<MetadataDraftRunner>();
        loop {
            while runner.again.swap(false, Ordering::SeqCst) {
                let Ok(pending) = app.state::<AppDatabase>().pending_metadata_drafts() else { continue };
                let total: usize = pending
                    .iter()
                    .filter(|batch| batch.request.get("observeOnly").and_then(serde_json::Value::as_bool) != Some(true))
                    .map(|batch| batch.sources.len())
                    .sum();
                let done = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
                if total > 0 {
                    let _ = app.emit(METADATA_DRAFT_PROGRESS_EVENT, MetadataDraftProgress { done: 0, total });
                }
                // batch는 몇 개 lane에서 동시에 돈다(lane마다 자체 분할·재시도를 유지한다). 큰 데이터베이스도
                // provider를 몰아붙이지 않고 약 3분의 1 시간에 초안을 만든다.
                let mut lanes: Vec<Vec<_>> = (0..METADATA_DRAFT_LANES).map(|_| Vec::new()).collect();
                for (index, batch) in pending.into_iter().enumerate() {
                    lanes[index % METADATA_DRAFT_LANES].push(batch);
                }
                let handles: Vec<_> = lanes
                    .into_iter()
                    .filter(|lane| !lane.is_empty())
                    .map(|lane| {
                        let app = app.clone();
                        let done = done.clone();
                        tauri::async_runtime::spawn(async move {
                            let database = app.state::<AppDatabase>();
                            let cancellation = app.state::<AnalysisCancellationRegistry>();
                            let runner = app.state::<MetadataDraftRunner>();
                            let operation_id = format!("metadata-draft-{}", uuid::Uuid::new_v4());
                            runner.track(&operation_id);
                            // 실패한 batch는 시도한 것으로 기록한다. 다음 구조 변경 때 다시 초안을 만든다.
                            let _ = database
                                .run_metadata_drafts(
                                    lane,
                                    &operation_id,
                                    &cancellation,
                                    |request| crate::sidecar::draft_metadata(app.clone(), request, &operation_id, &cancellation),
                                    |count| {
                                        let done = done.fetch_add(count, Ordering::SeqCst) + count;
                                        let _ = app.emit(METADATA_DRAFT_PROGRESS_EVENT, MetadataDraftProgress { done: done.min(total), total });
                                    },
                                )
                                .await;
                            runner.finish(&operation_id, &cancellation);
                        })
                    })
                    .collect();
                for handle in handles {
                    let _ = handle.await;
                }
                // 끝났든, 취소됐든, 실패했든 초안 작성은 끝난 것이다.
                if total > 0 {
                    let _ = app.emit(METADATA_DRAFT_PROGRESS_EVENT, MetadataDraftProgress { done: total, total });
                }
            }
            runner.running.store(false, Ordering::SeqCst);
            // 마지막 확인 뒤와 `running`이 지워지기 전 사이에 온 요청도 잃지 않는다.
            if !runner.again.load(Ordering::SeqCst) || runner.running.swap(true, Ordering::SeqCst) {
                break;
            }
        }
    });
}

#[tauri::command]
pub(crate) async fn source_relationships(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    action: crate::RelationshipAction,
    relationship_id: Option<String>,
) -> Result<crate::RelationshipsResponse, String> {
    let request = database.relationship_request(action, relationship_id)?;
    crate::sidecar::relationships(app, request).await
}

#[tauri::command]
pub(crate) fn bootstrap_state(database: State<'_, AppDatabase>) -> Result<WorkspaceState, String> {
    database.snapshot()
}

#[tauri::command]
pub(crate) fn create_workspace(
    database: State<'_, AppDatabase>,
    name: String,
    access_model: WorkspaceAccessModel,
) -> Result<WorkspaceState, String> {
    database.create_workspace(name, access_model)
}

#[tauri::command]
pub(crate) fn select_workspace(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    workspace_id: String,
) -> Result<WorkspaceState, String> {
    let state = database.select_workspace(workspace_id)?;
    start_metadata_drafts(&app);
    Ok(state)
}

#[tauri::command]
pub(crate) fn rename_workspace(
    database: State<'_, AppDatabase>,
    workspace_id: String,
    name: String,
) -> Result<WorkspaceState, String> {
    database.rename_workspace(workspace_id, name)
}

#[tauri::command]
pub(crate) fn delete_workspace(
    database: State<'_, AppDatabase>,
    workspace_id: String,
) -> Result<WorkspaceState, String> {
    database.delete_workspace(workspace_id)
}

#[tauri::command]
pub(crate) fn add_local_data_source(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    path: String,
    update_mode: Option<DataSourceUpdateMode>,
    requested_encoding: Option<TextEncoding>,
) -> Result<WorkspaceState, String> {
    let state = database.add_local_data_source_with_options(
        path,
        update_mode.unwrap_or(DataSourceUpdateMode::Auto),
        requested_encoding.unwrap_or_default(),
    )?;
    start_metadata_drafts(&app);
    Ok(state)
}

#[tauri::command]
pub(crate) fn add_remote_data_source(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    uri: String,
    display_name: String,
    update_mode: Option<DataSourceUpdateMode>,
) -> Result<WorkspaceState, String> {
    let state = database.add_remote_data_source_with_update_mode(
        uri,
        display_name,
        update_mode.unwrap_or_default(),
    )?;
    start_metadata_drafts(&app);
    Ok(state)
}

#[tauri::command]
pub(crate) fn configured_odbc_data_sources() -> Result<Vec<ConfiguredOdbcDataSource>, String> {
    configured_data_sources()
}

#[tauri::command]
pub(crate) fn add_odbc_data_source(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    dsn: String,
    // 사용자가 고른 DBMS. 드라이버가 알려 준 DBMS와 다르면 연결하지 않는다. 고르지 않은 예전 화면은 None이다.
    provider: Option<DirectDatabaseProvider>,
) -> Result<WorkspaceState, String> {
    let state = database.add_odbc_data_source_as(dsn, provider)?;
    start_metadata_drafts(&app);
    Ok(state)
}

#[cfg(target_os = "windows")]
fn direct_database_request_payload(
    request: &DirectDatabaseConnectionRequest,
) -> Result<serde_json::Value, String> {
    validate_direct_database_config(&request.connection)?;
    if request.password.expose().is_empty() || request.password.expose().len() > 4096 {
        return Err("Database password must contain 1 to 4096 characters.".to_string());
    }
    Ok(serde_json::json!({
        "provider": request.connection.provider.as_database_value(),
        "connection": direct_database_safe_config(&request.connection),
        "password": request.password.expose(),
    }))
}

#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn test_direct_database_connection(
    app: AppHandle,
    request: DirectDatabaseConnectionRequest,
) -> Result<DirectDatabaseTestResult, String> {
    let payload = direct_database_request_payload(&request)?;
    crate::sidecar::database_test(app, payload).await
}

#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn discover_direct_database_sources(
    app: AppHandle,
    request: DirectDatabaseConnectionRequest,
) -> Result<DirectDatabaseDiscovery, String> {
    let payload = direct_database_request_payload(&request)?;
    crate::sidecar::database_discover(app, payload).await
}

#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn add_direct_database_sources(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    request: DirectDatabaseConnectionRequest,
    // 사용자가 고른 테이블. 없으면 발견한 테이블 모두.
    tables: Option<Vec<DatabaseTableName>>,
) -> Result<WorkspaceState, String> {
    let payload = direct_database_request_payload(&request)?;
    let discovery = crate::sidecar::database_discover(app.clone(), payload).await?;
    if discovery.provider != request.connection.provider {
        return Err("The sidecar discovered a different database provider than requested.".to_string());
    }
    let state = database.add_direct_database_sources(&request, discovery.tables, tables.as_deref())?;
    start_metadata_drafts(&app);
    Ok(state)
}

/// MongoDB 연결 확인(NoSQL 프로젝트의 연결 창). 쓰기 권한이 있는 계정이면 화면이 읽기 전용 계정을 권한다.
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn test_nosql_connection(app: AppHandle, request: crate::NosqlConnectionRequest) -> Result<crate::NosqlTestResult, String> {
    let payload = crate::nosql_request_payload(&request, None)?;
    crate::sidecar::nosql_test(app, payload).await
}

/// MongoDB 데이터베이스의 컬렉션 목록(이름, 종류, 문서 수 추정). 문서는 읽지 않는다.
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn discover_nosql_collections(app: AppHandle, request: crate::NosqlConnectionRequest) -> Result<crate::NosqlDiscovery, String> {
    let payload = crate::nosql_request_payload(&request, None)?;
    crate::sidecar::nosql_discover(app, payload).await
}

/// 고른 컬렉션의 구조를 표본으로 읽고 NoSQL 프로젝트에 더한다.
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn add_nosql_sources(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    request: crate::NosqlConnectionRequest,
    collections: Vec<String>,
) -> Result<WorkspaceState, String> {
    let payload = crate::nosql_request_payload(&request, Some(&collections))?;
    let discovery = crate::sidecar::nosql_discover(app.clone(), payload).await?;
    if discovery.provider != request.provider || discovery.database != request.connection.database {
        return Err("The sidecar described a different MongoDB database than requested.".to_string());
    }
    let tables: Vec<_> = discovery.into_tables().into_iter().filter(|table| collections.contains(&table.table)).collect();
    let state = database.add_mongo_sources(&request, tables)?;
    start_metadata_drafts(&app);
    Ok(state)
}

/// 이 PC에 쓸 수 있는 gcloud 로그인이 있는지(연결 화면이 "이 PC의 로그인 사용"을 보일지 정한다).
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn detect_local_cloud_login(app: AppHandle) -> Result<crate::LocalCloudLogin, String> {
    crate::sidecar::cloud_local_login(app).await
}

/// Google Cloud 로그인을 확인하고 BigQuery를 쓸 수 있는 프로젝트를 돌려준다. 키 파일은 경로만 받고 desktop이 읽는다.
/// 저장된 계정(`accountId`)이면 그 계정으로 확인한다.
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn check_cloud_account(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    sign_in: crate::CloudSignIn,
) -> Result<crate::CloudAccount, String> {
    let resolved = database.cloud_sign_in(&sign_in)?;
    crate::sidecar::cloud_account(app, crate::cloud::account_request(resolved.kind, &resolved.secret)).await
}

/// 고른 Google Cloud 프로젝트의 BigQuery 테이블(데이터 고르기 화면).
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn discover_cloud_sources(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    request: crate::CloudConnectionRequest,
) -> Result<DirectDatabaseDiscovery, String> {
    let config = crate::bigquery_safe_config(&request)?;
    let resolved = database.cloud_sign_in(&request.sign_in)?;
    crate::sidecar::database_discover(app, crate::cloud::discover_request(&config, &resolved.secret)).await
}

/// 고른 BigQuery 테이블을 Cloud 프로젝트에 더한다. 발견을 다시 해서 화면이 준 이름이 아니라 실제 카탈로그로 등록한다.
/// 로그인은 저장된 클라우드 계정으로 남긴다(같은 계정이 있으면 그것을 쓰고, 키 파일이면 방금 확인한 키로 바꾼다). 연결은 그 계정을 가리킨다.
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn add_cloud_sources(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    request: crate::CloudConnectionRequest,
    // 사용자가 고른 테이블. 없으면 발견한 테이블 모두.
    tables: Option<Vec<DatabaseTableName>>,
) -> Result<WorkspaceState, String> {
    let config = crate::bigquery_safe_config(&request)?;
    let resolved = database.cloud_sign_in(&request.sign_in)?;
    let discovery = crate::sidecar::database_discover(app.clone(), crate::cloud::discover_request(&config, &resolved.secret)).await?;
    if discovery.provider != DirectDatabaseProvider::Bigquery {
        return Err("The sidecar discovered a different database provider than requested.".to_string());
    }
    let account_id = database.keep_cloud_account(&resolved)?;
    let state = database.add_cloud_sources(&request, &account_id, discovery.tables, tables.as_deref())?;
    start_metadata_drafts(&app);
    Ok(state)
}

/// 클라우드 계정을 저장한다(설정 > 클라우드 계정). 먼저 그 로그인으로 실제로 확인하고, 같은 계정이 있으면 그것을 쓴다.
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn save_cloud_account(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    sign_in: crate::CloudSignIn,
) -> Result<WorkspaceState, String> {
    if sign_in.account_id.is_some() {
        return Err("This cloud account is already saved.".to_string());
    }
    let resolved = database.cloud_sign_in(&sign_in)?;
    crate::sidecar::cloud_account(app, crate::cloud::account_request(resolved.kind, &resolved.secret)).await?;
    database.keep_cloud_account(&resolved)?;
    database.snapshot()
}

/// 저장된 계정의 키를 같은 서비스 계정의 새 키로 바꾼다(키를 바꿨거나 예전 키가 폐기됐을 때). 새 키로 먼저 확인한다.
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn replace_cloud_account_key(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    account_id: String,
    key_file: String,
) -> Result<WorkspaceState, String> {
    let secret = crate::cloud::read_service_account_key(&key_file)?;
    database.check_cloud_account_key(&account_id, &secret)?;
    crate::sidecar::cloud_account(app, crate::cloud::account_request(crate::CloudCredentialKind::ServiceAccountKey, &secret)).await?;
    database.replace_cloud_account_key(&account_id, &secret)
}

/// 저장된 계정을 지운다. 쓰는 프로젝트가 있으면 지우지 않는다(화면이 그 프로젝트들을 보인다).
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) fn remove_cloud_account(database: State<'_, AppDatabase>, account_id: String) -> Result<WorkspaceState, String> {
    database.remove_cloud_account(&account_id)
}

#[tauri::command]
pub(crate) fn select_data_source(
    database: State<'_, AppDatabase>,
    source_id: String,
) -> Result<WorkspaceState, String> {
    database.select_data_source(source_id)
}

#[tauri::command]
pub(crate) fn metadata_cache_status(
    source_id: String,
    database: State<'_, AppDatabase>,
) -> Result<MetadataCacheStatus, String> {
    database.metadata_cache_status(source_id)
}

#[tauri::command]
pub(crate) async fn refresh_source_metadata(
    app: AppHandle,
    source_id: String,
    database: State<'_, AppDatabase>,
) -> Result<WorkspaceState, String> {
    #[cfg(target_os = "windows")]
    if let Some(payload) = database.mongo_refresh_request(&source_id)? {
        let discovery = crate::sidecar::nosql_discover(app.clone(), payload).await?;
        let state = database.apply_direct_database_refresh(source_id, discovery.into_tables())?;
        start_metadata_drafts(&app);
        return Ok(state);
    }
    #[cfg(target_os = "windows")]
    if let Some(payload) = database.direct_database_refresh_request(&source_id)? {
        let discovery = crate::sidecar::database_discover(app.clone(), payload).await?;
        let state = database.apply_direct_database_refresh(source_id, discovery.tables)?;
        start_metadata_drafts(&app);
        return Ok(state);
    }
    let state = database.refresh_source_metadata(source_id)?;
    start_metadata_drafts(&app);
    Ok(state)
}

#[tauri::command]
pub(crate) fn update_text_import_settings(
    source_id: String,
    requested_encoding: TextEncoding,
    database: State<'_, AppDatabase>,
) -> Result<WorkspaceState, String> {
    database.update_text_import_settings(source_id, requested_encoding)
}

#[tauri::command]
pub(crate) async fn data_preview(
    app: AppHandle,
    source_id: String,
    page: Option<u64>,
    database: State<'_, AppDatabase>,
) -> Result<DataPreview, String> {
    let page = page.unwrap_or(0);
    #[cfg(target_os = "windows")]
    if let Some(request) = database.direct_database_preview_request(source_id.clone(), page)? {
        return crate::sidecar::database_preview(app, request).await;
    }
    database.data_preview(source_id, page)
}

#[tauri::command]
pub(crate) fn search_event_log(
    source_id: String,
    event_query: EventQuery,
    database: State<'_, AppDatabase>,
) -> Result<EventQueryResult, String> {
    database.search_event_log(source_id, event_query)
}

/// 선택한 프로젝트의 데이터를 다시 읽고(구조만) 구조가 바뀐 소스를 표시한다.
/// 아무것도 적용하지 않는다: 사용자가 표시된 소스를 새로 고쳐야 현재 구조를 가져온다.
#[tauri::command]
pub(crate) async fn check_source_changes(app: AppHandle, database: State<'_, AppDatabase>) -> Result<WorkspaceState, String> {
    // 검사는 지금 선택한 프로젝트에 고정된다: 아래 읽기는 사용자가 그 프로젝트에 머무는 시간보다 길 수 있다.
    let target = database.schema_check_target()?;
    let workspace_id = target.workspace_id;
    let mut discovered = Vec::new();
    for request in target.direct {
        let result = crate::sidecar::database_discover(app.clone(), request.request).await.map(|discovery| discovery.tables);
        discovered.push((request.connection_key, result));
    }
    #[cfg(target_os = "windows")]
    let odbc = {
        let mut tables = Vec::new();
        for request in target.odbc {
            let dsn = request.dsn;
            let result = tauri::async_runtime::spawn_blocking(move || crate::workspace_store::read_odbc_tables(&dsn))
                .await
                .unwrap_or_else(|_| Err("The ODBC catalog could not be read.".to_string()));
            tables.push((request.connection_key, result));
        }
        tables
    };
    #[cfg(not(target_os = "windows"))]
    let odbc = Vec::new();
    database.apply_schema_check(&workspace_id, discovered, odbc)
}

/// 작은 코드표에서 찾은 코드 대응과 사용자의 결정(계획 W7 C4).
#[tauri::command]
pub(crate) fn source_code_maps(database: State<'_, AppDatabase>, source_id: String) -> Result<Vec<crate::SourceCodeMap>, String> {
    database.source_code_maps(source_id)
}

/// 코드 대응 하나를 확인하거나(코드 컬럼의 값 의미로 저장) 거절한다(분석에 보내지 않음).
#[tauri::command]
pub(crate) fn set_code_map_decision(
    database: State<'_, AppDatabase>,
    source_id: String,
    from: String,
    to: String,
    decision: crate::CodeMapDecision,
) -> Result<WorkspaceState, String> {
    database.set_code_map_decision(source_id, from, to, decision)
}

/// 소스의 AI 초안 컬럼 메타데이터를 사용자 것으로 유지한다.
#[tauri::command]
pub(crate) fn accept_metadata_drafts(
    database: State<'_, AppDatabase>,
    source_id: String,
) -> Result<WorkspaceState, String> {
    database.accept_metadata_drafts(source_id)
}

#[tauri::command]
pub(crate) fn update_column_metadata(
    database: State<'_, AppDatabase>,
    source_id: String,
    column_metadata: ColumnMetadataUpdate,
) -> Result<WorkspaceState, String> {
    database.update_column_metadata(source_id, column_metadata)
}

/// 문서 컬렉션 필드가 가리키는 다른 컬렉션의 필드를 저장하거나(`reference`) 지운다(null).
#[tauri::command]
pub(crate) fn set_column_reference(
    database: State<'_, AppDatabase>,
    source_id: String,
    field_name: String,
    reference: Option<crate::data_source::ColumnReference>,
) -> Result<WorkspaceState, String> {
    database.set_column_reference(source_id, field_name, reference)
}

/// 소스 메모를 저장하고, GPT 연결이 등록돼 있으면 sidecar가 한 번 이해하게 한다(지표, 조건, 요약).
/// 이해가 실패해도 메모는 유지되며, 분석은 여전히 메모를 읽는다.
#[tauri::command]
pub(crate) async fn update_source_note(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    source_id: String,
    note: String,
) -> Result<WorkspaceState, String> {
    // 바꾸기 전의 정의: sidecar가 사용자가 확인한 지표·조건을 새 정의에 잇는다.
    let previous = database.note_definitions(&source_id)?;
    database.save_source_note(&source_id, &note)?;
    if let Some((request, basis)) = database.source_note_request(&source_id, previous.as_ref())? {
        if let Ok(understood) = crate::sidecar::understand_notes(app, request).await {
            database.save_note_definitions(&source_id, &basis, &understood)?;
        }
    }
    database.snapshot()
}

/// 메모에서 이해한 지표나 조건 하나를 사용자가 확인했거나 확인을 거둔다(`kind`: METRIC 또는 CONDITION).
#[tauri::command]
pub(crate) fn set_note_definition_confirmed(
    database: State<'_, AppDatabase>,
    source_id: String,
    kind: String,
    key: String,
    confirmed: bool,
) -> Result<WorkspaceState, String> {
    database.set_note_definition_confirmed(&source_id, &kind, &key, confirmed)
}

#[tauri::command]
pub(crate) fn save_schema_profile(
    database: State<'_, AppDatabase>,
    source_id: String,
    name: String,
) -> Result<WorkspaceState, String> {
    database.save_schema_profile(source_id, name)
}

#[tauri::command]
pub(crate) fn apply_schema_profile(
    database: State<'_, AppDatabase>,
    source_id: String,
    schema_profile_id: String,
) -> Result<WorkspaceState, String> {
    database.apply_schema_profile(source_id, schema_profile_id)
}

#[tauri::command]
pub(crate) fn schema_profile_compatibility(
    database: State<'_, AppDatabase>,
    source_id: String,
    schema_profile_id: String,
) -> Result<SchemaProfileCompatibility, String> {
    database.schema_profile_compatibility(source_id, schema_profile_id)
}

#[tauri::command]
pub(crate) fn apply_schema_profile_bindings(
    database: State<'_, AppDatabase>,
    source_id: String,
    schema_profile_id: String,
    bindings: Vec<SchemaProfileFieldBinding>,
) -> Result<WorkspaceState, String> {
    database.apply_schema_profile_bindings(source_id, schema_profile_id, bindings)
}

#[tauri::command]
pub(crate) fn update_global_metadata_settings(
    database: State<'_, AppDatabase>,
    apply_mode: GlobalMetadataApplyMode,
    binding_mode: GlobalMetadataBindingMode,
) -> Result<WorkspaceState, String> {
    database.update_global_metadata_settings(apply_mode, binding_mode)
}

#[tauri::command]
pub(crate) fn global_metadata_profile_compatibility(
    source_id: String,
    global_metadata_profile_id: String,
    database: State<'_, AppDatabase>,
) -> Result<crate::GlobalMetadataProfileCompatibility, String> {
    database.global_metadata_profile_compatibility(source_id, global_metadata_profile_id)
}

#[tauri::command]
pub(crate) fn apply_global_metadata_profile(
    database: State<'_, AppDatabase>,
    source_id: String,
    global_metadata_profile_id: String,
) -> Result<WorkspaceState, String> {
    database.apply_global_metadata_profile(source_id, global_metadata_profile_id)
}

#[tauri::command]
pub(crate) fn save_global_metadata_profile(
    database: State<'_, AppDatabase>,
    source_id: String,
    name: String,
    global_metadata_profile_id: Option<String>,
) -> Result<WorkspaceState, String> {
    database.save_global_metadata_profile(source_id, name, global_metadata_profile_id)
}

#[tauri::command]
pub(crate) fn save_log_parser_profile(
    database: State<'_, AppDatabase>,
    source_id: String,
    name: String,
    field_bindings: Vec<EventFieldBinding>,
) -> Result<WorkspaceState, String> {
    database.save_log_parser_profile(source_id, name, field_bindings)
}

#[tauri::command]
pub(crate) fn apply_log_parser_profile(
    database: State<'_, AppDatabase>,
    source_id: String,
    log_parser_profile_id: String,
    field_bindings: Vec<EventFieldBinding>,
) -> Result<WorkspaceState, String> {
    database.apply_log_parser_profile(source_id, log_parser_profile_id, field_bindings)
}

/// 답을 맞다고 표시하거나(풀이 예시로 재사용) 표시를 거둔다.
#[tauri::command]
pub(crate) fn set_analysis_run_confirmed(
    database: State<'_, AppDatabase>,
    run_id: String,
    confirmed: bool,
) -> Result<WorkspaceState, String> {
    database.set_analysis_run_confirmed(run_id, confirmed)
}

#[tauri::command]
pub(crate) fn remove_data_source(
    database: State<'_, AppDatabase>,
    source_id: String,
) -> Result<WorkspaceState, String> {
    database.remove_data_source(source_id)
}

#[tauri::command]
pub(crate) fn create_tab(
    database: State<'_, AppDatabase>,
    title: Option<String>,
) -> Result<WorkspaceState, String> {
    database.create_tab(title)
}

#[tauri::command]
pub(crate) fn select_tab(
    database: State<'_, AppDatabase>,
    tab_id: String,
) -> Result<WorkspaceState, String> {
    database.select_tab(tab_id)
}

#[tauri::command]
pub(crate) fn close_tab(
    database: State<'_, AppDatabase>,
    tab_id: String,
) -> Result<WorkspaceState, String> {
    database.close_tab(tab_id)
}

#[tauri::command]
pub(crate) fn rename_tab(
    database: State<'_, AppDatabase>,
    tab_id: String,
    title: String,
) -> Result<WorkspaceState, String> {
    database.rename_tab(tab_id, title)
}

#[tauri::command]
pub(crate) fn reorder_tabs(
    database: State<'_, AppDatabase>,
    tab_id: String,
    before_tab_id: Option<String>,
) -> Result<WorkspaceState, String> {
    database.reorder_tabs(tab_id, before_tab_id)
}

/// AIDA 전체 차트 모양 설정(차트 종류 팝업): {차트 종류: {옵션: 값}}.
#[tauri::command]
pub(crate) fn chart_style_settings(database: State<'_, AppDatabase>) -> Result<serde_json::Value, String> {
    database.chart_style_settings()
}

/// 한 차트 종류의 AIDA 전체 설정을 바꾼다(빈 옵션이면 기본 모양으로). 바뀐 뒤의 전체 설정을 돌려준다.
#[tauri::command]
pub(crate) fn save_chart_style_settings(
    database: State<'_, AppDatabase>,
    chart_kind: String,
    options: serde_json::Value,
) -> Result<serde_json::Value, String> {
    database.save_chart_style_settings(chart_kind, options)
}

/// 결과 하나의 차트 모양만 바꾼다(결과 화면의 "모양 편집"). 다른 차트와 기본값은 그대로다.
#[tauri::command]
pub(crate) fn update_analysis_run_chart_looks(
    database: State<'_, AppDatabase>,
    run_id: String,
    looks: serde_json::Value,
) -> Result<WorkspaceState, String> {
    database.update_analysis_run_chart_looks(run_id, looks)
}

#[tauri::command]
pub(crate) fn update_preferences(
    database: State<'_, AppDatabase>,
    theme: String,
    locale: String,
) -> Result<WorkspaceState, String> {
    database.update_preferences(theme, locale)
}

// LLM 연결 명령. `provider`(OPENAI | ANTHROPIC)가 없으면(예전 화면) 지금 쓰는 provider, 없으면 OpenAI다.

#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) fn save_llm_api_key(
    database: State<'_, AppDatabase>,
    api_key: String,
    provider: Option<crate::LlmProvider>,
) -> Result<WorkspaceState, String> {
    let provider = database.llm_provider_or_focus(provider)?;
    database.save_llm_api_key(provider, api_key)
}

#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) fn delete_llm_api_key(database: State<'_, AppDatabase>, provider: Option<crate::LlmProvider>) -> Result<WorkspaceState, String> {
    let provider = database.llm_provider_or_focus(provider)?;
    database.delete_llm_api_key(provider)
}

#[tauri::command]
pub(crate) fn select_llm_model(
    database: State<'_, AppDatabase>,
    model: String,
    provider: Option<crate::LlmProvider>,
) -> Result<WorkspaceState, String> {
    let provider = database.llm_provider_or_focus(provider)?;
    database.select_llm_model(provider, model)
}

/// 분석에 쓸 provider를 바꾼다(키가 등록된 provider만).
#[tauri::command]
pub(crate) fn select_llm_provider(database: State<'_, AppDatabase>, provider: crate::LlmProvider) -> Result<WorkspaceState, String> {
    database.select_llm_provider(provider)
}

#[tauri::command]
pub(crate) fn select_llm_auth_method(
    database: State<'_, AppDatabase>,
    auth_method: crate::LlmAuthMethod,
) -> Result<WorkspaceState, String> {
    database.select_llm_auth_method(auth_method)
}

/// provider의 등록된 키로 모델 목록 호출(Anthropic은 쪽마다 한 번). 쓸 수 있고 AIDA가 내놓는 모델을
/// 설정의 모델 목록으로 유지한다(AIDA가 검증한 것 먼저).
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn verify_llm_connection(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    provider: Option<crate::LlmProvider>,
) -> Result<WorkspaceState, String> {
    let provider = database.llm_provider_or_focus(provider)?;
    let (request, generation) = database.llm_verification_request(provider)?;
    let verification = crate::sidecar::llm_verify(app, request).await?;
    database.record_llm_models(provider, verification, &generation)
}

// ChatGPT 구독 로그인(Sign in with ChatGPT). 흐름은 `chatgpt.rs`: 시작(브라우저로 로그인 주소) → 기다림(callback, token 저장, 모델 확인).

/// 로그인을 시작한다: 기본 브라우저로 OpenAI 로그인 화면을 열고 그 주소를 돌려준다(브라우저가 열리지 않으면 화면이 복사하게 한다).
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn begin_chatgpt_sign_in(app: AppHandle) -> Result<crate::ChatgptSignInStart, String> {
    crate::chatgpt::begin_sign_in(&app).await
}

/// 시작한 로그인이 끝날 때까지 기다린다(최대 10분, 취소 가능). 끝나면 로그인 상태와 플랜 모델 목록을 담은 상태.
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn finish_chatgpt_sign_in(app: AppHandle) -> Result<WorkspaceState, String> {
    crate::chatgpt::finish_sign_in(&app).await
}

#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) fn cancel_chatgpt_sign_in(app: AppHandle) {
    crate::chatgpt::cancel_sign_in(&app);
}

/// 로그아웃: OpenAI에 폐기를 요청하고 이 PC의 로그인을 지운다(인증 방식은 바꾸지 않는다).
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn sign_out_chatgpt(app: AppHandle) -> Result<WorkspaceState, String> {
    crate::chatgpt::sign_out(&app).await
}

/// 로그인한 플랜이 내놓는 모델을 다시 확인한다(모델 목록 호출 한 번).
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) async fn verify_chatgpt_connection(app: AppHandle) -> Result<WorkspaceState, String> {
    crate::chatgpt::verify_plan_models(&app).await
}

#[tauri::command]
pub(crate) fn select_chatgpt_model(database: State<'_, AppDatabase>, model: String) -> Result<WorkspaceState, String> {
    database.select_chatgpt_model(model)
}

/// ChatGPT 사용량 화면("사용량 관리")을 기본 브라우저로 연다.
#[cfg(target_os = "windows")]
#[tauri::command]
pub(crate) fn open_chatgpt_usage() -> Result<(), String> {
    crate::chatgpt::open_usage()
}

#[tauri::command]
pub(crate) fn update_user_time_zone(database: State<'_, AppDatabase>, time_zone: String) -> Result<WorkspaceState, String> {
    database.update_user_time_zone(time_zone)
}

/// 켜면 설명이 없는 데이터의 초안을 만들고, 끄면 도는 초안을 멈추고 모델 없이 관찰만 이어 간다.
#[tauri::command]
pub(crate) fn update_metadata_ai_draft(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    runner: State<'_, MetadataDraftRunner>,
    cancellation: State<'_, AnalysisCancellationRegistry>,
    enabled: bool,
) -> Result<WorkspaceState, String> {
    let state = database.update_metadata_ai_draft(enabled)?;
    if !enabled {
        runner.stop_all(&cancellation);
    }
    start_metadata_drafts(&app);
    Ok(state)
}

#[tauri::command]
pub(crate) fn update_result_display(
    database: State<'_, AppDatabase>,
    show_result_table: bool,
    show_developer_details: bool,
) -> Result<WorkspaceState, String> {
    database.update_result_display(show_result_table, show_developer_details)
}

#[tauri::command]
pub(crate) fn update_sidebar_sections(
    database: State<'_, AppDatabase>,
    workspaces: bool,
    chat_sessions: bool,
    data_sources: bool,
    schema_explorer: bool,
) -> Result<WorkspaceState, String> {
    database.update_sidebar_sections(workspaces, chat_sessions, data_sources, schema_explorer)
}

#[tauri::command]
pub(crate) fn update_tab_state(
    database: State<'_, AppDatabase>,
    tab_id: String,
    command_text: String,
    active_view: String,
    last_command: Option<String>,
) -> Result<WorkspaceState, String> {
    database.update_tab_state(tab_id, command_text, active_view, last_command)
}

#[tauri::command]
pub(crate) fn rename_project_dashboard(
    database: State<'_, AppDatabase>,
    dashboard_id: String,
    name: String,
) -> Result<WorkspaceState, String> {
    database.rename_project_dashboard(dashboard_id, name)
}

#[tauri::command]
pub(crate) fn delete_project_dashboard(
    database: State<'_, AppDatabase>,
    dashboard_id: String,
) -> Result<WorkspaceState, String> {
    database.delete_project_dashboard(dashboard_id)
}

/// 대시보드 만들기 창과 "지표 추가": 선택한 프로젝트의 모든 채팅에서 넣을 수 있는 결과 목록.
#[tauri::command]
pub(crate) fn project_charts(database: State<'_, AppDatabase>) -> Result<Vec<ProjectChart>, String> {
    database.project_charts()
}

/// 대시보드 만들기(새 이름)와 "지표 추가"(기존 대시보드): 고른 결과들을 한 번에 넣는다(모두 넣거나 하나도 넣지 않음).
#[tauri::command]
pub(crate) fn add_analysis_runs_to_dashboard(
    database: State<'_, AppDatabase>,
    run_ids: Vec<String>,
    dashboard_id: Option<String>,
    new_dashboard_name: Option<String>,
) -> Result<WorkspaceState, String> {
    database.add_analysis_runs_to_dashboard(run_ids, dashboard_id, new_dashboard_name)
}

/// 지표 빌더 미리 보기: 고른 정의로 코드가 쓴 질의를 실행해 결과와 차트를 돌려준다(모델 호출 없음, 저장하지 않음).
#[tauri::command]
pub(crate) async fn preview_dashboard_metric(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    definition: crate::MetricDefinition,
    locale: String,
) -> Result<crate::MetricPreview, String> {
    let request = database.metric_preview_request(&definition, &locale)?;
    crate::sidecar::metric_preview(app, request).await
}

/// 카드 편집기의 넣기 전 예상 비용: 미리 보기와 같은 테이블 검사를 거쳐 sidecar가 실행 없이 비용만 추정한다
/// (클라우드처럼 질의마다 요금이 붙는 소스만 값이 있고, 그 밖은 null).
#[tauri::command]
pub(crate) async fn estimate_dashboard_metric(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    definition: crate::MetricDefinition,
    locale: String,
) -> Result<crate::MetricEstimate, String> {
    let request = database.metric_preview_request(&definition, &locale)?;
    crate::sidecar::metric_estimate(app, request).await
}

/// 지표 빌더로 만든 지표를 카드로 넣는다(기존 대시보드 또는 새 이름). 저장하는 결과는 화면이 보낸 것이 아니라 여기서 다시 계산한 것이다.
#[tauri::command]
pub(crate) async fn add_dashboard_metric(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    definition: crate::MetricDefinition,
    locale: String,
    dashboard_id: Option<String>,
    new_dashboard_name: Option<String>,
    looks: Option<serde_json::Value>,
) -> Result<WorkspaceState, String> {
    let request = database.metric_preview_request(&definition, &locale)?;
    let preview = crate::sidecar::metric_preview(app, request).await?;
    database.add_metric_to_dashboard(preview, dashboard_id, new_dashboard_name, looks)
}

/// "카드 편집": 카드 편집기로 만든 카드의 정의를 바꾸고 다시 계산한 결과로 카드를 덮어쓴다(자리·크기·이름 유지,
/// 편집기에서 고른 차트 모양은 같은 저장에서 함께, 없으면 기존 모양 유지).
#[tauri::command]
pub(crate) async fn update_dashboard_tile_metric(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    tile_id: String,
    definition: crate::MetricDefinition,
    locale: String,
    looks: Option<serde_json::Value>,
) -> Result<WorkspaceState, String> {
    let request = database.metric_preview_request(&definition, &locale)?;
    let preview = crate::sidecar::metric_preview(app, request).await?;
    database.update_dashboard_tile_metric(tile_id, preview, looks)
}

#[tauri::command]
pub(crate) fn remove_dashboard_tile(database: State<'_, AppDatabase>, tile_id: String) -> Result<WorkspaceState, String> {
    database.remove_dashboard_tile(tile_id)
}

/// 카드 정리: 순서(목록 순서)와 칸 크기(가로 칸 수·세로 줄 수)를 한 번에 저장한다.
#[tauri::command]
pub(crate) fn arrange_dashboard_tiles(
    database: State<'_, AppDatabase>,
    dashboard_id: String,
    tiles: Vec<DashboardTileArrangeInput>,
) -> Result<WorkspaceState, String> {
    database.arrange_dashboard_tiles(dashboard_id, tiles)
}

/// 카드 하나의 차트 모양만 바꾼다(카드 메뉴의 "차트 설정"). 카드를 만든 결과와 다른 카드는 그대로다.
#[tauri::command]
pub(crate) fn update_dashboard_tile_chart_looks(
    database: State<'_, AppDatabase>,
    tile_id: String,
    looks: serde_json::Value,
) -> Result<WorkspaceState, String> {
    database.update_dashboard_tile_chart_looks(tile_id, looks)
}

/// 카드 이름을 바꾼다(빈 이름이면 차트 제목으로 돌아간다).
#[tauri::command]
pub(crate) fn rename_dashboard_tile(database: State<'_, AppDatabase>, tile_id: String, title: String) -> Result<WorkspaceState, String> {
    database.rename_dashboard_tile(tile_id, title)
}

/// 대시보드의 새로 고침 기록 목록(최근 것부터).
#[tauri::command]
pub(crate) fn project_dashboard_snapshots(database: State<'_, AppDatabase>, dashboard_id: String) -> Result<Vec<DashboardSnapshotSummary>, String> {
    database.project_dashboard_snapshots(dashboard_id)
}

/// 지난 새로 고침 하나(그때 카드들 그대로, 읽기 전용).
#[tauri::command]
pub(crate) fn project_dashboard_snapshot(database: State<'_, AppDatabase>, snapshot_id: String) -> Result<DashboardSnapshot, String> {
    database.project_dashboard_snapshot(snapshot_id)
}

/// 대시보드의 모든 카드를 저장된 계획으로 다시 계산한다(결정적 경로, LLM 호출 없음). 카드는 sidecar 프로세스 하나에서 차례로
/// 계산하고(`dashboard-refresh`), 원본 DB에 연결하지 못하면 같은 연결의 다른 카드는 기다리지 않고 같은 이유로 끝난다.
/// 카드 한도·전체 한도(`dashboard_refresh::STANDARD_LIMITS`) 안에 끝나지 않은 카드는 시간 초과로 남는다. 결과와 함께 기록 하나를 남긴다.
#[tauri::command]
pub(crate) async fn refresh_project_dashboard(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    dashboard_id: String,
    trigger: DashboardSnapshotTrigger,
) -> Result<WorkspaceState, String> {
    let requests = database.dashboard_refresh_requests(dashboard_id.clone())?;
    let cards: Vec<(String, serde_json::Value)> = requests
        .iter()
        .filter_map(|(target, request)| request.as_ref().ok().map(|request| (target.tile_id.clone(), request.clone())))
        .collect();
    let mut finished = if cards.is_empty() {
        std::collections::HashMap::new()
    } else {
        crate::sidecar::dashboard_refresh(app.clone(), cards).await
    };
    let outcomes = requests
        .into_iter()
        .map(|(target, request)| {
            let outcome = match request {
                Err(error) => Err(error),
                Ok(_) => match finished.remove(&target.tile_id) {
                    Some(crate::sidecar::CardRefresh::Page(page)) => Ok((page.result, page.applied_periods, page.display)),
                    Some(crate::sidecar::CardRefresh::ConnectionFailed) => Err(DashboardTileRefreshError::SourceUnreachable),
                    Some(crate::sidecar::CardRefresh::TimedOut) => Err(DashboardTileRefreshError::TimedOut),
                    // 계산 중 실패, 또는 sidecar를 시작하지 못했다.
                    Some(crate::sidecar::CardRefresh::Failed) | None => Err(DashboardTileRefreshError::RefreshFailed),
                },
            };
            (target, outcome)
        })
        .collect();
    database.apply_dashboard_refresh(dashboard_id, outcomes, trigger)
}

/// UI가 렌더링한 차트 PNG를 저장한다. 기본은 선택한
/// 채팅 세션의 차트 폴더이며, `choose_location`이면 사용자가 경로를 고른다.
/// 저장 대화상자를 취소하면 `None`을 돌려준다.
#[tauri::command]
pub(crate) async fn save_chart_image(
    database: State<'_, AppDatabase>,
    run_id: String,
    png: Vec<u8>,
    title: String,
    choose_location: bool,
) -> Result<Option<SavedChartImage>, String> {
    if !choose_location {
        return database.save_chart_image_to_session(&run_id, &png, &title).map(Some);
    }
    let directory = database.chart_image_directory(&run_id)?;
    std::fs::create_dir_all(&directory).map_err(|_| "Unable to create the chart image folder.".to_string())?;
    let file_name = database.chart_image_file_name(&title)?;
    let chosen = std::thread::spawn(move || crate::save_dialog::pick_png_save_path(&directory, &file_name, "Save chart image"))
        .join()
        .map_err(|_| "The Windows save dialog closed unexpectedly.".to_string())??;
    match chosen {
        Some(path) => database.save_chart_image_to_path(&png, &path).map(Some),
        None => Ok(None),
    }
}

/// `run_id`를 만든 채팅의 차트 이미지 폴더를 탐색기에서 연다.
#[tauri::command]
pub(crate) fn open_chart_image_folder(database: State<'_, AppDatabase>, run_id: String) -> Result<(), String> {
    let directory = database.chart_image_directory(&run_id)?;
    std::fs::create_dir_all(&directory).map_err(|_| "Unable to create the chart image folder.".to_string())?;
    #[cfg(target_os = "windows")]
    {
        std::process::Command::new("explorer.exe")
            .arg(&directory)
            .spawn()
            .map_err(|_| "Unable to open the chart image folder.".to_string())?;
        Ok(())
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = directory;
        Err("The chart image folder can only be opened on Windows.".to_string())
    }
}

/// 사용자 말이 어떤 종류인지 sidecar 요청에 싣는다(계약 fixture: `tests/fixtures/contracts/analysis-request-follow-up.json`).
/// 답 아래 "정정"으로 보낸 말이면 고치는 답의 실행 id(`correctionOf`)를 싣는다: sidecar가 그 답의 정정으로 읽는다(`follow_up.resolve`).
/// 정정은 질문 하나를 고치는 말이므로 여러 질문으로 나누지 않는다. 그 밖의 사용자 메시지는 따로 계산할 질문이 둘 이상인지 읽는다
/// (`splitQuestions`). 되묻기에 답한 요청은 이미 질문 하나이므로 나누지 않는다.
fn mark_request_kind(request: &mut serde_json::Value, correction_of: Option<String>, answers_clarification: bool) {
    match correction_of.filter(|run_id| !run_id.trim().is_empty()) {
        Some(run_id) => request["correctionOf"] = serde_json::Value::String(run_id),
        None if !answers_clarification => request["splitQuestions"] = serde_json::Value::Bool(true),
        None => {}
    }
}

#[tauri::command]
pub(crate) async fn run_analysis(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    cancellation: State<'_, AnalysisCancellationRegistry>,
    tab_id: String,
    request_text: String,
    operation_id: String,
    clarification: Option<crate::AnalysisClarificationAnswer>,
    request_group: Option<crate::AnalysisRequestGroup>,
    correction_of: Option<String>,
) -> Result<WorkspaceState, String> {
    // 질문을 이해할 모델이 없으면 계산하지 않는다(모델 없이 답하는 planner는 없다). 묶음의 질문 다시 시도도 여기를 지난다.
    database.require_analysis_model()?;
    // 아직 이름이 없는 채팅(기본 제목, 답 없음)이면 실행이 끝난 뒤 보낸 메시지로 제목을 붙인다. 성공·실패·취소, 한 답·여러 질문·
    // 질문 다시 시도 모두 같은 한 곳(`AppDatabase::title_chat_after_request`)을 지난다. 다시 시도는 원래 메시지 전체로 붙인다.
    let untitled = database.untitled_chat(&tab_id).ok().flatten();
    let title_message = request_group.as_ref().map_or_else(|| request_text.clone(), |group| group.text.clone());
    let outcome = analyse_request(
        app, &database, &cancellation, tab_id.clone(), request_text, operation_id, clarification, request_group, correction_of,
    )
    .await;
    database.title_chat_after_request(&tab_id, untitled.as_deref(), &title_message, outcome)
}

/// 분석 요청 하나의 실행과 저장(`run_analysis`의 본문).
#[allow(clippy::too_many_arguments)]
async fn analyse_request(
    app: AppHandle,
    database: &State<'_, AppDatabase>,
    cancellation: &State<'_, AnalysisCancellationRegistry>,
    tab_id: String,
    request_text: String,
    operation_id: String,
    clarification: Option<crate::AnalysisClarificationAnswer>,
    request_group: Option<crate::AnalysisRequestGroup>,
    correction_of: Option<String>,
) -> Result<WorkspaceState, String> {
    // 한 메시지의 여러 질문 중 하나를 다시 계산한다(화면의 다시 시도): 다시 나누지 않고, 앞 질문의 저장된 답이 모두 있을 때만
    // 그 질문을 계산해 같은 묶음으로 저장한다(analysis_group::retry_member).
    if let Some(group) = request_group {
        let outcome = crate::analysis_group::retry_member(&app, &tab_id, &operation_id, &request_text, &group).await;
        cancellation.discard(&operation_id);
        return outcome.and_then(|_| database.snapshot());
    }
    // 질문은 메타데이터 초안을 만들지 않는다: 초안은 데이터를 연결할 때 백그라운드로 만든다.
    // clarification은 이 요청의 측정값에 대한 AIDA 질문에 사용자가 한 답이다.
    let mut request = database.analysis_request_with_clarification(tab_id.clone(), request_text.clone(), clarification.as_ref())?;
    mark_request_kind(&mut request, correction_of, clarification.is_some());
    // 정정이 가리킨 답이 최근 대화 밖이어도 그 답을 정정 대상으로 싣는다(같은 채팅에 있을 때만).
    if let Some(target) = request["correctionOf"].as_str().map(str::to_string) {
        database.carry_correction_target(&mut request, &tab_id, &target)?;
    }
    let note_app = app.clone();
    let progress = crate::sidecar::ProgressLabel { operation_id: operation_id.clone(), question_index: None };
    let response =
        match crate::sidecar::analyze(app.clone(), request, operation_id.clone(), progress, &cancellation).await {
            Ok(crate::sidecar::SidecarAnalysisOutcome::Answer(response)) => *response,
            Ok(crate::sidecar::SidecarAnalysisOutcome::Split { split, planning }) => {
                // 따로 계산할 질문이 둘 이상: 메시지를 읽은 호출의 사용량을 남기고 질문마다 분석을 실행한다(analysis_group).
                if let Some(planning) = planning.as_ref() {
                    let _ = database.record_split_usage(&tab_id, planning);
                }
                crate::analysis_group::run_group(app, tab_id, operation_id, request_text, split).await?;
                return database.snapshot();
            }
            Err(failure) => {
                // 취소는 sidecar를 종료하므로, 요청한 취소가 여기서는
                // 실패한 실행으로 나타난다. 오류가 아니라 취소로 보고한다.
                let was_canceled = cancellation.take_cancellation(&operation_id);
                cancellation.discard(&operation_id);
                if let Some(planning) = failure.planning.as_ref() {
                    // 실패한 GPT 계획 실행(또는 마감을 넘겨 멈춘 실행)도 비용이 들었다.
                    // 사용량, 오류, 단계별 초를 남긴다. 장부 쓰기 오류가 사용자가 봐야 할
                    // 분석 오류를 대신하면 안 된다.
                    let error = if was_canceled { crate::sidecar::ANALYSIS_CANCELED } else { failure.message.as_str() };
                    let _ = database.record_failed_run(&tab_id, planning, error);
                }
                return Err(if was_canceled {
                    crate::sidecar::ANALYSIS_CANCELED.to_string()
                } else {
                    failure.message
                });
            }
        };
    if cancellation.take_cancellation(&operation_id) {
        return Err(crate::sidecar::ANALYSIS_CANCELED.to_string());
    }
    // 사용자가 계속 지킬 규칙으로 말했으면(sidecar `follow_up`의 `rule`) 답을 저장하기 전에 답이 읽은 첫 소스의 메모에 더하고,
    // 실제 결과(`followUp.ruleSaved`)를 답 기록에 남긴다. 저장에 실패해도 답은 저장되고 화면은 실패를 알린다.
    let mut response = response;
    let previous = response.selected_source_ids.first().and_then(|source_id| database.note_definitions(source_id).ok().flatten());
    let added = database.apply_follow_up_rule(&mut response.result.planning, &response.selected_source_ids);
    let state = database.save_analysis_run(tab_id.clone(), request_text, response)?;
    // 말로 대시보드를 요청했으면 넣을 결과들을 만들기 제안으로 답에 남긴다(만들기는 화면의 만들기 창에서). 실패는 답에 남고 답 저장은 그대로다.
    let state = match database.apply_dashboard_request(&tab_id) {
        Ok(true) => database.snapshot()?,
        _ => state,
    };
    // 정정 답이면 그 정정이 고친 답의 대시보드 카드를 정정 답으로 덮어쓴다(모델 호출 없음). 실패해도 답은 그대로다.
    let state = match database.apply_correction_to_cards(&tab_id) {
        Ok(true) => database.snapshot()?,
        _ => state,
    };
    if let Some(source_id) = added {
        if let Ok(Some((request, basis))) = database.source_note_request(&source_id, previous.as_ref()) {
            if let Ok(understood) = crate::sidecar::understand_notes(note_app, request).await {
                let _ = database.save_note_definitions(&source_id, &basis, &understood);
            }
        }
        return database.snapshot();
    }
    Ok(state)
}

#[tauri::command]
pub(crate) fn cancel_analysis(
    cancellation: State<'_, AnalysisCancellationRegistry>,
    operation_id: String,
) -> Result<(), String> {
    cancellation.cancel(&operation_id)
}

#[tauri::command]
pub(crate) async fn analysis_result_page(
    app: AppHandle,
    database: State<'_, AppDatabase>,
    run_id: String,
    page: u64,
) -> Result<crate::AnalysisResultRecord, String> {
    let request = database.analysis_result_page_request(run_id.clone(), page)?;
    let result = crate::sidecar::analysis_page(app, request).await?;
    database.cache_analysis_result_row_count(&run_id, result.row_count)?;
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::{mark_request_kind, MetadataDraftProgress, MetadataDraftRunner};

    /// 초안을 끄면 도는 lane이 모두 멈추고, 끝난 lane에는 다음 작업을 막는 멈춤 표시가 남지 않는다.
    #[test]
    fn turning_drafts_off_stops_every_running_lane_and_leaves_no_mark_behind() {
        let (runner, cancellation) = (MetadataDraftRunner::default(), crate::sidecar::AnalysisCancellationRegistry::default());
        for lane in ["lane-1", "lane-2", "finished"] {
            runner.track(lane);
        }
        runner.finish("finished", &cancellation);
        runner.stop_all(&cancellation);
        assert_eq!(["lane-1", "lane-2", "finished"].map(|lane| cancellation.is_canceled(lane)), [true, true, false]);
        runner.finish("lane-1", &cancellation);
        assert!(!cancellation.is_canceled("lane-1"), "a stop that arrives as the lane ends is forgotten with it");
    }

    /// 정정으로 보낸 말은 고치는 답의 실행 id를 싣고 나누지 않는다. 일반 말은 나누기를 켜고, 되묻기 답은 둘 다 없다.
    #[test]
    fn a_fix_carries_the_answer_it_fixes_and_is_not_split() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../tests/fixtures/contracts/analysis-request-follow-up.json")).unwrap();
        let target = fixture["correctionOf"].as_str().unwrap().to_string();
        assert!(fixture["previousTurns"].as_array().unwrap().iter().any(|turn| turn["runId"] == target), "the fixture names one of its own turns");

        let mut fix = serde_json::json!({});
        mark_request_kind(&mut fix, Some(target.clone()), false);
        assert_eq!(fix, serde_json::json!({"correctionOf": target}));

        let mut typed = serde_json::json!({});
        mark_request_kind(&mut typed, None, false);
        assert_eq!(typed, serde_json::json!({"splitQuestions": true}));

        let mut answer = serde_json::json!({});
        mark_request_kind(&mut answer, None, true);
        assert_eq!(answer, serde_json::json!({}));

        let mut blank = serde_json::json!({});
        mark_request_kind(&mut blank, Some("  ".to_string()), false);
        assert_eq!(blank, serde_json::json!({"splitQuestions": true}), "a blank id is no id");
    }

    /// `tests/fixtures/contracts/metadata-draft-progress.json`을 프론트엔드 테스트와 공유한다.
    #[test]
    fn draft_progress_events_serialize_as_the_shared_fixture() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../tests/fixtures/contracts/metadata-draft-progress.json")).unwrap();
        let events = [(0, 54), (12, 54), (54, 54)]
            .map(|(done, total)| serde_json::to_value(MetadataDraftProgress { done, total }).unwrap());
        assert_eq!(serde_json::Value::Array(events.to_vec()), fixture["events"]);
    }
}
