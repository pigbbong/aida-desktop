//! 소스 개요와 아무도 설명하지 않은 컬럼 메타데이터의 AI 초안. 소스 구조마다 한 번 만든다.
//!
//! 데이터를 연결할 때(그리고 시작할 때나 프로젝트를 바꿀 때 아직 초안이 없는 소스에 대해), 구조에 아직
//! 초안이 없는 선택 프로젝트의 소스를 GPT 연결과 함께 batch로 sidecar(`draft-metadata`)에 백그라운드로
//! 보낸다. 초안은 메타데이터가 없는 컬럼만 채우고 `AI_DRAFT`로 저장한다. 사용자 메타데이터는
//! 덮어쓰지 않으며, 초안 컬럼을 편집하면 사용자 것이 된다. 개요는 따로 두고
//! 소스에 사용자 메모가 없을 때만 쓴다. 모든 소스는 값 종류가 적은 텍스트 필드의 저장값도
//! (저장된 그대로) 관찰하므로, 질문이 데이터를 볼 필요가 없다.
//! 모델 답이 실패하면 sidecar가 관찰을 유지한 채 반으로 나눠 한 번 더 묻고, 그래도 실패한 소스는 관찰과 이유
//! (`failure`)를 돌려준다. sidecar 요청 자체가 실패한 batch는 여기서 반으로 나눠 한 번 더 시도한다. 실패는 이유와
//! 함께 기록해서 같은 구조를 매번 다시 시도하지 않는다. 질문은 초안을 만들지 않는다.
//! 설정 "메타데이터 AI 초안"이 꺼져 있으면 모델을 부르지 않고 관찰만 한다. 그 구조를 초안을 만든 것으로 기록하지 않으므로,
//! 다시 켜면 설명이 없는 컬럼의 초안을 만든다.

use std::collections::VecDeque;

use rusqlite::{params, Connection, OptionalExtension};
use serde_json::Value;

use crate::data_source::{ColumnMetadata, ColumnValueMeaning, SemanticMetadataOrigin};

use super::AppDatabase;

/// 초안을 기다리는 소스: (id, 분석용 소스, 구조 fingerprint, 새로고침 횟수, 컬럼 수).
type DraftItem = (String, Value, String, i64, usize);

/// 초안 요청당 소스와 컬럼 수: 작은 테이블 여러 개가 GPT 호출 하나를 공유한다. 컬럼 수는 답이 출력 상한(sidecar
/// `LlmLimits.max_output_tokens`) 안에 들도록 잡는다: 넘으면 답이 잘려 호출을 버리고 나눠 다시 한다. 나뉜 묶음은 동시에 돈다.
pub(crate) const MAX_DRAFT_SOURCES_PER_CALL: usize = 5;
pub(crate) const MAX_DRAFT_FIELDS_PER_CALL: usize = 40;
const MAX_FAILURE_CHARACTERS: usize = 300;
/// `pending_metadata_drafts`가 소스에 대해 하는 일.
#[derive(Debug, PartialEq, Eq)]
enum DraftNeed {
    Draft,
    ObserveOnly,
    Current,
}

/// 초안이 쓰는 규칙(표시로 보통 빼는 행). 사람의 규칙은 더 길 수 있다.
const MAX_DRAFT_RULE_CHARACTERS: usize = 300;
const MAX_OVERVIEW_CHARACTERS: usize = 600;

/// `draft-metadata` 요청 하나와 그것이 초안을 만드는 소스, 각각 구조 fingerprint와 batch를 만들 때의
/// 새로고침 횟수(`observation_round`)와 함께. 저장할 때 횟수가 달라졌으면 데이터 범위를 쓰지 않는다.
#[derive(Clone, Debug)]
pub struct MetadataDraftBatch {
    pub request: Value,
    pub sources: Vec<(String, String, i64)>,
}

impl AppDatabase {
    /// 현재 구조에 초안이 없는 선택 프로젝트 소스의 batch(sidecar는 빠진 것만 모델에 묻는다:
    /// 설명 없는 컬럼, 사용자 메모가 없는 곳의 개요), 그리고 연결 시 관찰한 것(저장값, 컬럼 읽기,
    /// 코드 대응)을 유지하기 전에 초안을 만든 소스의 관찰 전용 batch(`draft_need`).
    /// 초안을 켰는데 모델 연결이 없으면 비어 있다. 초안을 끈 동안은 관찰 전용 batch뿐이라 모델 연결이 없어도 만든다.
    pub fn pending_metadata_drafts(&self) -> Result<Vec<MetadataDraftBatch>, String> {
        let connection = self.lock()?;
        let Some(workspace_id) = Self::setting(&connection, "selected_workspace_id")? else {
            return Ok(Vec::new());
        };
        let drafting = Self::metadata_ai_draft_for(&connection)?;
        // 초안을 끈 동안의 관찰은 모델을 부르지 않으므로, 연결된 모델을 찾지도 필요로 하지도 않는다.
        let llm = if drafting {
            #[cfg(target_os = "windows")]
            let llm = Self::llm_analysis_config(&connection).ok().flatten();
            #[cfg(not(target_os = "windows"))]
            let llm: Option<Value> = None;
            let Some(llm) = llm else { return Ok(Vec::new()) };
            llm
        } else {
            Value::Null
        };
        let language = Self::setting(&connection, "locale")?.unwrap_or_else(|| "ko".to_string());
        let mut pending: Vec<DraftItem> = Vec::new();
        let mut observe_only: Vec<DraftItem> = Vec::new();
        for source in Self::data_sources_for(&connection, &workspace_id)? {
            let fingerprint = Self::schema_fingerprint(&source);
            let need = Self::draft_need(&connection, &source.id, &fingerprint, drafting)?;
            if need == DraftNeed::Current {
                continue;
            }
            let Some(runtime) = Self::analysis_runtime_source(&connection, &source)? else { continue };
            let round = Self::observation_round(&connection, &source.id)?;
            let item = (source.id.clone(), runtime, fingerprint, round, source.schema.fields.len().max(1));
            if need == DraftNeed::ObserveOnly { observe_only.push(item) } else { pending.push(item) }
        }
        let mut batches = draft_batches(pending, &llm, &language, false);
        batches.extend(draft_batches(observe_only, &llm, &language, true));
        Ok(batches)
    }

    /// 소스에 필요한 것: 새 구조면 초안. 전에 초안을 만든 구조면, 연결 시 관찰한 것이 빠졌을 때
    /// 관찰(저장값, 컬럼 읽기, 코드 대응: 코드 대응을 유지하기 전에 관찰한 소스는 그 값이 NULL이라
    /// 한 번 더 관찰한다. 대응이 없는 관찰은 []를 저장해서 반복하지 않는다).
    /// 그 밖에는 없음. 초안을 끈 동안(`drafting`이 false) 새 구조는 초안 대신 관찰만 하며, 관찰을 마친 구조
    /// (`observed_fingerprint`)는 다시 관찰하지 않는다.
    fn draft_need(connection: &Connection, source_id: &str, fingerprint: &str, drafting: bool) -> Result<DraftNeed, String> {
        if Self::drafted_fingerprint(connection, source_id)?.as_deref() != Some(fingerprint) {
            if drafting {
                return Ok(DraftNeed::Draft);
            }
            if Self::observed_fingerprint(connection, source_id)?.as_deref() != Some(fingerprint) {
                return Ok(DraftNeed::ObserveOnly);
            }
        }
        let observed = Self::has_observed_values(connection, source_id)?
            && Self::observed_columns(connection, source_id)?.is_some()
            && Self::observed_time_ranges(connection, source_id)?.is_some()
            && Self::code_maps(connection, source_id)?.is_some();
        Ok(if observed { DraftNeed::Current } else { DraftNeed::ObserveOnly })
    }

