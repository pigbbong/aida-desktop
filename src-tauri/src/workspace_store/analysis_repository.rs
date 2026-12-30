use crate::data_source::{odbc_dialect, profile_source, DataSource, SourceReference};
use crate::{AnalysisPlanRecord, AnalysisResultRecord, WorkspaceState};
use rusqlite::{params, Connection, OptionalExtension};
use uuid::Uuid;

use super::AppDatabase;

/// 이전 차례에 싣는 저장 결과의 최대 행 수(sidecar `follow_up.MAX_RESULT_ROWS`와 같다). 더 많으면 결과는 싣지 않는다.
const PREVIOUS_RESULT_ROWS: usize = 100;
/// 이전 차례 결과 하나의 최대 직렬화 크기. 긴 셀(최대 4,096자) 결과 셋이 분석 요청(sidecar 입력 상한 8MB)을 키우지 않게 한다.
const PREVIOUS_RESULT_BYTES: usize = 64 * 1024;
/// 이전 대화로 싣는 항목 상한: 세 차례, 한 메시지의 여러 질문은 질문마다 한 항목(sidecar `follow_up.MAX_TURNS`와 같다).
const PREVIOUS_TURN_ITEMS: usize = 9;

/// 저장한 답 하나에 싣는 데이터 이름과 기간 기록의 상한.
const MAX_SAVED_ANSWER_DATA: usize = 8;
const MAX_SAVED_ANSWER_PERIODS: usize = 2;

impl AppDatabase {
    #[cfg(target_os = "windows")]
    pub fn direct_database_preview_request(
        &self,
        source_id: String,
        page: u64,
    ) -> Result<Option<serde_json::Value>, String> {
        let workspace_id = {
            let connection = self.lock()?;
            Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?
        };
        self.direct_database_preview_request_in(&workspace_id, source_id, page)
    }

    /// 지금 어느 프로젝트가 선택됐든, 주어진 프로젝트 소스의 미리 보기 요청.
    fn direct_database_preview_request_in(
        &self,
        workspace_id: &str,
        source_id: String,
        page: u64,
    ) -> Result<Option<serde_json::Value>, String> {
        if page > 1_000_000 {
            return Err("The requested database preview page is outside the supported range.".to_string());
        }
        let connection = self.lock()?;
        let source = Self::data_sources_for(&connection, workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| "The requested Data Source does not exist in this Workspace.".to_string())?;
        if source.adapter_type != "direct_queryable" {
            return Ok(None);
        }
        let SourceReference::DatabaseConnection {
            connection_reference_id,
            resource,
            ..
        } = &source.source_reference
        else {
            return Err("The database Data Source has an invalid connection reference.".to_string());
        };
        let metadata = source
            .relational_metadata
            .as_ref()
            .ok_or_else(|| "The database Data Source has no table metadata.".to_string())?;
        let table = if metadata.table.trim().is_empty() {
            resource.clone().unwrap_or_default()
        } else {
            metadata.table.clone()
        };
        if table.trim().is_empty() {
            return Err("The database Data Source has no selected table.".to_string());
        }
        let provider = format!("DIRECT_{}", source.provider);
        let config_json = Self::queryable_connection_locator(
            &connection,
            connection_reference_id,
            &provider,
        )?;
        let config: serde_json::Value = serde_json::from_str(&config_json)
            .map_err(|_| "The saved database connection settings are invalid.".to_string())?;
        let password = Self::connection_secret(&connection, connection_reference_id, &source.provider, &config)?;
        Ok(Some(serde_json::json!({
            "provider": source.provider,
            "connection": config,
            "password": password.expose(),
            "sourceId": source.id,
            "page": page,
            "table": {
                "catalog": metadata.catalog,
                "schema": metadata.schema,
                "table": table,
                "fields": source.schema.fields,
            },
        })))
    }

    /// 저장된 direct RDB 소스에 대해 서버 카탈로그를 다시 읽는 sidecar 발견 요청.
    /// `None`은 소스가 direct 데이터베이스 테이블이 아니라는 뜻이다.
    #[cfg(target_os = "windows")]
    pub fn direct_database_refresh_request(
        &self,
        source_id: &str,
    ) -> Result<Option<serde_json::Value>, String> {
        let workspace_id = {
            let connection = self.lock()?;
            Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?
        };
        self.direct_database_refresh_request_in(&workspace_id, source_id)
    }

    /// 지금 어느 프로젝트가 선택됐든, 주어진 프로젝트 소스의 카탈로그 요청.
    pub(super) fn direct_database_refresh_request_in(
        &self,
        workspace_id: &str,
        source_id: &str,
    ) -> Result<Option<serde_json::Value>, String> {
        Ok(self
            .direct_database_preview_request_in(workspace_id, source_id.to_string(), 0)?
            .map(|request| {
                serde_json::json!({
                    "provider": request["provider"],
                    "connection": request["connection"],
                    "password": request["password"],
                })
            }))
    }

    /// 직접 연결의 비밀(Windows 자격 증명 관리자). 저장된 클라우드 계정을 가리키는 연결은 그 계정의 비밀을 쓴다
    /// (`connection_account_secret`). 이 PC의 gcloud 로그인으로 연결한 BigQuery는 AIDA가 비밀을 갖지 않으므로
    /// 빈 값을 보낸다(sidecar가 그 로그인 파일을 그 자리에서 읽는다).
    #[cfg(target_os = "windows")]
    fn connection_secret(
        connection: &Connection,
        connection_reference_id: &str,
        provider: &str,
        config: &serde_json::Value,
    ) -> Result<crate::DirectDatabasePassword, String> {
        if let Some(secret) = Self::connection_account_secret(connection, connection_reference_id, config)? {
            return Ok(secret);
        }
        if provider == "BIGQUERY" && config["credentialKind"] == "LOCAL_GCLOUD_LOGIN" {
            return Ok(crate::DirectDatabasePassword::new(String::new()));
        }
        crate::credentials::read_database_password(connection_reference_id).map_err(|error| {
            if provider == "BIGQUERY" {
                "The Google Cloud key for this connection is unavailable in Windows Credential Manager. Reconnect Google Cloud with the key file.".to_string()
            } else {
                error
            }
        })
    }

    /// 저장된 MongoDB 연결 설정과 비밀번호(인증 없는 연결이면 빈 값: 자격 증명 관리자에 항목이 없다).
    #[cfg(target_os = "windows")]
    fn mongo_connection(
        connection: &Connection,
        connection_reference_id: &str,
    ) -> Result<(serde_json::Value, crate::DirectDatabasePassword), String> {
        let locator = Self::queryable_connection_locator(connection, connection_reference_id, "DIRECT_MONGODB")?;
        let config: serde_json::Value = serde_json::from_str(&locator)
            .map_err(|_| "The saved MongoDB connection settings are invalid.".to_string())?;
        let password = crate::credentials::database_password_if_present(connection_reference_id)?
            .unwrap_or_else(|| crate::DirectDatabasePassword::new(String::new()));
        if password.expose().is_empty() && config["username"].as_str().is_some_and(|name| !name.is_empty()) {
            return Err("The MongoDB password is unavailable in Windows Credential Manager. Connect this database again.".to_string());
        }
        Ok((config, password))
    }

