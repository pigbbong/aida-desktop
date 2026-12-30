mod detection;
mod event_log;
mod model;
mod preview;
mod relational;
mod text_import;
use detection::local_file_io_error;
pub use detection::{
    detect_local_file, detect_local_file_with_text_encoding, provider_for_remote_uri,
    remote_object_data_source, LocalFileDetector,
};
pub use model::*;
pub use preview::{preview_source_page, search_local_event_source};
pub use relational::*;
use text_import::{decode_text, resolve_text_encoding, split_delimited};

const MAX_TEXT_PROBE_BYTES: usize = 256 * 1024;
const MAX_PREVIEW_ROWS: usize = 100;
const MAX_JSON_PREVIEW_BYTES: u64 = 8 * 1024 * 1024;
const MAX_UTF16_PREVIEW_BYTES: u64 = 8 * 1024 * 1024;

struct MetadataAdapter {
    adapter_type: &'static str,
}

impl SourceAdapter for MetadataAdapter {
    fn adapter_type(&self) -> &str {
        self.adapter_type
    }

    fn profile(&self, source: &DataSource) -> Result<AnalysisSourceMetadata, String> {
        if source.adapter_type != self.adapter_type() {
            return Err("The DataSource does not match its registered adapter.".to_string());
        }
        Ok(AnalysisSourceMetadata {
            source_id: source.id.clone(),
            source_kind: source.source_kind.clone(),
            provider: source.provider.clone(),
            format: source.format.clone(),
            modality: source.modality.clone(),
            freshness: analysis_freshness(source),
            capabilities: analysis_capabilities(source),
            schema: source.schema.clone(),
            relational_metadata: source.relational_metadata.clone(),
            column_metadata: source.column_metadata.clone(),
            display_name: local_file_name(source),
        })
    }
}

/// 로컬 파일 소스의 파일 이름(`orders.csv`), 폴더 없이.
fn local_file_name(source: &DataSource) -> Option<String> {
    match &source.source_reference {
        SourceReference::LocalFile { path, .. } if source.source_kind == "LOCAL_FILE" => std::path::Path::new(path)
            .file_name()
            .and_then(|name| name.to_str())
            .map(str::to_string),
        _ => None,
    }
}

/// 분석에 제공하는 capability. 실행기가 시간 값을 버킷으로 묶을 수 있는 모든 소스가
/// 여기서 `TIMESERIES`를 얻는다(저장 상태가 아니므로 예전에 저장한 소스도 다시 추가하지 않고 동작한다):
/// 로컬 파일(DuckDB), 로컬 SQLite 파일, 인증된 direct RDB dialect, 그리고 DBMS가 그 dialect 중
/// 하나에 대응하는 ODBC 소스(`odbc_dialect`, sidecar가 받는 것과 같은 키).
fn analysis_capabilities(source: &DataSource) -> Vec<String> {
    let mut capabilities = source.capabilities.clone();
    // 평평한 JSON / JSON Lines 기록은 테이블과 같은 컬럼으로 읽히므로(DuckDB
    // read_json_auto) 테이블 연산을 받는다. 중첩 기록은 문서 연산을
    // 유지한다: 그 `a.b` 경로는 실행되는 relation의 컬럼이 아니다.
    if flat_json_records(source) {
        for item in ["AGGREGATE", "GROUP_BY", "JOIN", "TIME_FILTER"] {
            if !capabilities.iter().any(|existing| existing == item) {
                capabilities.push(item.to_string());
            }
        }
    }
    let database = source.source_kind == "DATABASE_CONNECTION";
    let buckets_time = match source.provider.as_str() {
        "POSTGRESQL" | "SQLSERVER" | "MYSQL" | "MARIADB" | "BIGQUERY" | "SQLITE" => database,
        "ODBC" => database && odbc_dialect(source).is_some(),
        // 이벤트 로그는 자기 시간 처리를 유지하고, 표 형태 로컬 파일은 DuckDB를 거친다.
        _ => source.source_kind == "LOCAL_FILE" && source.modality != "EVENT_LOG",
    };
    if buckets_time
        && capabilities.iter().any(|item| item == "GROUP_BY")
        && !capabilities.iter().any(|item| item == "TIMESERIES")
    {
        capabilities.push("TIMESERIES".to_string());
    }
    capabilities
}

