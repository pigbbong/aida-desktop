use crate::{WorkspaceAccessModel, WorkspaceState, DEFAULT_TAB_TITLE};
use rusqlite::{params, OptionalExtension};
use uuid::Uuid;

use super::AppDatabase;

impl AppDatabase {
    pub fn create_workspace(
        &self,
        name: String,
        access_model: WorkspaceAccessModel,
    ) -> Result<WorkspaceState, String> {
        if access_model == WorkspaceAccessModel::Folder {
            return Err("Local folder projects are no longer created; create a Local project and add its files.".to_string());
        }
        let name = Self::validated_name(name)?;
        {
            let connection = self.lock()?;
            let workspace_id = Uuid::new_v4().to_string();
            connection
                .execute(
                    "INSERT INTO workspaces (id, name, access_model) VALUES (?1, ?2, ?3)",
                    params![workspace_id, name, access_model.as_database_value()],
                )
                .map_err(|_| "Unable to create the Workspace.".to_string())?;
            // 새 프로젝트는 채팅 없이 시작한다. 채팅은 사용자가 첫 메시지를 보낼 때 만들어진다(create_tab).
            Self::set_setting(&connection, "selected_workspace_id", &workspace_id)?;
            Self::clear_selected_chat(&connection, &workspace_id)?;
        }
        self.snapshot()
    }

