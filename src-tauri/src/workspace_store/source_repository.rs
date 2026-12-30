use crate::data_source::{
    classify_event_fields, detect_local_file_with_text_encoding, event_log_capabilities,
    semantic_metadata_with_event_bindings, ColumnMetadata, RelationalMetadata,
    ColumnMetadataUpdate, DataSource, DataSourceUpdateMode, DetectionEvidence, MetadataCacheStatus,
    SemanticMetadataOrigin, SourceMetadataCache, SourceReference, SourceSchema, TextEncoding, STORED_AS_CHOICES,
};
#[cfg(target_os = "windows")]
use crate::{DirectDatabaseConnectionRequest, DirectDatabaseTable};
#[cfg(target_os = "windows")]
use crate::odbc::OdbcQueryableAdapter;
use crate::queryable::{QueryableDataSourceAdapter, QueryableTable, SqliteQueryableAdapter};
use crate::{
    direct_database_safe_config, is_sqlite_database_file, relational_capabilities,
    relational_table_display_name, validate_direct_database_config,
    SchemaProfileCompatibility, SchemaProfileFieldBinding, WorkspaceState,
};
use rusqlite::{params, Connection, OptionalExtension};
use std::path::Path;
use uuid::Uuid;

use super::AppDatabase;

/// 문서형 컬렉션(MongoDB) 소스의 adapter. 메타데이터는 테이블처럼 저장하지만 질의는 집계 문법이다(sidecar `mongo_runner`).
pub(crate) const DOCUMENT_ADAPTER: &str = "document_collection";

/// 문서형 컬렉션이 받는 연산. SQL 질의 대신 읽기 전용 집계 하나로 계획한다.
fn document_capabilities() -> Vec<String> {
    ["FILTER", "PROJECT", "AGGREGATE", "GROUP_BY", "JOIN", "TIME_FILTER"].into_iter().map(str::to_string).collect()
}

/// 직접 연결로 찾은 표들의 DataSource(연결 참조 `connection_id`를 가리킨다).
#[cfg(target_os = "windows")]
fn direct_sources(
    provider: crate::DirectDatabaseProvider,
    connection_name: &str,
    tables: Vec<DirectDatabaseTable>,
    workspace_id: &str,
    connection_id: &str,
) -> Vec<DataSource> {
    tables
        .into_iter()
        .map(|table| {
                    // MongoDB 컬렉션: 문서형 소스(모양이 정해진 표가 아니다). 이름은 컬렉션 이름만, 구조는 표본 구조를 함께 둔다.
                    let document = provider == crate::DirectDatabaseProvider::Mongodb;
                    let table_display_name = if document { table.table.clone() } else { [&table.catalog, &table.schema, &table.table]
                        .into_iter()
                        .filter(|part| !part.is_empty())
                        .cloned()
                        .collect::<Vec<_>>()
                        .join(".") };
                    let field_count = table.fields.len();
                    let source = DataSource {
                        id: Uuid::new_v4().to_string(),
                        workspace_id: workspace_id.to_string(),
                        display_name: format!("{connection_name} · {table_display_name}"),
                        source_kind: "DATABASE_CONNECTION".to_string(),
                        provider: provider.as_database_value().to_string(),
                        format: provider.as_database_value().to_string(),
                        modality: if document { "DOCUMENT_COLLECTION" } else { "QUERYABLE_RELATIONAL" }.to_string(),
                        freshness: "UNKNOWN".to_string(),
                        update_mode: DataSourceUpdateMode::Auto,
                        text_import: None,
                        schema: SourceSchema {
                            document_structure: table.document_structure,
                            structure_kind: if document { "DOCUMENT_COLLECTION" } else { "RELATIONAL_TABLE" }.to_string(),
                            fields: table.fields,
                        },
                        relational_metadata: Some(RelationalMetadata {
                            catalog: table.catalog,
                            schema: table.schema,
                            table: table.table.clone(),
                            primary_key: table.primary_key,
                            foreign_keys: table.foreign_keys,
                            indexes: Vec::new(),
                        }),
                        semantic_metadata: vec![
                            if document { "DOCUMENT" } else { "RELATIONAL" }.to_string(),
                            "READ_ONLY".to_string(),
                            provider.as_database_value().to_string(),
                        ],
                        column_metadata: Vec::new(),
                        schema_profile_id: None,
                        global_metadata_profile_id: None,
                        global_metadata_binding: None,
                        log_parser_profile_id: None,
                        capabilities: if document { document_capabilities() } else { relational_capabilities() },
                        source_reference: SourceReference::DatabaseConnection {
                            connection_reference_id: connection_id.to_string(),
                            resource: Some(table.table),
                            folder_scope_id: None,
                            folder_root_name: None,
                            folder_relative_path: None,
                        },
                        adapter_type: if document { DOCUMENT_ADAPTER } else { "direct_queryable" }.to_string(),
                        detection: DetectionEvidence {
                            method: "catalog_discovery".to_string(),
                            detail: if document {
                                format!("Read-only MongoDB discovery sampled collection '{table_display_name}' and found {field_count} field paths.")
                            } else {
                                format!(
                                    "Read-only {} catalog discovery found table '{}' with {} columns.",
                                    provider.as_database_value(),
                                    table_display_name,
                                    field_count,
                                )
                            },
                        },
                        metadata_cache: SourceMetadataCache::default(),
                        created_at: String::new(),
                    };
                    source
        })
        .collect()
}

/// 직접 연결 비밀번호를 두는 곳(OS 자격 증명 저장소). 연결 참조 id마다 하나다.
trait DatabaseVault {
    /// 항목이 없다는 것이 확인되면 `Ok(None)`, 읽지 못했으면 오류다(되돌릴 값을 모르는 채 비밀을 바꾸지 않게).
    fn read(&self, reference_id: &str) -> Result<Option<String>, String>;
    fn write(&self, reference_id: &str, password: &str) -> Result<(), String>;
    fn delete(&self, reference_id: &str) -> Result<(), String>;
}

/// 직접 연결 등록 하나의 내용: 어떤 엔진의 어느 데이터베이스(`identity`)를 저장할 설정(`locator`, 비밀 없음)과 비밀로 잇는지.
/// RDB host 연결(`direct_database_safe_config`)과 Cloud 연결(`bigquery_safe_config`)이 같은 등록 경로를 쓴다.
#[cfg(target_os = "windows")]
pub(crate) struct DatabaseRegistration<'a> {
    pub provider: crate::DirectDatabaseProvider,
    pub identity: String,
    /// 데이터 목록에서 이 연결의 테이블들을 묶는 이름(`DataSource.display_name`의 앞부분).
    pub connection_name: String,
    pub locator: String,
    pub secret: &'a str,
    /// 저장된 클라우드 계정으로 연결하면 그 계정(`cloud_accounts.id`)과 로그인 방식. 그때 연결 자신의 비밀은 없다(`secret`가 비어 있음).
    /// 계정이 아직 그 방식으로 저장돼 있는지는 연결을 저장하는 transaction 안에서 다시 확인한다(계정 삭제와 겹치지 않게).
    pub cloud_account: Option<(&'a str, crate::CloudCredentialKind)>,
}

/// Windows Credential Manager(`credentials`).
struct WindowsDatabaseVault;

#[cfg(target_os = "windows")]
const DATABASE_VAULT: WindowsDatabaseVault = WindowsDatabaseVault;

impl DatabaseVault for WindowsDatabaseVault {
    fn read(&self, reference_id: &str) -> Result<Option<String>, String> {
        #[cfg(target_os = "windows")]
        {
            Ok(crate::credentials::database_password_if_present(reference_id)?.map(|password| password.expose().to_string()))
        }
        #[cfg(not(target_os = "windows"))]
        {
            let _ = reference_id;
            Ok(None)
        }
    }

    fn write(&self, reference_id: &str, password: &str) -> Result<(), String> {
        #[cfg(target_os = "windows")]
        {
            crate::credentials::store_database_password(reference_id, password)
        }
        #[cfg(not(target_os = "windows"))]
        {
            let _ = (reference_id, password);
            Err("Database passwords are stored only on Windows.".to_string())
        }
    }

    fn delete(&self, reference_id: &str) -> Result<(), String> {
        #[cfg(target_os = "windows")]
        {
            crate::credentials::delete_database_password(reference_id)
        }
        #[cfg(not(target_os = "windows"))]
        {
            let _ = reference_id;
            Ok(())
        }
    }
}

/// 로컬 파일들(DuckDB가 함께 읽는다)을 하나의 분석 대상으로 부르는 이름.
const FILES_TARGET: &str = "local files";

/// 직접 연결한 데이터베이스의 정체: provider·host·port·database. 계정·TLS·CA는 같은 연결의 설정이다(sidecar
/// `sql_runner.database_identity`와 같은 규칙).
fn direct_database_identity(config: &crate::DirectDatabaseConnectionConfig) -> String {
    format!(
        "{} {}:{}/{}",
        config.provider.as_database_value(),
        config.host.trim().to_ascii_lowercase(),
        config.port,
        config.database
    )
}

fn sqlite_identity(path: &str) -> String {
    let normalized = std::fs::canonicalize(path).map(|resolved| resolved.to_string_lossy().to_string()).unwrap_or_else(|_| path.to_string());
    // Windows canonicalize는 확장 경로 접두사(`\\?\`)를 붙인다. 비교에는 상관없지만 오류 문구에 보이므로 뗀다.
    let normalized = normalized.strip_prefix(r"\\?\").map(str::to_string).unwrap_or(normalized);
    format!("SQLITE {}", normalized.to_ascii_lowercase())
}

/// BigQuery 연결의 정체: Google Cloud 프로젝트. 로그인 방식·조회량 상한은 같은 연결의 설정이다.
fn bigquery_identity(project_id: &str) -> String {
    format!("BIGQUERY {project_id}")
}

/// 저장된 연결 참조(`queryable_connections`)의 대상 이름.
fn stored_database_identity(provider: &str, locator: &str) -> String {
    if provider == "DIRECT_MONGODB" {
        return crate::mongo_identity(&serde_json::from_str(locator).unwrap_or_default());
    }
    if provider == "DIRECT_BIGQUERY" {
        let value: serde_json::Value = serde_json::from_str(locator).unwrap_or_default();
        return bigquery_identity(value["projectId"].as_str().unwrap_or_default());
    }
    if let Some(direct) = provider.strip_prefix("DIRECT_") {
        let value: serde_json::Value = serde_json::from_str(locator).unwrap_or_default();
        return format!(
            "{} {}:{}/{}",
            direct,
            value["host"].as_str().unwrap_or_default().trim().to_ascii_lowercase(),
            value["port"].as_u64().unwrap_or_default(),
            value["database"].as_str().unwrap_or_default()
        );
    }
    match provider {
        "SQLITE" => sqlite_identity(locator),
        "ODBC" => format!("ODBC {locator}"),
        other => format!("{other} {locator}"),
    }
}

/// 고른 DBMS의 ODBC 드라이버 이름 꼴(`dialect_of_dbms_name`이 같은 dialect로 읽는다).
#[cfg(target_os = "windows")]
fn provider_dbms_name(provider: crate::DirectDatabaseProvider) -> &'static str {
    match provider {
        crate::DirectDatabaseProvider::Postgresql => "PostgreSQL",
        crate::DirectDatabaseProvider::Sqlserver => "Microsoft SQL Server",
        crate::DirectDatabaseProvider::Mysql => "MySQL",
        crate::DirectDatabaseProvider::Mariadb => "MariaDB",
        crate::DirectDatabaseProvider::Bigquery => "Google BigQuery",
        crate::DirectDatabaseProvider::Mongodb => "MongoDB",
    }
}

/// 사용자가 고른 DBMS와 ODBC 드라이버가 알려 준 DBMS(`OdbcQueryableAdapter::database_management_system`)가 다르면 연결 오류.
pub(crate) fn odbc_dbms_mismatch(provider: crate::DirectDatabaseProvider, reported: &str) -> Result<(), String> {
    let expected = match provider {
        crate::DirectDatabaseProvider::Postgresql => "postgresql",
        crate::DirectDatabaseProvider::Sqlserver => "sqlserver",
        crate::DirectDatabaseProvider::Mysql => "mysql",
        crate::DirectDatabaseProvider::Mariadb => "mariadb",
        crate::DirectDatabaseProvider::Bigquery => "bigquery",
        crate::DirectDatabaseProvider::Mongodb => "mongodb",
    };
    let found = crate::data_source::dialect_of_dbms_name(reported);
    if found == Some(expected) {
        return Ok(());
    }
    let shown = if reported.trim().is_empty() { "an unknown database" } else { reported.trim() };
    Err(format!(
        "The selected database type ({}) does not match the database this ODBC data source connects to ({shown}). Choose the matching type.",
        provider.as_database_value()
    ))
}

impl AppDatabase {
    pub fn add_local_data_source(&self, path: String) -> Result<WorkspaceState, String> {
        self.add_local_data_source_with_options(
            path,
            DataSourceUpdateMode::Auto,
            TextEncoding::Auto,
        )
    }

    #[cfg(target_os = "windows")]
    pub fn add_direct_database_sources(
        &self,
        request: &DirectDatabaseConnectionRequest,
        tables: Vec<DirectDatabaseTable>,
        selected: Option<&[crate::DatabaseTableName]>,
    ) -> Result<WorkspaceState, String> {
        self.register_direct_database_with(&request.connection, request.password.expose(), tables, selected, &DATABASE_VAULT)
    }

    /// Cloud 연결(Google Cloud 프로젝트의 BigQuery)의 테이블을 Cloud 프로젝트에 더한다. 연결은 저장된 클라우드 계정
    /// (`account_id`, `keep_cloud_account`)을 가리키고 자기 비밀을 두지 않는다. 예전에 그 프로젝트를 키로 연결해 둔 연결이면
    /// 그 연결의 키를 지우고 계정을 가리키게 바꾼다(`reconnect_database_with`).
    #[cfg(target_os = "windows")]
    pub fn add_cloud_sources(
        &self,
        request: &crate::CloudConnectionRequest,
        account_id: &str,
        tables: Vec<DirectDatabaseTable>,
        selected: Option<&[crate::DatabaseTableName]>,
    ) -> Result<WorkspaceState, String> {
        self.register_cloud_with(request, Some(account_id), "", tables, selected, &DATABASE_VAULT)
    }

    /// `account_id`가 없으면 연결 자신의 비밀(`secret`)로 저장한다(계정 전에 저장된 연결과 같은 꼴. 테스트가 예전 연결을 만든다).
    #[cfg(target_os = "windows")]
    fn register_cloud_with(
        &self,
        request: &crate::CloudConnectionRequest,
        account_id: Option<&str>,
        secret: &str,
        tables: Vec<DirectDatabaseTable>,
        selected: Option<&[crate::DatabaseTableName]>,
        vault: &dyn DatabaseVault,
    ) -> Result<WorkspaceState, String> {
        let safe_config = crate::bigquery_safe_config(request)?;
        let locator = serde_json::to_string(&safe_config)
            .map_err(|_| "Unable to save the Google Cloud connection settings.".to_string())?;
        let registration = DatabaseRegistration {
            provider: crate::DirectDatabaseProvider::Bigquery,
            identity: bigquery_identity(&request.project_id),
            connection_name: format!("BigQuery {}", request.project_id),
            locator,
            secret,
            cloud_account: account_id.map(|account_id| (account_id, request.sign_in.credential_kind)),
        };
        self.register_database_with(registration, tables, selected, vault)
    }

    /// NoSQL 프로젝트에 MongoDB 컬렉션을 더한다(`tables`는 설명한 컬렉션, `NosqlDiscovery::into_tables`). 연결 설정은 비밀 없이
    /// 저장하고 비밀번호는 Windows 자격 증명 관리자에 둔다(인증 없는 연결은 비밀이 없다). 다시 연결·이미 있는 컬렉션은 RDB와 같다.
    #[cfg(target_os = "windows")]
    pub fn add_mongo_sources(&self, request: &crate::NosqlConnectionRequest, tables: Vec<DirectDatabaseTable>) -> Result<WorkspaceState, String> {
        self.register_mongo_with(request, tables, &DATABASE_VAULT)
    }