    /// 저장된 MongoDB 컬렉션 하나의 구조를 다시 읽는 sidecar `nosql-discover` 요청. 문서형 소스가 아니면 None.
    #[cfg(target_os = "windows")]
    pub fn mongo_refresh_request(&self, source_id: &str) -> Result<Option<serde_json::Value>, String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let Some(source) = Self::data_sources_for(&connection, &workspace_id)?.into_iter().find(|source| source.id == source_id) else {
            return Err("The requested Data Source does not exist in this Workspace.".to_string());
        };
        if source.adapter_type != super::source_repository::DOCUMENT_ADAPTER {
            return Ok(None);
        }
        let SourceReference::DatabaseConnection { connection_reference_id, resource, .. } = &source.source_reference else {
            return Err("The MongoDB Data Source has an invalid connection reference.".to_string());
        };
        let (config, password) = Self::mongo_connection(&connection, connection_reference_id)?;
        let collection = resource.clone().ok_or_else(|| "The MongoDB Data Source has no collection.".to_string())?;
        Ok(Some(serde_json::json!({
            "provider": "MONGODB",
            "connection": config,
            "password": password.expose(),
            "collections": [collection],
        })))
    }

    pub(super) fn analysis_runtime_source(
        connection: &Connection,
        source: &DataSource,
    ) -> Result<Option<serde_json::Value>, String> {
        let metadata = profile_source(source)?;
        let execution = match &source.source_reference {
            SourceReference::LocalFile { path, .. } => serde_json::json!({
                "kind": if source.modality == "EVENT_LOG" { "event_log" } else { "local_file" },
                "location": path,
                "formatHint": source.format,
                "textEncoding": source.text_import.as_ref().map(|settings| &settings.resolved_encoding),
            }),
            SourceReference::DatabaseConnection {
                connection_reference_id,
                resource,
                ..
            } if source.provider == "SQLITE" => {
                let table = source
                    .relational_metadata
                    .as_ref()
                    .map(|metadata| metadata.table.clone())
                    .or_else(|| resource.clone())
                    .filter(|table| !table.trim().is_empty())
                    .ok_or_else(|| "The SQLite Data Source has no selected table.".to_string())?;
                let location = Self::queryable_connection_locator(
                    connection,
                    connection_reference_id,
                    "SQLITE",
                )?;
                serde_json::json!({
                    "kind": "queryable",
                    "location": location,
                    "table": table,
                })
            }
            #[cfg(target_os = "windows")]
            SourceReference::DatabaseConnection {
                connection_reference_id,
                resource,
                ..
            } if source.provider == "ODBC" => {
                let table = source
                    .relational_metadata
                    .as_ref()
                    .map(|metadata| metadata.table.clone())
                    .or_else(|| resource.clone())
                    .filter(|table| !table.trim().is_empty())
                    .ok_or_else(|| "The ODBC Data Source has no selected table.".to_string())?;
                let dsn = Self::queryable_connection_locator(
                    connection,
                    connection_reference_id,
                    "ODBC",
                )?;
                serde_json::json!({
                    "kind": "odbc",
                    // sidecar는 이 DSN 표시 이름을 실행 경계에서만 받는다.
                    // planner 메타데이터나 저장되는 근거/결과 필드가
                    // 되지 않는다.
                    "dsn": dsn,
                    "table": table,
                    "dialect": odbc_dialect(source).ok_or_else(|| format!(
                        "The ODBC Data Source {} was connected without a known database type, so it cannot be analyzed. Reconnect it and choose its DBMS (PostgreSQL, SQL Server, MySQL, MariaDB).",
                        source.display_name
                    ))?,
                })
            }
            #[cfg(target_os = "windows")]
            SourceReference::DatabaseConnection {
                connection_reference_id,
                resource,
                ..
            } if matches!(source.provider.as_str(), "POSTGRESQL" | "SQLSERVER" | "MYSQL" | "MARIADB" | "BIGQUERY") => {
                let table = source
                    .relational_metadata
                    .as_ref()
                    .map(|metadata| metadata.table.clone())
                    .or_else(|| resource.clone())
                    .filter(|table| !table.trim().is_empty())
                    .ok_or_else(|| "The database Data Source has no selected table.".to_string())?;
                let provider = format!("DIRECT_{}", source.provider);
                let config_json = Self::queryable_connection_locator(
                    connection,
                    connection_reference_id,
                    &provider,
                )?;
                let config: serde_json::Value = serde_json::from_str(&config_json)
                    .map_err(|_| "The saved database connection settings are invalid.".to_string())?;
                let password = Self::connection_secret(connection, connection_reference_id, &source.provider, &config)?;
                serde_json::json!({
                    "kind": "direct_database",
                    "provider": source.provider,
                    "connection": config,
                    "password": password.expose(),
                    "table": table,
                    "dialect": source.provider,
                })
            }
            #[cfg(target_os = "windows")]
            SourceReference::DatabaseConnection { connection_reference_id, resource, .. }
                if source.adapter_type == super::source_repository::DOCUMENT_ADAPTER =>
            {
                let (config, password) = Self::mongo_connection(connection, connection_reference_id)?;
                let collection = resource.clone().filter(|name| !name.trim().is_empty())
                    .ok_or_else(|| "The MongoDB Data Source has no collection.".to_string())?;
                serde_json::json!({
                    "kind": "document_database",
                    "provider": "MONGODB",
                    "connection": config,
                    "password": password.expose(),
                    "collection": collection,
                })
            }
            _ => return Ok(None),
        };
        let mut metadata = serde_json::to_value(&metadata).map_err(|_| "Unable to prepare the analysis metadata.".to_string())?;
        Self::with_source_note(connection, &source.id, &mut metadata)?;
        // AI 개요. sidecar는 소스에 사용자 메모가 없을 때만 쓴다.
        if let Some(overview) = Self::draft_overview(connection, &source.id)? {
            metadata["draftOverview"] = serde_json::Value::String(overview);
        }
        // 데이터를 연결할 때 관찰한 저장값. 질문은 데이터를 직접 보지 않는다.
        if let Some(observed) = Self::observed_values(connection, &source.id)? {
            metadata["observedValues"] = observed;
        }
        // 컬럼이 읽히는 방식(파일이 선언하지 않는 타입, 저장 형식)도 그때 관찰한다.
        if let Some(columns) = Self::observed_columns(connection, &source.id)? {
            metadata["observedColumns"] = columns;
        }
        // 시간 필드의 데이터 범위도 그때(새로고침하면 다시) 관찰한다. 표 선택이 어느 표가 요청 기간을 덮는지 본다.
        if let Some(ranges) = Self::observed_time_ranges(connection, &source.id)? {
            metadata["observedTimeRanges"] = ranges;
        }
        // 작은 코드표의 코드 대응도 그때 읽는다. sidecar가 다른 테이블의 저장값과 맞춘다. 사용자가 거절한 대응은 뺀다(계획 W7 C4).
        if let Some(maps) = Self::code_maps_for_analysis(connection, &source.id)? {
            metadata["codeMaps"] = maps;
        }
        Ok(Some(serde_json::json!({
            "metadata": metadata,
            "execution": execution,
        })))
    }

    /// 데스크톱 경계에서 sidecar 입력을 만든다. 런타임 접근은
    /// planner에게 안전한 메타데이터 카탈로그와 분리해 둔다.
    pub fn analysis_request(
        &self,
        tab_id: String,
        request_text: String,
    ) -> Result<serde_json::Value, String> {
        self.analysis_request_with_clarification(tab_id, request_text, None)
    }

    /// 질문 하나의 sidecar 요청. `clarification`(측정값에 대한 AIDA 질문에 사용자가 한 답)이
    /// 있으면 sidecar는 같은 질문을 그 답으로 계획한다.
    pub fn analysis_request_with_clarification(
        &self,
        tab_id: String,
        request_text: String,
        clarification: Option<&crate::AnalysisClarificationAnswer>,
    ) -> Result<serde_json::Value, String> {
        let clarification = clarification.map(crate::AnalysisClarificationAnswer::validated).transpose()?;
        let request_text = request_text.trim().to_string();
        if request_text.is_empty() || request_text.len() > 4_000 {
            return Err("Analysis requests must contain 1 to 4,000 characters.".to_string());
        }
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let exists: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM analysis_tabs WHERE id = ?1 AND workspace_id = ?2)",
                params![tab_id, workspace_id],
                |row| row.get(0),
            )
            .map_err(|_| "Unable to locate the active Analysis Session.".to_string())?;
        if !exists {
            return Err(
                "The requested Analysis Session is not active in this Workspace.".to_string(),
            );
        }

        let sources = Self::data_sources_for(&connection, &workspace_id)?
            .iter()
            .map(|source| Self::analysis_runtime_source(&connection, source))
            .collect::<Result<Vec<_>, _>>()?
            .into_iter()
            .flatten()
            .collect::<Vec<_>>();
        // 실행 정보를 만든 뒤에 본다: DBMS를 모르는 ODBC 소스는 위 `analysis_runtime_source`가 먼저 다시 연결하라고 안내한다.
        // 2026-11-19 이전에 데이터베이스·파일을 섞어 둔 예전 프로젝트는 질문을 받지 않는다: 한 질의가 함께 읽을 엔진이 없다.
        // 데이터는 그대로 두고 나눌 방법을 안내한다(새로 섞는 것은 `ensure_one_database`가 막는다).
        let targets = Self::project_targets(&connection, &workspace_id)?;
        if targets.len() > 1 {
            return Err(format!(
                "This Project mixes data that cannot be queried together ({}). A Project analyzes one database, or local files only; move the other data to a new Project.",
                targets.into_iter().collect::<Vec<_>>().join(", ")
            ));
        }
        if sources.is_empty() {
            return Err(
                "This Analysis Session has no Data Source with a registered analysis executor. Add a local file or a registered database table first."
                    .to_string(),
            );
        }
        // 일반 분석 경로 하나로 돈다(해석 경로는 쓰지 않는다).
        let saved = Self::saved_answers_for(&connection, &workspace_id)?;
        let mut request = serde_json::json!({
            "requestText": request_text,
            "applicationDatabase": self.database_path,
            "workspaceId": workspace_id,
            "sources": sources,
            "verifiedExamples": Self::verified_examples_for(&connection, &workspace_id)?,
            "reusablePlans": Self::reusable_plans_for(&saved, Self::latest_unsaved_answer_for(&connection, &workspace_id, &request_text)?, &request_text),
            // 모델이 번호로 가리키는 목록이라 최근 것만 싣는다(sidecar `follow_up.MAX_SAVED_ANSWERS`와 같다).
            "savedAnswers": saved.iter().take(20).collect::<Vec<_>>(),
            "previousTurns": Self::previous_turns_for(&connection, &tab_id)?,
            "answerPreferences": Self::answer_preferences_for(&connection, &workspace_id)?,
            "chartDefaults": Self::chart_style_defaults_for(&connection, &workspace_id)?,
            "systemChartDefaults": Self::system_chart_style_defaults_for(&connection)?,
        });
        if let Some(clarification) = clarification {
            request["clarification"] = serde_json::to_value(clarification).map_err(|_| "Unable to prepare the clarification.".to_string())?;
        }
        // 등록된 GPT 연결이 실행을 계획한다. 그 키는 sidecar 호출이 0으로 지운다.
        #[cfg(target_os = "windows")]
        if let Some(llm) = Self::llm_analysis_config(&connection)? {
            request["llm"] = llm;
        }
        Ok(request)
    }

    /// 사용자가 저장한 답, 최근에 저장한 것부터: 계산한 질문(`planning.followUp.question`, 없으면 요청 글)과 다시 쓸 기록
    /// (`planning.reuse`, 있을 때). AIDA의 되묻기에 사용자가 답한 실행은 그 답에 기댄 계획이라 기록을 싣지 않는다.
    /// 다시 쓸지, 이번 말이 어느 답을 가리키는지는 sidecar(`plan_reuse`, `follow_up`)가 정한다.
    fn saved_answers_for(connection: &Connection, workspace_id: &str) -> Result<Vec<serde_json::Value>, String> {
        let unreadable = |_| "Unable to read earlier answers.".to_string();
        let mut names = connection.prepare("SELECT id, display_name FROM data_sources WHERE workspace_id = ?1").map_err(unreadable)?;
        let names = names
            .query_map(params![workspace_id], |row| Ok((row.get::<_, String>(0)?, super::saved_text(row, 1))))
            .map_err(unreadable)?
            .collect::<Result<std::collections::HashMap<_, _>, _>>()
            .map_err(unreadable)?;
        let mut statement = connection
            .prepare(
                "SELECT id, created_at, result_json, request_text, plan_json FROM analysis_runs WHERE workspace_id = ?1
                 AND confirmed_at IS NOT NULL ORDER BY confirmed_at DESC, created_at DESC, id DESC",
            )
            .map_err(unreadable)?;
        let rows = statement
            .query_map(params![workspace_id], |row| Ok(<(String, String, String, String, String)>::try_from(row).ok()))
            .map_err(unreadable)?;
        let mut answers = Vec::new();
        for row in rows {
            let Some((id, created_at, result_json, asked, plan_json)) = row.map_err(unreadable)? else { continue };
            let Some(result) = serde_json::from_str::<serde_json::Value>(&result_json).ok() else {
                continue;
            };
            let question = result["planning"]["followUp"]["question"].as_str().filter(|text| !text.trim().is_empty()).unwrap_or(&asked);
            let mut answer = serde_json::json!({"runId": id, "askedAt": created_at, "question": question.trim()});
            // 나중 요청이 저장한 답을 고를 때 볼 것: 읽은 데이터의 이름과 적용한 기간.
            let plan = serde_json::from_str::<serde_json::Value>(&plan_json).unwrap_or_default();
            let data: Vec<&str> = plan["sourceIds"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|source| names.get(source.as_str()?))
                .map(|name| name.rsplit(" · ").next().unwrap_or(name))
                .take(MAX_SAVED_ANSWER_DATA)
                .collect();
            if !data.is_empty() {
                answer["data"] = serde_json::json!(data);
            }
            let periods: Vec<serde_json::Value> = result["planning"]["sqlChecks"]["definitions"]["periods"]
                .as_array()
                .into_iter()
                .flatten()
                .take(MAX_SAVED_ANSWER_PERIODS)
                .filter_map(|period| {
                    let kept: serde_json::Map<_, _> = ["start", "end", "comparison"]
                        .iter()
                        .filter_map(|key| period.get(*key).map(|value| (key.to_string(), value.clone())))
                        .collect();
                    (!kept.is_empty()).then(|| serde_json::Value::Object(kept))
                })
                .collect();
            if !periods.is_empty() {
                answer["periods"] = serde_json::Value::Array(periods);
            }
            let clarified = result["planning"].get("clarificationAnswer").is_some_and(|value| !value.is_null());
            let reuse = &result["planning"]["reuse"];
            if !clarified && reuse["planKey"].is_string() && reuse["replay"].is_object() {
                answer["reuse"] = reuse.clone();
            }
            answers.push(answer);
        }
        Ok(answers)
    }

    /// 저장한 답 중 이 질문(앞뒤 공백을 뺀 글자 그대로)에 답했고 다시 쓸 기록이 있는 것(계획 W8), 최근에 저장한 것부터 셋.
    /// 그 뒤에 저장하지 않은 가장 최근 답 하나(`latest_unsaved_answer_for`, `confirmed: false`)를 싣는다: 같은 질문이 물을 때마다
    /// 다르게 읽히지 않게 한다. 다시 쓸지는 sidecar가 계획 키로 정하고, 저장한 답이 먼저다.
    fn reusable_plans_for(saved: &[serde_json::Value], latest_unsaved: Option<serde_json::Value>, request_text: &str) -> Vec<serde_json::Value> {
        saved
            .iter()
            .filter(|answer| answer["question"].as_str() == Some(request_text) && answer.get("reuse").is_some())
            .take(3)
            .map(|answer| serde_json::json!({"runId": answer["runId"], "askedAt": answer["askedAt"], "confirmed": true, "reuse": answer["reuse"]}))
            .chain(latest_unsaved)
            .collect()
    }

    /// 이 질문(계산한 질문 `planning.followUp.question`, 없으면 요청 글)에 가장 최근에 답한 저장하지 않은 실행의 다시 쓸 기록.
    /// 가장 최근 답 하나만 본다: 그 답을 사용자가 정정했거나(그 답을 고친 실행이 있음), 되묻기에 기댔거나, 다시 쓸 기록이 없으면
    /// (경고가 남은 답 등) 후보가 없다. 그보다 오래된 답으로 거슬러 가지 않는다(고쳐진 읽기를 되살리지 않는다).
    /// 같은 초에 저장된 답은 저장 순서(rowid)로 가린다: id는 UUID라 순서를 말해 주지 않는다.
    fn latest_unsaved_answer_for(connection: &Connection, workspace_id: &str, request_text: &str) -> Result<Option<serde_json::Value>, String> {
        let unreadable = |_| "Unable to read earlier answers.".to_string();
        let latest = connection
            .query_row(
                "SELECT id, created_at, result_json FROM analysis_runs
                 WHERE workspace_id = ?1 AND confirmed_at IS NULL AND json_valid(result_json)
                 AND COALESCE(NULLIF(TRIM(json_extract(result_json, '$.planning.followUp.question')), ''), request_text) = ?2
                 ORDER BY created_at DESC, rowid DESC LIMIT 1",
                params![workspace_id, request_text],
                |row| Ok(<(String, String, String)>::try_from(row).ok()),
            )
            .optional()
            .map_err(unreadable)?
            .flatten();
        let Some((id, created_at, result_json)) = latest else {
            return Ok(None);
        };
        let corrected: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM analysis_runs WHERE workspace_id = ?1 AND json_valid(result_json)
                 AND json_extract(result_json, '$.planning.followUp.kind') = 'CORRECTION'
                 AND json_extract(result_json, '$.planning.followUp.previousRunId') = ?2)",
                params![workspace_id, id],
                |row| row.get(0),
            )
            .map_err(unreadable)?;
        let Some(result) = serde_json::from_str::<serde_json::Value>(&result_json).ok() else {
            return Ok(None);
        };
        let clarified = result["planning"].get("clarificationAnswer").is_some_and(|value| !value.is_null());
        let reuse = &result["planning"]["reuse"];
        if corrected || clarified || !reuse["planKey"].is_string() || !reuse["replay"].is_object() {
            return Ok(None);
        }
        Ok(Some(serde_json::json!({"runId": id, "askedAt": created_at, "confirmed": false, "reuse": reuse})))
    }

    /// 같은 채팅(탭)의 이전 질문들, 오래된 것부터 최대 3개(2026-11-25 "답 먼저" 계획 §5, 대화 맥락은 채팅 단위). sidecar
    /// `follow_up`이 이번 말이 고쳐 달라는 말인지, 이전 질문에 기대는지 읽는다. 질문은 AIDA가 계산한 질문(`planning.followUp.question`,
    /// 없으면 요청 글)이고, 계산 방식(`answer.approach`)과 가정, 답 문장·결과 행 수·저장 결과를 붙인다. 판단은 하지 않고 저장된 것을 옮긴다.
    /// 채팅의 최근 세 차례(오래된 것부터). 한 메시지의 여러 질문은 한 차례로 세고 그 질문마다 항목 하나를 싣는다(질문 순서).
    /// 항목은 최대 PREVIOUS_TURN_ITEMS개이며 넘으면 오래된 항목부터 뺀다(sidecar `follow_up.MAX_TURNS`와 같다).
    fn previous_turns_for(connection: &Connection, tab_id: &str) -> Result<Vec<serde_json::Value>, String> {
        const TURNS: usize = 3;
        const SCANNED: i64 = 3 * 7;
        let unreadable = |_| "Unable to read the chat's earlier questions.".to_string();
        let mut statement = connection
            .prepare("SELECT id, request_text, result_json, plan_json FROM analysis_runs WHERE tab_id = ?1 ORDER BY created_at DESC, rowid DESC LIMIT ?2")
            .map_err(unreadable)?;
        let rows = statement
            .query_map(params![tab_id, SCANNED], |row| Ok(<(String, String, String, String)>::try_from(row).ok()))
            .map_err(unreadable)?;
        // 최근 것부터 차례(묶음 id 또는 실행 id)를 세어 세 차례까지 모은다.
        let mut units: Vec<String> = Vec::new();
        let mut kept: Vec<(usize, u64, serde_json::Value)> = Vec::new();
        for row in rows {
            // 저장된 내용이 손상된 답은 대화 맥락에서 뺀다: 그 채팅에서 계속 물을 수 있어야 한다.
            let Some((id, asked, result_json, plan_json)) = row.map_err(unreadable)? else { continue };
            let (unit, index) = super::dashboard_repository::request_group_of(&result_json).unwrap_or_else(|| (id.clone(), 0));
            let position = match units.iter().position(|known| *known == unit) {
                Some(position) => position,
                None if units.len() < TURNS => {
                    units.push(unit);
                    units.len() - 1
                }
                None => break,
            };
            kept.push((position, index, Self::turn_of(&id, asked, &result_json, &plan_json)));
        }
        // 오래된 차례부터, 차례 안에서는 질문 순서대로.
        kept.sort_by(|left, right| right.0.cmp(&left.0).then(left.1.cmp(&right.1)));
        let skip = kept.len().saturating_sub(PREVIOUS_TURN_ITEMS);
        Ok(kept.into_iter().skip(skip).map(|(_, _, turn)| turn).collect())
    }

    /// 정정 버튼이 가리킨 답(`correctionOf`)을 이 요청의 이전 대화에 싣는다. 최근 세 차례 밖의 답도 정정 버튼이 있으므로(채팅은 이전 답에도
    /// 버튼을 보인다) 최근 대화 제한과 무관하게 같은 채팅에서 id로 한 건을 직접 읽는다. 이미 실려 있으면 그대로 두고, 이 채팅에 없는 id는 싣지
    /// 않는다(sidecar가 그 id를 무시한다). 오래된 답이므로 맨 앞에 두고, 항목이 최대치를 넘으면 가장 오래된 최근 항목을 뺀다.
    pub fn carry_correction_target(&self, request: &mut serde_json::Value, tab_id: &str, run_id: &str) -> Result<(), String> {
        let already = request["previousTurns"].as_array().is_some_and(|turns| turns.iter().any(|turn| turn["runId"].as_str() == Some(run_id)));
        if already {
            return Ok(());
        }
        let connection = self.lock()?;
        let stored: Option<(String, String, String)> = connection
            .query_row("SELECT request_text, result_json, plan_json FROM analysis_runs WHERE id = ?1 AND tab_id = ?2", params![run_id, tab_id], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })
            .optional()
            .map_err(|_| "Unable to read the answer being corrected.".to_string())?;
        let Some((asked, result_json, plan_json)) = stored else { return Ok(()) };
        let mut turns = request["previousTurns"].as_array().cloned().unwrap_or_default();
        turns.insert(0, Self::turn_of(run_id, asked, &result_json, &plan_json));
        if turns.len() > PREVIOUS_TURN_ITEMS {
            turns.remove(1);
        }
        request["previousTurns"] = serde_json::Value::Array(turns);
        Ok(())
    }

    /// 채팅이 속한 프로젝트 id.
    pub fn workspace_of_tab(&self, tab_id: &str) -> Result<String, String> {
        let connection = self.lock()?;
        connection
            .query_row("SELECT workspace_id FROM analysis_tabs WHERE id = ?1", params![tab_id], |row| row.get(0))
            .optional()
            .map_err(|_| "Unable to locate the active Analysis Session.".to_string())?
            .ok_or_else(|| "The requested Analysis Session no longer exists.".to_string())
    }

    /// 한 메시지의 여러 질문 중 앞 질문 결과에 기대는 질문의 이전 대화: 같은 채팅에서 그 묶음의 `indices`번 질문 답과 그 번호(질문 순서).
    /// 저장된 답이 없는 번호는 빠진다(sidecar `group_schedule`이 빠진 답을 보고 계산하지 않는다).
    pub fn group_dependency_turns(&self, tab_id: &str, group_id: &str, indices: &[usize]) -> Result<Vec<(usize, serde_json::Value)>, String> {
        let connection = self.lock()?;
        let unreadable = |_| "Unable to read the chat's earlier questions.".to_string();
        let mut statement = connection
            .prepare("SELECT id, request_text, result_json, plan_json FROM analysis_runs WHERE tab_id = ?1 AND instr(result_json, ?2) > 0")
            .map_err(unreadable)?;
        let rows = statement
            .query_map(params![tab_id, group_id], |row| Ok(<(String, String, String, String)>::try_from(row).ok()))
            .map_err(unreadable)?;
        let mut turns = Vec::new();
        for row in rows {
            let Some((id, asked, result_json, plan_json)) = row.map_err(unreadable)? else { continue };
            if let Some((member_group, index)) = super::dashboard_repository::request_group_of(&result_json) {
                if member_group == group_id && indices.contains(&(index as usize)) {
                    turns.push((index as usize, Self::turn_of(&id, asked, &result_json, &plan_json)));
                }
            }
        }
        turns.sort_by_key(|(index, _)| *index);
        Ok(turns)
    }

    /// 저장된 실행 하나를 sidecar가 읽는 이전 대화 항목으로: 계산한 질문, 계산 방법, 가정, 사용자가 본 답 문장과 결과 행 수
    /// (정정을 읽는 데 쓴다), 저장된 결과(최대 PREVIOUS_RESULT_ROWS행, 다시 계산한 결과와 비교만 한다), 그 답의 질의(`query`: 이 답을
    /// 고치는 정정이 그 질의를 참고해 다시 계획한다. 모델이 쓴 원래 질의(`planning.reuse.replay.answer.sql`, 기간·지표 자리표시자 그대로)가
    /// 있으면 그것, 없으면 실행한 질의. 자르지 않는다(잘린 SQL은 깨진 문법이다). 말을 읽는 모델에는 보내지 않는다).
    /// MongoDB 계획의 질의 글: 시작 컬렉션과 집계(`{"collection", "pipeline"}` JSON, sidecar `MongoPlanningModel.correct_from`이 읽는다).
    /// 상대 기간이 있으면 기간 자리를 남긴 원문(`pipelineTemplate`)을 쓴다.
    /// 집계는 확장 JSON 글자로 저장된다(sidecar `mongo_runner.stored_pipeline`): `$sort`의 키 순서가 정렬 순서라 글자를 `Value`로
    /// 다시 읽지 않고(키가 알파벳순이 된다) 그대로 이어 붙인다. 예전 계획의 객체 배열도 읽는다.
    fn pipeline_query(plan: &serde_json::Value) -> Option<String> {
        let operation = plan["operations"].as_array()?.iter().find(|operation| operation["operation"] == "pipeline")?;
        let parameters = &operation["parameters"];
        let usable = |value: &serde_json::Value| match value {
            serde_json::Value::String(text) => serde_json::from_str::<serde_json::Value>(text).is_ok_and(|parsed| parsed.is_array()),
            serde_json::Value::Array(_) => true,
            _ => false,
        };
        let pipeline = if usable(&parameters["pipelineTemplate"]) { &parameters["pipelineTemplate"] } else { &parameters["pipeline"] };
        match pipeline {
            serde_json::Value::String(text) if usable(pipeline) => {
                Some(format!("{{\"collection\":{},\"pipeline\":{}}}", parameters["collection"], text))
            }
            serde_json::Value::Array(_) => Some(serde_json::json!({"collection": parameters["collection"], "pipeline": pipeline}).to_string()),
            _ => None,
        }
    }

    fn turn_of(id: &str, asked: String, result_json: &str, plan_json: &str) -> serde_json::Value {
        let result = serde_json::from_str::<serde_json::Value>(result_json).unwrap_or(serde_json::Value::Null);
        let question = result["planning"]["followUp"]["question"].as_str().map(str::to_string).unwrap_or(asked);
        let mut turn = serde_json::json!({"runId": id, "question": question});
        let plan = serde_json::from_str::<serde_json::Value>(plan_json).unwrap_or(serde_json::Value::Null);
        let written = result["planning"]["reuse"]["replay"]["answer"]["sql"].as_str().filter(|query| !query.trim().is_empty());
        let executed = plan["operations"].as_array().and_then(|operations| operations.iter().find_map(|operation| operation["parameters"]["statement"].as_str()));
        if let Some(query) = written.or(executed.filter(|query| !query.trim().is_empty())) {
            turn["query"] = serde_json::json!(query);
        } else if let Some(pipeline) = Self::pipeline_query(&plan) {
            turn["query"] = serde_json::json!(pipeline);
        }
        if let Some(approach) = result["answer"]["approach"].as_str() {
            turn["approach"] = serde_json::json!(approach);
        }
        if let Some(assumptions) = result["planning"]["assumptions"].as_array() {
            turn["assumptions"] = serde_json::json!(assumptions.iter().take(3).cloned().collect::<Vec<_>>());
        }
        if let Some(answer) = result["answer"]["text"].as_str() {
            turn["answer"] = serde_json::json!(answer);
        }
        if let Some(row_count) = result["rowCount"].as_u64() {
            turn["rowCount"] = serde_json::json!(row_count);
            if let (Some(columns), Some(rows)) = (result["columns"].as_array(), result["rows"].as_array()) {
                let carried = serde_json::json!({"columns": columns, "rows": rows});
                let small = serde_json::to_vec(&carried).map_or(false, |bytes| bytes.len() <= PREVIOUS_RESULT_BYTES);
                if rows.len() <= PREVIOUS_RESULT_ROWS && small {
                    turn["result"] = carried;
                }
            }
        }
        turn
    }

    pub fn analysis_result_page_request(
        &self,
        run_id: String,
        page: u64,
    ) -> Result<serde_json::Value, String> {
        if page > 1_000_000 {
            return Err("Analysis result page must be between 0 and 1000000.".to_string());
        }
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let (plan_json, result_json): (String, String) = connection
            .query_row(
                "SELECT plan_json, result_json FROM analysis_runs WHERE id = ?1 AND workspace_id = ?2",
                params![run_id, workspace_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(|_| "Unable to load the saved analysis result.".to_string())?
            .ok_or_else(|| "The requested analysis result is not available in this Workspace.".to_string())?;
        let plan: AnalysisPlanRecord = serde_json::from_str(&plan_json)
            .map_err(|_| "Unable to load the saved analysis plan.".to_string())?;
        let saved_result: AnalysisResultRecord = serde_json::from_str(&result_json)
            .map_err(|_| "Unable to load the saved analysis result.".to_string())?;
        let sources = Self::data_sources_for(&connection, &workspace_id)?
            .iter()
            .filter(|source| {
                plan.source_ids
                    .iter()
                    .any(|source_id| source_id == &source.id)
            })
            .map(|source| Self::analysis_runtime_source(&connection, source))
            .collect::<Result<Vec<_>, _>>()?
            .into_iter()
            .flatten()
            .collect::<Vec<_>>();
        if sources.len() != plan.source_ids.len() {
            return Err(
                "A Data Source used by this analysis result is no longer available.".to_string(),
            );
        }
        Ok(serde_json::json!({
            "plan": plan,
            "applicationDatabase": self.database_path,
            "workspaceId": workspace_id,
            "page": page,
            "includeRowCount": saved_result.row_count == 0 && saved_result.truncated,
            "sources": sources,
        }))
    }

    /// 관계 관리 API에는 프로젝트 범위 메타데이터만 준다.
    pub fn relationship_request(
        &self,
        action: crate::RelationshipAction,
        relationship_id: Option<String>,
    ) -> Result<serde_json::Value, String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let sources = Self::data_sources_for(&connection, &workspace_id)?
            .iter()
            .map(|source| {
                profile_source(source).map(|metadata| serde_json::json!({"metadata": metadata}))
            })
            .collect::<Result<Vec<_>, _>>()?;
        Ok(serde_json::json!({
            "applicationDatabase": self.database_path,
            "workspaceId": workspace_id,
            "sources": sources,
            "action": action,
            "relationshipId": relationship_id,
        }))
    }

    /// 선택한 프로젝트의 답 하나를 맞다고 표시하거나 표시를 거둔다. SQL 질의인 확인된 답은
    /// 비슷한 질문의 풀이 예시로 재사용한다(note_repository::verified_examples_for).
    pub fn set_analysis_run_confirmed(&self, run_id: String, confirmed: bool) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let changed = connection
                .execute(
                    "UPDATE analysis_runs SET confirmed_at = CASE WHEN ?1 THEN COALESCE(confirmed_at, CURRENT_TIMESTAMP) ELSE NULL END
                     WHERE id = ?2 AND workspace_id = ?3",
                    params![confirmed, run_id, workspace_id],
                )
                .map_err(|_| "Unable to save the answer confirmation.".to_string())?;
            if changed == 0 {
                return Err("The requested analysis result is not available in this Workspace.".to_string());
            }
        }
        self.snapshot()
    }

    pub fn cache_analysis_result_row_count(
        &self,
        run_id: &str,
        row_count: u64,
    ) -> Result<(), String> {
        if row_count == 0 {
            return Ok(());
        }
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let result_json: String = connection
            .query_row(
                "SELECT result_json FROM analysis_runs WHERE id = ?1 AND workspace_id = ?2",
                params![run_id, workspace_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|_| "Unable to load the saved analysis result.".to_string())?
            .ok_or_else(|| {
                "The requested analysis result is not available in this Workspace.".to_string()
            })?;
        let mut saved_result: AnalysisResultRecord = serde_json::from_str(&result_json)
            .map_err(|_| "Unable to load the saved analysis result.".to_string())?;
        if saved_result.row_count != 0 {
            return Ok(());
        }
        saved_result.row_count = row_count;
        let result_json = serde_json::to_string(&saved_result)
            .map_err(|_| "Unable to save the analysis result row count.".to_string())?;
        connection
            .execute(
                "UPDATE analysis_runs SET result_json = ?1 WHERE id = ?2 AND workspace_id = ?3",
                params![result_json, run_id, workspace_id],
            )
            .map_err(|_| "Unable to save the analysis result row count.".to_string())?;
        Ok(())
    }

    pub(crate) fn save_analysis_run(
        &self,
        tab_id: String,
        request_text: String,
        response: crate::sidecar::SidecarAnalysisResponse,
    ) -> Result<WorkspaceState, String> {
        self.insert_analysis_run(tab_id, request_text, response)?;
        self.snapshot()
    }

    /// 분석 결과 하나를 저장하고 그 실행 id를 돌려준다(한 메시지의 여러 질문은 질문마다 이것으로 저장한다).
    pub(crate) fn insert_analysis_run(
        &self,
        tab_id: String,
        request_text: String,
        mut response: crate::sidecar::SidecarAnalysisResponse,
    ) -> Result<String, String> {
        let request_text = request_text.trim().to_string();
        if request_text.is_empty() || request_text.len() > 4_000 {
            return Err("Analysis requests must contain 1 to 4,000 characters.".to_string());
        }
        let analysis_run_id = Uuid::new_v4().to_string();
        {
            let connection = self.lock()?;
            // 답은 질문한 채팅의 프로젝트에 저장한다: 분석이 도는 동안 사용자가 다른 프로젝트·채팅으로 옮겨 가도 된다.
            // 그 사이 채팅이 지워졌으면 저장하지 않는다.
            let workspace_id: String = connection
                .query_row("SELECT workspace_id FROM analysis_tabs WHERE id = ?1", params![tab_id], |row| row.get(0))
                .optional()
                .map_err(|_| "Unable to locate the active Analysis Session.".to_string())?
                .ok_or_else(|| "The requested Analysis Session no longer exists.".to_string())?;
            // 나중의 schema 변경이 이 결과를 오래됨으로 표시할 수 있도록 각 소스의 schema를 기억한다.
            response.result.source_schema_fingerprints = Some(
                Self::data_sources_for(&connection, &workspace_id)?
                    .iter()
                    .filter(|source| response.selected_source_ids.contains(&source.id))
                    .map(|source| (source.id.clone(), Self::schema_fingerprint(source)))
                    .collect(),
            );
            let plan_json = serde_json::to_string(&response.plan)
                .map_err(|_| "Unable to persist the analysis plan.".to_string())?;
            let result_json = serde_json::to_string(&response.result)
                .map_err(|_| "Unable to persist the analysis result.".to_string())?;
            let source_ids_json = serde_json::to_string(&response.selected_source_ids)
                .map_err(|_| "Unable to persist selected analysis sources.".to_string())?;
            connection
                .execute(
                    "INSERT INTO analysis_runs (id, tab_id, workspace_id, request_text, selected_source_ids_json, plan_json, result_json, repaired, repair_note)
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
                    params![
                        analysis_run_id,
                        tab_id,
                        workspace_id,
                        request_text,
                        source_ids_json,
                        plan_json,
                        result_json,
                        response.repaired,
                        response.repair_note,
                    ],
                )
                .map_err(|_| "Unable to persist the analysis result.".to_string())?;
            // 정정에서 배운 선호를 저장하고 적용된 선호의 사용 기록을 갱신한다(preference_repository). 기억은 보조 기능이라
            // 그 기록에 실패해도 답은 저장한다.
            let _ = Self::record_answer_preferences(
                &connection,
                &workspace_id,
                &tab_id,
                &analysis_run_id,
                response.result.planning.as_ref(),
                &response.selected_source_ids,
            );
            // 정정에서 배운 차트 모양을 저장한다(chart_style_repository). 선호와 같이 보조 기능이라 실패해도 답은 저장한다.
            let _ = Self::record_chart_style(&connection, &workspace_id, &tab_id, &analysis_run_id, response.result.planning.as_ref());
            if let Some(planning) = response.result.planning.as_ref() {
                // 사용자에게 되묻는 질문(NEEDS_CLARIFICATION), "왜?" 질문의 지원 범위 안내(WHY_UNSUPPORTED), 있는 답을 대시보드에 넣는
                // 말(DASHBOARD_ADD)은 사용량 장부에서 계획된 실행이다: 장부의 결과 값은 schema로 고정돼 있고, 그 호출도 비용이 든다.
                let outcome = match planning.get("outcome").and_then(serde_json::Value::as_str).unwrap_or("PLANNED") {
                    "NEEDS_CLARIFICATION" | "WHY_UNSUPPORTED" | "DASHBOARD_ADD" => "PLANNED",
                    outcome => outcome,
                };
                Self::insert_llm_usage(&connection, Some(&workspace_id), Some(&analysis_run_id), planning, outcome, None)?;
            }
            // 대시보드는 사용자가 결과를 추가할 때만 만든다
            // (프로젝트 대시보드). 분석 실행은 대시보드를 만들지 않는다.
            connection
                .execute(
                    "UPDATE analysis_tabs SET command_text = '', last_command = ?1, active_view = 'analysis' WHERE id = ?2 AND workspace_id = ?3",
                    params![request_text, tab_id, workspace_id],
                )
                .map_err(|_| "Unable to update the active Analysis Session.".to_string())?;
        }
        Ok(analysis_run_id)
    }
}