/// 발견 시 저장한 DBMS 이름에서 얻은 ODBC 소스의 SQL dialect. sidecar는 이 키를 받아 실행한다.
/// 연결할 때 사용자가 고른 DBMS로 확인하므로 새 소스는 항상 dialect가 있다. None은 DBMS를 모르는 예전 소스이고,
/// 분석하지 않는다(`analysis_runtime_source`가 다시 연결하라고 안내한다).
pub(crate) fn odbc_dialect(source: &DataSource) -> Option<&'static str> {
    let database_management_system = source
        .semantic_metadata
        .iter()
        .find(|entry| {
            !matches!(
                entry.as_str(),
                "RELATIONAL" | "READ_ONLY" | "ODBC" | "SQLITE"
            )
        })
        .map(String::as_str)
        .unwrap_or_default();
    dialect_of_dbms_name(database_management_system)
}

/// ODBC 드라이버가 알려 준 DBMS 이름(`SQL_DBMS_NAME`, MySQL 계열은 `VERSION()`을 덧붙인 것)의 dialect.
/// 연결할 때 사용자가 고른 DBMS와 대조할 때와 저장된 소스의 dialect를 정할 때 같은 규칙을 쓴다.
pub(crate) fn dialect_of_dbms_name(name: &str) -> Option<&'static str> {
    let database_management_system = name.to_ascii_lowercase();
    if database_management_system.contains("sql server")
        || database_management_system.contains("azure sql")
    {
        Some("sqlserver")
    } else if database_management_system.contains("postgres") {
        Some("postgresql")
    } else if database_management_system.contains("mariadb") {
        Some("mariadb")
    } else if database_management_system.contains("mysql") {
        Some("mysql")
    } else {
        None
    }
}

/// 기록이 스칼라 필드만 담는 로컬 JSON 또는 JSON Lines 문서(이벤트 로그 아님):
/// 객체나 배열 값이 없고 중첩된 `parent.child` 경로도 없다.
fn flat_json_records(source: &DataSource) -> bool {
    let fields = &source.schema.fields;
    source.source_kind == "LOCAL_FILE"
        && matches!(source.format.as_str(), "JSON" | "JSONL")
        && source.modality == "SEMI_STRUCTURED"
        && !fields.is_empty()
        && fields.iter().all(|field| {
            !matches!(field.data_type.as_str(), "OBJECT" | "ARRAY")
                && !fields.iter().any(|other| other.name.starts_with(&format!("{}.", field.name)))
        })
}

/// 분석이 소스의 시간을 다루는 방식: 사용자가 고른 갱신 방식, 없으면 소스의 성격.
/// LIVE 데이터는 계속 기록이 들어오므로(로그) 상대 시간을 지금 기준으로 읽는다.
fn analysis_freshness(source: &DataSource) -> String {
    match source.update_mode {
        DataSourceUpdateMode::Static => "STATIC".to_string(),
        DataSourceUpdateMode::EventStream => "LIVE".to_string(),
        DataSourceUpdateMode::Auto if source.modality == "EVENT_LOG" => "LIVE".to_string(),
        DataSourceUpdateMode::Auto => source.freshness.clone(),
    }
}

pub fn profile_source(source: &DataSource) -> Result<AnalysisSourceMetadata, String> {
    let adapter = match source.adapter_type.as_str() {
        "delimited_metadata" => MetadataAdapter {
            adapter_type: "delimited_metadata",
        },
        "structured_metadata" => MetadataAdapter {
            adapter_type: "structured_metadata",
        },
        "structured_event_log" => MetadataAdapter {
            adapter_type: "structured_event_log",
        },
        "delimited_event_log" => MetadataAdapter {
            adapter_type: "delimited_event_log",
        },
        "access_log" => MetadataAdapter {
            adapter_type: "access_log",
        },
        "sqlite_event_log" => MetadataAdapter {
            adapter_type: "sqlite_event_log",
        },
        "parquet_metadata" => MetadataAdapter {
            adapter_type: "parquet_metadata",
        },
        "sqlite_queryable" => MetadataAdapter {
            adapter_type: "sqlite_queryable",
        },
        "odbc_queryable" => MetadataAdapter {
            adapter_type: "odbc_queryable",
        },
        "direct_queryable" => MetadataAdapter {
            adapter_type: "direct_queryable",
        },
        "document_collection" => MetadataAdapter {
            adapter_type: "document_collection",
        },
        "remote_metadata" => MetadataAdapter {
            adapter_type: "remote_metadata",
        },
        _ => return Err("No adapter is registered for this DataSource.".to_string()),
    };
    adapter.profile(source)
}

