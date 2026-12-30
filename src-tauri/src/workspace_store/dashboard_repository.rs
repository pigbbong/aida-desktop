//! 프로젝트 대시보드(2026-12-18 모니터링 대시보드): 사용자가 프로젝트의 채팅 결과에서 골라 만든 카드 묶음.
//!
//! 카드는 출처가 된 분석 계획과 마지막으로 그린 차트를 저장한다. 다시 계산은 저장된 계획을 sidecar의 결정적 경로로
//! 다시 실행하므로 LLM 호출이 없다(`dashboard-refresh`). 다시 계산할 때마다 그때 카드들의 모습을 기록(snapshot)으로 남긴다.
//! 판 모양·자유 배치·테마는 없다: 화면이 카드 순서와 칸 크기(가로 칸·세로 줄 수)로 12칸 규칙 격자에 놓는다.
//! 말로 요청한 대시보드는 여기서 만들지 않는다: 답에 만들기 제안(`planning.dashboardOffer`)만 남기고 사용자가 만들기 창에서 확인한다.
//! 예전 빌드가 채팅 세션마다 쓴 파일 시스템 산출물은 한 번 지운다.
use crate::{
    AnalysisPlanRecord, AnalysisResultRecord, AppliedPeriodRecord, ChartPeriodKind, ChartRecomputeBlock, ChartSpecRecord, DashboardSnapshot, DashboardSnapshotSummary,
    DashboardSnapshotTrigger, DashboardTile, DashboardTileArrangeInput, DashboardTileRefreshError, DashboardTileScope, DashboardTileSize, DASHBOARD_GRID_COLUMNS, DASHBOARD_TILE_MAX_ROWS,
    MetricDefinition, MetricPreview,
    ProjectChart, ProjectDashboard, RefreshedCardDisplay, UnreadableRecord, UnreadableRecordKind, WorkspaceState,
};
use crate::data_source::{DataSource, SourceReference};
use rusqlite::{params, Connection, OptionalExtension, Row};
use serde_json::{Map, Value};
use std::{
    fs,
    path::{Path, PathBuf},
};
use uuid::Uuid;

use super::chart_style_repository::{apply_looks, takes_looks};
use super::metric_definition_read::stored_metric_definition;
use super::{saved_json, saved_text, split_unreadable, AppDatabase};

const MAX_DASHBOARD_NAME_CHARS: usize = 80;
const MAX_TILES_PER_DASHBOARD: i64 = 24;
/// "차트 가져오기" 목록에 보이는 최근 결과 수.
const MAX_PROJECT_CHARTS: usize = 200;
const MAX_TILE_TITLE_CHARS: usize = 160;
/// 대시보드마다 남기는 새로 고침 기록 수(오래된 것부터 지운다).
pub const MAX_DASHBOARD_SNAPSHOTS: i64 = 50;
const LEGACY_DASHBOARD_FILE_SUFFIX: &str = ".dashboard.json";
const LEGACY_DASHBOARD_CLEANUP_SETTING: &str = "legacy_session_dashboards_removed";
/// 대시보드 snapshot이 공유하는 UTC timestamp 형식(UI가 ISO 8601로 parse).
const ISO_NOW: &str = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')";

/// 저장 계획으로 다시 계산할 수 없는 이유(넣기 전에 알 수 있는 것만): 계획을 읽을 수 없거나 소스가 없음, 쓰는 소스가 프로젝트에서
/// 지워짐, 파일 소스의 파일이 없음. 원격 DB의 연결 상태는 보지 않는다(계산할 때 카드 실패로 보인다).
pub(crate) fn recompute_block(sources: &[DataSource], plan_json: &str) -> Option<ChartRecomputeBlock> {
    let Ok(plan) = serde_json::from_str::<AnalysisPlanRecord>(plan_json) else {
        return Some(ChartRecomputeBlock::PlanUnusable);
    };
    if plan.source_ids.is_empty() {
        return Some(ChartRecomputeBlock::PlanUnusable);
    }
    for source_id in &plan.source_ids {
        let Some(source) = sources.iter().find(|source| &source.id == source_id) else {
            return Some(ChartRecomputeBlock::SourceRemoved);
        };
        if let SourceReference::LocalFile { path, .. } = &source.source_reference {
            if !Path::new(path).exists() {
                return Some(ChartRecomputeBlock::SourceFileMissing);
            }
        }
    }
    None
}

/// 저장된 결과 JSON이 한 메시지의 여러 질문 중 하나면 그 묶음 id와 질문 번호(`planning.requestGroup`), 아니면 None.
pub(crate) fn request_group_of(result_json: &str) -> Option<(String, u64)> {
    let result = serde_json::from_str::<Value>(result_json).ok()?;
    let group = &result["planning"]["requestGroup"];
    Some((group["id"].as_str()?.to_string(), group["index"].as_u64()?))
}

/// 다시 만들 카드와, 요청을 만들 때 읽은 그 카드의 계획(`plan_json`). 다시 만들기는 sidecar 실행이 끝난 뒤 저장하므로, 그 사이
/// 정정(`apply_correction_to_cards`)이 카드의 계획을 바꿨으면 이 계획으로 만든 결과를 그 카드에 쓰지 않는다.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DashboardTileRefreshTarget {
    pub tile_id: String,
    pub plan_json: String,
}

/// 카드 하나를 다시 만들기 위한 sidecar 입력, 또는 다시 만들 수 없는 이유.
pub type DashboardTileRefreshRequest = (DashboardTileRefreshTarget, Result<serde_json::Value, DashboardTileRefreshError>);
/// 카드 하나의 새로고침 결과: 새 결과, 다시 계산한 기간(있으면), 새 결과의 컬럼 의미와 단위(예전 sidecar는 없음).
pub type RefreshedTile = (AnalysisResultRecord, Option<Vec<AppliedPeriodRecord>>, Option<RefreshedCardDisplay>);
pub type DashboardTileRefreshOutcome = (DashboardTileRefreshTarget, Result<RefreshedTile, DashboardTileRefreshError>);

fn dashboard_tile_from_row(row: &Row<'_>, dashboard_id: &str) -> Option<DashboardTile> {
    // 칸 크기가 범위 밖이면(손으로 고친 DB 등) 정하지 않은 크기로 읽는다.
    let cells = |index: usize, most: u8| Some(row.get::<_, Option<i64>>(index).ok()?.and_then(|value| grid_cells(value, most)));
    let tile = DashboardTile {
        id: row.get(0).ok()?,
        dashboard_id: dashboard_id.to_string(),
        position: row.get(1).ok()?,
        source_run_id: row.get(2).ok()?,
        request_text: row.get(3).ok()?,
        chart_spec: saved_json(row, 4)?,
        snapshot_at: row.get(5).ok()?,
        refresh_error: row.get::<_, Option<String>>(6).ok()?.as_deref().map(DashboardTileRefreshError::from_database_value),
        // 기간·조건은 값의 근거다. 읽지 못하면 근거 없이 값만 보이지 않고 카드를 읽지 못한 것으로 둔다.
        scope: match row.get::<_, Option<String>>(7).ok()? {
            Some(json) => serde_json::from_str(&json).ok()?,
            None => None,
        },
        // 화면 서식용이라 읽지 못해도 카드는 보인다(새로고침은 계획을 엄격히 읽는다).
        plan: saved_json(row, 8),
        question: row.get(9).ok()?,
        size: DashboardTileSize::from_database_value(row.get::<_, Option<String>>(10).ok()?.as_deref()),
        title: row.get(11).ok()?,
        width: cells(12, DASHBOARD_GRID_COLUMNS)?,
        height: cells(13, DASHBOARD_TILE_MAX_ROWS)?,
        // 정의를 읽지 못하면(손으로 고친 DB 등) "카드 편집"만 없고 카드는 보인다. 첫 모양으로 저장된 정의는 지금 모양으로 읽는다.
        definition: row.get::<_, Option<String>>(14).ok()?.and_then(|json| stored_metric_definition(&json)),
    };
    Some(tile.with_legacy_size())
}

