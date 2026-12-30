//! 소스 메모: 데이터 소스를 아는 사람이 그것에 대해 쓴 자유 텍스트(지표 정의, 뺄 행,
//! 어느 테이블이 기준인지)와, 저장할 때 sidecar가 그것에서 이해한 것.
//! 자체 테이블에 저장해서 기존 데이터 소스와 데이터베이스를 바꾸지 않고 읽게 한다. 메모는
//! 데이터에 대한 메타데이터이며 행이나 credential이 아니다. 소스를 지우면 메모도 지워진다.

use rusqlite::{params, Connection, OptionalExtension};
use serde_json::Value;

use crate::contracts::{SourceNote, WorkspaceState};
use crate::data_source::profile_source;

use super::{saved_text, AppDatabase};

/// 메모 이해 하나의 입력: 메모 글과 비어 있지 않은 컬럼 규칙(sidecar `note_hash`와 같은 정규화). 요청을 만들 때 기억해 두고,
/// 이해를 저장할 때 지금 입력과 같은지 본다.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct NoteUnderstandingBasis {
    note: String,
    rules: Vec<(String, String)>,
}

impl NoteUnderstandingBasis {
    fn of(note: &str, source: &crate::data_source::DataSource) -> Self {
        let mut rules: Vec<(String, String)> = source
            .column_metadata
            .iter()
            .filter(|item| !item.rule.trim().is_empty())
            .map(|item| (item.field_name.clone(), item.rule.trim().to_string()))
            .collect();
        rules.sort();
        Self { note: note.trim().to_string(), rules }
    }
}

/// 이보다 긴 메모는 거부한다(소스의 모든 분석과 함께 모델에 보내진다).
pub(super) const MAX_SOURCE_NOTE_CHARACTERS: usize = 4_000;

impl AppDatabase {
    /// 선택한 프로젝트 소스의 메모를 저장한다. 예전 메모에서 이해한 것은 지운다.
    /// 사용자가 질문에서 계속 지킬 규칙으로 말한 것("앞으로 매출은 환불 빼고", sidecar `follow_up`의 `rule`)을 소스 메모 끝에 더한다
    /// (2026-11-25 "답 먼저" 계획 §5). 같은 글이 이미 있으면 더하지 않는다. 더했으면 true다.
    pub fn append_rule_to_note(&self, source_id: &str, rule: &str) -> Result<bool, String> {
        let rule = rule.trim();
        if rule.is_empty() {
            return Ok(false);
        }
        let current = {
            let connection = self.lock()?;
            Self::selected_workspace_of_source(&connection, source_id)?;
            Self::source_note_text(&connection, source_id)?
        };
        if current.contains(rule) {
            return Ok(false);
        }
        let note = if current.trim().is_empty() { rule.to_string() } else { format!("{}\n{rule}", current.trim_end()) };
        self.save_source_note(source_id, &note)?;
        Ok(true)
    }

    /// 답의 `planning.followUp.rule`(사용자가 계속 지킬 규칙)을 답이 읽은 첫 소스의 메모에 더하고, 실제 결과를 같은 기록에
    /// `ruleSaved`로 남긴다: ADDED(더함), ALREADY_IN_NOTE(같은 글이 이미 있음), FAILED(소스가 없거나 저장 실패, 예: 메모 길이 제한).
    /// 화면은 이 결과대로만 "메모에 더했다"고 말한다. 더했으면 다시 이해할 소스를 돌려준다. 규칙이 없으면 아무것도 하지 않는다.
    pub fn apply_follow_up_rule(&self, planning: &mut Option<Value>, selected_source_ids: &[String]) -> Option<String> {
        let rule = planning.as_ref()?.get("followUp")?.get("rule")?.as_str()?.trim().to_string();
        if rule.is_empty() {
            return None;
        }
        let source_id = selected_source_ids.first().cloned();
        let (outcome, added) = match source_id.as_deref().map(|source_id| self.append_rule_to_note(source_id, &rule)) {
            Some(Ok(true)) => ("ADDED", source_id.clone()),
            Some(Ok(false)) => ("ALREADY_IN_NOTE", None),
            Some(Err(_)) | None => ("FAILED", None),
        };
        if let Some(follow_up) = planning.as_mut().and_then(|planning| planning.get_mut("followUp")).and_then(Value::as_object_mut) {
            follow_up.insert("ruleSaved".to_string(), Value::String(outcome.to_string()));
        }
        added
    }

