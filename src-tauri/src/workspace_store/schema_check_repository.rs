//! 선택한 프로젝트 데이터의 구조 변경 검사.
//!
//! 변경은 행이 아니라 구조의 변경이다: 모든 질문이 소스를 다시 읽으므로 새로 생기거나 지워진 기록은
//! 보고하지 않는다. 각 SQLite 파일, direct 데이터베이스 연결, ODBC 연결을 카탈로그에서 다시 읽고
//! (읽기 전용, 행 없음) 프로젝트가 등록한 테이블과 비교한다: 사라진 테이블, 더해지거나 빠지거나
//! 타입이 바뀐 컬럼, 바뀐 키나 선언된 관계, 데이터베이스에 새로 생긴 테이블. 로컬 파일은
//! 버전이 다를 때만 다시 읽는다. 사라진 파일은 MISSING이고, 그 컬럼은 이름으로 비교한다
//! (텍스트 파일의 타입은 값에서 추측하며, Parquet만 타입을 선언한다).
//! JSON 문서의 필드는 표본에서 오므로 그 차이는 `sampled`로 표시한다: 사실이 아니라 신호다.
//! 아무것도 적용하지 않는다: 결과는 사용자가 바뀐 소스를 새로 고칠 때까지 프로젝트별로 유지하며,
//! 새로 고치면 표시가 지워진다. 검사는 시작할 때 한 프로젝트에 고정된다(`schema_check_target`): 연결은
//! lock 밖에서 읽고 그 사이 사용자가 다른 프로젝트로 옮길 수 있으므로, 찾은 것은 아무리 늦게 와도
//! 검사를 시작한 프로젝트의 것이다.

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

use rusqlite::{params, Connection};
use serde_json::Value;

use crate::data_source::{detect_local_file_with_text_encoding, DataSource, ForeignKeyMetadata, SourceField, SourceReference};
#[cfg(target_os = "windows")]
use crate::odbc::OdbcQueryableAdapter;
use crate::queryable::{QueryableDataSourceAdapter, QueryableTable, SqliteQueryableAdapter};
use crate::{DirectDatabaseTable, SchemaCheck, SourceSchemaChange};

use super::AppDatabase;

const CHECK_SETTING_PREFIX: &str = "schema_check:";
const ODBC_KEY_PREFIX: &str = "odbc:";
const MAX_LISTED_TABLES: usize = 50;
/// 기록 표본에서 읽지 않고 파일 자체가 필드를 선언하는 파일 형식.
const FULLY_DECLARED_FORMATS: [&str; 5] = ["CSV", "DELIMITED", "TSV", "ACCESS_LOG", "PARQUET"];

/// 다시 읽을 direct 데이터베이스 연결: 그 키, sidecar `database-discover` 요청, 그 소스.
pub struct DirectSchemaRequest {
    pub connection_key: String,
    pub request: Value,
}

/// 검사 하나가 읽는 것, 시작할 때 고정: 프로젝트와 그 연결.
pub struct SchemaCheckTarget {
    pub workspace_id: String,
    pub direct: Vec<DirectSchemaRequest>,
    #[cfg(target_os = "windows")]
    pub odbc: Vec<OdbcSchemaRequest>,
}

/// 등록된 또는 발견된 테이블을 검사가 비교하는 것으로 줄인 것.
struct TableShape {
    fields: Vec<SourceField>,
    primary_key: Vec<String>,
    foreign_keys: Vec<ForeignKeyMetadata>,
}

/// 다시 읽을 ODBC 연결(애플리케이션 데이터베이스 lock 밖에서: 네트워크 호출이다).
#[cfg(target_os = "windows")]
pub struct OdbcSchemaRequest {
    pub connection_key: String,
    pub dsn: String,
}

/// ODBC 데이터 소스가 지금 보여 주는 테이블.
#[cfg(target_os = "windows")]
pub fn read_odbc_tables(dsn: &str) -> Result<Vec<QueryableTable>, String> {
    OdbcQueryableAdapter::open_read_only(dsn)?.discover_tables()
}

/// 로컬 파일이 등록된 구조와 어떻게 비교되는지.
enum FileCheck {
    Same,
    Changed(SourceSchemaChange),
    Unreadable,
}