impl AppDatabase {
    pub(super) fn project_dashboards_for(
        connection: &Connection,
        workspace_id: &str,
    ) -> Result<(Vec<ProjectDashboard>, Vec<UnreadableRecord>), String> {
        let mut statement = connection
            .prepare(
                "SELECT d.id, d.name, d.created_at, d.updated_at,
                        (SELECT MAX(s.taken_at) FROM dashboard_snapshots s WHERE s.dashboard_id = d.id)
                 FROM project_dashboards d WHERE d.workspace_id = ?1 ORDER BY d.created_at, d.id",
            )
            .map_err(|_| "Unable to load dashboards.".to_string())?;
        let rows = statement
            .query_map([workspace_id], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    saved_text(row, 1),
                    saved_text(row, 2),
                    saved_text(row, 3),
                    row.get::<_, Option<String>>(4).ok().flatten(),
                ))
            })
            .map_err(|_| "Unable to load dashboards.".to_string())?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| "Unable to load dashboards.".to_string())?;
        let mut unreadable = Vec::new();
        let dashboards = rows
            .into_iter()
            .map(|(id, name, created_at, updated_at, refreshed_at)| {
                let (tiles, unread) = Self::dashboard_tiles_for(connection, &id)?;
                unreadable.extend(unread);
                Ok(ProjectDashboard { id, workspace_id: workspace_id.to_string(), name, created_at, updated_at, refreshed_at, tiles })
            })
            .collect::<Result<Vec<_>, String>>()?;
        Ok((dashboards, unreadable))
    }

    /// 대시보드의 카드 목록(순서대로)과, 저장된 내용이 손상돼 읽지 못한 카드. 하나가 손상돼도 나머지 카드는 읽는다.
    fn dashboard_tiles_for(connection: &Connection, dashboard_id: &str) -> Result<(Vec<DashboardTile>, Vec<UnreadableRecord>), String> {
        let failure = |_| "Unable to load dashboard cards.".to_string();
        let rows = connection
            .prepare(
                "SELECT id, position, source_run_id, request_text, chart_spec_json, snapshot_at, COALESCE(refresh_failure, refresh_error),
                        scope_json, plan_json, question, size, title, grid_width, grid_height, definition_json
                 FROM dashboard_tiles WHERE dashboard_id = ?1 ORDER BY position, id",
            )
            .map_err(failure)?
            .query_map([dashboard_id], |row| {
                Ok(match dashboard_tile_from_row(row, dashboard_id) {
                    Some(tile) => Ok(tile),
                    None => Err(UnreadableRecord {
                        kind: UnreadableRecordKind::DashboardCard,
                        id: row.get(0)?,
                        // 사용자가 붙인 이름, 다듬은 질문, 원래 질문 순서로 이름표를 쓴다.
                        name: [11, 9, 3].into_iter().map(|index| saved_text(row, index)).find(|text| !text.is_empty()).unwrap_or_default(),
                        owner_id: Some(dashboard_id.to_string()),
                        created_at: None,
                    }),
                })
            })
            .map_err(failure)?
            .collect::<Result<Vec<_>, _>>()
            .map_err(failure)?;
        Ok(split_unreadable(rows))
    }

    pub fn rename_project_dashboard(&self, dashboard_id: String, name: String) -> Result<WorkspaceState, String> {
        let name = validated_dashboard_name(&name)?;
        {
            let connection = self.lock()?;
            let workspace_id = Self::selected_workspace(&connection)?;
            let changed = connection
                .execute(
                    &format!("UPDATE project_dashboards SET name = ?1, updated_at = {ISO_NOW} WHERE id = ?2 AND workspace_id = ?3"),
                    params![name, dashboard_id, workspace_id],
                )
                .map_err(|_| "Unable to rename the dashboard.".to_string())?;
            if changed == 0 {
                return Err(missing_dashboard());
            }
        }
        self.snapshot()
    }

    pub fn delete_project_dashboard(&self, dashboard_id: String) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::selected_workspace(&connection)?;
            let changed = connection
                .execute(
                    "DELETE FROM project_dashboards WHERE id = ?1 AND workspace_id = ?2",
                    params![dashboard_id, workspace_id],
                )
                .map_err(|_| "Unable to delete the dashboard.".to_string())?;
            if changed == 0 {
                return Err(missing_dashboard());
            }
        }
        self.snapshot()
    }

    /// 만들기 창과 "지표 추가"(2026-12-18): 선택한 프로젝트의 결과 여러 개를 고른 순서대로 한 대시보드에 카드로 넣는다.
    /// 기존 대시보드나 새 대시보드 이름 중 하나가 필요하다. 모두 넣거나 하나도 넣지 않는다(한 transaction). 행이 없는 결과,
    /// 같은 결과를 두 번 고른 목록, 카드 상한을 넘는 목록은 거절한다.
    pub fn add_analysis_runs_to_dashboard(
        &self,
        run_ids: Vec<String>,
        dashboard_id: Option<String>,
        new_dashboard_name: Option<String>,
    ) -> Result<WorkspaceState, String> {
        if run_ids.is_empty() {
            return Err("Choose at least one chart to add.".to_string());
        }
        if run_ids.len() as i64 > MAX_TILES_PER_DASHBOARD {
            return Err(format!("A dashboard can hold up to {MAX_TILES_PER_DASHBOARD} cards."));
        }
        if run_ids.iter().enumerate().any(|(index, id)| run_ids[..index].contains(id)) {
            return Err("The same chart is chosen twice.".to_string());
        }
        {
            let mut connection = self.lock()?;
            let workspace_id = Self::selected_workspace(&connection)?;
            let transaction = connection
                .transaction()
                .map_err(|_| "Unable to add the charts to the dashboard.".to_string())?;
            let dashboard_id = Self::target_dashboard(&transaction, &workspace_id, dashboard_id, new_dashboard_name)?;
            for run_id in &run_ids {
                Self::insert_run_tile_with_rows(&transaction, &workspace_id, run_id, &dashboard_id)?;
            }
            Self::touch_dashboard(&transaction, &dashboard_id)?;
            transaction
                .commit()
                .map_err(|_| "Unable to add the charts to the dashboard.".to_string())?;
        }
        self.snapshot()
    }

    /// 카드 편집기의 미리 보기 요청(sidecar `metric-preview`): 정의가 고른 이 프로젝트의 테이블(시작 테이블과 이은 테이블)만
    /// 런타임 소스로 담는다. 다른 프로젝트의 테이블, 두 번 고른 테이블, 지금 읽을 수 없는 테이블은 거절한다.
    pub fn metric_preview_request(&self, definition: &MetricDefinition, locale: &str) -> Result<Value, String> {
        let connection = self.lock()?;
        let workspace_id = Self::selected_workspace(&connection)?;
        let sources = Self::data_sources_for(&connection, &workspace_id)?;
        let wanted = definition.source_ids();
        if (1..wanted.len()).any(|index| wanted[..index].contains(&wanted[index])) {
            return Err("A table can be joined only once.".to_string());
        }
        let mut runtime = Vec::with_capacity(wanted.len());
        for source_id in &wanted {
            let source = sources
                .iter()
                .find(|source| &source.id == source_id)
                .ok_or_else(|| "The table is not in this project.".to_string())?;
            runtime.push(
                Self::analysis_runtime_source(&connection, source)?
                    .ok_or_else(|| "This table cannot be read for a dashboard card.".to_string())?,
            );
        }
        Ok(serde_json::json!({
            "definition": definition,
            "locale": if locale == "ko" { "ko" } else { "en" },
            "applicationDatabase": self.database_path,
            "workspaceId": workspace_id,
            "sources": runtime,
        }))
    }

    /// 지표 빌더로 만든 지표를 대시보드 맨 뒤 카드로 넣는다(기존 대시보드 또는 새 이름). 출처 답은 없고(`source_run_id` NULL),
    /// 정의·계획·마지막 결과(미리 보기와 같은 sidecar 응답)를 저장한다. 갱신은 다른 카드처럼 저장된 계획을 다시 실행한다.
    /// `looks`는 편집기 "모양" 탭에서 고른 차트 모양이며 카드와 한 번에 저장한다(모양을 받지 않는 차트면 무시).
    pub fn add_metric_to_dashboard(
        &self,
        preview: MetricPreview,
        dashboard_id: Option<String>,
        new_dashboard_name: Option<String>,
        looks: Option<Value>,
    ) -> Result<WorkspaceState, String> {
        {
            let mut connection = self.lock()?;
            let workspace_id = Self::selected_workspace(&connection)?;
            let mut content = Self::metric_content(&connection, &workspace_id, &preview)?;
            if let Some(looks) = looks.as_ref() {
                content.chart_spec_json = Self::chart_with_looks(&content.chart_spec_json, looks)?;
            }
            let transaction = connection.transaction().map_err(|_| "Unable to add the metric to the dashboard.".to_string())?;
            let dashboard_id = Self::target_dashboard(&transaction, &workspace_id, dashboard_id, new_dashboard_name)?;
            let tile_count: i64 = transaction
                .query_row("SELECT COUNT(*) FROM dashboard_tiles WHERE dashboard_id = ?1", [&dashboard_id], |row| row.get(0))
                .map_err(|_| "Unable to load the dashboard.".to_string())?;
            if tile_count >= MAX_TILES_PER_DASHBOARD {
                return Err(format!("A dashboard can hold up to {MAX_TILES_PER_DASHBOARD} cards."));
            }
            transaction
                .execute(
                    "INSERT INTO dashboard_tiles (id, dashboard_id, workspace_id, position, source_run_id, request_text, plan_json, chart_spec_json, snapshot_at, scope_json, definition_json)
                     VALUES (?1, ?2, ?3, COALESCE((SELECT MAX(position) + 1 FROM dashboard_tiles WHERE dashboard_id = ?2), 0), NULL, ?4, ?5, ?6,
                             strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), ?7, ?8)",
                    params![
                        Uuid::new_v4().to_string(),
                        dashboard_id,
                        workspace_id,
                        content.request_text,
                        content.plan_json,
                        content.chart_spec_json,
                        content.scope_json,
                        content.definition_json,
                    ],
                )
                .map_err(|_| "Unable to add the metric to the dashboard.".to_string())?;
            Self::touch_dashboard(&transaction, &dashboard_id)?;
            transaction.commit().map_err(|_| "Unable to add the metric to the dashboard.".to_string())?;
        }
        self.snapshot()
    }

    /// "카드 편집": 카드 편집기로 만든 카드의 정의를 바꾼 미리 보기로 계획·결과·정의를 덮어쓴다. 자리·칸 크기·사용자 카드 이름은
    /// 그대로다. `looks`(편집기 "모양" 탭)가 있으면 그 모양을 정의와 한 번에 저장하고(모양을 받지 않는 차트면 무시), 없으면 차트 종류가
    /// 같을 때 카드의 차트 모양(차트 설정)을 그대로 둔다. 채팅 결과에서 온 카드는 바꾸지 않는다.
    pub fn update_dashboard_tile_metric(&self, tile_id: String, preview: MetricPreview, looks: Option<Value>) -> Result<WorkspaceState, String> {
        {
            let mut connection = self.lock()?;
            let workspace_id = Self::selected_workspace(&connection)?;
            let saved: Option<(String, String, Option<String>)> = connection
                .query_row(
                    "SELECT dashboard_id, chart_spec_json, definition_json FROM dashboard_tiles WHERE id = ?1 AND workspace_id = ?2",
                    params![tile_id, workspace_id],
                    |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
                )
                .optional()
                .map_err(|_| "Unable to load the dashboard card.".to_string())?;
            let (dashboard_id, chart_json, definition_json) =
                saved.ok_or_else(|| "The dashboard card is not available in this project.".to_string())?;
            if definition_json.is_none() {
                return Err("Only a card made in the card editor can be edited.".to_string());
            }
            let mut content = Self::metric_content(&connection, &workspace_id, &preview)?;
            if let Some(looks) = looks.as_ref() {
                content.chart_spec_json = Self::chart_with_looks(&content.chart_spec_json, looks)?;
            } else if let Ok(previous) = serde_json::from_str::<ChartSpecRecord>(&chart_json) {
                let mut chart: ChartSpecRecord =
                    serde_json::from_str(&content.chart_spec_json).map_err(|_| "Unable to update the dashboard card.".to_string())?;
                if previous.kind == chart.kind && previous.options.is_some() {
                    chart.options = previous.options;
                    content.chart_spec_json = serde_json::to_string(&chart).map_err(|_| "Unable to update the dashboard card.".to_string())?;
                }
            }
            let transaction = connection.transaction().map_err(|_| "Unable to update the dashboard card.".to_string())?;
            transaction
                .execute(
                    "UPDATE dashboard_tiles SET request_text = ?1, plan_json = ?2, chart_spec_json = ?3, snapshot_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'),
                            scope_json = ?4, definition_json = ?5, question = NULL, refresh_error = NULL, refresh_failure = NULL WHERE id = ?6 AND workspace_id = ?7",
                    params![
                        content.request_text,
                        content.plan_json,
                        content.chart_spec_json,
                        content.scope_json,
                        content.definition_json,
                        tile_id,
                        workspace_id
                    ],
                )
                .map_err(|_| "Unable to update the dashboard card.".to_string())?;
            Self::touch_dashboard(&transaction, &dashboard_id)?;
            transaction.commit().map_err(|_| "Unable to update the dashboard card.".to_string())?;
        }
        self.snapshot()
    }

    /// 카드에 저장할 차트에 고른 모양을 입힌다. 모양을 받지 않는 차트(표·숫자 카드·표로 대체된 차트)는 그대로 둔다.
    fn chart_with_looks(chart_spec_json: &str, looks: &Value) -> Result<String, String> {
        fn unsaved<E>(_: E) -> String {
            "Unable to save the chart look.".to_string()
        }
        let mut chart: ChartSpecRecord = serde_json::from_str(chart_spec_json).map_err(unsaved)?;
        if !takes_looks(&chart) {
            return Ok(chart_spec_json.to_string());
        }
        apply_looks(&mut chart, looks)?;
        serde_json::to_string(&chart).map_err(unsaved)
    }

    /// 미리 보기 응답이 카드에 담기는 내용. 계획이 정의가 고른 이 프로젝트의 테이블만(빠짐·더함 없이) 읽고 다시 계산할 수 있어야 한다.
    fn metric_content(connection: &Connection, workspace_id: &str, preview: &MetricPreview) -> Result<MetricContent, String> {
        let mut named = preview.definition.source_ids();
        let mut planned = preview.plan.source_ids.clone();
        named.sort();
        planned.sort();
        let mut distinct = named.clone();
        distinct.dedup();
        if distinct.len() != named.len() || planned != named || preview.result.source_ids != preview.plan.source_ids {
            return Err("The card must read only the tables it names.".to_string());
        }
        let sources = Self::data_sources_for(connection, workspace_id)?;
        if !named.iter().all(|source_id| sources.iter().any(|source| &source.id == source_id)) {
            return Err("The table is not in this project.".to_string());
        }
        let unsaved = |_| "Unable to save the dashboard metric.".to_string();
        let plan_json = serde_json::to_string(&preview.plan).map_err(unsaved)?;
        if recompute_block(&sources, &plan_json).is_some() {
            return Err("This metric could not be recalculated, so it cannot go on a dashboard.".to_string());
        }
        let title: String = preview.title.trim().chars().take(MAX_TILE_TITLE_CHARS).collect();
        let whole = whole_preview_result(&preview.result);
        let chart_spec = tile_chart_spec(&whole, &title);
        let scope = tile_scope(&whole, &chart_spec, run_periods(&whole));
        Ok(MetricContent {
            request_text: title,
            plan_json,
            chart_spec_json: serde_json::to_string(&chart_spec).map_err(unsaved)?,
            scope_json: serde_json::to_string(&scope).map_err(unsaved)?,
            definition_json: serde_json::to_string(&preview.definition).map_err(unsaved)?,
        })
    }

    /// 넣을 대시보드: 주어진 id(이 프로젝트의 것이어야 함) 또는 주어진 이름으로 새로 만든 대시보드.
    fn target_dashboard(
        connection: &Connection,
        workspace_id: &str,
        dashboard_id: Option<String>,
        new_dashboard_name: Option<String>,
    ) -> Result<String, String> {
        match (dashboard_id, new_dashboard_name) {
            (Some(dashboard_id), _) => {
                let exists: bool = connection
                    .query_row(
                        "SELECT EXISTS(SELECT 1 FROM project_dashboards WHERE id = ?1 AND workspace_id = ?2)",
                        params![dashboard_id, workspace_id],
                        |row| row.get(0),
                    )
                    .map_err(|_| "Unable to load the dashboard.".to_string())?;
                if !exists {
                    return Err(missing_dashboard());
                }
                Ok(dashboard_id)
            }
            (None, Some(name)) => Self::insert_dashboard(connection, workspace_id, &validated_dashboard_name(&name)?),
            (None, None) => Err("Choose a dashboard or name a new one.".to_string()),
        }
    }

    /// 행이 있는 결과만 카드로 넣는다(화면이 고를 수 있게 보이는 결과와 같은 조건).
    fn insert_run_tile_with_rows(connection: &Connection, workspace_id: &str, run_id: &str, dashboard_id: &str) -> Result<(), String> {
        Self::run_rows_in(connection, workspace_id, run_id)?;
        Self::insert_run_tile(connection, workspace_id, run_id, dashboard_id)
    }

    /// 대시보드에 넣을 수 있는 답인지(행이 있고 다시 계산할 수 있음). 아니면 넣지 않는 이유.
    fn run_rows_in(connection: &Connection, workspace_id: &str, run_id: &str) -> Result<(), String> {
        let (result_json, plan_json): (String, String) = connection
            .query_row(
                "SELECT result_json, plan_json FROM analysis_runs WHERE id = ?1 AND workspace_id = ?2",
                params![run_id, workspace_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(|_| "Unable to load the analysis result.".to_string())?
            .ok_or_else(|| "The analysis result is not available in this project.".to_string())?;
        let result: AnalysisResultRecord =
            serde_json::from_str(&result_json).map_err(|_| "Unable to load the analysis result.".to_string())?;
        if result.rows.is_empty() {
            return Err("This answer has no result to add to a dashboard.".to_string());
        }
        if recompute_block(&Self::data_sources_for(connection, workspace_id)?, &plan_json).is_some() {
            return Err("This answer can no longer be recalculated, so it cannot go on a dashboard.".to_string());
        }
        Ok(())
    }

    /// 결과 하나를 대시보드 맨 뒤 카드로 넣는다(카드 상한 검사 포함). 저장은 호출한 transaction이 정한다.
    fn insert_run_tile(connection: &Connection, workspace_id: &str, run_id: &str, dashboard_id: &str) -> Result<(), String> {
        let content = Self::tile_content(connection, workspace_id, run_id)?;
        let tile_count: i64 = connection
            .query_row(
                "SELECT COUNT(*) FROM dashboard_tiles WHERE dashboard_id = ?1",
                [dashboard_id],
                |row| row.get(0),
            )
            .map_err(|_| "Unable to load the dashboard.".to_string())?;
        if tile_count >= MAX_TILES_PER_DASHBOARD {
            return Err(format!("A dashboard can hold up to {MAX_TILES_PER_DASHBOARD} cards."));
        }
        connection
            .execute(
                "INSERT INTO dashboard_tiles (id, dashboard_id, workspace_id, position, source_run_id, request_text, plan_json, chart_spec_json, snapshot_at, scope_json, question)
                 VALUES (?1, ?2, ?3, COALESCE((SELECT MAX(position) + 1 FROM dashboard_tiles WHERE dashboard_id = ?2), 0), ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
                params![
                    Uuid::new_v4().to_string(),
                    dashboard_id,
                    workspace_id,
                    run_id,
                    content.request_text,
                    content.plan_json,
                    content.chart_spec_json,
                    content.snapshot_at,
                    content.scope_json,
                    content.question,
                ],
            )
            .map_err(|_| "Unable to add the result to the dashboard.".to_string())?;
        Ok(())
    }

    /// 실행 하나가 카드에 담기는 내용(질문·계획·차트·결과 범위·그 시각). 카드를 새로 넣을 때와 정정 답으로 덮어쓸 때 같은 것을 쓴다.
    fn tile_content(connection: &Connection, workspace_id: &str, run_id: &str) -> Result<TileContent, String> {
        let (request_text, plan_json, result_json, snapshot_at): (String, String, String, String) = connection
            .query_row(
                "SELECT request_text, plan_json, result_json, strftime('%Y-%m-%dT%H:%M:%SZ', created_at)
                 FROM analysis_runs WHERE id = ?1 AND workspace_id = ?2",
                params![run_id, workspace_id],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .optional()
            .map_err(|_| "Unable to load the analysis result.".to_string())?
            .ok_or_else(|| "The analysis result is not available in this project.".to_string())?;
        let result: AnalysisResultRecord = serde_json::from_str(&result_json)
            .map_err(|_| "Unable to load the analysis result.".to_string())?;
        let chart_spec = tile_chart_spec(&result, &request_text);
        let question = followed_question(&result, &request_text);
        let chart_spec_json = serde_json::to_string(&chart_spec)
            .map_err(|_| "Unable to add the result to the dashboard.".to_string())?;
        let scope_json = serde_json::to_string(&tile_scope(&result, &chart_spec, run_periods(&result)))
            .map_err(|_| "Unable to add the result to the dashboard.".to_string())?;
        Ok(TileContent { request_text, plan_json, chart_spec_json, snapshot_at, scope_json, question })
    }

    /// 정정 답이 나오면(`planning.followUp.kind`가 CORRECTION) 그 정정이 고친 답(`previousRunId`)에서 만든 대시보드 카드를 정정 답으로 덮어쓴다
    /// (2026-12-11 사용자 결정). 카드의 자리·크기·배치는 그대로고, 질문·계획·차트·마지막 결과·기준 시각과 출처 답(`source_run_id`)이 정정 답의 것이 된다.
    /// 그래서 다음 정정은 이 카드를 다시 찾는다. 모델을 다시 부르지 않는다: 정정 답이 이미 계산한 계획을 그대로 쓴다.
    /// 덮은 카드가 있으면 `planning.dashboardCorrected`(카드 수, 대시보드)를 그 답에 남기고 true. 카드가 없거나 정정 답에 쓸 결과가 없으면 false.
    pub fn apply_correction_to_cards(&self, tab_id: &str) -> Result<bool, String> {
        let mut connection = self.lock()?;
        let unreadable = |_| "Unable to load the saved analysis result.".to_string();
        let row: Option<(String, String, String)> = connection
            .query_row(
                "SELECT id, workspace_id, result_json FROM analysis_runs WHERE tab_id = ?1 ORDER BY created_at DESC, rowid DESC LIMIT 1",
                params![tab_id],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .optional()
            .map_err(unreadable)?;
        let Some((run_id, workspace_id, result_json)) = row else { return Ok(false) };
        let mut result: AnalysisResultRecord =
            serde_json::from_str(&result_json).map_err(|_| "Unable to load the saved analysis result.".to_string())?;
        let corrected = result.planning.as_ref().and_then(|planning| planning.pointer("/followUp")).filter(|follow| follow["kind"] == "CORRECTION");
        let Some(previous) = corrected.and_then(|follow| follow["previousRunId"].as_str()).map(str::to_string) else { return Ok(false) };
        if previous == run_id || result.rows.is_empty() || failed_correction(&result) {
            return Ok(false);
        }
        let transaction = connection.transaction().map_err(unreadable)?;
        let mut boards: Vec<(String, String, String)> = {
            let mut statement = transaction
                .prepare(
                    "SELECT t.id, d.id, d.name FROM dashboard_tiles t JOIN project_dashboards d ON d.id = t.dashboard_id
                     WHERE t.source_run_id = ?1 AND t.workspace_id = ?2 ORDER BY d.created_at, t.position",
                )
                .map_err(unreadable)?;
            let rows = statement
                .query_map(params![previous, workspace_id], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
                .map_err(unreadable)?;
            rows.collect::<Result<_, _>>().map_err(unreadable)?
        };
        // 읽지 못한 카드는 덮어쓰지 않는다: 저장된 내용이 그대로 남아야 한다.
        let mut readable = std::collections::HashSet::new();
        for dashboard_id in boards.iter().map(|(_, dashboard_id, _)| dashboard_id).collect::<std::collections::BTreeSet<_>>() {
            readable.extend(Self::dashboard_tiles_for(&transaction, dashboard_id)?.0.into_iter().map(|tile| tile.id));
        }
        boards.retain(|(tile_id, _, _)| readable.contains(tile_id));
        if boards.is_empty() {
            return Ok(false);
        }
        let content = Self::tile_content(&transaction, &workspace_id, &run_id)?;
        for (tile_id, dashboard_id, _) in &boards {
            transaction
                .execute(
                    "UPDATE dashboard_tiles SET source_run_id = ?1, request_text = ?2, plan_json = ?3, chart_spec_json = ?4, snapshot_at = ?5,
                            scope_json = ?6, question = ?7, refresh_error = NULL, refresh_failure = NULL WHERE id = ?8",
                    params![
                        run_id,
                        content.request_text,
                        content.plan_json,
                        content.chart_spec_json,
                        content.snapshot_at,
                        content.scope_json,
                        content.question,
                        tile_id
                    ],
                )
                .map_err(|_| "Unable to update the dashboard card.".to_string())?;
            Self::touch_dashboard(&transaction, dashboard_id)?;
        }
        let mut named: Vec<Value> = Vec::new();
        for (_, dashboard_id, name) in &boards {
            if !named.iter().any(|board| board["dashboardId"] == *dashboard_id) {
                named.push(serde_json::json!({"dashboardId": dashboard_id, "dashboardName": name}));
            }
        }
        if let Some(planning) = result.planning.get_or_insert_with(|| Value::Object(Map::new())).as_object_mut() {
            planning.insert("dashboardCorrected".to_string(), serde_json::json!({"cards": boards.len(), "dashboards": named}));
        }
        let result_json = serde_json::to_string(&result).map_err(|_| "Unable to save the analysis result.".to_string())?;
        transaction
            .execute("UPDATE analysis_runs SET result_json = ?1 WHERE id = ?2", params![result_json, run_id])
            .map_err(|_| "Unable to save the analysis result.".to_string())?;
        transaction.commit().map_err(|_| "Unable to update the dashboard card.".to_string())?;
        Ok(true)
    }

    fn touch_dashboard(connection: &Connection, dashboard_id: &str) -> Result<(), String> {
        connection
            .execute(&format!("UPDATE project_dashboards SET updated_at = {ISO_NOW} WHERE id = ?1"), [dashboard_id])
            .map(|_| ())
            .map_err(|_| "Unable to add the result to the dashboard.".to_string())
    }

    /// 만들기 창과 "지표 추가" 목록: 선택한 프로젝트의 모든 채팅에서 행이 있는 결과(고치기에 실패한 답 제외), 사용자가
    /// 저장한 답 먼저, 그 안에서 최근 것부터 `MAX_PROJECT_CHARTS`개. 카드에 들어갈 차트의 종류와 제목을 함께 준다(넣으면 그대로 카드가 된다).
    pub fn project_charts(&self) -> Result<Vec<ProjectChart>, String> {
        let connection = self.lock()?;
        let workspace_id = Self::selected_workspace(&connection)?;
        let unreadable = |_| "Unable to load the project's charts.".to_string();
        let mut statement = connection
            .prepare(
                "SELECT r.id, r.tab_id, t.title, r.request_text, r.result_json, strftime('%Y-%m-%dT%H:%M:%SZ', r.created_at),
                        r.confirmed_at IS NOT NULL, r.plan_json
                 FROM analysis_runs r JOIN analysis_tabs t ON t.id = r.tab_id
                 WHERE r.workspace_id = ?1
                 ORDER BY r.confirmed_at IS NULL, r.created_at DESC, r.id DESC",
            )
            .map_err(unreadable)?;
        let rows = statement
            .query_map([&workspace_id], |row| Ok(<(String, String, String, String, String, String, bool, String)>::try_from(row).ok()))
            .map_err(unreadable)?;
        let sources = Self::data_sources_for(&connection, &workspace_id)?;
        let mut charts = Vec::new();
        for row in rows {
            // 읽을 수 없는 저장 결과는 목록에서 뺀다.
            let Some((run_id, chat_id, chat_title, request_text, result_json, created_at, saved, plan_json)) = row.map_err(unreadable)? else { continue };
            let Ok(result) = serde_json::from_str::<AnalysisResultRecord>(&result_json) else { continue };
            if result.rows.is_empty() || failed_correction(&result) {
                continue;
            }
            let chart_spec = tile_chart_spec(&result, &request_text);
            let question = followed_question(&result, &request_text).unwrap_or(request_text);
            let period_kind = ChartPeriodKind::of(&run_periods(&result));
            let blocked = recompute_block(&sources, &plan_json);
            charts.push(ProjectChart {
                run_id,
                chat_id,
                chat_title,
                question,
                chart_kind: chart_spec.kind,
                chart_title: chart_spec.title,
                created_at,
                saved,
                period_kind,
                blocked,
            });
            if charts.len() >= MAX_PROJECT_CHARTS {
                break;
            }
        }
        Ok(charts)
    }


    /// 카드 정리: 카드 순서와 칸 크기(가로 칸 수·세로 줄 수, 2026-12-19)를 한 번에 저장한다. 목록은 그 대시보드의 카드를
    /// 빠짐없이 한 번씩 담아야 하고(순서가 곧 position), 크기가 없는 카드는 카드 종류로 정한 크기로 보인다. 범위 밖 크기는 거절한다.
    /// 예전 크기 단계(size)는 지운다: 이제 칸 크기가 그 카드의 크기다.
    pub fn arrange_dashboard_tiles(&self, dashboard_id: String, tiles: Vec<DashboardTileArrangeInput>) -> Result<WorkspaceState, String> {
        {
            let mut connection = self.lock()?;
            let workspace_id = Self::selected_workspace(&connection)?;
            let transaction = connection.transaction().map_err(|_| "Unable to update the dashboard.".to_string())?;
            let exists: bool = transaction
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM project_dashboards WHERE id = ?1 AND workspace_id = ?2)",
                    params![dashboard_id, workspace_id],
                    |row| row.get(0),
                )
                .map_err(|_| "Unable to load the dashboard.".to_string())?;
            if !exists {
                return Err(missing_dashboard());
            }
            let mut saved: Vec<String> = transaction
                .prepare("SELECT id FROM dashboard_tiles WHERE dashboard_id = ?1")
                .and_then(|mut statement| statement.query_map([&dashboard_id], |row| row.get(0))?.collect())
                .map_err(|_| "Unable to load dashboard cards.".to_string())?;
            // 읽지 못한 카드는 화면에 없어 순서를 줄 수 없다. 지우지 않고 맨 뒤에 둔다.
            let (_, unreadable) = Self::dashboard_tiles_for(&transaction, &dashboard_id)?;
            saved.retain(|id| !unreadable.iter().any(|card| &card.id == id));
            let mut given: Vec<String> = tiles.iter().map(|item| item.tile_id.clone()).collect();
            saved.sort();
            given.sort();
            if saved != given {
                return Err("The dashboard changed. Reopen it and arrange the cards again.".to_string());
            }
            let in_range = |value: Option<u8>, most: u8| value.is_none_or(|cells| (1..=most).contains(&cells));
            if !tiles.iter().all(|item| in_range(item.width, DASHBOARD_GRID_COLUMNS) && in_range(item.height, DASHBOARD_TILE_MAX_ROWS)) {
                return Err(format!(
                    "A dashboard card takes 1 to {DASHBOARD_GRID_COLUMNS} columns and 1 to {DASHBOARD_TILE_MAX_ROWS} rows."
                ));
            }
            for (position, item) in tiles.iter().enumerate() {
                transaction
                    .execute(
                        "UPDATE dashboard_tiles SET position = ?1, grid_width = ?2, grid_height = ?3, size = NULL WHERE id = ?4 AND dashboard_id = ?5",
                        params![position as i64, item.width, item.height, item.tile_id, dashboard_id],
                    )
                    .map_err(|_| "Unable to update the dashboard.".to_string())?;
            }
            for (index, card) in unreadable.iter().enumerate() {
                transaction
                    .execute("UPDATE dashboard_tiles SET position = ?1 WHERE id = ?2", params![(tiles.len() + index) as i64, card.id])
                    .map_err(|_| "Unable to update the dashboard.".to_string())?;
            }
            Self::touch_dashboard(&transaction, &dashboard_id)?;
            transaction.commit().map_err(|_| "Unable to update the dashboard.".to_string())?;
        }
        self.snapshot()
    }

    /// 카드 이름을 바꾼다. 빈 이름이면 차트 제목으로 돌아간다.
    pub fn rename_dashboard_tile(&self, tile_id: String, title: String) -> Result<WorkspaceState, String> {
        let title = title.trim();
        if title.chars().count() > MAX_TILE_TITLE_CHARS {
            return Err(format!("Card names must contain at most {MAX_TILE_TITLE_CHARS} characters."));
        }
        {
            let connection = self.lock()?;
            let workspace_id = Self::selected_workspace(&connection)?;
            let changed = connection
                .execute(
                    "UPDATE dashboard_tiles SET title = ?1 WHERE id = ?2 AND workspace_id = ?3",
                    params![(!title.is_empty()).then_some(title), tile_id, workspace_id],
                )
                .map_err(|_| "Unable to rename the dashboard card.".to_string())?;
            if changed == 0 {
                return Err("The dashboard card is not available in this project.".to_string());
            }
        }
        self.snapshot()
    }

    pub fn remove_dashboard_tile(&self, tile_id: String) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::selected_workspace(&connection)?;
            let changed = connection
                .execute(
                    "DELETE FROM dashboard_tiles WHERE id = ?1 AND workspace_id = ?2",
                    params![tile_id, workspace_id],
                )
                .map_err(|_| "Unable to remove the dashboard card.".to_string())?;
            if changed == 0 {
                return Err("The dashboard card is not available in this project.".to_string());
            }
        }
        self.snapshot()
    }

    /// 카드마다 저장된 계획으로 sidecar 결과 페이지 요청 하나를 만든다.
    /// 소스가 지워진 카드는 요청하지 않고 보고한다.
    pub fn dashboard_refresh_requests(&self, dashboard_id: String) -> Result<Vec<DashboardTileRefreshRequest>, String> {
        let connection = self.lock()?;
        let workspace_id = Self::selected_workspace(&connection)?;
        let exists: bool = connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM project_dashboards WHERE id = ?1 AND workspace_id = ?2)",
                params![dashboard_id, workspace_id],
                |row| row.get(0),
            )
            .map_err(|_| "Unable to load the dashboard.".to_string())?;
        if !exists {
            return Err(missing_dashboard());
        }
        let tiles = {
            let mut statement = connection
                .prepare("SELECT id, plan_json, chart_spec_json FROM dashboard_tiles WHERE dashboard_id = ?1 ORDER BY position, id")
                .map_err(|_| "Unable to load dashboard cards.".to_string())?;
            let rows = statement
                .query_map([&dashboard_id], |row| {
                    Ok((row.get::<_, String>(0)?, saved_text(row, 1), saved_text(row, 2)))
                })
                .map_err(|_| "Unable to load dashboard cards.".to_string())?
                .collect::<Result<Vec<_>, _>>()
                .map_err(|_| "Unable to load dashboard cards.".to_string())?;
            rows
        };
        // 읽지 못하는 카드는 다시 계산하지 않는다: 계산 결과를 쓰면 손상된 채 남겨 둔 저장 내용을 덮어쓴다.
        let (readable, _) = Self::dashboard_tiles_for(&connection, &dashboard_id)?;
        let sources = Self::data_sources_for(&connection, &workspace_id)?;
        let mut requests = Vec::with_capacity(tiles.len());
        for (tile_id, plan_json, chart_spec_json) in tiles.into_iter().filter(|(id, ..)| readable.iter().any(|tile| tile.id == *id)) {
            let target = DashboardTileRefreshTarget { tile_id, plan_json: plan_json.clone() };
            let request = (|| {
                let plan: AnalysisPlanRecord =
                    serde_json::from_str(&plan_json).map_err(|_| DashboardTileRefreshError::RefreshFailed)?;
                let saved_chart: ChartSpecRecord =
                    serde_json::from_str(&chart_spec_json).map_err(|_| DashboardTileRefreshError::RefreshFailed)?;
                let runtime_sources = sources
                    .iter()
                    .filter(|source| plan.source_ids.iter().any(|id| id == &source.id))
                    .map(|source| Self::analysis_runtime_source(&connection, source))
                    .collect::<Result<Vec<_>, _>>()
                    .map_err(|_| DashboardTileRefreshError::SourceUnavailable)?
                    .into_iter()
                    .flatten()
                    .collect::<Vec<_>>();
                if runtime_sources.len() != plan.source_ids.len() {
                    return Err(DashboardTileRefreshError::SourceUnavailable);
                }
                Ok(serde_json::json!({
                    "plan": plan,
                    "applicationDatabase": self.database_path,
                    "workspaceId": workspace_id,
                    "page": 0,
                    "includeRowCount": false,
                    // 상대 기간은 새로고침 시각으로 다시 계산한다(지표·조건은 저장된 질의 그대로, sidecar `sql_periods`).
                    "refreshRelativePeriods": true,
                    // 카드를 다시 그릴 행은 표 한 페이지가 아니라 sidecar가 카드 상한까지, 답의 차트와 같은 순서로 정한다.
                    "chart": card_chart_roles(&saved_chart),
                    "sources": runtime_sources,
                }))
            })();
            requests.push((target, request));
        }
        Ok(requests)
    }

    /// 다시 계산한 카드를 저장하고 그때 카드들의 모습을 기록(snapshot)으로 남긴다. 지금 선택한 프로젝트가 아니라 대시보드가 속한 프로젝트에 쓴다(한 transaction, 대시보드당 최근 `MAX_DASHBOARD_SNAPSHOTS`개).
    /// 실패한 카드는 마지막 차트를 유지하고 실패 분류만 기록한다. 요청을 만든 뒤 계획이 바뀐 카드(정정)는 결과도 실패도 쓰지 않는다.
    pub fn apply_dashboard_refresh(
        &self,
        dashboard_id: String,
        outcomes: Vec<DashboardTileRefreshOutcome>,
        trigger: DashboardSnapshotTrigger,
    ) -> Result<WorkspaceState, String> {
        {
            let mut connection = self.lock()?;
            let transaction = connection
                .transaction()
                .map_err(|_| "Unable to save the rebuilt dashboard.".to_string())?;
            // 계산을 시작한 대시보드의 프로젝트에 쓴다. 계산하는 사이 사용자가 다른 프로젝트로 옮겨도 그 프로젝트가 아니라
            // 이 대시보드의 프로젝트에 결과와 기록이 남는다(선택한 프로젝트는 바꾸지 않는다).
            let workspace_id: Option<String> = transaction
                .query_row("SELECT workspace_id FROM project_dashboards WHERE id = ?1", [&dashboard_id], |row| row.get(0))
                .optional()
                .map_err(|_| "Unable to load the dashboard.".to_string())?;
            // 계산하는 사이 대시보드가 지워졌다: 쓸 곳이 없으니 결과를 버리고 지금 상태를 돌려준다.
            let Some(workspace_id) = workspace_id else {
                drop(transaction);
                drop(connection);
                return self.snapshot();
            };
            for (target, outcome) in outcomes {
                let tile_id = target.tile_id;
                // 계획이 요청 때와 같은 카드만 읽는다: 다르면 그 사이 정정이 카드를 새 답으로 바꿨고, 이 결과는 예전 계획의 것이다.
                let saved: Option<(String, Option<String>)> = transaction
                    .query_row(
                        "SELECT chart_spec_json, scope_json FROM dashboard_tiles WHERE id = ?1 AND dashboard_id = ?2 AND workspace_id = ?3 AND plan_json = ?4",
                        params![tile_id, dashboard_id, workspace_id, target.plan_json],
                        |row| Ok((row.get(0)?, row.get(1)?)),
                    )
                    .optional()
                    .map_err(|_| "Unable to save the rebuilt dashboard.".to_string())?;
                let Some((saved, saved_scope)) = saved else { continue };
                // 상대 기간이 없는 카드는 다시 계산할 기간이 없다: 저장할 때의 기간을 그대로 둔다.
                let previous_periods = saved_scope
                    .and_then(|text| serde_json::from_str::<DashboardTileScope>(&text).ok())
                    .map(|scope| scope.periods)
                    .unwrap_or_default();
                // 읽지 못하는 카드 하나가 다른 카드의 갱신을 막지 않는다.
                let Ok(previous) = serde_json::from_str::<ChartSpecRecord>(&saved) else { continue };
                match outcome.and_then(|(result, periods, display)| Ok((rebuilt_chart_spec(&previous, &result, display)?, result, periods))) {
                    Ok((chart_spec, result, periods)) => {
                        let chart_spec_json = serde_json::to_string(&chart_spec)
                            .map_err(|_| "Unable to save the rebuilt dashboard.".to_string())?;
                        let periods = periods.unwrap_or(previous_periods);
                        let scope_json = serde_json::to_string(&tile_scope(&result, &chart_spec, periods))
                            .map_err(|_| "Unable to save the rebuilt dashboard.".to_string())?;
                        transaction
                            .execute(
                                &format!("UPDATE dashboard_tiles SET chart_spec_json = ?1, scope_json = ?2, snapshot_at = {ISO_NOW}, refresh_error = NULL, refresh_failure = NULL WHERE id = ?3"),
                                params![chart_spec_json, scope_json, tile_id],
                            )
                            .map_err(|_| "Unable to save the rebuilt dashboard.".to_string())?;
                    }
                    Err(error) => {
                        // 새 분류는 CHECK가 없는 `refresh_failure`에 쓴다(예전 `refresh_error`는 비운다, 읽을 때 새 칸이 먼저다).
                        transaction
                            .execute(
                                "UPDATE dashboard_tiles SET refresh_failure = ?1, refresh_error = NULL WHERE id = ?2",
                                params![error.database_value(), tile_id],
                            )
                            .map_err(|_| "Unable to save the rebuilt dashboard.".to_string())?;
                    }
                }
            }
            Self::record_snapshot(&transaction, &workspace_id, &dashboard_id, trigger)?;
            transaction
                .execute(
                    &format!("UPDATE project_dashboards SET updated_at = {ISO_NOW} WHERE id = ?1 AND workspace_id = ?2"),
                    params![dashboard_id, workspace_id],
                )
                .map_err(|_| "Unable to save the rebuilt dashboard.".to_string())?;
            transaction
                .commit()
                .map_err(|_| "Unable to save the rebuilt dashboard.".to_string())?;
        }
        self.snapshot()
    }

    /// 지금 카드들의 모습을 기록 하나로 남기고 오래된 기록을 상한까지 지운다. 계획과 빌더 정의는 싣지 않는다(기록은 보기 전용).
    fn record_snapshot(connection: &Connection, workspace_id: &str, dashboard_id: &str, trigger: DashboardSnapshotTrigger) -> Result<(), String> {
        let unsaved = |_| "Unable to save the dashboard history.".to_string();
        let (mut cards, _) = Self::dashboard_tiles_for(connection, dashboard_id)?;
        for card in &mut cards {
            card.plan = None;
            card.definition = None;
        }
        let failed = cards.iter().filter(|card| card.refresh_error.is_some()).count();
        let cards_json = serde_json::to_string(&cards).map_err(|_| "Unable to save the dashboard history.".to_string())?;
        connection
            .execute(
                &format!(
                    "INSERT INTO dashboard_snapshots (id, dashboard_id, workspace_id, taken_at, reason, card_count, failed_count, cards_json)
                     VALUES (?1, ?2, ?3, {ISO_NOW}, ?4, ?5, ?6, ?7)"
                ),
                params![Uuid::new_v4().to_string(), dashboard_id, workspace_id, trigger.database_value(), cards.len() as i64, failed as i64, cards_json],
            )
            .map_err(unsaved)?;
        connection
            .execute(
                "DELETE FROM dashboard_snapshots WHERE dashboard_id = ?1 AND id NOT IN
                    (SELECT id FROM dashboard_snapshots WHERE dashboard_id = ?1 ORDER BY taken_at DESC, rowid DESC LIMIT ?2)",
                params![dashboard_id, MAX_DASHBOARD_SNAPSHOTS],
            )
            .map_err(unsaved)?;
        Ok(())
    }

    /// 대시보드의 새로 고침 기록 목록(최근 것부터).
    pub fn project_dashboard_snapshots(&self, dashboard_id: String) -> Result<Vec<DashboardSnapshotSummary>, String> {
        let connection = self.lock()?;
        let workspace_id = Self::selected_workspace(&connection)?;
        let unreadable = |_| "Unable to load the dashboard history.".to_string();
        let mut statement = connection
            .prepare(
                "SELECT id, taken_at, reason, card_count, failed_count FROM dashboard_snapshots
                 WHERE dashboard_id = ?1 AND workspace_id = ?2 ORDER BY taken_at DESC, rowid DESC",
            )
            .map_err(unreadable)?;
        let rows = statement
            .query_map(params![dashboard_id, workspace_id], |row| {
                Ok(DashboardSnapshotSummary {
                    id: row.get(0)?,
                    dashboard_id: dashboard_id.clone(),
                    taken_at: row.get(1)?,
                    trigger: DashboardSnapshotTrigger::from_database_value(&row.get::<_, String>(2)?),
                    card_count: row.get(3)?,
                    failed_count: row.get(4)?,
                })
            })
            .map_err(unreadable)?;
        rows.collect::<Result<Vec<_>, _>>().map_err(unreadable)
    }

    /// 지난 새로 고침 하나(그때 카드들 그대로).
    pub fn project_dashboard_snapshot(&self, snapshot_id: String) -> Result<DashboardSnapshot, String> {
        let connection = self.lock()?;
        let workspace_id = Self::selected_workspace(&connection)?;
        let unreadable = |_| "Unable to load the dashboard history.".to_string();
        let row: Option<(String, String, String, u32, u32, String)> = connection
            .query_row(
                "SELECT dashboard_id, taken_at, reason, card_count, failed_count, cards_json FROM dashboard_snapshots WHERE id = ?1 AND workspace_id = ?2",
                params![snapshot_id, workspace_id],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?, row.get(5)?)),
            )
            .optional()
            .map_err(unreadable)?;
        let (dashboard_id, taken_at, reason, card_count, failed_count, cards_json) =
            row.ok_or_else(|| "The dashboard record is not available in this project.".to_string())?;
        let cards: Vec<DashboardTile> = serde_json::from_str(&cards_json).map_err(|_| "Unable to load the dashboard history.".to_string())?;
        // 예전 크기 단계로 남은 기록의 카드도 같은 몫의 칸으로 보인다.
        let cards = cards.into_iter().map(DashboardTile::with_legacy_size).collect();
        Ok(DashboardSnapshot {
            summary: DashboardSnapshotSummary {
                id: snapshot_id,
                dashboard_id,
                taken_at,
                trigger: DashboardSnapshotTrigger::from_database_value(&reason),
                card_count,
                failed_count,
            },
            cards,
        })
    }

    /// 예전 빌드가 쓴 세션별 대시보드 파일을 한 번 지운다.
    /// AIDA가 관리하는 `*.dashboard.json`과 임시 파일만
    /// 지우며, 그 폴더의 다른 것은 그대로 둔다.
    pub(super) fn remove_legacy_session_dashboards(&self) -> Result<(), String> {
        {
            let connection = self.lock()?;
            if Self::setting(&connection, LEGACY_DASHBOARD_CLEANUP_SETTING)?.is_some() {
                return Ok(());
            }
        }
        let projects = self.legacy_dashboard_root();
        match fs::read_dir(&projects) {
            Ok(entries) => {
                for entry in entries.filter_map(Result::ok) {
                    let Ok(file_type) = entry.file_type() else { continue };
                    if !file_type.is_dir() || file_type.is_symlink() {
                        continue;
                    }
                    let Some(name) = entry.file_name().to_str().map(str::to_string) else { continue };
                    if validated_component(&name).is_ok() {
                        self.cleanup_dashboard_workspace(&name)?;
                    }
                }
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(_) => return Err("Unable to clean up old dashboard files.".to_string()),
        }
        let connection = self.lock()?;
        Self::set_setting(&connection, LEGACY_DASHBOARD_CLEANUP_SETTING, "1")
    }

    pub(super) fn cleanup_dashboard_tab(&self, workspace_id: &str, tab_id: &str) -> Result<(), String> {
        let directory = self
            .legacy_dashboard_root()
            .join(validated_component(workspace_id)?)
            .join("sessions")
            .join(validated_component(tab_id)?)
            .join("dashboards");
        cleanup_managed_dashboard_directory(&directory)
    }

    pub(super) fn cleanup_dashboard_workspace(&self, workspace_id: &str) -> Result<(), String> {
        let workspace_directory = self.legacy_dashboard_root().join(validated_component(workspace_id)?);
        let sessions_directory = workspace_directory.join("sessions");
        let entries = match fs::read_dir(&sessions_directory) {
            Ok(entries) => entries,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(_) => return Err("Unable to clean up dashboard artifacts.".to_string()),
        };
        for entry in entries.filter_map(Result::ok) {
            let Ok(file_type) = entry.file_type() else { continue };
            if !file_type.is_dir() || file_type.is_symlink() {
                continue;
            }
            cleanup_managed_dashboard_directory(&entry.path().join("dashboards"))?;
            remove_empty_directory_if_present(&entry.path());
        }
        remove_empty_directory_if_present(&sessions_directory);
        remove_empty_directory_if_present(&workspace_directory);
        Ok(())
    }

    /// 애플리케이션 데이터 디렉터리 아래의 프로젝트별 폴더(각 채팅 세션
    /// 차트 이미지 폴더의 상위이기도 하다).
    pub(super) fn legacy_dashboard_root(&self) -> PathBuf {
        self.artifact_root.join("projects")
    }

    /// 말로 대시보드 요청하기: 이 채팅에 방금 저장한 답이 대시보드를 요청했으면(`routing.dashboard`, 또는 있는 답만 넣어 달라는
    /// `planning.dashboardRequest`의 `runId`나 저장한 답들 `runIds`) 넣을 결과들을 정해 만들기 제안(`planning.dashboardOffer`)을 그 답에 남긴다.
    /// 2026-12-18부터 여기서 대시보드를 만들지 않는다: 화면이 제안의 결과를 미리 고른 만들기 창을 열고 사용자가 이름과 결과를 확인한다.
    /// 요청이 없으면 아무것도 하지 않고 false. 넣을 결과가 없으면 그 이유(`dashboardAddError`)를 남긴다.
    pub fn apply_dashboard_request(&self, tab_id: &str) -> Result<bool, String> {
        let (saved_run_id, workspace_id, mut result) = {
            let connection = self.lock()?;
            let row: Option<(String, String, String)> = connection
                .query_row(
                    "SELECT id, workspace_id, result_json FROM analysis_runs WHERE tab_id = ?1 ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    params![tab_id],
                    |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
                )
                .optional()
                .map_err(|_| "Unable to load the saved analysis result.".to_string())?;
            let Some((run_id, workspace_id, result_json)) = row else { return Ok(false) };
            let result: AnalysisResultRecord =
                serde_json::from_str(&result_json).map_err(|_| "Unable to load the saved analysis result.".to_string())?;
            (run_id, workspace_id, result)
        };
        let planning_request = result.planning.as_ref().and_then(|planning| planning.get("dashboardRequest")).cloned();
        let routing = result.routing.as_ref().filter(|routing| routing.dashboard == Some(true));
        let asked_about_earlier = routing.is_none();
        let (mut target, name) = match (routing, &planning_request) {
            (Some(routing), _) => (Some(saved_run_id.clone()), routing.dashboard_name.clone()),
            (None, Some(request)) => (
                request.get("runId").and_then(Value::as_str).map(str::to_string),
                request.get("dashboardName").and_then(Value::as_str).map(str::to_string),
            ),
            (None, None) => return Ok(false),
        };
        // 저장한 답들을 넣어 달라는 말: 그 답들(다른 채팅의 것 포함)을 말한 순서대로.
        let mut picked: Vec<String> = planning_request
            .as_ref()
            .and_then(|request| request.get("runIds"))
            .and_then(Value::as_array)
            .map(|ids| ids.iter().filter_map(Value::as_str).map(str::to_string).collect())
            .unwrap_or_default();
        if let Some(run_id) = target.take_if(|_| asked_about_earlier) {
            match self.pointed_by(tab_id, &run_id)? {
                Pointed::Answer(answer_id) => target = Some(answer_id),
                Pointed::Saved(run_ids) => {
                    // 이 요청도 저장한 답들의 요청으로 남긴다: 다음 "한 번 더"가 같은 기록을 읽는다.
                    if let Some(request) = result.planning.as_mut().and_then(|planning| planning.get_mut("dashboardRequest")).and_then(Value::as_object_mut) {
                        request.remove("runId");
                        request.insert("runIds".to_string(), serde_json::json!(run_ids));
                    }
                    picked = run_ids;
                }
            }
        }
        let outcome = match target {
            // 앞 답이 한 메시지의 여러 질문 중 하나면(`planning.requestGroup`) 그 메시지의 결과 중 넣을 수 있는 것을 모두 질문 순서대로.
            Some(target) => match self.group_run_ids(tab_id, &target)? {
                Some(run_ids) => self.dashboard_offer(&workspace_id, &run_ids, name.as_deref(), false),
                None => self.dashboard_offer(&workspace_id, &[target], name.as_deref(), true),
            },
            None if !picked.is_empty() => self.dashboard_offer(&workspace_id, &picked, name.as_deref(), true),
            None => Err("There is no earlier answer in this chat to add.".to_string()),
        };
        if let Some(planning) = result.planning.get_or_insert_with(|| Value::Object(Map::new())).as_object_mut() {
            match outcome {
                Ok(offer) => planning.insert("dashboardOffer".to_string(), offer),
                Err(error) => planning.insert("dashboardAddError".to_string(), Value::String(error)),
            };
        }
        let connection = self.lock()?;
        let result_json = serde_json::to_string(&result).map_err(|_| "Unable to save the analysis result.".to_string())?;
        connection
            .execute("UPDATE analysis_runs SET result_json = ?1 WHERE id = ?2", params![result_json, saved_run_id])
            .map_err(|_| "Unable to save the analysis result.".to_string())?;
        Ok(true)
    }

    /// 앞 답을 넣어 달라는 말("이거", "방금 것")이 가리키는 것. `run_id`가 대시보드 요청의 답이면 그때 고른 것
    /// (`planning.dashboardOffer`, 예전 답은 `dashboardAdded`의 저장한 답들 또는 답 하나), 아니면 `answer_to_add`.
    fn pointed_by(&self, tab_id: &str, run_id: &str) -> Result<Pointed, String> {
        let result_json: Option<String> = self
            .lock()?
            .query_row("SELECT result_json FROM analysis_runs WHERE id = ?1 AND tab_id = ?2", params![run_id, tab_id], |row| row.get(0))
            .optional()
            .map_err(|_| "Unable to load the saved analysis result.".to_string())?;
        let planning = result_json.and_then(|json| serde_json::from_str::<AnalysisResultRecord>(&json).ok()).and_then(|result| result.planning);
        if let Some(planning) = planning {
            let request = &planning["dashboardRequest"];
            let chosen = if planning["dashboardOffer"].is_object() { &planning["dashboardOffer"] } else { &planning["dashboardAdded"] };
            if request.is_object() && chosen.is_object() {
                if request["runIds"].is_array() {
                    let run_ids = chosen["runIds"].as_array().into_iter().flatten().filter_map(Value::as_str).map(str::to_string).collect();
                    return Ok(Pointed::Saved(run_ids));
                }
                let first = chosen["runIds"].as_array().and_then(|ids| ids.first()).and_then(Value::as_str).or_else(|| chosen["runId"].as_str());
                if let Some(answer_id) = first {
                    return Ok(Pointed::Answer(answer_id.to_string()));
                }
            }
        }
        Ok(Pointed::Answer(self.answer_to_add(tab_id, run_id)?))
    }

    /// 담은 기록이 없는 차례를 가리킬 때의 답. `run_id`에 넣을 결과가 있거나 여러 질문 묶음이면 그대로다. 결과 없는 차례
    /// (되묻기, 안내, 넣지 못한 알림)면 이 채팅에서 넣을 수 있는 가장 최근 답, 그런 답도 없으면 `run_id`(넣지 못한 이유가 남는다).
    fn answer_to_add(&self, tab_id: &str, run_id: &str) -> Result<String, String> {
        if self.group_run_ids(tab_id, run_id)?.is_some() {
            return Ok(run_id.to_string());
        }
        let connection = self.lock()?;
        let unreadable = |_| "Unable to load the saved analysis result.".to_string();
        let mut statement = connection
            .prepare("SELECT id, result_json FROM analysis_runs WHERE tab_id = ?1 ORDER BY id = ?2 DESC, created_at DESC, rowid DESC")
            .map_err(unreadable)?;
        let rows = statement
            .query_map(params![tab_id, run_id], |row| Ok(<(String, String)>::try_from(row).ok()))
            .map_err(unreadable)?;
        for row in rows {
            let Some((id, result_json)) = row.map_err(unreadable)? else { continue };
            let Ok(result) = serde_json::from_str::<AnalysisResultRecord>(&result_json) else { continue };
            // 가리킨 답은 결과가 있으면 그대로 넣는다. 대신 고를 때는 "차트 가져오기"와 같은 조건을 쓴다.
            if !result.rows.is_empty() && (id == run_id || !failed_correction(&result)) {
                return Ok(id);
            }
        }
        Ok(run_id.to_string())
    }

    /// 만들기 제안(`planning.dashboardOffer`): 넣을 결과 id들(순서대로), 말한 이름(있으면), 결과마다 계산한 질문.
    /// `all_required`면 결과가 하나라도 넣을 수 없을 때 그 이유로 끝나고, 아니면(한 메시지의 여러 질문) 넣을 수 있는 것만 남긴다.
    /// 넣을 수 있는 결과가 없으면 첫 이유. 대시보드는 만들지 않는다.
    pub fn dashboard_offer(&self, workspace_id: &str, run_ids: &[String], name: Option<&str>, all_required: bool) -> Result<Value, String> {
        let connection = self.lock()?;
        let mut chosen = Vec::new();
        let mut questions = Vec::new();
        let mut first_error = None;
        for run_id in run_ids {
            if let Err(error) = Self::run_rows_in(&connection, workspace_id, run_id) {
                if all_required {
                    return Err(error);
                }
                first_error.get_or_insert(error);
                continue;
            }
            let (asked, result_json): (String, String) = connection
                .query_row("SELECT request_text, result_json FROM analysis_runs WHERE id = ?1", params![run_id], |row| Ok((row.get(0)?, row.get(1)?)))
                .map_err(|_| "Unable to load the analysis result.".to_string())?;
            let result: AnalysisResultRecord = serde_json::from_str(&result_json).map_err(|_| "Unable to load the analysis result.".to_string())?;
            questions.push(followed_question(&result, &asked).unwrap_or(asked));
            chosen.push(run_id.clone());
        }
        if chosen.is_empty() {
            return Err(first_error.unwrap_or_else(|| "This answer has no result to add to a dashboard.".to_string()));
        }
        let mut offer = serde_json::json!({"runIds": chosen, "questions": questions});
        if let Some(name) = name.map(str::trim).filter(|name| !name.is_empty()) {
            offer["dashboardName"] = Value::String(name.chars().take(MAX_DASHBOARD_NAME_CHARS).collect());
        }
        Ok(offer)
    }

    /// 만들기 제안(`planning.dashboardOffer`) 또는 넣을 결과가 없는 이유(`dashboardAddError`)를 그 답에 남긴다.
    pub fn record_dashboard_offer(&self, run_id: &str, outcome: &Result<Value, String>) -> Result<(), String> {
        let connection = self.lock()?;
        let result_json: String = connection
            .query_row("SELECT result_json FROM analysis_runs WHERE id = ?1", params![run_id], |row| row.get(0))
            .map_err(|_| "Unable to load the saved analysis result.".to_string())?;
        let mut result: AnalysisResultRecord =
            serde_json::from_str(&result_json).map_err(|_| "Unable to load the saved analysis result.".to_string())?;
        if let Some(planning) = result.planning.get_or_insert_with(|| Value::Object(Map::new())).as_object_mut() {
            match outcome {
                Ok(offer) => planning.insert("dashboardOffer".to_string(), offer.clone()),
                Err(error) => planning.insert("dashboardAddError".to_string(), Value::String(error.clone())),
            };
        }
        let result_json = serde_json::to_string(&result).map_err(|_| "Unable to save the analysis result.".to_string())?;
        connection
            .execute("UPDATE analysis_runs SET result_json = ?1 WHERE id = ?2", params![result_json, run_id])
            .map_err(|_| "Unable to save the analysis result.".to_string())?;
        Ok(())
    }

    /// `run_id`가 한 메시지의 여러 질문 중 하나면 같은 채팅의 그 묶음 결과 id들(질문 순서), 아니면 None.
    fn group_run_ids(&self, tab_id: &str, run_id: &str) -> Result<Option<Vec<String>>, String> {
        let connection = self.lock()?;
        let unreadable = |_| "Unable to load the saved analysis result.".to_string();
        let result_json: Option<String> = connection
            .query_row("SELECT result_json FROM analysis_runs WHERE id = ?1 AND tab_id = ?2", params![run_id, tab_id], |row| row.get(0))
            .optional()
            .map_err(unreadable)?;
        let Some(group_id) = result_json.as_deref().and_then(request_group_of).map(|(group_id, _)| group_id) else { return Ok(None) };
        let mut statement = connection
            .prepare("SELECT id, result_json FROM analysis_runs WHERE tab_id = ?1 AND instr(result_json, ?2) > 0")
            .map_err(unreadable)?;
        let rows = statement
            .query_map(params![tab_id, group_id], |row| Ok(<(String, String)>::try_from(row).ok()))
            .map_err(unreadable)?;
        let mut members = Vec::new();
        for row in rows {
            let Some((id, json)) = row.map_err(unreadable)? else { continue };
            if let Some((member_group, index)) = request_group_of(&json) {
                if member_group == group_id {
                    members.push((index, id));
                }
            }
        }
        members.sort();
        Ok(Some(members.into_iter().map(|(_, id)| id).collect()))
    }

    pub(super) fn selected_workspace(connection: &Connection) -> Result<String, String> {
        Self::setting(connection, "selected_workspace_id")?.ok_or_else(|| "No project is selected.".to_string())
    }

    fn insert_dashboard(connection: &Connection, workspace_id: &str, name: &str) -> Result<String, String> {
        let id = Uuid::new_v4().to_string();
        connection
            .execute(
                &format!("INSERT INTO project_dashboards (id, workspace_id, name, refresh_mode, created_at, updated_at) VALUES (?1, ?2, ?3, 'STATIC', {ISO_NOW}, {ISO_NOW})"),
                params![id, workspace_id, name],
            )
            .map_err(|_| "Unable to create the dashboard.".to_string())?;
        Ok(id)
    }
}

