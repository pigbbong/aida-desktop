use crate::{AppPreferences, ResultDisplayPreferences, SidebarSections, WorkspaceAccessModel, DEFAULT_LOCALE, DEFAULT_THEME};

/// 개발 세부 정보는 사용자가 고르기 전까지 개발 중에는 켜지고 릴리스 빌드에서는 꺼진다.
const DEVELOPER_DETAILS_DEFAULT: bool = cfg!(debug_assertions);
use rusqlite::{params, Connection, OptionalExtension};

use super::AppDatabase;

pub(super) const METADATA_AI_DRAFT_SETTING: &str = "metadata_ai_draft";

/// "+09:00" 형식의 UTC offset(최대 ±14:00)인가. sidecar의 `user_time.py`와 같은 규칙이다.
pub(crate) fn is_utc_offset(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.len() != 6 || !matches!(bytes[0], b'+' | b'-') || bytes[3] != b':' {
        return false;
    }
    let digits = |range: std::ops::Range<usize>| value.get(range).filter(|text| text.bytes().all(|byte| byte.is_ascii_digit())).and_then(|text| text.parse::<u32>().ok());
    match (digits(1..3), digits(4..6)) {
        (Some(hours), Some(minutes)) => minutes < 60 && (hours < 14 || (hours == 14 && minutes == 0)),
        _ => false,
    }
}

impl AppDatabase {
    /// 저장된 설정 하나. 글이 깨져 읽을 수 없으면 정하지 않은 것과 같이 다룬다(기본값).
    /// 기본값이 데이터를 모델에 보내는 쪽인 설정은 `saved_setting`으로 둘을 구별한다.
    pub(super) fn setting(connection: &Connection, key: &str) -> Result<Option<String>, String> {
        Self::saved_setting(connection, key).map(Option::flatten)
    }

    /// 바깥 None은 정한 적이 없음, 안쪽 None은 정한 값이 있지만 읽을 수 없음.
    pub(super) fn saved_setting(connection: &Connection, key: &str) -> Result<Option<Option<String>>, String> {
        connection
            .query_row(
                "SELECT value FROM app_settings WHERE key = ?1",
                [key],
                |row| Ok(row.get(0).ok()),
            )
            .optional()
            .map_err(|_| "Unable to read workspace settings.".to_string())
    }

    pub(super) fn set_setting(
        connection: &Connection,
        key: &str,
        value: &str,
    ) -> Result<(), String> {
        connection
            .execute(
                "INSERT INTO app_settings (key, value) VALUES (?1, ?2)
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                params![key, value],
            )
            .map_err(|_| "Unable to save workspace settings.".to_string())?;
        Ok(())
    }

    pub(super) fn boolean_setting(
        connection: &Connection,
        key: &str,
        default: bool,
    ) -> Result<bool, String> {
        let value = Self::setting(connection, key)?
            .and_then(|value| match value.as_str() {
                "true" => Some(true),
                "false" => Some(false),
                _ => None,
            })
            .unwrap_or(default);
        Self::set_setting(connection, key, if value { "true" } else { "false" })?;
        Ok(value)
    }

    /// 저장된 기준 시간대. 설정한 적이 없거나 형식이 틀리면 ""(PC 시간대를 따름)이다.
    pub(super) fn user_time_zone_for(connection: &Connection) -> Result<String, String> {
        Ok(Self::setting(connection, "user_time_zone")?.filter(|value| is_utc_offset(value)).unwrap_or_default())
    }

    /// 연결된 모델이 메타데이터 초안을 쓰는가. 정한 적이 없으면 켜져 있다. 정한 값이 있는데 읽을 수 없거나 아는 값이 아니면 꺼진 것으로
    /// 본다: 껐을 수도 있는 사용자의 데이터 값을 모델에 보내지 않는다.
    pub(super) fn metadata_ai_draft_for(connection: &Connection) -> Result<bool, String> {
        Ok(Self::saved_setting(connection, METADATA_AI_DRAFT_SETTING)?.map_or(true, |value| value.as_deref() == Some("true")))
    }