impl AppDatabase {
    /// 선택한 프로젝트의 검사를 시작한다: 읽을 것을 모두 여기서 한 번에 정한다.
    pub fn schema_check_target(&self) -> Result<SchemaCheckTarget, String> {
        let workspace_id = {
            let connection = self.lock()?;
            Self::setting(&connection, "selected_workspace_id")?.ok_or_else(|| "No Workspace is selected.".to_string())?
        };
        Ok(SchemaCheckTarget {
            direct: self.schema_check_requests(&workspace_id)?,
            #[cfg(target_os = "windows")]
            odbc: self.odbc_schema_check_requests(&workspace_id)?,
            workspace_id,
        })
    }

    /// 프로젝트의 ODBC 연결마다 읽기 한 번.
    #[cfg(target_os = "windows")]
    fn odbc_schema_check_requests(&self, workspace_id: &str) -> Result<Vec<OdbcSchemaRequest>, String> {
        let connection = self.lock()?;
        let mut seen = BTreeSet::new();
        let mut requests = Vec::new();
        for source in Self::data_sources_for(&connection, workspace_id)? {
            let SourceReference::DatabaseConnection { connection_reference_id, .. } = &source.source_reference else { continue };
            if source.provider != "ODBC" || !seen.insert(connection_reference_id.clone()) {
                continue;
            }
            // DSN이 사라진 연결은 열 수 없는 연결처럼 접근 불가로 보고한다.
            let dsn = Self::queryable_connection_locator(&connection, connection_reference_id, "ODBC").unwrap_or_default();
            requests.push(OdbcSchemaRequest { connection_key: odbc_key(connection_reference_id), dsn });
        }
        Ok(requests)
    }

    /// 프로젝트의 direct 데이터베이스 연결마다 발견 요청 하나.
    fn schema_check_requests(&self, workspace_id: &str) -> Result<Vec<DirectSchemaRequest>, String> {
        let sources = {
            let connection = self.lock()?;
            Self::data_sources_for(&connection, workspace_id)?
        };
        let mut seen = BTreeSet::new();
        let mut requests = Vec::new();
        for source in sources.iter().filter(|source| source.adapter_type == "direct_queryable") {
            let SourceReference::DatabaseConnection { connection_reference_id, .. } = &source.source_reference else { continue };
            if !seen.insert(connection_reference_id.clone()) {
                continue;
            }
            if let Some(request) = self.direct_database_refresh_request_in(workspace_id, &source.id)? {
                requests.push(DirectSchemaRequest { connection_key: connection_reference_id.clone(), request });
            }
        }
        Ok(requests)
    }