/// 카드에 담기는 실행의 내용(`AppDatabase::tile_content`).
struct TileContent {
    request_text: String,
    plan_json: String,
    chart_spec_json: String,
    snapshot_at: String,
    scope_json: String,
    question: Option<String>,
}

/// 지표 빌더 카드에 담기는 내용(`AppDatabase::metric_content`).
struct MetricContent {
    request_text: String,
    plan_json: String,
    chart_spec_json: String,
    scope_json: String,
    definition_json: String,
}

/// 앞 답을 넣어 달라는 말이 가리키는 것(`AppDatabase::pointed_by`).
enum Pointed {
    /// 이 채팅의 답 하나(여러 질문 묶음이면 묶음 전체).
    Answer(String),
    /// 앞 알림이 저장한 답들로 만든 판의 그 답들(다른 채팅의 것 포함), 담은 순서대로.
    Saved(Vec<String>),
}

/// 결과 검사에서 계산 문제가 남은 답(화면도 정상 답처럼 보이지 않는다).
fn failed_correction(result: &AnalysisResultRecord) -> bool {
    result.planning.as_ref().and_then(|planning| planning.pointer("/correction/status")).and_then(Value::as_str) == Some("CORRECTION_FAILED")
}

fn missing_dashboard() -> String {
    "The dashboard is not available in this project.".to_string()
}