/// 카탈로그 메타데이터를 sidecar가 쓰는 작고 검토된 dialect 어휘로
/// 대응시킨다. 알 수 없는 드라이버는 발견할 수 있지만 vendor별 SQL dialect를
/// 조용히 받지는 않는다.
#[cfg(test)]
mod tests {
    use super::*;
    use crate::WorkspaceAccessModel;

    /// 정정이 고칠 이전 답의 질의: MongoDB 계획은 시작 컬렉션과 집계(상대 기간이면 기간 자리를 남긴 원문)다.
    #[test]
    fn a_previous_mongodb_answer_carries_its_collection_and_pipeline() {
        let fixed = serde_json::json!({"operations": [{"operation": "pipeline", "parameters": {
            "engine": "mongodb", "collection": "orders", "shape": "list", "pipeline": [{"$group": {"_id": "$status", "n": {"$sum": 1}}}]}}]});
        let turn = AppDatabase::turn_of("run-1", "상태별 주문 수".to_string(), "{}", &fixed.to_string());
        let query: serde_json::Value = serde_json::from_str(turn["query"].as_str().unwrap()).unwrap();
        assert_eq!(query, serde_json::json!({"collection": "orders", "pipeline": [{"$group": {"_id": "$status", "n": {"$sum": 1}}}]}));
        let relative = serde_json::json!({"operations": [{"operation": "pipeline", "parameters": {
            "engine": "mongodb", "collection": "orders", "shape": "value",
            "pipeline": [{"$match": {"at": {"$gte": {"$date": "2026-12-01T00:00:00Z"}}}}, {"$count": "n"}],
            "pipelineTemplate": [{"$match": {"at": {"$aidaPeriod": "this_month"}}}, {"$count": "n"}]}}]});
        let turn = AppDatabase::turn_of("run-2", "이번 달 주문 수".to_string(), "{}", &relative.to_string());
        let query: serde_json::Value = serde_json::from_str(turn["query"].as_str().unwrap()).unwrap();
        assert_eq!(query["pipeline"][0]["$match"]["at"]["$aidaPeriod"], "this_month");
    }