    /// 프로젝트의 데이터를 등록한 것과 비교하고, 결과를 지금 선택된 프로젝트가 아니라 그 프로젝트 아래
    /// 유지한다. `direct`와 `odbc`는 각 연결의 테이블(또는 읽을 수 없었던 이유)을 담으며 이 lock 밖에서
    /// 읽는다. SQLite 파일과 로컬 파일은 여기서 읽는다. 그 사이 지워진 프로젝트는 아무것도 유지하지 않는다.
    pub fn apply_schema_check(
        &self,
        workspace_id: &str,
        direct: Vec<(String, Result<Vec<DirectDatabaseTable>, String>)>,
        odbc: Vec<(String, Result<Vec<QueryableTable>, String>)>,
    ) -> Result<crate::WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let exists = connection
                .query_row("SELECT 1 FROM workspaces WHERE id = ?1", params![workspace_id], |_| Ok(()))
                .is_ok();
            if !exists {
                drop(connection);
                return self.snapshot();
            }
            let sources = Self::data_sources_for(&connection, workspace_id)?;
            let mut discovered: BTreeMap<String, Option<BTreeMap<String, TableShape>>> = BTreeMap::new();
            for (key, result) in direct {
                discovered.insert(key, result.ok().map(|tables| {
                    tables
                        .into_iter()
                        .map(|table| (format!("{}.{}", table.schema, table.table), TableShape {
                            fields: table.fields, primary_key: table.primary_key, foreign_keys: table.foreign_keys,
                        }))
                        .collect()
                }));
            }
            for (key, result) in odbc {
                discovered.insert(key, result.ok().map(table_shapes));
            }
            let mut check = SchemaCheck { checked_at: Self::now_text(&connection)?, ..SchemaCheck::default() };
            let mut registered: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
            for source in &sources {
                if matches!(source.source_reference, SourceReference::LocalFile { .. }) {
                    match Self::checked_file(&connection, source) {
                        FileCheck::Same => {}
                        FileCheck::Changed(change) => {
                            check.sources.insert(source.id.clone(), change);
                        }
                        FileCheck::Unreadable => check.unreachable += 1,
                    }
                    continue;
                }
                let Some((key, name)) = Self::checked_table(&connection, source, &mut discovered)? else { continue };
                registered.entry(key.clone()).or_default().insert(name.clone());
                let Some(Some(tables)) = discovered.get(&key) else { continue };
                let before = TableShape {
                    fields: source.schema.fields.clone(),
                    primary_key: source.relational_metadata.as_ref().map(|item| item.primary_key.clone()).unwrap_or_default(),
                    foreign_keys: source.relational_metadata.as_ref().map(|item| item.foreign_keys.clone()).unwrap_or_default(),
                };
                if let Some(change) = compare(&before, tables.get(&name)) {
                    check.sources.insert(source.id.clone(), change);
                }
            }
            for (key, tables) in &discovered {
                match tables {
                    None => check.unreachable += 1,
                    Some(tables) => {
                        let known = registered.get(key).cloned().unwrap_or_default();
                        check.new_tables.extend(tables.keys().filter(|name| !known.contains(*name)).cloned());
                    }
                }
            }
            check.new_tables.sort();
            check.new_tables.truncate(MAX_LISTED_TABLES);
            let json = serde_json::to_string(&check).map_err(|_| "Unable to save the structure check.".to_string())?;
            Self::set_setting(&connection, &format!("{CHECK_SETTING_PREFIX}{workspace_id}"), &json)?;
        }
        self.snapshot()
    }

    /// 프로젝트의 마지막 구조 검사. 있으면.
    pub(super) fn schema_check_for(connection: &Connection, workspace_id: &str) -> Result<Option<SchemaCheck>, String> {
        Ok(Self::setting(connection, &format!("{CHECK_SETTING_PREFIX}{workspace_id}"))?
            .and_then(|text| serde_json::from_str::<SchemaCheck>(&text).ok()))
    }

    /// 새로 고친 소스는 현재 구조를 담으므로 표시가 지워진다.
    pub(super) fn clear_schema_change(connection: &Connection, source_id: &str) -> Result<(), String> {
        let workspace_id: Option<String> = connection
            .query_row("SELECT workspace_id FROM data_sources WHERE id = ?1", params![source_id], |row| row.get(0))
            .ok();
        let Some(workspace_id) = workspace_id else { return Ok(()) };
        let Some(mut check) = Self::schema_check_for(connection, &workspace_id)? else { return Ok(()) };
        if check.sources.remove(source_id).is_some() {
            let json = serde_json::to_string(&check).map_err(|_| "Unable to save the structure check.".to_string())?;
            Self::set_setting(connection, &format!("{CHECK_SETTING_PREFIX}{workspace_id}"), &json)?;
        }
        Ok(())
    }

    /// 소스를 검사하는 연결 키와 테이블 이름. SQLite 파일은 처음에 여기서 읽는다.
    /// 파일은 버전이 다를 때만 다시 읽는다: 행이 더해지면 구조가 아니라 버전이 바뀐다.
    fn checked_file(connection: &Connection, source: &DataSource) -> FileCheck {
        let SourceReference::LocalFile { path, .. } = &source.source_reference else { return FileCheck::Same };
        if !Path::new(path).exists() {
            return FileCheck::Changed(SourceSchemaChange { kind: "MISSING".to_string(), ..SourceSchemaChange::default() });
        }
        let Ok((version, _)) = Self::source_version_for(connection, source) else { return FileCheck::Unreadable };
        if version == source.metadata_cache.source_version {
            return FileCheck::Same;
        }
        let encoding = source.text_import.as_ref().map(|settings| settings.requested_encoding.clone()).unwrap_or_default();
        let Ok(detected) = detect_local_file_with_text_encoding(Path::new(path), encoding) else { return FileCheck::Unreadable };
        let now = detected.into_data_source(source.id.clone(), source.workspace_id.clone()).schema.fields;
        match compare_files(&source.schema.fields, &now, &source.format) {
            Some(change) => FileCheck::Changed(change),
            None => FileCheck::Same,
        }
    }

    fn checked_table(
        connection: &Connection,
        source: &DataSource,
        discovered: &mut BTreeMap<String, Option<BTreeMap<String, TableShape>>>,
    ) -> Result<Option<(String, String)>, String> {
        let SourceReference::DatabaseConnection { connection_reference_id, resource, .. } = &source.source_reference else { return Ok(None) };
        let relational = source.relational_metadata.as_ref();
        if source.adapter_type == "direct_queryable" {
            let Some(relational) = relational else { return Ok(None) };
            return Ok(Some((connection_reference_id.clone(), format!("{}.{}", relational.schema, relational.table))));
        }
        if source.provider == "ODBC" {
            let Some(resource) = resource.clone() else { return Ok(None) };
            return Ok(Some((odbc_key(connection_reference_id), resource)));
        }
        if source.provider != "SQLITE" {
            return Ok(None);
        }
        let Some(table) = relational.map(|item| item.table.clone()).or_else(|| resource.clone()) else { return Ok(None) };
        let key = format!("sqlite:{connection_reference_id}");
        if !discovered.contains_key(&key) {
            let shapes = Self::queryable_connection_locator(connection, connection_reference_id, "SQLITE")
                .ok()
                .and_then(|location| SqliteQueryableAdapter::open_read_only(Path::new(&location)).ok())
                .and_then(|adapter| adapter.discover_tables().ok())
                .map(table_shapes);
            discovered.insert(key.clone(), shapes);
        }
        Ok(Some((key, table)))
    }

    fn now_text(connection: &Connection) -> Result<String, String> {
        connection
            .query_row("SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')", [], |row| row.get(0))
            .map_err(|_| "Unable to read the clock.".to_string())
    }
}