fn validated_dashboard_name(name: &str) -> Result<String, String> {
    let name = name.trim();
    if name.is_empty() || name.chars().count() > MAX_DASHBOARD_NAME_CHARS {
        return Err(format!("Dashboard names must contain 1 to {MAX_DASHBOARD_NAME_CHARS} characters."));
    }
    Ok(name.to_string())
}

/// 이어 읽은 질문이면 AIDA가 계산한 완결 질문(`planning.followUp.question`). 사용자가 쓴 질문과 같거나 없으면 None.
fn followed_question(result: &AnalysisResultRecord, request_text: &str) -> Option<String> {
    result
        .planning
        .as_ref()
        .and_then(|planning| planning.pointer("/followUp/question"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|question| !question.is_empty() && *question != request_text.trim())
        .map(|question| question.chars().take(MAX_TILE_TITLE_CHARS).collect())
}

/// sidecar가 표를 설명할 수 없을 때 붙이는 제목(chart_builder `_table_title`, tests/fixtures/contracts/table-card-title.json).
const GENERIC_TABLE_TITLES: [&str; 2] = ["분석 결과", "Analysis result"];

/// 새 카드에 보이는 차트: 결과에 행이 있는 차트가 있으면 그것,
/// 아니면 결과의 제한된 표.
fn tile_chart_spec(result: &AnalysisResultRecord, request_text: &str) -> ChartSpecRecord {
    if let Some(chart_spec) = result
        .chart_spec
        .as_ref()
        .filter(|spec| spec.kind != "table" && !spec.rows.is_empty())
    {
        // 카드는 결과가 가진 행을 모두 지닌다(행 수 상한은 실행 경계의 몫이고, 표 카드는 화면에서 페이지로 나눠 보인다).
        return chart_spec.clone();
    }
    // 표는 결과의 컬럼 이름과 단위를 유지한다(그릴 수 없었던 차트도 그것을 가진다).
    let shown = result.chart_spec.as_ref();
    ChartSpecRecord {
        kind: "table".to_string(),
        // sidecar가 결과 컬럼으로 만든 제목을 쓰고, 일반 문구뿐이면 질문 문장을 쓴다.
        title: shown
            .map(|spec| spec.title.trim())
            .filter(|title| !title.is_empty() && !GENERIC_TABLE_TITLES.contains(title))
            .unwrap_or(request_text)
            .chars()
            .take(MAX_TILE_TITLE_CHARS)
            .collect(),
        columns: result.columns.clone(),
        rows: result.rows.clone(),
        x_field: None,
        y_fields: Vec::new(),
        reason: String::new(),
        field_labels: shown.and_then(|spec| spec.field_labels.clone()),
        units: shown.and_then(|spec| spec.units.clone()),
        field_meanings: shown.and_then(|spec| spec.field_meanings.clone()),
        // 요청한 차트를 그릴 수 없어 표가 된 결과(예: 끝이 없는 값의 게이지)는 그 사유를 지닌다: 화면은 그런 숫자 하나를 숫자 카드로 보인다.
        unavailable_reason: shown.and_then(|spec| spec.unavailable_reason.clone()),
        ..ChartSpecRecord::default()
    }
}

/// `chart_spec`이 보여 주는 `result`의 부분. 결과 자체가 제한됐거나 카드가
/// 결과보다 적은 행을 유지하면 카드는 제한된 것이다.
/// 실행이 적용한 기간(`planning.sqlChecks.definitions.periods`). 형식이 맞지 않는 항목은 건너뛴다.
fn run_periods(result: &AnalysisResultRecord) -> Vec<AppliedPeriodRecord> {
    result
        .planning
        .as_ref()
        .and_then(|planning| planning.pointer("/sqlChecks/definitions/periods"))
        .and_then(serde_json::Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(|item| serde_json::from_value::<AppliedPeriodRecord>(item.clone()).ok())
                .filter(AppliedPeriodRecord::is_well_formed)
                .collect()
        })
        .unwrap_or_default()
}

