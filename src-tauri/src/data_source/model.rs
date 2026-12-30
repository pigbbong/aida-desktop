use super::{relational::RelationalMetadata, resolve_text_encoding};
use serde::{Deserialize, Serialize};
use std::path::Path;

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DataSource {
    pub id: String,
    pub workspace_id: String,
    pub display_name: String,
    pub source_kind: String,
    pub provider: String,
    pub format: String,
    pub modality: String,
    pub freshness: String,
    #[serde(default)]
    pub update_mode: DataSourceUpdateMode,
    #[serde(default)]
    pub text_import: Option<TextImportSettings>,
    pub schema: SourceSchema,
    pub relational_metadata: Option<RelationalMetadata>,
    pub semantic_metadata: Vec<String>,
    pub column_metadata: Vec<ColumnMetadata>,
    #[serde(default)]
    pub schema_profile_id: Option<String>,
    /// 애플리케이션 전체 메타데이터 profile 연결. 하위 호환을 위해
    /// workspace Schema Profile과 일부러 분리해 둔다.
    #[serde(default)]
    pub global_metadata_profile_id: Option<String>,
    #[serde(default)]
    pub global_metadata_binding: Option<GlobalMetadataBindingMode>,
    #[serde(default)]
    pub log_parser_profile_id: Option<String>,
    pub capabilities: Vec<String>,
    pub source_reference: SourceReference,
    pub adapter_type: String,
    pub detection: DetectionEvidence,
    #[serde(default)]
    pub metadata_cache: SourceMetadataCache,
    pub created_at: String,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SourceMetadataCache {
    #[serde(default)]
    pub source_fingerprint: String,
    #[serde(default)]
    pub source_version: String,
    #[serde(default)]
    pub profiled_at: String,
    #[serde(default)]
    pub statistics: SourceStatistics,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SourceStatistics {
    #[serde(default)]
    pub field_count: u64,
    #[serde(default)]
    pub relationship_count: u64,
    #[serde(default)]
    pub byte_size: Option<u64>,
    #[serde(default)]
    pub row_estimate: Option<u64>,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct MetadataCacheStatus {
    pub source_id: String,
    pub cache: SourceMetadataCache,
    pub current_source_version: Option<String>,
    pub is_stale: bool,
    pub can_refresh: bool,
    pub detail: String,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum DataSourceUpdateMode {
    #[default]
    Static,
    Auto,
    EventStream,
}

/// sidecar, 프론트엔드와 공유하는 텍스트 인코딩 어휘
/// (`tests/fixtures/contracts/text-import-settings.json`). SCREAMING_SNAKE_CASE는
/// 숫자를 나누지 않으므로 UTF 변형은 이름을 명시적으로 바꾼다. alias는
/// wire 이름이 정해지기 전에 저장된 값을 계속 읽게 한다.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum TextEncoding {
    #[default]
    Auto,
    #[serde(rename = "UTF_8", alias = "UTF8")]
    Utf8,
    Cp949,
    EucKr,
    #[serde(rename = "UTF_16_LE", alias = "UTF16_LE")]
    Utf16Le,
    #[serde(rename = "UTF_16_BE", alias = "UTF16_BE")]
    Utf16Be,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct TextImportSettings {
    pub requested_encoding: TextEncoding,
    pub resolved_encoding: TextEncoding,
}

impl TextImportSettings {
    pub(super) fn requested(
        requested_encoding: TextEncoding,
        bytes: &[u8],
    ) -> Result<Self, String> {
        let resolved_encoding = resolve_text_encoding(bytes, &requested_encoding)?;
        Ok(Self {
            requested_encoding,
            resolved_encoding,
        })
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "SCREAMING_SNAKE_CASE")]
pub enum SourceReference {
    LocalFile {
        path: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        folder_scope_id: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        folder_root_name: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        folder_relative_path: Option<String>,
    },
    RemoteObject {
        uri: String,
        #[serde(rename = "credentialReferenceId")]
        credential_reference_id: Option<String>,
    },
    DatabaseConnection {
        #[serde(rename = "connectionReferenceId")]
        connection_reference_id: String,
        resource: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        folder_scope_id: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        folder_root_name: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        folder_relative_path: Option<String>,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SourceSchema {
    pub structure_kind: String,
    pub fields: Vec<SourceField>,
    /// 문서형 컬렉션(MongoDB)의 표본 구조: 경로마다 있는 비율·배열·섞인 타입(sidecar `mongo_structure`가 만들고 검증한다).
    /// 다른 소스와 이 필드가 생기기 전에 저장한 소스에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub document_structure: Option<serde_json::Value>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SourceField {
    pub name: String,
    pub data_type: String,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ColumnMetadata {
    pub field_name: String,
    #[serde(default)]
    pub semantic_type: Option<SemanticType>,
    #[serde(default)]
    pub unit: String,
    pub description: String,
    #[serde(default)]
    pub value_meanings: Vec<ColumnValueMeaning>,
    #[serde(default)]
    pub binding_role: Option<String>,
    #[serde(default)]
    pub origin: SemanticMetadataOrigin,
    #[serde(default)]
    pub structure_fingerprint: String,
    #[serde(default)]
    pub is_stale: bool,
    /// 집계할 때 이 컬럼을 다루는 방법, 사용자의 말로. 쓰지 않았으면 비어 있다.
    #[serde(default)]
    pub rule: String,
    /// 관찰보다 우선하는, 사용자가 고른 값 읽는 방법: 비어 있으면 자동, "AS_IS"는 있는
    /// 그대로, 또는 `STORED_AS_FORMATS`의 형식.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub stored_as: String,
    /// 타입이 말해 주지 않을 때 시간 컬럼 값의 저장 방식: "UTC", "LOCAL"(사용자 시간대) 또는
    /// 고정 offset "+HH:MM". 아무도 말하지 않았으면 비어 있다(tests/fixtures/contracts/column-time-zone.json).
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub time_zone: String,
    /// 사용자가 지정한 참조: 이 필드의 값이 같은 프로젝트의 다른 문서 컬렉션 필드 값을 가리킨다
    /// (tests/fixtures/contracts/column-reference.json). AIDA가 추론하지 않는다. 없으면 직렬화하지 않는다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reference: Option<ColumnReference>,
}

/// 컬럼이 가리키는 다른 소스의 필드(`ColumnMetadata::reference`).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ColumnReference {
    pub source_id: String,
    pub field: String,
}

/// `value`가 컬럼이 저장될 수 있는 시간대인지: 비어 있음, "UTC", "LOCAL", 또는 최대 14시간의 offset "+HH:MM".
pub fn valid_time_zone(value: &str) -> bool {
    if matches!(value, "" | "UTC" | "LOCAL") {
        return true;
    }
    let bytes = value.as_bytes();
    if bytes.len() != 6 || !matches!(bytes[0], b'+' | b'-') || bytes[3] != b':' {
        return false;
    }
    let digits = |range: std::ops::Range<usize>| value.get(range).and_then(|text| text.parse::<u8>().ok());
    matches!((digits(1..3), digits(4..6)), (Some(hours), Some(minutes)) if hours <= 14 && minutes < 60)
        && bytes[1..3].iter().chain(&bytes[4..6]).all(u8::is_ascii_digit)
}

/// 사용자가 컬럼에 고를 수 있는 형식(tests/fixtures/contracts/observed-columns.json).
pub const STORED_AS_CHOICES: [&str; 6] = ["", "AS_IS", "YYYYMMDD", "YYYY.MM.DD", "YYYY/MM/DD", "number with thousands commas"];

#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ColumnMetadataUpdate {
    pub field_name: String,
    #[serde(default)]
    pub semantic_type: Option<SemanticType>,
    #[serde(default)]
    pub unit: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub value_meanings: Vec<ColumnValueMeaning>,
    #[serde(default)]
    pub rule: String,
    #[serde(default)]
    pub stored_as: String,
    #[serde(default)]
    pub time_zone: String,
    /// 사용자가 AI 초안을 그대로 확인했다(메타데이터 화면의 "확인"). 내용이 같아도 출처를 "사용자"로 바꾼다.
    /// 없으면 false: 시간대·저장 형식만 고친 저장은 AI 초안을 사용자 것으로 바꾸지 않는다(계획 W7 C3).
    #[serde(default)]
    pub accept_draft: bool,
}

/// 적용한 전역 메타데이터 profile이 애플리케이션 전체 profile과 계속 동기화할지,
/// 독립 snapshot으로 남을지 정한다.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum GlobalMetadataBindingMode {
    Linked,
    Copied,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum SemanticType {
    Identifier,
    Category,
    StatusCode,
    MonetaryValue,
    Quantity,
    Percentage,
    Duration,
    EventTime,
    Date,
    EntityName,
    Email,
    PhoneNumber,
    IpAddress,
    Url,
    FreeText,
    Custom,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum SemanticMetadataOrigin {
    #[default]
    User,
    /// 아무도 설명하지 않은 컬럼에 GPT가 쓴 초안(metadata_draft_repository.rs). 편집하면 User가 된다.
    AiDraft,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ColumnValueMeaning {
    pub value: String,
    pub meaning: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DetectionEvidence {
    pub method: String,
    pub detail: String,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisSourceMetadata {
    pub source_id: String,
    pub source_kind: String,
    pub provider: String,
    pub format: String,
    pub modality: String,
    pub freshness: String,
    pub capabilities: Vec<String>,
    pub schema: SourceSchema,
    pub relational_metadata: Option<RelationalMetadata>,
    pub column_metadata: Vec<ColumnMetadata>,
    /// 로컬 파일 소스의 파일 이름(폴더나 경로는 아님). planner가 파일을 구분할 수
    /// 있게 한다. 데이터베이스 테이블은 대신 `relational_metadata.table`로 이름 붙인다.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub display_name: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DataPreview {
    pub source_id: String,
    pub presentation: DataPreviewPresentation,
    pub page: u64,
    pub page_size: u64,
    pub columns: Vec<SourceField>,
    pub rows: Vec<Vec<String>>,
    pub row_estimate: Option<u64>,
    pub truncated: bool,
    pub note: Option<String>,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EventQuery {
    #[serde(default)]
    pub search_text: String,
    #[serde(default)]
    pub timestamp_field: Option<String>,
    #[serde(default)]
    pub start_time: Option<String>,
    #[serde(default)]
    pub end_time: Option<String>,
    #[serde(default)]
    pub limit: Option<u64>,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct EventQueryResult {
    pub source_id: String,
    pub columns: Vec<SourceField>,
    pub rows: Vec<Vec<String>>,
    pub scanned_rows: u64,
    pub matched_rows: u64,
    pub truncated: bool,
    pub note: String,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct EventFieldBinding {
    pub role: String,
    pub field_name: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum DataPreviewPresentation {
    Table,
    Records,
    EventStream,
}

#[derive(Clone, Debug)]
pub struct DetectedSource {
    pub(super) display_name: String,
    pub(super) source_kind: String,
    pub(super) provider: String,
    pub(super) format: String,
    pub(super) modality: String,
    pub(super) schema: SourceSchema,
    pub(super) semantic_metadata: Vec<String>,
    pub(super) capabilities: Vec<String>,
    pub(super) source_reference: SourceReference,
    pub(super) adapter_type: String,
    pub(super) detection: DetectionEvidence,
    pub(super) text_import: Option<TextImportSettings>,
}

impl DetectedSource {
    pub fn into_data_source(self, id: String, workspace_id: String) -> DataSource {
        DataSource {
            id,
            workspace_id,
            display_name: self.display_name,
            source_kind: self.source_kind,
            provider: self.provider,
            format: self.format,
            modality: self.modality,
            freshness: "STATIC".to_string(),
            update_mode: DataSourceUpdateMode::Auto,
            text_import: self.text_import,
            schema: self.schema,
            relational_metadata: None,
            semantic_metadata: self.semantic_metadata,
            column_metadata: Vec::new(),
            schema_profile_id: None,
            global_metadata_profile_id: None,
            global_metadata_binding: None,
            log_parser_profile_id: None,
            capabilities: self.capabilities,
            source_reference: self.source_reference,
            adapter_type: self.adapter_type,
            detection: self.detection,
            metadata_cache: SourceMetadataCache::default(),
            created_at: String::new(),
        }
    }
}

pub trait SourceDetector {
    fn detect(&self, path: &Path) -> Result<DetectedSource, String>;
}

pub trait SourceAdapter {
    fn adapter_type(&self) -> &str;
    fn profile(&self, source: &DataSource) -> Result<AnalysisSourceMetadata, String>;
}
