use rusqlite::Connection;

/// 예전 LOCATION 접근 모델을 migration하되, 예전 schema를
/// 저장 계층의 나머지에 드러내지 않는다. NOSQL 프로젝트가 생기기 전의 표는 CHECK 제약에 NOSQL이 없으므로
/// 같은 방법(새 표로 옮겨 담기)으로 제약만 넓힌다. 프로젝트의 id·이름·접근 모델·만든 시각은 그대로다.
pub(super) fn migrate_workspace_access_models(connection: &Connection) -> Result<(), String> {
    let workspace_table_sql: String = connection
        .query_row(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'workspaces'",
            [],
            |row| row.get(0),
        )
        .map_err(|error| format!("Unable to inspect the Workspace database schema: {error}"))?;
    let workspace_table_sql = workspace_table_sql.to_ascii_uppercase();
    if workspace_table_sql.contains("'FOLDER'")
        && workspace_table_sql.contains("'CLOUD'")
        && workspace_table_sql.contains("'NOSQL'")
        && !workspace_table_sql.contains("'LOCATION'")
    {
        return Ok(());
    }

    connection
        .execute_batch(
            "
            PRAGMA foreign_keys = OFF;
            BEGIN;
            CREATE TABLE workspaces_replacement (
                id TEXT PRIMARY KEY NOT NULL,
                name TEXT NOT NULL,
                access_model TEXT NOT NULL DEFAULT 'FILES' CHECK (access_model IN ('FILES', 'FOLDER', 'CLOUD', 'DATABASE', 'NOSQL')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO workspaces_replacement (id, name, access_model, created_at)
            SELECT
                workspace.id,
                workspace.name,
                CASE workspace.access_model
                    WHEN 'LOCATION' THEN CASE WHEN EXISTS (
                        SELECT 1
                        FROM data_sources
                        WHERE data_sources.workspace_id = workspace.id
                          AND data_sources.provider IN ('S3', 'GCS')
                    ) THEN 'CLOUD' ELSE 'FOLDER' END
                    WHEN 'FOLDER' THEN 'FOLDER'
                    WHEN 'CLOUD' THEN 'CLOUD'
                    WHEN 'DATABASE' THEN 'DATABASE'
                    WHEN 'NOSQL' THEN 'NOSQL'
                    ELSE 'FILES'
                END,
                workspace.created_at
            FROM workspaces AS workspace;
            DROP TABLE workspaces;
            ALTER TABLE workspaces_replacement RENAME TO workspaces;
            COMMIT;
            PRAGMA foreign_keys = ON;
            ",
        )
        .map_err(|error| format!("Unable to migrate Analysis Session access models: {error}"))
}

const MYSQL_TLS_MIGRATION_KEY: &str = "migration.mysql_required_tls_verify_ca";

/// MySQL/MariaDB `required`는 예전에는 인증서 체인을 검증했고 지금은
/// 암호화만 한다. 그 변경 전에 저장한 연결은 검증을 `verify_ca`로
/// 유지한다. 한 번 쓰는 표시는 그 뒤에 저장한 연결을 건드리지 않는다.
pub(super) fn preserve_saved_mysql_tls_verification(connection: &Connection) -> Result<(), String> {
    let failure = |_| "Unable to migrate saved database TLS settings.".to_string();
    let done: bool = connection
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM app_settings WHERE key = ?1)",
            [MYSQL_TLS_MIGRATION_KEY],
            |row| row.get(0),
        )
        .map_err(failure)?;
    if done {
        return Ok(());
    }
    let saved = {
        let mut statement = connection
            .prepare("SELECT id, locator FROM queryable_connections WHERE provider IN ('DIRECT_MYSQL', 'DIRECT_MARIADB')")
            .map_err(failure)?;
        let rows = statement
            .query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)))
            .map_err(failure)?;
        rows.collect::<Result<Vec<_>, _>>().map_err(failure)?
    };
    let transaction = connection.unchecked_transaction().map_err(failure)?;
    for (id, locator) in saved {
        let Ok(mut config) = serde_json::from_str::<serde_json::Value>(&locator) else {
            continue;
        };
        if config.get("sslMode").and_then(serde_json::Value::as_str) != Some("required") {
            continue;
        }
        config["sslMode"] = serde_json::Value::String("verify_ca".to_string());
        transaction
            .execute(
                "UPDATE queryable_connections SET locator = ?1 WHERE id = ?2",
                rusqlite::params![config.to_string(), id],
            )
            .map_err(failure)?;
    }
    transaction
        .execute(
            "INSERT INTO app_settings (key, value) VALUES (?1, 'done')",
            [MYSQL_TLS_MIGRATION_KEY],
        )
        .map_err(failure)?;
    transaction.commit().map_err(failure)
}