/// 카드 편집기 미리 보기의 결과를 카드가 지닐 전체 결과로: 결과 문서의 `rows`는 표 첫 페이지뿐이고, 차트(`chartSpec`, 표 차트 포함)는
/// 실행이 읽은 전체 결과로 그려져 있다. 차트에 행이 있으면 그 행이 카드의 행이고, 그 차트가 잘렸다고 하지 않으면 전체 행 수다.
fn whole_preview_result(result: &AnalysisResultRecord) -> AnalysisResultRecord {
    let mut whole = result.clone();
    if let Some(spec) = result.chart_spec.as_ref().filter(|spec| !spec.rows.is_empty() && spec.columns == result.columns) {
        whole.rows = spec.rows.clone();
        whole.truncated = spec.truncated == Some(true);
        whole.row_count = if whole.truncated { 0 } else { whole.rows.len() as u64 };
    }
    whole
}

fn tile_scope(result: &AnalysisResultRecord, chart_spec: &ChartSpecRecord, periods: Vec<AppliedPeriodRecord>) -> DashboardTileScope {
    let result_rows = result.rows.len() as u64;
    let total_rows = if result.row_count >= result_rows && result.row_count > 0 {
        Some(result.row_count)
    } else if !result.truncated {
        Some(result_rows)
    } else {
        None
    };
    DashboardTileScope {
        shown_rows: chart_spec.rows.len() as u64,
        truncated: result.truncated || total_rows.is_some_and(|total| total > result_rows),
        total_rows,
        coverage: result.coverage.clone(),
        periods,
    }
}