pub fn event_field_bindings(source: &DataSource) -> Vec<EventFieldBinding> {
    event_log::bindings_from_semantic_metadata(&source.semantic_metadata)
}

pub fn classify_event_fields(fields: &[SourceField]) -> Option<Vec<EventFieldBinding>> {
    event_log::classify_fields(fields).map(|classification| classification.bindings)
}

pub fn event_log_capabilities() -> Vec<String> {
    event_log::capabilities()
        .into_iter()
        .map(str::to_string)
        .collect()
}

pub fn validate_event_field_bindings(
    fields: &[SourceField],
    bindings: &[EventFieldBinding],
) -> Result<Vec<EventFieldBinding>, String> {
    event_log::validate_bindings(fields, bindings)
}

pub fn semantic_metadata_with_event_bindings(
    metadata: &[String],
    bindings: &[EventFieldBinding],
) -> Vec<String> {
    event_log::with_event_bindings(metadata, bindings)
}

pub(crate) fn normalized_event_query(
    query: &EventQuery,
) -> Result<event_log::NormalizedEventQuery, String> {
    event_log::validate_query(query)
}

#[cfg(test)]
mod tests {
    use super::{analysis_capabilities, analysis_freshness, odbc_dialect, profile_source, DataSource, DataSourceUpdateMode, SourceField, SourceReference};

    fn source(provider: &str, source_kind: &str, capabilities: &[&str]) -> DataSource {
        serde_json::from_value(serde_json::json!({
            "id": "source-1",
            "workspaceId": "workspace-1",
            "displayName": "orders",
            "sourceKind": source_kind,
            "provider": provider,
            "format": provider,
            "modality": "QUERYABLE_RELATIONAL",
            "freshness": "REMOTE",
            "schema": {"structureKind": "RELATIONAL_TABLE", "fields": []},
            "relationalMetadata": null,
            "semanticMetadata": [],
            "columnMetadata": [],
            "capabilities": capabilities,
            "sourceReference": {"kind": "LOCAL_FILE", "path": "orders"},
            "adapterType": "metadata",
            "detection": {"method": "catalog_discovery", "detail": ""},
            "createdAt": "2026-10-21T00:00:00Z"
        }))
        .expect("test DataSource")
    }

    #[test]
    fn the_update_mode_the_user_chose_decides_how_time_is_read_and_a_log_is_live_by_default() {
        let mut log = source("LOCAL_FILESYSTEM", "LOCAL_FILE", &[]);
        log.modality = "EVENT_LOG".to_string();
        log.freshness = "STATIC".to_string();
        log.update_mode = DataSourceUpdateMode::Auto;
        assert_eq!(analysis_freshness(&log), "LIVE");
        log.update_mode = DataSourceUpdateMode::Static;
        assert_eq!(analysis_freshness(&log), "STATIC");

        let mut file = source("LOCAL_FILESYSTEM", "LOCAL_FILE", &[]);
        file.modality = "TABULAR".to_string();
        file.freshness = "STATIC".to_string();
        file.update_mode = DataSourceUpdateMode::Auto;
        assert_eq!(analysis_freshness(&file), "STATIC");
        file.update_mode = DataSourceUpdateMode::EventStream;
        assert_eq!(analysis_freshness(&file), "LIVE");
    }