    #[cfg(target_os = "windows")]
    fn register_mongo_with(
        &self,
        request: &crate::NosqlConnectionRequest,
        tables: Vec<DirectDatabaseTable>,
        vault: &dyn DatabaseVault,
    ) -> Result<WorkspaceState, String> {
        let safe_config = crate::mongo_safe_config(&request.connection)?;
        let locator = serde_json::to_string(&safe_config).map_err(|_| "Unable to save the MongoDB connection settings.".to_string())?;
        let registration = DatabaseRegistration {
            provider: crate::DirectDatabaseProvider::Mongodb,
            identity: crate::mongo_identity(&safe_config),
            connection_name: format!("MongoDB {}", request.connection.database),
            locator,
            secret: request.password.expose(),
            cloud_account: None,
        };
        self.register_database_with(registration, tables, None, vault)
    }

    /// 직접 연결 등록(`add_direct_database_sources`의 본문). `tables`는 발견한 테이블이고 `selected`가 있으면 그중 고른 것만 더한다.
    /// 프로젝트에 이미 있는 테이블은 다시 더하지 않는다. 다시 연결할 때는 더할 것이 없어도 연결 설정·비밀번호를 갱신한다. 같은 데이터베이스(`direct_database_identity`)의 연결이 이미 있으면
    /// 새 연결 참조·비밀번호를 만들지 않고 그 공통 연결을 갱신한다(`reconnect_database_with`). 없을 때만 새 참조를 저장하고
    /// 비밀번호를 쓴 뒤 테이블을 등록한다. 실패하면 그 분기가 만든 참조와 비밀번호를 지운다. `vault`는 OS 자격 증명 저장소다
    /// (테스트는 대역을 준다).
    #[cfg(target_os = "windows")]
    fn register_direct_database_with(
        &self,
        connection_config: &crate::DirectDatabaseConnectionConfig,
        password: &str,
        tables: Vec<DirectDatabaseTable>,
        selected: Option<&[crate::DatabaseTableName]>,
        vault: &dyn DatabaseVault,
    ) -> Result<WorkspaceState, String> {
        validate_direct_database_config(connection_config)?;
        let locator = serde_json::to_string(&direct_database_safe_config(connection_config))
            .map_err(|_| "Unable to save the database connection settings.".to_string())?;
        let registration = DatabaseRegistration {
            provider: connection_config.provider,
            identity: direct_database_identity(connection_config),
            connection_name: connection_config.provider.as_database_value().to_string(),
            locator,
            secret: password,
            cloud_account: None,
        };
        self.register_database_with(registration, tables, selected, vault)
    }

    /// 직접 연결 등록의 공통 본문(RDB host 연결과 Cloud 연결). RDB는 RDB 프로젝트, BigQuery는 Cloud 프로젝트에만 더한다.
    #[cfg(target_os = "windows")]
    fn register_database_with(
        &self,
        registration: DatabaseRegistration<'_>,
        mut tables: Vec<DirectDatabaseTable>,
        selected: Option<&[crate::DatabaseTableName]>,
        vault: &dyn DatabaseVault,
    ) -> Result<WorkspaceState, String> {
        let DatabaseRegistration { provider, identity, connection_name, locator, secret: password, cloud_account } = registration;
        if cloud_account.is_some() && !password.is_empty() {
            return Err("A connection that uses a saved cloud account does not keep its own credential.".to_string());
        }
        if tables.is_empty() {
            return Err(
                "The database account can connect, but no readable tables were discovered."
                    .to_string(),
            );
        }
        if tables.iter().any(|table| {
            table.table.is_empty()
                || table.table.len() > 255
                || table.schema.len() > 255
                || table.catalog.len() > 255
                || table.fields.is_empty()
                || table.fields.iter().any(|field| {
                    field.name.is_empty()
                        || field.name.len() > 255
                        || field.name.chars().any(char::is_control)
                        || field.data_type.is_empty()
                        || field.data_type.len() > 128
                        || field.data_type.chars().any(char::is_control)
                })
        }) {
            return Err("The database returned invalid table or column metadata.".to_string());
        }
        let workspace_id = {
            let connection = self.lock()?;
            let (workspace_id, access_model) = Self::selected_workspace_access_model(&connection)?;
            let permitted = match provider {
                crate::DirectDatabaseProvider::Bigquery => access_model.permits_cloud(),
                crate::DirectDatabaseProvider::Mongodb => access_model.permits_nosql(),
                _ => access_model.permits_databases(),
            };
            if !permitted {
                return Err(Self::access_model_rejection(access_model));
            }
            Self::ensure_one_database(&connection, &workspace_id, &identity)?;
            workspace_id
        };
        let existing = {
            let connection = self.lock()?;
            Self::database_connection_ids(&connection, &workspace_id, &identity)?
        };
        if let Some(selected) = selected {
            tables.retain(|table| selected.iter().any(|name| name.names(&table.catalog, &table.schema, &table.table)));
        }
        if !existing.is_empty() {
            let connection = self.lock()?;
            let added: Vec<RelationalMetadata> = Self::data_sources_for(&connection, &workspace_id)?
                .into_iter()
                .filter(|source| matches!(&source.source_reference, SourceReference::DatabaseConnection { connection_reference_id, .. } if existing.contains(connection_reference_id)))
                .filter_map(|source| source.relational_metadata)
                .collect();
            tables.retain(|table| !added.iter().any(|known| known.catalog == table.catalog && known.schema == table.schema && known.table == table.table));
        } else if tables.is_empty() {
            return Err("Choose at least one table to add.".to_string());
        }
        let provider_reference = format!("DIRECT_{}", provider.as_database_value());
        if let Some((shared, others)) = existing.split_first() {
            // 같은 데이터베이스를 다시 연결했다: 새 연결을 만들지 않고 프로젝트의 공통 연결에 새 설정·비밀번호를 반영한다.
            let sources = direct_sources(provider, &connection_name, tables, &workspace_id, shared);
            self.reconnect_database_with(&workspace_id, shared, others, &locator, password, cloud_account, sources, vault)?;
            return self.snapshot();
        }
        if let Some((account_id, kind)) = cloud_account {
            // 저장된 계정으로 처음 연결: 연결 자신의 비밀이 없으므로 계정 확인·연결 참조·테이블을 transaction 하나로 저장한다
            // (계정 삭제가 그 사이에 끼어 없는 계정을 가리키거나, 아직 테이블이 없는 연결 참조가 정리되지 않게).
            let connection_id = Uuid::new_v4().to_string();
            let sources = direct_sources(provider, &connection_name, tables, &workspace_id, &connection_id);
            let mut connection = self.lock()?;
            let transaction = connection
                .transaction()
                .map_err(|_| "Unable to register the database connection.".to_string())?;
            Self::require_cloud_account(&transaction, account_id, kind)?;
            Self::save_queryable_connection(&transaction, &connection_id, &provider_reference, &locator)?;
            transaction
                .execute("UPDATE queryable_connections SET cloud_account_id = ?1 WHERE id = ?2", params![account_id, connection_id])
                .map_err(|_| "Unable to save the database connection reference.".to_string())?;
            for mut source in sources {
                Self::apply_global_metadata_on_source_add(&transaction, &mut source)?;
                Self::save_data_source(&transaction, &source)?;
            }
            transaction
                .commit()
                .map_err(|_| "Unable to register the database connection.".to_string())?;
            drop(connection);
            return self.snapshot();
        }
        // 처음 연결하는 데이터베이스: 이 분기에서만 새 연결 참조와 비밀번호를 만든다.
        let connection_id = Uuid::new_v4().to_string();
        {
            // OS credential을 쓰기 전에 정리 참조를 저장해서, 충돌이나 등록 실패가
            // 추적되지 않는 비밀을 남기지 못하게 한다.
            let connection = self.lock()?;
            Self::save_queryable_connection(
                &connection,
                &connection_id,
                &provider_reference,
                &locator,
            )?;
        }
        let forget = |connection_id: &str| {
            if let Ok(connection) = self.lock() {
                let _ = Self::cleanup_orphaned_queryable_connections_with(&connection, &[connection_id.to_string()], |id| vault.delete(id));
            }
        };
        if !password.is_empty() {
            if let Err(error) = vault.write(&connection_id, password) {
                forget(&connection_id);
                return Err(error);
            }
        }
        let sources = direct_sources(provider, &connection_name, tables, &workspace_id, &connection_id);
        let registration = (|| -> Result<(), String> {
            let mut connection = self.lock()?;
            let transaction = connection
                .transaction()
                .map_err(|_| "Unable to register the database connection.".to_string())?;
            for mut source in sources {
                Self::apply_global_metadata_on_source_add(&transaction, &mut source)?;
                Self::save_data_source(&transaction, &source)?;
            }
            transaction
                .commit()
                .map_err(|_| "Unable to register the database connection.".to_string())
        })();
        if let Err(error) = registration {
            // Windows Credential Manager가 삭제를 거부하면, 참조되지 않은
            // 연결 행은 시작 시 정리가 다시 시도하도록 남는다.
            forget(&connection_id);
            return Err(error);
        }
        self.snapshot()
    }

    /// 프로젝트에서 같은 데이터베이스(`direct_database_identity`)를 가리키는 직접 연결 참조들(`data_sources_for` 순서). 다시 연결할
    /// 때 첫째가 공통 연결이 된다. 나머지의 테이블도 그 연결로 옮기므로 어느 것이 첫째인지는 결과를 바꾸지 않는다.
    fn database_connection_ids(connection: &Connection, workspace_id: &str, identity: &str) -> Result<Vec<String>, String> {
        let mut found: Vec<String> = Vec::new();
        for source in Self::data_sources_for(connection, workspace_id)? {
            let SourceReference::DatabaseConnection { connection_reference_id, .. } = &source.source_reference else {
                continue;
            };
            if found.contains(connection_reference_id) {
                continue;
            }
            let stored: Option<(String, String)> = connection
                .query_row(
                    "SELECT provider, locator FROM queryable_connections WHERE id = ?1",
                    params![connection_reference_id],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )
                .optional()
                .map_err(|_| "Unable to resolve the database connection reference.".to_string())?;
            if let Some((provider, locator)) = stored {
                if provider.starts_with("DIRECT_") && stored_database_identity(&provider, &locator) == identity {
                    found.push(connection_reference_id.clone());
                }
            }
        }
        Ok(found)
    }

    /// 같은 데이터베이스를 다시 연결할 때: 프로젝트의 공통 연결 `shared`에 새 설정(`locator`)·클라우드 계정과 비밀번호를 반영하고, 같은
    /// 데이터베이스를 가리키던 다른 연결(`others`, 예전에 따로 만든 것)의 테이블도 `shared`를 참조하게 한 뒤, 새 테이블을
    /// 더하고 남은 연결 참조와 비밀번호를 지운다. 그래서 그 데이터베이스의 모든 테이블이 같은 계정·TLS 설정으로 실행된다
    /// (실행이 소스 순서로 설정을 고르지 않는다). 저장이 실패하면 비밀번호를 원래대로 되돌린다. `vault`는 OS 자격 증명 저장소다
    /// (테스트는 대역을 준다).
    /// 이전 비밀번호를 읽지 못하면(항목 없음과 구분) 아무것도 바꾸지 않는다: 되돌릴 값을 모르는 채 바꾸지 않는다. 새 비밀이 없으면
    /// (저장된 클라우드 계정·이 PC의 gcloud 로그인) 이전 비밀은 저장 transaction의 commit 직전에 지운다: 지우지 못하면 저장을
    /// 되돌려 다시 연결이 실패하고(남은 비밀이 성공 뒤에 남지 않음, 다시 시도하면 다시 지운다), commit이 실패하면 지운 비밀을
    /// 되돌린다. 되돌리기마저 실패하면 그렇다고 알린다.
    fn reconnect_database_with(
        &self,
        workspace_id: &str,
        shared: &str,
        others: &[String],
        locator: &str,
        password: &str,
        cloud_account: Option<(&str, crate::CloudCredentialKind)>,
        new_sources: Vec<DataSource>,
        vault: &dyn DatabaseVault,
    ) -> Result<(), String> {
        let previous = vault.read(shared)?;
        if !password.is_empty() {
            vault.write(shared, password)?;
        }
        let cloud_account_id = cloud_account.map(|(account_id, _)| account_id);
        let previous_deleted = std::cell::Cell::new(false);
        let registration = (|| -> Result<(), String> {
            let mut connection = self.lock()?;
            let transaction = connection
                .transaction()
                .map_err(|_| "Unable to register the database connection.".to_string())?;
            if let Some((account_id, kind)) = cloud_account {
                Self::require_cloud_account(&transaction, account_id, kind)?;
            }
            transaction
                .execute(
                    "UPDATE queryable_connections SET locator = ?1, cloud_account_id = ?3 WHERE id = ?2",
                    params![locator, shared, cloud_account_id],
                )
                .map_err(|_| "Unable to save the database connection settings.".to_string())?;
            for mut source in Self::data_sources_for(&transaction, workspace_id)? {
                let SourceReference::DatabaseConnection { connection_reference_id, .. } = &mut source.source_reference else {
                    continue;
                };
                if !others.contains(connection_reference_id) {
                    continue;
                }
                *connection_reference_id = shared.to_string();
                let reference = serde_json::to_string(&source.source_reference)
                    .map_err(|_| "Unable to save the Data Source reference.".to_string())?;
                transaction
                    .execute("UPDATE data_sources SET source_reference_json = ?1 WHERE id = ?2", params![reference, source.id])
                    .map_err(|_| "Unable to save the Data Source reference.".to_string())?;
            }
            for mut source in new_sources {
                Self::apply_global_metadata_on_source_add(&transaction, &mut source)?;
                Self::save_data_source(&transaction, &source)?;
            }
            if password.is_empty() && previous.is_some() {
                // 지우지 못하면 여기서 끝나 transaction이 되돌려진다(연결은 예전 비밀로 그대로다).
                vault.delete(shared)?;
                previous_deleted.set(true);
            }
            transaction
                .commit()
                .map_err(|_| "Unable to register the database connection.".to_string())
        })();
        if let Err(error) = registration {
            // 설정과 테이블은 그대로다: 비밀을 바꾸거나 지웠으면 되돌린다(이전 비밀번호가 없었으면 새것을 지운다).
            if !password.is_empty() || previous_deleted.get() {
                let restored = match &previous {
                    Some(old) => vault.write(shared, old),
                    None => vault.delete(shared),
                };
                if restored.is_err() {
                    return Err("Unable to register the database connection, and the previous database credential could not be restored. Connect this database again.".to_string());
                }
            }
            return Err(error);
        }
        let connection = self.lock()?;
        Self::cleanup_orphaned_queryable_connections_with(&connection, others, |id| vault.delete(id))
    }

    pub fn add_local_data_source_with_update_mode(
        &self,
        path: String,
        update_mode: DataSourceUpdateMode,
    ) -> Result<WorkspaceState, String> {
        self.add_local_data_source_with_options(path, update_mode, TextEncoding::Auto)
    }

    pub fn add_local_data_source_with_options(
        &self,
        path: String,
        update_mode: DataSourceUpdateMode,
        requested_encoding: TextEncoding,
    ) -> Result<WorkspaceState, String> {
        let path = path.trim();
        if path.is_empty() || path.contains("://") {
            return Err("Enter a valid local file path.".to_string());
        }
        if is_sqlite_database_file(Path::new(path)) {
            return self.add_sqlite_data_source(path.to_string());
        }
        let workspace_id = {
            let connection = self.lock()?;
            let (workspace_id, access_model) = Self::selected_workspace_access_model(&connection)?;
            if !access_model.permits_local_files() {
                return Err(Self::access_model_rejection(access_model));
            }
            workspace_id
        };
        self.add_local_data_source_for_workspace(
            path,
            update_mode,
            requested_encoding,
            workspace_id,
        )
    }