/// 다시 실행한 계획으로 카드를 다시 그린다. 차트는 종류와 필드를 유지하며,
/// 결과에 그 필드가 더 이상 없으면 카드를 바꾸지 않는다.
fn rebuilt_chart_spec(
    previous: &ChartSpecRecord,
    result: &AnalysisResultRecord,
    display: Option<RefreshedCardDisplay>,
) -> Result<ChartSpecRecord, DashboardTileRefreshError> {
    let has = |field: &String| result.columns.iter().any(|column| column == field);
    // 차트가 그리는 모든 역할(x, y, series, size, hierarchy)이 여전히 결과에 있어야 한다.
    let fields_present = previous.role_fields().into_iter().all(has);
    if !fields_present || (previous.kind == "table" && result.columns.is_empty()) {
        return Err(DashboardTileRefreshError::FieldsChanged);
    }
    let mut chart_spec = previous.clone();
    if previous.kind == "table" {
        chart_spec.columns = result.columns.clone();
    }
    chart_spec.rows = result.rows.clone();
    // 잘림은 카드를 만든 결과가 아니라 새 결과를 설명한다(완전하면 없다).
    chart_spec.truncated = result.truncated.then_some(true);
    // 컬럼 의미와 단위는 새 결과의 것이다(답의 차트와 같은 규칙: 0~1 비율 의미가 생기면 % 단위도 생긴다).
    // 빈 의미 목록도 그대로 저장한다(화면은 목록이 없을 때만 예전 추측 규칙을 쓴다). 예전 sidecar가 주지 않으면 저장된 것을 둔다.
    if let Some(display) = display {
        chart_spec.field_meanings = Some(display.field_meanings);
        chart_spec.comparison = display.comparison.filter(|_| chart_spec.kind == "metric");
        if let Some(units) = display.units {
            chart_spec.units = (!units.is_empty()).then_some(units);
        }
    }
    Ok(chart_spec)
}