    pub(super) fn preferences_for(connection: &Connection) -> Result<AppPreferences, String> {
        let theme = Self::setting(connection, "theme")?
            .filter(|value| matches!(value.as_str(), "dark" | "light"))
            .unwrap_or_else(|| DEFAULT_THEME.to_string());
        let locale = Self::setting(connection, "locale")?
            .filter(|value| matches!(value.as_str(), "en" | "ko"))
            .unwrap_or_else(|| DEFAULT_LOCALE.to_string());
        Self::set_setting(connection, "theme", &theme)?;
        Self::set_setting(connection, "locale", &locale)?;
        Ok(AppPreferences {
            theme,
            locale,
            user_time_zone: Self::user_time_zone_for(connection)?,
            sidebar_sections: SidebarSections {
                workspaces: Self::boolean_setting(connection, "sidebar_workspaces_open", true)?,
                chat_sessions: Self::boolean_setting(
                    connection,
                    "sidebar_chat_sessions_open",
                    true,
                )?,
                data_sources: Self::boolean_setting(
                    connection,
                    "sidebar_data_sources_open",
                    false,
                )?,
                schema_explorer: Self::boolean_setting(
                    connection,
                    "sidebar_schema_explorer_open",
                    false,
                )?,
            },
            llm_connection: Self::llm_connection_state(connection)?,
            result_display: Self::result_display_for(connection, DEVELOPER_DETAILS_DEFAULT)?,
            metadata_ai_draft: Self::metadata_ai_draft_for(connection)?,
        })
    }

    /// 저장된 결과 표시 선택. sidebar와 달리 기본값을 다시 쓰지 않으므로, 개발 실행이
    /// 릴리스 빌드가 여는 데이터 폴더에 "세부 정보 켜짐" 기본값을 남기지 않는다.
    pub(super) fn result_display_for(connection: &Connection, developer_default: bool) -> Result<ResultDisplayPreferences, String> {
        let saved = |key: &str| -> Result<Option<bool>, String> {
            Ok(Self::setting(connection, key)?.and_then(|value| match value.as_str() {
                "true" => Some(true),
                "false" => Some(false),
                _ => None,
            }))
        };
        Ok(ResultDisplayPreferences {
            show_result_table: saved("result_show_table")?.unwrap_or(false),
            show_developer_details: saved("result_show_developer_details")?.unwrap_or(developer_default),
        })
    }