    pub fn select_workspace(&self, workspace_id: String) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let exists: bool = connection
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM workspaces WHERE id = ?1)",
                    [&workspace_id],
                    |row| row.get(0),
                )
                .map_err(|_| "Unable to select the Workspace.".to_string())?;
            if !exists {
                return Err("The requested Workspace does not exist.".to_string());
            }
            let first_tab_id: Option<String> = connection
                .query_row(
                    "SELECT id FROM analysis_tabs WHERE workspace_id = ?1 ORDER BY position, id LIMIT 1",
                    [&workspace_id],
                    |row| row.get(0),
                )
                .optional()
                .map_err(|_| "Unable to select the Workspace.".to_string())?;
            let remembered =
                Self::setting(&connection, &Self::selected_chat_setting_key(&workspace_id))?;
            let selected = if let Some(id) = remembered {
                connection
                    .query_row(
                        "SELECT id FROM analysis_tabs WHERE id = ?1 AND workspace_id = ?2",
                        params![id, workspace_id],
                        |row| row.get::<_, String>(0),
                    )
                    .optional()
                    .map_err(|_| "Unable to restore the project's chat.".to_string())?
            } else {
                None
            };
            Self::set_setting(&connection, "selected_workspace_id", &workspace_id)?;
            if let Some(tab_id) = selected.or(first_tab_id) {
                Self::remember_selected_chat(&connection, &workspace_id, &tab_id)?;
            } else {
                Self::clear_selected_chat(&connection, &workspace_id)?;
            }
        }
        self.snapshot()
    }

    pub fn rename_workspace(
        &self,
        workspace_id: String,
        name: String,
    ) -> Result<WorkspaceState, String> {
        let name = Self::validated_name(name)?;
        {
            let connection = self.lock()?;
            let updated = connection
                .execute(
                    "UPDATE workspaces SET name = ?1 WHERE id = ?2",
                    params![name, workspace_id],
                )
                .map_err(|_| "Unable to rename the Workspace.".to_string())?;
            if updated == 0 {
                return Err("The requested Workspace does not exist.".to_string());
            }
        }
        self.snapshot()
    }

    pub fn delete_workspace(&self, workspace_id: String) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_count: i64 = connection
                .query_row("SELECT COUNT(*) FROM workspaces", [], |row| row.get(0))
                .map_err(|_| "Unable to delete the Workspace.".to_string())?;
            let exists: bool = connection
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM workspaces WHERE id = ?1)",
                    [&workspace_id],
                    |row| row.get(0),
                )
                .map_err(|_| "Unable to delete the Workspace.".to_string())?;
            if !exists {
                return Err("The requested Workspace does not exist.".to_string());
            }
            let mut queryable_connection_ids = Self::data_sources_for(&connection, &workspace_id)?
                .iter()
                .filter_map(Self::queryable_connection_reference_id)
                .map(str::to_string)
                .collect::<Vec<_>>();
            queryable_connection_ids.sort();
            queryable_connection_ids.dedup();

            if workspace_count == 1 {
                connection
                    .execute("DELETE FROM workspaces WHERE id = ?1", [&workspace_id])
                    .map_err(|_| "Unable to delete the Workspace.".to_string())?;
                Self::cleanup_orphaned_queryable_connections(
                    &connection,
                    &queryable_connection_ids,
                )?;
                connection
                    .execute(
                        "DELETE FROM app_settings WHERE key IN ('selected_workspace_id', 'selected_tab_id')",
                        [],
                    )
                    .map_err(|_| "Unable to clear the selected Analysis Session.".to_string())?;
            } else {
                let selected_workspace_id = Self::setting(&connection, "selected_workspace_id")?
                    .ok_or_else(|| "No Workspace is selected.".to_string())?;
                let replacement_workspace_id: String = connection
                    .query_row(
                        "SELECT id FROM workspaces WHERE id != ?1 ORDER BY created_at, id LIMIT 1",
                        [&workspace_id],
                        |row| row.get(0),
                    )
                    .map_err(|_| "Unable to select a replacement Workspace.".to_string())?;
                let replacement_tab_id: Option<String> = connection
                    .query_row(
                        "SELECT id FROM analysis_tabs WHERE workspace_id = ?1 ORDER BY position, id LIMIT 1",
                        [&replacement_workspace_id],
                        |row| row.get(0),
                    )
                    .optional()
                    .map_err(|_| "Unable to select a replacement Analysis Tab.".to_string())?;
                connection
                    .execute("DELETE FROM workspaces WHERE id = ?1", [&workspace_id])
                    .map_err(|_| "Unable to delete the Workspace.".to_string())?;
                Self::cleanup_orphaned_queryable_connections(
                    &connection,
                    &queryable_connection_ids,
                )?;
                if selected_workspace_id == workspace_id {
                    Self::set_setting(
                        &connection,
                        "selected_workspace_id",
                        &replacement_workspace_id,
                    )?;
                    let remembered = Self::setting(
                        &connection,
                        &Self::selected_chat_setting_key(&replacement_workspace_id),
                    )?;
                    let replacement_tab_id = remembered
                        .filter(|id| {
                            connection
                                .query_row(
                                    "SELECT EXISTS(SELECT 1 FROM analysis_tabs WHERE id = ?1 AND workspace_id = ?2)",
                                    params![id, replacement_workspace_id],
                                    |row| row.get::<_, bool>(0),
                                )
                                .unwrap_or(false)
                        })
                        .or(replacement_tab_id);
                    if let Some(tab_id) = replacement_tab_id {
                        Self::remember_selected_chat(
                            &connection,
                            &replacement_workspace_id,
                            &tab_id,
                        )?;
                    } else {
                        Self::clear_selected_chat(&connection, &replacement_workspace_id)?;
                    }
                }
            }
            connection
                .execute(
                    "DELETE FROM app_settings WHERE key = ?1 OR key = ?2",
                    params![
                        Self::selected_chat_setting_key(&workspace_id),
                        Self::selected_data_source_setting_key(&workspace_id)
                    ],
                )
                .map_err(|_| "Unable to clear the deleted project's selection.".to_string())?;
        }
        // 대시보드 산출물은 SQLite 행이 아니라 파일 시스템 상태다.
        // cascade가 성공한 뒤 지운 프로젝트의 디렉터리를 지운다.
        self.cleanup_dashboard_workspace(&workspace_id)?;
        self.snapshot()
    }

    pub fn create_tab(&self, title: Option<String>) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let tab_count: i64 = connection
                .query_row(
                    "SELECT COALESCE(MAX(position), -1) + 1 FROM analysis_tabs WHERE workspace_id = ?1",
                    [&workspace_id],
                    |row| row.get(0),
                )
                .map_err(|_| "Unable to create an Analysis Tab.".to_string())?;
            // 이름 없이 만든 채팅은 기본 제목으로 시작하고, 첫 답이 저장되면 그 메시지로 제목이 바뀐다(name_untitled_chat).
            let title = title
                .filter(|title| !title.trim().is_empty())
                .map(Self::validated_tab_title)
                .transpose()?
                .unwrap_or_else(|| DEFAULT_TAB_TITLE.to_string());
            let tab_id = Uuid::new_v4().to_string();
            connection
                .execute(
                    "INSERT INTO analysis_tabs (id, workspace_id, title, position) VALUES (?1, ?2, ?3, ?4)",
                    params![tab_id, workspace_id, title, tab_count],
                )
                .map_err(|_| "Unable to create an Analysis Tab.".to_string())?;
            Self::remember_selected_chat(&connection, &workspace_id, &tab_id)?;
        }
        self.snapshot()
    }

    pub fn select_tab(&self, tab_id: String) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let exists: bool = connection
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM analysis_tabs WHERE id = ?1 AND workspace_id = ?2)",
                    params![tab_id, workspace_id],
                    |row| row.get(0),
                )
                .map_err(|_| "Unable to select the Analysis Tab.".to_string())?;
            if !exists {
                return Err(
                    "The requested Analysis Tab does not exist in this Workspace.".to_string(),
                );
            }
            Self::remember_selected_chat(&connection, &workspace_id, &tab_id)?;
        }
        self.snapshot()
    }

    pub fn close_tab(&self, tab_id: String) -> Result<WorkspaceState, String> {
        let deleted_workspace_id;
        {
            let mut guard = self.lock()?;
            let connection = guard
                .transaction()
                .map_err(|_| "Unable to delete the chat.".to_string())?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            deleted_workspace_id = workspace_id.clone();
            let selected_tab_id = Self::setting(&connection, "selected_tab_id")?;
            let tab_count: i64 = connection
                .query_row(
                    "SELECT COUNT(*) FROM analysis_tabs WHERE workspace_id = ?1",
                    [&workspace_id],
                    |row| row.get(0),
                )
                .map_err(|_| "Unable to close the Analysis Tab.".to_string())?;
            let deleted = connection
                .execute(
                    "DELETE FROM analysis_tabs WHERE id = ?1 AND workspace_id = ?2",
                    params![tab_id, workspace_id],
                )
                .map_err(|_| "Unable to close the Analysis Tab.".to_string())?;
            if deleted == 0 {
                return Err(
                    "The requested Analysis Tab does not exist in this Workspace.".to_string(),
                );
            }
            if tab_count == 1 {
                Self::clear_selected_chat(&connection, &workspace_id)?;
            } else if selected_tab_id.as_deref() == Some(tab_id.as_str()) {
                let next_tab_id: String = connection
                    .query_row(
                        "SELECT id FROM analysis_tabs WHERE workspace_id = ?1 ORDER BY position, id LIMIT 1",
                        [&workspace_id],
                        |row| row.get(0),
                    )
                    .map_err(|_| "Unable to select an Analysis Tab.".to_string())?;
                Self::remember_selected_chat(&connection, &workspace_id, &next_tab_id)?;
            }
            connection
                .commit()
                .map_err(|_| "Unable to save the chat deletion.".to_string())?;
        }
        self.cleanup_dashboard_tab(&deleted_workspace_id, &tab_id)?;
        self.snapshot()
    }

    pub fn rename_tab(&self, tab_id: String, title: String) -> Result<WorkspaceState, String> {
        let title = Self::validated_tab_title(title)?;
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let updated = connection
                .execute(
                    "UPDATE analysis_tabs SET title = ?1 WHERE id = ?2 AND workspace_id = ?3",
                    params![title, tab_id, workspace_id],
                )
                .map_err(|_| "Unable to rename the Analysis Tab.".to_string())?;
            if updated == 0 {
                return Err(
                    "The requested Analysis Tab does not exist in this Workspace.".to_string(),
                );
            }
        }
        self.snapshot()
    }

    /// 아직 이름이 없는 채팅(제목이 정확히 기본 제목 "New Chat"이고 저장된 답이 하나도 없음)이면 지금 제목을 돌려준다.
    /// 예전 기본 제목("New chat", "Chat 3")과 답이 있는 채팅은 사용자가 보던 이름이므로 건드리지 않는다.
    pub fn untitled_chat(&self, tab_id: &str) -> Result<Option<String>, String> {
        let connection = self.lock()?;
        let row: Option<(String, bool)> = connection
            .query_row(
                "SELECT title, EXISTS(SELECT 1 FROM analysis_runs WHERE tab_id = ?1) FROM analysis_tabs WHERE id = ?1",
                params![tab_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(|_| "Unable to read the chat title.".to_string())?;
        Ok(row.and_then(|(title, has_runs)| (!has_runs && Self::is_default_tab_title(&title)).then_some(title)))
    }

    /// 이름 없던 채팅의 제목을 첫 메시지로 바꾼다. 답이 저장됐고 `previous_title`이 그대로일 때만 바꾼다:
    /// 모든 질문이 실패했으면 이름을 붙이지 않고, 분석이 도는 동안 사용자가 이름을 바꿨으면 그 이름을 지킨다. 바꿨으면 true.
    pub fn name_untitled_chat(&self, tab_id: &str, previous_title: &str, message: &str) -> Result<bool, String> {
        let Some(title) = Self::title_from_message(message) else { return Ok(false) };
        let connection = self.lock()?;
        let updated = connection
            .execute(
                "UPDATE analysis_tabs SET title = ?1 WHERE id = ?2 AND title = ?3
                 AND EXISTS(SELECT 1 FROM analysis_runs WHERE tab_id = ?2)",
                params![title, tab_id, previous_title],
            )
            .map_err(|_| "Unable to rename the Analysis Tab.".to_string())?;
        Ok(updated > 0)
    }

    /// 분석 요청이 끝난 뒤 이름 없던 채팅(`untitled`, 실행 전에 본 제목)에 `message`로 제목을 붙이고 요청의 결과를 돌려준다.
    /// 답이 하나라도 저장됐으면 결과가 오류(여러 질문 중 일부 저장 뒤 취소 등)여도 제목을 붙이고 그 오류는 그대로 돌려준다.
    /// 제목 붙이기나 그 뒤 snapshot이 실패해도 요청의 결과는 바뀌지 않는다(보조 기능).
    pub fn title_chat_after_request(
        &self,
        tab_id: &str,
        untitled: Option<&str>,
        message: &str,
        outcome: Result<WorkspaceState, String>,
    ) -> Result<WorkspaceState, String> {
        let Some(previous) = untitled else { return outcome };
        if !self.name_untitled_chat(tab_id, previous, message).unwrap_or(false) {
            return outcome;
        }
        outcome.map(|state| self.snapshot().unwrap_or(state))
    }

    fn is_default_tab_title(title: &str) -> bool {
        title == DEFAULT_TAB_TITLE
    }

    /// 메시지의 공백을 한 칸으로 줄이고 앞 40자를 제목으로 쓴다(넘치면 "…"). 모델을 부르지 않는다.
    fn title_from_message(message: &str) -> Option<String> {
        const TITLE_CHARS: usize = 40;
        let words = message.split_whitespace().collect::<Vec<_>>().join(" ");
        if words.is_empty() {
            return None;
        }
        if words.chars().count() <= TITLE_CHARS {
            return Some(words);
        }
        let cut = words.chars().take(TITLE_CHARS).collect::<String>();
        Some(format!("{}…", cut.trim_end()))
    }

    pub fn reorder_tabs(
        &self,
        tab_id: String,
        before_tab_id: Option<String>,
    ) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let mut statement = connection
                .prepare(
                    "SELECT id FROM analysis_tabs WHERE workspace_id = ?1 ORDER BY position, id",
                )
                .map_err(|_| "Unable to reorder Analysis Tabs.".to_string())?;
            let mut tab_ids = statement
                .query_map([&workspace_id], |row| row.get::<_, String>(0))
                .map_err(|_| "Unable to reorder Analysis Tabs.".to_string())?
                .collect::<Result<Vec<_>, _>>()
                .map_err(|_| "Unable to reorder Analysis Tabs.".to_string())?;
            drop(statement);

            let dragged_index = tab_ids.iter().position(|id| *id == tab_id).ok_or_else(|| {
                "The requested Analysis Tab does not exist in this Workspace.".to_string()
            })?;
            if before_tab_id
                .as_ref()
                .is_some_and(|id| !tab_ids.iter().any(|tab_id| tab_id == id))
            {
                return Err(
                    "The destination Analysis Tab does not exist in this Workspace.".to_string(),
                );
            }
            if before_tab_id.as_ref() != Some(&tab_id) {
                let dragged_id = tab_ids.remove(dragged_index);
                let destination_index = before_tab_id
                    .as_ref()
                    .and_then(|before_id| tab_ids.iter().position(|id| id == before_id))
                    .unwrap_or(tab_ids.len());
                tab_ids.insert(destination_index, dragged_id);

                for (position, id) in tab_ids.iter().enumerate() {
                    connection
                        .execute(
                            "UPDATE analysis_tabs SET position = ?1 WHERE id = ?2 AND workspace_id = ?3",
                            params![position as i64, id, workspace_id],
                        )
                        .map_err(|_| "Unable to reorder Analysis Tabs.".to_string())?;
                }
            }
        }
        self.snapshot()
    }

    fn validated_name(name: String) -> Result<String, String> {
        let name = name.trim().to_string();
        if name.is_empty() || name.chars().count() > 80 {
            return Err("Workspace names must contain 1 to 80 characters.".to_string());
        }
        Ok(name)
    }

    fn validated_tab_title(title: String) -> Result<String, String> {
        let title = title.trim().to_string();
        if title.is_empty() || title.chars().count() > 80 {
            return Err("Analysis Tab names must contain 1 to 80 characters.".to_string());
        }
        Ok(title)
    }
}
