//! 정정에서 배운 프로젝트 선호(sidecar `answer_preferences.py`)의 저장.
//! 사용자가 답을 고치면 sidecar가 그 정정이 앞으로도 적용할 기준인지 판단해 `planning.followUp.preference`로 돌려준다.
//! 여기서는 그것을 프로젝트 단위로 저장하고, 요청마다 사용 중인 선호를 sidecar에 보내고, 적용된 선호의 사용 기록을 갱신하고,
//! 상한을 넘으면 가장 오래 안 쓴 것부터 지운다(저장 안 한 후보가 저장한 답의 선호를 밀어내지 않는다). 화면에는 보이지 않는다.
//! 정정할 때는 후보로만 적는다. sidecar에 보내는 것은 사용자가 맞는 답으로 저장한 답(또는 그 정정을 이어받은 답)의 것뿐이고,
//! 저장을 해제하면 빠진다. 같은 용어를 대체한 이전 선호도 지우지 않는다(sidecar가 나중에 배운 것을 따른다).
//! 정정한 채팅(analysis_tabs)·그 답(analysis_runs)·프로젝트(workspaces)를 지우면 외래 키로 함께 지워진다.
//! 선호는 데이터에 대한 사용자 기준 문장이며 행·credential·연결 정보가 아니다.

use rusqlite::{params, Connection};
use serde_json::Value;
use uuid::Uuid;

use super::AppDatabase;

/// 프로젝트당 사용 중인 선호의 상한. 저장 안 한 후보도 따로 같은 수까지 둔다. 넘으면 그 묶음 안에서 가장 오래 안 쓴 것
/// (마지막 사용, 없으면 만든 시각)부터 지운다.
pub(super) const MAX_PREFERENCES: i64 = 200;
/// `kept`: 프로젝트(`?1`)에서 사용자가 저장한 답과, 그 답이 이어받은 앞 답들(followUp.previousRunId를 거슬러 올라간다).
/// 이 답들에서 배운 선호가 사용 중인 선호다. 보내기와 상한 정리가 같은 정의를 쓴다. 저장된 내용이 손상된 답에서는 거슬러 올라가지 않는다.
const KEPT_RUNS: &str = "WITH RECURSIVE kept(id) AS (
    SELECT id FROM analysis_runs WHERE workspace_id = ?1 AND confirmed_at IS NOT NULL
    UNION
    SELECT CASE WHEN json_valid(analysis_runs.result_json)
        THEN json_extract(analysis_runs.result_json, '$.planning.followUp.previousRunId') END AS previous
    FROM analysis_runs JOIN kept ON analysis_runs.id = kept.id
    WHERE previous IS NOT NULL
)";
const MAX_TEXT_CHARACTERS: usize = 300;
const MAX_TERMS: usize = 4;
const MAX_TERM_CHARACTERS: usize = 40;

impl AppDatabase {
    /// sidecar에 보낼 프로젝트의 선호(저장한 답이 근거인 것, 최근 사용 순, 최대 MAX_PREFERENCES개). 근거 소스가 모두 프로젝트에서 사라진 선호는
    /// 먼저 지운다(그 데이터에 대한 기준이라 더 쓸 데가 없다).
    pub(super) fn answer_preferences_for(connection: &Connection, workspace_id: &str) -> Result<Vec<Value>, String> {
        let unreadable = |_| "Unable to read the project's answer preferences.".to_string();
        connection
            .execute(
                "DELETE FROM answer_preferences WHERE workspace_id = ?1 AND CASE WHEN json_valid(source_ids_json) THEN json_array_length(source_ids_json) > 0 END
                 AND NOT EXISTS (SELECT 1 FROM json_each(answer_preferences.source_ids_json) AS used
                                 JOIN data_sources ON data_sources.id = used.value AND data_sources.workspace_id = ?1)",
                params![workspace_id],
            )
            .map_err(unreadable)?;
        let mut statement = connection
            .prepare(&format!(
                "{KEPT_RUNS}
                 SELECT id, text, terms_json, created_at, last_used_at, use_count FROM answer_preferences
                 WHERE workspace_id = ?1 AND run_id IN (SELECT id FROM kept)
                 ORDER BY COALESCE(last_used_at, created_at) DESC, use_count DESC, rowid DESC LIMIT ?2"
            ))
            .map_err(unreadable)?;
        let rows = statement
            .query_map(params![workspace_id, MAX_PREFERENCES], |row| Ok(<(String, String, String, String, Option<String>, i64)>::try_from(row).ok()))
            .map_err(unreadable)?;
        let mut preferences = Vec::new();
        for row in rows {
            let Some((id, text, terms, created_at, last_used_at, use_count)) = row.map_err(unreadable)? else { continue };
            let terms = serde_json::from_str::<Value>(&terms).unwrap_or_else(|_| Value::Array(Vec::new()));
            let mut preference = serde_json::json!({"id": id, "text": text, "terms": terms, "createdAt": created_at, "useCount": use_count});
            if let Some(last_used_at) = last_used_at {
                preference["lastUsedAt"] = Value::String(last_used_at);
            }
            preferences.push(preference);
        }
        Ok(preferences)
    }