    pub(super) fn selected_workspace_access_model(
        connection: &Connection,
    ) -> Result<(String, WorkspaceAccessModel), String> {
        let workspace_id = Self::setting(connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let access_model: String = connection
            .query_row(
                "SELECT access_model FROM workspaces WHERE id = ?1",
                [&workspace_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|_| "Unable to read the selected Analysis Session.".to_string())?
            .ok_or_else(|| "The selected Analysis Session does not exist.".to_string())?;
        Ok((
            workspace_id,
            WorkspaceAccessModel::from_database_value(&access_model)?,
        ))
    }

    pub(super) fn access_model_rejection(access_model: WorkspaceAccessModel) -> String {
        match access_model {
            WorkspaceAccessModel::Files | WorkspaceAccessModel::Folder => "This Local project accepts local files only. Create an RDB project to connect a database, or a Cloud project for Google Cloud.".to_string(),
            WorkspaceAccessModel::Database => "This RDB project accepts database connections only (PostgreSQL, SQL Server, MySQL, MariaDB, or a Windows ODBC DSN). Create a Local project for files, or a Cloud project for Google Cloud.".to_string(),
            WorkspaceAccessModel::Cloud => "This Cloud project accepts Google Cloud data only (BigQuery). Create a Local project for files or an RDB project for a database.".to_string(),
            WorkspaceAccessModel::Nosql => "This NoSQL project accepts MongoDB collections only. Create a Local project for files, an RDB project for a relational database, or a Cloud project for Google Cloud.".to_string(),
        }
    }

    pub(super) fn selected_data_source_setting_key(workspace_id: &str) -> String {
        format!("selected_data_source_id:{workspace_id}")
    }

    // 기존 프로젝트와 분석 이력이 ID를 유지하도록 예전 transport/database 식별자를
    // 유지한다. 각 프로젝트는 자기 채팅을 기억한다.
    pub(super) fn selected_chat_setting_key(workspace_id: &str) -> String {
        format!("selected_chat_id:{workspace_id}")
    }

    pub(super) fn remember_selected_chat(
        connection: &Connection,
        workspace_id: &str,
        tab_id: &str,
    ) -> Result<(), String> {
        Self::set_setting(connection, "selected_tab_id", tab_id)?;
        Self::set_setting(
            connection,
            &Self::selected_chat_setting_key(workspace_id),
            tab_id,
        )
    }

    pub(super) fn clear_selected_chat(
        connection: &Connection,
        workspace_id: &str,
    ) -> Result<(), String> {
        connection
            .execute(
                "DELETE FROM app_settings WHERE key = ?1 OR key = ?2",
                params![
                    "selected_tab_id",
                    Self::selected_chat_setting_key(workspace_id)
                ],
            )
            .map_err(|_| "Unable to clear the selected chat.".to_string())?;
        Ok(())
    }
}

#[cfg(test)]
mod result_display_tests {
    use super::AppDatabase;

    fn fixture() -> serde_json::Value {
        serde_json::from_str(include_str!("../../../tests/fixtures/contracts/result-display-preferences.json")).unwrap()
    }

    fn open(name: &str) -> (std::path::PathBuf, AppDatabase) {
        let root = std::env::temp_dir().join(format!("aida-result-display-{name}-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        (root, database)
    }

    #[test]
    fn defaults_follow_the_build_and_are_not_written_back() {
        let (root, database) = open("defaults");
        {
            let connection = database.lock().unwrap();
            let release = AppDatabase::result_display_for(&connection, false).unwrap();
            assert_eq!(serde_json::to_value(&release).unwrap(), fixture()["releaseDefault"]);
            let development = AppDatabase::result_display_for(&connection, true).unwrap();
            assert_eq!(serde_json::to_value(&development).unwrap(), fixture()["developmentDefault"]);
            assert!(AppDatabase::setting(&connection, "result_show_developer_details").unwrap().is_none(), "a default is not saved");
        }
        let state = database.snapshot().unwrap();
        assert_eq!(state.preferences.result_display.show_developer_details, cfg!(debug_assertions));
        drop(database);
        std::fs::remove_dir_all(root).ok();
    }

    #[test]
    fn a_choice_is_saved_and_survives_a_restart() {
        let (root, database) = open("saved");
        let state = database.update_result_display(true, false).unwrap();
        assert_eq!(serde_json::to_value(&state.preferences.result_display).unwrap(), fixture()["updated"]);
        drop(database);
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let restored = reopened.snapshot().unwrap().preferences.result_display;
        assert_eq!(serde_json::to_value(&restored).unwrap(), fixture()["updated"]);
        let connection = reopened.lock().unwrap();
        assert_eq!(AppDatabase::result_display_for(&connection, true).unwrap().show_developer_details, false, "a saved choice wins over the build default");
        drop(connection);
        drop(reopened);
        std::fs::remove_dir_all(root).ok();
    }
}

#[cfg(test)]
mod user_time_zone_tests {
    use super::{is_utc_offset, AppDatabase};

    fn fixture() -> serde_json::Value {
        serde_json::from_str(include_str!("../../../tests/fixtures/contracts/user-time-zone.json")).unwrap()
    }

    fn texts(key: &str) -> Vec<String> {
        fixture()[key].as_array().unwrap().iter().map(|value| value.as_str().unwrap().to_string()).collect()
    }

    #[test]
    fn the_desktop_and_the_sidecar_agree_on_the_variable_and_the_format() {
        assert_eq!(crate::sidecar::USER_UTC_OFFSET_ENV, fixture()["environmentVariable"]);
        for value in texts("accepted") {
            assert!(is_utc_offset(&value), "{value}");
        }
        for value in texts("rejected") {
            assert!(!is_utc_offset(&value), "{value}");
        }
    }

    #[test]
    fn a_zone_follows_the_pc_until_set_then_is_saved_and_survives_a_restart() {
        let root = std::env::temp_dir().join(format!("aida-user-time-zone-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        assert_eq!(serde_json::to_value(&database.snapshot().unwrap().preferences).unwrap()["userTimeZone"], fixture()["default"]);
        assert_eq!(database.user_time_zone().unwrap(), "");
        for value in texts("rejected") {
            assert!(database.update_user_time_zone(value.clone()).is_err(), "{value}");
        }
        assert_eq!(database.user_time_zone().unwrap(), "", "a refused value is not saved");
        let updated = fixture()["updated"].as_str().unwrap().to_string();
        let state = database.update_user_time_zone(updated.clone()).unwrap();
        assert_eq!(state.preferences.user_time_zone, updated);
        drop(database);
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        assert_eq!(reopened.user_time_zone().unwrap(), updated);
        assert_eq!(reopened.update_user_time_zone(String::new()).unwrap().preferences.user_time_zone, "", "it can go back to the PC's zone");
        drop(reopened);
        std::fs::remove_dir_all(root).ok();
    }
}
