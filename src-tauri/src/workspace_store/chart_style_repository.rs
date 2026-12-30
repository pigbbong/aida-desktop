//! 정정에서 배운 프로젝트 차트 모양(sidecar `chart_styles.py`)의 저장.
//! 사용자가 차트 모양을 고치며 앞으로도 그렇게 원하면 sidecar가 `planning.followUp.chartStyle`({kind, options})로 돌려준다.
//! 여기서는 그것을 (프로젝트, 차트 종류 또는 "*", 옵션 하나) 단위로 저장하고(같은 옵션은 최신 정정이 덮음),
//! 요청마다 `chartDefaults`({종류: {옵션: 값}})로 sidecar에 보낸다. 차트 빌더가 이번 질문이 정하지 않은 옵션에만 쓴다.
//! 정정한 채팅(analysis_tabs)·그 답(analysis_runs)·프로젝트(workspaces)를 지우면 그 채팅이 가르친 옵션이 외래 키로 함께 지워진다.
//! 저장하는 값은 모양 옵션(sidecar `chart_styles.LOOK_OPTIONS`, fixture `chart-look-options.json`)뿐이며 데이터·계산과 관계없다.
//! 어느 차트 종류에 쓸 수 있는지는 sidecar가 그릴 때 거른다. 여기서는 키와 값의 모양만 확인한다.
//! AIDA 전체 설정(`app_chart_style_defaults`, 차트 종류 팝업에서 저장)은 프로젝트와 상관없이 모든 요청에 `systemChartDefaults`로 가며,
//! sidecar가 프로젝트 기본값 다음 층으로 쓴다(이번 요청 > 이번 정정 > 프로젝트 > AIDA 전체 설정).

use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{Map, Value};

use super::AppDatabase;
use crate::{AnalysisResultRecord, ChartOptionsRecord, ChartSpecRecord, WorkspaceState};

const SIZES: [&str; 3] = ["thin", "normal", "thick"];
const POINT_SIZES: [&str; 3] = ["small", "normal", "large"];
const SIZE_OPTIONS: [&str; 2] = ["barWidth", "lineWidth"];
const BOOLEAN_OPTIONS: [&str; 8] = ["markers", "smooth", "step", "connectPoints", "fill", "valueLabels", "legend", "gridlines"];
/// 모양 옵션의 모든 키(배치 옵션 orientation·stack·percent·donut·sort·secondaryAxis는 아니다).
const LOOK_KEYS: [&str; 12] = [
    "barWidth", "lineWidth", "markers", "smooth", "step", "pointSize", "connectPoints", "fill", "valueLabels", "legend", "gridlines", "colors",
];
const MAX_COLORS: usize = 12;
const MAX_COLOR_CHARACTERS: usize = 20;
const MAX_KIND_CHARACTERS: usize = 20;

impl AppDatabase {
    /// sidecar에 보낼 프로젝트의 차트 모양 기본값: {차트 종류 또는 "*": {옵션: 값}}. 없으면 빈 객체.
    pub(super) fn chart_style_defaults_for(connection: &Connection, workspace_id: &str) -> Result<Value, String> {
        let unreadable = |_| "Unable to read the project's chart style defaults.".to_string();
        let mut statement = connection
            .prepare("SELECT chart_kind, option_key, value_json FROM chart_style_defaults WHERE workspace_id = ?1 ORDER BY chart_kind, option_key")
            .map_err(unreadable)?;
        let rows = statement
            .query_map(params![workspace_id], |row| Ok(<(String, String, String)>::try_from(row).ok()))
            .map_err(unreadable)?;
        style_map(rows.filter_map(Result::transpose).collect::<Result<Vec<_>, _>>().map_err(unreadable)?)
    }

    /// AIDA 전체 차트 모양 설정: {차트 종류: {옵션: 값}}. 없으면 빈 객체.
    pub fn chart_style_settings(&self) -> Result<Value, String> {
        let connection = self.lock()?;
        Self::system_chart_style_defaults_for(&connection)
    }