    /// 소스의 초안을 저장한다: 아직 메타데이터가 없는 컬럼의 설명, 개요, 관찰한
    /// 값, 이 구조에 대한 시도(초안이 실패했을 때도 이유와 함께 저장해서 매번 다시
    /// 시도하지 않게 한다). 관찰 전용 초안은 관찰한 값과 관찰한 구조만 바꾼다(초안을 만든 구조로 기록하지 않는다). 데이터 범위는 관찰을 시작한 뒤 새로고침이
    /// 없었을 때(`round`가 지금 새로고침 횟수와 같을 때)만 쓴다: 늦게 끝난 앞선 관찰이 새로고침 전 범위로
    /// 비운 칸을 채우거나 새 관찰의 범위를 덮지 못한다.
    pub fn save_metadata_draft(
        &self,
        source_id: &str,
        fingerprint: &str,
        round: i64,
        draft: Option<&Value>,
        failure: Option<&str>,
        observe_only: bool,
    ) -> Result<(), String> {
        let connection = self.lock()?;
        let observed = draft
            .and_then(|value| value.get("observedValues"))
            .filter(|value| value.is_object())
            .map(Value::to_string);
        let observed_columns = draft
            .and_then(|value| value.get("observedColumns"))
            .filter(|value| value.is_object())
            .map(Value::to_string);
        // 시간 필드마다 데이터의 가장 이른 값과 늦은 값({field: [earliest, latest]}). 표 선택이 데이터 기간을 보고 고른다.
        let time_ranges = draft
            .and_then(|value| value.get("observedTimeRanges"))
            .filter(|value| value.is_object())
            .map(Value::to_string);
        // 작은 코드표의 코드 대응(code -> value). sidecar가 한 번 읽고, 질문이 컬럼과 맞춘다.
        let code_maps = draft.and_then(|value| value.get("codeMaps")).filter(|value| value.is_array()).map(Value::to_string);
        let failure = failure.map(|text| text.chars().take(MAX_FAILURE_CHARACTERS).collect::<String>());
        if observe_only {
            connection
                .execute(
                    // 초안을 끈 동안 처음 관찰하는 소스는 아직 행이 없다. 초안을 만든 구조는 비워 둔다.
                    "INSERT INTO metadata_drafts (source_id, structure_fingerprint, observed_values_json, observed_columns_json, code_maps_json,
                         observed_time_ranges_json, observed_fingerprint, failure)
                     SELECT id, '', ?1, ?4, ?5, ?6, CASE WHEN ?1 IS NULL THEN NULL ELSE ?8 END, ?2 FROM data_sources WHERE id = ?3
                     ON CONFLICT(source_id) DO UPDATE SET observed_values_json = COALESCE(?1, observed_values_json),
                     observed_columns_json = COALESCE(?4, observed_columns_json), code_maps_json = COALESCE(?5, code_maps_json),
                     observed_time_ranges_json = CASE WHEN observation_round = ?7
                         THEN COALESCE(?6, observed_time_ranges_json) ELSE observed_time_ranges_json END,
                     observed_fingerprint = CASE WHEN ?1 IS NULL THEN observed_fingerprint ELSE ?8 END,
                     failure = ?2",
                    params![observed, failure, source_id, observed_columns, code_maps, time_ranges, round, fingerprint],
                )
                .map_err(|_| "Unable to record the metadata draft.".to_string())?;
            return Ok(());
        }
        if let Some(columns) = draft.and_then(|value| value.get("columns")).and_then(Value::as_array) {
            let metadata_json: Option<String> = connection
                .query_row("SELECT column_metadata_json FROM data_sources WHERE id = ?1", params![source_id], |row| row.get(0))
                .optional()
                .map_err(|_| "Unable to read column metadata.".to_string())?;
            let Some(metadata_json) = metadata_json else { return Ok(()) };
            let mut metadata: Vec<ColumnMetadata> =
                serde_json::from_str(&metadata_json).map_err(|_| "Unable to read column metadata.".to_string())?;
            for column in columns {
                let Some(field_name) = column.get("fieldName").and_then(Value::as_str) else { continue };
                if metadata.iter().any(|item| item.field_name == field_name) {
                    continue; // 사람이(또는 이전 초안이) 쓴 것은 대체하지 않는다
                }
                let description = column.get("description").and_then(Value::as_str).unwrap_or("").chars().take(2_000).collect::<String>();
                let value_meanings = column
                    .get("valueMeanings")
                    .and_then(Value::as_array)
                    .map(|items| {
                        items
                            .iter()
                            .filter_map(|item| {
                                let value = item.get("value")?.as_str()?.trim();
                                let meaning = item.get("meaning")?.as_str()?.trim();
                                (!value.is_empty() && !meaning.is_empty() && value.len() <= 256 && meaning.len() <= 2_000)
                                    .then(|| ColumnValueMeaning { value: value.to_string(), meaning: meaning.to_string() })
                            })
                            .take(100)
                            .collect::<Vec<_>>()
                    })
                    .unwrap_or_default();
                // 초안이 쓸 수 있는 유일한 규칙: 표시로 보통 빼는 행(test, deleted, sample).
                let rule = column.get("rule").and_then(Value::as_str).unwrap_or("").trim().chars().take(MAX_DRAFT_RULE_CHARACTERS).collect::<String>();
                if description.trim().is_empty() && value_meanings.is_empty() && rule.is_empty() {
                    continue;
                }
                metadata.push(ColumnMetadata {
                    field_name: field_name.to_string(),
                    semantic_type: None,
                    unit: String::new(),
                    description: description.trim().to_string(),
                    value_meanings,
                    binding_role: None,
                    origin: SemanticMetadataOrigin::AiDraft,
                    structure_fingerprint: fingerprint.to_string(),
                    is_stale: false,
                    rule,
                    stored_as: String::new(),
                    time_zone: String::new(),
                    reference: None,
                });
            }
            let json = serde_json::to_string(&metadata).map_err(|_| "Unable to save column metadata.".to_string())?;
            connection
                .execute("UPDATE data_sources SET column_metadata_json = ?1 WHERE id = ?2", params![json, source_id])
                .map_err(|_| "Unable to save column metadata.".to_string())?;
        }
        let overview = draft
            .and_then(|value| value.get("overview"))
            .and_then(Value::as_str)
            .map(|text| text.trim().chars().take(MAX_OVERVIEW_CHARACTERS).collect::<String>())
            .filter(|text| !text.is_empty());
        connection
            .execute(
                "INSERT INTO metadata_drafts (source_id, structure_fingerprint, overview, observed_values_json, observed_columns_json, code_maps_json,
                 observed_time_ranges_json, failure, drafted_at)
                 VALUES (?1, ?2, ?3, ?4, ?6, ?7, ?8, ?5, CURRENT_TIMESTAMP)
                 ON CONFLICT(source_id) DO UPDATE SET structure_fingerprint = excluded.structure_fingerprint, overview = excluded.overview,
                 observed_values_json = excluded.observed_values_json, observed_columns_json = excluded.observed_columns_json,
                 code_maps_json = excluded.code_maps_json,
                 observed_time_ranges_json = CASE WHEN metadata_drafts.observation_round = ?9
                     THEN excluded.observed_time_ranges_json ELSE metadata_drafts.observed_time_ranges_json END,
                 failure = excluded.failure, drafted_at = CURRENT_TIMESTAMP",
                params![source_id, fingerprint, overview, observed, failure, observed_columns, code_maps, time_ranges, round],
            )
            .map_err(|_| "Unable to record the metadata draft.".to_string())?;
        Ok(())
    }

    /// batch마다 차례로 초안을 만들고 GPT 사용량을 기록한다. 실패한 batch는 반으로 나눠 각각
    /// 한 번 시도한다. 그래도 실패하면 이유와 함께 기록한다. 취소된 작업은 여기서 취소 오류로
    /// 멈추고 초안 중인 batch에 대해 아무것도 기록하지 않으므로, 다음에 다시 초안을 만든다.
    pub async fn run_metadata_drafts<F, Fut>(
        &self,
        pending: Vec<MetadataDraftBatch>,
        operation_id: &str,
        cancellation: &crate::sidecar::AnalysisCancellationRegistry,
        mut draft: F,
        mut drafted_sources: impl FnMut(usize),
    ) -> Result<(), String>
    where
        F: FnMut(Value) -> Fut,
        Fut: std::future::Future<Output = Result<Value, String>>,
    {
        let mut queue: VecDeque<(MetadataDraftBatch, bool)> = pending.into_iter().map(|batch| (batch, true)).collect();
        while let Some((batch, may_split)) = queue.pop_front() {
            let observing = batch.request.get("observeOnly").and_then(Value::as_bool) == Some(true);
            // 도는 중에 초안을 끄면 남은 batch는 모델에 보내지 않는다. 관찰은 다음 확인이 한다.
            if !observing && !self.metadata_ai_draft()? {
                drafted_sources(batch.sources.len());
                continue;
            }
            let drafted = draft(batch.request.clone()).await;
            if cancellation.take_cancellation(operation_id) {
                cancellation.discard(operation_id);
                return Err(crate::sidecar::ANALYSIS_CANCELED.to_string());
            }
            // 모델이 답하는 동안 껐으면 그 답의 설명은 쓰지 않고 관찰만 남긴다.
            let observe_only = observing || !self.metadata_ai_draft()?;
            let drafts = drafted.as_ref().ok().and_then(|value| value.get("drafts")).and_then(Value::as_array);
            if drafts.is_none() && may_split && batch.sources.len() > 1 {
                let (first, second) = split_batch(&batch);
                queue.push_front((second, false));
                queue.push_front((first, false));
                continue;
            }
            let failure = match (&drafted, drafts) {
                (Err(error), _) => Some(error.clone()),
                (Ok(_), None) => Some("The draft answer had no drafts.".to_string()),
                _ => None,
            };
            for (source_id, fingerprint, round) in &batch.sources {
                let draft = drafts.and_then(|items| items.iter().find(|item| item.get("sourceId").and_then(Value::as_str) == Some(source_id.as_str())));
                // 모델 답만 실패한 소스는 관찰을 담은 초안과 함께 이유가 온다: 관찰은 저장하므로 다시 읽지 않는다.
                let failure = failure.as_deref().or_else(|| draft.and_then(|item| item.get("failure")).and_then(Value::as_str));
                self.save_metadata_draft(source_id, fingerprint, *round, draft, failure, observe_only)?;
            }
            if let Some(planning) = drafted.as_ref().ok().and_then(|value| value.get("planning")) {
                self.record_metadata_draft_usage(planning)?;
            }
            if !observing {
                drafted_sources(batch.sources.len());
            }
        }
        Ok(())
    }

    /// 소스의 AI 초안 컬럼을 모두 사용자 메타데이터로 유지한다(사용자가 초안을 마음에 들어 함).
    /// 사람이 쓴 컬럼은 그대로이며, 다른 것은 초안을 만들거나 어디에도 보내지 않는다.
    pub fn accept_metadata_drafts(&self, source_id: String) -> Result<crate::WorkspaceState, String> {
        {
            let connection = self.lock()?;
            Self::selected_workspace_of_source(&connection, &source_id)?;
            let metadata_json: String = connection
                .query_row("SELECT column_metadata_json FROM data_sources WHERE id = ?1", params![source_id], |row| row.get(0))
                .map_err(|_| "Unable to read column metadata.".to_string())?;
            let mut metadata: Vec<ColumnMetadata> =
                serde_json::from_str(&metadata_json).map_err(|_| "Unable to read column metadata.".to_string())?;
            for item in metadata.iter_mut().filter(|item| item.origin == SemanticMetadataOrigin::AiDraft) {
                item.origin = SemanticMetadataOrigin::User;
            }
            let json = serde_json::to_string(&metadata).map_err(|_| "Unable to save column metadata.".to_string())?;
            connection
                .execute("UPDATE data_sources SET column_metadata_json = ?1 WHERE id = ?2", params![json, source_id])
                .map_err(|_| "Unable to save column metadata.".to_string())?;
        }
        self.snapshot()
    }

    /// 소스의 초안 행에서 글 칸 하나. 행이 없거나, 비었거나, 저장된 글이 깨져 읽을 수 없으면 None: 관찰한 적이 없는 것과 같이 다룬다
    /// (다음 관찰이 다시 채운다). 이 칸 하나가 프로젝트 전체를 열지 못하게 하지 않는다.
    pub(super) fn draft_text(connection: &Connection, source_id: &str, column: &'static str) -> Result<Option<String>, String> {
        connection
            .query_row(&format!("SELECT {column} FROM metadata_drafts WHERE source_id = ?1"), params![source_id], |row| Ok(row.get(0).ok().flatten()))
            .optional()
            .map(Option::flatten)
            .map_err(|_| "Unable to read metadata drafts.".to_string())
    }

    /// 연결 시 관찰한 소스의 저장값(`{field: [value, ...]}`). 있으면.
    pub(super) fn observed_values(connection: &Connection, source_id: &str) -> Result<Option<Value>, String> {
        Ok(Self::draft_text(connection, source_id, "observed_values_json")?.and_then(|text| serde_json::from_str::<Value>(&text).ok()).filter(Value::is_object))
    }

    /// 연결 시 관찰한 소스 컬럼이 읽히는 방식(`{field: {type?, storedAs?}}`). 있으면.
    pub(super) fn code_maps(connection: &Connection, source_id: &str) -> Result<Option<Value>, String> {
        Ok(Self::draft_text(connection, source_id, "code_maps_json")?.and_then(|text| serde_json::from_str(&text).ok()))
    }

    /// 연결·새로고침 때 관찰한 시간 필드의 데이터 범위({field: [earliest, latest]}). 관찰하지 않았으면(이 칸 이전의 관찰,
    /// 새로고침 뒤) None: 다음 초안 batch가 관찰만 다시 한다(`draft_need`).
    pub(super) fn observed_time_ranges(connection: &Connection, source_id: &str) -> Result<Option<Value>, String> {
        Ok(Self::draft_text(connection, source_id, "observed_time_ranges_json")?.and_then(|text| serde_json::from_str::<Value>(&text).ok()).filter(Value::is_object))
    }

    /// 새로고침한 소스의 데이터 범위를 낡은 것으로 둔다: 데이터가 늘었을 수 있으므로 다음 초안 batch가 관찰만 다시 한다.
    /// 다시 관찰하기 전까지 질문은 범위 없이 계획한다(이전 범위를 보이지 않는다). 새로고침 횟수를 1 올려 그 전에
    /// 시작한 관찰이 범위를 쓰지 못하게 한다. 아직 초안 행이 없으면(첫 초안 중) 횟수만 가진 행을 만든다: 구조
    /// fingerprint가 비어 있어 `draft_need`는 전처럼 초안을 만든다.
    pub(super) fn forget_observed_time_ranges(connection: &Connection, source_id: &str) -> Result<(), String> {
        connection
            .execute(
                "INSERT INTO metadata_drafts (source_id, structure_fingerprint, observation_round) VALUES (?1, '', 1)
                 ON CONFLICT(source_id) DO UPDATE SET observed_time_ranges_json = NULL, observation_round = observation_round + 1",
                params![source_id],
            )
            .map_err(|_| "Unable to record the metadata draft.".to_string())?;
        Ok(())
    }

    /// 소스의 새로고침 횟수(초안 행이 없으면 0). batch를 만들 때 기록해 저장할 때 비교한다.
    fn observation_round(connection: &Connection, source_id: &str) -> Result<i64, String> {
        connection
            .query_row("SELECT observation_round FROM metadata_drafts WHERE source_id = ?1", params![source_id], |row| row.get(0))
            .optional()
            .map(Option::unwrap_or_default)
            .map_err(|_| "Unable to read metadata drafts.".to_string())
    }

    pub(super) fn observed_columns(connection: &Connection, source_id: &str) -> Result<Option<Value>, String> {
        Ok(Self::draft_text(connection, source_id, "observed_columns_json")?.and_then(|text| serde_json::from_str::<Value>(&text).ok()).filter(Value::is_object))
    }

    fn has_observed_values(connection: &Connection, source_id: &str) -> Result<bool, String> {
        Ok(Self::observed_values(connection, source_id)?.is_some())
    }

    /// 소스의 현재 구조에 대해 만든 개요. 있으면.
    pub(super) fn draft_overview(connection: &Connection, source_id: &str) -> Result<Option<String>, String> {
        Self::draft_text(connection, source_id, "overview")
    }

    fn record_metadata_draft_usage(&self, planning: &Value) -> Result<(), String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?;
        Self::insert_llm_usage(&connection, workspace_id.as_deref(), None, planning, "METADATA_DRAFT", None)
    }

    fn metadata_ai_draft(&self) -> Result<bool, String> {
        let connection = self.lock()?;
        Self::metadata_ai_draft_for(&connection)
    }

    /// 초안을 끈 동안 마지막으로 관찰한 구조.
    fn observed_fingerprint(connection: &Connection, source_id: &str) -> Result<Option<String>, String> {
        Self::draft_text(connection, source_id, "observed_fingerprint")
    }

    fn drafted_fingerprint(connection: &Connection, source_id: &str) -> Result<Option<String>, String> {
        Self::draft_text(connection, source_id, "structure_fingerprint")
    }
}