    pub fn save_source_note(&self, source_id: &str, note: &str) -> Result<(), String> {
        let note = note.trim();
        if note.chars().count() > MAX_SOURCE_NOTE_CHARACTERS {
            return Err("A data note cannot exceed 4,000 characters.".to_string());
        }
        let connection = self.lock()?;
        let workspace_id = Self::selected_workspace_of_source(&connection, source_id)?;
        connection
            .execute(
                "INSERT INTO source_notes (source_id, workspace_id, note, definitions_json, updated_at)
                 VALUES (?1, ?2, ?3, NULL, CURRENT_TIMESTAMP)
                 ON CONFLICT(source_id) DO UPDATE SET note = excluded.note, definitions_json = NULL, updated_at = CURRENT_TIMESTAMP",
                params![source_id, workspace_id, note],
            )
            .map_err(|_| "Unable to save the data note.".to_string())?;
        Ok(())
    }

    /// `understand-notes`의 sidecar 입력: GPT 연결과, 메모와 컬럼 규칙이 담긴 소스 메타데이터.
    /// `previous`(메모를 바꾸기 전의 정의)가 있으면 함께 보내 sidecar가 사용자가 확인한 것을 잇게 한다.
    /// 이해할 것이 없거나 GPT 연결이 없으면 None.
    pub fn source_note_request(&self, source_id: &str, previous: Option<&Value>) -> Result<Option<(Value, NoteUnderstandingBasis)>, String> {
        let connection = self.lock()?;
        let workspace_id = Self::selected_workspace_of_source(&connection, source_id)?;
        let source = Self::data_sources_for(&connection, &workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| "The requested Data Source does not exist in this Workspace.".to_string())?;
        let mut metadata = serde_json::to_value(profile_source(&source)?)
            .map_err(|_| "Unable to prepare the data note.".to_string())?;
        let note = Self::source_note_text(&connection, source_id)?;
        let has_rules = source.column_metadata.iter().any(|item| !item.rule.trim().is_empty());
        if note.is_empty() && !has_rules {
            return Ok(None);
        }
        let basis = NoteUnderstandingBasis::of(&note, &source);
        metadata["sourceNote"] = Value::String(note);
        #[cfg(target_os = "windows")]
        if let Some(llm) = Self::llm_analysis_config(&connection)? {
            return Ok(Some((note_request(llm, metadata, previous), basis)));
        }
        #[cfg(not(target_os = "windows"))]
        let _ = basis;
        Ok(None)
    }

    /// 소스의 지금 이해 입력(메모와 컬럼 규칙). 소스가 지금 선택한 프로젝트에 없으면 None.
    fn current_note_basis(connection: &Connection, source_id: &str) -> Result<Option<NoteUnderstandingBasis>, String> {
        let Ok(workspace_id) = Self::selected_workspace_of_source(connection, source_id) else { return Ok(None) };
        let Some(source) = Self::data_sources_for(connection, &workspace_id)?.into_iter().find(|source| source.id == source_id) else {
            return Ok(None);
        };
        Ok(Some(NoteUnderstandingBasis::of(&Self::source_note_text(connection, source_id)?, &source)))
    }

    /// sidecar가 이해한 것(정의와, 그것을 만든 메모와 규칙의 hash)을 유지한다. 이해는 모델 호출이라 늦게 끝날 수 있다: 요청을 만든 뒤
    /// 메모나 규칙이 바뀌었으면(`basis`가 지금 입력과 다름) 저장하지 않는다. 바뀐 입력의 이해가 따로 오며, 늦은 앞 이해가 그것을 덮으면 안 된다.
    /// 저장했으면 true.
    pub fn save_note_definitions(&self, source_id: &str, basis: &NoteUnderstandingBasis, understood: &Value) -> Result<bool, String> {
        let Some(definitions) = understood.get("definitions").filter(|value| value.is_object()) else {
            return Ok(false);
        };
        let mut definitions = definitions.clone();
        if let Some(hash) = understood.get("noteHash").and_then(Value::as_str) {
            definitions["noteHash"] = Value::String(hash.to_string());
        }
        let json = serde_json::to_string(&definitions).map_err(|_| "Unable to save the understood note.".to_string())?;
        if json.len() > 64 * 1024 {
            return Err("The understood note is too large to save.".to_string());
        }
        let connection = self.lock()?;
        if Self::current_note_basis(&connection, source_id)?.as_ref() != Some(basis) {
            return Ok(false);
        }
        connection
            .execute("UPDATE source_notes SET definitions_json = ?1 WHERE source_id = ?2", params![json, source_id])
            .map_err(|_| "Unable to save the understood note.".to_string())?;
        Ok(true)
    }

    /// 소스 메모에서 지금 이해된 정의(없으면 None). 메모를 바꾸기 전에 읽어 확인 상태를 잇는 데 쓴다.
    pub fn note_definitions(&self, source_id: &str) -> Result<Option<Value>, String> {
        let connection = self.lock()?;
        Self::selected_workspace_of_source(&connection, source_id)?;
        Self::stored_definitions(&connection, source_id)
    }