    pub(super) fn system_chart_style_defaults_for(connection: &Connection) -> Result<Value, String> {
        let unreadable = |_| "Unable to read the chart style settings.".to_string();
        let mut statement = connection
            .prepare("SELECT chart_kind, option_key, value_json FROM app_chart_style_defaults ORDER BY chart_kind, option_key")
            .map_err(unreadable)?;
        let rows = statement
            .query_map([], |row| Ok(<(String, String, String)>::try_from(row).ok()))
            .map_err(unreadable)?;
        style_map(rows.filter_map(Result::transpose).collect::<Result<Vec<_>, _>>().map_err(unreadable)?)
    }

    /// 한 차트 종류의 AIDA 전체 설정을 통째로 바꾼다(팝업에서 "저장"). 목록 밖 키·맞지 않는 값은 버리고, 남는 옵션이 없으면
    /// 그 종류의 설정을 지운다(기본 모양으로 되돌림). 바뀐 뒤의 전체 설정을 돌려준다.
    pub fn save_chart_style_settings(&self, chart_kind: String, options: Value) -> Result<Value, String> {
        let kind = clean_kind(Some(&Value::String(chart_kind))).ok_or_else(|| "Unknown chart kind.".to_string())?;
        let cleaned = options
            .as_object()
            .into_iter()
            .flatten()
            .filter_map(|(key, value)| clean_option(key, value).map(|value| (key.clone(), value)))
            .collect::<Vec<_>>();
        let mut connection = self.lock()?;
        let failed = |_| "Unable to save the chart style settings.".to_string();
        let transaction = connection.transaction().map_err(failed)?;
        transaction.execute("DELETE FROM app_chart_style_defaults WHERE chart_kind = ?1", params![kind]).map_err(failed)?;
        for (key, value) in &cleaned {
            transaction
                .execute(
                    "INSERT INTO app_chart_style_defaults (chart_kind, option_key, value_json) VALUES (?1, ?2, ?3)",
                    params![kind, key, value.to_string()],
                )
                .map_err(failed)?;
        }
        transaction.commit().map_err(failed)?;
        Self::system_chart_style_defaults_for(&connection)
    }