    fn add_local_data_source_for_workspace(
        &self,
        path: &str,
        update_mode: DataSourceUpdateMode,
        requested_encoding: TextEncoding,
        workspace_id: String,
    ) -> Result<WorkspaceState, String> {
        let detected = detect_local_file_with_text_encoding(Path::new(path), requested_encoding)?;
        {
            let connection = self.lock()?;
            let source_id = Uuid::new_v4().to_string();
            let mut source = detected.into_data_source(source_id, workspace_id);
            if update_mode == DataSourceUpdateMode::EventStream && source.modality != "EVENT_LOG" {
                return Err(
                    "Event stream mode needs a timestamp plus an event field such as message, level, service, endpoint, status, or trace ID. Add this source with Auto or Static mode first if you need to configure its fields."
                        .to_string(),
                );
            }
            source.update_mode = update_mode;
            Self::ensure_one_database(&connection, &source.workspace_id, FILES_TARGET)?;
            Self::apply_global_metadata_on_source_add(&connection, &mut source)?;
            Self::save_data_source(&connection, &source)?;
        }
        self.snapshot()
    }

    /// 로컬 SQLite 파일의 보이는 모든 테이블을 읽기 전용
    /// 질의 가능 소스로 등록한다. 데이터베이스 파일 자체는 로컬 소스 참조를
    /// 빼고는 애플리케이션 상태 밖에 남는다.
    pub fn add_sqlite_data_source(&self, path: String) -> Result<WorkspaceState, String> {
        let path = path.trim();
        if path.is_empty() || path.contains("://") {
            return Err("Enter a valid local SQLite database path.".to_string());
        }
        let workspace_id = {
            let connection = self.lock()?;
            let (workspace_id, access_model) = Self::selected_workspace_access_model(&connection)?;
            if !access_model.permits_local_files() {
                return Err(Self::access_model_rejection(access_model));
            }
            workspace_id
        };
        self.add_sqlite_data_source_for_workspace(path, workspace_id)
    }

    fn add_sqlite_data_source_for_workspace(
        &self,
        path: &str,
        workspace_id: String,
    ) -> Result<WorkspaceState, String> {
        let adapter = SqliteQueryableAdapter::open_read_only(Path::new(path))?;
        let tables = adapter.discover_tables()?;
        let connection_id = Uuid::new_v4().to_string();
        {
            let connection = self.lock()?;
            Self::ensure_one_database(&connection, &workspace_id, &sqlite_identity(path))?;
            Self::save_queryable_connection(&connection, &connection_id, "SQLITE", path)?;
            for table in tables {
                let mut source = Self::sqlite_data_source_from_table(
                    Uuid::new_v4().to_string(),
                    workspace_id.clone(),
                    connection_id.clone(),
                    path,
                    table,
                    adapter.adapter_type(),
                );
                Self::apply_global_metadata_on_source_add(&connection, &mut source)?;
                Self::save_data_source(&connection, &source)?;
            }
        }
        self.snapshot()
    }

    fn sqlite_data_source_from_table(
        source_id: String,
        workspace_id: String,
        connection_id: String,
        database_path: &str,
        table: QueryableTable,
        adapter_type: &str,
    ) -> DataSource {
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
        let database_name = Path::new(database_path)
            .file_name()
            .and_then(|value| value.to_str())
            .unwrap_or("SQLite database");
        let table_display_name = relational_table_display_name(&relational_metadata);
        let relationship_count = relational_metadata.foreign_keys.len();
        let index_count = relational_metadata.indexes.len();
        DataSource {
            id: source_id,
            workspace_id,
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
            update_mode: DataSourceUpdateMode::Auto,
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
            source_reference: SourceReference::DatabaseConnection {
                connection_reference_id: connection_id,
                resource: Some(name.clone()),
                folder_scope_id: None,
                folder_root_name: None,
                folder_relative_path: None,
            },
            adapter_type: if is_event_log {
                "sqlite_event_log".to_string()
            } else {
                adapter_type.to_string()
            },
            detection: DetectionEvidence {
                method: "catalog_discovery".to_string(),
                detail: format!(
                    "Read-only SQLite catalog discovery found table '{}' with {} columns, {} index(es), and {} foreign-key relationship(s).",
                    table_display_name,
                    column_count,
                    index_count,
                    relationship_count,
                ),
            },
            metadata_cache: SourceMetadataCache::default(),
            created_at: String::new(),
        }
    }

    pub fn add_remote_data_source(
        &self,
        uri: String,
        display_name: String,
    ) -> Result<WorkspaceState, String> {
        self.add_remote_data_source_with_update_mode(uri, display_name, DataSourceUpdateMode::Auto)
    }

    pub fn add_remote_data_source_with_update_mode(
        &self,
        uri: String,
        display_name: String,
        update_mode: DataSourceUpdateMode,
    ) -> Result<WorkspaceState, String> {
        let _ = (uri, display_name, update_mode);
        Err("Cloud object storage DataSources are not available in this version.".to_string())
    }

    #[cfg(target_os = "windows")]
    pub fn add_odbc_data_source(&self, dsn: String) -> Result<WorkspaceState, String> {
        self.add_odbc_data_source_as(dsn, None)
    }

    /// ODBC DSN 하나를 연결한다. `provider`는 사용자가 고른 DBMS다: 드라이버가 알려 준 DBMS가 다르면 연결하지 않는다
    /// (`odbc_dbms_mismatch`). 고르지 않은 예전 호출(None)은 드라이버가 알려 준 이름을 그대로 쓴다.
    #[cfg(target_os = "windows")]
    pub fn add_odbc_data_source_as(
        &self,
        dsn: String,
        provider: Option<crate::DirectDatabaseProvider>,
    ) -> Result<WorkspaceState, String> {
        let dsn = dsn.trim().to_string();
        if provider == Some(crate::DirectDatabaseProvider::Bigquery) {
            return Err("BigQuery connects through a Google Cloud sign-in in a Cloud project, not through ODBC.".to_string());
        }
        if provider == Some(crate::DirectDatabaseProvider::Mongodb) {
            return Err("MongoDB connects in a NoSQL project, not through ODBC.".to_string());
        }
        let workspace_id = {
            let connection = self.lock()?;
            let (workspace_id, access_model) = Self::selected_workspace_access_model(&connection)?;
            if !access_model.permits_databases() {
                return Err(Self::access_model_rejection(access_model));
            }
            if Self::workspace_has_odbc_dsn(&connection, &workspace_id, &dsn)? {
                return Err(
                    "This Windows ODBC DSN is already connected in the selected Workspace. Use its database group to open its tables."
                        .to_string(),
                );
            }
            Self::ensure_one_database(&connection, &workspace_id, &format!("ODBC {dsn}"))?;
            workspace_id
        };

        let adapter = OdbcQueryableAdapter::open_read_only(&dsn)?;
        let mut database_management_system = adapter.database_management_system().to_string();
        if let Some(provider) = provider {
            odbc_dbms_mismatch(provider, &database_management_system)?;
            // MySQL 드라이버로 붙은 MariaDB처럼 이름이 고른 DBMS를 말하지 않아도, 확인한 DBMS를 저장한다(dialect가 된다).
            database_management_system = provider_dbms_name(provider).to_string();
        }
        let tables = adapter.discover_tables()?;
        let connection_id = Uuid::new_v4().to_string();
        {
            let connection = self.lock()?;
            Self::save_queryable_connection(&connection, &connection_id, "ODBC", &dsn)?;
            for table in tables {
                let source = Self::odbc_data_source_from_table(
                    Uuid::new_v4().to_string(),
                    workspace_id.clone(),
                    connection_id.clone(),
                    &database_management_system,
                    table,
                    adapter.adapter_type(),
                );
                let mut source = source;
                Self::apply_global_metadata_on_source_add(&connection, &mut source)?;
                Self::save_data_source(&connection, &source)?;
            }
        }
        self.snapshot()
    }

    #[cfg(target_os = "windows")]
    pub(super) fn odbc_data_source_from_table(
        source_id: String,
        workspace_id: String,
        connection_id: String,
        database_management_system: &str,
        table: QueryableTable,
        adapter_type: &str,
    ) -> DataSource {
        let QueryableTable {
            name,
            fields,
            relational_metadata,
        } = table;
        let relationship_count = relational_metadata.foreign_keys.len();
        let index_count = relational_metadata.indexes.len();
        let table_display_name = relational_table_display_name(&relational_metadata);
        let column_count = fields.len();
        DataSource {
            id: source_id,
            workspace_id,
            // DSN은 데스크톱 연결 참조 테이블에만 남는다.
            // 분석 메타데이터, 근거, 이력, 저장된 대시보드 라벨로
            // 흘러가면 안 된다.
            display_name: format!("ODBC · {table_display_name}"),
            source_kind: "DATABASE_CONNECTION".to_string(),
            provider: "ODBC".to_string(),
            format: "ODBC".to_string(),
            modality: "QUERYABLE_RELATIONAL".to_string(),
            freshness: "UNKNOWN".to_string(),
            update_mode: DataSourceUpdateMode::Auto,
            text_import: None,
            schema: SourceSchema {
                document_structure: None,
                structure_kind: "RELATIONAL_TABLE".to_string(),
                fields,
            },
            relational_metadata: Some(relational_metadata),
            semantic_metadata: vec![
                "RELATIONAL".to_string(),
                "READ_ONLY".to_string(),
                "ODBC".to_string(),
                database_management_system.to_string(),
            ],
            column_metadata: Vec::new(),
            schema_profile_id: None,
            global_metadata_profile_id: None,
            global_metadata_binding: None,
            log_parser_profile_id: None,
            capabilities: relational_capabilities(),
            source_reference: SourceReference::DatabaseConnection {
                connection_reference_id: connection_id,
                resource: Some(name),
                folder_scope_id: None,
                folder_root_name: None,
                folder_relative_path: None,
            },
            adapter_type: adapter_type.to_string(),
            detection: DetectionEvidence {
                method: "catalog_discovery".to_string(),
                detail: format!(
                    "Read-only ODBC catalog discovery ({}) found table '{}' with {} columns, {} index(es), and {} foreign-key relationship(s).",
                    database_management_system,
                    table_display_name,
                    column_count,
                    index_count,
                    relationship_count,
                ),
            },
            metadata_cache: SourceMetadataCache::default(),
            created_at: String::new(),
        }
    }

    /// 프로젝트가 분석하는 대상들: 파일(DuckDB가 함께 읽는 로컬 파일 전체가 하나) 또는 데이터베이스마다 하나
    /// (`direct_database_identity`, `sqlite_identity`, `ODBC <DSN>`). 예전에 섞어 둔 프로젝트는 여럿일 수 있다.
    pub(super) fn project_targets(connection: &Connection, workspace_id: &str) -> Result<std::collections::BTreeSet<String>, String> {
        let mut targets = std::collections::BTreeSet::new();
        for source in Self::data_sources_for(connection, workspace_id)? {
            match &source.source_reference {
                SourceReference::LocalFile { .. } => {
                    targets.insert(FILES_TARGET.to_string());
                }
                SourceReference::DatabaseConnection { connection_reference_id, .. } => {
                    let found: Option<(String, String)> = connection
                        .query_row(
                            "SELECT provider, locator FROM queryable_connections WHERE id = ?1",
                            params![connection_reference_id],
                            |row| Ok((row.get(0)?, row.get(1)?)),
                        )
                        .optional()
                        .map_err(|_| "Unable to resolve the database connection reference.".to_string())?;
                    if let Some((provider, locator)) = found {
                        targets.insert(stored_database_identity(&provider, &locator));
                    }
                }
                SourceReference::RemoteObject { .. } => {}
            }
        }
        Ok(targets)
    }

    /// 데이터베이스 프로젝트는 데이터베이스 하나를 분석한다: 다른 데이터베이스(직접 연결·ODBC)를 더하는 것을 거부한다.
    /// 같은 데이터베이스의 테이블을 더하거나 연결 설정(계정·TLS)만 바꾼 것은 같은 대상이다. 이미 섞여 있는 예전 프로젝트는
    /// 그대로 열리고 데이터도 남지만 질문은 받지 않는다(`analysis_request_with_clarification`), 대상도 더 늘리지 않는다. 데이터베이스 프로젝트는 로컬 파일을 받지 않는다
    /// (`WorkspaceAccessModel::permits_local_files`). 파일 프로젝트도 같다: 로컬 파일들(하나의 대상) 또는 SQLite 파일 하나를
    /// 분석하고, 둘을 섞지 않는다(SQLite는 자기 SQL로, 파일은 DuckDB로 실행해 한 질의가 둘을 함께 읽을 수 없다).
    fn ensure_one_database(connection: &Connection, workspace_id: &str, adding: &str) -> Result<(), String> {
        let targets = Self::project_targets(connection, workspace_id)?;
        if targets.is_empty() || (targets.len() == 1 && targets.contains(adding)) {
            return Ok(());
        }
        let existing = targets.iter().filter(|target| target.as_str() != adding).cloned().collect::<Vec<_>>().join(", ");
        Err(format!(
            "This Project already analyzes {existing}. A Project analyzes one database, or local files only; create another Project for {adding}."
        ))
    }

    pub(super) fn save_queryable_connection(
        connection: &Connection,
        connection_id: &str,
        provider: &str,
        locator: &str,
    ) -> Result<(), String> {
        connection
            .execute(
                "INSERT INTO queryable_connections (id, provider, locator) VALUES (?1, ?2, ?3)",
                params![connection_id, provider, locator],
            )
            .map_err(|_| "Unable to save the database connection reference.".to_string())?;
        Ok(())
    }

    pub(super) fn queryable_connection_locator(
        connection: &Connection,
        connection_reference_id: &str,
        provider: &str,
    ) -> Result<String, String> {
        connection
            .query_row(
                "SELECT locator FROM queryable_connections WHERE id = ?1 AND provider = ?2",
                params![connection_reference_id, provider],
                |row| row.get(0),
            )
            .optional()
            .map_err(|_| "Unable to resolve the database connection reference.".to_string())?
            .ok_or_else(|| "The database connection reference is no longer available.".to_string())
    }

    pub(super) fn queryable_connection_reference_id(source: &DataSource) -> Option<&str> {
        match &source.source_reference {
            SourceReference::DatabaseConnection {
                connection_reference_id,
                ..
            } => Some(connection_reference_id),
            _ => None,
        }
    }

    pub(super) fn cleanup_orphaned_queryable_connections(
        connection: &Connection,
        connection_ids: &[String],
    ) -> Result<(), String> {
        Self::cleanup_orphaned_queryable_connections_with(connection, connection_ids, |id| {
            #[cfg(target_os = "windows")]
            {
                crate::credentials::delete_database_password(id)
            }
            #[cfg(not(target_os = "windows"))]
            {
                let _ = id;
                Ok(())
            }
        })
    }

    fn cleanup_orphaned_queryable_connections_with(
        connection: &Connection,
        connection_ids: &[String],
        mut delete_direct_credential: impl FnMut(&str) -> Result<(), String>,
    ) -> Result<(), String> {
        for connection_id in connection_ids {
            let provider: Option<String> = connection
                .query_row(
                    "SELECT provider FROM queryable_connections WHERE id = ?1",
                    [connection_id],
                    |row| row.get(0),
                )
                .optional()
                .map_err(|_| "Unable to inspect the saved database connection provider.".to_string())?;
            let mut statement = connection
                .prepare("SELECT source_reference_json FROM data_sources")
                .map_err(|_| {
                    "Unable to inspect saved database connection references.".to_string()
                })?;
            let references = statement
                .query_map([], |row| row.get::<_, String>(0))
                .map_err(|_| "Unable to inspect saved database connection references.".to_string())?
                .collect::<Result<Vec<_>, _>>()
                .map_err(|_| {
                    "Unable to inspect saved database connection references.".to_string()
                })?;
            let is_referenced = references.into_iter().any(|reference| {
                match serde_json::from_str::<SourceReference>(&reference) {
                    Ok(SourceReference::DatabaseConnection { connection_reference_id, .. }) => connection_reference_id == *connection_id,
                    Ok(_) => false,
                    // 손상된 참조는 어느 연결을 쓰는지 알 수 없다. 쓰는 중일 수 있는 연결과 비밀번호를 지우지 않는다.
                    Err(_) => true,
                }
            });
            if !is_referenced {
                if provider
                    .as_deref()
                    .is_some_and(|provider| provider.starts_with("DIRECT_"))
                {
                    // OS vault가 삭제를 거부하면 연결 행을 지속적인 재시도
                    // 참조로 유지한다. 비밀을 고아로 만들지 않는다.
                    delete_direct_credential(connection_id)?;
                }
                connection
                    .execute(
                        "DELETE FROM queryable_connections WHERE id = ?1",
                        [connection_id],
                    )
                    .map_err(|_| {
                        "Unable to remove an unused database connection reference.".to_string()
                    })?;
            }
        }
        Ok(())
    }