fn odbc_key(connection_reference_id: &str) -> String {
    format!("{ODBC_KEY_PREFIX}{connection_reference_id}")
}

fn table_shapes(tables: Vec<QueryableTable>) -> BTreeMap<String, TableShape> {
    tables
        .into_iter()
        .map(|table| (table.name.clone(), TableShape {
            fields: table.fields,
            primary_key: table.relational_metadata.primary_key,
            foreign_keys: table.relational_metadata.foreign_keys,
        }))
        .collect()
}

/// 파일 필드에서 바뀐 것(아무것도 없으면 None). 타입은 파일이 선언하는 경우에만 센다.
fn compare_files(before: &[SourceField], now: &[SourceField], format: &str) -> Option<SourceSchemaChange> {
    let shape = |fields: &[SourceField]| TableShape {
        fields: fields
            .iter()
            .map(|field| SourceField { name: field.name.clone(), data_type: if format == "PARQUET" { field.data_type.clone() } else { String::new() } })
            .collect(),
        primary_key: Vec::new(),
        foreign_keys: Vec::new(),
    };
    let change = compare(&shape(before), Some(&shape(now)))?;
    Some(SourceSchemaChange { sampled: !FULLY_DECLARED_FORMATS.contains(&format), ..change })
}

/// 등록된 테이블과 현재 카탈로그 항목 사이에 바뀐 것(아무것도 없으면 None).
fn compare(before: &TableShape, now: Option<&TableShape>) -> Option<SourceSchemaChange> {
    let Some(now) = now else {
        return Some(SourceSchemaChange { kind: "MISSING".to_string(), ..SourceSchemaChange::default() });
    };
    let old: BTreeMap<&str, &str> = before.fields.iter().map(|field| (field.name.as_str(), field.data_type.as_str())).collect();
    let new: BTreeMap<&str, &str> = now.fields.iter().map(|field| (field.name.as_str(), field.data_type.as_str())).collect();
    let change = SourceSchemaChange {
        kind: "CHANGED".to_string(),
        added_columns: new.keys().filter(|name| !old.contains_key(*name)).map(|name| name.to_string()).collect(),
        removed_columns: old.keys().filter(|name| !new.contains_key(*name)).map(|name| name.to_string()).collect(),
        retyped_columns: old
            .iter()
            .filter(|(name, kind)| new.get(*name).is_some_and(|current| !current.eq_ignore_ascii_case(kind)))
            .map(|(name, _)| name.to_string())
            .collect(),
        keys_changed: before.primary_key != now.primary_key || !same_relationships(&before.foreign_keys, &now.foreign_keys),
        sampled: false,
    };
    let unchanged = change.added_columns.is_empty() && change.removed_columns.is_empty() && change.retyped_columns.is_empty() && !change.keys_changed;
    (!unchanged).then_some(change)
}