    #[test]
    fn certified_rdb_sources_gain_timeseries_without_changing_stored_capabilities() {
        let stored = ["FILTER", "GROUP_BY", "AGGREGATE"];
        for provider in ["POSTGRESQL", "SQLSERVER", "MYSQL", "MARIADB"] {
            let item = source(provider, "DATABASE_CONNECTION", &stored);
            assert!(analysis_capabilities(&item).contains(&"TIMESERIES".to_string()), "{provider}");
            assert_eq!(item.capabilities.len(), stored.len(), "stored state is unchanged");
        }
    }

    /// 회귀: direct RDB 소스는 이 adapter 타입으로 저장되며, 등록돼 있지 않으면
    /// 소스 저장이나 분석 메타데이터 구성이 실패한다.
    #[test]
    fn direct_database_sources_profile_into_analysis_metadata_with_time_bucketing() {
        let mut item = source("POSTGRESQL", "DATABASE_CONNECTION", &["FILTER", "GROUP_BY", "AGGREGATE"]);
        item.adapter_type = "direct_queryable".to_string();
        let metadata = profile_source(&item).expect("direct_queryable adapter is registered");
        assert!(metadata.capabilities.contains(&"TIMESERIES".to_string()));
    }

    /// `tests/fixtures/contracts/analysis-source-name.json`을 sidecar 테스트와 공유한다.
    #[test]
    fn a_local_file_is_named_by_its_file_name_only() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../tests/fixtures/contracts/analysis-source-name.json")).unwrap();
        let path = fixture["localFile"]["path"].as_str().unwrap();
        let mut file = source("LOCAL_FILESYSTEM", "LOCAL_FILE", &["FILTER"]);
        file.adapter_type = "delimited_metadata".to_string();
        file.source_reference = SourceReference::LocalFile {
            path: path.to_string(),
            folder_scope_id: None,
            folder_root_name: None,
            folder_relative_path: None,
        };
        let metadata = serde_json::to_value(profile_source(&file).unwrap()).unwrap();
        assert_eq!(metadata["displayName"], fixture["localFile"]["displayName"]);
        assert!(!metadata.to_string().contains("analyst"), "no folder or path reaches the planner");