    #[cfg(target_os = "windows")]
    pub(super) fn cleanup_orphaned_direct_database_connections(&self) -> Result<(), String> {
        let connection = self.lock()?;
        let mut statement = connection
            .prepare("SELECT id FROM queryable_connections WHERE provider LIKE 'DIRECT_%'")
            .map_err(|_| "Unable to inspect direct database connection references.".to_string())?;
        let connection_ids = statement
            .query_map([], |row| row.get::<_, String>(0))
            .map_err(|_| "Unable to inspect direct database connection references.".to_string())?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| "Unable to inspect direct database connection references.".to_string())?;
        drop(statement);
        Self::cleanup_orphaned_queryable_connections(&connection, &connection_ids)
    }

    #[cfg(target_os = "windows")]
    fn workspace_has_odbc_dsn(
        connection: &Connection,
        workspace_id: &str,
        dsn: &str,
    ) -> Result<bool, String> {
        for source in Self::data_sources_for(connection, workspace_id)? {
            if source.adapter_type != "odbc_queryable" {
                continue;
            }
            let SourceReference::DatabaseConnection {
                connection_reference_id,
                ..
            } = source.source_reference
            else {
                continue;
            };
            let Ok(locator) =
                Self::queryable_connection_locator(connection, &connection_reference_id, "ODBC")
            else {
                continue;
            };
            if locator.eq_ignore_ascii_case(dsn) {
                return Ok(true);
            }
        }
        Ok(false)
    }

    pub(crate) fn select_data_source(&self, source_id: String) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let exists: bool = connection
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM data_sources WHERE id = ?1 AND workspace_id = ?2)",
                    params![source_id, workspace_id],
                    |row| row.get(0),
                )
                .map_err(|_| "Unable to select the Data Source.".to_string())?;
            if !exists {
                return Err(
                    "The requested Data Source does not exist in this Workspace.".to_string(),
                );
            }
            let selected_key = Self::selected_data_source_setting_key(&workspace_id);
            Self::set_setting(&connection, &selected_key, &source_id)?;
        }
        self.snapshot()
    }

    pub fn metadata_cache_status(&self, source_id: String) -> Result<MetadataCacheStatus, String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let source = Self::data_sources_for(&connection, &workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| {
                "The requested Data Source does not exist in this Workspace.".to_string()
            })?;
        Ok(Self::metadata_cache_status_for(&connection, &source))
    }

    pub(super) fn refresh_source_metadata_for(
        connection: &Connection,
        workspace_id: &str,
        source_id: &str,
    ) -> Result<DataSource, String> {
        let previous = Self::data_sources_for(connection, workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| {
                "The requested Data Source does not exist in this Workspace.".to_string()
            })?;
        let mut refreshed = match &previous.source_reference {
            SourceReference::LocalFile { path, .. } => {
                let requested_encoding = previous
                    .text_import
                    .as_ref()
                    .map(|settings| settings.requested_encoding.clone())
                    .unwrap_or_default();
                let detected = detect_local_file_with_text_encoding(Path::new(path), requested_encoding).map_err(|error| {
                    format!(
                        "The local Data Source changed but is no longer readable as {}. The file may be incomplete, corrupt, or replaced with a different format. Restore a supported file and AIDA will refresh it automatically. Details: {error}",
                        previous.format
                    )
                })?;
                let mut refreshed =
                    detected.into_data_source(previous.id.clone(), previous.workspace_id.clone());
                Self::carry_forward_compatible_metadata(&previous, &mut refreshed);
                refreshed
            }
            SourceReference::DatabaseConnection { .. } if previous.provider == "SQLITE" => {
                Self::rediscover_sqlite_source(connection, &previous)?
            }
            #[cfg(target_os = "windows")]
            SourceReference::DatabaseConnection { .. } if previous.provider == "ODBC" => {
                Self::rediscover_odbc_source(connection, &previous)?
            }
            _ => return Err(
                "Metadata refresh is currently available for local files, SQLite, and Windows ODBC Data Sources. Remote adapters retain their cached profile until they provide a safe refresh capability."
                    .to_string(),
            ),
        };
        Self::apply_global_metadata_on_refresh(connection, &previous, &mut refreshed)?;
        Self::update_data_source_profile(connection, &refreshed)?;
        Ok(refreshed)
    }

    #[cfg(target_os = "windows")]
    fn rediscover_odbc_source(
        connection: &Connection,
        previous: &DataSource,
    ) -> Result<DataSource, String> {
        let SourceReference::DatabaseConnection {
            connection_reference_id,
            resource: Some(resource),
            ..
        } = &previous.source_reference
        else {
            return Err("The ODBC Data Source has an invalid connection reference.".to_string());
        };
        let dsn = Self::queryable_connection_locator(connection, connection_reference_id, "ODBC")?;
        let adapter = OdbcQueryableAdapter::open_read_only(&dsn)?;
        let previous_metadata = previous.relational_metadata.as_ref();
        let table = adapter
            .discover_tables()?
            .into_iter()
            .find(|candidate| {
                previous_metadata.is_some_and(|metadata| {
                    candidate.relational_metadata.catalog == metadata.catalog
                        && candidate.relational_metadata.schema == metadata.schema
                        && candidate.relational_metadata.table == metadata.table
                }) || candidate.name == *resource
            })
            .ok_or_else(|| {
                "The ODBC table is no longer visible in the configured DSN. Refresh the connection after its catalog permissions or schema are restored."
                    .to_string()
            })?;
        let mut refreshed = Self::odbc_data_source_from_table(
            previous.id.clone(),
            previous.workspace_id.clone(),
            connection_reference_id.clone(),
            adapter.database_management_system(),
            table,
            adapter.adapter_type(),
        );
        refreshed.created_at = previous.created_at.clone();
        Self::carry_forward_compatible_metadata(previous, &mut refreshed);
        Ok(refreshed)
    }

    /// 저장된 direct RDB 소스에 새 서버 카탈로그를 적용한다. 더 이상 보이지 않는
    /// 테이블은 오류이며 저장된 메타데이터를 건드리지 않는다.
    #[cfg(target_os = "windows")]
    pub fn apply_direct_database_refresh(
        &self,
        source_id: String,
        tables: Vec<DirectDatabaseTable>,
    ) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let previous = Self::data_sources_for(&connection, &workspace_id)?
                .into_iter()
                .find(|source| source.id == source_id && (source.adapter_type == "direct_queryable" || source.adapter_type == DOCUMENT_ADAPTER))
                .ok_or_else(|| "The requested database Data Source does not exist in this Workspace.".to_string())?;
            let registered = previous
                .relational_metadata
                .as_ref()
                .ok_or_else(|| "The database Data Source has no table metadata.".to_string())?;
            let table = tables
                .into_iter()
                .find(|candidate| {
                    candidate.catalog == registered.catalog
                        && candidate.schema == registered.schema
                        && candidate.table == registered.table
                })
                .ok_or_else(|| {
                    "The database table is no longer visible to this account. Restore its permissions or schema, then refresh again."
                        .to_string()
                })?;
            Self::clear_schema_change(&connection, &source_id)?;
            Self::forget_observed_time_ranges(&connection, &source_id)?;
            let mut refreshed = previous.clone();
            refreshed.detection.detail = format!(
                "Read-only {} catalog refresh found table '{}' with {} columns.",
                previous.provider,
                registered.table,
                table.fields.len(),
            );
            if let Some(relational) = refreshed.relational_metadata.as_mut() {
                // 발견이 키를 읽기 전에 추가한 소스는 다시 추가하지 않고 새로 고칠 때 키를 얻는다.
                relational.primary_key = table.primary_key;
                relational.foreign_keys = table.foreign_keys;
            }
            refreshed.schema.fields = table.fields;
            if previous.adapter_type == DOCUMENT_ADAPTER {
                refreshed.detection.detail = format!(
                    "Read-only MongoDB discovery sampled collection '{}' and found {} field paths.",
                    registered.table,
                    refreshed.schema.fields.len()
                );
                refreshed.schema.document_structure = table.document_structure;
            }
            Self::carry_forward_compatible_metadata(&previous, &mut refreshed);
            Self::apply_global_metadata_on_refresh(&connection, &previous, &mut refreshed)?;
            Self::update_data_source_profile(&connection, &refreshed)?;
        }
        self.snapshot()
    }

    pub fn refresh_source_metadata(&self, source_id: String) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            Self::refresh_source_metadata_for(&connection, &workspace_id, &source_id)?;
            Self::clear_schema_change(&connection, &source_id)?;
            Self::forget_observed_time_ranges(&connection, &source_id)?;
        }
        self.snapshot()
    }

    /// 로컬 구분자 파일 decoder를 바꾸고, profile을 다시 만들며,
    /// 그 소스를 쓴 저장된 실행을 무효로 한다. 그렇지 않으면 다른 decoder로
    /// 만든 결과가 현재 미리 보기와 다른 텍스트 값을 조용히
    /// 설명할 수 있다.
    pub fn update_text_import_settings(
        &self,
        source_id: String,
        requested_encoding: TextEncoding,
    ) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let previous = Self::data_sources_for(&connection, &workspace_id)?
                .into_iter()
                .find(|source| source.id == source_id)
                .ok_or_else(|| {
                    "The requested Data Source does not exist in this Workspace.".to_string()
                })?;
            let SourceReference::LocalFile { path, .. } = &previous.source_reference else {
                return Err(
                    "Text import settings are available only for local CSV or TSV Data Sources."
                        .to_string(),
                );
            };
            if !matches!(previous.format.as_str(), "CSV" | "TSV") {
                return Err(
                    "Text import settings are available only for local CSV or TSV Data Sources."
                        .to_string(),
                );
            }
            let detected =
                detect_local_file_with_text_encoding(Path::new(path), requested_encoding)?;
            let mut refreshed =
                detected.into_data_source(previous.id.clone(), previous.workspace_id.clone());
            if !matches!(refreshed.format.as_str(), "CSV" | "TSV") {
                return Err(
                    "The selected text encoding does not produce a supported CSV or TSV structure."
                        .to_string(),
                );
            }
            Self::carry_forward_compatible_metadata(&previous, &mut refreshed);
            Self::apply_global_metadata_on_refresh(&connection, &previous, &mut refreshed)?;
            Self::update_data_source_profile(&connection, &refreshed)?;
            connection.execute(
                "DELETE FROM analysis_runs
                 WHERE workspace_id = ?1
                   AND EXISTS (SELECT 1 FROM json_each(analysis_runs.selected_source_ids_json) WHERE value = ?2)",
                params![workspace_id, source_id],
            ).map_err(|_| "Unable to invalidate analyses for the updated Data Source.".to_string())?;
        }
        self.snapshot()
    }
    pub fn update_column_metadata(
        &self,
        source_id: String,
        mut column_metadata: ColumnMetadataUpdate,
    ) -> Result<WorkspaceState, String> {
        let field_name = column_metadata.field_name.trim().to_string();
        if field_name.is_empty() || field_name.len() > 256 {
            return Err("Choose a valid Data Source column before saving metadata.".to_string());
        }
        if column_metadata.description.len() > 2_000 {
            return Err("A column description cannot exceed 2,000 characters.".to_string());
        }
        if column_metadata.unit.len() > 64 {
            return Err("A column unit cannot exceed 64 characters.".to_string());
        }
        if column_metadata.value_meanings.len() > 100 {
            return Err("A column can have at most 100 value meanings.".to_string());
        }
        if column_metadata.rule.chars().count() > 2_000 {
            return Err("A column rule cannot exceed 2,000 characters.".to_string());
        }
        if !STORED_AS_CHOICES.contains(&column_metadata.stored_as.as_str()) {
            return Err("Choose how to read this column from the list.".to_string());
        }
        column_metadata.time_zone = column_metadata.time_zone.trim().to_uppercase();
        if !crate::data_source::valid_time_zone(&column_metadata.time_zone) {
            return Err("Choose the time zone as UTC, local time or an offset such as +09:00.".to_string());
        }
        column_metadata.rule = column_metadata.rule.trim().to_string();
        column_metadata.field_name = field_name.clone();
        column_metadata.unit = column_metadata.unit.trim().to_string();
        column_metadata.description = column_metadata.description.trim().to_string();
        for value_meaning in &mut column_metadata.value_meanings {
            value_meaning.value = value_meaning.value.trim().to_string();
            value_meaning.meaning = value_meaning.meaning.trim().to_string();
            if value_meaning.value.is_empty() || value_meaning.meaning.is_empty() {
                return Err("Each value meaning needs both a value and an explanation.".to_string());
            }
            if value_meaning.value.len() > 256 || value_meaning.meaning.len() > 2_000 {
                return Err("A value meaning is too long to save.".to_string());
            }
        }

        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let source = Self::data_sources_for(&connection, &workspace_id)?
                .into_iter()
                .find(|source| source.id == source_id)
                .ok_or_else(|| {
                    "The requested Data Source does not exist in this Workspace.".to_string()
                })?;
            if !source
                .schema
                .fields
                .iter()
                .any(|field| field.name == field_name)
            {
                return Err("The selected column does not exist in this Data Source.".to_string());
            }
            Self::detach_linked_global_metadata_before_edit(&connection, &source)?;
            let structure_fingerprint = Self::schema_fingerprint(&source);
            let mut metadata = source.column_metadata;
            // 출처는 내용(의미 타입·단위·설명·값 의미·규칙)을 사용자가 바꿨거나 초안을 확인했을 때만 "사용자"가 된다(계획 W7 C3).
            // 시간대·저장 형식만 고친 저장은 AI 초안의 설명을 사용자가 쓴 것으로 바꾸지 않는다.
            let origin = match metadata.iter().find(|entry| entry.field_name == field_name) {
                // 사용자가 초안을 확인했으면(accept_draft) 내용이 같아도 사용자 것이다.
                Some(_) if column_metadata.accept_draft => SemanticMetadataOrigin::User,
                Some(previous)
                    if previous.semantic_type == column_metadata.semantic_type
                        && previous.unit == column_metadata.unit
                        && previous.description == column_metadata.description
                        && previous.value_meanings == column_metadata.value_meanings
                        && previous.rule == column_metadata.rule =>
                {
                    previous.origin.clone()
                }
                _ => SemanticMetadataOrigin::User,
            };
            // 참조는 따로 저장한다(set_column_reference). 내용을 고쳐 저장해도 그대로 남는다.
            let reference = metadata.iter().find(|entry| entry.field_name == field_name).and_then(|entry| entry.reference.clone());
            metadata.retain(|entry| entry.field_name != field_name);
            if column_metadata.semantic_type.is_some()
                || !column_metadata.unit.is_empty()
                || !column_metadata.description.is_empty()
                || !column_metadata.value_meanings.is_empty()
                || !column_metadata.rule.is_empty()
                || !column_metadata.stored_as.is_empty()
                || !column_metadata.time_zone.is_empty()
                || reference.is_some()
            {
                metadata.push(ColumnMetadata {
                    field_name: column_metadata.field_name,
                    semantic_type: column_metadata.semantic_type,
                    unit: column_metadata.unit,
                    description: column_metadata.description,
                    value_meanings: column_metadata.value_meanings,
                    binding_role: None,
                    origin,
                    structure_fingerprint,
                    is_stale: false,
                    rule: column_metadata.rule,
                    stored_as: column_metadata.stored_as,
                    time_zone: column_metadata.time_zone,
                    reference,
                });
            }
            let metadata_json = serde_json::to_string(&metadata)
                .map_err(|_| "Unable to save Data Source column metadata.".to_string())?;
            connection
                .execute(
                    "UPDATE data_sources SET column_metadata_json = ?1 WHERE id = ?2 AND workspace_id = ?3",
                    params![metadata_json, source_id, workspace_id],
                )
                .map_err(|_| "Unable to save Data Source column metadata.".to_string())?;
        }
        self.snapshot()
    }

    /// 문서 컬렉션 필드 하나가 가리키는 다른 컬렉션의 필드를 저장하거나(`Some`) 지운다(`None`). 그 필드의 다른 메타데이터는 그대로다.
    /// 분석은 이 참조를 모델에게 주고, 이 참조로 이은 `$lookup`을 계산 근거에 남긴다(mongo_planning).
    pub fn set_column_reference(
        &self,
        source_id: String,
        field_name: String,
        reference: Option<crate::data_source::ColumnReference>,
    ) -> Result<WorkspaceState, String> {
        let field_name = field_name.trim().to_string();
        let reference = reference.map(|reference| crate::data_source::ColumnReference {
            source_id: reference.source_id.trim().to_string(),
            field: reference.field.trim().to_string(),
        });
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let source = Self::data_sources_for(&connection, &workspace_id)?
                .into_iter()
                .find(|source| source.id == source_id)
                .ok_or_else(|| "The requested Data Source does not exist in this Workspace.".to_string())?;
            if !source.schema.fields.iter().any(|field| field.name == field_name) {
                return Err("The selected column does not exist in this Data Source.".to_string());
            }
            if let Some(reference) = &reference {
                Self::check_column_reference(&connection, &workspace_id, &source, &field_name, reference)?;
            }
            Self::detach_linked_global_metadata_before_edit(&connection, &source)?;
            let structure_fingerprint = Self::schema_fingerprint(&source);
            let mut metadata = source.column_metadata;
            match metadata.iter_mut().find(|entry| entry.field_name == field_name) {
                Some(entry) => entry.reference = reference,
                None if reference.is_some() => metadata.push(ColumnMetadata {
                    field_name: field_name.clone(),
                    semantic_type: None,
                    unit: String::new(),
                    description: String::new(),
                    value_meanings: Vec::new(),
                    binding_role: None,
                    origin: SemanticMetadataOrigin::User,
                    structure_fingerprint,
                    is_stale: false,
                    rule: String::new(),
                    stored_as: String::new(),
                    time_zone: String::new(),
                    reference,
                }),
                None => {}
            }
            // 참조만 있던 항목에서 참조를 지우면 빈 항목이 남지 않게 한다.
            metadata.retain(|entry| {
                entry.field_name != field_name
                    || entry.semantic_type.is_some()
                    || !entry.unit.is_empty()
                    || !entry.description.is_empty()
                    || !entry.value_meanings.is_empty()
                    || entry.binding_role.is_some()
                    || !entry.rule.is_empty()
                    || !entry.stored_as.is_empty()
                    || !entry.time_zone.is_empty()
                    || entry.reference.is_some()
            });
            let metadata_json = serde_json::to_string(&metadata)
                .map_err(|_| "Unable to save Data Source column metadata.".to_string())?;
            connection
                .execute(
                    "UPDATE data_sources SET column_metadata_json = ?1 WHERE id = ?2 AND workspace_id = ?3",
                    params![metadata_json, source_id, workspace_id],
                )
                .map_err(|_| "Unable to save Data Source column metadata.".to_string())?;
        }
        self.snapshot()
    }

    /// 사용자가 지정한 참조가 같은 프로젝트의 다른 문서 컬렉션(MongoDB)의 실제 필드를 가리키는지. 자기 자신은 가리킬 수 없다.
    fn check_column_reference(
        connection: &Connection,
        workspace_id: &str,
        source: &DataSource,
        field_name: &str,
        reference: &crate::data_source::ColumnReference,
    ) -> Result<(), String> {
        const DOCUMENT_COLLECTION: &str = "DOCUMENT_COLLECTION";
        if source.modality != DOCUMENT_COLLECTION {
            return Err("Only a field of a document collection can point to another collection.".to_string());
        }
        let target = Self::data_sources_for(connection, workspace_id)?
            .into_iter()
            .find(|candidate| candidate.id == reference.source_id && candidate.modality == DOCUMENT_COLLECTION)
            .ok_or_else(|| "Choose a collection of this project for the field to point to.".to_string())?;
        if !target.schema.fields.iter().any(|field| field.name == reference.field) {
            return Err("Choose a field of that collection for the field to point to.".to_string());
        }
        if target.id == source.id && reference.field == field_name {
            return Err("A field cannot point to itself.".to_string());
        }
        Ok(())
    }

    pub fn save_schema_profile(
        &self,
        source_id: String,
        name: String,
    ) -> Result<WorkspaceState, String> {
        let name = name.trim().to_string();
        if name.is_empty() || name.len() > 120 {
            return Err("Enter a Schema Profile name of up to 120 characters.".to_string());
        }
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let source = Self::data_sources_for(&connection, &workspace_id)?
                .into_iter()
                .find(|source| source.id == source_id)
                .ok_or_else(|| {
                    "The selected Data Source does not exist in this Workspace.".to_string()
                })?;
            let profile_id = Uuid::new_v4().to_string();
            let fingerprint = Self::schema_fingerprint(&source);
            let schema_json = serde_json::to_string(&source.schema)
                .map_err(|_| "Unable to save Schema Profile structure.".to_string())?;
            let profile_metadata = source
                .column_metadata
                .iter()
                .filter(|metadata| !metadata.is_stale)
                .cloned()
                .collect::<Vec<_>>();
            let metadata_json = serde_json::to_string(&profile_metadata)
                .map_err(|_| "Unable to save Schema Profile metadata.".to_string())?;
            connection.execute(
                "INSERT INTO schema_profiles (id, workspace_id, name, format, structure_fingerprint, schema_json, column_metadata_json)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                params![profile_id, workspace_id, name, source.format, fingerprint, schema_json, metadata_json],
            ).map_err(|_| "A Schema Profile with this name already exists in the Workspace.".to_string())?;
            connection.execute(
                "UPDATE data_sources SET schema_profile_id = ?1 WHERE id = ?2 AND workspace_id = ?3",
                params![profile_id, source_id, workspace_id],
            ).map_err(|_| "Unable to attach the Schema Profile to this Data Source.".to_string())?;
        }
        self.snapshot()
    }

    pub fn apply_schema_profile(
        &self,
        source_id: String,
        schema_profile_id: String,
    ) -> Result<WorkspaceState, String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let source = Self::data_sources_for(&connection, &workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| {
                "The selected Data Source does not exist in this Workspace.".to_string()
            })?;
        let (format, schema_json, profile_metadata_json): (String, String, String) = connection.query_row(
            "SELECT format, schema_json, column_metadata_json FROM schema_profiles WHERE id = ?1 AND workspace_id = ?2",
            params![schema_profile_id, workspace_id], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        ).optional().map_err(|_| "Unable to load the Schema Profile.".to_string())?
            .ok_or_else(|| "The selected Schema Profile does not exist in this Workspace.".to_string())?;
        let profile_schema: SourceSchema = serde_json::from_str(&schema_json)
            .map_err(|_| "Unable to load Schema Profile structure.".to_string())?;
        if !super::schema_profile_matches_source(&format, &profile_schema, &source) {
            return Err("This Schema Profile requires the identical physical format and exact field names and data types. Field order may differ, but renamed, added, missing, or changed-type fields cannot use this profile.".to_string());
        }
        let structure_fingerprint = Self::schema_fingerprint(&source);
        let metadata_json = serde_json::to_string(
            &serde_json::from_str::<Vec<ColumnMetadata>>(&profile_metadata_json)
                .map_err(|_| "Unable to load Schema Profile column metadata.".to_string())?
                .into_iter()
                .map(|mut metadata| {
                    // 프로필에 저장된 출처를 그대로 둔다: AI 초안이던 설명은 다른 소스에 적용해도 AI 초안이다(계획 W7 C3).
                    metadata.structure_fingerprint = structure_fingerprint.clone();
                    metadata.is_stale = false;
                    metadata
                })
                .collect::<Vec<_>>(),
        )
        .map_err(|_| "Unable to apply Schema Profile metadata.".to_string())?;
        connection.execute(
            "UPDATE data_sources SET column_metadata_json = ?1, schema_profile_id = ?2 WHERE id = ?3 AND workspace_id = ?4",
            params![metadata_json, schema_profile_id, source_id, workspace_id],
        ).map_err(|_| "Unable to apply the Schema Profile.".to_string())?;
        drop(connection);
        self.snapshot()
    }

    pub fn schema_profile_compatibility(
        &self,
        source_id: String,
        schema_profile_id: String,
    ) -> Result<SchemaProfileCompatibility, String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let source = Self::data_sources_for(&connection, &workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| {
                "The selected Data Source does not exist in this Workspace.".to_string()
            })?;
        let (format, schema_json): (String, String) = connection.query_row(
            "SELECT format, schema_json FROM schema_profiles WHERE id = ?1 AND workspace_id = ?2",
            params![schema_profile_id, workspace_id], |row| Ok((row.get(0)?, row.get(1)?)),
        ).optional().map_err(|_| "Unable to load the Schema Profile.".to_string())?
            .ok_or_else(|| "The selected Schema Profile does not exist in this Workspace.".to_string())?;
        let profile_schema: SourceSchema = serde_json::from_str(&schema_json)
            .map_err(|_| "Unable to load Schema Profile structure.".to_string())?;
        let compatible = super::schema_profile_matches_source(&format, &profile_schema, &source);
        Ok(SchemaProfileCompatibility {
            source_id: source.id.clone(),
            schema_profile_id,
            exact_match: compatible,
            compatible,
            // Schema Profile은 휴리스틱 제안이나 수동 필드 대응을
            // 지원하지 않는다. 호환되는 소스는 항상 정확한 필드 이름으로
            // 메타데이터를 적용한다.
            bindings: Vec::new(),
            unmatched_source_fields: (!compatible)
                .then(|| {
                    source
                        .schema
                        .fields
                        .iter()
                        .map(|field| field.name.clone())
                        .collect()
                })
                .unwrap_or_default(),
        })
    }

    pub fn apply_schema_profile_bindings(
        &self,
        _source_id: String,
        _schema_profile_id: String,
        _bindings: Vec<SchemaProfileFieldBinding>,
    ) -> Result<WorkspaceState, String> {
        Err("Manual Schema Profile field mappings are not supported. Apply a profile only when its physical format and exact field names and data types match the Data Source.".to_string())
    }

    pub fn save_log_parser_profile(
        &self,
        source_id: String,
        name: String,
        field_bindings: Vec<crate::data_source::EventFieldBinding>,
    ) -> Result<WorkspaceState, String> {
        let name = name.trim().to_string();
        if name.is_empty() || name.len() > 120 {
            return Err("Enter a Log Parser Profile name of up to 120 characters.".to_string());
        }
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let source = Self::data_sources_for(&connection, &workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| {
                "The selected Data Source does not exist in this Workspace.".to_string()
            })?;
        if source.modality != "EVENT_LOG" {
            return Err(
                "Log Parser Profiles can only be saved from Event Log Data Sources.".to_string(),
            );
        }
        let field_bindings = crate::data_source::validate_event_field_bindings(
            &source.schema.fields,
            &field_bindings,
        )?;
        let profile_id = Uuid::new_v4().to_string();
        let bindings_json = serde_json::to_string(&field_bindings)
            .map_err(|_| "Unable to save Log Parser Profile field bindings.".to_string())?;
        connection.execute(
            "INSERT INTO log_parser_profiles (id, workspace_id, name, format, field_bindings_json)
             VALUES (?1, ?2, ?3, ?4, ?5)",
            params![profile_id, workspace_id, name, source.format, bindings_json],
        ).map_err(|_| "A Log Parser Profile with this name already exists in the Workspace.".to_string())?;
        let metadata =
            semantic_metadata_with_event_bindings(&source.semantic_metadata, &field_bindings);
        let column_metadata = Self::with_event_binding_overlays(&source, &field_bindings);
        connection.execute(
            "UPDATE data_sources SET semantic_metadata_json = ?1, column_metadata_json = ?2, log_parser_profile_id = ?3 WHERE id = ?4 AND workspace_id = ?5",
            params![serde_json::to_string(&metadata).map_err(|_| "Unable to update Event Log metadata.".to_string())?, serde_json::to_string(&column_metadata).map_err(|_| "Unable to update Event Log semantic metadata.".to_string())?, profile_id, source_id, workspace_id],
        ).map_err(|_| "Unable to attach the Log Parser Profile to this Event Log.".to_string())?;
        drop(connection);
        self.snapshot()
    }

    pub fn apply_log_parser_profile(
        &self,
        source_id: String,
        log_parser_profile_id: String,
        field_bindings: Vec<crate::data_source::EventFieldBinding>,
    ) -> Result<WorkspaceState, String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let source = Self::data_sources_for(&connection, &workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| {
                "The selected Data Source does not exist in this Workspace.".to_string()
            })?;
        if source.modality != "EVENT_LOG" {
            return Err(
                "Log Parser Profiles can only be applied to Event Log Data Sources.".to_string(),
            );
        }
        let profile_format: String = connection
            .query_row(
                "SELECT format FROM log_parser_profiles WHERE id = ?1 AND workspace_id = ?2",
                params![log_parser_profile_id, workspace_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|_| "Unable to load the Log Parser Profile.".to_string())?
            .ok_or_else(|| {
                "The selected Log Parser Profile does not exist in this Workspace.".to_string()
            })?;
        if profile_format != source.format {
            return Err(
                "A Log Parser Profile can only be applied to the same physical format.".to_string(),
            );
        }
        let field_bindings = crate::data_source::validate_event_field_bindings(
            &source.schema.fields,
            &field_bindings,
        )?;
        let metadata =
            semantic_metadata_with_event_bindings(&source.semantic_metadata, &field_bindings);
        let column_metadata = Self::with_event_binding_overlays(&source, &field_bindings);
        connection.execute(
            "UPDATE data_sources SET semantic_metadata_json = ?1, column_metadata_json = ?2, log_parser_profile_id = ?3 WHERE id = ?4 AND workspace_id = ?5",
            params![serde_json::to_string(&metadata).map_err(|_| "Unable to update Event Log metadata.".to_string())?, serde_json::to_string(&column_metadata).map_err(|_| "Unable to update Event Log semantic metadata.".to_string())?, log_parser_profile_id, source_id, workspace_id],
        ).map_err(|_| "Unable to apply the Log Parser Profile.".to_string())?;
        drop(connection);
        self.snapshot()
    }

    pub(super) fn schema_fingerprint(source: &DataSource) -> String {
        let mut fields = source
            .schema
            .fields
            .iter()
            .map(|field| (field.name.as_str(), field.data_type.as_str()))
            .collect::<Vec<_>>();
        fields.sort_unstable();
        serde_json::to_string(&(source.format.as_str(), fields))
            .expect("serializing string-only schema fingerprints cannot fail")
    }

    pub fn remove_data_source(&self, source_id: String) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let queryable_connection_id = Self::data_sources_for(&connection, &workspace_id)?
                .iter()
                .find(|source| source.id == source_id)
                .and_then(Self::queryable_connection_reference_id)
                .map(str::to_string);
            let deleted = connection
                .execute(
                    "DELETE FROM data_sources WHERE id = ?1 AND workspace_id = ?2",
                    params![source_id, workspace_id],
                )
                .map_err(|_| "Unable to remove the Data Source.".to_string())?;
            if deleted == 0 {
                return Err(
                    "The requested Data Source does not exist in this Workspace.".to_string(),
                );
            }
            if let Some(connection_id) = queryable_connection_id {
                Self::cleanup_orphaned_queryable_connections(&connection, &[connection_id])?;
            }
            let selected_key = Self::selected_data_source_setting_key(&workspace_id);
            let selected_source_id = Self::setting(&connection, &selected_key)?;
            if selected_source_id.as_deref() == Some(source_id.as_str()) {
                let replacement: Option<String> = connection
                    .query_row(
                        "SELECT id FROM data_sources WHERE workspace_id = ?1 ORDER BY created_at, id LIMIT 1",
                        [&workspace_id],
                        |row| row.get(0),
                    )
                    .optional()
                    .map_err(|_| "Unable to select a replacement Data Source.".to_string())?;
                Self::set_setting(
                    &connection,
                    &selected_key,
                    replacement.as_deref().unwrap_or(""),
                )?;
            }
        }
        self.snapshot()
    }
}