/// 저장된 칸 수가 1..=`most`면 그 값, 아니면 None(정하지 않은 크기).
fn grid_cells(value: i64, most: u8) -> Option<u8> {
    u8::try_from(value).ok().filter(|cells| (1..=most).contains(cells))
}

/// 새로고침 요청에 싣는 카드의 차트 역할(sidecar `_card_chart_rows`가 행 순서를 정하는 데 쓴다). 행과 표시 이름은 싣지 않는다.
fn card_chart_roles(chart: &ChartSpecRecord) -> serde_json::Value {
    serde_json::json!({
        "kind": chart.kind,
        "xField": chart.x_field,
        "yFields": chart.y_fields,
        "encoding": chart.encoding,
        "options": chart.options,
    })
}

pub(super) fn validated_component(value: &str) -> Result<&str, String> {
    if value.is_empty()
        || value.len() > 128
        || !value
            .chars()
            .all(|character| character.is_ascii_alphanumeric() || matches!(character, '-' | '_'))
    {
        return Err("The project folder scope is invalid.".to_string());
    }
    Ok(value)
}

fn cleanup_managed_dashboard_directory(directory: &Path) -> Result<(), String> {
    let entries = match fs::read_dir(directory) {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(_) => return Err("Unable to clean up dashboard artifacts.".to_string()),
    };
    for entry in entries.filter_map(Result::ok) {
        let Ok(file_type) = entry.file_type() else { continue };
        if !file_type.is_file() || file_type.is_symlink() {
            continue;
        }
        let name = entry.file_name().to_string_lossy().to_string();
        if name.ends_with(LEGACY_DASHBOARD_FILE_SUFFIX) || is_managed_temporary_name(&name) {
            fs::remove_file(entry.path()).map_err(|_| "Unable to clean up dashboard artifacts.".to_string())?;
        }
    }
    remove_empty_directory_if_present(directory);
    Ok(())
}

fn is_managed_temporary_name(name: &str) -> bool {
    name.strip_prefix('.')
        .and_then(|name| name.strip_suffix(".tmp"))
        .and_then(|id| Uuid::parse_str(id).ok())
        .is_some()
}

fn remove_empty_directory_if_present(directory: &Path) {
    let _ = fs::remove_dir(directory);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn result(columns: &[&str], rows: Vec<serde_json::Value>) -> AnalysisResultRecord {
        serde_json::from_value(serde_json::json!({
            "sourceIds": ["source-1"], "executor": "duckdb-local", "columns": columns, "rows": rows,
            "rowLimit": 100, "truncated": false, "scannedRows": 1, "scanLimited": false,
            "appliedOperations": [], "coverage": "FULL", "executionDetail": {}
        }))
        .unwrap()
    }

    fn bar_chart() -> ChartSpecRecord {
        ChartSpecRecord {
            kind: "bar".to_string(),
            title: "revenue by city".to_string(),
            columns: vec!["city".to_string(), "revenue".to_string()],
            rows: vec![serde_json::json!({"city": "Seoul", "revenue": 1})],
            x_field: Some("city".to_string()),
            y_fields: vec!["revenue".to_string()],
            reason: "grouped".to_string(),
            ..ChartSpecRecord::default()
        }
    }

    /// 지표 카드의 이전 기간 값: 다시 만들기는 새로 계산한 값을 저장하고, 새 응답에 없으면 옛 비교를 지운다(새 결과와 맞지 않는
    /// 비교를 두지 않는다). 지표 카드가 아닌 카드는 비교를 받지 않는다. 비교를 보내지 않는 예전 sidecar(표시 정보 없음)는 그대로 둔다.
    #[test]
    fn rebuilt_metric_card_takes_the_new_previous_value_or_drops_the_old_one() {
        let comparison = |value: i64| -> crate::ChartComparisonRecord {
            serde_json::from_value(serde_json::json!({"value": value, "periods": [{"field": "d", "start": "2026-09-01T00:00", "end": "2026-10-01T00:00"}]})).unwrap()
        };
        let mut metric = ChartSpecRecord {
            kind: "metric".to_string(),
            title: "orders".to_string(),
            columns: vec!["n".to_string()],
            y_fields: vec!["n".to_string()],
            comparison: Some(comparison(10)),
            ..ChartSpecRecord::default()
        };
        let fresh = result(&["n"], vec![serde_json::json!({"n": 25})]);
        let display = |value: Option<i64>| Some(RefreshedCardDisplay { comparison: value.map(comparison), ..RefreshedCardDisplay::default() });
        assert_eq!(rebuilt_chart_spec(&metric, &fresh, display(Some(12))).unwrap().comparison, Some(comparison(12)));
        assert_eq!(rebuilt_chart_spec(&metric, &fresh, display(None)).unwrap().comparison, None, "no stale comparison");
        assert_eq!(rebuilt_chart_spec(&metric, &fresh, None).unwrap().comparison, Some(comparison(10)), "an older sidecar keeps the saved one");
        metric.kind = "gauge".to_string();
        assert_eq!(rebuilt_chart_spec(&metric, &fresh, display(Some(12))).unwrap().comparison, None, "only a metric card compares");
    }

    #[test]
    fn rebuilt_chart_truncation_follows_the_new_result() {
        let row = || serde_json::json!({"city": "Busan", "revenue": 9});
        let mut limited = result(&["city", "revenue"], vec![row()]);
        limited.truncated = true;
        let became_limited = rebuilt_chart_spec(&bar_chart(), &limited, None).unwrap();
        assert_eq!(became_limited.truncated, Some(true), "complete -> limited");
        let mut was_limited = bar_chart();
        was_limited.truncated = Some(true);
        let became_complete = rebuilt_chart_spec(&was_limited, &result(&["city", "revenue"], vec![row()]), None).unwrap();
        assert_eq!(became_complete.truncated, None, "limited -> complete drops the old flag");
        assert!(serde_json::to_value(&became_complete).unwrap().get("truncated").is_none());
        let many = result(&["city", "revenue"], (0..2_000).map(|_| row()).collect());
        let kept = rebuilt_chart_spec(&bar_chart(), &many, None).unwrap();
        assert_eq!((kept.rows.len(), kept.truncated), (2_000, None), "a card keeps every row of a complete result");
    }

    #[test]
    fn rebuilt_chart_needs_its_series_field_too() {
        let mut grouped = bar_chart();
        grouped.encoding = Some(crate::contracts::ChartEncodingRecord { series: Some("channel".to_string()), ..Default::default() });
        let missing = rebuilt_chart_spec(&grouped, &result(&["city", "revenue"], Vec::new()), None);
        assert!(matches!(missing, Err(DashboardTileRefreshError::FieldsChanged)), "a grouped bar without its series is not redrawn as a plain bar");
        let rebuilt = rebuilt_chart_spec(
            &grouped,
            &result(&["city", "channel", "revenue"], vec![serde_json::json!({"city": "Busan", "channel": "web", "revenue": 9})]), None)
        .unwrap();
        assert_eq!(rebuilt.encoding.and_then(|encoding| encoding.series).as_deref(), Some("channel"));
    }

    #[test]
    fn rebuilt_chart_keeps_kind_and_fields_and_takes_new_rows() {
        let rebuilt = rebuilt_chart_spec(
            &bar_chart(),
            &result(&["city", "revenue"], vec![serde_json::json!({"city": "Busan", "revenue": 9})]), None)
        .unwrap();
        assert_eq!(rebuilt.kind, "bar");
        assert_eq!(rebuilt.x_field.as_deref(), Some("city"));
        assert_eq!(rebuilt.rows, vec![serde_json::json!({"city": "Busan", "revenue": 9})]);
    }

    #[test]
    fn rebuilt_chart_reports_missing_fields_instead_of_drawing_a_different_chart() {
        let outcome = rebuilt_chart_spec(&bar_chart(), &result(&["region", "revenue"], Vec::new()), None);
        assert_eq!(outcome.unwrap_err(), DashboardTileRefreshError::FieldsChanged);
    }

    #[test]
    fn table_result_becomes_a_table_card_with_every_row() {
        let rows = (0..2_010).map(|index| serde_json::json!({"id": index})).collect();
        let spec = tile_chart_spec(&result(&["id"], rows), "list ids");
        assert_eq!(spec.kind, "table");
        // 그릴 수 없었던 차트는 표에 컬럼 이름과 단위를 넘긴다.
        let mut unavailable = result(&["id"], vec![serde_json::json!({"id": 1})]);
        unavailable.chart_spec = Some(ChartSpecRecord {
            kind: "table".to_string(),
            title: "Orders".to_string(),
            field_labels: Some([("id".to_string(), "Order".to_string())].into_iter().collect()),
            units: Some([("id".to_string(), "pcs".to_string())].into_iter().collect()),
            ..ChartSpecRecord::default()
        });
        let named = tile_chart_spec(&unavailable, "list ids");
        assert_eq!(named.title, "Orders");
        // sidecar 제목이 일반 문구뿐이면 질문 문장이 제목이다.
        let shared: serde_json::Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/table-card-title.json")).unwrap();
        assert_eq!(shared["genericTitles"], serde_json::json!(GENERIC_TABLE_TITLES));
        for generic in GENERIC_TABLE_TITLES {
            if let Some(spec) = unavailable.chart_spec.as_mut() {
                spec.title = generic.to_string();
            }
            assert_eq!(tile_chart_spec(&unavailable, "list ids").title, "list ids");
        }
        assert_eq!(named.field_labels.as_ref().and_then(|labels| labels.get("id")).map(String::as_str), Some("Order"));
        assert_eq!(named.units.as_ref().and_then(|units| units.get("id")).map(String::as_str), Some("pcs"));
        assert_eq!(spec.title, "list ids");
        assert_eq!(spec.rows.len(), 2_010);
    }

    #[test]
    fn card_scope_marks_a_limited_result_as_limited() {
        let rows: Vec<_> = (0..2_010).map(|index| serde_json::json!({"id": index})).collect();
        let full = result(&["id"], rows.clone());
        let spec = tile_chart_spec(&full, "list ids");
        let scope = tile_scope(&full, &spec, Vec::new());
        assert_eq!(scope.shown_rows, 2_010);
        assert_eq!(scope.total_rows, Some(2_010));
        assert!(!scope.truncated, "a card keeps every row of a complete result");

        let mut limited = result(&["id"], rows[..3].to_vec());
        limited.truncated = true;
        limited.coverage = "SAMPLED".to_string();
        let scope = tile_scope(&limited, &tile_chart_spec(&limited, "list ids"), Vec::new());
        assert_eq!((scope.shown_rows, scope.total_rows, scope.truncated), (3, None, true));
        assert_eq!(scope.coverage, "SAMPLED");

        let complete = result(&["id"], rows[..3].to_vec());
        let scope = tile_scope(&complete, &tile_chart_spec(&complete, "list ids"), Vec::new());
        assert_eq!((scope.shown_rows, scope.total_rows, scope.truncated), (3, Some(3), false));
    }
}