    /// 사용자가 정의 하나(지표는 이름, 조건은 그 식으로 찾는다)를 확인하거나 확인을 거둔다. 상태만 바꾸며
    /// 계산은 그대로다. 확인한 지표의 "바뀜" 알림은 지운다. 메모를 다시 이해하면 sidecar가 이 상태를 잇는다.
    pub fn set_note_definition_confirmed(&self, source_id: &str, kind: &str, key: &str, confirmed: bool) -> Result<WorkspaceState, String> {
        let connection = self.lock()?;
        Self::selected_workspace_of_source(&connection, source_id)?;
        let mut definitions = Self::stored_definitions(&connection, source_id)?
            .ok_or_else(|| "This data note has no understood definitions to confirm.".to_string())?;
        let (list, field) = match kind {
            "METRIC" => ("metrics", "name"),
            "CONDITION" => ("conditions", "condition"),
            _ => return Err("Only a metric or a condition can be confirmed.".to_string()),
        };
        let item = definitions[list]
            .as_array_mut()
            .and_then(|items| items.iter_mut().find(|item| item[field].as_str() == Some(key)))
            .ok_or_else(|| "The definition to confirm was not found in this data note.".to_string())?;
        item["status"] = Value::String(if confirmed { "CONFIRMED" } else { "DRAFT" }.to_string());
        if confirmed {
            if let Some(changes) = definitions["changes"].as_array_mut() {
                changes.retain(|change| !(change["kind"].as_str() == Some(kind) && change["name"].as_str() == Some(key) && change["change"] == "CHANGED"));
            }
        }
        let json = serde_json::to_string(&definitions).map_err(|_| "Unable to save the confirmation.".to_string())?;
        connection
            .execute("UPDATE source_notes SET definitions_json = ?1 WHERE source_id = ?2", params![json, source_id])
            .map_err(|_| "Unable to save the confirmation.".to_string())?;
        drop(connection);
        self.snapshot()
    }

    fn stored_definitions(connection: &Connection, source_id: &str) -> Result<Option<Value>, String> {
        let text: Option<Option<String>> = connection
            .query_row("SELECT definitions_json FROM source_notes WHERE source_id = ?1", params![source_id], |row| row.get(0))
            .optional()
            .map_err(|_| "Unable to read the data note.".to_string())?;
        Ok(text.flatten().and_then(|text| serde_json::from_str::<Value>(&text).ok()).filter(Value::is_object))
    }

    /// workspace 상태를 위한 프로젝트 소스의 메모.
    pub(super) fn source_notes_for(connection: &Connection, workspace_id: &str) -> Result<Vec<SourceNote>, String> {
        let mut statement = connection
            .prepare("SELECT source_id, note, definitions_json, updated_at FROM source_notes WHERE workspace_id = ?1 ORDER BY source_id")
            .map_err(|_| "Unable to read data notes.".to_string())?;
        let rows = statement
            .query_map(params![workspace_id], |row| {
                Ok((row.get::<_, String>(0)?, saved_text(row, 1), row.get::<_, Option<String>>(2).ok().flatten(), saved_text(row, 3)))
            })
            .map_err(|_| "Unable to read data notes.".to_string())?;
        rows.map(|row| {
            let (source_id, note, definitions, updated_at) = row.map_err(|_| "Unable to read data notes.".to_string())?;
            Ok(SourceNote {
                source_id,
                note,
                definitions: definitions.and_then(|text| serde_json::from_str(&text).ok()),
                updated_at,
            })
        })
        .collect()
    }

    /// 소스의 분석 메타데이터에 더하는 메모와 그것에서 이해한 것.
    pub(super) fn with_source_note(connection: &Connection, source_id: &str, metadata: &mut Value) -> Result<(), String> {
        let row: Option<(String, Option<String>)> = connection
            .query_row("SELECT note, definitions_json FROM source_notes WHERE source_id = ?1", params![source_id], |row| Ok((saved_text(row, 0), row.get(1).ok().flatten())))
            .optional()
            .map_err(|_| "Unable to read the data note.".to_string())?;
        if let Some((note, definitions)) = row {
            metadata["sourceNote"] = Value::String(note);
            if let Some(definitions) = definitions.and_then(|text| serde_json::from_str::<Value>(&text).ok()) {
                metadata["noteDefinitions"] = definitions;
            }
        }
        Ok(())
    }