/// 개요, 관찰한 값, 실패 이유, 코드 대응, 코드 대응 결정을 기록하기 전에 저장한 초안은 그것이 없다(NULL). 관찰한 값이
/// 없는 소스는 다음에 초안이 돌 때 다시 관찰한다(새 모델 초안 없이). 결정이 없는 코드 대응은 결정 전으로 읽는다.
pub(super) fn add_metadata_draft_overview(connection: &Connection) -> Result<(), String> {
    let failure = |_| "Unable to migrate the metadata draft schema.".to_string();
    for column in ["overview", "observed_values_json", "observed_columns_json", "failure", "code_maps_json", "code_map_decisions_json",
                   "observed_time_ranges_json", "observed_fingerprint"] {
        let exists: bool = connection
            .query_row("SELECT EXISTS(SELECT 1 FROM pragma_table_info('metadata_drafts') WHERE name = ?1)", [column], |row| row.get(0))
            .map_err(failure)?;
        if !exists {
            connection.execute(&format!("ALTER TABLE metadata_drafts ADD COLUMN {column} TEXT"), []).map_err(failure)?;
        }
    }
    // 새로고침 횟수: 새로고침 전에 시작한 관찰이 늦게 끝나도 데이터 범위를 쓰지 못하게 한다. 이전 행은 0.
    let exists: bool = connection
        .query_row("SELECT EXISTS(SELECT 1 FROM pragma_table_info('metadata_drafts') WHERE name = 'observation_round')", [], |row| row.get(0))
        .map_err(failure)?;
    if !exists {
        connection
            .execute("ALTER TABLE metadata_drafts ADD COLUMN observation_round INTEGER NOT NULL DEFAULT 0", [])
            .map_err(failure)?;
    }
    Ok(())
}

/// 실패한 실행의 장부 행은 사용자가 본 오류와 실행의 단계별 초(`stageSeconds`)도 유지한다.
/// 그 전에 기록한 행은 없다(NULL).
pub(super) fn add_failed_run_details(connection: &Connection) -> Result<(), String> {
    let failure = |_| "Unable to migrate the GPT usage ledger.".to_string();
    for column in ["error_message", "stage_seconds_json"] {
        let exists: bool = connection
            .query_row("SELECT EXISTS(SELECT 1 FROM pragma_table_info('llm_usage_events') WHERE name = ?1)", [column], |row| row.get(0))
            .map_err(failure)?;
        if !exists {
            connection.execute(&format!("ALTER TABLE llm_usage_events ADD COLUMN {column} TEXT"), []).map_err(failure)?;
        }
    }
    Ok(())
}

/// 저장된 클라우드 계정(2026-12-23): 계정 표와 연결이 쓰는 계정(`queryable_connections.cloud_account_id`).
/// 덧붙이기만 한다(기존 행·열은 그대로). 예전 BigQuery 연결을 계정으로 옮기는 일은 열린 뒤 `migrate_cloud_connections_to_accounts`가 한다
/// (Windows 자격 증명 관리자를 읽어야 해서 schema 단계에서 하지 않는다).
pub(super) fn add_cloud_accounts(connection: &Connection) -> Result<(), String> {
    let failure = |_| "Unable to migrate the saved cloud accounts.".to_string();
    connection
        .execute_batch(
            "CREATE TABLE IF NOT EXISTS cloud_accounts (
                id TEXT PRIMARY KEY NOT NULL,
                provider TEXT NOT NULL,
                credential_kind TEXT NOT NULL,
                identity TEXT NOT NULL UNIQUE,
                account TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );",
        )
        .map_err(failure)?;
    let exists: bool = connection
        .query_row("SELECT EXISTS(SELECT 1 FROM pragma_table_info('queryable_connections') WHERE name = 'cloud_account_id')", [], |row| row.get(0))
        .map_err(failure)?;
    if !exists {
        connection.execute("ALTER TABLE queryable_connections ADD COLUMN cloud_account_id TEXT", []).map_err(failure)?;
    }
    Ok(())
}