#[cfg(all(test, target_os = "windows"))]
mod tests {
    use super::*;
    use crate::{
        data_source::{RelationalMetadata, SourceField},
        queryable::QueryableTable,
    };

    #[test]
    fn odbc_catalog_metadata_keeps_the_dsn_outside_persisted_source_fields() {
        let dsn = "Internal production reporting DSN";
        let source = AppDatabase::odbc_data_source_from_table(
            "source-1".to_string(),
            "workspace-1".to_string(),
            "connection-1".to_string(),
            "PostgreSQL",
            QueryableTable {
                name: "orders".to_string(),
                fields: vec![SourceField {
                    name: "id".to_string(),
                    data_type: "INTEGER".to_string(),
                }],
                relational_metadata: RelationalMetadata {
                    catalog: "analytics".to_string(),
                    schema: "public".to_string(),
                    table: "orders".to_string(),
                    primary_key: vec!["id".to_string()],
                    foreign_keys: Vec::new(),
                    indexes: Vec::new(),
                },
            },
            "odbc_queryable",
        );

        let persisted = serde_json::to_string(&source).expect("serialize ODBC source");
        assert_eq!(source.display_name, "ODBC · analytics.public.orders");
        assert!(!persisted.contains(dsn));
        assert!(!source.detection.detail.contains("DSN"));
    }