    /// 집계를 글자로 저장한 계획(sidecar `stored_pipeline`): 저장·다시 읽기를 거쳐도 `$sort`의 키 순서(정렬 순서)가 그대로 정정에 간다.
    #[test]
    fn a_stored_pipeline_text_keeps_its_sort_key_order_through_the_saved_plan() {
        let text = r#"[{"$group":{"_id":"$drug","n":{"$sum":1}}},{"$sort":{"n":-1,"_id":1}},{"$limit":5}]"#;
        let template = r#"[{"$match":{"at":{"$aidaPeriod":"this_year"}}},{"$sort":{"z":1,"a":-1}}]"#;
        let plan = serde_json::json!({"operations": [{"operation": "pipeline", "parameters": {
            "engine": "mongodb", "collection": "visits", "shape": "list", "pipeline": text}}]});
        // 저장된 계획처럼 한 번 Value로 읽고 다시 쓴다(객체 키는 알파벳순이 되지만 글자 안은 그대로다).
        let saved: serde_json::Value = serde_json::from_str(&plan.to_string()).unwrap();
        assert_eq!(saved["operations"][0]["parameters"]["pipeline"], text);
        let turn = AppDatabase::turn_of("run-3", "많이 처방된 약 5개".to_string(), "{}", &saved.to_string());
        let query = turn["query"].as_str().unwrap();
        assert_eq!(query, format!("{{\"collection\":\"visits\",\"pipeline\":{text}}}"), "the pipeline text is carried as written");
        assert!(query.find("\"n\":-1").unwrap() < query.find("\"_id\":1").unwrap(), "sort by the count first, then the name");

        let relative = serde_json::json!({"operations": [{"operation": "pipeline", "parameters": {
            "engine": "mongodb", "collection": "visits", "shape": "list", "pipeline": text, "pipelineTemplate": template}}]});
        let turn = AppDatabase::turn_of("run-4", "올해 많이 처방된 약".to_string(), "{}", &relative.to_string());
        assert_eq!(turn["query"].as_str().unwrap(), format!("{{\"collection\":\"visits\",\"pipeline\":{template}}}"), "the period template is preferred");

        let broken = serde_json::json!({"operations": [{"operation": "pipeline", "parameters": {
            "engine": "mongodb", "collection": "visits", "shape": "list", "pipeline": "not a pipeline"}}]});
        let turn = AppDatabase::turn_of("run-5", "질문".to_string(), "{}", &broken.to_string());
        assert!(turn.get("query").is_none(), "text that is not a JSON array is not passed on");
    }