/// GPT 사용량 장부는 메타데이터 초안 호출도 기록한다(`METADATA_DRAFT`, 분석 실행 없음).
/// SQLite는 CHECK 제약을 바꿀 수 없으므로, 그 전에 만든 장부는 모든 행을 유지한 채 다시 만든다.
pub(super) fn allow_metadata_draft_usage(connection: &Connection) -> Result<(), String> {
    let failure = |_| "Unable to migrate the GPT usage ledger schema.".to_string();
    let sql: String = connection
        .query_row("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'llm_usage_events'", [], |row| row.get(0))
        .map_err(failure)?;
    if sql.contains("'METADATA_DRAFT'") {
        return Ok(());
    }
    connection
        .execute_batch(
            "
            BEGIN;
            CREATE TABLE llm_usage_events_replacement (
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
                reasoning_tokens INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO llm_usage_events_replacement
                (id, created_at, workspace_id, analysis_run_id, provider, model, outcome, calls, attempts,
                 input_tokens, output_tokens, cached_input_tokens, reasoning_tokens)
            SELECT id, created_at, workspace_id, analysis_run_id, provider, model, outcome, calls, attempts,
                   input_tokens, output_tokens, cached_input_tokens, reasoning_tokens
            FROM llm_usage_events ORDER BY rowid;
            DROP TABLE llm_usage_events;
            ALTER TABLE llm_usage_events_replacement RENAME TO llm_usage_events;
            COMMIT;
            ",
        )
        .map_err(failure)
}

/// 로컬 폴더 프로젝트는 이제 Local 프로젝트다: 그 소스(폴더에서 찾은 파일)는 그대로다.
pub(super) fn merge_folder_projects_into_local(connection: &Connection) -> Result<(), String> {
    connection
        .execute("UPDATE workspaces SET access_model = 'FILES' WHERE access_model = 'FOLDER'", [])
        .map(|_| ())
        .map_err(|_| "Unable to migrate local folder projects.".to_string())
}

#[cfg(test)]
mod tests {
    use super::{add_failed_run_details, add_metadata_draft_overview, allow_metadata_draft_usage, merge_folder_projects_into_local, migrate_workspace_access_models, preserve_saved_mysql_tls_verification};
    use rusqlite::Connection;

    fn store(rows: &[(&str, &str, &str)]) -> Connection {
        let connection = Connection::open_in_memory().unwrap();
        connection
            .execute_batch(
                "CREATE TABLE app_settings (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL);
                 CREATE TABLE queryable_connections (id TEXT PRIMARY KEY NOT NULL, provider TEXT NOT NULL, locator TEXT NOT NULL);",
            )
            .unwrap();
        for (id, provider, locator) in rows {
            connection
                .execute("INSERT INTO queryable_connections VALUES (?1, ?2, ?3)", [id, provider, locator])
                .unwrap();
        }
        connection
    }

    fn mode(connection: &Connection, id: &str) -> String {
        let locator: String = connection
            .query_row("SELECT locator FROM queryable_connections WHERE id = ?1", [id], |row| row.get(0))
            .unwrap();
        serde_json::from_str::<serde_json::Value>(&locator).unwrap()["sslMode"].as_str().unwrap().to_string()
    }

    #[test]
    fn connections_saved_with_the_old_required_mode_keep_certificate_verification() {
        let saved = r#"{"host":"db","port":3306,"database":"a","username":"r","sslMode":"required"}"#;
        let connection = store(&[
            ("mysql", "DIRECT_MYSQL", saved),
            ("mariadb", "DIRECT_MARIADB", saved),
            ("mysql-off", "DIRECT_MYSQL", &saved.replace("required", "disabled")),
            ("postgres", "DIRECT_POSTGRESQL", &saved.replace("required", "require")),
            ("sqlserver", "DIRECT_SQLSERVER", saved),
        ]);
        preserve_saved_mysql_tls_verification(&connection).unwrap();
        assert_eq!(mode(&connection, "mysql"), "verify_ca");
        assert_eq!(mode(&connection, "mariadb"), "verify_ca");
        assert_eq!(mode(&connection, "mysql-off"), "disabled");
        assert_eq!(mode(&connection, "postgres"), "require");
        assert_eq!(mode(&connection, "sqlserver"), "required");

        // migration 뒤에 저장한 연결은 새로운 암호화 전용 `required`를 뜻한다.
        connection
            .execute("INSERT INTO queryable_connections VALUES ('new', 'DIRECT_MYSQL', ?1)", [saved])
            .unwrap();
        preserve_saved_mysql_tls_verification(&connection).unwrap();
        assert_eq!(mode(&connection, "new"), "required");
    }

    /// 코드 대응을 유지하기 전에 기록한 초안은 컬럼(NULL)을 얻고 행을 유지한다.
    #[test]
    fn old_drafts_gain_the_code_maps_column_and_keep_their_rows() {
        let connection = Connection::open_in_memory().unwrap();
        connection
            .execute_batch(
                "CREATE TABLE metadata_drafts (source_id TEXT PRIMARY KEY NOT NULL, structure_fingerprint TEXT NOT NULL,
                     overview TEXT, observed_values_json TEXT, observed_columns_json TEXT, failure TEXT,
                     drafted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                 INSERT INTO metadata_drafts (source_id, structure_fingerprint, overview) VALUES ('s', 'fp', '주문 기록');",
            )
            .unwrap();
        add_metadata_draft_overview(&connection).unwrap();
        add_metadata_draft_overview(&connection).unwrap(); // 두 번째 시작은 아무것도 바꾸지 않는다
        let kept: (String, Option<String>, i64) = connection
            .query_row("SELECT overview, code_maps_json, observation_round FROM metadata_drafts WHERE source_id = 's'", [], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })
            .unwrap();
        assert_eq!(kept, ("주문 기록".to_string(), None, 0), "an old row starts at round 0");
    }

    /// 실패한 실행이 오류와 단계별 초를 유지하기 전의 장부는 두 컬럼을 얻고 행을 유지한다.
    #[test]
    fn an_old_usage_ledger_gains_failed_run_details_and_keeps_its_rows() {
        let connection = Connection::open_in_memory().unwrap();
        connection
            .execute_batch(
                "CREATE TABLE llm_usage_events (id TEXT PRIMARY KEY NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                     workspace_id TEXT, analysis_run_id TEXT, provider TEXT NOT NULL, model TEXT NOT NULL,
                     outcome TEXT NOT NULL CHECK (outcome IN ('PLANNED', 'NO_MATCHING_DATA', 'FAILED', 'METADATA_DRAFT')), calls INTEGER NOT NULL,
                     attempts INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
                     cached_input_tokens INTEGER NOT NULL DEFAULT 0, reasoning_tokens INTEGER NOT NULL DEFAULT 0);
                 INSERT INTO llm_usage_events (id, provider, model, outcome, calls, attempts, input_tokens, output_tokens)
                 VALUES ('old', 'OPENAI', 'gpt-6-luna', 'FAILED', 2, 2, 500, 40);",
            )
            .unwrap();
        add_failed_run_details(&connection).unwrap();
        add_failed_run_details(&connection).unwrap(); // 두 번째 시작은 아무것도 바꾸지 않는다
        let kept: (i64, Option<String>, Option<String>) = connection
            .query_row("SELECT input_tokens, error_message, stage_seconds_json FROM llm_usage_events WHERE id = 'old'", [], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })
            .unwrap();
        assert_eq!(kept, (500, None, None));
    }

    #[test]
    fn an_old_usage_ledger_accepts_draft_usage_and_keeps_its_rows() {
        let connection = Connection::open_in_memory().unwrap();
        connection
            .execute_batch(
                "CREATE TABLE llm_usage_events (id TEXT PRIMARY KEY NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                     workspace_id TEXT, analysis_run_id TEXT, provider TEXT NOT NULL, model TEXT NOT NULL,
                     outcome TEXT NOT NULL CHECK (outcome IN ('PLANNED', 'NO_MATCHING_DATA', 'FAILED')), calls INTEGER NOT NULL,
                     attempts INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
                     cached_input_tokens INTEGER NOT NULL DEFAULT 0, reasoning_tokens INTEGER NOT NULL DEFAULT 0);
                 INSERT INTO llm_usage_events (id, created_at, workspace_id, analysis_run_id, provider, model, outcome, calls, attempts,
                     input_tokens, output_tokens, cached_input_tokens, reasoning_tokens)
                 VALUES ('old', '2026-10-01 10:00:00', 'w', 'run', 'OPENAI', 'gpt-6-luna', 'PLANNED', 2, 2, 500, 40, 100, 10);",
            )
            .unwrap();
        allow_metadata_draft_usage(&connection).unwrap();
        allow_metadata_draft_usage(&connection).unwrap(); // 두 번째 시작은 아무것도 바꾸지 않는다
        connection
            .execute("INSERT INTO llm_usage_events (id, provider, model, outcome, calls, attempts, input_tokens, output_tokens) VALUES ('d', 'OPENAI', 'gpt-6-luna', 'METADATA_DRAFT', 1, 1, 900, 120)", [])
            .unwrap();
        let rows: Vec<(String, String, String, i64)> = connection
            .prepare("SELECT id, created_at, outcome, cached_input_tokens FROM llm_usage_events ORDER BY rowid").unwrap()
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))).unwrap()
            .collect::<Result<_, _>>().unwrap();
        assert_eq!(rows[0], ("old".to_string(), "2026-10-01 10:00:00".to_string(), "PLANNED".to_string(), 100));
        assert_eq!(rows[1].2, "METADATA_DRAFT");
        assert!(connection.execute("INSERT INTO llm_usage_events (id, provider, model, outcome, calls, attempts, input_tokens, output_tokens) VALUES ('x', 'OPENAI', 'm', 'OTHER', 1, 1, 1, 1)", []).is_err());
    }

    /// NOSQL 프로젝트 전의 표: 제약만 넓히고 프로젝트와 그 아래 데이터(외래 키 ON DELETE CASCADE)는 그대로 둔다.
    #[test]
    fn the_access_model_check_widens_to_nosql_without_losing_projects_or_their_data() {
        let connection = Connection::open_in_memory().unwrap();
        connection
            .execute_batch(
                "PRAGMA foreign_keys = ON;
                 CREATE TABLE workspaces (id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL,
                     access_model TEXT NOT NULL DEFAULT 'FILES' CHECK (access_model IN ('FILES', 'FOLDER', 'CLOUD', 'DATABASE')),
                     created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                 CREATE TABLE data_sources (id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE, provider TEXT);
                 INSERT INTO workspaces VALUES ('d', 'Sales', 'DATABASE', '2026-10-01'), ('c', 'Cloud', 'CLOUD', '2026-10-02'), ('l', 'Files', 'FILES', '2026-10-03');
                 INSERT INTO data_sources VALUES ('s1', 'd', 'POSTGRESQL'), ('s2', 'c', 'BIGQUERY'), ('s3', 'l', 'LOCAL_FILESYSTEM');",
            )
            .unwrap();
        assert!(connection.execute("INSERT INTO workspaces (id, name, access_model) VALUES ('n', 'Docs', 'NOSQL')", []).is_err());
        migrate_workspace_access_models(&connection).unwrap();
        migrate_workspace_access_models(&connection).unwrap(); // 두 번째 시작은 아무것도 바꾸지 않는다
        connection.execute("INSERT INTO workspaces (id, name, access_model) VALUES ('n', 'Docs', 'NOSQL')", []).unwrap();
        let projects: Vec<(String, String, String, String)> = connection
            .prepare("SELECT id, name, access_model, created_at FROM workspaces WHERE id <> 'n' ORDER BY id").unwrap()
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))).unwrap()
            .collect::<Result<_, _>>().unwrap();
        assert_eq!(projects, vec![
            ("c".into(), "Cloud".into(), "CLOUD".into(), "2026-10-02".into()),
            ("d".into(), "Sales".into(), "DATABASE".into(), "2026-10-01".into()),
            ("l".into(), "Files".into(), "FILES".into(), "2026-10-03".into()),
        ]);
        let sources: i64 = connection.query_row("SELECT COUNT(*) FROM data_sources", [], |row| row.get(0)).unwrap();
        assert_eq!(sources, 3, "rebuilding the table does not cascade into its data");
        assert!(connection.execute("INSERT INTO workspaces (id, name, access_model) VALUES ('x', 'Bad', 'OTHER')", []).is_err());
        connection.execute("DELETE FROM workspaces WHERE id = 'd'", []).unwrap();
        let left: i64 = connection.query_row("SELECT COUNT(*) FROM data_sources", [], |row| row.get(0)).unwrap();
        assert_eq!(left, 2, "the foreign key still cascades after the rebuild");
    }

    #[test]
    fn folder_projects_become_local_projects_and_keep_their_sources() {
        let connection = Connection::open_in_memory().unwrap();
        connection
            .execute_batch(
                "CREATE TABLE workspaces (id TEXT PRIMARY KEY, access_model TEXT NOT NULL);
                 CREATE TABLE data_sources (id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL);
                 INSERT INTO workspaces VALUES ('f', 'FOLDER'), ('d', 'DATABASE'), ('l', 'FILES');
                 INSERT INTO data_sources VALUES ('s1', 'f'), ('s2', 'f');",
            )
            .unwrap();
        merge_folder_projects_into_local(&connection).unwrap();
        let models: Vec<(String, String)> = connection
            .prepare("SELECT id, access_model FROM workspaces ORDER BY id").unwrap()
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?))).unwrap()
            .collect::<Result<_, _>>().unwrap();
        assert_eq!(models, vec![("d".into(), "DATABASE".into()), ("f".into(), "FILES".into()), ("l".into(), "FILES".into())]);
        let kept: i64 = connection.query_row("SELECT COUNT(*) FROM data_sources WHERE workspace_id = 'f'", [], |row| row.get(0)).unwrap();
        assert_eq!(kept, 2);
    }
}