    /// 저장한 답 하나의 선호 기록을 반영한다(답 저장과 같은 연결에서):
    /// - `planning.preferencesApplied`(모델에 보낸 선호)와, 실제로 채택한 재사용 계획의 `planning.reuse.preferencesUsed`:
    ///   사용 시각·횟수를 갱신한다.
    /// - `planning.followUp.preference`: 정정에서 배운 새 선호를 후보로 적는다(그 답을 저장해야 쓰인다).
    /// 그 뒤 상한을 넘은 선호를 지운다(사용 중인 것과 후보를 따로 세어, 각 묶음에서 가장 오래 안 쓴 것부터). 이 모두를 savepoint 하나로 묶어, 중간에 실패하면 선호 변경만 되돌린다
    /// (기존 선호를 지운 채 새 선호를 못 쓰는 일이 없게). 답 저장은 그 결과와 상관없이 유지한다(호출자가 오류를 무시한다).
    pub(super) fn record_answer_preferences(
        connection: &Connection,
        workspace_id: &str,
        tab_id: &str,
        run_id: &str,
        planning: Option<&Value>,
        source_ids: &[String],
    ) -> Result<(), String> {
        let Some(planning) = planning else {
            return Ok(());
        };
        let failed = |_| "Unable to save the project's answer preferences.".to_string();
        connection.execute_batch("SAVEPOINT answer_preferences").map_err(failed)?;
        match Self::write_answer_preferences(connection, workspace_id, tab_id, run_id, planning, source_ids) {
            Ok(()) => connection.execute_batch("RELEASE answer_preferences").map_err(failed),
            Err(error) => {
                let _ = connection.execute_batch("ROLLBACK TO answer_preferences; RELEASE answer_preferences");
                Err(error)
            }
        }
    }

