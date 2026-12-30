use crate::data_source::{ColumnMetadata, DataSource, GlobalMetadataBindingMode, SourceSchema};
use crate::{
    GlobalMetadataApplyMode, GlobalMetadataProfile, GlobalMetadataProfileCompatibility,
    GlobalMetadataSettings, WorkspaceState,
};
use rusqlite::{params, Connection, OptionalExtension};
use uuid::Uuid;

use super::AppDatabase;

const APPLY_MODE_SETTING: &str = "global_metadata_apply_mode";
const BINDING_MODE_SETTING: &str = "global_metadata_binding_mode";

impl AppDatabase {
    /// 전역 profile은 정확한 필드 이름과 데이터 타입의 완전한 집합에만
    /// 맞는다. 정렬하므로 소스 필드 순서는 상관없지만 부분적이거나
    /// 휴리스틱한 대응은 허용하지 않는다.
    pub(super) fn global_schema_signature(schema: &SourceSchema) -> String {
        let mut fields = schema
            .fields
            .iter()
            .map(|field| (field.name.as_str(), field.data_type.as_str()))
            .collect::<Vec<_>>();
        fields.sort_unstable();
        serde_json::to_string(&fields)
            .expect("serializing string-only global schema signatures cannot fail")
    }

    pub(super) fn global_metadata_settings_for(
        connection: &Connection,
    ) -> Result<GlobalMetadataSettings, String> {
        let apply_mode = match Self::setting(connection, APPLY_MODE_SETTING)?.as_deref() {
            Some("AUTO") => GlobalMetadataApplyMode::Auto,
            _ => GlobalMetadataApplyMode::Manual,
        };
        let binding_mode = match Self::setting(connection, BINDING_MODE_SETTING)?.as_deref() {
            Some("COPIED") => GlobalMetadataBindingMode::Copied,
            _ => GlobalMetadataBindingMode::Linked,
        };
        Self::set_setting(
            connection,
            APPLY_MODE_SETTING,
            match apply_mode {
                GlobalMetadataApplyMode::Auto => "AUTO",
                GlobalMetadataApplyMode::Manual => "MANUAL",
            },
        )?;
        Self::set_setting(
            connection,
            BINDING_MODE_SETTING,
            match binding_mode {
                GlobalMetadataBindingMode::Linked => "LINKED",
                GlobalMetadataBindingMode::Copied => "COPIED",
            },
        )?;
        Ok(GlobalMetadataSettings {
            apply_mode,
            binding_mode,
        })
    }

    /// 앱 전체 메타데이터 묶음과, 손상돼 읽지 못한 묶음.
    pub(super) fn global_metadata_profiles_for(
        connection: &Connection,
    ) -> Result<(Vec<GlobalMetadataProfile>, Vec<crate::UnreadableRecord>), String> {
        let failure = |_| "Unable to load global metadata profiles.".to_string();
        let rows = connection
            .prepare(
                "SELECT id, name, schema_signature, schema_json, column_metadata_json, created_at, updated_at
                 FROM global_metadata_profiles ORDER BY name, id",
            )
            .map_err(failure)?
            .query_map([], |row| {
                let profile = (|| {
                    Some(GlobalMetadataProfile {
                        id: row.get(0).ok()?,
                        name: row.get(1).ok()?,
                        schema_signature: row.get(2).ok()?,
                        schema: super::saved_json(row, 3)?,
                        column_metadata: super::saved_json(row, 4)?,
                        created_at: row.get(5).ok()?,
                        updated_at: row.get(6).ok()?,
                    })
                })();
                super::state_repository::profile_row(row, 1, profile)
            })
            .map_err(failure)?
            .collect::<Result<Vec<_>, _>>()
            .map_err(failure)?;
        Ok(super::split_unreadable(rows))
    }