    fn orders_table() -> QueryableTable {
        QueryableTable {
            name: "orders".to_string(),
            fields: vec![SourceField { name: "id".to_string(), data_type: "INTEGER".to_string() }],
            relational_metadata: RelationalMetadata {
                catalog: "sales".to_string(),
                schema: "public".to_string(),
                table: "orders".to_string(),
                primary_key: Vec::new(),
                foreign_keys: Vec::new(),
                indexes: Vec::new(),
            },
        }
    }

    fn config(host: &str, database: &str, username: &str, ssl_mode: &str) -> crate::DirectDatabaseConnectionConfig {
        crate::DirectDatabaseConnectionConfig {
            provider: crate::DirectDatabaseProvider::Postgresql,
            host: host.to_string(),
            port: 5432,
            database: database.to_string(),
            username: username.to_string(),
            ssl_mode: ssl_mode.to_string(),
            ca_certificate_path: None,
        }
    }

    /// 계획 W3: 데이터베이스 프로젝트는 데이터베이스 하나만 분석한다. 같은 데이터베이스는 provider·host·port·database이고,
    /// 계정·TLS만 바꾼 연결은 같은 데이터베이스다. 다른 데이터베이스·ODBC DSN·파일은 거부한다.
    #[test]
    fn a_project_keeps_one_database_and_an_account_or_tls_change_is_the_same_database() {
        let root = std::env::temp_dir().join(format!("aida-one-database-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Ops".to_string(), crate::WorkspaceAccessModel::Database).unwrap();
        {
            let connection = database.lock().unwrap();
            let (workspace_id, _) = AppDatabase::selected_workspace_access_model(&connection).unwrap();
            assert!(AppDatabase::ensure_one_database(&connection, &workspace_id, "ODBC Anything").is_ok(), "an empty project takes any target");
            let first = config("DB.Example", "sales", "reader", "require");
            let locator = serde_json::to_string(&direct_database_safe_config(&first)).unwrap();
            AppDatabase::save_queryable_connection(&connection, "connection-1", "DIRECT_POSTGRESQL", &locator).unwrap();
            let mut source = AppDatabase::odbc_data_source_from_table(
                Uuid::new_v4().to_string(), workspace_id.clone(), "connection-1".to_string(), "PostgreSQL", orders_table(), "direct_queryable",
            );
            source.provider = "POSTGRESQL".to_string();
            AppDatabase::save_data_source(&connection, &source).unwrap();

            let same = direct_database_identity(&config("db.example", "sales", "owner", "verify-full"));
            assert!(AppDatabase::ensure_one_database(&connection, &workspace_id, &same).is_ok(), "another account or TLS setting is the same database");
            for other in [direct_database_identity(&config("db.example", "billing", "reader", "require")), "ODBC Warehouse".to_string(), FILES_TARGET.to_string()] {
                let refused = AppDatabase::ensure_one_database(&connection, &workspace_id, &other).unwrap_err();
                assert!(refused.contains("POSTGRESQL db.example:5432/sales"), "{refused}");
                assert!(refused.contains(&other), "{refused}");
            }
        }
        drop(database);
        let _ = std::fs::remove_dir_all(&root);
    }

    /// 계획 W3: ODBC는 연결 방법의 하나다. 사용자가 고른 DBMS와 드라이버가 알려 준 DBMS가 다르면 연결하지 않는다.
    #[test]
    fn an_odbc_connection_must_reach_the_dbms_the_user_chose() {
        use crate::DirectDatabaseProvider::{Mariadb, Mysql, Postgresql, Sqlserver};

        for (chosen, reported) in [(Postgresql, "PostgreSQL"), (Sqlserver, "Microsoft SQL Server"), (Mysql, "MySQL"), (Mariadb, "MariaDB"),
                                   (Mariadb, "MariaDB (MySQL driver)")] {
            assert!(odbc_dbms_mismatch(chosen, reported).is_ok(), "{reported}");
        }
        for (chosen, reported) in [(Postgresql, "Microsoft SQL Server"), (Mysql, "MariaDB (MySQL driver)"), (Mariadb, "MySQL"), (Sqlserver, "")] {
            let refused = odbc_dbms_mismatch(chosen, reported).unwrap_err();
            assert!(refused.contains(chosen.as_database_value()), "{refused}");
            assert!(refused.contains(if reported.is_empty() { "an unknown database" } else { reported }), "{refused}");
        }
        assert_eq!(crate::data_source::dialect_of_dbms_name(provider_dbms_name(Mariadb)), Some("mariadb"), "the stored name keeps the chosen dialect");
    }

    /// 테스트용 자격 증명 저장소: 항목, 쓰기 실패, 읽기 실패, 남은 쓰기 횟수(`None`이면 제한 없음), 지우기 실패.
    #[derive(Default)]
    struct MemoryVault(
        std::cell::RefCell<std::collections::BTreeMap<String, String>>,
        std::cell::Cell<bool>,
        std::cell::Cell<bool>,
        std::cell::Cell<Option<u32>>,
        std::cell::Cell<bool>,
    );

    impl MemoryVault {
        fn failing(&self, fail: bool) {
            self.1.set(fail);
        }
        fn failing_reads(&self, fail: bool) {
            self.2.set(fail);
        }
        fn writes_left(&self, count: Option<u32>) {
            self.3.set(count);
        }
        fn failing_deletes(&self, fail: bool) {
            self.4.set(fail);
        }
        fn get(&self, reference_id: &str) -> Option<String> {
            self.0.borrow().get(reference_id).cloned()
        }
        fn entries(&self) -> Vec<(String, String)> {
            self.0.borrow().iter().map(|(key, value)| (key.clone(), value.clone())).collect()
        }
    }

    impl DatabaseVault for MemoryVault {
        fn read(&self, reference_id: &str) -> Result<Option<String>, String> {
            if self.2.get() {
                return Err("credential vault unavailable".to_string());
            }
            Ok(self.get(reference_id))
        }
        fn write(&self, reference_id: &str, password: &str) -> Result<(), String> {
            if self.1.get() || self.3.get() == Some(0) {
                return Err("credential vault unavailable".to_string());
            }
            if let Some(left) = self.3.get() {
                self.3.set(Some(left - 1));
            }
            self.0.borrow_mut().insert(reference_id.to_string(), password.to_string());
            Ok(())
        }
        fn delete(&self, reference_id: &str) -> Result<(), String> {
            if self.4.get() {
                return Err("credential vault unavailable".to_string());
            }
            self.0.borrow_mut().remove(reference_id);
            Ok(())
        }
    }

    fn table_source(workspace_id: &str, connection_id: &str, table: &str, adapter: &str) -> DataSource {
        let mut queryable = orders_table();
        queryable.name = table.to_string();
        queryable.relational_metadata.table = table.to_string();
        let mut source = AppDatabase::odbc_data_source_from_table(
            Uuid::new_v4().to_string(), workspace_id.to_string(), connection_id.to_string(), "PostgreSQL", queryable, adapter,
        );
        source.provider = "POSTGRESQL".to_string();
        source
    }

    fn references(database: &AppDatabase) -> Vec<(String, String)> {
        let connection = database.lock().unwrap();
        let (workspace_id, _) = AppDatabase::selected_workspace_access_model(&connection).unwrap();
        AppDatabase::data_sources_for(&connection, &workspace_id).unwrap().into_iter().map(|source| {
            let SourceReference::DatabaseConnection { connection_reference_id, .. } = source.source_reference else { panic!("a database table") };
            (source.relational_metadata.unwrap().table, connection_reference_id)
        }).collect()
    }

    /// 같은 데이터베이스를 계정·TLS를 바꿔 다시 연결하면 새 연결을 만들지 않는다. 프로젝트의 공통 연결 하나에 새
    /// 설정·비밀번호를 반영하고, 예전에 따로 만든 같은 데이터베이스 연결의 테이블도 그 연결로 옮긴다. 재시작 뒤에도 같다.
    /// 저장이 실패하면 설정·테이블·비밀번호가 모두 그대로다.
    #[test]
    fn reconnecting_the_same_database_moves_every_table_onto_one_connection_with_the_new_settings() {
        let root = std::env::temp_dir().join(format!("aida-reconnect-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let file = root.join("workspace.sqlite3");
        let vault = MemoryVault::default();
        let locator = |username: &str, ssl_mode: &str| serde_json::to_string(&direct_database_safe_config(&config("db.example", "sales", username, ssl_mode))).unwrap();
        let database = AppDatabase::open_at(file.clone()).unwrap();
        database.create_workspace("Ops".to_string(), crate::WorkspaceAccessModel::Database).unwrap();
        let workspace_id = {
            let connection = database.lock().unwrap();
            let (workspace_id, _) = AppDatabase::selected_workspace_access_model(&connection).unwrap();
            // 예전 버전이 같은 데이터베이스에 따로 만든 연결 둘(설정이 다르다).
            AppDatabase::save_queryable_connection(&connection, "c1", "DIRECT_POSTGRESQL", &locator("reader", "disable")).unwrap();
            AppDatabase::save_queryable_connection(&connection, "c2", "DIRECT_POSTGRESQL", &locator("owner", "require")).unwrap();
            AppDatabase::save_data_source(&connection, &table_source(&workspace_id, "c1", "orders", "direct_queryable")).unwrap();
            AppDatabase::save_data_source(&connection, &table_source(&workspace_id, "c2", "items", "direct_queryable")).unwrap();
            let identity = direct_database_identity(&config("db.example", "sales", "x", "verify-full"));
            let mut ids = AppDatabase::database_connection_ids(&connection, &workspace_id, &identity).unwrap();
            ids.sort();
            assert_eq!(ids, vec!["c1".to_string(), "c2".to_string()], "both connections are the same database");
            workspace_id
        };
        vault.write("c1", "old-1").unwrap();
        vault.write("c2", "old-2").unwrap();

        // 저장 실패(등록되지 않은 어댑터의 새 테이블): 아무것도 바뀌지 않는다.
        let refused = database.reconnect_database_with(&workspace_id, "c1", &["c2".to_string()], &locator("auditor", "verify-full"), "new", None,
                                                       vec![table_source(&workspace_id, "c1", "refunds", "unknown_adapter")], &vault);
        assert!(refused.is_err());
        assert_eq!((vault.get("c1").as_deref(), vault.get("c2").as_deref()), (Some("old-1"), Some("old-2")), "the password is restored");
        let mut before = references(&database);
        before.sort();
        assert_eq!(before, vec![("items".to_string(), "c2".to_string()), ("orders".to_string(), "c1".to_string())]);

        database.reconnect_database_with(&workspace_id, "c1", &["c2".to_string()], &locator("auditor", "verify-full"), "new", None,
                                         vec![table_source(&workspace_id, "c1", "refunds", "direct_queryable")], &vault).unwrap();
        drop(database);
        let reopened = AppDatabase::open_at(file).unwrap();
        let tables = references(&reopened);
        assert_eq!(tables.len(), 3);
        assert!(tables.iter().all(|(_, connection_id)| connection_id == "c1"), "every table of the database uses one connection: {tables:?}");
        let connection = reopened.lock().unwrap();
        let rows: Vec<(String, String)> = connection.prepare("SELECT id, locator FROM queryable_connections ORDER BY id").unwrap()
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?))).unwrap().collect::<Result<_, _>>().unwrap();
        assert_eq!(rows, vec![("c1".to_string(), locator("auditor", "verify-full"))], "the new account and TLS setting, and no leftover reference");
        assert_eq!((vault.get("c1").as_deref(), vault.get("c2")), (Some("new"), None), "the leftover password is removed");
        drop(connection);
        drop(reopened);
        let _ = std::fs::remove_dir_all(&root);
    }

    fn discovered(table: &str) -> crate::DirectDatabaseTable {
        crate::DirectDatabaseTable {
            catalog: "sales".to_string(),
            schema: "public".to_string(),
            table: table.to_string(),
            fields: vec![SourceField { name: "id".to_string(), data_type: "integer".to_string() }],
            primary_key: Vec::new(),
            foreign_keys: Vec::new(),
            document_structure: None,
        }
    }

    fn connection_rows(database: &AppDatabase) -> Vec<(String, String)> {
        let connection = database.lock().unwrap();
        let mut statement = connection.prepare("SELECT id, locator FROM queryable_connections ORDER BY id").unwrap();
        let rows = statement.query_map([], |row| Ok((row.get(0)?, row.get(1)?))).unwrap().collect::<Result<Vec<_>, _>>().unwrap();
        rows
    }