    fn write_answer_preferences(
        connection: &Connection,
        workspace_id: &str,
        tab_id: &str,
        run_id: &str,
        planning: &Value,
        source_ids: &[String],
    ) -> Result<(), String> {
        let failed = |_| "Unable to save the project's answer preferences.".to_string();
        let reused = planning.get("reuse").filter(|reuse| reuse.get("reusedFrom").is_some()).and_then(|reuse| reuse.get("preferencesUsed"));
        let used = planning.get("preferencesApplied").and_then(Value::as_array).into_iter().flatten().chain(reused.and_then(Value::as_array).into_iter().flatten());
        let mut seen = std::collections::HashSet::new();
        for id in used.filter_map(Value::as_str).filter(|id| seen.insert(id.to_string())) {
            connection
                .execute(
                    "UPDATE answer_preferences SET last_used_at = CURRENT_TIMESTAMP, use_count = use_count + 1 WHERE id = ?1 AND workspace_id = ?2",
                    params![id, workspace_id],
                )
                .map_err(failed)?;
        }
        if let Some(preference) = planning.get("followUp").and_then(|follow_up| follow_up.get("preference")) {
            let text = preference.get("text").and_then(Value::as_str).unwrap_or("").trim().chars().take(MAX_TEXT_CHARACTERS).collect::<String>();
            let terms = preference
                .get("terms")
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .map(|term| term.trim().chars().take(MAX_TERM_CHARACTERS).collect::<String>())
                .filter(|term| !term.is_empty())
                .take(MAX_TERMS)
                .collect::<Vec<_>>();
            if !text.is_empty() && !terms.is_empty() {
                let terms_json = serde_json::to_string(&terms).map_err(|_| "Unable to save the project's answer preferences.".to_string())?;
                let sources_json = serde_json::to_string(source_ids).map_err(|_| "Unable to save the project's answer preferences.".to_string())?;
                connection
                    .execute(
                        "INSERT INTO answer_preferences (id, workspace_id, tab_id, run_id, text, terms_json, source_ids_json)
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                        params![Uuid::new_v4().to_string(), workspace_id, tab_id, run_id, text, terms_json, sources_json],
                    )
                    .map_err(failed)?;
            }
        }
        connection
            .execute(
                &format!(
                    "{KEPT_RUNS}
                     DELETE FROM answer_preferences WHERE id IN (
                         SELECT id FROM (
                             SELECT id, ROW_NUMBER() OVER (
                                 PARTITION BY run_id IN (SELECT id FROM kept)
                                 ORDER BY COALESCE(last_used_at, created_at) DESC, use_count DESC, rowid DESC) AS position
                             FROM answer_preferences WHERE workspace_id = ?1)
                         WHERE position > ?2)"
                ),
                params![workspace_id, MAX_PREFERENCES],
            )
            .map_err(failed)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::WorkspaceAccessModel;

    struct Project {
        database: AppDatabase,
        path: std::path::PathBuf,
        root: std::path::PathBuf,
        workspace: String,
        tab: String,
        source: String,
    }

    fn project(name: &str) -> Project {
        let root = std::env::temp_dir().join(format!("aida-answer-preferences-{name}-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("order_items.csv");
        std::fs::write(&csv, "ordered_at,coupon_discount\n2026-10-03 10:00:00,300\n").unwrap();
        let path = root.join("workspace.sqlite3");
        let database = AppDatabase::open_at(path.clone()).unwrap();
        database.create_workspace("Coupons".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap();
        Project {
            workspace: state.selected_workspace_id.clone().unwrap(),
            tab: state.selected_tab_id.clone().unwrap(),
            source: state.data_sources[0].id.clone(),
            database,
            path,
            root,
        }
    }

    fn fixture() -> Value {
        serde_json::from_str(include_str!("../../../tests/fixtures/contracts/answer-preferences.json")).unwrap()
    }

    fn insert_run(connection: &Connection, project: &Project, tab: &str, id: &str) {
        let run: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/analysis-run-confirmation.json")).unwrap();
        connection
            .execute(
                "INSERT INTO analysis_runs (id, tab_id, workspace_id, request_text, selected_source_ids_json, plan_json, result_json)
                 VALUES (?1, ?2, ?3, 'q', '[]', ?4, ?5)",
                params![id, tab, project.workspace, run["confirmedRun"]["plan"].to_string(), run["confirmedRun"]["result"].to_string()],
            )
            .unwrap();
    }

    #[allow(clippy::too_many_arguments)]
    fn insert_preference(connection: &Connection, project: &Project, tab: &str, run: &str, id: &str, terms: &str, sources: &str, last_used: Option<&str>) {
        connection
            .execute(
                "INSERT INTO answer_preferences (id, workspace_id, tab_id, run_id, text, terms_json, source_ids_json, created_at, last_used_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, '2026-11-01 00:00:00', ?8)",
                params![id, project.workspace, tab, run, format!("{id} 기준"), terms, sources, last_used],
            )
            .unwrap();
    }

    fn ids(connection: &Connection, workspace: &str) -> Vec<String> {
        let mut statement = connection.prepare("SELECT id FROM answer_preferences WHERE workspace_id = ?1 ORDER BY id").unwrap();
        let rows = statement.query_map(params![workspace], |row| row.get(0)).unwrap();
        rows.map(Result::unwrap).collect()
    }

    #[test]
    fn a_correction_preference_is_kept_as_a_candidate_and_applied_ones_are_marked_used_and_survive_a_restart() {
        let project = project("record");
        let fixture = fixture();
        let sources = vec![project.source.clone()];
        {
            let connection = project.database.lock().unwrap();
            insert_run(&connection, &project, &project.tab, "run-0");
            let source_json = serde_json::to_string(&sources).unwrap();
            insert_preference(&connection, &project, &project.tab, "run-0", "pref-1", "[\"쿠폰 할인\"]", &source_json, None);
            insert_preference(&connection, &project, &project.tab, "run-0", "pref-2", "[\"해결된 티켓\"]", &source_json, None);
            insert_run(&connection, &project, &project.tab, "run-1");
            AppDatabase::record_answer_preferences(&connection, &project.workspace, &project.tab, "run-1", Some(&fixture["result"]["planning"]), &sources).unwrap();
            let (text, terms, used, count): (String, String, Option<String>, i64) = connection
                .query_row("SELECT text, terms_json, last_used_at, use_count FROM answer_preferences WHERE run_id = 'run-1'", [], |row| {
                    Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
                })
                .unwrap();
            assert_eq!(text, fixture["followUpAnswer"]["preference"]["text"].as_str().unwrap());
            assert_eq!(terms, "[\"쿠폰 할인\"]");
            assert_eq!((used, count), (None, 0), "a new preference has not been applied yet");
            assert!(ids(&connection, &project.workspace).contains(&"pref-1".to_string()), "nothing is deleted before the user saves the correction");
            let (used, count): (Option<String>, i64) = connection
                .query_row("SELECT last_used_at, use_count FROM answer_preferences WHERE id = 'pref-2'", [], |row| Ok((row.get(0)?, row.get(1)?)))
                .unwrap();
            assert!(used.is_some() && count == 1, "the applied ticket preference is marked used");
            // 용어가 없는 선호는 저장하지 않고 아무것도 대체하지 않는다(다음 질문에 고를 수 없다).
            insert_run(&connection, &project, &project.tab, "run-2");
            let empty = serde_json::json!({"followUp": {"kind": "CORRECTION", "preference": {"text": "기준", "terms": [], "replaces": ["pref-2"]}}});
            AppDatabase::record_answer_preferences(&connection, &project.workspace, &project.tab, "run-2", Some(&empty), &sources).unwrap();
            assert_eq!(ids(&connection, &project.workspace).len(), 3, "a preference without terms is not saved");
        }
        let unsaved = project.database.analysis_request(project.tab.clone(), "10월 쿠폰 할인".to_string()).unwrap();
        assert!(unsaved["answerPreferences"].as_array().unwrap().is_empty(), "no answer is saved as correct yet");
        for run in ["run-0", "run-1"] {
            project.database.set_analysis_run_confirmed(run.to_string(), true).unwrap();
        }
        drop(project.database);
        let reopened = AppDatabase::open_at(project.path.clone()).unwrap();
        let request = reopened.analysis_request(project.tab.clone(), "10월 쿠폰 할인".to_string()).unwrap();
        let sent = request["answerPreferences"].as_array().unwrap();
        assert_eq!(sent.len(), 3, "kept across a restart and sent with the request (the sidecar follows the later one per term)");
        // 순서(최근 사용 순)는 시각을 고정한 상한 테스트가 본다. 여기서는 같은 초에 만든·쓴 두 선호라 id로 찾는다.
        let used = sent.iter().find(|item| item["id"] == "pref-2").unwrap();
        let learned = sent.iter().find(|item| item["id"] != "pref-2" && item["id"] != "pref-1").unwrap();
        assert_eq!(used["useCount"], 1);
        assert!(used["lastUsedAt"].is_string() && learned.get("lastUsedAt").is_none());
        assert_eq!(learned["terms"], serde_json::json!(["쿠폰 할인"]));
        let mut expected = fixture["request"]["answerPreferences"][0].as_object().unwrap().keys().cloned().collect::<Vec<_>>();
        let mut actual = used.as_object().unwrap().keys().cloned().collect::<Vec<_>>();
        expected.sort();
        actual.sort();
        assert_eq!(actual, expected, "the shared fixture shape");
        // 정정한 답의 저장을 해제하면 그 선호는 빠지고, 앞서 저장한 답의 선호는 그대로다.
        reopened.set_analysis_run_confirmed("run-1".to_string(), false).unwrap();
        let after = reopened.analysis_request(project.tab.clone(), "10월 쿠폰 할인".to_string()).unwrap();
        let mut after = after["answerPreferences"].as_array().unwrap().iter().map(|item| item["id"].as_str().unwrap().to_string()).collect::<Vec<_>>();
        after.sort();
        assert_eq!(after, vec!["pref-1".to_string(), "pref-2".to_string()]);
        drop(reopened);
        let _ = std::fs::remove_dir_all(&project.root);
    }

    /// 정정 → 이어서 물은 답을 저장: 저장한 답이 이어받은 정정의 선호를 쓴다. 상관없는 답을 저장하면 쓰지 않는다.
    #[test]
    fn saving_an_answer_that_builds_on_a_correction_keeps_the_correction() {
        let project = project("chain");
        {
            let connection = project.database.lock().unwrap();
            for run in ["correction", "follow-up", "unrelated"] {
                insert_run(&connection, &project, &project.tab, run);
            }
            connection
                .execute(
                    "UPDATE analysis_runs SET result_json = json_set(result_json, '$.planning', json(?1)) WHERE id = 'follow-up'",
                    params![r#"{"followUp": {"kind": "FOLLOW_UP", "previousRunId": "correction"}}"#],
                )
                .unwrap();
            insert_preference(&connection, &project, &project.tab, "correction", "basis", "[\"쿠폰 할인\"]", "[]", None);
        }
        let sent = |database: &AppDatabase| database.analysis_request(project.tab.clone(), "쿠폰 할인".to_string()).unwrap()["answerPreferences"].as_array().unwrap().len();
        project.database.set_analysis_run_confirmed("unrelated".to_string(), true).unwrap();
        assert_eq!(sent(&project.database), 0, "saving another answer does not confirm the correction");
        project.database.set_analysis_run_confirmed("follow-up".to_string(), true).unwrap();
        assert_eq!(sent(&project.database), 1);
        drop(project.database);
        let _ = std::fs::remove_dir_all(&project.root);
    }

    /// 저장 안 한 정정 후보가 아무리 쌓여도 저장한 답(과 그 답이 이어받은 정정)의 선호는 지우지 않는다.
    /// 상한(MAX_PREFERENCES)은 쓰는 선호와 후보에 각각 적용한다: 쓰는 선호가 상한만큼 있어도 새 후보는 저장할 때까지 남는다.
    #[test]
    fn unsaved_candidates_never_push_out_the_preferences_of_saved_answers() {
        let project = project("candidates");
        let learn = |connection: &Connection, run: &str, term: &str| {
            insert_run(connection, &project, &project.tab, run);
            let planning = serde_json::json!({"followUp": {"kind": "CORRECTION", "preference": {"text": format!("{term} 기준"), "terms": [term]}}});
            AppDatabase::record_answer_preferences(connection, &project.workspace, &project.tab, run, Some(&planning), &[]).unwrap();
        };
        {
            let connection = project.database.lock().unwrap();
            for run in ["saved-run", "correction", "follow-up", "candidate-run"] {
                insert_run(&connection, &project, &project.tab, run);
            }
            connection
                .execute(
                    "UPDATE analysis_runs SET result_json = json_set(result_json, '$.planning', json(?1)) WHERE id = 'follow-up'",
                    params![r#"{"followUp": {"kind": "FOLLOW_UP", "previousRunId": "correction"}}"#],
                )
                .unwrap();
            // 가장 오래됐고 쓴 적이 없다: 시각으로만 고르면 가장 먼저 지워진다.
            insert_preference(&connection, &project, &project.tab, "saved-run", "saved", "[\"입고 예정\"]", "[]", None);
            insert_preference(&connection, &project, &project.tab, "correction", "inherited", "[\"출고\"]", "[]", None);
        }
        project.database.set_analysis_run_confirmed("saved-run".to_string(), true).unwrap();
        project.database.set_analysis_run_confirmed("follow-up".to_string(), true).unwrap();
        {
            let connection = project.database.lock().unwrap();
            for index in 0..MAX_PREFERENCES {
                let used = format!("2026-11-02 00:{:02}:{:02}", index / 60, index % 60);
                insert_preference(&connection, &project, &project.tab, "candidate-run", &format!("c{index:03}"), "[\"x\"]", "[]", Some(&used));
            }
            learn(&connection, "latest-run", "새");
            let remaining = ids(&connection, &project.workspace);
            assert!(remaining.contains(&"saved".to_string()) && remaining.contains(&"inherited".to_string()), "saved answers keep their preferences");
            assert_eq!(remaining.len() as i64, MAX_PREFERENCES + 2, "the candidates themselves stay within the limit");
            assert!(!remaining.contains(&"c000".to_string()), "the longest unused candidate goes");
        }
        let sent = |database: &AppDatabase| {
            let request = database.analysis_request(project.tab.clone(), "입고 예정".to_string()).unwrap();
            let mut ids = request["answerPreferences"].as_array().unwrap().iter().map(|item| item["id"].as_str().unwrap().to_string()).collect::<Vec<_>>();
            ids.sort();
            ids
        };
        assert_eq!(sent(&project.database), vec!["inherited".to_string(), "saved".to_string()], "still sent with the next request");
        project.database.set_analysis_run_confirmed("saved-run".to_string(), false).unwrap();
        assert_eq!(sent(&project.database), vec!["inherited".to_string()], "unsaved, it is no longer sent");

        // 쓰는 선호가 상한만큼 있어도 방금 배운 후보는 남고, 쓰는 선호가 상한을 넘으면 그 안에서 오래 안 쓴 것부터 지운다.
        // 다시 저장한 "saved" + "inherited" + candidate-run의 199개 = 사용 중 201개.
        project.database.set_analysis_run_confirmed("saved-run".to_string(), true).unwrap();
        project.database.set_analysis_run_confirmed("candidate-run".to_string(), true).unwrap();
        {
            let connection = project.database.lock().unwrap();
            learn(&connection, "after-full", "또다른");
            let remaining = ids(&connection, &project.workspace);
            let newest: i64 = connection.query_row("SELECT COUNT(*) FROM answer_preferences WHERE run_id = 'after-full'", [], |row| row.get(0)).unwrap();
            assert_eq!(newest, 1, "the new candidate can still be saved later");
            assert!(!remaining.contains(&"saved".to_string()), "201 in use: the longest unused one goes");
            assert_eq!(remaining.len() as i64, MAX_PREFERENCES + 2, "200 in use, and the two candidates not saved yet");
        }
        drop(project.database);
        let _ = std::fs::remove_dir_all(&project.root);
    }

    #[test]
    fn past_the_limit_the_longest_unused_preferences_go_first() {
        let project = project("limit");
        {
            let connection = project.database.lock().unwrap();
            insert_run(&connection, &project, &project.tab, "run-0");
            for index in 0..MAX_PREFERENCES {
                let used = (index > 0).then(|| format!("2026-11-02 00:{:02}:{:02}", index / 60, index % 60));
                insert_preference(&connection, &project, &project.tab, "run-0", &format!("p{index:03}"), "[\"x\"]", "[]", used.as_deref());
            }
            insert_run(&connection, &project, &project.tab, "run-1");
            let planning = serde_json::json!({"followUp": {"kind": "CORRECTION", "preference": {"text": "새 기준", "terms": ["새"], "replaces": []}}});
            AppDatabase::record_answer_preferences(&connection, &project.workspace, &project.tab, "run-1", Some(&planning), &[]).unwrap();
            let remaining = ids(&connection, &project.workspace);
            assert_eq!(remaining.len() as i64, MAX_PREFERENCES);
            assert!(!remaining.contains(&"p000".to_string()), "the oldest one never used is dropped");
            assert!(remaining.contains(&"p001".to_string()));
        }
        drop(project.database);
        let _ = std::fs::remove_dir_all(&project.root);
    }

    #[test]
    fn a_preference_reused_without_a_model_call_counts_as_used_and_is_kept_past_the_limit() {
        // 선호가 반영된 계획을 모델 호출 없이 다시 쓴 답도 그 선호를 썼다. 거부된 재사용은 세지 않는다.
        let project = project("reuse");
        {
            let connection = project.database.lock().unwrap();
            insert_run(&connection, &project, &project.tab, "run-0");
            for index in 0..MAX_PREFERENCES {
                let used = (index > 0).then(|| format!("2026-11-02 00:{:02}:{:02}", index / 60, index % 60));
                insert_preference(&connection, &project, &project.tab, "run-0", &format!("p{index:03}"), "[\"x\"]", "[]", used.as_deref());
            }
            insert_run(&connection, &project, &project.tab, "run-1");
            let rejected = serde_json::json!({"reuse": {"planKey": "v1-x", "reuseRejectedFrom": {"runId": "run-0"}, "preferencesUsed": ["p001"]}});
            AppDatabase::record_answer_preferences(&connection, &project.workspace, &project.tab, "run-1", Some(&rejected), &[]).unwrap();
            let count: i64 = connection.query_row("SELECT use_count FROM answer_preferences WHERE id = 'p001'", [], |row| row.get(0)).unwrap();
            assert_eq!(count, 0, "a rejected reuse did not use the preference");
            let reused = serde_json::json!({
                "reuse": {"planKey": "v1-x", "reusedFrom": {"runId": "run-0"}, "preferencesUsed": ["p000"]},
                "followUp": {"kind": "CORRECTION", "preference": {"text": "새 기준", "terms": ["새"], "replaces": []}}
            });
            AppDatabase::record_answer_preferences(&connection, &project.workspace, &project.tab, "run-1", Some(&reused), &[]).unwrap();
            let (used, count): (Option<String>, i64) = connection
                .query_row("SELECT last_used_at, use_count FROM answer_preferences WHERE id = 'p000'", [], |row| Ok((row.get(0)?, row.get(1)?)))
                .unwrap();
            assert!(used.is_some() && count == 1, "the reused plan's preference is marked used");
            let remaining = ids(&connection, &project.workspace);
            assert_eq!(remaining.len() as i64, MAX_PREFERENCES);
            assert!(remaining.contains(&"p000".to_string()), "kept: it was just used");
            assert!(!remaining.contains(&"p001".to_string()), "the longest unused one goes instead");
        }
        drop(project.database);
        let _ = std::fs::remove_dir_all(&project.root);
    }

    #[test]
    fn a_failed_preference_write_keeps_the_earlier_preferences_and_the_answer_is_still_saved() {
        // 새 선호를 쓰지 못하면 그것이 대체하려던 선호도 지우지 않는다(선호 변경만 되돌림). 답은 저장된다.
        let project = project("atomic");
        let fixture = fixture();
        let sources = vec![project.source.clone()];
        {
            let connection = project.database.lock().unwrap();
            insert_run(&connection, &project, &project.tab, "run-0");
            let source_json = serde_json::to_string(&sources).unwrap();
            insert_preference(&connection, &project, &project.tab, "run-0", "pref-1", "[\"쿠폰 할인\"]", &source_json, None);
            insert_preference(&connection, &project, &project.tab, "run-0", "pref-2", "[\"해결된 티켓\"]", &source_json, None);
            connection
                .execute_batch("CREATE TEMP TRIGGER refuse_new_preference BEFORE INSERT ON answer_preferences BEGIN SELECT RAISE(ABORT, 'refused'); END;")
                .unwrap();
        }
        let run_fixture: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/analysis-run-confirmation.json")).unwrap();
        let mut result = run_fixture["confirmedRun"]["result"].clone();
        result["planning"] = fixture["result"]["planning"].clone();
        let response: crate::sidecar::SidecarAnalysisResponse = serde_json::from_value(serde_json::json!({
            "selectedSourceIds": sources, "plan": run_fixture["confirmedRun"]["plan"], "result": result, "repaired": false, "repairNote": null
        }))
        .unwrap();
        let before = project.database.snapshot().unwrap().analysis_runs.len();
        let state = project.database.save_analysis_run(project.tab.clone(), "그 테이블은 2월까지만 있어. 다시 계산해줘".to_string(), response).unwrap();
        assert_eq!(state.analysis_runs.len(), before + 1, "the answer is saved");
        let connection = project.database.lock().unwrap();
        assert_eq!(ids(&connection, &project.workspace), vec!["pref-1".to_string(), "pref-2".to_string()], "the replaced preference is not lost");
        let count: i64 = connection.query_row("SELECT use_count FROM answer_preferences WHERE id = 'pref-2'", [], |row| row.get(0)).unwrap();
        assert_eq!(count, 0, "the usage update is rolled back with the rest");
        drop(connection);
        drop(project.database);
        let _ = std::fs::remove_dir_all(&project.root);
    }

    #[test]
    fn deleting_the_chat_or_the_project_deletes_its_preferences_and_ones_whose_data_is_gone_are_dropped() {
        let project = project("delete");
        let other_tab = project.database.create_tab(Some("Other chat".to_string())).unwrap().selected_tab_id.unwrap();
        let source_json = serde_json::to_string(&vec![project.source.clone()]).unwrap();
        {
            let connection = project.database.lock().unwrap();
            insert_run(&connection, &project, &project.tab, "run-a");
            insert_run(&connection, &project, &other_tab, "run-b");
            insert_preference(&connection, &project, &project.tab, "run-a", "from-first-chat", "[\"a\"]", &source_json, Some("2026-11-02 00:00:00"));
            insert_preference(&connection, &project, &other_tab, "run-b", "from-other-chat", "[\"b\"]", &source_json, Some("2026-11-03 00:00:00"));
            insert_preference(&connection, &project, &other_tab, "run-b", "data-gone", "[\"c\"]", "[\"removed-source\"]", None);
            connection.execute("UPDATE analysis_runs SET confirmed_at = CURRENT_TIMESTAMP", []).unwrap();
        }
        let request = project.database.analysis_request(other_tab.clone(), "q".to_string()).unwrap();
        let sent = request["answerPreferences"].as_array().unwrap().iter().map(|item| item["id"].as_str().unwrap().to_string()).collect::<Vec<_>>();
        assert_eq!(sent, vec!["from-other-chat".to_string(), "from-first-chat".to_string()], "the project's preferences reach every chat");
        assert!(!ids(&project.database.lock().unwrap(), &project.workspace).contains(&"data-gone".to_string()), "its data left the project");

        project.database.close_tab(project.tab.clone()).unwrap();
        assert_eq!(ids(&project.database.lock().unwrap(), &project.workspace), vec!["from-other-chat".to_string()], "the deleted chat's preference is gone");

        // 선호가 다룬 데이터를 지우면, 다음 요청을 만들 때(선호를 보내기 전) 지운다. 프로젝트에 다른 데이터가 남아 요청을 만들 수 있다.
        let other_csv = project.root.join("returns.csv");
        std::fs::write(&other_csv, "requested_at,request_type
2026-10-03 10:00:00,RETURN
").unwrap();
        project.database.add_local_data_source(other_csv.to_string_lossy().to_string()).unwrap();
        project.database.remove_data_source(project.source.clone()).unwrap();
        project.database.analysis_request(other_tab.clone(), "q".to_string()).unwrap();
        assert!(ids(&project.database.lock().unwrap(), &project.workspace).is_empty(), "the data it was about was removed");

        {
            let connection = project.database.lock().unwrap();
            insert_preference(&connection, &project, &other_tab, "run-b", "kept-until-project-deleted", "[\"d\"]", "[]", None);
        }
        project.database.create_workspace("Another".to_string(), WorkspaceAccessModel::Files).and_then(|_| project.database.create_tab(None)).unwrap();
        project.database.delete_workspace(project.workspace.clone()).unwrap();
        let left: i64 = project.database.lock().unwrap().query_row("SELECT COUNT(*) FROM answer_preferences", [], |row| row.get(0)).unwrap();
        assert_eq!(left, 0, "deleting the project deletes all of its preferences");
        drop(project.database);
        let _ = std::fs::remove_dir_all(&project.root);
    }
}
