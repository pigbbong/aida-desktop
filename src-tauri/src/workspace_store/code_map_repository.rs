//! 작은 코드표에서 찾은 코드 대응을 사용자가 보고 확인하거나 거절한다(계획 W7 C4).
//!
//! 코드 대응은 연결할 때 sidecar가 작은 표를 통째로 읽어 데이터로 찾은 것이다(`metadata_draft.code_maps`,
//! `metadata_drafts.code_maps_json`). 결정은 따로 저장해(`code_map_decisions_json`) 초안을 다시 만들어도 남는다.
//! - 확인: 코드 컬럼(`from`)의 값 의미로 저장한다(이미 있는 값 의미가 이긴다). 분석에는 계속 보낸다.
//! - 거절: 분석에 보내지 않는다. 다시 찾아도 다시 쓰지 않는다.

use rusqlite::{params, Connection};
use serde_json::Value;

use crate::data_source::{ColumnMetadata, ColumnValueMeaning, SemanticMetadataOrigin};
use crate::{CodeMapDecision, SourceCodeMap, WorkspaceState};

use super::AppDatabase;

#[derive(serde::Deserialize, serde::Serialize)]
struct StoredDecision {
    from: String,
    to: String,
    decision: CodeMapDecision,
}

impl AppDatabase {
    /// 선택한 프로젝트 소스의 코드 대응과 결정. 코드표가 아니거나 아직 읽지 않았으면 빈 목록이다.
    pub fn source_code_maps(&self, source_id: String) -> Result<Vec<SourceCodeMap>, String> {
        let connection = self.lock()?;
        Self::selected_workspace_of_source(&connection, &source_id)?;
        Self::code_maps_with_decisions(&connection, &source_id)
    }

    /// 코드 대응 하나를 확인하거나 거절한다. 확인하면 코드 컬럼의 값 의미로도 저장한다.
    pub fn set_code_map_decision(&self, source_id: String, from: String, to: String, decision: CodeMapDecision) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            Self::selected_workspace_of_source(&connection, &source_id)?;
            let map = Self::code_maps_with_decisions(&connection, &source_id)?
                .into_iter()
                .find(|map| map.from == from && map.to == to)
                .ok_or_else(|| "This code mapping is not available for the Data Source.".to_string())?;
            let mut decisions = Self::stored_decisions(&connection, &source_id)?;
            decisions.retain(|item| !(item.from == from && item.to == to));
            decisions.push(StoredDecision { from: from.clone(), to: to.clone(), decision });
            let json = serde_json::to_string(&decisions).map_err(|_| "Unable to save the code mapping decision.".to_string())?;
            connection
                .execute("UPDATE metadata_drafts SET code_map_decisions_json = ?1 WHERE source_id = ?2", params![json, source_id])
                .map_err(|_| "Unable to save the code mapping decision.".to_string())?;
            if decision == CodeMapDecision::Confirmed {
                Self::add_value_meanings(&connection, &source_id, &map)?;
            }
        }
        self.snapshot()
    }

    /// 분석 요청에 싣는 코드 대응: 사용자가 거절한 것은 뺀다. 결정 표시는 싣지 않는다(sidecar 형식 그대로).
    pub(super) fn code_maps_for_analysis(connection: &Connection, source_id: &str) -> Result<Option<Value>, String> {
        let Some(Value::Array(maps)) = Self::code_maps(connection, source_id)? else {
            return Ok(None);
        };
        let decisions = Self::stored_decisions(connection, source_id)?;
        let rejected = |map: &Value| {
            decisions.iter().any(|item| {
                item.decision == CodeMapDecision::Rejected && map["from"].as_str() == Some(item.from.as_str()) && map["to"].as_str() == Some(item.to.as_str())
            })
        };
        Ok(Some(Value::Array(maps.into_iter().filter(|map| !rejected(map)).collect())))
    }

    fn code_maps_with_decisions(connection: &Connection, source_id: &str) -> Result<Vec<SourceCodeMap>, String> {
        let decisions = Self::stored_decisions(connection, source_id)?;
        let maps = match Self::code_maps(connection, source_id)? {
            Some(Value::Array(maps)) => maps,
            _ => return Ok(Vec::new()),
        };
        Ok(maps
            .iter()
            .filter_map(|map| {
                let from = map["from"].as_str()?.to_string();
                let to = map["to"].as_str()?.to_string();
                let values = map["values"]
                    .as_object()?
                    .iter()
                    .filter_map(|(code, value)| Some((code.clone(), value.as_str()?.to_string())))
                    .collect();
                let decision = decisions.iter().find(|item| item.from == from && item.to == to).map(|item| item.decision);
                Some(SourceCodeMap { from, to, values, decision })
            })
            .collect())
    }

    fn stored_decisions(connection: &Connection, source_id: &str) -> Result<Vec<StoredDecision>, String> {
        Ok(Self::draft_text(connection, source_id, "code_map_decisions_json")?.and_then(|text| serde_json::from_str(&text).ok()).unwrap_or_default())
    }

    /// 확인한 대응을 코드 컬럼의 값 의미로 더한다. 이미 뜻이 있는 코드는 그대로 둔다(사용자가 쓴 것이 이긴다).
    /// 사용자가 값 의미를 확인했으므로 그 컬럼의 출처는 "사용자"가 된다.
    fn add_value_meanings(connection: &Connection, source_id: &str, map: &SourceCodeMap) -> Result<(), String> {
        let workspace_id = Self::selected_workspace_of_source(connection, source_id)?;
        let source = Self::data_sources_for(connection, &workspace_id)?
            .into_iter()
            .find(|source| source.id == source_id)
            .ok_or_else(|| "The requested Data Source does not exist in this Workspace.".to_string())?;
        // 컬럼을 직접 편집하는 다른 저장과 같다: LINKED 전역 profile에 연결된 소스는 이 소스만 연결을 끊는다.
        // 끊지 않으면 새로고침이나 profile 갱신이 profile의 메타데이터로 확인한 값 의미를 덮는다.
        Self::detach_linked_global_metadata_before_edit(connection, &source)?;
        let fingerprint = Self::schema_fingerprint(&source);
        let mut metadata = source.column_metadata;
        let index = match metadata.iter().position(|item| item.field_name == map.from) {
            Some(index) => index,
            None => {
                metadata.push(ColumnMetadata {
                    field_name: map.from.clone(),
                    semantic_type: None,
                    unit: String::new(),
                    description: String::new(),
                    value_meanings: Vec::new(),
                    binding_role: None,
                    origin: SemanticMetadataOrigin::User,
                    structure_fingerprint: fingerprint,
                    is_stale: false,
                    rule: String::new(),
                    stored_as: String::new(),
                    time_zone: String::new(),
                    reference: None,
                });
                metadata.len() - 1
            }
        };
        let column = &mut metadata[index];
        for (code, value) in &map.values {
            if !column.value_meanings.iter().any(|item| &item.value == code) {
                column.value_meanings.push(ColumnValueMeaning { value: code.clone(), meaning: value.clone() });
            }
        }
        column.origin = SemanticMetadataOrigin::User;
        let json = serde_json::to_string(&metadata).map_err(|_| "Unable to save column metadata.".to_string())?;
        connection
            .execute("UPDATE data_sources SET column_metadata_json = ?1 WHERE id = ?2", params![json, source_id])
            .map_err(|_| "Unable to save column metadata.".to_string())?;
        Ok(())
    }
}