    /// planner의 풀이 예시, 질문당 하나: 사용자가 저장한 답(`checkedBy: USER`, 최근에 저장한 것부터)이 먼저이고, 그다음이
    /// 프로젝트에서 경고 없이 끝난 이전 답(`checkedBy: AIDA`, 새것부터). 깨끗하게 끝난 답은 SQL planner가 다시 쓸 기록
    /// `planning.reuse.replay`를, MongoDB planner가 `planning.checkedClean`을 남긴 답이다. 예시는 SQL 답이면 `sql`, MongoDB 답이면
    /// 시작 `collection`과 저장 집계 글자 `pipeline`(키 순서 그대로, 상대 기간이 있으면 기간 자리를 둔 `pipelineTemplate`)을 담는다
    /// (tests/fixtures/contracts/verified-examples.json). 저장하지 않은 답 중 수정 실패·경고 유지·되묻기·오류로 끝난 답과, 정정이 가리키는 답은 예시가 아니다.
    pub(super) fn verified_examples_for(connection: &Connection, workspace_id: &str) -> Result<Vec<Value>, String> {
        let unreadable = |_| "Unable to read earlier answers.".to_string();
        let mut statement = connection
            .prepare(
                "SELECT id, request_text, plan_json, result_json, confirmed_at FROM analysis_runs WHERE workspace_id = ?1
                 ORDER BY confirmed_at IS NULL, confirmed_at DESC, created_at DESC, id DESC LIMIT ?2",
            )
            .map_err(unreadable)?;
        let rows = statement
            .query_map(params![workspace_id, MAX_SCANNED_RUNS as i64], |row| Ok(<(String, String, String, String, Option<String>)>::try_from(row).ok()))
            .map_err(unreadable)?;
        let mut examples = Vec::new();
        let mut seen = std::collections::HashSet::new();
        let rows = rows
            .filter_map(Result::transpose)
            .map(|row| row.map(|(id, asked, plan, result, confirmed_at)| (id, asked, plan, serde_json::from_str::<Value>(&result).unwrap_or(Value::Null), confirmed_at)))
            .collect::<Result<Vec<_>, _>>()
            .map_err(unreadable)?;
        // 사용자가 고친 답(CORRECTION이 `previousRunId`로 가리킴)은 저장하지 않았으면 예시가 아니다: 고친 계산이 대신한다. 읽은 후보 전체에서 먼저 모은다
        // (같은 초에 저장된 두 답의 순서는 정해지지 않으므로 읽는 순서에 기대지 않는다).
        let corrected = rows
            .iter()
            .filter(|(_, _, _, result, _)| result["planning"]["followUp"]["kind"] == "CORRECTION")
            .filter_map(|(_, _, _, result, _)| result["planning"]["followUp"]["previousRunId"].as_str().map(str::to_string))
            .collect::<std::collections::HashSet<_>>();
        for (id, asked, plan, result, confirmed_at) in rows {
            if examples.len() >= MAX_EXAMPLES {
                break;
            }
            // `previousRunId`는 마지막 답을 가리키는 짐작이므로 사용자가 저장한 답은 빼지 않는다.
            if confirmed_at.is_none() && corrected.contains(&id) {
                continue;
            }
            let follow_up = &result["planning"]["followUp"];
            // 고친 답·이어진 질문의 예시 질문은 사용자가 친 말("교환도 포함해서 다시")이 아니라 채팅 없이 읽히는 질문이다.
            let question = follow_up["question"].as_str().filter(|text| !text.trim().is_empty()).map(str::to_string).unwrap_or(asked);
            let clean = result["planning"]["reuse"]["replay"].is_object() || result["planning"]["checkedClean"] == Value::Bool(true);
            let checked_by = if confirmed_at.is_some() { "USER" } else if clean { "AIDA" } else { continue };
            if let Some(mut example) = plan_example(&plan) {
                if seen.insert(question.clone()) {
                    example["question"] = Value::String(question);
                    example["checkedBy"] = Value::String(checked_by.to_string());
                    examples.push(example);
                }
            }
        }
        Ok(examples)
    }

    pub(super) fn source_note_text(connection: &Connection, source_id: &str) -> Result<String, String> {
        connection
            .query_row("SELECT note FROM source_notes WHERE source_id = ?1", params![source_id], |row| row.get(0))
            .optional()
            .map(|note: Option<String>| note.unwrap_or_default())
            .map_err(|_| "Unable to read the data note.".to_string())
    }

    pub(super) fn selected_workspace_of_source(connection: &Connection, source_id: &str) -> Result<String, String> {
        let workspace_id = Self::setting(connection, "selected_workspace_id")?.ok_or_else(|| "No Workspace is selected.".to_string())?;
        let exists: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM data_sources WHERE id = ?1 AND workspace_id = ?2)",
                params![source_id, workspace_id],
                |row| row.get(0),
            )
            .map_err(|_| "Unable to locate the Data Source.".to_string())?;
        if !exists {
            return Err("The requested Data Source does not exist in this Workspace.".to_string());
        }
        Ok(workspace_id)
    }
}