    /// 실제 등록 흐름(`add_direct_database_sources`의 본문)을 지난다. 최초 연결은 연결 참조·비밀번호를
    /// 하나만 만들고, 같은 데이터베이스 재연결은 하나도 더 만들지 않고 그 연결을 갱신한다. 비밀번호 저장이 실패하면 어느
    /// 분기든 남는 참조·비밀번호가 없고 기존 설정은 그대로다. 재시작 뒤에도 같다.
    #[test]
    fn registering_a_database_leaves_exactly_one_connection_and_password_on_every_path() {
        let root = std::env::temp_dir().join(format!("aida-register-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let file = root.join("workspace.sqlite3");
        let vault = MemoryVault::default();
        let database = AppDatabase::open_at(file.clone()).unwrap();
        database.create_workspace("Ops".to_string(), crate::WorkspaceAccessModel::Database).unwrap();
        let first = config("db.example", "sales", "reader", "disable");

        // 최초 연결에서 비밀번호 저장 실패: 참조·비밀번호·테이블이 하나도 남지 않는다.
        vault.failing(true);
        assert!(database.register_direct_database_with(&first, "pw-1", vec![discovered("orders")], None, &vault).is_err());
        assert!(connection_rows(&database).is_empty() && vault.entries().is_empty() && references(&database).is_empty());
        vault.failing(false);

        // 최초 연결: 참조 하나, 비밀번호 하나.
        database.register_direct_database_with(&first, "pw-1", vec![discovered("orders")], None, &vault).unwrap();
        let rows = connection_rows(&database);
        assert_eq!(rows.len(), 1, "one connection reference: {rows:?}");
        let shared = rows[0].0.clone();
        assert_eq!(vault.entries(), vec![(shared.clone(), "pw-1".to_string())], "one password, for that reference");

        // 재연결에서 비밀번호 저장 실패: 설정·비밀번호·테이블이 그대로다.
        let changed = config("DB.example", "sales", "auditor", "verify-full");
        vault.failing(true);
        assert!(database.register_direct_database_with(&changed, "pw-2", vec![discovered("items")], None, &vault).is_err());
        assert_eq!(connection_rows(&database), rows);
        assert_eq!(vault.entries(), vec![(shared.clone(), "pw-1".to_string())]);
        assert_eq!(references(&database).len(), 1);
        vault.failing(false);

        // 같은 데이터베이스 재연결(계정·TLS 변경): 새 참조·비밀번호 없이 그 연결을 갱신하고 테이블을 더한다.
        database.register_direct_database_with(&changed, "pw-2", vec![discovered("items")], None, &vault).unwrap();
        drop(database);
        let reopened = AppDatabase::open_at(file).unwrap();
        let locator = serde_json::to_string(&direct_database_safe_config(&changed)).unwrap();
        assert_eq!(connection_rows(&reopened), vec![(shared.clone(), locator)], "still one reference, with the new settings");
        assert_eq!(vault.entries(), vec![(shared.clone(), "pw-2".to_string())], "still one password, the new one");
        let tables = references(&reopened);
        assert_eq!(tables.len(), 2);
        assert!(tables.iter().all(|(_, connection_id)| connection_id == &shared), "{tables:?}");

        // 고른 테이블만 더하고, 이미 있는 테이블은 다시 더하지 않는다. 더할 것이 없어도 비밀번호는 갱신한다.
        let selection: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/direct-database-table-selection.json")).unwrap();
        let picked: Vec<crate::DatabaseTableName> = serde_json::from_value(selection["tables"].clone()).unwrap();
        assert_eq!(serde_json::to_value(&picked).unwrap(), selection["tables"], "the shared fixture shape");
        let named = |table: &str| crate::DatabaseTableName { catalog: discovered(table).catalog, schema: discovered(table).schema, table: table.to_string() };
        let found = || vec![discovered("orders"), discovered("items"), discovered("refunds"), discovered("audit")];
        reopened.register_direct_database_with(&changed, "pw-2", found(), Some(&[named("orders"), named("refunds")]), &vault).unwrap();
        assert_eq!(references(&reopened).len(), 3, "orders is already there, audit and items were not picked again");
        reopened.register_direct_database_with(&changed, "pw-4", found(), Some(&[]), &vault).unwrap();
        assert_eq!(references(&reopened).len(), 3);
        assert_eq!(vault.entries(), vec![(shared.clone(), "pw-4".to_string())], "the connection is still updated");
        reopened.register_direct_database_with(&changed, "pw-4", found(), None, &vault).unwrap();
        assert_eq!(references(&reopened).len(), 4, "everything not yet added, once each");

        // 다른 데이터베이스는 거부되고 아무것도 만들지 않는다.
        let other = config("db.example", "billing", "reader", "disable");
        assert!(reopened.register_direct_database_with(&other, "pw-3", vec![discovered("bills")], None, &vault).is_err());
        assert_eq!(connection_rows(&reopened).len(), 1);
        assert_eq!(vault.entries().len(), 1);
        drop(reopened);
        let _ = std::fs::remove_dir_all(&root);
    }

    /// NoSQL 연결(MongoDB): NoSQL 프로젝트에만 더하고, 컬렉션은 문서형 소스(표본 구조 포함)가 되며, 같은 데이터베이스는 연결 하나다.
    /// 비밀번호는 자격 증명 저장소에만 있고, 인증 없이 다시 연결하면 남은 비밀번호를 지운다. 실행 요청은 컬렉션 이름과 설정만 담는다.
    #[test]
    fn a_nosql_project_keeps_mongodb_collections_with_their_structure() {
        let root = std::env::temp_dir().join(format!("aida-nosql-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let file = root.join("workspace.sqlite3");
        let vault = MemoryVault::default();
        let connection_fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/nosql-connection.json")).unwrap();
        let discovery_fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/nosql-discovery.json")).unwrap();
        let request: crate::NosqlConnectionRequest = serde_json::from_value(connection_fixture["standard"]["request"].clone()).unwrap();
        let discovery: crate::NosqlDiscovery = serde_json::from_value(discovery_fixture["described"].clone()).unwrap();
        let collections = || discovery.clone().into_tables();
        let database = AppDatabase::open_at(file.clone()).unwrap();

        database.create_workspace("Sales".to_string(), crate::WorkspaceAccessModel::Database).unwrap();
        let refused = database.register_mongo_with(&request, collections(), &vault).err().unwrap();
        assert!(refused.contains("RDB project"), "{refused}");
        database.create_workspace("Docs".to_string(), crate::WorkspaceAccessModel::Nosql).unwrap();
        let rdb = config("db.example", "sales", "reader", "disable");
        assert!(database.register_direct_database_with(&rdb, "pw", vec![discovered("orders")], None, &vault).err().unwrap().contains("NoSQL project"));
        assert!(database.add_odbc_data_source_as("Docs".to_string(), Some(crate::DirectDatabaseProvider::Mongodb)).is_err());

        database.register_mongo_with(&request, collections(), &vault).unwrap();
        let rows = connection_rows(&database);
        assert_eq!(rows.len(), 1);
        let shared = rows[0].0.clone();
        let stored: serde_json::Value = serde_json::from_str(&rows[0].1).unwrap();
        assert_eq!(stored, connection_fixture["standard"]["request"]["connection"], "the settings without the password");
        assert_eq!(vault.entries(), vec![(shared.clone(), "fixture-password".to_string())]);
        // 같은 데이터베이스를 다시 연결해도 연결은 하나이고, 이미 있는 컬렉션은 다시 더하지 않는다.
        database.register_mongo_with(&request, collections(), &vault).unwrap();
        assert_eq!(connection_rows(&database).len(), 1);
        drop(database);

        let reopened = AppDatabase::open_at(file).unwrap();
        let state = reopened.snapshot().unwrap();
        assert_eq!(state.workspaces.iter().find(|item| item.name == "Docs").unwrap().access_model, crate::WorkspaceAccessModel::Nosql);
        assert_eq!(state.data_sources.len(), 1);
        let orders = &state.data_sources[0];
        assert_eq!((orders.provider.as_str(), orders.adapter_type.as_str(), orders.modality.as_str()), ("MONGODB", DOCUMENT_ADAPTER, "DOCUMENT_COLLECTION"));
        assert_eq!(orders.display_name, "MongoDB shop · orders");
        assert_eq!(orders.schema.document_structure.as_ref(), Some(&discovery_fixture["described"]["collections"][0]["documentStructure"]), "kept across a restart");
        assert!(!orders.capabilities.contains(&"SQL_QUERY".to_string()));

        // 인증 없이 다시 연결: 남은 비밀번호를 지운다. 실행 요청은 비밀번호 없이 컬렉션만 가리킨다.
        let open: crate::NosqlConnectionRequest = serde_json::from_value(serde_json::json!({
            "provider": "MONGODB",
            "connection": {"mode": "STANDARD", "host": "mongo.example.internal", "port": 27017, "database": "shop", "username": "", "authSource": "", "tlsMode": "REQUIRED"}
        })).unwrap();
        reopened.register_mongo_with(&open, collections(), &vault).unwrap();
        assert!(vault.entries().is_empty(), "no password is kept for a connection without one");
        let connection = reopened.lock().unwrap();
        let runtime = AppDatabase::analysis_runtime_source(&connection, orders).unwrap().unwrap();
        assert_eq!(runtime["execution"]["kind"], "document_database");
        assert_eq!(runtime["execution"]["provider"], "MONGODB");
        assert_eq!(runtime["execution"]["collection"], "orders");
        assert_eq!(runtime["execution"]["password"], "");
        assert_eq!(runtime["metadata"]["schema"]["documentStructure"], discovery_fixture["described"]["collections"][0]["documentStructure"]);
        drop(connection);
        drop(reopened);
        let _ = std::fs::remove_dir_all(&root);
    }

    /// 컬렉션 간 참조(tests/fixtures/contracts/column-reference.json): 같은 프로젝트의 다른 컬렉션에 실제로 있는 필드만 가리킬 수 있고,
    /// 재시작 뒤에도 남으며, 그 필드의 설명을 고쳐 저장해도 지워지지 않는다. 지우면 참조만 있던 항목은 남지 않는다.
    #[test]
    fn a_collection_field_points_to_another_collection_across_a_restart() {
        let root = std::env::temp_dir().join(format!("aida-reference-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let file = root.join("workspace.sqlite3");
        let vault = MemoryVault::default();
        let connection_fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/nosql-connection.json")).unwrap();
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/column-reference.json")).unwrap();
        let request: crate::NosqlConnectionRequest = serde_json::from_value(connection_fixture["standard"]["request"].clone()).unwrap();
        let discovery: crate::NosqlDiscovery = serde_json::from_value(fixture["discovery"].clone()).unwrap();
        let database = AppDatabase::open_at(file.clone()).unwrap();
        database.create_workspace("Docs".to_string(), crate::WorkspaceAccessModel::Nosql).unwrap();
        let state = database.register_mongo_with(&request, discovery.into_tables(), &vault).unwrap();
        let id_of = |name: &str| state.data_sources.iter().find(|source| source.display_name.ends_with(name)).unwrap().id.clone();
        let (orders, customers) = (id_of("orders"), id_of("customers"));
        // fixture의 소스 이름을 이번에 받은 ID로 바꾼다.
        let resolved = |value: &serde_json::Value| {
            let mut reference: crate::data_source::ColumnReference = serde_json::from_value(value.clone()).unwrap();
            reference.source_id = match reference.source_id.as_str() {
                "mongo-customers" => customers.clone(),
                "mongo-orders" => orders.clone(),
                other => other.to_string(),
            };
            reference
        };
        let field = fixture["column"]["fieldName"].as_str().unwrap().to_string();

        for refused in fixture["refused"].as_array().unwrap() {
            let error = database.set_column_reference(orders.clone(), field.clone(), Some(resolved(&refused["reference"]))).err();
            assert!(error.is_some(), "refused: {}", refused["why"]);
        }
        assert!(database.set_column_reference(orders.clone(), "no_such_field".to_string(), Some(resolved(&fixture["column"]["reference"]))).is_err());
        let wanted = resolved(&fixture["column"]["reference"]);
        database.set_column_reference(orders.clone(), field.clone(), Some(wanted.clone())).unwrap();
        // 설명을 고쳐 저장해도 참조는 그대로다(메타데이터 저장은 참조를 받지 않는다).
        let update: ColumnMetadataUpdate = serde_json::from_value(fixture["update"].clone()).unwrap();
        database.update_column_metadata(orders.clone(), update).unwrap();
        drop(database);

        let reopened = AppDatabase::open_at(file).unwrap();
        let state = reopened.snapshot().unwrap();
        let column = |state: &crate::WorkspaceState| state.data_sources.iter().find(|source| source.id == orders).unwrap()
            .column_metadata.iter().find(|entry| entry.field_name == field).cloned();
        let saved = column(&state).expect("kept after a restart");
        assert_eq!(saved.reference.as_ref(), Some(&wanted));
        assert_eq!(saved.description, "주문한 고객");
        let mut shared = serde_json::to_value(&saved).unwrap();
        shared["reference"]["sourceId"] = serde_json::json!("mongo-customers");
        assert_eq!(shared["reference"], fixture["column"]["reference"], "the shared fixture shape");
        let parsed: ColumnMetadata = serde_json::from_value(fixture["column"].clone()).unwrap();
        assert_eq!(parsed.reference.unwrap().field, "_id");
        let without: ColumnMetadata = serde_json::from_value(serde_json::json!({"fieldName": "x", "description": ""})).unwrap();
        assert!(without.reference.is_none() && serde_json::to_value(&without).unwrap().get("reference").is_none(), "older rows read as no reference");
        // 분석 요청의 소스 metadata(analysis_runtime_source가 보내는 것)에 그대로 실린다.
        let source = state.data_sources.iter().find(|source| source.id == orders).unwrap();
        let metadata = serde_json::to_value(crate::data_source::profile_source(source).unwrap()).unwrap();
        let sent = metadata["columnMetadata"].as_array().unwrap().iter().find(|item| item["fieldName"] == field.as_str()).unwrap().clone();
        assert_eq!(sent["reference"], serde_json::json!({"sourceId": customers, "field": "_id"}), "the analysis receives it");
        // 다른 프로젝트의 같은 이름 소스는 가리킬 수 없다(선택한 프로젝트의 소스만 찾는다).
        reopened.create_workspace("Other".to_string(), crate::WorkspaceAccessModel::Nosql).unwrap();
        assert!(reopened.set_column_reference(orders.clone(), field.clone(), Some(wanted.clone())).is_err());
        drop(reopened);
        let _ = std::fs::remove_dir_all(&root);
    }

    /// 참조를 지우면 참조만 있던 항목은 남지 않고, 설명이 있던 항목은 설명만 남는다.
    #[test]
    fn clearing_a_reference_keeps_the_rest_of_the_column() {
        let root = std::env::temp_dir().join(format!("aida-reference-clear-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let vault = MemoryVault::default();
        let connection_fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/nosql-connection.json")).unwrap();
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/column-reference.json")).unwrap();
        let request: crate::NosqlConnectionRequest = serde_json::from_value(connection_fixture["standard"]["request"].clone()).unwrap();
        let discovery: crate::NosqlDiscovery = serde_json::from_value(fixture["discovery"].clone()).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Docs".to_string(), crate::WorkspaceAccessModel::Nosql).unwrap();
        let state = database.register_mongo_with(&request, discovery.into_tables(), &vault).unwrap();
        let id_of = |name: &str| state.data_sources.iter().find(|source| source.display_name.ends_with(name)).unwrap().id.clone();
        let (orders, customers) = (id_of("orders"), id_of("customers"));
        let to_customer = || Some(crate::data_source::ColumnReference { source_id: customers.clone(), field: "_id".to_string() });
        let columns = |state: crate::WorkspaceState| state.data_sources.into_iter().find(|source| source.id == orders).unwrap().column_metadata;

        database.set_column_reference(orders.clone(), "customer.id".to_string(), to_customer()).unwrap();
        let cleared = database.set_column_reference(orders.clone(), "customer.id".to_string(), None).unwrap();
        assert!(columns(cleared).is_empty(), "a reference-only entry is removed");

        let update: ColumnMetadataUpdate = serde_json::from_value(fixture["update"].clone()).unwrap();
        database.update_column_metadata(orders.clone(), update).unwrap();
        database.set_column_reference(orders.clone(), "customer.id".to_string(), to_customer()).unwrap();
        let kept = columns(database.set_column_reference(orders.clone(), "customer.id".to_string(), None).unwrap());
        assert_eq!(kept.len(), 1);
        assert_eq!((kept[0].description.as_str(), kept[0].reference.is_none()), ("주문한 고객", true));
        drop(database);
        let _ = std::fs::remove_dir_all(&root);
    }

    /// Cloud 연결(BigQuery): Cloud 프로젝트에만 더하고, 같은 Google Cloud 프로젝트는 연결 하나다. 계정 전에 키로 저장된 연결은
    /// 키를 자기 참조 아래에 두고, 같은 프로젝트를 저장된 계정(이 PC의 gcloud 로그인)으로 다시 연결하면 남은 키를 지우고 그 계정을
    /// 가리킨다. 실행 요청은 그때 비밀 없이 나간다.
    #[test]
    fn a_cloud_project_keeps_one_google_cloud_project_and_its_sign_in() {
        let root = std::env::temp_dir().join(format!("aida-cloud-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let file = root.join("workspace.sqlite3");
        let vault = MemoryVault::default();
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/cloud-connection.json")).unwrap();
        let local: crate::CloudConnectionRequest = serde_json::from_value(fixture["connection"].clone()).unwrap();
        let with_key = crate::CloudConnectionRequest {
            sign_in: serde_json::from_value(fixture["keySignIn"].clone()).unwrap(),
            ..local.clone()
        };
        let bigquery_table = |table: &str| crate::DirectDatabaseTable { catalog: String::new(), schema: "sales".to_string(), ..discovered(table) };
        let database = AppDatabase::open_at(file.clone()).unwrap();

        database.create_workspace("Warehouse".to_string(), crate::WorkspaceAccessModel::Database).unwrap();
        let refused = database.register_cloud_with(&with_key, None, "{key}", vec![bigquery_table("orders")], None, &vault).err().unwrap();
        assert!(refused.contains("RDB project"), "{refused}");
        database.create_workspace("Cloud".to_string(), crate::WorkspaceAccessModel::Cloud).unwrap();
        let rdb = config("db.example", "sales", "reader", "disable");
        assert!(database.register_direct_database_with(&rdb, "pw", vec![discovered("orders")], None, &vault).err().unwrap().contains("Cloud project"));
        assert!(database.add_odbc_data_source_as("Sales".to_string(), Some(crate::DirectDatabaseProvider::Bigquery)).is_err());

        database.register_cloud_with(&with_key, None, "{key}", vec![bigquery_table("orders")], None, &vault).unwrap();
        let rows = connection_rows(&database);
        assert_eq!(rows.len(), 1);
        let shared = rows[0].0.clone();
        let mut stored: serde_json::Value = serde_json::from_str(&rows[0].1).unwrap();
        assert_eq!(stored["credentialKind"], "SERVICE_ACCOUNT_KEY");
        assert_eq!(vault.entries(), vec![(shared.clone(), "{key}".to_string())], "the key lives in the vault, not in the locator");
        stored["credentialKind"] = "LOCAL_GCLOUD_LOGIN".into();
        assert_eq!(stored, fixture["storedConfig"], "the shared fixture shape");

        // 다른 Google Cloud 프로젝트는 같은 Cloud 프로젝트에 더하지 않는다.
        let other = crate::CloudConnectionRequest { project_id: "other-project".to_string(), ..local.clone() };
        assert!(database.register_cloud_with(&other, None, "", vec![bigquery_table("events")], None, &vault).err().unwrap().contains("BIGQUERY demo-project"));

        // 같은 프로젝트를 저장된 계정(이 PC의 로그인)으로 다시 연결: 연결 하나, 키는 지워지고 연결은 그 계정을 가리킨다.
        let account = database
            .keep_cloud_account(&super::super::cloud_account_repository::ResolvedCloudSignIn {
                kind: crate::CloudCredentialKind::LocalGcloudLogin,
                secret: crate::DirectDatabasePassword::new(String::new()),
                account_id: None,
            })
            .unwrap();
        database.register_cloud_with(&local, Some(&account), "", vec![bigquery_table("orders"), bigquery_table("items")], None, &vault).unwrap();
        drop(database);
        let reopened = AppDatabase::open_at(file).unwrap();
        let locator = serde_json::to_string(&fixture["storedConfig"]).unwrap();
        assert_eq!(connection_rows(&reopened), vec![(shared.clone(), locator)]);
        let linked: Option<String> = reopened.lock().unwrap()
            .query_row("SELECT cloud_account_id FROM queryable_connections WHERE id = ?1", [&shared], |row| row.get(0)).unwrap();
        assert_eq!(linked.as_deref(), Some(account.as_str()));
        assert_eq!(reopened.snapshot().unwrap().cloud_accounts[0].projects.len(), 1, "the Cloud project uses the account");
        assert!(vault.entries().is_empty(), "no secret is kept for this PC's login");
        let state = reopened.snapshot().unwrap();
        assert_eq!(state.data_sources.len(), 2);
        assert!(state.data_sources.iter().all(|source| source.provider == "BIGQUERY" && source.adapter_type == "direct_queryable"));
        assert!(state.data_sources.iter().any(|source| source.display_name == "BigQuery demo-project · sales.orders"));
        let connection = reopened.lock().unwrap();
        let runtime = AppDatabase::analysis_runtime_source(&connection, &state.data_sources[0]).unwrap().unwrap();
        assert_eq!(runtime["execution"]["kind"], "direct_database");
        assert_eq!(runtime["execution"]["provider"], "BIGQUERY");
        assert_eq!(runtime["execution"]["password"], "");
        assert_eq!(runtime["execution"]["connection"], fixture["storedConfig"]);
        drop(connection);
        drop(reopened);
        let _ = std::fs::remove_dir_all(&root);
    }

    /// 확인과 저장 사이에 계정이 지워졌거나 방식이 다르면 연결을 만들거나 바꾸지 않는다.
    /// 예전 키를 읽지 못하면 다시 연결하지 않고, 저장이 실패하면 예전 키가 남으며, 되돌리기마저 실패하면 그렇다고 알린다.
    #[test]
    fn a_cloud_connection_never_points_at_a_removed_account_and_never_loses_its_key() {
        let root = std::env::temp_dir().join(format!("aida-cloud-account-race-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let vault = MemoryVault::default();
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/cloud-connection.json")).unwrap();
        let local: crate::CloudConnectionRequest = serde_json::from_value(fixture["connection"].clone()).unwrap();
        let with_key = crate::CloudConnectionRequest { sign_in: serde_json::from_value(fixture["keySignIn"].clone()).unwrap(), ..local.clone() };
        let bigquery_table = |table: &str| crate::DirectDatabaseTable { catalog: String::new(), schema: "sales".to_string(), ..discovered(table) };
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Cloud".to_string(), crate::WorkspaceAccessModel::Cloud).unwrap();
        let local_account = || {
            database
                .keep_cloud_account(&super::super::cloud_account_repository::ResolvedCloudSignIn {
                    kind: crate::CloudCredentialKind::LocalGcloudLogin,
                    secret: crate::DirectDatabasePassword::new(String::new()),
                    account_id: None,
                })
                .unwrap()
        };
        let linked = |id: &str| -> Option<String> {
            database.lock().unwrap().query_row("SELECT cloud_account_id FROM queryable_connections WHERE id = ?1", [id], |row| row.get(0)).unwrap()
        };

        // 새 연결: 확인한 뒤 계정이 지워졌으면 연결 참조도 테이블도 남기지 않는다.
        let removed = local_account();
        database.remove_cloud_account(&removed).unwrap();
        let refused = database.register_cloud_with(&local, Some(&removed), "", vec![bigquery_table("orders")], None, &vault).err().unwrap();
        assert!(refused.contains("no longer saved"), "{refused}");
        assert!(connection_rows(&database).is_empty() && references(&database).is_empty());
        // 계정의 방식과 요청의 방식이 다르면 저장하지 않는다.
        let account = local_account();
        let refused = database.register_cloud_with(&with_key, Some(&account), "", vec![bigquery_table("orders")], None, &vault).err().unwrap();
        assert!(refused.contains("different sign-in method"), "{refused}");
        assert!(connection_rows(&database).is_empty() && references(&database).is_empty());

        // 계정 전에 키로 저장된 연결.
        database.register_cloud_with(&with_key, None, "{key}", vec![bigquery_table("orders")], None, &vault).unwrap();
        let before = connection_rows(&database);
        let shared = before[0].0.clone();
        let unchanged = |database: &AppDatabase| {
            assert_eq!(connection_rows(database), before);
            assert_eq!(vault.entries(), vec![(shared.clone(), "{key}".to_string())]);
            assert_eq!(references(database).len(), 1);
        };

        // 다시 연결: 그 사이 계정이 지워졌으면 설정·키·계정 연결이 그대로다(이 PC의 로그인은 PC마다 하나라 지운 뒤 새로 만든다).
        database.remove_cloud_account(&account).unwrap();
        assert!(database.register_cloud_with(&local, Some(&account), "", vec![bigquery_table("items")], None, &vault).err().unwrap().contains("no longer saved"));
        unchanged(&database);
        assert_eq!(linked(&shared), None);
        let account = local_account();

        // 예전 키를 읽지 못하면(항목 없음이 아닌 읽기 오류) 아무것도 바꾸지 않는다.
        vault.failing_reads(true);
        assert!(database.register_cloud_with(&with_key, None, "{new-key}", vec![bigquery_table("items")], None, &vault).is_err());
        assert!(database.register_cloud_with(&local, Some(&account), "", vec![bigquery_table("items")], None, &vault).is_err());
        vault.failing_reads(false);
        unchanged(&database);
        assert_eq!(linked(&shared), None);

        // 저장 실패(등록되지 않은 어댑터의 새 테이블): 계정으로 바꾸던 중이면 예전 키를 지우지 않았고, 새 키로 바꾸던 중이면 되돌린다.
        let workspace_id = AppDatabase::selected_workspace_access_model(&database.lock().unwrap()).unwrap().0;
        let failing_table = || vec![table_source(&workspace_id, &shared, "refunds", "unknown_adapter")];
        let to_account = serde_json::to_string(&crate::bigquery_safe_config(&local).unwrap()).unwrap();
        let account_link = Some((account.as_str(), crate::CloudCredentialKind::LocalGcloudLogin));
        assert!(database.reconnect_database_with(&workspace_id, &shared, &[], &to_account, "", account_link, failing_table(), &vault).is_err());
        unchanged(&database);
        assert_eq!(linked(&shared), None);
        assert!(database.reconnect_database_with(&workspace_id, &shared, &[], &before[0].1, "{new-key}", None, failing_table(), &vault).is_err());
        unchanged(&database);
        // 되돌리기마저 실패하면 성공처럼 넘어가지 않고 다시 연결하라고 알린다.
        vault.writes_left(Some(1));
        let error = database.reconnect_database_with(&workspace_id, &shared, &[], &before[0].1, "{new-key}", None, failing_table(), &vault).err().unwrap();
        assert!(error.contains("could not be restored"), "{error}");
        vault.writes_left(None);
        assert_eq!(connection_rows(&database), before, "the saved settings are unchanged");

        vault.write(&shared, "{key}").unwrap(); // 바로 위 복원 실패 단계가 남긴 새 키를 예전 키로 돌려 두고 이어서 본다.
        // 예전 키를 지우지 못하면 다시 연결이 실패하고 아무것도 바뀌지 않는다(성공 뒤에 남는 키가 없다).
        vault.failing_deletes(true);
        let error = database.register_cloud_with(&local, Some(&account), "", vec![bigquery_table("items")], None, &vault).err().unwrap();
        assert!(error.contains("credential vault unavailable"), "{error}");
        vault.failing_deletes(false);
        unchanged(&database);
        assert_eq!(linked(&shared), None);

        // 다시 시도해 성공하면 그 계정을 가리키고 연결 자신의 키는 지워져 있다.
        database.register_cloud_with(&local, Some(&account), "", vec![bigquery_table("items")], None, &vault).unwrap();
        assert_eq!(linked(&shared).as_deref(), Some(account.as_str()));
        assert!(vault.entries().is_empty());
        assert_eq!(references(&database).len(), 2);
        drop(database);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_cloud_connection_checks_its_project_and_query_limit() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/cloud-connection.json")).unwrap();
        let request: crate::CloudConnectionRequest = serde_json::from_value(fixture["connection"].clone()).unwrap();
        assert_eq!(crate::bigquery_safe_config(&request).unwrap(), fixture["storedConfig"]);
        assert_eq!(serde_json::to_value(&request).unwrap(), fixture["connection"]);
        let account: crate::CloudAccount = serde_json::from_value(fixture["account"].clone()).unwrap();
        assert_eq!(serde_json::to_value(&account).unwrap(), fixture["account"]);
        let login: crate::LocalCloudLogin = serde_json::from_value(fixture["localLogin"].clone()).unwrap();
        assert!(login.available);
        for project in ["example.com:sales-warehouse", "demo-project"] {
            assert!(crate::bigquery_safe_config(&crate::CloudConnectionRequest { project_id: project.to_string(), ..request.clone() }).is_ok(), "{project}");
        }
        for project in ["Demo-Project", "demo", "demo-project-", "demo`project", "a.b.c:", ":demo-project"] {
            assert!(crate::bigquery_safe_config(&crate::CloudConnectionRequest { project_id: project.to_string(), ..request.clone() }).is_err(), "{project}");
        }
        for limit in [1024, 20 * 1024 * 1024 * 1024 * 1024] {
            assert!(crate::bigquery_safe_config(&crate::CloudConnectionRequest { max_bytes_billed: limit, ..request.clone() }).is_err());
        }
        let defaulted: crate::CloudConnectionRequest = serde_json::from_value(serde_json::json!({"signIn": fixture["localSignIn"], "projectId": "demo-project"})).unwrap();
        assert_eq!(defaulted.max_bytes_billed, crate::DEFAULT_MAX_BYTES_BILLED);
    }
}

#[cfg(test)]
mod credential_cleanup_tests {
    use super::AppDatabase;
    use rusqlite::Connection;

    /// 손상된 데이터가 그 연결을 쓰는지 알 수 없는 동안에는 저장된 비밀번호를 지우지 않는다.
    #[test]
    fn a_damaged_reference_keeps_the_connection_and_its_password() {
        let connection = Connection::open_in_memory().unwrap();
        connection
            .execute_batch(
                "CREATE TABLE queryable_connections (id TEXT PRIMARY KEY, provider TEXT, locator TEXT);
                 CREATE TABLE data_sources (source_reference_json TEXT);
                 INSERT INTO queryable_connections VALUES ('orders-db', 'DIRECT_POSTGRESQL', '{}');
                 INSERT INTO data_sources VALUES ('{\"kind\":\"DATABASE_CONN');",
            )
            .unwrap();
        let ids = vec!["orders-db".to_string()];
        let mut deleted = Vec::new();
        let kept = |connection: &Connection| connection.query_row("SELECT COUNT(*) FROM queryable_connections", [], |row| row.get::<_, i64>(0)).unwrap();
        AppDatabase::cleanup_orphaned_queryable_connections_with(&connection, &ids, |id| {
            deleted.push(id.to_string());
            Ok(())
        })
        .unwrap();
        assert_eq!((deleted.len(), kept(&connection)), (0, 1));
        // 손상된 데이터를 지우면 다음 정리가 연결과 비밀번호를 지운다.
        connection.execute("DELETE FROM data_sources", []).unwrap();
        AppDatabase::cleanup_orphaned_queryable_connections_with(&connection, &ids, |id| {
            deleted.push(id.to_string());
            Ok(())
        })
        .unwrap();
        assert_eq!((deleted, kept(&connection)), (ids, 0));
    }

    #[test]
    fn failed_credential_cleanup_keeps_the_reference_for_a_startup_retry() {
        let connection = Connection::open_in_memory().expect("open isolated test database");
        connection
            .execute_batch(
                "CREATE TABLE queryable_connections (id TEXT PRIMARY KEY, provider TEXT, locator TEXT);
                 CREATE TABLE data_sources (source_reference_json TEXT);",
            )
            .expect("create isolated database-reference schema");
        connection
            .execute(
                "INSERT INTO queryable_connections (id, provider, locator) VALUES (?1, ?2, ?3)",
                ("credential-ref", "DIRECT_POSTGRESQL", "{}"),
            )
            .expect("save durable credential cleanup reference");

        let reference_ids = vec!["credential-ref".to_string()];
        let cleanup = AppDatabase::cleanup_orphaned_queryable_connections_with(
            &connection,
            &reference_ids,
            |_| Err("credential vault unavailable".to_string()),
        );
        assert!(cleanup.is_err());
        let retained: i64 = connection
            .query_row(
                "SELECT COUNT(*) FROM queryable_connections WHERE id = 'credential-ref'",
                [],
                |row| row.get(0),
            )
            .expect("read retained cleanup reference");
        assert_eq!(retained, 1);

        AppDatabase::cleanup_orphaned_queryable_connections_with(
            &connection,
            &reference_ids,
            |_| Ok(()),
        )
        .expect("retry credential cleanup");
        let removed: i64 = connection
            .query_row(
                "SELECT COUNT(*) FROM queryable_connections WHERE id = 'credential-ref'",
                [],
                |row| row.get(0),
            )
            .expect("read cleaned connection references");
        assert_eq!(removed, 0);
    }

}