/// 말로 대시보드 요청하기(`apply_dashboard_request`, tests/fixtures/contracts/dashboard-request.json): 대시보드를 만들지 않고 만들기 제안만 남긴다.
#[cfg(test)]
mod dashboard_request_tests {
    use super::*;
    use crate::contracts::WorkspaceAccessModel;

    struct Chat {
        database: AppDatabase,
        root: PathBuf,
        workspace: String,
        tab: String,
        source: String,
    }

    fn chat() -> Chat {
        let root = std::env::temp_dir().join(format!("aida-dashboard-request-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("orders.csv");
        std::fs::write(&csv, "channel,orders\nAPP,76\nPC_WEB,9\n").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Orders".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap();
        let source = state.data_sources[0].id.clone();
        Chat { workspace: state.selected_workspace_id.clone().unwrap(), tab: state.selected_tab_id.clone().unwrap(), source, database, root }
    }

    /// 이 채팅의 답 하나를 저장한다(행이 있는 결과, routing·planning은 주어진 것).
    fn save(chat: &Chat, id: &str, rows: bool, routing: Value, planning: Value) {
        let fixture: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/analysis-run-confirmation.json")).unwrap();
        let mut result = fixture["confirmedRun"]["result"].clone();
        if !rows {
            result["rows"] = serde_json::json!([]);
        }
        result["routing"] = routing;
        result["planning"] = planning;
        // 계획은 이 채팅의 CSV 소스를 읽는다(다시 계산할 수 있는 답).
        let mut plan = fixture["confirmedRun"]["plan"].clone();
        plan["sourceIds"] = serde_json::json!([chat.source]);
        chat.database.lock().unwrap()
            .execute(
                "INSERT INTO analysis_runs (id, tab_id, workspace_id, request_text, selected_source_ids_json, plan_json, result_json)
                 VALUES (?1, ?2, ?3, 'q', '[]', ?4, ?5)",
                params![id, chat.tab, chat.workspace, plan.to_string(), result.to_string()],
            )
            .unwrap();
    }

    fn planning_of(chat: &Chat, id: &str) -> Value {
        let state = chat.database.snapshot().unwrap();
        state.analysis_runs.iter().find(|run| run.id == id).unwrap().result.planning.clone().unwrap_or(Value::Null)
    }

    fn offered(chat: &Chat, id: &str) -> Value {
        planning_of(chat, id)["dashboardOffer"]["runIds"].clone()
    }

    fn no_boards(chat: &Chat) -> bool {
        chat.database.snapshot().unwrap().project_dashboards.is_empty()
    }

    #[test]
    fn a_spoken_request_offers_the_answer_with_the_name_and_makes_no_dashboard() {
        let chat = chat();
        let fixture: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/dashboard-request.json")).unwrap();
        for key in ["routing", "routingWithoutDashboard"] {
            let routing: crate::AnalysisRoutingRecord = serde_json::from_value(fixture[key].clone()).unwrap();
            assert_eq!(serde_json::to_value(&routing).unwrap(), fixture[key], "{key} round trip");
        }
        save(&chat, "run-plain", true, fixture["routingWithoutDashboard"].clone(), serde_json::json!({}));
        assert!(!chat.database.apply_dashboard_request(&chat.tab).unwrap(), "no request, nothing happens");

        save(&chat, "run-bar-1", true, fixture["routing"].clone(), serde_json::json!({}));
        assert!(chat.database.apply_dashboard_request(&chat.tab).unwrap());
        let offer = planning_of(&chat, "run-bar-1")["dashboardOffer"].clone();
        assert_eq!(offer["runIds"], serde_json::json!(["run-bar-1"]));
        assert_eq!(offer["dashboardName"], fixture["dashboardOffer"]["dashboardName"], "the name the user said");
        assert_eq!(offer["questions"].as_array().map(Vec::len), Some(1));
        assert!(no_boards(&chat), "the user confirms in the create dialog; nothing is made here");

        save(&chat, "run-no-name", true, serde_json::json!({"chart": true, "dashboard": true}), serde_json::json!({}));
        chat.database.apply_dashboard_request(&chat.tab).unwrap();
        assert!(planning_of(&chat, "run-no-name")["dashboardOffer"].get("dashboardName").is_none(), "no name said, none offered");

        // 앞 답만 넣어 달라는 말(DASHBOARD_ADD): 그 답을 다시 계산하지 않고 제안한다.
        save(&chat, "run-ask", false, serde_json::json!({"chart": false}), fixture["dashboardRequestPlanning"].clone());
        chat.database.apply_dashboard_request(&chat.tab).unwrap();
        assert_eq!(offered(&chat, "run-ask"), serde_json::json!(["run-bar-1"]));
        assert!(no_boards(&chat));
        let _ = std::fs::remove_dir_all(&chat.root);
    }

    /// 저장한 답들을 넣어 달라는 말(다른 채팅의 답 포함): 말한 순서로 제안하고, 담은 답의 질문을 함께 남긴다.
    #[test]
    fn saved_answers_asked_for_are_offered_in_the_order_named() {
        let chat = chat();
        let fixture: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/dashboard-request.json")).unwrap();
        let questions = &fixture["savedDashboardOffer"]["questions"];
        save(&chat, "run-saved-1", true, serde_json::json!({"chart": true}), serde_json::json!({"followUp": {"kind": "NEW", "question": questions[1]}}));
        save(&chat, "run-saved-2", true, serde_json::json!({"chart": true}), serde_json::json!({"followUp": {"kind": "NEW", "question": questions[0]}}));
        let other_tab = chat.database.create_tab(None).unwrap().selected_tab_id.unwrap();
        let chat = Chat { tab: other_tab, ..chat };
        save(&chat, "run-ask", false, serde_json::json!({"chart": false}), fixture["savedDashboardRequestPlanning"].clone());
        assert!(chat.database.apply_dashboard_request(&chat.tab).unwrap());
        assert_eq!(planning_of(&chat, "run-ask")["dashboardOffer"], fixture["savedDashboardOffer"]);
        assert!(no_boards(&chat));
        let _ = std::fs::remove_dir_all(&chat.root);
    }

    /// 저장한 답들 중 하나라도 넣을 수 없으면 제안하지 않고 이유를 남긴다.
    #[test]
    fn saved_answers_that_cannot_all_be_added_are_not_offered() {
        let chat = chat();
        save(&chat, "run-saved-1", true, serde_json::json!({"chart": true}), serde_json::json!({}));
        save(&chat, "run-empty", false, serde_json::json!({"chart": true}), serde_json::json!({}));
        save(&chat, "run-ask", false, serde_json::json!({"chart": false}), serde_json::json!({"outcome": "DASHBOARD_ADD", "dashboardRequest": {"runIds": ["run-saved-1", "run-empty"]}}));
        assert!(chat.database.apply_dashboard_request(&chat.tab).unwrap());
        let outcome = planning_of(&chat, "run-ask");
        assert!(outcome["dashboardAddError"].is_string());
        assert!(outcome.get("dashboardOffer").is_none());
        let _ = std::fs::remove_dir_all(&chat.root);
    }

    /// "방금 것 대시보드에 넣어줘"가 결과 없는 차례(앞의 요청 알림, 안내)를 가리키면, 그 알림이 제안한 답 또는 결과가 있는 마지막 답.
    #[test]
    fn asking_again_after_a_request_offers_the_same_answer() {
        let chat = chat();
        let ask = |id: &str, previous: &str| {
            save(&chat, id, false, serde_json::json!({"chart": false}), serde_json::json!({"outcome": "DASHBOARD_ADD", "dashboardRequest": {"runId": previous}}));
            chat.database.apply_dashboard_request(&chat.tab).unwrap();
            offered(&chat, id)
        };
        save(&chat, "run-older", true, serde_json::json!({"chart": true}), serde_json::json!({}));
        save(&chat, "run-answer", true, serde_json::json!({"chart": true}), serde_json::json!({}));
        assert_eq!(ask("ask-1", "run-answer"), serde_json::json!(["run-answer"]));
        assert_eq!(ask("ask-2", "ask-1"), serde_json::json!(["run-answer"]));
        assert_eq!(ask("ask-3", "ask-2"), serde_json::json!(["run-answer"]));
        save(&chat, "run-failed-fix", true, serde_json::json!({"chart": true}), serde_json::json!({"correction": {"status": "CORRECTION_FAILED"}}));
        save(&chat, "run-guide", false, serde_json::json!({"chart": false}), serde_json::json!({"outcome": "WHY_UNSUPPORTED"}));
        assert_eq!(ask("ask-5", "run-guide"), serde_json::json!(["run-answer"]));
        assert_eq!(ask("ask-6", "run-older"), serde_json::json!(["run-older"]));
        // 예전 답(대시보드를 만들었던 기록 `dashboardAdded`)을 가리켜도 그때 담은 답이다.
        save(&chat, "old-made", false, serde_json::json!({"chart": false}),
             serde_json::json!({"outcome": "DASHBOARD_ADD", "dashboardRequest": {"runId": "run-older"}, "dashboardAdded": {"dashboardId": "d", "dashboardName": "n", "runId": "run-older"}}));
        assert_eq!(ask("ask-7", "old-made"), serde_json::json!(["run-older"]));
        // 질문과 함께 요청한 계산이 0행이면 옛 답으로 바꾸지 않고 실패를 남긴다.
        save(&chat, "run-empty-now", false, serde_json::json!({"chart": false, "dashboard": true}), serde_json::json!({}));
        chat.database.apply_dashboard_request(&chat.tab).unwrap();
        assert!(planning_of(&chat, "run-empty-now")["dashboardAddError"].is_string());
        assert!(no_boards(&chat));
        let _ = std::fs::remove_dir_all(&chat.root);
    }

    /// 저장한 답들(다른 채팅의 것)의 요청 뒤 "이거 한 번 더"는 그때 고른 답들이다. 이 채팅의 다른 답이 아니다.
    #[test]
    fn asking_again_after_saved_answers_offers_the_same_answers() {
        let chat = chat();
        save(&chat, "run-saved-b", true, serde_json::json!({"chart": true}), serde_json::json!({}));
        save(&chat, "run-saved-c", true, serde_json::json!({"chart": true}), serde_json::json!({}));
        let tab = chat.database.create_tab(None).unwrap().selected_tab_id.unwrap();
        let here = Chat { tab, ..chat };
        save(&here, "run-own-a", true, serde_json::json!({"chart": true}), serde_json::json!({}));
        let ask = |id: &str, request: Value| {
            save(&here, id, false, serde_json::json!({"chart": false}), serde_json::json!({"outcome": "DASHBOARD_ADD", "dashboardRequest": request}));
            here.database.apply_dashboard_request(&here.tab).unwrap();
            offered(&here, id)
        };
        let saved = serde_json::json!(["run-saved-c", "run-saved-b"]);
        assert_eq!(ask("first", serde_json::json!({"runIds": saved})), saved);
        assert_eq!(ask("again", serde_json::json!({"runId": "first"})), saved);
        assert_eq!(ask("third", serde_json::json!({"runId": "again"})), saved);
        let _ = std::fs::remove_dir_all(&here.root);
    }

    #[test]
    fn a_request_that_cannot_be_met_is_kept_as_an_error_on_the_answer() {
        let chat = chat();
        save(&chat, "run-empty", false, serde_json::json!({"chart": false, "dashboard": true}), serde_json::json!({}));
        assert!(chat.database.apply_dashboard_request(&chat.tab).unwrap());
        assert!(planning_of(&chat, "run-empty")["dashboardAddError"].is_string(), "an answer without rows is not offered");
        save(&chat, "run-ask", false, serde_json::json!({"chart": false}), serde_json::json!({"outcome": "DASHBOARD_ADD", "dashboardRequest": {}}));
        chat.database.apply_dashboard_request(&chat.tab).unwrap();
        assert!(planning_of(&chat, "run-ask")["dashboardAddError"].is_string(), "no earlier answer to add");
        let _ = std::fs::remove_dir_all(&chat.root);
    }
}