    #[test]
    fn a_stored_pipeline_text_with_more_after_its_array_gives_no_correction_query() {
        // 글자는 그대로 이어 붙이므로 전체가 배열 하나일 때만 쓴다: 배열 뒤에 다른 키를 덧붙인 글자는 질의 문서의 컬렉션을 바꿀 수 없다.
        for text in [r#"[1],"collection":"other""#, r#"[{"$limit":1}] {"x":1}"#, r#"{"$limit":1}"#] {
            let plan = serde_json::json!({"operations": [{"operation": "pipeline", "parameters": {
                "engine": "mongodb", "collection": "visits", "shape": "list", "pipeline": text}}]});
            assert_eq!(AppDatabase::pipeline_query(&plan), None, "{text}");
            let turn = AppDatabase::turn_of("run-7", "질문".to_string(), "{}", &plan.to_string());
            assert!(turn.get("query").is_none(), "{text}");
            // 기간 자리 글자가 잘못됐으면 실행한 집계로 돌아간다(잘못된 글자는 쓰지 않는다).
            let relative = serde_json::json!({"operations": [{"operation": "pipeline", "parameters": {
                "engine": "mongodb", "collection": "visits", "shape": "list", "pipeline": "[{\"$limit\":1}]", "pipelineTemplate": text}}]});
            assert_eq!(AppDatabase::pipeline_query(&relative).as_deref(), Some(r#"{"collection":"visits","pipeline":[{"$limit":1}]}"#), "{text}");
        }
    }

    #[test]
    fn the_shared_mongodb_stored_plan_keeps_its_pipeline_text_through_the_plan_record() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../../tests/fixtures/contracts/mongodb-stored-plan.json")).unwrap();
        let text = fixture["plan"]["operations"][0]["parameters"]["pipeline"].as_str().unwrap().to_string();
        // 저장(plan_json)과 다시 읽기: 계획 기록 계약으로 읽고 쓰고 다시 읽는다.
        let record: AnalysisPlanRecord = serde_json::from_value(fixture["plan"].clone()).unwrap();
        let saved: AnalysisPlanRecord = serde_json::from_str(&serde_json::to_string(&record).unwrap()).unwrap();
        assert_eq!(saved.operations[0].parameters["pipeline"], text.as_str(), "the pipeline text comes back unchanged");
        let sort = &text[text.find("\"$sort\":").unwrap()..];
        let positions: Vec<usize> = fixture["sortKeys"].as_array().unwrap().iter()
            .map(|key| sort.find(&format!("\"{}\":", key.as_str().unwrap())).unwrap()).collect();
        assert!(positions.windows(2).all(|pair| pair[0] < pair[1]), "the sort keys stay in the written order");
        let turn = AppDatabase::turn_of("run-6", "많이 처방된 약".to_string(), "{}", &serde_json::to_string(&saved).unwrap());
        assert!(turn["query"].as_str().unwrap().ends_with(&format!("\"pipeline\":{text}}}")), "the correction sees the same text");
    }

    #[test]
    fn saving_an_analysis_with_a_dashboard_spec_does_not_create_a_dashboard() {
        let root = std::env::temp_dir().join(format!("aida-no-auto-dashboard-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let state = database.create_workspace("Sales".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let chart = serde_json::json!({"kind": "bar", "title": "revenue", "columns": ["city", "revenue"],
            "rows": [{"city": "Seoul", "revenue": 1}], "xField": "city", "yFields": ["revenue"], "reason": "r"});
        let response: crate::sidecar::SidecarAnalysisResponse = serde_json::from_value(serde_json::json!({
            "selectedSourceIds": [],
            "plan": {"sourceIds": [], "operations": [], "resultLimit": 100},
            "result": {"sourceIds": [], "executor": "duckdb-local", "columns": ["city", "revenue"],
                "rows": [{"city": "Seoul", "revenue": 1}], "rowLimit": 100, "truncated": false, "scannedRows": 1,
                "scanLimited": false, "appliedOperations": [], "coverage": "FULL", "executionDetail": {},
                "chartSpec": chart,
                "dashboardSpec": {"title": "Revenue", "primary": {"role": "primary", "priority": 0, "chartSpec": chart, "reason": "r"}}},
            "repaired": false,
            "repairNote": null
        }))
        .unwrap();
        let saved = database
            .save_analysis_run(state.selected_tab_id.unwrap(), "revenue by city".to_string(), response)
            .unwrap();
        assert_eq!(saved.analysis_runs.len(), 1);
        assert!(saved.project_dashboards.is_empty(), "an analysis never creates a dashboard");
        assert!(!root.join("projects").exists(), "no per-session dashboard files are written");
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    fn analysis_response(source_id: &str) -> crate::sidecar::SidecarAnalysisResponse {
        serde_json::from_value(serde_json::json!({
            "selectedSourceIds": [source_id],
            "plan": {"sourceIds": [source_id], "operations": [], "resultLimit": 100},
            "result": {"sourceIds": [source_id], "executor": "duckdb-local", "columns": ["region"],
                "rows": [{"region": "Seoul"}], "rowLimit": 100, "truncated": false, "scannedRows": 1,
                "scanLimited": false, "appliedOperations": [], "coverage": "FULL", "executionDetail": {}},
            "repaired": false,
            "repairNote": null
        }))
        .unwrap()
    }

    /// 분석이 도는 동안 사용자가 다른 프로젝트로 옮겨 가도(화면은 실행 중에 이동을 막지 않는다) 답과 실패 기록은 질문한 채팅의 프로젝트에 남고,
    /// 화면의 선택은 바뀌지 않는다. 그 사이 채팅이 지워졌으면 답을 저장하지 않는다.
    #[test]
    fn a_late_answer_stays_with_the_chat_that_asked_while_the_user_is_elsewhere() {
        let root = std::env::temp_dir().join(format!("aida-late-answer-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("sales.csv");
        std::fs::write(&csv, "region,amount\nSeoul,1\n").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("A".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let a = database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap();
        let (project_a, tab_a, source_id) = (a.selected_workspace_id.unwrap(), a.selected_tab_id.unwrap(), a.data_sources[0].id.clone());
        let b = database.create_workspace("B".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let (project_b, tab_b) = (b.selected_workspace_id.unwrap(), b.selected_tab_id.unwrap());

        let saved = database.save_analysis_run(tab_a.clone(), "total".to_string(), analysis_response(&source_id)).unwrap();
        assert_eq!((saved.selected_workspace_id.as_deref(), saved.selected_tab_id.as_deref()), (Some(project_b.as_str()), Some(tab_b.as_str())),
            "the screen stays where the user went");
        assert!(saved.analysis_runs.iter().all(|run| run.tab_id != tab_a), "B's screen does not show A's answer");
        let stored: (String, String) = database.lock().unwrap()
            .query_row("SELECT workspace_id, tab_id FROM analysis_runs WHERE request_text = 'total'", [], |row| Ok((row.get(0)?, row.get(1)?)))
            .unwrap();
        assert_eq!(stored, (project_a.clone(), tab_a.clone()));
        let back = database.select_workspace(project_a.clone()).unwrap();
        assert!(back.analysis_runs.iter().any(|run| run.tab_id == tab_a && run.request_text == "total"), "A shows it when the user returns");

        database.select_workspace(project_b.clone()).unwrap();
        database.record_failed_run(&tab_a, &serde_json::json!({ "stageSeconds": { "TOTAL": 3 } }), "failed").unwrap();
        let failed_in: Option<String> = database.lock().unwrap()
            .query_row("SELECT workspace_id FROM llm_usage_events WHERE outcome = 'FAILED'", [], |row| row.get(0))
            .unwrap();
        assert_eq!(failed_in.as_deref(), Some(project_a.as_str()), "a failed run's usage is the asking project's");

        database.select_workspace(project_a).unwrap();
        database.close_tab(tab_a.clone()).unwrap();
        let gone = database.save_analysis_run(tab_a, "after delete".to_string(), analysis_response(&source_id));
        assert!(gone.is_err(), "a deleted chat gets no answer");
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    /// "대시보드에 넣어 줘"(`DASHBOARD_ADD`)처럼 계산하지 않은 답도 모델을 불렀으면 사용량과 함께 저장되고, 이어서 만들기 제안이 남는다.
    /// 장부가 그 결과 값을 거부해 저장이 실패하면 대시보드 요청까지 가지 못한다.
    #[test]
    fn an_answer_that_only_adds_to_a_dashboard_is_saved_with_its_usage_and_then_applied() {
        let root = std::env::temp_dir().join(format!("aida-dashboard-add-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("sales.csv");
        std::fs::write(&csv, "region,amount
Seoul,1
").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Sales".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap();
        let (tab, source_id) = (state.selected_tab_id.clone().unwrap(), state.data_sources[0].id.clone());
        database.save_analysis_run(tab.clone(), "region".to_string(), analysis_response(&source_id)).unwrap();
        let first = database.snapshot().unwrap().analysis_runs[0].id.clone();

        let mut planning = llm_fixture()["planning"].clone();
        planning["outcome"] = serde_json::json!("DASHBOARD_ADD");
        planning["dashboardRequest"] = serde_json::json!({"runIds": [first], "create": true});
        let mut response = analysis_response(&source_id);
        response.result.rows.clear();
        response.result.planning = Some(planning);
        database.save_analysis_run(tab.clone(), "add it".to_string(), response).unwrap();
        assert!(database.apply_dashboard_request(&tab).unwrap());
        let state = database.snapshot().unwrap();
        let asked = state.analysis_runs.iter().find(|run| run.id != first).unwrap();
        assert_eq!(asked.result.planning.as_ref().unwrap()["dashboardOffer"]["runIds"], serde_json::json!([first]));
        assert!(state.project_dashboards.is_empty(), "the dashboard is made in the create dialog");
        let recorded: i64 = database.lock().unwrap()
            .query_row("SELECT COUNT(*) FROM llm_usage_events WHERE outcome = 'PLANNED'", [], |row| row.get(0))
            .unwrap();
        assert_eq!(recorded, 1);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_result_is_marked_stale_only_after_its_source_schema_changes() {
        let root = std::env::temp_dir().join(format!("aida-stale-result-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("sales.csv");
        std::fs::write(&csv, "region,amount
Seoul,1
").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Sales".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database
            .add_local_data_source_with_update_mode(csv.to_string_lossy().to_string(), crate::data_source::DataSourceUpdateMode::Auto)
            .unwrap();
        let source_id = state.data_sources[0].id.clone();

        let saved = database
            .save_analysis_run(state.selected_tab_id.clone().unwrap(), "total".to_string(), analysis_response(&source_id))
            .unwrap();
        assert!(saved.analysis_runs[0].stale_source_ids.is_empty(), "a fresh result is not stale");
        assert!(saved.analysis_runs[0].result.source_schema_fingerprints.as_ref().unwrap().contains_key(&source_id));

        // 같은 schema를 찾은 새로 고침은 결과를 최신으로 유지한다.
        let unchanged = database.refresh_source_metadata(source_id.clone()).unwrap();
        assert!(unchanged.analysis_runs[0].stale_source_ids.is_empty());

        std::fs::write(&csv, "region,amount,channel
Seoul,1,web
").unwrap();
        let changed = database.refresh_source_metadata(source_id.clone()).unwrap();
        assert_eq!(changed.analysis_runs[0].stale_source_ids, vec![source_id.clone()]);

        // 변경 뒤에 만든 결과는 다시 최신이고, 예전 결과는 오래됨으로 남는다.
        let again = database
            .save_analysis_run(changed.selected_tab_id.clone().unwrap(), "total again".to_string(), analysis_response(&source_id))
            .unwrap();
        // 같은 초에 만든 실행은 순서가 안정적이지 않으므로 요청으로 찾는다.
        let run = |text: &str| again.analysis_runs.iter().find(|run| run.request_text == text).unwrap();
        assert!(run("total again").stale_source_ids.is_empty());
        assert_eq!(run("total").stale_source_ids, vec![source_id]);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn runs_without_saved_fingerprints_are_never_reported_stale() {
        let current = std::collections::HashMap::from([("source-1".to_string(), "[\"CSV\",[]]".to_string())]);
        assert!(AppDatabase::stale_source_ids(None, &current).is_empty());
        let saved = std::collections::BTreeMap::from([("source-1".to_string(), "other".to_string()), ("gone".to_string(), "x".to_string())]);
        assert_eq!(AppDatabase::stale_source_ids(Some(&saved), &current), vec!["source-1".to_string()]);
    }

    /// `tests/fixtures/contracts/llm-connection.json`을 sidecar와 프론트엔드 테스트와 공유한다.
    fn llm_fixture() -> serde_json::Value {
        serde_json::from_str(include_str!("../../../tests/fixtures/contracts/llm-connection.json")).unwrap()
    }

    fn clarification_fixture() -> serde_json::Value {
        serde_json::from_str(include_str!("../../../tests/fixtures/contracts/analysis-clarification.json")).unwrap()
    }

    #[test]
    fn a_question_back_is_saved_and_restored_and_its_answer_travels_with_the_same_request() {
        // M17 후속 B단계: NEEDS_CLARIFICATION 실행은 저장되는 실행이다(사용량 장부는 PLANNED로 기록).
        // 사용자의 답은 요청과 함께 sidecar로 가며 경계에서 검사한다.
        let root = std::env::temp_dir().join(format!("aida-clarification-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("lines.csv");
        std::fs::write(&csv, "product,qty,price
snack,9,1000
cream,2,90000
").unwrap();
        let fixture = clarification_fixture();
        let request_text = fixture["requestText"].as_str().unwrap().to_string();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Shop".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database
            .add_local_data_source_with_update_mode(csv.to_string_lossy().to_string(), crate::data_source::DataSourceUpdateMode::Auto)
            .unwrap();
        let tab = state.selected_tab_id.unwrap();

        let asked: crate::sidecar::SidecarAnalysisResponse = serde_json::from_value(fixture["clarificationResponse"].clone()).unwrap();
        database.save_analysis_run(tab.clone(), request_text.clone(), asked).unwrap();
        let rows = usage_rows(&database);
        assert_eq!((rows.len(), rows[0].2.as_str(), rows[0].5), (1, "PLANNED", 2100), "booked as a planned run");

        let answer: crate::AnalysisClarificationAnswer = serde_json::from_value(fixture["clarification"].clone()).unwrap();
        let request = database.analysis_request_with_clarification(tab.clone(), request_text.clone(), Some(&answer)).unwrap();
        assert_eq!(request["clarification"], fixture["clarification"]);
        assert_eq!(request["requestText"], fixture["requestText"]);
        assert!(database.analysis_request(tab.clone(), request_text.clone()).unwrap().get("clarification").is_none(), "no answer, no field");
        let padded = crate::AnalysisClarificationAnswer { question: format!("  {}  ", answer.question), answer: " 매출 ".to_string() };
        assert_eq!(padded.validated().unwrap(), answer, "trimmed");
        for bad in [
            crate::AnalysisClarificationAnswer { question: answer.question.clone(), answer: "   ".to_string() },
            crate::AnalysisClarificationAnswer { question: "가".repeat(crate::MAX_CLARIFICATION_CHARS + 1), answer: "매출".to_string() },
        ] {
            assert!(database.analysis_request_with_clarification(tab.clone(), request_text.clone(), Some(&bad)).is_err());
        }
        drop(database);

        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let run = reopened.snapshot().unwrap().analysis_runs.into_iter().next().unwrap();
        let planning = run.result.planning.unwrap();
        assert_eq!(planning["outcome"], "NEEDS_CLARIFICATION");
        assert_eq!(planning["clarification"], fixture["askBack"], "the question and its answers survive a restart");
        assert_eq!(run.request_text, request_text);
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }

    /// `tests/fixtures/contracts/analysis-why-guide.json`을 sidecar 테스트와 공유한다.
    #[test]
    fn a_why_guide_is_saved_as_a_planned_run_and_restored_with_its_suggestions() {
        let root = std::env::temp_dir().join(format!("aida-why-guide-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("orders.csv");
        std::fs::write(&csv, "region,amount
north,10
").unwrap();
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../../tests/fixtures/contracts/analysis-why-guide.json")).unwrap();
        let request_text = fixture["requestText"].as_str().unwrap().to_string();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Shop".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database
            .add_local_data_source_with_update_mode(csv.to_string_lossy().to_string(), crate::data_source::DataSourceUpdateMode::Auto)
            .unwrap();
        let tab = state.selected_tab_id.unwrap();

        let guided: crate::sidecar::SidecarAnalysisResponse = serde_json::from_value(fixture["whyResponse"].clone()).unwrap();
        database.save_analysis_run(tab, request_text.clone(), guided).unwrap();
        let rows = usage_rows(&database);
        assert_eq!((rows.len(), rows[0].2.as_str(), rows[0].5), (1, "PLANNED", 1800), "booked as a planned run");
        drop(database);

        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let run = reopened.snapshot().unwrap().analysis_runs.into_iter().next().unwrap();
        let planning = run.result.planning.unwrap();
        assert_eq!(planning["outcome"], "WHY_UNSUPPORTED");
        assert_eq!(planning["whyGuide"]["suggestions"], fixture["suggestions"], "the suggestions survive a restart");
        assert!(run.result.rows.is_empty(), "nothing ran");
        assert_eq!(run.request_text, request_text);
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }

    fn usage_rows(database: &AppDatabase) -> Vec<(Option<String>, String, String, i64, i64, i64, i64)> {
        let connection = database.lock().unwrap();
        let mut statement = connection
            .prepare("SELECT analysis_run_id, model, outcome, calls, attempts, input_tokens, output_tokens FROM llm_usage_events ORDER BY created_at, rowid")
            .unwrap();
        let rows = statement
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?, row.get(5)?, row.get(6)?)))
            .unwrap();
        rows.collect::<Result<Vec<_>, _>>().unwrap()
    }

    #[test]
    fn a_model_written_query_is_saved_and_read_back_as_its_plan() {
        let root = std::env::temp_dir().join(format!("aida-sql-plan-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let state = database.create_workspace("Seats".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let tab = state.selected_tab_id.unwrap();
        let response: crate::sidecar::SidecarAnalysisResponse = serde_json::from_value(llm_fixture()["sqlPlanResponse"].clone()).unwrap();
        database.save_analysis_run(tab, "무료 좌석은 몇 석이야?".to_string(), response).unwrap();
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let runs = reopened.snapshot().unwrap().analysis_runs;
        let run = &runs[0];
        assert_eq!(run.plan.operations[0].operation, "sql");
        assert_eq!(run.plan.operations[0].parameters["engine"], "duckdb");
        let planning = run.result.planning.as_ref().unwrap();
        assert_eq!((planning["sqlChecks"]["outcome"].as_str(), planning["revisions"][0]["trigger"].as_str()), (Some("CORRECTED"), Some("RESULT_CHECK")));
        drop(reopened);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    /// 결과 상태(수정 실패와 남은 지적, 첫 질의와 달라진 기준)와 계산 근거(사용한 정의와 상태, 이번 계산 변경, 자동으로 넣지 않은 확인 조건과 그 이유)는
    /// 계획 기록에 그대로 저장되어 재시작 뒤에도 같다(`analysis-correction-outcome.json`, `calculation-overrides.json`,
    /// sidecar와 프론트엔드 테스트와 공유). Rust는 내용을 해석하지 않는다.
    #[test]
    fn the_correction_outcome_and_the_definitions_used_survive_a_restart() {
        let outcomes: serde_json::Value =
            serde_json::from_str(include_str!("../../../tests/fixtures/contracts/analysis-correction-outcome.json")).unwrap();
        let overrides: serde_json::Value =
            serde_json::from_str(include_str!("../../../tests/fixtures/contracts/calculation-overrides.json")).unwrap();
        let root = std::env::temp_dir().join(format!("aida-correction-outcome-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let state = database.create_workspace("Orders".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let tab = state.selected_tab_id.unwrap();
        for (question, outcome) in [("고친 결과", &outcomes["corrected"]), ("수정 실패", &outcomes["correctionFailed"])] {
            let mut response = llm_fixture()["sqlPlanResponse"].clone();
            response["result"]["planning"]["correction"] = outcome.clone();
            response["result"]["planning"]["sqlChecks"]["definitions"]["used"] = overrides["definitions"]["used"].clone();
            response["result"]["planning"]["sqlChecks"]["definitions"]["overrides"] = overrides["definitions"]["overrides"].clone();
            response["result"]["planning"]["sqlChecks"]["definitions"]["unappliedConditions"] = overrides["definitions"]["unappliedConditions"].clone();
            let response: crate::sidecar::SidecarAnalysisResponse = serde_json::from_value(response).unwrap();
            database.save_analysis_run(tab.clone(), question.to_string(), response).unwrap();
        }
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let runs = reopened.snapshot().unwrap().analysis_runs;
        let mut seen: Vec<serde_json::Value> = runs.iter().map(|run| run.result.planning.as_ref().unwrap()["correction"].clone()).collect();
        seen.sort_by_key(|value| value["status"].as_str().unwrap_or("").to_string());
        assert_eq!(seen, vec![outcomes["corrected"].clone(), outcomes["correctionFailed"].clone()]);
        for run in &runs {
            let definitions = &run.result.planning.as_ref().unwrap()["sqlChecks"]["definitions"];
            assert_eq!((&definitions["used"], &definitions["overrides"]), (&overrides["definitions"]["used"], &overrides["definitions"]["overrides"]));
            assert_eq!(definitions["unappliedConditions"], overrides["definitions"]["unappliedConditions"], "every reason (and none) comes back as sent");
        }
        drop(reopened);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    /// JavaScript 안전 범위를 넘는 정수는 정확한 텍스트로 와서 재시작 뒤에도 그대로 돌아온다. 안전한
    /// 정수는 숫자로 남는다(`tests/fixtures/contracts/large-integers.json`, sidecar와 프론트엔드 테스트와 공유).
    #[test]
    fn large_integers_are_stored_and_read_back_exactly() {
        let integers: serde_json::Value =
            serde_json::from_str(include_str!("../../../tests/fixtures/contracts/large-integers.json")).unwrap();
        let root = std::env::temp_dir().join(format!("aida-large-integers-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let state = database.create_workspace("Amounts".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let tab = state.selected_tab_id.unwrap();
        let mut response = llm_fixture()["sqlPlanResponse"].clone();
        response["result"]["columns"] = integers["columns"].clone();
        response["result"]["rows"] = serde_json::json!([integers["resultRow"].clone()]);
        response["result"]["rowCount"] = serde_json::json!(1);
        // sidecar가 쓰는 그대로: 텍스트 JSON 한 줄.
        let line = serde_json::to_string(&response).unwrap();
        let response: crate::sidecar::SidecarAnalysisResponse = serde_json::from_str(&line).unwrap();
        database.save_analysis_run(tab, "큰 금액".to_string(), response).unwrap();
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let runs = reopened.snapshot().unwrap().analysis_runs;
        assert_eq!(runs[0].result.rows[0], integers["resultRow"]);
        // 창이 받는 것은 직렬화된 상태다.
        let sent = serde_json::to_string(&runs[0].result.rows[0]).unwrap();
        assert!(sent.contains("\"beyond\":\"9007199254740993\"") && sent.contains("\"safe\":9007199254740991"), "{sent}");
        drop(reopened);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    /// 실패한 실행은 오류, 단계별 초, 사용량을 재시작 뒤에도 읽을 수 있는 장부 행 하나에 남긴다.
    /// backstop이 멈춘 실행(답이 없어 사용량 없음)은 오류, 시간, 설정된 모델을 남긴다.
    #[test]
    fn a_failed_run_keeps_its_error_stage_seconds_and_usage_after_a_restart() {
        let root = std::env::temp_dir().join(format!("aida-failed-run-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let tab = database.create_workspace("Shop".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap().selected_tab_id.unwrap();
        {
            let connection = database.lock().unwrap();
            AppDatabase::set_setting(&connection, "llm.model", "gpt-6-luna").unwrap();
        }
        let planning = llm_fixture()["planningWithStageSeconds"].clone();
        database.record_failed_run(&tab, &planning, crate::sidecar::ANALYSIS_OVERRUN).unwrap();
        database.record_failed_run(&tab, &serde_json::json!({ "stageSeconds": { "TOTAL": 345 } }), crate::sidecar::ANALYSIS_OVERRUN).unwrap();
        drop(database);

        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let connection = reopened.lock().unwrap();
        let mut statement = connection
            .prepare("SELECT model, outcome, input_tokens, error_message, stage_seconds_json FROM llm_usage_events ORDER BY created_at, rowid")
            .unwrap();
        let rows: Vec<(String, String, i64, Option<String>, Option<String>)> = statement
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?)))
            .unwrap()
            .collect::<Result<_, _>>()
            .unwrap();
        let seconds = |text: &Option<String>| serde_json::from_str::<serde_json::Value>(text.as_deref().unwrap()).unwrap();
        assert_eq!((rows[0].0.as_str(), rows[0].1.as_str(), rows[0].2), ("gpt-6.1-sol", "FAILED", planning["usage"]["inputTokens"].as_i64().unwrap()));
        assert_eq!(rows[0].3.as_deref(), Some(crate::sidecar::ANALYSIS_OVERRUN));
        assert_eq!(seconds(&rows[0].4), planning["stageSeconds"]);
        assert_eq!((rows[1].0.as_str(), rows[1].1.as_str(), rows[1].2), ("gpt-6-luna", "FAILED", 0));
        assert_eq!(rows[1].3.as_deref(), Some(crate::sidecar::ANALYSIS_OVERRUN));
        assert_eq!(seconds(&rows[1].4), serde_json::json!({ "TOTAL": 345 }));
        drop(statement);
        drop(connection);
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_no_data_answer_is_saved_as_a_run_and_every_gpt_run_is_in_the_usage_ledger() {
        let root = std::env::temp_dir().join(format!("aida-llm-usage-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let state = database.create_workspace("Shop".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let tab = state.selected_tab_id.unwrap();
        let fixture = llm_fixture();

        let no_data: crate::sidecar::SidecarAnalysisResponse = serde_json::from_value(fixture["noMatchingDataResponse"].clone()).unwrap();
        let state = database.save_analysis_run(tab.clone(), "고객 등급별 매출".to_string(), no_data).unwrap();
        let run = &state.analysis_runs[0];
        assert!(run.result.columns.is_empty() && run.plan.operations.is_empty());
        assert_eq!(run.result.planning.as_ref().unwrap()["outcome"], "NO_MATCHING_DATA");

        let mut planned = fixture["noMatchingDataResponse"].clone();
        planned["result"]["planning"] = fixture["planning"].clone();
        let planned: crate::sidecar::SidecarAnalysisResponse = serde_json::from_value(planned).unwrap();
        database.save_analysis_run(tab.clone(), "status별 amount 합계".to_string(), planned).unwrap();

        database.record_llm_usage(None, &fixture["failureWithPlanning"]["planning"], "FAILED").unwrap();
        assert!(database.record_llm_usage(None, &fixture["planning"], "SOMETHING").is_err());

        let rows = usage_rows(&database);
        assert_eq!(rows.len(), 3);
        assert_eq!((rows[0].0.as_deref(), rows[0].1.as_str(), rows[0].2.as_str(), rows[0].3, rows[0].5), (Some(run.id.as_str()), "gpt-6-luna", "NO_MATCHING_DATA", 1, 1180));
        assert_eq!((rows[1].2.as_str(), rows[1].3, rows[1].4, rows[1].5, rows[1].6), ("PLANNED", 2, 3, 5120, 640));
        assert_eq!((rows[2].0.as_deref(), rows[2].2.as_str(), rows[2].3, rows[2].4), (None, "FAILED", 2, 2));

        // 장부는 재시작 뒤에도 남고 요청 텍스트는 남기지 않는다.
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        assert_eq!(usage_rows(&reopened).len(), 3);
        let connection = reopened.lock().unwrap();
        // 토큰 세부: 계획 요약에 있으면 기록하고, 예전 요약은 0.
        let details: Vec<(i64, i64)> = connection
            .prepare("SELECT cached_input_tokens, reasoning_tokens FROM llm_usage_events ORDER BY created_at, rowid").unwrap()
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?))).unwrap().collect::<Result<_, _>>().unwrap();
        assert_eq!(details, vec![(0, 0), (1536, 448), (0, 0)]);
        let columns: Vec<String> = connection
            .prepare("SELECT name FROM pragma_table_info('llm_usage_events')").unwrap()
            .query_map([], |row| row.get(0)).unwrap().collect::<Result<_, _>>().unwrap();
        assert!(!columns.iter().any(|name| name.contains("request") || name.contains("key")), "{columns:?}");
        drop(connection);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_ledger_from_before_token_details_gains_the_columns_and_keeps_its_rows() {
        let root = std::env::temp_dir().join(format!("aida-llm-usage-migrate-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let path = root.join("workspace.sqlite3");
        {
            let old = rusqlite::Connection::open(&path).unwrap();
            old.execute_batch(
                "CREATE TABLE llm_usage_events (
                    id TEXT PRIMARY KEY NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, workspace_id TEXT, analysis_run_id TEXT,
                    provider TEXT NOT NULL, model TEXT NOT NULL,
                    outcome TEXT NOT NULL CHECK (outcome IN ('PLANNED', 'NO_MATCHING_DATA', 'FAILED')),
                    calls INTEGER NOT NULL, attempts INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL);
                 INSERT INTO llm_usage_events (id, provider, model, outcome, calls, attempts, input_tokens, output_tokens)
                 VALUES ('old', 'OPENAI', 'gpt-6-luna', 'PLANNED', 1, 1, 2086, 841);",
            )
            .unwrap();
        }
        let database = AppDatabase::open_at(path.clone()).unwrap();
        database.record_llm_usage(None, &llm_fixture()["planning"], "PLANNED").unwrap();
        let reopened = AppDatabase::open_at(path).unwrap();
        let connection = reopened.lock().unwrap();
        let rows: Vec<(String, i64, i64, i64)> = connection
            .prepare("SELECT id = 'old', input_tokens, cached_input_tokens, reasoning_tokens FROM llm_usage_events ORDER BY created_at, rowid").unwrap()
            .query_map([], |row| Ok((if row.get::<_, bool>(0)? { "old" } else { "new" }.to_string(), row.get(1)?, row.get(2)?, row.get(3)?))).unwrap()
            .collect::<Result<_, _>>().unwrap();
        assert_eq!(rows, vec![("old".to_string(), 2086, 0, 0), ("new".to_string(), 5120, 1536, 448)]);
        drop(connection);
        let _ = std::fs::remove_dir_all(root);
    }

    /// `tests/fixtures/contracts/interpretation-result.json`을 sidecar 테스트와 공유한다.
    #[test]
    fn an_interpretation_with_deep_mode_fields_and_facts_survives_saving_and_a_restart() {
        let root = std::env::temp_dir().join(format!("aida-interpretation-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let state = database.create_workspace("Shop".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/interpretation-result.json")).unwrap();
        for name in ["deep", "standardWithoutFacts"] {
            let mut response = llm_fixture()["noMatchingDataResponse"].clone();
            response["result"]["insight"] = fixture[name].clone();
            let response: crate::sidecar::SidecarAnalysisResponse = serde_json::from_value(response).unwrap();
            database.save_analysis_run(state.selected_tab_id.clone().unwrap(), name.to_string(), response).unwrap();
        }
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let runs = reopened.snapshot().unwrap().analysis_runs;
        for name in ["deep", "standardWithoutFacts"] {
            let run = runs.iter().find(|run| run.request_text == name).unwrap();
            assert_eq!(run.result.insight.as_ref().unwrap(), &fixture[name], "{name}");
        }
        drop(reopened);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_run_planned_without_gpt_adds_nothing_to_the_usage_ledger() {
        let root = std::env::temp_dir().join(format!("aida-llm-usage-none-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let state = database.create_workspace("Shop".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let mut keyword = llm_fixture()["noMatchingDataResponse"].clone();
        keyword["result"].as_object_mut().unwrap().remove("planning");
        let keyword: crate::sidecar::SidecarAnalysisResponse = serde_json::from_value(keyword).unwrap();
        database.save_analysis_run(state.selected_tab_id.unwrap(), "q".to_string(), keyword).unwrap();
        assert!(usage_rows(&database).is_empty());
        let _ = std::fs::remove_dir_all(root);
    }
}