    /// 결과 하나의 차트 모양만 바꾼다(결과 화면의 "모양 편집"). 저장된 차트의 모양 옵션을 받은 것으로 통째로 바꾸고(목록 밖 값은 버림)
    /// 배치 옵션(가로·누적·100% 누적·도넛·정렬·보조 축)은 그대로 둔다. 다른 결과, 프로젝트·AIDA 기본값, 대시보드 카드는 바뀌지 않는다.
    pub fn update_analysis_run_chart_looks(&self, run_id: String, looks: Value) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?.ok_or_else(|| "No Workspace is selected.".to_string())?;
            let unavailable = || "The requested analysis result is not available in this Workspace.".to_string();
            fn unreadable<E>(_: E) -> String {
                "Unable to load the saved analysis result.".to_string()
            }
            let result_json: String = connection
                .query_row("SELECT result_json FROM analysis_runs WHERE id = ?1 AND workspace_id = ?2", params![run_id, workspace_id], |row| row.get(0))
                .optional()
                .map_err(unreadable)?
                .ok_or_else(unavailable)?;
            let mut result: AnalysisResultRecord = serde_json::from_str(&result_json).map_err(unreadable)?;
            let chart = result.chart_spec.as_mut().ok_or_else(no_look)?;
            apply_looks(chart, &looks)?;
            fn unsaved<E>(_: E) -> String {
                "Unable to save the chart look.".to_string()
            }
            let result_json = serde_json::to_string(&result).map_err(unsaved)?;
            connection
                .execute("UPDATE analysis_runs SET result_json = ?1 WHERE id = ?2 AND workspace_id = ?3", params![result_json, run_id, workspace_id])
                .map_err(unsaved)?;
        }
        self.snapshot()
    }

    /// 대시보드 카드 하나의 차트 모양만 바꾼다(카드 메뉴의 "차트 설정", 2026-12-19). 결과의 "모양 편집"과 같은 규칙으로 저장된
    /// 카드 차트의 모양 옵션을 바꾸고 배치 옵션은 둔다. 카드를 만든 결과, 다른 카드, 기본값은 바뀌지 않는다. 새로 고침은 저장된
    /// 카드 차트를 바탕으로 다시 그리므로(`rebuilt_chart_spec`) 모양이 그대로 남는다. 지금 고른 프로젝트의 카드만 바꾼다.
    pub fn update_dashboard_tile_chart_looks(&self, tile_id: String, looks: Value) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?.ok_or_else(|| "No Workspace is selected.".to_string())?;
            fn unreadable<E>(_: E) -> String {
                "Unable to load the dashboard card.".to_string()
            }
            fn unsaved<E>(_: E) -> String {
                "Unable to save the chart look.".to_string()
            }
            let chart_json: String = connection
                .query_row(
                    "SELECT chart_spec_json FROM dashboard_tiles WHERE id = ?1 AND workspace_id = ?2",
                    params![tile_id, workspace_id],
                    |row| row.get(0),
                )
                .optional()
                .map_err(unreadable)?
                .ok_or_else(|| "The dashboard card is not available in this project.".to_string())?;
            let mut chart: ChartSpecRecord = serde_json::from_str(&chart_json).map_err(unreadable)?;
            apply_looks(&mut chart, &looks)?;
            let chart_json = serde_json::to_string(&chart).map_err(unsaved)?;
            connection
                .execute("UPDATE dashboard_tiles SET chart_spec_json = ?1 WHERE id = ?2 AND workspace_id = ?3", params![chart_json, tile_id, workspace_id])
                .map_err(unsaved)?;
        }
        self.snapshot()
    }

    /// 저장한 답 하나의 `planning.followUp.chartStyle`을 반영한다(답 저장과 같은 연결에서). 옵션마다 최신 정정이 덮는다.
    /// savepoint 하나로 묶어 중간에 실패하면 모양 변경만 되돌린다. 답 저장은 그 결과와 상관없이 유지한다(호출자가 오류를 무시한다).
    pub(super) fn record_chart_style(
        connection: &Connection,
        workspace_id: &str,
        tab_id: &str,
        run_id: &str,
        planning: Option<&Value>,
    ) -> Result<(), String> {
        let Some(style) = planning.and_then(|planning| planning.get("followUp")).and_then(|follow_up| follow_up.get("chartStyle")) else {
            return Ok(());
        };
        let Some(kind) = clean_kind(style.get("kind")) else {
            return Ok(());
        };
        let options = style.get("options").and_then(Value::as_object).into_iter().flatten().filter_map(|(key, value)| {
            clean_option(key, value).map(|value| (key.clone(), value))
        });
        let options = options.collect::<Vec<_>>();
        if options.is_empty() {
            return Ok(());
        }
        let failed = |_| "Unable to save the project's chart style defaults.".to_string();
        connection.execute_batch("SAVEPOINT chart_style_defaults").map_err(failed)?;
        let written = options.iter().try_for_each(|(key, value)| {
            connection
                .execute(
                    "INSERT INTO chart_style_defaults (workspace_id, chart_kind, option_key, value_json, tab_id, run_id)
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6)
                     ON CONFLICT(workspace_id, chart_kind, option_key) DO UPDATE SET
                       value_json = excluded.value_json, tab_id = excluded.tab_id, run_id = excluded.run_id, updated_at = CURRENT_TIMESTAMP",
                    params![workspace_id, kind, key, value.to_string(), tab_id, run_id],
                )
                .map(|_| ())
                .map_err(failed)
        });
        match written {
            Ok(()) => connection.execute_batch("RELEASE chart_style_defaults").map_err(failed),
            Err(error) => {
                let _ = connection.execute_batch("ROLLBACK TO chart_style_defaults; RELEASE chart_style_defaults");
                Err(error)
            }
        }
    }
}

/// 저장된 행 (종류, 옵션, 값 JSON)을 {종류: {옵션: 값}}으로. 저장할 때 검사했지만 읽을 때도 모양이 맞는 것만 보낸다(손상된 행은 건너뛴다).
fn style_map(rows: Vec<(String, String, String)>) -> Result<Value, String> {
    let mut defaults = Map::new();
    for (kind, key, value) in rows {
        let Ok(value) = serde_json::from_str::<Value>(&value) else { continue };
        if let Some(value) = clean_option(&key, &value) {
            let entry = defaults.entry(kind).or_insert_with(|| Value::Object(Map::new()));
            if let Value::Object(options) = entry {
                options.insert(key, value);
            }
        }
    }
    Ok(Value::Object(defaults))
}