        let mut table = source("SQLITE", "DATABASE_CONNECTION", &["FILTER"]);
        table.adapter_type = "sqlite_queryable".to_string();
        let metadata = serde_json::to_value(profile_source(&table).unwrap()).unwrap();
        assert!(metadata.get("displayName").is_none(), "tables are named by their relational metadata");
    }

    #[test]
    fn flat_json_records_gain_table_operations_but_nested_documents_do_not() {
        let document = |format: &str, fields: &[(&str, &str)]| {
            let mut item = source("LOCAL_FILESYSTEM", "LOCAL_FILE", &["FILTER", "PROJECT", "SEARCH", "PATTERN_SEARCH"]);
            item.format = format.to_string();
            item.modality = "SEMI_STRUCTURED".to_string();
            item.schema.fields = fields
                .iter()
                .map(|(name, data_type)| SourceField { name: name.to_string(), data_type: data_type.to_string() })
                .collect();
            item
        };
        let flat = [("dt", "STRING"), ("med", "STRING"), ("cost", "NUMBER"), ("note", "UNKNOWN")];
        for format in ["JSON", "JSONL"] {
            let item = document(format, &flat);
            let capabilities = analysis_capabilities(&item);
            for expected in ["AGGREGATE", "GROUP_BY", "JOIN", "TIME_FILTER", "TIMESERIES", "SEARCH"] {
                assert!(capabilities.contains(&expected.to_string()), "{format} {expected}");
            }
            assert_eq!(item.capabilities.len(), 4, "stored state is unchanged");
        }
        for nested in [
            document("JSON", &[("order", "OBJECT"), ("order.amount", "NUMBER")]),
            document("JSON", &[("id", "STRING"), ("tags", "ARRAY")]),
            document("JSONL", &[("payload", "UNKNOWN"), ("payload.kind", "STRING")]),
        ] {
            assert!(!analysis_capabilities(&nested).contains(&"GROUP_BY".to_string()));
        }
        let mut log = document("JSONL", &flat);
        log.modality = "EVENT_LOG".to_string();
        assert!(!analysis_capabilities(&log).contains(&"GROUP_BY".to_string()), "event logs keep their own operations");
    }

    /// 회귀(리뷰 PG-02): 섞인 값으로 타입을 정한 필드가 배열이나 객체를 담았다는 사실을
    /// 발견한 파일부터 분석 연산까지 숨기면 안 된다.
    #[test]
    fn detected_json_with_any_nested_value_keeps_document_operations() {
        let folder = std::env::temp_dir().join(format!("aida-flat-json-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&folder).unwrap();
        let cases = [
            ("null-then-array.json", r#"[{"id": 1, "tags": null}, {"id": 2, "tags": ["a"]}]"#, false),
            ("array-then-null.json", r#"[{"id": 1, "tags": ["a"]}, {"id": 2, "tags": null}]"#, false),
            ("null-then-empty-object.json", r#"[{"id": 1, "meta": null}, {"id": 2, "meta": {}}]"#, false),
            ("empty-object-then-null.jsonl", "{\"id\": 1, \"meta\": {}}\n{\"id\": 2, \"meta\": null}\n", false),
            ("text-then-array.jsonl", "{\"id\": 1, \"tags\": \"a\"}\n{\"id\": 2, \"tags\": [\"a\"]}\n", false),
            ("null-then-text.json", r#"[{"id": 1, "note": null}, {"id": 2, "note": "x"}]"#, true),
        ];
        for (name, content, flat) in cases {
            let path = folder.join(name);
            std::fs::write(&path, content).unwrap();
            let source = super::detect_local_file(&path).unwrap().into_data_source("source".to_string(), "workspace".to_string());
            assert_eq!(analysis_capabilities(&source).contains(&"GROUP_BY".to_string()), flat, "{name}");
        }
        std::fs::remove_dir_all(&folder).unwrap();
    }

    #[test]
    fn time_bucketing_follows_what_the_executor_can_bucket() {
        let sqlite = source("SQLITE", "DATABASE_CONNECTION", &["FILTER", "GROUP_BY", "AGGREGATE"]);
        assert!(analysis_capabilities(&sqlite).contains(&"TIMESERIES".to_string()), "local SQLite files bucket with strftime");
        for (dbms, buckets) in [("PostgreSQL", true), ("Microsoft SQL Server", true), ("MySQL", true), ("MariaDB", true), ("Oracle", false), ("", false)] {
            let mut odbc = source("ODBC", "DATABASE_CONNECTION", &["FILTER", "GROUP_BY", "AGGREGATE"]);
            odbc.semantic_metadata = vec!["RELATIONAL".to_string(), "READ_ONLY".to_string(), "ODBC".to_string(), dbms.to_string()];
            assert_eq!(analysis_capabilities(&odbc).contains(&"TIMESERIES".to_string()), buckets, "{dbms}");
            assert_eq!(odbc_dialect(&odbc).is_some(), buckets, "the capability and the dialect sent to the sidecar agree: {dbms}");
        }
    }

    #[test]
    fn local_files_gain_time_bucketing_but_event_logs_and_odbc_without_a_known_dbms_do_not() {
        let mut file = source("LOCAL_FILESYSTEM", "LOCAL_FILE", &["FILTER", "GROUP_BY", "AGGREGATE"]);
        file.modality = "TABULAR".to_string();
        assert!(analysis_capabilities(&file).contains(&"TIMESERIES".to_string()));
        assert_eq!(file.capabilities.len(), 3, "stored state is unchanged");
        let mut log = file.clone();
        log.modality = "EVENT_LOG".to_string();
        assert!(!analysis_capabilities(&log).contains(&"TIMESERIES".to_string()));
        let no_grouping = source("LOCAL_FILESYSTEM", "LOCAL_FILE", &["FILTER", "PROJECT"]);
        assert!(!analysis_capabilities(&no_grouping).contains(&"TIMESERIES".to_string()));
        let unknown_odbc = source("ODBC", "DATABASE_CONNECTION", &["FILTER", "GROUP_BY", "AGGREGATE"]);
        assert!(!analysis_capabilities(&unknown_odbc).contains(&"TIMESERIES".to_string()), "an ODBC source without a known DBMS");
    }
}