    fn global_metadata_profile_for_id(
        connection: &Connection,
        profile_id: &str,
    ) -> Result<GlobalMetadataProfile, String> {
        let profile = connection
            .query_row(
                "SELECT id, name, schema_signature, schema_json, column_metadata_json, created_at, updated_at
                 FROM global_metadata_profiles WHERE id = ?1",
                [profile_id],
                |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, String>(2)?,
                        row.get::<_, String>(3)?,
                        row.get::<_, String>(4)?,
                        row.get::<_, String>(5)?,
                        row.get::<_, String>(6)?,
                    ))
                },
            )
            .optional()
            .map_err(|_| "Unable to load the global metadata profile.".to_string())?
            .ok_or_else(|| "The selected global metadata profile does not exist.".to_string())?;
        Ok(GlobalMetadataProfile {
            id: profile.0,
            name: profile.1,
            schema_signature: profile.2,
            schema: serde_json::from_str(&profile.3)
                .map_err(|_| "Unable to load global metadata profile schema.".to_string())?,
            column_metadata: serde_json::from_str(&profile.4).map_err(|_| {
                "Unable to load global metadata profile column metadata.".to_string()
            })?,
            created_at: profile.5,
            updated_at: profile.6,
        })
    }

    fn global_metadata_profile_for_schema(
        connection: &Connection,
        schema: &SourceSchema,
    ) -> Result<Option<GlobalMetadataProfile>, String> {
        // 손상돼 읽지 못하는 묶음은 없는 것과 같다: 데이터 추가를 막지 않는다.
        let signature = Self::global_schema_signature(schema);
        let (profiles, _) = Self::global_metadata_profiles_for(connection)?;
        Ok(profiles.into_iter().find(|profile| profile.schema_signature == signature))
    }

    fn unreadable_profile_with_signature(connection: &Connection, signature: &str) -> Result<Option<String>, String> {
        let (_, unreadable) = Self::global_metadata_profiles_for(connection)?;
        let id = connection
            .query_row("SELECT id FROM global_metadata_profiles WHERE schema_signature = ?1", [signature], |row| row.get::<_, String>(0))
            .optional()
            .map_err(|_| "Unable to inspect global metadata profiles.".to_string())?;
        Ok(id.filter(|id| unreadable.iter().any(|record| record.id == *id)))
    }

    fn global_metadata_for_source(
        source: &DataSource,
        profile: &GlobalMetadataProfile,
    ) -> Vec<ColumnMetadata> {
        let fingerprint = Self::schema_fingerprint(source);
        profile
            .column_metadata
            .iter()
            .cloned()
            .map(|mut metadata| {
                metadata.structure_fingerprint = fingerprint.clone();
                metadata.is_stale = false;
                metadata
            })
            .collect()
    }

    fn apply_global_metadata_to_source(
        source: &mut DataSource,
        profile: &GlobalMetadataProfile,
        binding_mode: GlobalMetadataBindingMode,
    ) -> Result<(), String> {
        if Self::global_schema_signature(&source.schema) != profile.schema_signature {
            return Err(
                "This global metadata profile requires the exact same column names and data types. Column order may differ, but added, missing, or changed-type columns cannot use it."
                    .to_string(),
            );
        }
        source.column_metadata = Self::global_metadata_for_source(source, profile);
        source.global_metadata_profile_id = Some(profile.id.clone());
        source.global_metadata_binding = Some(binding_mode);
        Ok(())
    }

    pub(super) fn apply_global_metadata_on_source_add(
        connection: &Connection,
        source: &mut DataSource,
    ) -> Result<(), String> {
        let settings = Self::global_metadata_settings_for(connection)?;
        if settings.apply_mode != GlobalMetadataApplyMode::Auto {
            return Ok(());
        }
        if let Some(profile) = Self::global_metadata_profile_for_schema(connection, &source.schema)?
        {
            Self::apply_global_metadata_to_source(source, &profile, settings.binding_mode)?;
        }
        Ok(())
    }

    /// 새로 고침은 연결된 소스를 동기화하고, 복사한 snapshot은 schema 전체가
    /// 그대로일 때만 유지하며, 그 밖에는 연결을 지워서
    /// 바뀐 소스가 부분 메타데이터를 받지 않게 한다.
    pub(super) fn apply_global_metadata_on_refresh(
        connection: &Connection,
        previous: &DataSource,
        refreshed: &mut DataSource,
    ) -> Result<(), String> {
        let previous_signature = Self::global_schema_signature(&previous.schema);
        let refreshed_signature = Self::global_schema_signature(&refreshed.schema);
        let previous_binding = previous.global_metadata_binding.clone();
        if previous_binding == Some(GlobalMetadataBindingMode::Copied)
            && previous_signature == refreshed_signature
        {
            refreshed.global_metadata_profile_id = previous.global_metadata_profile_id.clone();
            refreshed.global_metadata_binding = previous_binding;
            return Ok(());
        }
        if previous_binding == Some(GlobalMetadataBindingMode::Linked) {
            if let Some(profile_id) = previous.global_metadata_profile_id.as_deref() {
                let (profiles, unreadable) = Self::global_metadata_profiles_for(connection)?;
                // 묶음을 읽지 못할 뿐이면 연결과 지금 설명을 그대로 둔다. 읽지 못한다고 사용자가 이은 것을 끊지 않는다.
                if previous_signature == refreshed_signature && unreadable.iter().any(|record| record.id == profile_id) {
                    refreshed.global_metadata_profile_id = previous.global_metadata_profile_id.clone();
                    refreshed.global_metadata_binding = previous_binding;
                    return Ok(());
                }
                if let Some(profile) = profiles.into_iter().find(|profile| profile.id == profile_id) {
                    if refreshed_signature == profile.schema_signature {
                        Self::apply_global_metadata_to_source(
                            refreshed,
                            &profile,
                            GlobalMetadataBindingMode::Linked,
                        )?;
                        return Ok(());
                    }
                }
            }
            refreshed.global_metadata_profile_id = None;
            refreshed.global_metadata_binding = None;
            return Ok(());
        }
        refreshed.global_metadata_profile_id = None;
        refreshed.global_metadata_binding = None;
        // 사용자가 쓴 컬럼 메타데이터가 있는 소스(직접 편집하거나 코드 대응을 확인해 연결을 끊은 소스 포함)는 새로고침으로
        // profile을 다시 자동 적용하지 않는다: 적용은 컬럼 메타데이터 전체를 profile의 것으로 바꾸므로 사용자 것이 사라진다.
        // 메타데이터가 없거나 AI 초안뿐인 소스는 전처럼 맞는 profile을 받는다.
        if previous.column_metadata.iter().any(|item| item.origin == crate::data_source::SemanticMetadataOrigin::User) {
            return Ok(());
        }
        Self::apply_global_metadata_on_source_add(connection, refreshed)
    }

    fn persist_global_metadata_for_source(
        connection: &Connection,
        source: &DataSource,
    ) -> Result<(), String> {
        let metadata_json = serde_json::to_string(&source.column_metadata)
            .map_err(|_| "Unable to save Data Source column metadata.".to_string())?;
        let binding = source
            .global_metadata_binding
            .as_ref()
            .map(|mode| match mode {
                GlobalMetadataBindingMode::Linked => "LINKED",
                GlobalMetadataBindingMode::Copied => "COPIED",
            });
        connection
            .execute(
                "UPDATE data_sources
                 SET column_metadata_json = ?1, global_metadata_profile_id = ?2, global_metadata_binding = ?3
                 WHERE id = ?4 AND workspace_id = ?5",
                params![
                    metadata_json,
                    source.global_metadata_profile_id,
                    binding,
                    source.id,
                    source.workspace_id
                ],
            )
            .map_err(|_| "Unable to save global metadata for the Data Source.".to_string())?;
        Ok(())
    }

    fn reapply_linked_global_profile(
        connection: &Connection,
        profile_id: &str,
    ) -> Result<(), String> {
        let profile = Self::global_metadata_profile_for_id(connection, profile_id)?;
        let workspace_ids = {
            let mut statement = connection
                .prepare("SELECT DISTINCT workspace_id FROM data_sources WHERE global_metadata_profile_id = ?1 AND global_metadata_binding = 'LINKED'")
                .map_err(|_| "Unable to inspect linked Data Sources.".to_string())?;
            let profiles = statement
                .query_map([profile_id], |row| row.get::<_, String>(0))
                .map_err(|_| "Unable to inspect linked Data Sources.".to_string())?
                .collect::<Result<Vec<_>, _>>()
                .map_err(|_| "Unable to inspect linked Data Sources.".to_string())?;
            profiles
        };
        for workspace_id in workspace_ids {
            let sources = Self::data_sources_for(connection, &workspace_id)?;
            for mut source in sources.into_iter().filter(|source| {
                source.global_metadata_profile_id.as_deref() == Some(profile_id)
                    && source.global_metadata_binding == Some(GlobalMetadataBindingMode::Linked)
            }) {
                if Self::global_schema_signature(&source.schema) == profile.schema_signature {
                    source.column_metadata = Self::global_metadata_for_source(&source, &profile);
                    Self::persist_global_metadata_for_source(connection, &source)?;
                } else {
                    connection
                        .execute(
                            "UPDATE data_sources SET global_metadata_profile_id = NULL, global_metadata_binding = NULL WHERE id = ?1 AND workspace_id = ?2",
                            params![source.id, source.workspace_id],
                        )
                        .map_err(|_| "Unable to detach a changed Data Source from its global metadata profile.".to_string())?;
                }
            }
        }
        Ok(())
    }

    fn auto_apply_global_metadata_to_existing_sources(
        connection: &Connection,
    ) -> Result<(), String> {
        let settings = Self::global_metadata_settings_for(connection)?;
        if settings.apply_mode != GlobalMetadataApplyMode::Auto {
            return Ok(());
        }
        let workspace_ids = {
            let mut statement = connection
                .prepare("SELECT id FROM workspaces ORDER BY id")
                .map_err(|_| "Unable to inspect Workspaces for global metadata.".to_string())?;
            let workspaces = statement
                .query_map([], |row| row.get::<_, String>(0))
                .map_err(|_| "Unable to inspect Workspaces for global metadata.".to_string())?
                .collect::<Result<Vec<_>, _>>()
                .map_err(|_| "Unable to inspect Workspaces for global metadata.".to_string())?;
            workspaces
        };
        for workspace_id in workspace_ids {
            for mut source in Self::data_sources_for(connection, &workspace_id)? {
                if source.global_metadata_binding.is_some() {
                    continue;
                }
                if let Some(profile) =
                    Self::global_metadata_profile_for_schema(connection, &source.schema)?
                {
                    Self::apply_global_metadata_to_source(
                        &mut source,
                        &profile,
                        settings.binding_mode,
                    )?;
                    Self::persist_global_metadata_for_source(connection, &source)?;
                }
            }
        }
        Ok(())
    }

    pub fn update_global_metadata_settings(
        &self,
        apply_mode: GlobalMetadataApplyMode,
        binding_mode: GlobalMetadataBindingMode,
    ) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            Self::set_setting(
                &connection,
                APPLY_MODE_SETTING,
                match apply_mode {
                    GlobalMetadataApplyMode::Auto => "AUTO",
                    GlobalMetadataApplyMode::Manual => "MANUAL",
                },
            )?;
            Self::set_setting(
                &connection,
                BINDING_MODE_SETTING,
                match binding_mode {
                    GlobalMetadataBindingMode::Linked => "LINKED",
                    GlobalMetadataBindingMode::Copied => "COPIED",
                },
            )?;
            Self::auto_apply_global_metadata_to_existing_sources(&connection)?;
        }
        self.snapshot()
    }

    pub fn global_metadata_profile_compatibility(
        &self,
        source_id: String,
        profile_id: String,
    ) -> Result<GlobalMetadataProfileCompatibility, String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?
            .ok_or_else(|| "No Workspace is selected.".to_string())?;
        let source = Self::data_sources_for(&connection, &workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| {
                "The requested Data Source does not exist in this Workspace.".to_string()
            })?;
        let profile = Self::global_metadata_profile_for_id(&connection, &profile_id)?;
        let compatible = Self::global_schema_signature(&source.schema) == profile.schema_signature;
        Ok(GlobalMetadataProfileCompatibility {
            source_id: source.id,
            global_metadata_profile_id: profile_id,
            exact_match: compatible,
            compatible,
        })
    }

    pub fn apply_global_metadata_profile(
        &self,
        source_id: String,
        profile_id: String,
    ) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let mut source = Self::data_sources_for(&connection, &workspace_id)?
                .into_iter()
                .find(|source| source.id == source_id)
                .ok_or_else(|| {
                    "The requested Data Source does not exist in this Workspace.".to_string()
                })?;
            let profile = Self::global_metadata_profile_for_id(&connection, &profile_id)?;
            let settings = Self::global_metadata_settings_for(&connection)?;
            Self::apply_global_metadata_to_source(&mut source, &profile, settings.binding_mode)?;
            Self::persist_global_metadata_for_source(&connection, &source)?;
        }
        self.snapshot()
    }

    pub fn save_global_metadata_profile(
        &self,
        source_id: String,
        name: String,
        profile_id: Option<String>,
    ) -> Result<WorkspaceState, String> {
        let name = name.trim().to_string();
        if name.is_empty() || name.len() > 120 {
            return Err(
                "Enter a global metadata profile name of up to 120 characters.".to_string(),
            );
        }
        {
            let connection = self.lock()?;
            let workspace_id = Self::setting(&connection, "selected_workspace_id")?
                .ok_or_else(|| "No Workspace is selected.".to_string())?;
            let source = Self::data_sources_for(&connection, &workspace_id)?
                .into_iter()
                .find(|source| source.id == source_id)
                .ok_or_else(|| {
                    "The requested Data Source does not exist in this Workspace.".to_string()
                })?;
            let schema_signature = Self::global_schema_signature(&source.schema);
            let schema_json = serde_json::to_string(&source.schema)
                .map_err(|_| "Unable to save global metadata profile schema.".to_string())?;
            let profile_metadata = source
                .column_metadata
                .iter()
                .filter(|metadata| !metadata.is_stale)
                .cloned()
                .collect::<Vec<_>>();
            let metadata_json = serde_json::to_string(&profile_metadata)
                .map_err(|_| "Unable to save global metadata profile metadata.".to_string())?;
            let creating_profile = profile_id.is_none();
            // 같은 구조의 묶음이 손상돼 읽을 수 없으면 거절하지 않고 그 묶음을 지금 저장하는 내용으로 바꾼다.
            let profile_id = match profile_id {
                Some(id) => Some(id),
                None => Self::unreadable_profile_with_signature(&connection, &schema_signature)?,
            };
            if let Some(profile_id) = profile_id.as_deref() {
                let existing_signature = connection
                    .query_row(
                        "SELECT schema_signature FROM global_metadata_profiles WHERE id = ?1",
                        [profile_id],
                        |row| row.get::<_, String>(0),
                    )
                    .optional()
                    .map_err(|_| "Unable to inspect the global metadata profile.".to_string())?
                    .ok_or_else(|| {
                        "The selected global metadata profile does not exist.".to_string()
                    })?;
                if existing_signature != schema_signature {
                    return Err("A global metadata profile can only be edited from an exactly matching schema.".to_string());
                }
                connection
                    .execute(
                        "UPDATE global_metadata_profiles
                         SET name = ?1, schema_json = ?2, column_metadata_json = ?3,
                             updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                         WHERE id = ?4",
                        params![name, schema_json, metadata_json, profile_id],
                    )
                    .map_err(|_| "Unable to update the global metadata profile.".to_string())?;
                // 모든 Workspace의 연결된 소스가 새 snapshot을 받는다.
                // 복사한 소스는 일부러 건드리지 않는다.
                Self::reapply_linked_global_profile(&connection, profile_id)?;
            } else {
                let duplicate = connection
                    .query_row(
                        "SELECT name FROM global_metadata_profiles WHERE schema_signature = ?1",
                        [&schema_signature],
                        |row| row.get::<_, String>(0),
                    )
                    .optional()
                    .map_err(|_| {
                        "Unable to inspect existing global metadata profiles.".to_string()
                    })?;
                if let Some(existing_name) = duplicate {
                    return Err(format!(
                        "This exact schema already has the global metadata profile '{existing_name}'. Edit or apply that profile instead of creating a duplicate."
                    ));
                }
                let new_profile_id = Uuid::new_v4().to_string();
                connection
                    .execute(
                        "INSERT INTO global_metadata_profiles (id, name, schema_signature, schema_json, column_metadata_json)
                         VALUES (?1, ?2, ?3, ?4, ?5)",
                        params![new_profile_id, name, schema_signature, schema_json, metadata_json],
                    )
                    .map_err(|_| "Unable to save the global metadata profile. An identical schema may already have a profile.".to_string())?;
            }
            // 새로 만든 profile은 그것을 만들 때 쓴 소스만이 아니라 모든 Workspace의
            // 연결되지 않은 기존 소스에 적용할 수 있다.
            // 기존 연결/복사 관계는 건드리지 않는다.
            if creating_profile {
                Self::auto_apply_global_metadata_to_existing_sources(&connection)?;
            }
        }
        self.snapshot()
    }

    /// 연결된 소스는 컬럼을 직접 편집하기 전에 연결을 끊어서, 나중의
    /// profile 편집이 사용자의 소스별 값을 몰래 덮어쓰지 못하게 한다.
    pub(super) fn detach_linked_global_metadata_before_edit(
        connection: &Connection,
        source: &DataSource,
    ) -> Result<(), String> {
        if source.global_metadata_binding != Some(GlobalMetadataBindingMode::Linked) {
            return Ok(());
        }
        connection
            .execute(
                "UPDATE data_sources SET global_metadata_profile_id = NULL, global_metadata_binding = NULL WHERE id = ?1 AND workspace_id = ?2",
                params![source.id, source.workspace_id],
            )
            .map_err(|_| "Unable to detach the Data Source from its linked global metadata profile.".to_string())?;
        Ok(())
    }
}