/// 모양이 다루는 차트 종류: null·빈 값이면 모든 차트("*"), 소문자 이름이면 그 종류, 그 밖은 None(저장하지 않음).
fn clean_kind(value: Option<&Value>) -> Option<String> {
    match value {
        None | Some(Value::Null) => Some("*".to_string()),
        Some(Value::String(kind)) => {
            let kind = kind.trim();
            if kind.is_empty() || kind == "*" {
                return Some("*".to_string());
            }
            let valid = kind.chars().count() <= MAX_KIND_CHARACTERS && kind.chars().all(|c| c.is_ascii_lowercase() || c == '_');
            valid.then(|| kind.to_string())
        }
        Some(_) => None,
    }
}

/// 옵션 하나: 알려진 키와 맞는 타입만(sidecar `chart_styles.clean_style`과 같은 범위). 색은 sidecar가 이름·#hex로 검사했고 여기서는 길이만 막는다.
/// 모양 옵션을 받는 차트인지: 표, 숫자 카드, 요청한 모양으로 그릴 수 없어 표가 된 것은 받지 않는다.
pub(super) fn takes_looks(chart: &ChartSpecRecord) -> bool {
    !(chart.kind == "table" || chart.kind == "metric" || chart.unavailable_reason.is_some())
}

fn no_look() -> String {
    "This result has no chart whose look can be changed.".to_string()
}

/// 차트 하나의 모양 옵션을 `looks`로 통째로 바꾼다(목록 밖 키·맞지 않는 값은 버림). 배치 옵션은 그대로 둔다. 모양을 바꿀 수 없는
/// 차트(표, 숫자 카드, 요청한 모양으로 그릴 수 없어 표가 된 것)는 거절한다. 결과의 "모양 편집"과 카드의 "차트 설정"이 함께 쓴다.
pub(super) fn apply_looks(chart: &mut ChartSpecRecord, looks: &Value) -> Result<(), String> {
    if !takes_looks(chart) {
        return Err(no_look());
    }
    fn unsaved<E>(_: E) -> String {
        "Unable to save the chart look.".to_string()
    }
    let mut options = match serde_json::to_value(chart.options.clone().unwrap_or_default()).map_err(unsaved)? {
        Value::Object(options) => options,
        _ => Map::new(),
    };
    options.retain(|key, _| !LOOK_KEYS.contains(&key.as_str()));
    for (key, value) in looks.as_object().into_iter().flatten() {
        if let Some(value) = LOOK_KEYS.contains(&key.as_str()).then(|| clean_option(key, value)).flatten() {
            options.insert(key.clone(), value);
        }
    }
    chart.options = if options.is_empty() {
        None
    } else {
        Some(serde_json::from_value::<ChartOptionsRecord>(Value::Object(options)).map_err(unsaved)?)
    };
    Ok(())
}