/// `understand-notes` 요청 본문. 예전 정의는 객체일 때만 싣는다.
fn note_request(llm: Value, metadata: Value, previous: Option<&Value>) -> Value {
    let mut request = serde_json::json!({"llm": llm, "source": metadata});
    if let Some(previous) = previous.filter(|value| value.is_object()) {
        request["previousDefinitions"] = previous.clone();
    }
    request
}

/// planner 후보로 보내는 예시 수(요청마다 가장 비슷한 몇 개를 고른다).
const MAX_EXAMPLES: usize = 30;
/// 살펴보는 확인된 답 수.
const MAX_SCANNED_RUNS: usize = 200;

/// 저장 계획의 풀이: SQL이면 `{"sql"}`, MongoDB 집계면 `{"collection", "pipeline"}`. 집계는 글자로 저장된 것만 쓴다(예전 객체 배열은
/// 이 구조체를 거치며 키 순서를 잃었을 수 있어 예시로 보내지 않는다). 그 밖의 계획(블록 계획 등)은 예시가 아니다.
fn plan_example(plan: &str) -> Option<Value> {
    let plan = serde_json::from_str::<Value>(plan).ok()?;
    let operation = &plan["operations"][0];
    let parameters = &operation["parameters"];
    if operation["operation"] == "sql" {
        return parameters["statement"].as_str().map(|sql| serde_json::json!({"sql": sql}));
    }
    if operation["operation"] != "pipeline" {
        return None;
    }
    let collection = parameters["collection"].as_str().filter(|name| !name.is_empty())?;
    let pipeline = parameters["pipelineTemplate"].as_str().or_else(|| parameters["pipeline"].as_str()).filter(|text| !text.trim().is_empty())?;
    Some(serde_json::json!({"collection": collection, "pipeline": pipeline}))
}

#[cfg(test)]
mod tests {
    use crate::WorkspaceAccessModel;
    use super::*;
    use uuid::Uuid;

    /// 지금 메모와 규칙의 이해 입력(GPT 연결 없는 테스트에서 요청 대신 쓴다).
    fn basis_now(database: &AppDatabase, source_id: &str) -> NoteUnderstandingBasis {
        AppDatabase::current_note_basis(&database.lock().unwrap(), source_id).unwrap().unwrap()
    }