fn same_relationships(left: &[ForeignKeyMetadata], right: &[ForeignKeyMetadata]) -> bool {
    let key = |item: &ForeignKeyMetadata| (item.columns.clone(), item.referenced_table.to_lowercase(), item.referenced_columns.clone());
    left.iter().map(key).collect::<BTreeSet<_>>() == right.iter().map(key).collect::<BTreeSet<_>>()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::WorkspaceAccessModel;
    use uuid::Uuid;

    #[test]
    fn a_check_marks_changed_and_missing_tables_lists_new_ones_and_a_refresh_clears_the_mark() {
        let root = std::env::temp_dir().join(format!("aida-schema-check-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let file = root.join("shop.sqlite");
        {
            let db = Connection::open(&file).unwrap();
            db.execute_batch(
                "CREATE TABLE customers (id INTEGER PRIMARY KEY, region TEXT);
                 CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), amount REAL);
                 CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT);",
            )
            .unwrap();
        }
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Shop".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database.add_local_data_source(file.to_string_lossy().to_string()).unwrap();
        let id_of = |name: &str| state.data_sources.iter().find(|source| source.relational_metadata.as_ref().is_some_and(|item| item.table == name)).unwrap().id.clone();
        let (customers, orders, notes) = (id_of("customers"), id_of("orders"), id_of("notes"));

        let unchanged = database.check_selected(Vec::new()).unwrap();
        assert!(unchanged.schema_check.as_ref().unwrap().sources.is_empty(), "nothing changed yet");
        let unreachable = database.check_selected(vec![("pg-1".to_string(), Err("The database could not be reached.".to_string()))]).unwrap();
        assert_eq!(unreachable.schema_check.unwrap().unreachable, 1, "a connection that cannot be read is counted, not marked");
        {
            let db = Connection::open(&file).unwrap();
            db.execute_batch(
                "ALTER TABLE orders ADD COLUMN channel TEXT;
                 DROP TABLE notes;
                 CREATE TABLE refunds (id INTEGER PRIMARY KEY, order_id INTEGER);",
            )
            .unwrap();
        }
        let checked = database.check_selected(Vec::new()).unwrap();
        let check = checked.schema_check.unwrap();
        assert_eq!(check.sources.get(&orders).map(|change| (change.kind.as_str(), change.added_columns.clone())), Some(("CHANGED", vec!["channel".to_string()])));
        assert_eq!(check.sources.get(&notes).map(|change| change.kind.as_str()), Some("MISSING"));
        assert!(!check.sources.contains_key(&customers));
        assert_eq!(check.new_tables, vec!["refunds".to_string()]);

        // 검사는 재시작 뒤에도 남고, 바뀐 소스를 새로 고치면 그 표시만 지워진다.
        drop(database);
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let refreshed = reopened.refresh_source_metadata(orders.clone()).unwrap();
        let check = refreshed.schema_check.unwrap();
        assert!(!check.sources.contains_key(&orders));
        assert!(check.sources.contains_key(&notes), "the missing table stays marked");
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }

    impl AppDatabase {
        fn check_selected(&self, direct: Vec<(String, Result<Vec<DirectDatabaseTable>, String>)>) -> Result<crate::WorkspaceState, String> {
            let target = self.schema_check_target()?;
            self.apply_schema_check(&target.workspace_id, direct, Vec::new())
        }
    }

    fn project_with_file(name: &str, content: &str) -> (std::path::PathBuf, std::path::PathBuf, AppDatabase, String) {
        let root = std::env::temp_dir().join(format!("aida-schema-check-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let file = root.join(name);
        std::fs::write(&file, content).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Files".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database.add_local_data_source(file.to_string_lossy().to_string()).unwrap();
        let id = state.data_sources[0].id.clone();
        (root, file, database, id)
    }

    fn checked(database: &AppDatabase) -> SchemaCheck {
        database.check_selected(Vec::new()).unwrap().schema_check.unwrap()
    }

    #[test]
    fn rows_added_or_removed_are_not_a_change() {
        let (root, file, database, _) = project_with_file("orders.csv", "region,amount\nnorth,10\nsouth,20\n");
        std::fs::write(&file, "region,amount\nnorth,10\nsouth,20\neast,30\nwest,40\n").unwrap();
        assert!(checked(&database).sources.is_empty(), "more rows");
        std::fs::write(&file, "region,amount\nnorth,10\n").unwrap();
        assert!(checked(&database).sources.is_empty(), "fewer rows");
        std::fs::write(&file, "region,amount\nnorth,not a number\n").unwrap();
        assert!(checked(&database).sources.is_empty(), "other values, even of another kind");
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_files_columns_are_compared_by_name_and_a_refresh_clears_the_mark() {
        let (root, file, database, id) = project_with_file("orders.csv", "region,amount\nnorth,10\n");
        std::fs::write(&file, "region,channel,total\nnorth,web,10\n").unwrap();
        let check = checked(&database);
        let change = check.sources.get(&id).unwrap();
        assert_eq!(change.kind, "CHANGED");
        assert_eq!(change.added_columns, vec!["channel".to_string(), "total".to_string()]);
        assert_eq!(change.removed_columns, vec!["amount".to_string()]);
        assert!(!change.sampled, "a text file's header is the whole structure");
        let refreshed = database.refresh_source_metadata(id.clone()).unwrap();
        assert!(!refreshed.schema_check.unwrap().sources.contains_key(&id));
        assert!(checked(&database).sources.is_empty(), "the new structure is the registered one");
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_file_that_is_gone_is_missing_and_one_no_longer_readable_is_counted() {
        let (root, file, database, id) = project_with_file("events.jsonl", "{\"a\":1}\n{\"a\":2}\n");
        std::fs::remove_file(&file).unwrap();
        assert_eq!(checked(&database).sources.get(&id).map(|change| change.kind.clone()), Some("MISSING".to_string()));
        std::fs::write(&file, [0xff_u8, 0x00, 0xfe, 0x00, 0x01]).unwrap();
        let check = checked(&database);
        assert!(check.sources.is_empty());
        assert_eq!(check.unreachable, 1, "a file that cannot be read is counted, not called changed");
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn fields_read_from_a_sample_of_documents_are_marked_as_such() {
        let (root, file, database, id) = project_with_file("events.jsonl", "{\"a\":1}\n{\"a\":2}\n");
        std::fs::write(&file, "{\"a\":1,\"b\":2}\n").unwrap();
        let check = checked(&database);
        let change = check.sources.get(&id).unwrap();
        assert_eq!(change.added_columns, vec!["b".to_string()]);
        assert!(change.sampled);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_rotated_access_log_with_the_same_fields_is_not_a_change() {
        let line = "127.0.0.1 - - [10/Oct/2026:13:55:36 +0000] \"GET /a HTTP/1.1\" 200 2326\n";
        let (root, file, database, _) = project_with_file("access.log", &line.repeat(3));
        std::fs::write(&file, line).unwrap();
        assert!(checked(&database).sources.is_empty());
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn an_odbc_connection_is_checked_from_the_tables_it_shows() {
        let root = std::env::temp_dir().join(format!("aida-schema-check-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let file = root.join("catalog.sqlite");
        let tables_of = |statements: &str| {
            Connection::open(&file).unwrap().execute_batch(statements).unwrap();
            SqliteQueryableAdapter::open_read_only(&file).unwrap().discover_tables().unwrap()
        };
        let before = tables_of("CREATE TABLE orders (id INTEGER PRIMARY KEY, amount REAL); CREATE TABLE notes (id INTEGER PRIMARY KEY);");
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let workspace = database.create_workspace("Odbc".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap().selected_workspace_id.unwrap();
        let mut ids = BTreeMap::new();
        {
            let connection = database.lock().unwrap();
            for table in before.clone() {
                let id = Uuid::new_v4().to_string();
                ids.insert(table.name.clone(), id.clone());
                let source = AppDatabase::odbc_data_source_from_table(id, workspace.clone(), "dsn-1".to_string(), "Microsoft SQL Server", table, "odbc_queryable");
                AppDatabase::save_data_source(&connection, &source).unwrap();
            }
        }
        let key = odbc_key("dsn-1");
        let same = database.apply_schema_check(&workspace, Vec::new(), vec![(key.clone(), Ok(before))]).unwrap();
        assert!(same.schema_check.unwrap().sources.is_empty());

        let after = tables_of("ALTER TABLE orders ADD COLUMN channel TEXT; DROP TABLE notes; CREATE TABLE refunds (id INTEGER PRIMARY KEY);");
        let check = database.apply_schema_check(&workspace, Vec::new(), vec![(key.clone(), Ok(after))]).unwrap().schema_check.unwrap();
        assert_eq!(check.sources.get(&ids["orders"]).unwrap().added_columns, vec!["channel".to_string()]);
        assert_eq!(check.sources.get(&ids["notes"]).unwrap().kind, "MISSING");
        assert_eq!(check.new_tables, vec!["refunds".to_string()]);

        let failed = database.apply_schema_check(&workspace, Vec::new(), vec![(key, Err("unreachable".to_string()))]).unwrap().schema_check.unwrap();
        assert_eq!((failed.unreachable, failed.sources.len()), (1, 0), "a connection that cannot be read is counted, not marked");
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_check_stays_with_its_project_when_the_user_moves_on_and_it_finishes_last() {
        let root = std::env::temp_dir().join(format!("aida-schema-check-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let file_of = |name: &str| root.join(name);
        std::fs::write(file_of("a.csv"), "region,amount\nnorth,10\n").unwrap();
        std::fs::write(file_of("b.csv"), "region,amount\nnorth,10\n").unwrap();
        let project_a = database.create_workspace("A".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap().selected_workspace_id.unwrap();
        database.add_local_data_source(file_of("a.csv").to_string_lossy().to_string()).unwrap();
        let project_b = database.create_workspace("B".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap().selected_workspace_id.unwrap();
        let source_b = database.add_local_data_source(file_of("b.csv").to_string_lossy().to_string()).unwrap().data_sources[0].id.clone();
        std::fs::write(file_of("b.csv"), "region,total\nnorth,10\n").unwrap();

        database.select_workspace(project_a.clone()).unwrap();
        let slow = database.schema_check_target().unwrap();
        assert_eq!(slow.workspace_id, project_a);
        database.select_workspace(project_b.clone()).unwrap();
        let quick = database.schema_check_target().unwrap();
        assert_eq!(quick.workspace_id, project_b);

        // B의 검사가 먼저 끝나고, A의 검사는 나중에 바뀐 것 없이 연결 하나가 실패한 채 온다.
        database.apply_schema_check(&quick.workspace_id, Vec::new(), Vec::new()).unwrap();
        let late = database.apply_schema_check(&slow.workspace_id, vec![("pg-1".to_string(), Err("unreachable".to_string()))], Vec::new()).unwrap();
        assert_eq!(late.selected_workspace_id.as_deref(), Some(project_b.as_str()), "the answer shows the project on screen");
        let on_screen = late.schema_check.unwrap();
        assert!(on_screen.sources.contains_key(&source_b), "the late check did not wipe B's marks");
        assert_eq!(on_screen.unreachable, 0, "A's failed connection is not B's");

        let back = database.select_workspace(project_a.clone()).unwrap().schema_check.unwrap();
        assert_eq!((back.unreachable, back.sources.len()), (1, 0), "A keeps its own result");
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_check_of_a_project_deleted_meanwhile_keeps_nothing() {
        let (root, _file, database, _) = project_with_file("orders.csv", "region,amount\nnorth,10\n");
        let target = database.schema_check_target().unwrap();
        database.delete_workspace(target.workspace_id.clone()).unwrap();
        database.apply_schema_check(&target.workspace_id, Vec::new(), Vec::new()).unwrap();
        let connection = database.lock().unwrap();
        assert!(AppDatabase::schema_check_for(&connection, &target.workspace_id).unwrap().is_none());
        drop(connection);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn keys_relationships_and_types_count_as_changes() {
        let field = |name: &str| SourceField { name: name.to_string(), data_type: "integer".to_string() };
        let shape = |foreign: Vec<ForeignKeyMetadata>| TableShape { fields: vec![field("id"), field("customer_id")], primary_key: vec!["id".to_string()], foreign_keys: foreign };
        let relation = ForeignKeyMetadata { columns: vec!["customer_id".to_string()], referenced_table: "public.customers".to_string(), referenced_columns: vec!["id".to_string()] };
        assert_eq!(compare(&shape(vec![relation.clone()]), Some(&shape(vec![relation.clone()]))), None);
        assert!(compare(&shape(Vec::new()), Some(&shape(vec![relation]))).unwrap().keys_changed, "a new relationship is a change");
        let retyped = TableShape { fields: vec![field("id"), SourceField { name: "customer_id".to_string(), data_type: "text".to_string() }], ..shape(Vec::new()) };
        assert_eq!(compare(&shape(Vec::new()), Some(&retyped)).unwrap().retyped_columns, vec!["customer_id".to_string()]);
    }
}