fn clean_option(key: &str, value: &Value) -> Option<Value> {
    match key {
        key if SIZE_OPTIONS.contains(&key) => value.as_str().filter(|size| SIZES.contains(size)).map(|size| Value::String(size.to_string())),
        "pointSize" => value.as_str().filter(|size| POINT_SIZES.contains(size)).map(|size| Value::String(size.to_string())),
        key if BOOLEAN_OPTIONS.contains(&key) => value.as_bool().map(Value::Bool),
        "colors" => {
            let colors = value
                .as_array()?
                .iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|color| !color.is_empty() && color.chars().count() <= MAX_COLOR_CHARACTERS)
                .take(MAX_COLORS)
                .map(|color| Value::String(color.to_string()))
                .collect::<Vec<_>>();
            (!colors.is_empty()).then_some(Value::Array(colors))
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contracts::{ChartSpecRecord, WorkspaceAccessModel};
    use uuid::Uuid;

    struct Project {
        database: AppDatabase,
        path: std::path::PathBuf,
        root: std::path::PathBuf,
        workspace: String,
        tab: String,
    }

    fn project(name: &str) -> Project {
        let root = std::env::temp_dir().join(format!("aida-chart-styles-{name}-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("orders.csv");
        std::fs::write(&csv, "channel,ordered_at\nAPP,2026-10-03 10:00:00\n").unwrap();
        let path = root.join("workspace.sqlite3");
        let database = AppDatabase::open_at(path.clone()).unwrap();
        database.create_workspace("Orders".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap();
        Project {
            workspace: state.selected_workspace_id.clone().unwrap(),
            tab: state.selected_tab_id.clone().unwrap(),
            database,
            path,
            root,
        }
    }

    fn fixture() -> Value {
        serde_json::from_str(include_str!("../../../tests/fixtures/contracts/chart-style-defaults.json")).unwrap()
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

    fn style(kind: Value, options: Value) -> Value {
        serde_json::json!({"followUp": {"kind": "CORRECTION", "chartStyle": {"kind": kind, "options": options}}})
    }

    #[test]
    fn a_correction_style_is_saved_per_option_latest_wins_and_sent_with_the_request_after_a_restart() {
        let project = project("record");
        let fixture = fixture();
        {
            let connection = project.database.lock().unwrap();
            for (index, stored) in fixture["storedDefaults"].as_array().unwrap().iter().enumerate() {
                let run = format!("run-{index}");
                insert_run(&connection, &project, &project.tab, &run);
                let kind = if stored["chartKind"] == "*" { Value::Null } else { stored["chartKind"].clone() };
                let options = serde_json::json!({ stored["optionKey"].as_str().unwrap(): stored["value"].clone() });
                AppDatabase::record_chart_style(&connection, &project.workspace, &project.tab, &run, Some(&style(kind, options))).unwrap();
            }
            // 같은 옵션을 다시 고치면 최신 정정이 덮는다: 가늘게 → 고정 fixture의 두껍게.
            insert_run(&connection, &project, &project.tab, "run-thin");
            AppDatabase::record_chart_style(&connection, &project.workspace, &project.tab, "run-thin",
                Some(&style(Value::String("bar".into()), serde_json::json!({"barWidth": "thin"})))).unwrap();
            insert_run(&connection, &project, &project.tab, "run-fixture");
            AppDatabase::record_chart_style(&connection, &project.workspace, &project.tab, "run-fixture", Some(&fixture["result"]["planning"])).unwrap();
            // 모르는 키·틀린 값·이상한 종류는 저장하지 않는다.
            insert_run(&connection, &project, &project.tab, "run-bad");
            AppDatabase::record_chart_style(&connection, &project.workspace, &project.tab, "run-bad",
                Some(&style(Value::String("bar".into()), serde_json::json!({"barWidth": "huge", "stack": true, "css": "x"})))).unwrap();
            AppDatabase::record_chart_style(&connection, &project.workspace, &project.tab, "run-bad",
                Some(&style(Value::String("Bar Chart!".into()), serde_json::json!({"legend": false})))).unwrap();
        }
        drop(project.database);
        let reopened = AppDatabase::open_at(project.path.clone()).unwrap();
        let request = reopened.analysis_request(project.tab.clone(), "채널별 주문 건수".to_string()).unwrap();
        assert_eq!(request["chartDefaults"], fixture["request"]["chartDefaults"], "the shared fixture shape, kept across a restart");
        drop(reopened);
        let _ = std::fs::remove_dir_all(&project.root);
    }

    #[test]
    fn deleting_the_chat_deletes_the_options_it_taught_and_deleting_the_project_deletes_all() {
        let project = project("delete");
        let other_tab = project.database.create_tab(Some("Other chat".to_string())).unwrap().selected_tab_id.unwrap();
        {
            let connection = project.database.lock().unwrap();
            insert_run(&connection, &project, &project.tab, "run-a");
            insert_run(&connection, &project, &other_tab, "run-b");
            AppDatabase::record_chart_style(&connection, &project.workspace, &project.tab, "run-a",
                Some(&style(Value::String("bar".into()), serde_json::json!({"barWidth": "thick"})))).unwrap();
            AppDatabase::record_chart_style(&connection, &project.workspace, &other_tab, "run-b",
                Some(&style(Value::String("bar".into()), serde_json::json!({"valueLabels": true})))).unwrap();
        }
        let request = project.database.analysis_request(other_tab.clone(), "q".to_string()).unwrap();
        assert_eq!(request["chartDefaults"], serde_json::json!({"bar": {"barWidth": "thick", "valueLabels": true}}), "every chat of the project");
        project.database.close_tab(project.tab.clone()).unwrap();
        let request = project.database.analysis_request(other_tab.clone(), "q".to_string()).unwrap();
        assert_eq!(request["chartDefaults"], serde_json::json!({"bar": {"valueLabels": true}}), "only the deleted chat's option is gone");
        project.database.create_workspace("Another".to_string(), WorkspaceAccessModel::Files).and_then(|_| project.database.create_tab(None)).unwrap();
        project.database.delete_workspace(project.workspace.clone()).unwrap();
        let left: i64 = project.database.lock().unwrap().query_row("SELECT COUNT(*) FROM chart_style_defaults", [], |row| row.get(0)).unwrap();
        assert_eq!(left, 0, "deleting the project deletes all of its chart styles");
        drop(project.database);
        let _ = std::fs::remove_dir_all(&project.root);
    }

    #[test]
    fn a_chart_spec_keeps_the_bar_width_option_when_saved_and_read_back() {
        let fixture = fixture();
        let spec: ChartSpecRecord = serde_json::from_value(fixture["result"]["chartSpec"].clone()).unwrap();
        assert_eq!(spec.options.as_ref().and_then(|options| options.bar_width.as_deref()), Some("thick"));
        assert_eq!(serde_json::to_value(&spec).unwrap()["options"], fixture["result"]["chartSpec"]["options"], "round trip keeps every option");
    }

    /// 모양 옵션 목록(`tests/fixtures/contracts/chart-look-options.json`, sidecar `chart_styles.LOOK_OPTIONS`)의 키와 값은 모두 저장되고,
    /// 목록 밖 키·맞지 않는 값은 버린다.
    #[test]
    fn every_look_in_the_shared_catalog_is_stored_and_other_values_are_dropped() {
        let catalog: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/chart-look-options.json")).unwrap();
        for option in catalog["options"].as_array().unwrap() {
            let key = option["key"].as_str().unwrap();
            let (good, bad) = match &option["values"] {
                Value::String(shape) if shape == "bool" => (Value::Bool(true), Value::String("yes".into())),
                Value::String(shape) if shape == "colors" => (serde_json::json!(["#2f6fdb"]), Value::String("red".into())),
                Value::Array(values) => (values[0].clone(), Value::String("huge".into())),
                other => panic!("unknown value shape {other}"),
            };
            assert_eq!(clean_option(key, &good), Some(good.clone()), "{key}");
            assert_eq!(clean_option(key, &bad), None, "{key}");
        }
        assert_eq!(clean_option("orientation", &Value::String("horizontal".into())), None, "layout options are not remembered");
        assert_eq!(clean_option("pointSize", &Value::String("thick".into())), None, "each size option has its own values");
    }

    /// AIDA 전체 설정(tests/fixtures/contracts/chart-style-settings.json): 종류 하나를 통째로 저장하고(목록 밖 값은 버림),
    /// 재시작 뒤에도 남고, 프로젝트 기본값과 따로 요청의 `systemChartDefaults`로 가며, 빈 옵션으로 저장하면 그 종류만 지워진다.
    #[test]
    fn aida_wide_chart_settings_are_saved_per_kind_survive_a_restart_and_go_with_each_request() {
        let project = project("settings");
        let fixture: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/chart-style-settings.json")).unwrap();
        let save = &fixture["saveRequest"];
        let saved = project.database.save_chart_style_settings(save["chartKind"].as_str().unwrap().to_string(), save["options"].clone()).unwrap();
        assert_eq!(saved, fixture["savedSettings"], "only catalog looks are kept");
        let saved = project.database.save_chart_style_settings("line".to_string(), serde_json::json!({"lineWidth": "thick"})).unwrap();
        assert_eq!(saved["line"], serde_json::json!({"lineWidth": "thick"}));
        let replaced = project.database.save_chart_style_settings("bar".to_string(), serde_json::json!({"legend": false})).unwrap();
        assert_eq!(replaced["bar"], serde_json::json!({"legend": false}), "saving a kind replaces all of its options");
        assert!(project.database.save_chart_style_settings("Bar Chart!".to_string(), serde_json::json!({})).is_err());
        let path = project.path.clone();
        drop(project.database);
        let reopened = AppDatabase::open_at(path).unwrap();
        assert_eq!(reopened.chart_style_settings().unwrap(), serde_json::json!({"bar": {"legend": false}, "line": {"lineWidth": "thick"}}));
        // 프로젝트 기본값(정정으로 배운 것)과 따로 간다. 저장소가 프로젝트와 무관하므로 어느 프로젝트의 요청에도 같다.
        let request = reopened.analysis_request(project.tab.clone(), "q".to_string()).unwrap();
        assert_eq!(request["systemChartDefaults"], serde_json::json!({"bar": {"legend": false}, "line": {"lineWidth": "thick"}}));
        assert_eq!(request["chartDefaults"], serde_json::json!({}));
        let cleared = reopened.save_chart_style_settings("bar".to_string(), serde_json::json!({})).unwrap();
        assert_eq!(cleared, serde_json::json!({"line": {"lineWidth": "thick"}}), "an empty save returns that kind to the default look");
        drop(reopened);
        let _ = std::fs::remove_dir_all(&project.root);
    }

    /// 결과 하나의 차트 모양 편집(tests/fixtures/contracts/chart-look-edit.json): 모양 옵션은 받은 것으로 바뀌고(목록 밖 키·값과 배치 옵션은 버림)
    /// 저장된 배치 옵션은 그대로, 다른 결과는 그대로, 재시작 뒤에도 남는다. 차트가 없는 결과는 거절한다.
    #[test]
    fn editing_one_charts_look_changes_only_that_chart_and_keeps_its_layout() {
        let project = project("edit-look");
        let fixture: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/chart-look-edit.json")).unwrap();
        {
            let connection = project.database.lock().unwrap();
            for run in ["run-edit", "run-other"] {
                insert_run(&connection, &project, &project.tab, run);
                let mut result: Value = serde_json::from_str(&connection
                    .query_row("SELECT result_json FROM analysis_runs WHERE id = ?1", params![run], |row| row.get::<_, String>(0)).unwrap()).unwrap();
                result["chartSpec"] = fixture["chartSpec"].clone();
                connection.execute("UPDATE analysis_runs SET result_json = ?1 WHERE id = ?2", params![result.to_string(), run]).unwrap();
            }
            insert_run(&connection, &project, &project.tab, "run-no-chart");
        }
        let state = project.database.update_analysis_run_chart_looks("run-edit".to_string(), fixture["looks"].clone()).unwrap();
        let saved = |runs: &[crate::AnalysisRun], id: &str| -> Value {
            let run = runs.iter().find(|run| run.id == id).unwrap();
            serde_json::to_value(run.result.chart_spec.as_ref().unwrap().options.as_ref().unwrap()).unwrap()
        };
        assert_eq!(saved(&state.analysis_runs, "run-edit"), fixture["savedOptions"]);
        assert_eq!(saved(&state.analysis_runs, "run-other"), fixture["chartSpec"]["options"], "other charts stay as they were");
        let cleared = project.database.update_analysis_run_chart_looks("run-edit".to_string(), serde_json::json!({})).unwrap();
        assert_eq!(saved(&cleared.analysis_runs, "run-edit"), serde_json::json!({"orientation": "horizontal", "sort": "desc"}), "the default look keeps the layout");
        project.database.update_analysis_run_chart_looks("run-edit".to_string(), fixture["looks"].clone()).unwrap();
        assert!(project.database.update_analysis_run_chart_looks("run-no-chart".to_string(), fixture["looks"].clone()).is_err());
        assert!(project.database.update_analysis_run_chart_looks("missing".to_string(), fixture["looks"].clone()).is_err());
        let path = project.path.clone();
        drop(project.database);
        let reopened = AppDatabase::open_at(path).unwrap();
        assert_eq!(saved(&reopened.snapshot().unwrap().analysis_runs, "run-edit"), fixture["savedOptions"], "kept after a restart");
        drop(reopened);
        let _ = std::fs::remove_dir_all(&project.root);
    }
}