    #[test]
    fn earlier_clean_answers_and_legacy_confirmations_become_examples_one_per_question() {
        // 2026-11-25 "답 먼저" 계획: 확인 단계 없이 정상으로 끝난 이전 답(다시 쓸 기록이 있는 답)이 예시다. 예전 확인 표시도 읽는다.
        let root = std::env::temp_dir().join(format!("aida-earlier-examples-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("sales.csv");
        std::fs::write(&csv, "store,amount\nS1,100\n").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Sales".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap();
        let (workspace, tab) = (state.selected_workspace_id.unwrap(), state.selected_tab_id.unwrap());
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/analysis-run-confirmation.json")).unwrap();
        {
            let connection = database.lock().unwrap();
            let run = |id: &str, question: &str, sql: &str, at: &str, clean: bool| {
                let mut plan = fixture["confirmedRun"]["plan"].clone();
                plan["operations"] = serde_json::json!([{"operation": "sql", "parameters": {"statement": sql}}]);
                let mut result = fixture["confirmedRun"]["result"].clone();
                if clean {
                    result["planning"] = serde_json::json!({"reuse": {"planKey": "v1-x", "replay": {"answer": {"sql": sql}, "tables": [], "single": true, "reading": "", "chart": false}}});
                }
                connection.execute(
                    "INSERT INTO analysis_runs (id, tab_id, workspace_id, request_text, selected_source_ids_json, plan_json, result_json, created_at)
                     VALUES (?1, ?2, ?3, ?4, '[]', ?5, ?6, ?7)",
                    params![id, tab, workspace, question, plan.to_string(), result.to_string(), at],
                ).unwrap();
            };
            run("r1", "store totals by month", "SELECT 1 AS warned", "2026-11-01 09:00:00", false);
            run("r2", "refund rate by store", "SELECT 2 AS clean_latest", "2026-11-01 09:01:00", true);
            run("r3", "refund rate by store", "SELECT 3 AS clean_earlier", "2026-11-01 08:00:00", true);
            run("r4", "orders by day", "SELECT 4 AS confirmed_long_ago", "2026-10-01 08:00:00", false);
        }
        database.set_analysis_run_confirmed("r4".to_string(), true).unwrap();
        drop(database);
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let connection = reopened.lock().unwrap();
        let examples = AppDatabase::verified_examples_for(&connection, &workspace).unwrap();
        let listed: Vec<(&str, &str)> = examples.iter().map(|item| (item["sql"].as_str().unwrap(), item["checkedBy"].as_str().unwrap())).collect();
        assert_eq!(listed, vec![("SELECT 4 AS confirmed_long_ago", "USER"), ("SELECT 2 AS clean_latest", "AIDA")],
                   "saved answers first, then the latest clean answer per question; an unsaved answer that did not end cleanly is not one");
        drop(connection);
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_corrected_answer_is_the_example_under_its_rewritten_question_and_the_answer_it_corrected_is_not() {
        // 정정한 답의 예시 질문은 사용자가 친 정정 문장이 아니라 채팅 없이 읽히는 질문이다. 정정으로 대체된 답은 예시가 아니다
        // (틀린 테이블을 쓴 풀이가 비슷한 질문에 다시 쓰이지 않게).
        let root = std::env::temp_dir().join(format!("aida-corrected-examples-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("order_items.csv");
        std::fs::write(&csv, "ordered_at,coupon_discount\n2026-10-03 10:00:00,300\n").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Coupons".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap();
        let (workspace, tab) = (state.selected_workspace_id.unwrap(), state.selected_tab_id.unwrap());
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/analysis-run-confirmation.json")).unwrap();
        let connection = database.lock().unwrap();
        let run = |id: &str, asked: &str, sql: &str, at: &str, follow_up: Option<serde_json::Value>| {
            let mut plan = fixture["confirmedRun"]["plan"].clone();
            plan["operations"] = serde_json::json!([{"operation": "sql", "parameters": {"statement": sql}}]);
            let mut result = fixture["confirmedRun"]["result"].clone();
            result["planning"] = serde_json::json!({"reuse": {"planKey": "v1-x", "replay": {"answer": {"sql": sql}, "tables": [], "single": true, "reading": "", "chart": false}}});
            if let Some(follow_up) = follow_up {
                result["planning"]["followUp"] = follow_up;
            }
            connection.execute(
                "INSERT INTO analysis_runs (id, tab_id, workspace_id, request_text, selected_source_ids_json, plan_json, result_json, created_at)
                 VALUES (?1, ?2, ?3, ?4, '[]', ?5, ?6, ?7)",
                params![id, tab, workspace, asked, plan.to_string(), result.to_string(), at],
            ).unwrap();
        };
        let follow_up = support_follow_up();
        // 같은 초에 저장되고, id 순서로는 고쳐진 답("z-wrong")이 고친 답("a-fixed")보다 먼저 읽힌다.
        run("z-wrong", "10월 주문에 적용된 쿠폰 할인 총액", "SELECT 0 AS from_redemptions", "2026-11-27 09:00:00", None);
        run("a-fixed", follow_up["asked"].as_str().unwrap(), "SELECT 1 AS from_order_items", "2026-11-27 09:00:00", Some(follow_up.clone()));
        run("other", "10월 주문 건수", "SELECT 2 AS orders", "2026-11-27 08:00:00", None);
        let examples = AppDatabase::verified_examples_for(&connection, &workspace).unwrap();
        let listed: Vec<(&str, &str)> = examples.iter().map(|item| (item["question"].as_str().unwrap(), item["sql"].as_str().unwrap())).collect();
        assert_eq!(listed, vec![(follow_up["question"].as_str().unwrap(), "SELECT 1 AS from_order_items"), ("10월 주문 건수", "SELECT 2 AS orders")]);
        drop(connection);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn mongodb_answers_saved_or_checked_clean_become_examples_with_their_pipeline_text() {
        // MongoDB 답은 다시 쓸 기록이 없어 planning.checkedClean으로 깨끗하게 끝났음을 알린다. 예시는 시작 컬렉션과 저장 집계 글자
        // (기간 자리가 있으면 그것)이며 글자 그대로라 $sort 키 순서가 남는다. 경고가 남은 답과 예전 객체 배열 집계는 예시가 아니다.
        let root = std::env::temp_dir().join(format!("aida-mongo-examples-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("orders.csv");
        std::fs::write(&csv, "region,total\nNorth,10\n").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Orders".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap();
        let (workspace, tab) = (state.selected_workspace_id.unwrap(), state.selected_tab_id.unwrap());
        let base: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/analysis-run-confirmation.json")).unwrap();
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/verified-examples.json")).unwrap();
        for run in fixture["runs"].as_array().unwrap() {
            let mut result = base["confirmedRun"]["result"].clone();
            result["planning"] = run["planning"].clone();
            database.lock().unwrap().execute(
                "INSERT INTO analysis_runs (id, tab_id, workspace_id, request_text, selected_source_ids_json, plan_json, result_json, created_at)
                 VALUES (?1, ?2, ?3, ?4, '[]', ?5, ?6, ?7)",
                params![run["id"].as_str().unwrap(), tab, workspace, run["question"].as_str().unwrap(), run["plan"].to_string(), result.to_string(),
                        run["createdAt"].as_str().unwrap()],
            ).unwrap();
            if run["confirmed"] == true {
                database.set_analysis_run_confirmed(run["id"].as_str().unwrap().to_string(), true).unwrap();
            }
        }
        drop(database);
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let connection = reopened.lock().unwrap();
        let examples = AppDatabase::verified_examples_for(&connection, &workspace).unwrap();
        assert_eq!(serde_json::Value::Array(examples.clone()), fixture["verifiedExamples"]);
        for example in &examples {
            let text = example["pipeline"].as_str().unwrap();
            let sort = &text[text.find("\"$sort\":").unwrap()..];
            let positions: Vec<usize> = fixture["sortKeys"].as_array().unwrap().iter()
                .map(|key| sort.find(&format!("\"{}\":", key.as_str().unwrap())).unwrap()).collect();
            assert!(positions.windows(2).all(|pair| pair[0] < pair[1]), "the sort keys stay in the written order");
        }
        drop(connection);
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }

    /// 정정 답의 기록(tests/fixtures/contracts/answer-preferences.json의 followUp, 이전 답 id를 "z-wrong"으로).
    fn support_follow_up() -> serde_json::Value {
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/answer-preferences.json")).unwrap();
        let mut follow_up = fixture["result"]["planning"]["followUp"].clone();
        follow_up["previousRunId"] = serde_json::Value::String("z-wrong".to_string());
        follow_up
    }

    #[test]
    fn a_note_survives_a_restart_and_reaches_the_analysis_metadata() {
        let root = std::env::temp_dir().join(format!("aida-source-note-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("sales.csv");
        std::fs::write(&csv, "store,amount,refund\nS1,100,10\n").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Sales".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database
            .add_local_data_source_with_update_mode(csv.to_string_lossy().to_string(), crate::data_source::DataSourceUpdateMode::Auto)
            .unwrap();
        let source_id = state.data_sources[0].id.clone();
        assert!(database.save_source_note(&source_id, &"x".repeat(MAX_SOURCE_NOTE_CHARACTERS + 1)).is_err());
        database.save_source_note(&source_id, "  순매출은 amount - refund  ").unwrap();
        database
            .save_note_definitions(&source_id, &basis_now(&database, &source_id), &serde_json::json!({"definitions": {"metrics": [], "conditions": [], "summary": ["순매출 = amount - refund"]}, "noteHash": "abc"}))
            .unwrap();
        drop(database);

        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let notes = reopened.snapshot().unwrap().source_notes;
        assert_eq!((notes.len(), notes[0].note.as_str()), (1, "순매출은 amount - refund"));
        assert_eq!(notes[0].definitions.as_ref().unwrap()["noteHash"], "abc");
        let tab = reopened.snapshot().unwrap().selected_tab_id.unwrap();
        let request = reopened.analysis_request(tab, "순매출".to_string()).unwrap();
        let metadata = &request["sources"][0]["metadata"];
        assert_eq!((metadata["sourceNote"].as_str(), metadata["noteDefinitions"]["summary"][0].as_str()), (Some("순매출은 amount - refund"), Some("순매출 = amount - refund")));
        // 새 메모는 예전 메모에서 이해한 것을 지운다.
        reopened.save_source_note(&source_id, "다른 메모").unwrap();
        assert!(reopened.snapshot().unwrap().source_notes[0].definitions.is_none());
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }

    /// 메모 이해는 모델 호출이라 늦게 끝날 수 있다: 요청을 만든 뒤 메모나 컬럼 규칙이 바뀌었으면 그 이해는 저장하지 않는다
    /// (뒤 메모의 이해를 앞 메모의 것으로 덮지 않는다). 입력이 그대로면 앞뒤 공백만 다른 메모라도 저장한다.
    #[test]
    fn a_late_understanding_of_an_earlier_note_or_rule_does_not_overwrite_the_current_one() {
        let root = std::env::temp_dir().join(format!("aida-late-note-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("sales.csv");
        std::fs::write(&csv, "store,amount,refund\nS1,100,10\n").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Sales".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let source_id = database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap().data_sources[0].id.clone();
        let understood = |summary: &str| serde_json::json!({"definitions": {"metrics": [], "conditions": [], "summary": [summary]}, "noteHash": summary});
        let summary = |database: &AppDatabase| database.snapshot().unwrap().source_notes[0].definitions.as_ref().map(|value| value["summary"][0].clone());

        // 첫 메모의 이해를 요청한 동안 둘째 메모를 저장하고, 둘째 이해가 먼저 끝난다.
        database.save_source_note(&source_id, "순매출은 amount - refund").unwrap();
        let first = basis_now(&database, &source_id);
        database.save_source_note(&source_id, "순매출은 amount").unwrap();
        let second = basis_now(&database, &source_id);
        assert!(database.save_note_definitions(&source_id, &second, &understood("second")).unwrap());
        assert!(!database.save_note_definitions(&source_id, &first, &understood("first")).unwrap(), "the late first one is dropped");
        assert_eq!(summary(&database), Some(serde_json::json!("second")));

        // 컬럼 규칙이 바뀌어도 같다(이해의 입력은 메모와 규칙이다).
        let before_rule = basis_now(&database, &source_id);
        let update = serde_json::from_value(serde_json::json!({"fieldName": "amount", "rule": "환불 전 금액"})).unwrap();
        database.update_column_metadata(source_id.clone(), update).unwrap();
        assert!(!database.save_note_definitions(&source_id, &before_rule, &understood("before rule")).unwrap());
        assert_eq!(summary(&database), Some(serde_json::json!("second")), "the rule change itself keeps what was understood");

        // 입력이 그대로면 저장한다(메모 앞뒤 공백은 저장할 때 지워져 같은 입력이다).
        database.save_source_note(&source_id, "  순매출은 amount  ").unwrap();
        let unchanged = basis_now(&database, &source_id);
        assert!(database.save_note_definitions(&source_id, &unchanged, &understood("current")).unwrap());
        assert_eq!(summary(&database), Some(serde_json::json!("current")));
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_confirmed_definition_survives_a_restart_and_the_next_understanding_gets_the_earlier_definitions() {
        let root = std::env::temp_dir().join(format!("aida-note-confirm-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("events.csv");
        std::fs::write(&csv, "event_kind,parcel_id,leg_no,status,fee,recorded_at
LEG,P1,1,OK,0,2026-10-01 10:00:00
").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Parcels".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap();
        let source_id = state.data_sources[0].id.clone();
        // 공유 계약 fixture의 저장 결과(sidecar note_definitions.py가 만드는 형태).
        let fixture: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/note-definitions.json")).unwrap();
        database.save_source_note(&source_id, "구간 실패율은 실패한 구간을 전체 구간으로 나눈다.").unwrap();
        assert!(database.set_note_definition_confirmed(&source_id, "METRIC", "구간 실패율", true).is_err(), "nothing understood yet");
        database.save_note_definitions(&source_id, &basis_now(&database, &source_id), &serde_json::json!({"definitions": fixture["definitions"], "noteHash": "h1"})).unwrap();

        let state = database.set_note_definition_confirmed(&source_id, "METRIC", "구간 실패율", true).unwrap();
        let definitions = state.source_notes[0].definitions.as_ref().unwrap();
        assert_eq!(definitions["metrics"][0]["status"], "CONFIRMED");
        assert_eq!(definitions["metrics"][0]["expression"], fixture["definitions"]["metrics"][0]["expression"], "only the status changes");
        let changes: Vec<(&str, &str)> = definitions["changes"].as_array().unwrap().iter()
            .map(|item| (item["name"].as_str().unwrap(), item["change"].as_str().unwrap())).collect();
        assert_eq!(changes, vec![("옛 지표", "REMOVED")], "confirming a changed metric clears its notice");
        database.set_note_definition_confirmed(&source_id, "METRIC", "순 수수료", false).unwrap();
        database.set_note_definition_confirmed(&source_id, "CONDITION", "status <> 'TEST'", false).unwrap();
        assert!(database.set_note_definition_confirmed(&source_id, "METRIC", "없는 지표", true).is_err());
        assert!(database.set_note_definition_confirmed(&source_id, "SUMMARY", "구간 하나는 parcel_id와 leg_no 조합이다.", true).is_err());
        drop(database);

        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let stored = reopened.note_definitions(&source_id).unwrap().unwrap();
        let statuses: Vec<&str> = stored["metrics"].as_array().unwrap().iter().map(|item| item["status"].as_str().unwrap()).collect();
        assert_eq!((statuses, stored["conditions"][0]["status"].as_str(), stored["noteHash"].as_str()), (vec!["CONFIRMED", "DRAFT"], Some("DRAFT"), Some("h1")));
        let request = note_request(serde_json::json!({"provider": "OPENAI"}), serde_json::json!({"sourceNote": "새 메모"}), Some(&stored));
        assert_eq!(request["previousDefinitions"]["metrics"][0]["status"], "CONFIRMED", "the next understanding keeps what was confirmed");
        assert!(note_request(serde_json::json!({}), serde_json::json!({}), None).get("previousDefinitions").is_none());
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }
}
