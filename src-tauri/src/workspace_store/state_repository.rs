use crate::{
    AnalysisTab, LogParserProfile, SchemaProfile, UnreadableRecord, UnreadableRecordKind, Workspace,
    WorkspaceAccessModel, WorkspaceState,
};
use rusqlite::{params, Connection, Row};

use super::{saved_json, saved_text, split_unreadable, AppDatabase};

/// 저장해 둔 묶음 한 행: 읽은 묶음, 또는 읽지 못한 묶음의 이름표.
pub(super) fn profile_row<T>(row: &Row<'_>, name_index: usize, profile: Option<T>) -> rusqlite::Result<Result<T, UnreadableRecord>> {
    Ok(match profile {
        Some(profile) => Ok(profile),
        None => Err(UnreadableRecord {
            kind: UnreadableRecordKind::SavedProfile,
            id: row.get(0)?,
            name: saved_text(row, name_index),
            owner_id: None,
            created_at: None,
        }),
    })
}

impl AppDatabase {
    pub fn snapshot(&self) -> Result<WorkspaceState, String> {
        let connection = self.lock()?;
        let workspaces = {
            let mut statement = connection
                .prepare(
                    "SELECT id, name, access_model, created_at FROM workspaces ORDER BY created_at, id",
                )
                .map_err(|_| "Unable to load Workspaces.".to_string())?;
            let rows = statement
                .query_map([], |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        // 이름표로 쓰는 글이 깨져도 프로젝트와 채팅은 열린다: 읽을 수 있는 만큼 보인다.
                        saved_text(row, 1),
                        saved_text(row, 2),
                        saved_text(row, 3),
                    ))
                })
                .map_err(|_| "Unable to load Workspaces.".to_string())?;
            rows.collect::<Result<Vec<_>, _>>()
                .map_err(|_| "Unable to load Workspaces.".to_string())?
                .into_iter()
                .map(|(id, name, access_model, created_at)| {
                    Ok(Workspace {
                        id,
                        name,
                        access_model: WorkspaceAccessModel::from_database_value(&access_model)?,
                        created_at,
                    })
                })
                .collect::<Result<Vec<_>, String>>()?
        };
        if workspaces.is_empty() {
            let (global_metadata_profiles, unreadable_records) = Self::global_metadata_profiles_for(&connection)?;
            return Ok(WorkspaceState {
                cloud_accounts: Self::cloud_accounts_for(&connection)?,
                unreadable_records,
                workspaces,
                selected_workspace_id: None,
                selected_tab_id: None,
                tabs: Vec::new(),
                analysis_runs: Vec::new(),
                project_dashboards: Vec::new(),
                data_sources: Vec::new(),
                schema_profiles: Vec::new(),
                log_parser_profiles: Vec::new(),
                global_metadata_profiles,
                global_metadata_settings: Self::global_metadata_settings_for(&connection)?,
                selected_data_source_id: None,
                preferences: Self::preferences_for(&connection)?,
                source_notes: Vec::new(),
                schema_check: None,
                observed_values: Default::default(),
                observed_columns: Default::default(),
            });
        }
        let selected_workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .filter(|id| workspaces.iter().any(|workspace| workspace.id == *id))
            .or_else(|| workspaces.first().map(|workspace| workspace.id.clone()))
            .ok_or_else(|| "No Workspace is available.".to_string())?;
        Self::set_setting(&connection, "selected_workspace_id", &selected_workspace_id)?;

        let tabs = {
            let mut statement = connection
                .prepare(
                    "SELECT id, workspace_id, title, position, active_view, command_text, last_command
                     FROM analysis_tabs WHERE workspace_id = ?1 ORDER BY position, id",
                )
                .map_err(|_| "Unable to load Analysis Tabs.".to_string())?;
            let rows = statement
                .query_map([&selected_workspace_id], |row| {
                    Ok(AnalysisTab {
                        id: row.get(0)?,
                        workspace_id: row.get(1)?,
                        title: saved_text(row, 2),
                        position: row.get(3)?,
                        active_view: saved_text(row, 4),
                        command_text: saved_text(row, 5),
                        last_command: row.get(6).ok().flatten(),
                    })
                })
                .map_err(|_| "Unable to load Analysis Tabs.".to_string())?;
            rows.collect::<Result<Vec<_>, _>>()
                .map_err(|_| "Unable to load Analysis Tabs.".to_string())?
        };
        let selected_tab_id = Self::setting(&connection, "selected_tab_id")?
            .filter(|id| tabs.iter().any(|tab| tab.id == *id))
            .or_else(|| tabs.first().map(|tab| tab.id.clone()));
        if let Some(tab_id) = selected_tab_id.as_deref() {
            Self::remember_selected_chat(&connection, &selected_workspace_id, tab_id)?;
        } else {
            Self::clear_selected_chat(&connection, &selected_workspace_id)?;
        }

        // 저장된 항목 하나가 손상돼도 나머지는 연다: 읽지 못한 것은 모아서 화면이 그 자리에 알린다.
        let (analysis_runs, mut unreadable_records) = match selected_tab_id.as_deref() {
            Some(tab_id) => Self::analysis_runs_for(&connection, &selected_workspace_id, tab_id)?,
            None => Default::default(),
        };
        let (project_dashboards, unread) = Self::project_dashboards_for(&connection, &selected_workspace_id)?;
        unreadable_records.extend(unread);
        let (data_sources, unread) = Self::data_sources_with_unreadable(&connection, &selected_workspace_id)?;
        unreadable_records.extend(unread);
        let (schema_profiles, unread) = Self::schema_profiles_for(&connection, &selected_workspace_id)?;
        unreadable_records.extend(unread);
        let (log_parser_profiles, unread) = Self::log_parser_profiles_for(&connection, &selected_workspace_id)?;
        unreadable_records.extend(unread);
        let (global_metadata_profiles, unread) = Self::global_metadata_profiles_for(&connection)?;
        unreadable_records.extend(unread);
        let global_metadata_settings = Self::global_metadata_settings_for(&connection)?;
        let selected_data_source_key =
            Self::selected_data_source_setting_key(&selected_workspace_id);
        let selected_data_source_id = Self::setting(&connection, &selected_data_source_key)?
            .filter(|id| data_sources.iter().any(|source| source.id == *id))
            .or_else(|| data_sources.first().map(|source| source.id.clone()));
        if let Some(source_id) = &selected_data_source_id {
            Self::set_setting(&connection, &selected_data_source_key, source_id)?;
        }

        let source_notes = Self::source_notes_for(&connection, &selected_workspace_id)?;
        let schema_check = Self::schema_check_for(&connection, &selected_workspace_id)?;
        let mut observed_values = std::collections::BTreeMap::new();
        let mut observed_columns = std::collections::BTreeMap::new();
        for source in &data_sources {
            if let Some(values) = Self::observed_values(&connection, &source.id)? {
                observed_values.insert(source.id.clone(), values);
            }
            if let Some(columns) = Self::observed_columns(&connection, &source.id)? {
                observed_columns.insert(source.id.clone(), columns);
            }
        }
        Ok(WorkspaceState {
            cloud_accounts: Self::cloud_accounts_for(&connection)?,
            unreadable_records,
            source_notes,
            schema_check,
            observed_values,
            observed_columns,
            workspaces,
            selected_workspace_id: Some(selected_workspace_id),
            selected_tab_id,
            tabs,
            analysis_runs,
            project_dashboards,
            data_sources,
            schema_profiles,
            log_parser_profiles,
            global_metadata_profiles,
            global_metadata_settings,
            selected_data_source_id,
            preferences: Self::preferences_for(&connection)?,
        })
    }

    /// 프로젝트에 저장한 메타데이터 묶음과, 손상돼 읽지 못한 묶음.
    fn schema_profiles_for(connection: &Connection, workspace_id: &str) -> Result<(Vec<SchemaProfile>, Vec<UnreadableRecord>), String> {
        let failure = |_| "Unable to load Schema Profiles.".to_string();
        let rows = connection
            .prepare(
                "SELECT id, workspace_id, name, format, structure_fingerprint, schema_json, column_metadata_json, created_at, updated_at
                 FROM schema_profiles WHERE workspace_id = ?1 ORDER BY name, id",
            )
            .map_err(failure)?
            .query_map([workspace_id], |row| {
                let profile = (|| {
                    Some(SchemaProfile {
                        id: row.get(0).ok()?,
                        workspace_id: row.get(1).ok()?,
                        name: row.get(2).ok()?,
                        format: row.get(3).ok()?,
                        structure_fingerprint: row.get(4).ok()?,
                        schema: saved_json(row, 5)?,
                        column_metadata: saved_json(row, 6)?,
                        created_at: row.get(7).ok()?,
                        updated_at: row.get(8).ok()?,
                    })
                })();
                profile_row(row, 2, profile)
            })
            .map_err(failure)?
            .collect::<Result<Vec<_>, _>>()
            .map_err(failure)?;
        Ok(split_unreadable(rows))
    }

    /// 프로젝트에 저장한 로그 형식 묶음과, 손상돼 읽지 못한 묶음.
    fn log_parser_profiles_for(connection: &Connection, workspace_id: &str) -> Result<(Vec<LogParserProfile>, Vec<UnreadableRecord>), String> {
        let failure = |_| "Unable to load Log Parser Profiles.".to_string();
        let rows = connection
            .prepare(
                "SELECT id, workspace_id, name, format, field_bindings_json, created_at, updated_at
                 FROM log_parser_profiles WHERE workspace_id = ?1 ORDER BY name, id",
            )
            .map_err(failure)?
            .query_map([workspace_id], |row| {
                let profile = (|| {
                    Some(LogParserProfile {
                        id: row.get(0).ok()?,
                        workspace_id: row.get(1).ok()?,
                        name: row.get(2).ok()?,
                        format: row.get(3).ok()?,
                        field_bindings: saved_json(row, 4)?,
                        created_at: row.get(5).ok()?,
                        updated_at: row.get(6).ok()?,
                    })
                })();
                profile_row(row, 2, profile)
            })
            .map_err(failure)?
            .collect::<Result<Vec<_>, _>>()
            .map_err(failure)?;
        Ok(split_unreadable(rows))
    }

    /// "메타데이터 AI 초안"을 켜거나 끈다. 이미 있는 설명은 어느 쪽에서도 바뀌지 않는다.
    pub fn update_metadata_ai_draft(&self, enabled: bool) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            Self::set_setting(&connection, super::settings::METADATA_AI_DRAFT_SETTING, if enabled { "true" } else { "false" })?;
        }
        self.snapshot()
    }

    pub fn update_preferences(
        &self,
        theme: String,
        locale: String,
    ) -> Result<WorkspaceState, String> {
        if !matches!(theme.as_str(), "dark" | "light") {
            return Err("The requested theme is invalid.".to_string());
        }
        if !matches!(locale.as_str(), "en" | "ko") {
            return Err("The requested language is invalid.".to_string());
        }
        {
            let connection = self.lock()?;
            Self::set_setting(&connection, "theme", &theme)?;
            Self::set_setting(&connection, "locale", &locale)?;
        }
        self.snapshot()
    }

    /// 기준 시간대를 바꾼다. ""은 PC 시간대를 따르고, 그 밖에는 "+09:00" 형식만 받는다.
    pub fn update_user_time_zone(&self, time_zone: String) -> Result<WorkspaceState, String> {
        if !time_zone.is_empty() && !super::settings::is_utc_offset(&time_zone) {
            return Err("The requested time zone is invalid.".to_string());
        }
        {
            let connection = self.lock()?;
            Self::set_setting(&connection, "user_time_zone", &time_zone)?;
        }
        self.snapshot()
    }

    /// sidecar를 띄울 때 넘기는 기준 시간대(""이면 넘기지 않는다).
    pub fn user_time_zone(&self) -> Result<String, String> {
        let connection = self.lock()?;
        Self::user_time_zone_for(&connection)
    }

    pub fn update_result_display(&self, show_result_table: bool, show_developer_details: bool) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            Self::set_setting(&connection, "result_show_table", if show_result_table { "true" } else { "false" })?;
            Self::set_setting(&connection, "result_show_developer_details", if show_developer_details { "true" } else { "false" })?;
        }
        self.snapshot()
    }

    pub fn update_sidebar_sections(
        &self,
        workspaces: bool,
        chat_sessions: bool,
        data_sources: bool,
        schema_explorer: bool,
    ) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            Self::set_setting(
                &connection,
                "sidebar_workspaces_open",
                if workspaces { "true" } else { "false" },
            )?;
            Self::set_setting(
                &connection,
                "sidebar_chat_sessions_open",
                if chat_sessions { "true" } else { "false" },
            )?;
            Self::set_setting(
                &connection,
                "sidebar_data_sources_open",
                if data_sources { "true" } else { "false" },
            )?;
            Self::set_setting(
                &connection,
                "sidebar_schema_explorer_open",
                if schema_explorer { "true" } else { "false" },
            )?;
        }
        self.snapshot()
    }

    pub fn update_tab_state(
        &self,
        tab_id: String,
        command_text: String,
        active_view: String,
        last_command: Option<String>,
    ) -> Result<WorkspaceState, String> {
        if !matches!(
            active_view.as_str(),
            "analysis" | "chart" | "data" | "query" | "evidence"
        ) {
            return Err("The requested view is invalid.".to_string());
        }
        if command_text.len() > 4_000 {
            return Err("Command text must be at most 4,000 characters.".to_string());
        }
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let updated = connection
                .execute(
                    "UPDATE analysis_tabs
                     SET command_text = ?1, active_view = ?2, last_command = COALESCE(?3, last_command)
                     WHERE id = ?4 AND workspace_id = ?5",
                    params![command_text, active_view, last_command, tab_id, workspace_id],
                )
                .map_err(|_| "Unable to save Analysis Tab state.".to_string())?;
            if updated == 0 {
                return Err(
                    "The requested Analysis Tab does not exist in this Workspace.".to_string(),
                );
            }
        }
        self.snapshot()
    }
}