/// 실패한 batch의 두 절반, 각각 자기 요청.
fn split_batch(batch: &MetadataDraftBatch) -> (MetadataDraftBatch, MetadataDraftBatch) {
    let middle = batch.sources.len() / 2;
    let runtime = batch.request.get("sources").and_then(Value::as_array).cloned().unwrap_or_default();
    let half = |range: std::ops::Range<usize>| {
        let mut request = batch.request.clone();
        request["sources"] = Value::Array(runtime.get(range.clone()).map(<[Value]>::to_vec).unwrap_or_default());
        MetadataDraftBatch { request, sources: batch.sources[range].to_vec() }
    };
    (half(0..middle), half(middle..batch.sources.len()))
}

/// 소스를 최대 MAX_DRAFT_SOURCES_PER_CALL개, 그리고 소스 하나가 혼자 더 넓지 않으면
/// MAX_DRAFT_FIELDS_PER_CALL개 컬럼의 요청으로 묶는다. ``observe_only`` 요청은 저장값만 관찰한다.
fn draft_batches(pending: Vec<DraftItem>, llm: &Value, language: &str, observe_only: bool) -> Vec<MetadataDraftBatch> {
    let mut groups: Vec<Vec<DraftItem>> = Vec::new();
    for item in pending {
        let fits = groups.last().is_some_and(|group| {
            group.len() < MAX_DRAFT_SOURCES_PER_CALL && group.iter().map(|entry| entry.4).sum::<usize>() + item.4 <= MAX_DRAFT_FIELDS_PER_CALL
        });
        if fits {
            groups.last_mut().expect("a group exists").push(item);
        } else {
            groups.push(vec![item]);
        }
    }
    groups
        .into_iter()
        .map(|group| {
            let mut request = serde_json::json!({
                "language": language, "observeOnly": observe_only,
                "sources": group.iter().map(|(_, runtime, _, _, _)| runtime.clone()).collect::<Vec<_>>(),
            });
            // 관찰은 모델을 부르지 않으므로 API key를 보내지 않는다.
            if !observe_only {
                request["llm"] = llm.clone();
            }
            MetadataDraftBatch { request, sources: group.into_iter().map(|(id, _, fingerprint, round, _)| (id, fingerprint, round)).collect() }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    #[test]
    fn cancelling_during_a_draft_ends_the_run_and_records_nothing_for_that_batch() {
        // 리뷰 DRAFT-01: 초안이 도는 동안 온 취소는 그 뒤의 초안을 멈춘다.
        let root = std::env::temp_dir().join(format!("aida-metadata-draft-cancel-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Wash".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let mut ids = Vec::new();
        for name in ["a.csv", "b.csv"] {
            let csv = root.join(name);
            std::fs::write(&csv, "site,member\nS1,Y\n").unwrap();
            let state = database
                .add_local_data_source_with_update_mode(csv.to_string_lossy().to_string(), crate::data_source::DataSourceUpdateMode::Auto)
                .unwrap();
            ids = state.data_sources.iter().map(|source| source.id.clone()).collect();
        }
        let registry = crate::sidecar::AnalysisCancellationRegistry::default();
        let pending: Vec<MetadataDraftBatch> = ids
            .iter()
            .map(|id| MetadataDraftBatch { request: serde_json::json!({}), sources: vec![(id.clone(), "fp".to_string(), 0)] })
            .collect();
        let mut calls = 0;
        let outcome = tauri::async_runtime::block_on(database.run_metadata_drafts(pending.clone(), "op-1", &registry, |_| {
            calls += 1;
            registry.cancel("op-1").unwrap(); // 첫 batch가 도는 동안 멈춤
            async { Err::<Value, String>("stopped".to_string()) }
        }, |_| {}));
        assert_eq!((outcome, calls), (Err(crate::sidecar::ANALYSIS_CANCELED.to_string()), 1), "the second batch is never drafted");
        {
            let connection = database.lock().unwrap();
            assert!(ids.iter().all(|id| AppDatabase::drafted_fingerprint(&connection, id).unwrap().is_none()), "nothing recorded: drafted again next time");
        }
        assert!(!registry.take_cancellation("op-1"), "the cancellation was consumed by this run");
        // 취소가 없으면 모든 소스의 초안을 만들고 기록하며, batch의 GPT 사용량을 유지한다.
        let outcome = tauri::async_runtime::block_on(database.run_metadata_drafts(pending, "op-2", &registry, |_| async {
            Ok::<Value, String>(serde_json::json!({"drafts": [], "planning": {"provider": "OPENAI", "model": "gpt-6-luna",
                "usage": {"calls": 1, "attempts": 1, "inputTokens": 900, "outputTokens": 120}}}))
        }, |_| {}));
        assert_eq!(outcome, Ok(()));
        let connection = database.lock().unwrap();
        assert!(ids.iter().all(|id| AppDatabase::drafted_fingerprint(&connection, id).unwrap().as_deref() == Some("fp")));
        let usage: Vec<(String, i64, Option<String>)> = connection
            .prepare("SELECT outcome, input_tokens, analysis_run_id FROM llm_usage_events ORDER BY rowid").unwrap()
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?))).unwrap()
            .collect::<Result<_, _>>().unwrap();
        assert_eq!(usage, vec![("METADATA_DRAFT".to_string(), 900, None), ("METADATA_DRAFT".to_string(), 900, None)], "one usage row per batch");
        drop(connection);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    use super::*;
    use crate::data_source::ColumnMetadataUpdate;
    use crate::WorkspaceAccessModel;
    use uuid::Uuid;

    #[test]
    fn an_analysis_during_drafting_sees_the_batches_already_saved_and_nothing_else() {
        // 초안 작성과 질문은 독립적이다: 질문은 그 순간 저장된 초안을 읽는다.
        let root = std::env::temp_dir().join(format!("aida-metadata-draft-during-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Wash".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let mut ids = Vec::new();
        for name in ["a.csv", "b.csv"] {
            let csv = root.join(name);
            std::fs::write(&csv, "site,member\nS1,Y\n").unwrap();
            let state = database
                .add_local_data_source_with_update_mode(csv.to_string_lossy().to_string(), crate::data_source::DataSourceUpdateMode::Auto)
                .unwrap();
            ids = state.data_sources.iter().map(|source| source.id.clone()).collect();
        }
        let described = |id: &str| {
            let connection = database.lock().unwrap();
            let workspace = AppDatabase::setting(&connection, "selected_workspace_id").unwrap().unwrap();
            let source = AppDatabase::data_sources_for(&connection, &workspace).unwrap().into_iter().find(|source| source.id == id).unwrap();
            let runtime = AppDatabase::analysis_runtime_source(&connection, &source).unwrap().unwrap();
            runtime["metadata"]["columnMetadata"].as_array().map(Vec::len).unwrap_or(0)
        };
        let pending: Vec<MetadataDraftBatch> = ids
            .iter()
            .map(|id| MetadataDraftBatch { request: serde_json::json!({"id": id}), sources: vec![(id.clone(), "fp".to_string(), 0)] })
            .collect();
        let registry = crate::sidecar::AnalysisCancellationRegistry::default();
        let mut seen = Vec::new();
        let outcome = tauri::async_runtime::block_on(database.run_metadata_drafts(pending, "op", &registry, |request| {
            // 이 batch의 초안을 아직 만드는 동안 지금 한 질문이 받을 것.
            seen.push((described(&ids[0]), described(&ids[1])));
            let id = request["id"].as_str().unwrap().to_string();
            async move {
                Ok::<Value, String>(serde_json::json!({"drafts": [{"sourceId": id, "overview": null,
                    "columns": [{"fieldName": "member", "description": "회원 여부", "valueMeanings": []}]}]}))
            }
        }, |_| {}));
        assert_eq!(outcome, Ok(()));
        assert_eq!(seen, vec![(0, 0), (1, 0)], "the first batch counts once saved; the second is not there yet");
        assert_eq!((described(&ids[0]), described(&ids[1])), (1, 1));
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_failed_batch_is_split_and_tried_once_more_and_what_still_fails_is_recorded_with_its_reason() {
        let root = std::env::temp_dir().join(format!("aida-metadata-draft-split-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Wash".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let mut ids = Vec::new();
        for name in ["a.csv", "b.csv", "c.csv"] {
            let csv = root.join(name);
            std::fs::write(&csv, "site,member\nS1,Y\n").unwrap();
            let state = database
                .add_local_data_source_with_update_mode(csv.to_string_lossy().to_string(), crate::data_source::DataSourceUpdateMode::Auto)
                .unwrap();
            ids = state.data_sources.iter().map(|source| source.id.clone()).collect();
        }
        let batch = MetadataDraftBatch {
            request: serde_json::json!({"sources": ids.iter().map(|id| serde_json::json!({"id": id})).collect::<Vec<_>>()}),
            sources: ids.iter().map(|id| (id.clone(), "fp".to_string(), 0)).collect(),
        };
        let registry = crate::sidecar::AnalysisCancellationRegistry::default();
        let mut sizes = Vec::new();
        let failing = ids[2].clone();
        let mut progress = Vec::new();
        let outcome = tauri::async_runtime::block_on(database.run_metadata_drafts(vec![batch], "op", &registry, |request| {
            let sources: Vec<String> = request["sources"].as_array().unwrap().iter().map(|item| item["id"].as_str().unwrap().to_string()).collect();
            sizes.push(sources.len());
            let fails = sources.len() > 1 && sources.contains(&failing) || sources == vec![failing.clone()];
            async move {
                if fails {
                    return Err::<Value, String>("The answer was incomplete.".to_string());
                }
                Ok(serde_json::json!({"drafts": sources.iter().map(|id| serde_json::json!({"sourceId": id, "overview": "개요",
                    "columns": [], "observedValues": {"member": ["Y"]}})).collect::<Vec<_>>()}))
            }
        }, |count| progress.push(count)));
        assert_eq!(outcome, Ok(()));
        assert_eq!(sizes, vec![3, 1, 2], "the whole batch, then its halves once each, never split again");
        assert_eq!(progress, vec![1, 2], "progress counts each source once, when its draft is saved or recorded as failed");
        let connection = database.lock().unwrap();
        let row = |id: &str| connection
            .query_row("SELECT overview, failure, observed_values_json FROM metadata_drafts WHERE source_id = ?1", params![id], |row| {
                Ok((row.get::<_, Option<String>>(0)?, row.get::<_, Option<String>>(1)?, row.get::<_, Option<String>>(2)?))
            })
            .unwrap();
        assert_eq!(row(&ids[0]), (Some("개요".to_string()), None, Some(r#"{"member":["Y"]}"#.to_string())));
        assert_eq!(row(&ids[2]), (None, Some("The answer was incomplete.".to_string()), None), "recorded with why it failed");
        drop(connection);
        // 관찰 전용 단계(전에 초안을 만든 구조)는 개요를 유지하고 관찰한 값을 채운다.
        database.save_metadata_draft(&ids[0], "fp", 0, Some(&serde_json::json!({"observedValues": {"site": ["S1"]}})), None, true).unwrap();
        let connection = database.lock().unwrap();
        assert_eq!(AppDatabase::draft_overview(&connection, &ids[0]).unwrap().as_deref(), Some("개요"));
        assert_eq!(AppDatabase::observed_values(&connection, &ids[0]).unwrap(), Some(serde_json::json!({"site": ["S1"]})));
        assert_eq!(AppDatabase::observed_columns(&connection, &ids[0]).unwrap(), None, "a draft from before columns were observed");
        drop(connection);
        // 다음 관찰이 컬럼을 채운다. 그것 없는 나중 단계는 있는 것을 유지한다.
        let fixture: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/observed-columns.json")).unwrap();
        let columns = fixture["observedColumns"].clone();
        database.save_metadata_draft(&ids[0], "fp", 0, Some(&serde_json::json!({"observedColumns": columns})), None, true).unwrap();
        database.save_metadata_draft(&ids[0], "fp", 0, Some(&serde_json::json!({"observedValues": {"site": ["S1"]}})), None, true).unwrap();
        let connection = database.lock().unwrap();
        assert_eq!(AppDatabase::observed_columns(&connection, &ids[0]).unwrap().as_ref(), Some(&columns));
        drop(connection);
        // 공유 fixture가 나열하는 모든 선택은 저장소가 받는 것이며, 상태가 관찰을 담는다.
        let choices = &fixture["storedAsChoices"];
        let mut expected: Vec<String> = vec![choices["automatic"].as_str().unwrap().to_string(), choices["asIs"].as_str().unwrap().to_string()];
        expected.extend(choices["formats"].as_array().unwrap().iter().map(|item| item.as_str().unwrap().to_string()));
        assert_eq!(expected, crate::data_source::STORED_AS_CHOICES);
        assert_eq!(database.snapshot().unwrap().observed_columns.get(&ids[0]), Some(&columns));
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_source_whose_model_answer_failed_keeps_its_observation_and_is_not_read_again() {
        // sidecar는 관찰을 마친 뒤 모델 답만 실패하면 관찰과 이유를 돌려준다: 묶음을 다시 보내지 않고, 다음에도 관찰하지 않는다.
        let contract: Value = serde_json::from_str(include_str!("../../../tests/fixtures/contracts/metadata-draft.json")).unwrap();
        assert_eq!(contract["maxResponseBytes"].as_u64(), Some(crate::sidecar::DRAFT_RESPONSE_MAX_BYTES as u64));
        let root = std::env::temp_dir().join(format!("aida-metadata-draft-failure-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Shop".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let mut ids = Vec::new();
        for name in ["orders.csv", "stores.csv"] {
            let csv = root.join(name);
            std::fs::write(&csv, "status,region\npaid,A\n").unwrap();
            let state = database
                .add_local_data_source_with_update_mode(csv.to_string_lossy().to_string(), crate::data_source::DataSourceUpdateMode::Auto)
                .unwrap();
            ids = state.data_sources.iter().map(|source| source.id.clone()).collect();
        }
        let mut response = contract["response"].clone();
        for (index, id) in ids.iter().enumerate() {
            response["drafts"][index]["sourceId"] = Value::String(id.clone());
        }
        let batch = MetadataDraftBatch { request: serde_json::json!({}), sources: ids.iter().map(|id| (id.clone(), "fp".to_string(), 0)).collect() };
        let registry = crate::sidecar::AnalysisCancellationRegistry::default();
        let mut calls = 0;
        let outcome = tauri::async_runtime::block_on(database.run_metadata_drafts(vec![batch], "op", &registry, |_| {
            calls += 1;
            let response = response.clone();
            async move { Ok::<Value, String>(response) }
        }, |_| {}));
        assert_eq!((outcome, calls), (Ok(()), 1), "the request is not sent again");
        let connection = database.lock().unwrap();
        let failure = |id: &str| connection
            .query_row("SELECT failure FROM metadata_drafts WHERE source_id = ?1", params![id], |row| row.get::<_, Option<String>>(0))
            .unwrap();
        assert_eq!((failure(&ids[0]), failure(&ids[1])), (None, response["drafts"][1]["failure"].as_str().map(str::to_string)));
        for (index, id) in ids.iter().enumerate() {
            assert_eq!(AppDatabase::observed_values(&connection, id).unwrap().as_ref(), Some(&response["drafts"][index]["observedValues"]));
            assert_eq!(AppDatabase::draft_need(&connection, id, "fp", true).unwrap(), DraftNeed::Current, "nothing is read again at the next start");
        }
        drop(connection);
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn sources_are_drafted_in_batches_bounded_by_sources_and_columns() {
        let llm = serde_json::json!({"provider": "OPENAI"});
        let item = |index: usize, fields: usize| (format!("s{index}"), serde_json::json!({"id": index}), "fp".to_string(), 0, fields);
        let batches = draft_batches((0..7).map(|index| item(index, 3)).collect(), &llm, "ko", false);
        assert_eq!(batches.iter().map(|batch| batch.sources.len()).collect::<Vec<_>>(), vec![MAX_DRAFT_SOURCES_PER_CALL, 2]);
        assert_eq!(batches[0].request["sources"].as_array().unwrap().len(), MAX_DRAFT_SOURCES_PER_CALL);
        assert_eq!(batches[0].request["observeOnly"], serde_json::json!(false));
        let wide = draft_batches(vec![item(0, 60), item(1, 60), item(2, 200)], &llm, "ko", true);
        assert_eq!(wide[0].request["observeOnly"], serde_json::json!(true));
        assert!(wide[0].request.get("llm").is_none() && batches[0].request["llm"] == llm, "only a request that asks the model carries its connection");
        assert_eq!(wide.iter().map(|batch| batch.sources.len()).collect::<Vec<_>>(), vec![1, 1, 1], "a wide source goes alone");
        let half = MAX_DRAFT_FIELDS_PER_CALL / 2;
        let tables = draft_batches((0..3).map(|index| item(index, half)).collect(), &llm, "ko", false);
        assert_eq!(tables.iter().map(|batch| batch.sources.len()).collect::<Vec<_>>(), vec![2, 1], "columns of one call stay within the bound");
    }

    #[test]
    fn a_draft_fills_only_undescribed_columns_keeps_its_overview_and_is_made_once_per_structure() {
        let root = std::env::temp_dir().join(format!("aida-metadata-draft-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("wash.csv");
        std::fs::write(&csv, "site,member,gross\nS1,Y,100\n").unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Wash".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database
            .add_local_data_source_with_update_mode(csv.to_string_lossy().to_string(), crate::data_source::DataSourceUpdateMode::Auto)
            .unwrap();
        let source_id = state.data_sources[0].id.clone();
        database
            .update_column_metadata(source_id.clone(), ColumnMetadataUpdate {
                field_name: "site".to_string(), semantic_type: None, unit: String::new(),
                description: "매장 코드(사람이 씀)".to_string(), value_meanings: Vec::new(), rule: String::new(), stored_as: String::new(), time_zone: String::new(),
                accept_draft: false,
            })
            .unwrap();
        let fingerprint = {
            let connection = database.lock().unwrap();
            let workspace = AppDatabase::setting(&connection, "selected_workspace_id").unwrap().unwrap();
            AppDatabase::schema_fingerprint(&AppDatabase::data_sources_for(&connection, &workspace).unwrap()[0])
        };
        let draft = serde_json::json!({"overview": "세차장 매장별 회원 매출", "observedValues": {"member": ["N", "Y"]}, "columns": [
            {"fieldName": "site", "description": "덮어쓰면 안 됨", "valueMeanings": []},
            {"fieldName": "member", "description": "회원 여부", "valueMeanings": [{"value": "Y", "meaning": "회원"}]},
        ]});
        database.save_metadata_draft(&source_id, &fingerprint, 0, Some(&draft), None, false).unwrap();
        drop(database);

        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let snapshot = reopened.snapshot().unwrap();
        assert_eq!(snapshot.observed_values.get(&source_id), Some(&serde_json::json!({"member": ["N", "Y"]})), "the editor sees the observed values");
        let source = snapshot.data_sources.into_iter().next().unwrap();
        let site = source.column_metadata.iter().find(|item| item.field_name == "site").unwrap();
        let member = source.column_metadata.iter().find(|item| item.field_name == "member").unwrap();
        assert_eq!((site.description.as_str(), &site.origin), ("매장 코드(사람이 씀)", &SemanticMetadataOrigin::User));
        assert_eq!((member.description.as_str(), &member.origin, member.value_meanings[0].meaning.as_str()), ("회원 여부", &SemanticMetadataOrigin::AiDraft, "회원"));
        // 이 구조에 대해 개요와 함께 기록됨: 다시 초안을 만들지 않으며, GPT 연결이 없으면 어차피 대기 중인 것이 없다.
        let connection = reopened.lock().unwrap();
        assert_eq!(AppDatabase::drafted_fingerprint(&connection, &source_id).unwrap().as_deref(), Some(fingerprint.as_str()));
        assert_eq!(AppDatabase::draft_overview(&connection, &source_id).unwrap().as_deref(), Some("세차장 매장별 회원 매출"));
        let source = AppDatabase::data_sources_for(&connection, &AppDatabase::setting(&connection, "selected_workspace_id").unwrap().unwrap()).unwrap().remove(0);
        let runtime = AppDatabase::analysis_runtime_source(&connection, &source).unwrap().unwrap();
        assert_eq!(runtime["metadata"]["draftOverview"].as_str(), Some("세차장 매장별 회원 매출"), "the overview reaches the analysis");
        assert_eq!(runtime["metadata"]["observedValues"], serde_json::json!({"member": ["N", "Y"]}), "so do the observed values");
        drop(connection);
        assert!(reopened.pending_metadata_drafts().unwrap().is_empty());
        // 초안을 유지하면 그 컬럼이 사용자 것이 된다. 사람이 쓴 컬럼은 쓴 그대로 남는다.
        let kept = reopened.accept_metadata_drafts(source_id.clone()).unwrap().data_sources.into_iter().next().unwrap();
        let member = kept.column_metadata.iter().find(|item| item.field_name == "member").unwrap();
        let site = kept.column_metadata.iter().find(|item| item.field_name == "site").unwrap();
        assert_eq!((&member.origin, member.description.as_str()), (&SemanticMetadataOrigin::User, "회원 여부"));
        assert_eq!((&site.origin, site.description.as_str()), (&SemanticMetadataOrigin::User, "매장 코드(사람이 씀)"));
        assert!(reopened.accept_metadata_drafts("missing".to_string()).is_err());
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }
}

/// M17 후속 3단계: 초안의 표시 규칙, 코드표의 코드 대응, 컬럼의 시간대는 유지되어
/// 분석에 닿는다(tests/fixtures/contracts/code-maps.json, column-time-zone.json, sidecar 테스트와 공유).
#[cfg(test)]
mod stage_three_tests {
    use super::*;
    use crate::data_source::ColumnMetadataUpdate;
    use crate::WorkspaceAccessModel;
    use uuid::Uuid;

    fn fixture(name: &str) -> Value {
        let text = match name {
            "code-maps" => include_str!("../../../tests/fixtures/contracts/code-maps.json"),
            "observed-time-ranges" => include_str!("../../../tests/fixtures/contracts/observed-time-ranges.json"),
            _ => include_str!("../../../tests/fixtures/contracts/column-time-zone.json"),
        };
        serde_json::from_str(text).unwrap()
    }

    fn database_with_csv(header_and_rows: &str) -> (std::path::PathBuf, AppDatabase, String) {
        let root = std::env::temp_dir().join(format!("aida-stage-three-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let csv = root.join("orders.csv");
        std::fs::write(&csv, header_and_rows).unwrap();
        let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        database.create_workspace("Shop".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
        let state = database
            .add_local_data_source_with_update_mode(csv.to_string_lossy().to_string(), crate::data_source::DataSourceUpdateMode::Auto)
            .unwrap();
        let source_id = state.data_sources[0].id.clone();
        (root, database, source_id)
    }

    fn runtime_metadata(database: &AppDatabase) -> Value {
        let connection = database.lock().unwrap();
        let workspace = AppDatabase::setting(&connection, "selected_workspace_id").unwrap().unwrap();
        let source = AppDatabase::data_sources_for(&connection, &workspace).unwrap().remove(0);
        AppDatabase::analysis_runtime_source(&connection, &source).unwrap().unwrap()["metadata"].clone()
    }

    #[test]
    fn a_flag_rule_and_code_maps_from_a_draft_are_kept_and_reach_the_analysis() {
        let (root, database, source_id) = database_with_csv("order_id,is_test,status\no1,false,D\n");
        let fingerprint = {
            let connection = database.lock().unwrap();
            let workspace = AppDatabase::setting(&connection, "selected_workspace_id").unwrap().unwrap();
            AppDatabase::schema_fingerprint(&AppDatabase::data_sources_for(&connection, &workspace).unwrap()[0])
        };
        let maps = fixture("code-maps")["codeMaps"].clone();
        let draft = serde_json::json!({"observedValues": {"status": ["D"]}, "codeMaps": maps, "columns": [
            {"fieldName": "is_test", "description": "", "valueMeanings": [], "rule": "  is_test가 true인 행은 테스트 데이터라 보통 집계에서 뺍니다.  "},
        ]});
        database.save_metadata_draft(&source_id, &fingerprint, 0, Some(&draft), None, false).unwrap();
        drop(database);

        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let source = reopened.snapshot().unwrap().data_sources.into_iter().next().unwrap();
        let flag = source.column_metadata.iter().find(|item| item.field_name == "is_test").unwrap();
        assert_eq!((flag.rule.as_str(), &flag.origin), ("is_test가 true인 행은 테스트 데이터라 보통 집계에서 뺍니다.", &SemanticMetadataOrigin::AiDraft));
        let metadata = runtime_metadata(&reopened);
        assert_eq!(metadata["codeMaps"], maps, "the code maps reach the analysis");
        // 관찰 자체가 대응을 가져오지 않으면 이전 대응을 유지한다.
        reopened.save_metadata_draft(&source_id, &fingerprint, 0, Some(&serde_json::json!({"observedValues": {"status": ["D"]}})), None, true).unwrap();
        assert_eq!(runtime_metadata(&reopened)["codeMaps"], maps);
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }

    /// 이전 버전이 초안을 만들고 관찰한 소스(migration 뒤 code_maps_json NULL)는
    /// 한 번 더 관찰하고, 그 대응이 분석에 닿으며, 다시 관찰하지 않고, 사람의
    /// 컬럼 메타데이터는 유지한다. 대응을 찾지 못한 관찰은 []를 저장하고 역시 반복하지 않는다.
    #[test]
    fn a_source_observed_before_code_maps_is_observed_once_more_and_then_left_alone() {
        let maps = fixture("code-maps")["codeMaps"].clone();
        for (found, expected) in [(maps.clone(), maps.clone()), (serde_json::json!([]), serde_json::json!([]))] {
            let (root, database, source_id) = database_with_csv("order_id,status\no1,D\n");
            database
                .update_column_metadata(source_id.clone(), ColumnMetadataUpdate {
                    field_name: "status".to_string(), semantic_type: None, unit: String::new(), description: "주문 상태(사람이 씀)".to_string(),
                    value_meanings: Vec::new(), rule: String::new(), stored_as: String::new(), time_zone: String::new(),
                    accept_draft: false,
                })
                .unwrap();
            let fingerprint = {
                let connection = database.lock().unwrap();
                let workspace = AppDatabase::setting(&connection, "selected_workspace_id").unwrap().unwrap();
                let fingerprint = AppDatabase::schema_fingerprint(&AppDatabase::data_sources_for(&connection, &workspace).unwrap()[0]);
                // 이전 버전이 남긴 그대로: 초안과 관찰은 있고 코드 대응 컬럼 값은 없다.
                connection
                    .execute(
                        "INSERT INTO metadata_drafts (source_id, structure_fingerprint, overview, observed_values_json, observed_columns_json)
                         VALUES (?1, ?2, '주문 기록', '{\"status\":[\"D\"]}', '{}')",
                        params![source_id, fingerprint],
                    )
                    .unwrap();
                assert_eq!(AppDatabase::draft_need(&connection, &source_id, &fingerprint, true).unwrap(), DraftNeed::ObserveOnly);
                fingerprint
            };
            // sidecar의 관찰(observeOnly인 metadata_draft)은 항상 codeMaps를 보고하며, 없으면 [].
            let observation = serde_json::json!({"observedValues": {"status": ["D"]}, "observedColumns": {}, "observedTimeRanges": {}, "codeMaps": found});
            database.save_metadata_draft(&source_id, &fingerprint, 0, Some(&observation), None, true).unwrap();
            drop(database);

            let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
            assert_eq!(runtime_metadata(&reopened)["codeMaps"], expected, "the maps reach the analysis");
            {
                let connection = reopened.lock().unwrap();
                assert_eq!(AppDatabase::draft_need(&connection, &source_id, &fingerprint, true).unwrap(), DraftNeed::Current, "not observed again");
                assert_eq!(AppDatabase::draft_overview(&connection, &source_id).unwrap().as_deref(), Some("주문 기록"), "the overview is kept");
            }
            let source = reopened.snapshot().unwrap().data_sources.into_iter().next().unwrap();
            let status = source.column_metadata.iter().find(|item| item.field_name == "status").unwrap();
            assert_eq!((status.description.as_str(), &status.origin), ("주문 상태(사람이 씀)", &SemanticMetadataOrigin::User));
            drop(reopened);
            let _ = std::fs::remove_dir_all(root);
        }
    }

    /// 시간 필드의 데이터 범위: 이 칸 이전에 관찰한 소스는 한 번 더 관찰하고, 관찰한 범위는 분석에 닿으며,
    /// 새로고침하면 낡은 범위를 보이지 않고 다시 관찰한다(다른 관찰은 그대로 남는다).
    #[test]
    fn time_ranges_are_observed_once_for_old_sources_reach_the_analysis_and_are_observed_again_after_a_refresh() {
        let ranges = fixture("observed-time-ranges")["observedTimeRanges"].clone();
        let (root, database, source_id) = database_with_csv("order_id,ordered_at\no1,2026-01-02 10:00:00\n");
        let fingerprint = {
            let connection = database.lock().unwrap();
            let workspace = AppDatabase::setting(&connection, "selected_workspace_id").unwrap().unwrap();
            let fingerprint = AppDatabase::schema_fingerprint(&AppDatabase::data_sources_for(&connection, &workspace).unwrap()[0]);
            // 이전 버전이 남긴 그대로: 초안·관찰·코드 대응은 있고 데이터 범위 칸은 없다.
            connection
                .execute(
                    "INSERT INTO metadata_drafts (source_id, structure_fingerprint, overview, observed_values_json, observed_columns_json, code_maps_json)
                     VALUES (?1, ?2, '주문 기록', '{\"status\":[\"D\"]}', '{}', '[]')",
                    params![source_id, fingerprint],
                )
                .unwrap();
            assert_eq!(AppDatabase::draft_need(&connection, &source_id, &fingerprint, true).unwrap(), DraftNeed::ObserveOnly);
            fingerprint
        };
        assert!(runtime_metadata(&database).get("observedTimeRanges").is_none(), "nothing observed yet, nothing sent");
        let observation = serde_json::json!({"observedValues": {"status": ["D"]}, "observedColumns": {}, "observedTimeRanges": ranges, "codeMaps": []});
        database.save_metadata_draft(&source_id, &fingerprint, 0, Some(&observation), None, true).unwrap();
        assert_eq!(runtime_metadata(&database)["observedTimeRanges"], ranges, "the ranges reach the analysis");
        {
            let connection = database.lock().unwrap();
            assert_eq!(AppDatabase::draft_need(&connection, &source_id, &fingerprint, true).unwrap(), DraftNeed::Current);
        }

        database.refresh_source_metadata(source_id.clone()).unwrap();
        let metadata = runtime_metadata(&database);
        assert!(metadata.get("observedTimeRanges").is_none(), "a refreshed source shows no stale range");
        assert_eq!(metadata["observedValues"], serde_json::json!({"status": ["D"]}), "other observations stay until observed again");
        {
            let connection = database.lock().unwrap();
            let workspace = AppDatabase::setting(&connection, "selected_workspace_id").unwrap().unwrap();
            let fingerprint = AppDatabase::schema_fingerprint(&AppDatabase::data_sources_for(&connection, &workspace).unwrap()[0]);
            assert_eq!(AppDatabase::draft_need(&connection, &source_id, &fingerprint, true).unwrap(), DraftNeed::ObserveOnly, "observed again");
        }
        drop(database);
        let _ = std::fs::remove_dir_all(root);
    }

    /// 관찰이 도는 동안 데이터가 늘고 새로고침하면, 늦게 끝난 그 관찰은 새로고침 전 범위를 남기지 못하고
    /// 다음 관찰이 새 끝 날짜를 분석에 싣는다. 그 뒤 더 늦게 도착한 앞선 관찰도 새 범위를 덮지 못한다.
    /// 첫 초안 중(초안 행이 아직 없을 때)의 새로고침도 같다.
    #[test]
    fn an_observation_started_before_a_refresh_cannot_leave_the_old_range() {
        let january = serde_json::json!({"ordered_at": ["2026-01-02 10:00:00", "2026-01-02 10:00:00"]});
        let february = serde_json::json!({"ordered_at": ["2026-01-02 10:00:00", "2026-02-03 09:00:00"]});
        let answer = |source_id: &str, ranges: &Value| {
            serde_json::json!({"drafts": [{"sourceId": source_id, "observedValues": {}, "observedColumns": {}, "observedTimeRanges": ranges, "codeMaps": []}]})
        };
        let current = |database: &AppDatabase, source_id: &str| {
            let connection = database.lock().unwrap();
            let workspace = AppDatabase::setting(&connection, "selected_workspace_id").unwrap().unwrap();
            let fingerprint = AppDatabase::schema_fingerprint(&AppDatabase::data_sources_for(&connection, &workspace).unwrap()[0]);
            let need = AppDatabase::draft_need(&connection, source_id, &fingerprint, true).unwrap();
            (fingerprint.clone(), AppDatabase::observation_round(&connection, source_id).unwrap(), need)
        };
        let registry = crate::sidecar::AnalysisCancellationRegistry::default();
        for first_draft in [false, true] {
            let (root, database, source_id) = database_with_csv("order_id,ordered_at\no1,2026-01-02 10:00:00\n");
            if !first_draft {
                // 이미 관찰한 소스를 한 번 새로고침해 관찰만 다시 할 차례다.
                let (fingerprint, round, _) = current(&database, &source_id);
                database.save_metadata_draft(&source_id, &fingerprint, round, Some(&answer(&source_id, &january)["drafts"][0]), None, false).unwrap();
                database.refresh_source_metadata(source_id.clone()).unwrap();
            }
            let (fingerprint, round, need) = current(&database, &source_id);
            assert_eq!(need, if first_draft { DraftNeed::Draft } else { DraftNeed::ObserveOnly });
            let started = MetadataDraftBatch {
                request: serde_json::json!({"observeOnly": !first_draft}),
                sources: vec![(source_id.clone(), fingerprint.clone(), round)],
            };
            // 이 관찰이 1월까지의 범위를 읽은 뒤, 저장하기 전에 2월 주문이 들어오고 사용자가 새로고침한다.
            tauri::async_runtime::block_on(database.run_metadata_drafts(vec![started.clone()], "op", &registry, |_| {
                std::fs::write(root.join("orders.csv"), "order_id,ordered_at\no1,2026-01-02 10:00:00\no2,2026-02-03 09:00:00\n").unwrap();
                database.refresh_source_metadata(source_id.clone()).unwrap();
                let late = answer(&source_id, &january);
                async move { Ok::<Value, String>(late) }
            }, |_| {}))
            .unwrap();
            assert!(runtime_metadata(&database).get("observedTimeRanges").is_none(), "the late answer left no pre-refresh range");
            let (fingerprint, round, need) = current(&database, &source_id);
            assert_eq!(need, DraftNeed::ObserveOnly, "the next batch observes again");

            let again = MetadataDraftBatch { request: serde_json::json!({"observeOnly": true}), sources: vec![(source_id.clone(), fingerprint.clone(), round)] };
            let fresh = answer(&source_id, &february);
            tauri::async_runtime::block_on(database.run_metadata_drafts(vec![again], "op", &registry, |_| {
                let fresh = fresh.clone();
                async move { Ok::<Value, String>(fresh) }
            }, |_| {}))
            .unwrap();
            assert_eq!(runtime_metadata(&database)["observedTimeRanges"], february, "the analysis gets the new end date");
            assert_eq!(current(&database, &source_id).2, DraftNeed::Current);

            // 앞선 관찰이 그보다도 늦게 도착해도 새 범위를 덮지 못한다.
            database.save_metadata_draft(&source_id, &fingerprint, started.sources[0].2,Some(&answer(&source_id, &january)["drafts"][0]), None, true).unwrap();
            assert_eq!(runtime_metadata(&database)["observedTimeRanges"], february, "a later stale answer keeps the new range");
            drop(database);
            let _ = std::fs::remove_dir_all(root);
        }
    }

    #[test]
    fn a_column_time_zone_is_saved_as_written_and_refused_otherwise() {
        let zones = fixture("column-time-zone");
        for (written, expected) in zones["accepted"].as_object().unwrap() {
            let normalized = written.trim().to_uppercase();
            assert!(crate::data_source::valid_time_zone(&normalized), "{written}");
            assert_eq!(normalized, expected.as_str().unwrap());
        }
        for written in zones["refused"].as_array().unwrap() {
            assert!(!crate::data_source::valid_time_zone(&written.as_str().unwrap().trim().to_uppercase()), "{written}");
        }
        let (root, database, source_id) = database_with_csv("order_id,completed_at\no1,2026-10-01 00:00:00\n");
        let update = |zone: &str| ColumnMetadataUpdate {
            field_name: "completed_at".to_string(), semantic_type: None, unit: String::new(), description: String::new(),
            value_meanings: Vec::new(), rule: String::new(), stored_as: String::new(), time_zone: zone.to_string(),
            accept_draft: false,
        };
        assert!(database.update_column_metadata(source_id.clone(), update("Asia/Seoul")).is_err());
        database.update_column_metadata(source_id.clone(), update(" utc ")).unwrap();
        drop(database);
        let reopened = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
        let source = reopened.snapshot().unwrap().data_sources.into_iter().next().unwrap();
        let column = source.column_metadata.iter().find(|item| item.field_name == "completed_at").unwrap();
        assert_eq!(column.time_zone, "UTC", "kept after a restart");
        let sent = runtime_metadata(&reopened)["columnMetadata"].clone();
        assert_eq!(sent[0]["timeZone"], "UTC", "the analysis reads it as timeZone");
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }
}

/// 설정 "메타데이터 AI 초안"을 끈 동안: 모델을 부르지 않고 관찰만 하며, 다시 켜면 설명이 없는 컬럼의 초안을 만든다.
#[cfg(test)]
mod draft_setting_tests {
    use super::*;
    use crate::{data_source::DataSourceUpdateMode, sidecar::AnalysisCancellationRegistry, WorkspaceAccessModel};
    use uuid::Uuid;

    struct Store {
        root: std::path::PathBuf,
        database: AppDatabase,
        source: String,
    }

    impl Store {
        fn new() -> Self {
            let root = std::env::temp_dir().join(format!("aida-draft-setting-{}", Uuid::new_v4()));
            std::fs::create_dir_all(&root).unwrap();
            let csv = root.join("orders.csv");
            std::fs::write(&csv, "store,status\nA,OK\n").unwrap();
            let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
            database.create_workspace("Orders".to_string(), WorkspaceAccessModel::Files).and_then(|_| database.create_tab(None)).unwrap();
            let state = database.add_local_data_source_with_update_mode(csv.to_string_lossy().into_owned(), DataSourceUpdateMode::Auto).unwrap();
            let source = state.data_sources[0].id.clone();
            Self { root, database, source }
        }

        fn need(&self) -> DraftNeed {
            let connection = self.database.lock().unwrap();
            let drafting = AppDatabase::metadata_ai_draft_for(&connection).unwrap();
            AppDatabase::draft_need(&connection, &self.source, &self.fingerprint_in(&connection), drafting).unwrap()
        }

        fn fingerprint_in(&self, connection: &Connection) -> String {
            let workspace = AppDatabase::setting(connection, "selected_workspace_id").unwrap().unwrap();
            AppDatabase::schema_fingerprint(&AppDatabase::data_sources_for(connection, &workspace).unwrap()[0])
        }

        fn descriptions(&self) -> Vec<String> {
            self.database.snapshot().unwrap().data_sources[0].column_metadata.iter().map(|item| format!("{}={}", item.field_name, item.description)).collect()
        }

        /// 초안 요청 하나를 보내고, 모델까지 간 요청의 수를 돌려준다. `during`은 답을 기다리는 동안 일어나는 일이다.
        fn run(&self, observe_only: bool, during: impl Fn()) -> usize {
            let fingerprint = self.fingerprint_in(&self.database.lock().unwrap());
            let batch = MetadataDraftBatch { request: serde_json::json!({"observeOnly": observe_only}), sources: vec![(self.source.clone(), fingerprint, 0)] };
            let answer = serde_json::json!({"drafts": [{"sourceId": self.source, "overview": "주문",
                "columns": [{"fieldName": "status", "description": "주문 상태", "valueMeanings": []}],
                "observedValues": {"status": ["OK"]}, "observedColumns": {}, "observedTimeRanges": {}, "codeMaps": []}]});
            let mut sent = 0;
            let mut finished = 0;
            tauri::async_runtime::block_on(self.database.run_metadata_drafts(vec![batch], "op", &AnalysisCancellationRegistry::default(), |_| {
                sent += 1;
                during();
                let answer = answer.clone();
                async move { Ok::<Value, String>(answer) }
            }, |count| finished += count))
            .unwrap();
            assert_eq!(finished, usize::from(!observe_only), "the progress shown to the user always ends");
            sent
        }
    }

    impl Drop for Store {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    #[test]
    fn while_off_a_new_table_is_observed_once_and_turning_it_on_drafts_it() {
        let store = Store::new();
        assert_eq!(store.need(), DraftNeed::Draft, "on by default");
        store.database.update_metadata_ai_draft(false).unwrap();
        assert_eq!(store.need(), DraftNeed::ObserveOnly);
        assert_eq!(store.run(true, || {}), 1);
        assert_eq!(store.need(), DraftNeed::Current, "not observed again at the next start");
        assert!(store.descriptions().is_empty(), "nothing is written");
        assert_eq!(store.database.snapshot().unwrap().observed_values[&store.source], serde_json::json!({"status": ["OK"]}), "the stored values are still read");

        // 끈 동안 구조가 바뀌면 새 구조를 다시 관찰한다.
        std::fs::write(store.root.join("orders.csv"), "store,status,amount\nA,OK,3\n").unwrap();
        store.database.refresh_source_metadata(store.source.clone()).unwrap();
        assert_eq!(store.need(), DraftNeed::ObserveOnly);

        store.database.update_metadata_ai_draft(true).unwrap();
        assert_eq!(store.need(), DraftNeed::Draft);
        assert_eq!(store.run(false, || {}), 1);
        assert_eq!(store.descriptions(), ["status=주문 상태"]);
        // 다시 꺼도 있는 설명은 그대로다.
        store.database.update_metadata_ai_draft(false).unwrap();
        assert_eq!(store.descriptions(), ["status=주문 상태"]);
    }

    #[test]
    fn a_table_is_observed_once_without_any_connected_model() {
        let store = Store::new();
        assert!(store.database.pending_metadata_drafts().unwrap().is_empty(), "a draft needs a model");
        store.database.update_metadata_ai_draft(false).unwrap();
        let pending = store.database.pending_metadata_drafts().unwrap();
        assert_eq!(pending.iter().map(|batch| batch.sources[0].0.as_str()).collect::<Vec<_>>(), [store.source.as_str()]);
        let mut sent = Vec::new();
        let answer = serde_json::json!({"drafts": [{"sourceId": store.source, "overview": null, "columns": [],
            "observedValues": {"status": ["OK"]}, "observedColumns": {}, "observedTimeRanges": {}, "codeMaps": []}]});
        tauri::async_runtime::block_on(store.database.run_metadata_drafts(pending, "op", &AnalysisCancellationRegistry::default(), |request| {
            sent.push(request);
            let answer = answer.clone();
            async move { Ok::<Value, String>(answer) }
        }, |_| {}))
        .unwrap();
        assert_eq!(sent.len(), 1);
        assert_eq!((&sent[0]["observeOnly"], sent[0]["sources"].as_array().unwrap().len(), sent[0].get("llm")), (&serde_json::json!(true), 1, None));
        let reopened = AppDatabase::open_at(store.root.join("workspace.sqlite3")).unwrap();
        assert_eq!(reopened.snapshot().unwrap().observed_values[&store.source], serde_json::json!({"status": ["OK"]}));
        assert!(reopened.pending_metadata_drafts().unwrap().is_empty(), "not observed again after a restart");
        // 초안을 다시 켜도 모델이 없으면 초안은 요청하지 않는다.
        reopened.update_metadata_ai_draft(true).unwrap();
        assert!(reopened.pending_metadata_drafts().unwrap().is_empty());
    }

    #[test]
    fn a_setting_that_cannot_be_read_never_sends_the_data_to_a_model() {
        // (저장된 값, 모델에 초안을 맡기는가). None은 정한 적이 없는 저장 파일이다.
        let cases = [
            (None, true),
            (Some("'true'"), true),
            (Some("'false'"), false),
            (Some("CAST(X'66FF' AS TEXT)"), false),
            (Some("CAST(X'74727565FF' AS TEXT)"), false),
            (Some("'tru'"), false),
            (Some("'TRUE'"), false),
            (Some("''"), false),
            (Some("1"), false),
        ];
        for (saved, drafts) in cases {
            let store = Store::new();
            {
                let connection = store.database.lock().unwrap();
                connection.execute("DELETE FROM app_settings WHERE key = ?1", [crate::workspace_store::settings::METADATA_AI_DRAFT_SETTING]).unwrap();
                if let Some(value) = saved {
                    connection
                        .execute(&format!("INSERT INTO app_settings (key, value) VALUES (?1, {value})"), [crate::workspace_store::settings::METADATA_AI_DRAFT_SETTING])
                        .unwrap();
                }
            }
            let reopened = AppDatabase::open_at(store.root.join("workspace.sqlite3")).unwrap();
            let state = reopened.snapshot().unwrap();
            assert_eq!((state.data_sources.len(), state.preferences.metadata_ai_draft), (1, drafts), "{saved:?}");
            assert_eq!(store.need(), if drafts { DraftNeed::Draft } else { DraftNeed::ObserveOnly }, "{saved:?}");
            // 요청을 만드는 곳과 보내기 직전 모두에서 막힌다.
            let pending = reopened.pending_metadata_drafts().unwrap();
            assert!(pending.iter().all(|batch| batch.request["observeOnly"] == serde_json::json!(true) && batch.request.get("llm").is_none()), "{saved:?}");
            assert_eq!(pending.len(), usize::from(!drafts), "{saved:?}: only the observation is asked for");
            assert_eq!(store.run(false, || {}), usize::from(drafts), "{saved:?}: a waiting request for the model");
        }
    }

    #[test]
    fn turning_it_off_stops_waiting_drafts_and_drops_the_answer_on_its_way() {
        let store = Store::new();
        assert_eq!(store.run(false, || { store.database.update_metadata_ai_draft(false).unwrap(); }), 1);
        assert!(store.descriptions().is_empty(), "an answer that arrives after turning it off writes no description");
        assert_eq!(store.need(), DraftNeed::Current, "its observations are kept");
        assert_eq!(store.run(false, || {}), 0, "a waiting request is not sent to the model");
        store.database.update_metadata_ai_draft(true).unwrap();
        assert_eq!(store.need(), DraftNeed::Draft, "and it is drafted once turned on again");
    }
}
