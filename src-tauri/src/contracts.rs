use crate::data_source::{
    ColumnMetadata, DataSource, EventFieldBinding, GlobalMetadataBindingMode, SourceSchema,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;

mod nosql;
pub use nosql::*;

/// 사용자가 코드 대응 하나에 내린 결정(계획 W7 C4). 확인하면 코드 컬럼의 값 의미가 되고, 거절하면 분석에 보내지 않는다.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum CodeMapDecision {
    Confirmed,
    Rejected,
}

/// 작은 코드표에서 데이터로 찾은 코드 대응 하나(`from` 컬럼의 코드 → `to` 컬럼의 값)와 사용자의 결정.
/// 연결할 때 sidecar가 표를 통째로 읽어 찾은 것이다(모델이 만든 것이 아니다). 결정이 없으면 `decision`은 null이다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct SourceCodeMap {
    pub from: String,
    pub to: String,
    pub values: std::collections::BTreeMap<String, String>,
    pub decision: Option<CodeMapDecision>,
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum RelationshipAction {
    Inspect,
    Confirm,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum DirectDatabaseProvider {
    Postgresql,
    Sqlserver,
    Mysql,
    Mariadb,
    /// 클라우드 warehouse. host 연결 설정이 아니라 Cloud 연결(`CloudConnectionRequest`)로 연결한다.
    Bigquery,
    /// 문서형 데이터베이스(NoSQL 프로젝트). host 설정이 아니라 MongoDB 연결 설정(`MongoConnectionConfig`)으로 연결한다.
    Mongodb,
}

impl DirectDatabaseProvider {
    pub const fn as_database_value(self) -> &'static str {
        match self {
            Self::Postgresql => "POSTGRESQL",
            Self::Sqlserver => "SQLSERVER",
            Self::Mysql => "MYSQL",
            Self::Mariadb => "MARIADB",
            Self::Bigquery => "BIGQUERY",
            Self::Mongodb => "MONGODB",
        }
    }

    pub fn validate_config(self, config: &DirectDatabaseConnectionConfig) -> Result<(), String> {
        if self == Self::Bigquery {
            return Err("BigQuery connects through a Google Cloud sign-in, not a database host.".to_string());
        }
        if self == Self::Mongodb {
            return Err("MongoDB connects through a NoSQL project's MongoDB settings.".to_string());
        }
        let valid_text = |value: &str, max_length: usize| {
            !value.is_empty()
                && value == value.trim()
                && value.len() <= max_length
                && !value.chars().any(char::is_control)
                && !value.contains(';')
                && !value.contains('=')
        };
        if !valid_text(&config.host, 255)
            || !valid_text(&config.database, 255)
            || !valid_text(&config.username, 255)
            || config.port == 0
        {
            return Err("Database host, port, database and user must be valid.".to_string());
        }
        let tls_mode_is_valid = match self {
            Self::Postgresql => matches!(
                config.ssl_mode.as_str(),
                "disable" | "allow" | "prefer" | "require" | "verify-ca" | "verify-full"
            ),
            Self::Sqlserver => matches!(config.ssl_mode.as_str(), "required" | "trust_server_certificate"),
            Self::Mysql | Self::Mariadb => matches!(
                config.ssl_mode.as_str(),
                "disabled" | "required" | "verify_ca" | "verify_identity"
            ),
            Self::Bigquery | Self::Mongodb => false,
        };
        if !tls_mode_is_valid {
            return Err("Database TLS mode is invalid for the selected provider.".to_string());
        }
        if let Some(path) = &config.ca_certificate_path {
            if self == Self::Sqlserver {
                return Err("SQL Server verifies certificates through the Windows certificate store; a CA certificate file is not supported.".to_string());
            }
            validate_ca_certificate_file(path)?;
        }
        Ok(())
    }
}

const MAX_CA_CERTIFICATE_BYTES: u64 = 1024 * 1024;

/// sidecar와 같은 규칙: 절대 경로로 주어진, 존재하는 작은 PEM 파일.
pub(crate) fn validate_ca_certificate_file(path: &str) -> Result<(), String> {
    let file = std::path::Path::new(path);
    if path.is_empty() || path.len() > 1024 || path.chars().any(char::is_control) || !file.is_absolute() {
        return Err("The CA certificate file must be an absolute file path.".to_string());
    }
    let metadata = std::fs::metadata(file)
        .map_err(|_| "The CA certificate file was not found or is larger than 1 MB.".to_string())?;
    if !metadata.is_file() || metadata.len() > MAX_CA_CERTIFICATE_BYTES {
        return Err("The CA certificate file was not found or is larger than 1 MB.".to_string());
    }
    let contents = std::fs::read(file).map_err(|_| "The CA certificate file could not be read.".to_string())?;
    let marker = b"-----BEGIN CERTIFICATE-----";
    if !contents.windows(marker.len()).any(|window| window == marker) {
        return Err("The CA certificate file must be a PEM certificate (.crt or .pem).".to_string());
    }
    Ok(())
}

/// 저장되는 연결 parameter. 이 계약에는 일부러 비밀번호 필드가 없다.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DirectDatabaseConnectionConfig {
    pub provider: DirectDatabaseProvider,
    pub host: String,
    pub port: u16,
    pub database: String,
    pub username: String,
    pub ssl_mode: String,
    /// 서버 인증서에 서명한 CA의 선택적 PEM 파일(PostgreSQL, MySQL,
    /// MariaDB). 비밀이 아니라 파일 경로이며, 이 필드가 생기기 전에 저장한 연결에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ca_certificate_path: Option<String>,
}

pub(crate) fn validate_direct_database_config(
    config: &DirectDatabaseConnectionConfig,
) -> Result<(), String> {
    config.provider.validate_config(config)
}

pub(crate) fn direct_database_safe_config(
    config: &DirectDatabaseConnectionConfig,
) -> serde_json::Value {
    let mut safe = serde_json::json!({
        "host": config.host,
        "port": config.port,
        "database": config.database,
        "username": config.username,
        "sslMode": config.ssl_mode,
    });
    if let Some(path) = &config.ca_certificate_path {
        safe["caCertificatePath"] = serde_json::Value::String(path.clone());
    }
    safe
}

/// 한 번 쓰는 연결 입력. 애플리케이션 상태로 직렬화하지 않는다.
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DirectDatabaseConnectionRequest {
    pub connection: DirectDatabaseConnectionConfig,
    pub password: DirectDatabasePassword,
}

#[derive(Deserialize)]
#[serde(transparent)]
pub struct DirectDatabasePassword(pub(crate) String);

impl DirectDatabasePassword {
    pub(crate) fn new(value: String) -> Self {
        Self(value)
    }

    pub(crate) fn expose(&self) -> &str {
        &self.0
    }
}

impl Drop for DirectDatabasePassword {
    fn drop(&mut self) {
        unsafe { self.0.as_mut_vec().fill(0) };
        self.0.clear();
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DirectDatabaseTable {
    pub catalog: String,
    pub schema: String,
    pub table: String,
    pub fields: Vec<crate::data_source::SourceField>,
    /// 발견 시 읽은 primary key 컬럼. 이전 sidecar와 키가 없는 테이블에는 없다
    /// (`tests/fixtures/contracts/direct-database-discovery.json`).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub primary_key: Vec<String>,
    /// 데이터베이스가 선언한 관계(`referencedTable`은 `schema.table`). 이전 sidecar에는 없다.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub foreign_keys: Vec<crate::data_source::ForeignKeyMetadata>,
    /// 문서형 컬렉션의 표본 구조(MongoDB, `NosqlCollection`). 테이블에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub document_structure: Option<Value>,
}

/// 직접 연결에서 사용자가 고른 테이블 하나(`tests/fixtures/contracts/direct-database-table-selection.json`).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct DatabaseTableName {
    pub catalog: String,
    pub schema: String,
    pub table: String,
}

impl DatabaseTableName {
    pub(crate) fn names(&self, catalog: &str, schema: &str, table: &str) -> bool {
        self.catalog == catalog && self.schema == schema && self.table == table
    }
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DirectDatabaseDiscovery {
    pub provider: DirectDatabaseProvider,
    pub tables: Vec<DirectDatabaseTable>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DirectDatabaseTestResult {
    pub provider: DirectDatabaseProvider,
    pub connected: bool,
}

/// 클라우드 제공자. 제공자마다 로그인 방식과 데이터 종류가 다르며 지금은 Google Cloud(BigQuery)만 있다.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum CloudProvider {
    GoogleCloud,
}

/// Google Cloud 로그인 방식(`tests/fixtures/contracts/cloud-connection.json`). 서로 자동으로 바꾸지 않는다.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum CloudCredentialKind {
    /// 사용자가 고른 서비스 계정 키 파일(JSON). 필요한 필드만 Windows 자격 증명 관리자에 둔다.
    ServiceAccountKey,
    /// 이 PC의 gcloud 로그인(`gcloud auth application-default login`). sidecar가 그 파일을 그 자리에서 읽고 AIDA는 아무것도 저장하지 않는다.
    LocalGcloudLogin,
}

impl CloudCredentialKind {
    pub const fn as_value(self) -> &'static str {
        match self {
            Self::ServiceAccountKey => "SERVICE_ACCOUNT_KEY",
            Self::LocalGcloudLogin => "LOCAL_GCLOUD_LOGIN",
        }
    }

    pub(crate) fn from_value(value: &str) -> Option<Self> {
        CLOUD_CREDENTIAL_KINDS.iter().map(|spec| spec.kind).find(|kind| kind.as_value() == value)
    }

    /// 이 로그인 방식의 등록 정보(`CLOUD_CREDENTIAL_KINDS`).
    pub(crate) fn spec(self) -> &'static CloudCredentialSpec {
        CLOUD_CREDENTIAL_KINDS.iter().find(|spec| spec.kind == self).expect("every credential kind is registered")
    }
}

impl CloudProvider {
    pub const fn as_value(self) -> &'static str {
        match self {
            Self::GoogleCloud => "GOOGLE_CLOUD",
        }
    }

    pub(crate) fn from_value(value: &str) -> Option<Self> {
        CLOUD_CREDENTIAL_KINDS.iter().map(|spec| spec.provider).find(|provider| provider.as_value() == value)
    }
}

/// 클라우드 로그인 방식 하나의 등록 정보. 저장된 계정(`cloud_accounts`)은 이 표로 제공자·비밀 보관 여부를 정한다.
/// 새 제공자(AWS, Azure, Snowflake 등)는 `CloudProvider`·`CloudCredentialKind`에 값을 더하고 여기에 한 줄을 더한 뒤
/// `cloud::account_subject`에 계정을 알아보는 방법을, sidecar에 그 로그인과 데이터 읽기를 더한다.
pub(crate) struct CloudCredentialSpec {
    pub provider: CloudProvider,
    pub kind: CloudCredentialKind,
    /// AIDA가 비밀을 Windows 자격 증명 관리자에 두는지. 아니면(이 PC의 gcloud 로그인) 그 PC의 로그인을 그 자리에서 쓴다.
    pub stores_secret: bool,
}

pub(crate) const CLOUD_CREDENTIAL_KINDS: &[CloudCredentialSpec] = &[
    CloudCredentialSpec { provider: CloudProvider::GoogleCloud, kind: CloudCredentialKind::ServiceAccountKey, stores_secret: true },
    CloudCredentialSpec { provider: CloudProvider::GoogleCloud, kind: CloudCredentialKind::LocalGcloudLogin, stores_secret: false },
];

/// 연결 화면의 로그인. 키 파일은 경로만 받고 desktop이 읽는다(화면은 키 내용을 다루지 않는다).
/// `accountId`가 있으면 저장된 클라우드 계정(`cloudAccounts`)으로 로그인한다: 키 파일을 받지 않고, 로그인 방식은 그 계정의 것과 같아야 한다.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct CloudSignIn {
    pub provider: CloudProvider,
    pub credential_kind: CloudCredentialKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub key_file: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_id: Option<String>,
}

/// 저장된 클라우드 계정 하나(`tests/fixtures/contracts/cloud-accounts.json`). 여러 프로젝트가 같은 계정을 함께 쓴다.
/// 비밀은 없다: 키는 Windows 자격 증명 관리자에 계정마다 하나, 이 PC의 gcloud 로그인은 AIDA가 갖지 않는다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct CloudAccountState {
    pub id: String,
    pub provider: CloudProvider,
    pub credential_kind: CloudCredentialKind,
    /// 계정 표시(서비스 계정의 client_email). 이 PC의 gcloud 로그인은 없다.
    pub account: Option<String>,
    pub created_at: String,
    /// 이 계정을 쓰는 AIDA 프로젝트(이름 순). 쓰는 프로젝트가 있으면 계정을 지울 수 없다.
    pub projects: Vec<CloudAccountProject>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct CloudAccountProject {
    pub workspace_id: String,
    pub name: String,
}

/// 로그인한 계정과 BigQuery를 쓸 수 있는 프로젝트(연결 화면의 프로젝트 고르기).
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct CloudAccount {
    pub provider: CloudProvider,
    pub account: Option<String>,
    pub projects: Vec<CloudProject>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct CloudProject {
    pub id: String,
    pub name: String,
}

/// 이 PC에 쓸 수 있는 gcloud 로그인이 있는지(네트워크 없이 파일만 본다).
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct LocalCloudLogin {
    pub available: bool,
}

/// BigQuery 질의 하나의 기본 조회량 상한(1GB)과 허용 범위(sidecar `bigquery_source`와 같다).
pub const DEFAULT_MAX_BYTES_BILLED: u64 = 1024 * 1024 * 1024;
pub const MIN_MAX_BYTES_BILLED: u64 = 10 * 1024 * 1024;
pub const MAX_MAX_BYTES_BILLED: u64 = 10 * 1024 * 1024 * 1024 * 1024;

/// Cloud 연결 요청: 로그인 + 고른 프로젝트 + 질의 하나의 조회량 상한.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct CloudConnectionRequest {
    pub sign_in: CloudSignIn,
    pub project_id: String,
    #[serde(default = "default_max_bytes_billed")]
    pub max_bytes_billed: u64,
}

fn default_max_bytes_billed() -> u64 {
    DEFAULT_MAX_BYTES_BILLED
}

/// 저장되는 BigQuery 연결 설정(`queryable_connections.locator`, sidecar `bigquery_source.config_payload`와 같은 꼴). 비밀은 없다.
pub(crate) fn bigquery_safe_config(request: &CloudConnectionRequest) -> Result<serde_json::Value, String> {
    let project = request.project_id.as_str();
    let (domain, id) = project.split_once(':').unwrap_or(("", project));
    let valid_id = (6..=30).contains(&id.len())
        && id.starts_with(|c: char| c.is_ascii_lowercase())
        && !id.ends_with('-')
        && id.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-');
    // 도메인 범위 프로젝트(`example.com:project`)의 도메인 부분. ':'가 있으면 비어 있을 수 없다(sidecar `_PROJECT_ID`와 같은 규칙).
    let valid_domain = domain.len() <= 63
        && domain.is_empty() != project.contains(':')
        && domain.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '.' || c == '-');
    if !valid_id || !valid_domain {
        return Err("The Google Cloud project ID is invalid.".to_string());
    }
    if !(MIN_MAX_BYTES_BILLED..=MAX_MAX_BYTES_BILLED).contains(&request.max_bytes_billed) {
        return Err("The BigQuery query size limit must be between 10 MB and 10 TB.".to_string());
    }
    Ok(serde_json::json!({
        "projectId": project,
        "credentialKind": request.sign_in.credential_kind.as_value(),
        "maxBytesBilled": request.max_bytes_billed,
    }))
}

/// 표시 상태와 무관한 backend 관계 API 응답.
#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SourceRelationshipRecord {
    pub id: String,
    pub left_source_id: String,
    pub left_field: String,
    pub right_source_id: String,
    pub right_field: String,
    pub data_type: String,
    pub origin: String,
    pub cardinality: String,
    pub confidence: f64,
}

#[derive(Deserialize, Serialize)]
pub struct RelationshipsResponse {
    pub relationships: Vec<SourceRelationshipRecord>,
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum WorkspaceAccessModel {
    Files,
    Folder,
    Cloud,
    Database,
    /// 문서형 데이터베이스(MongoDB)의 컬렉션만 받는 프로젝트.
    Nosql,
}

impl WorkspaceAccessModel {
    pub const fn as_database_value(self) -> &'static str {
        match self {
            Self::Files => "FILES",
            Self::Folder => "FOLDER",
            Self::Cloud => "CLOUD",
            Self::Database => "DATABASE",
            Self::Nosql => "NOSQL",
        }
    }

    pub(crate) fn from_database_value(value: &str) -> Result<Self, String> {
        match value {
            "FILES" => Ok(Self::Files),
            "FOLDER" => Ok(Self::Folder),
            "CLOUD" => Ok(Self::Cloud),
            "DATABASE" => Ok(Self::Database),
            "NOSQL" => Ok(Self::Nosql),
            _ => Err("A persisted Analysis Session has an invalid access model.".to_string()),
        }
    }

    /// Local 프로젝트는 로컬 파일만, RDB 프로젝트는 데이터베이스 연결(direct 또는 ODBC)만, Cloud 프로젝트는
    /// 클라우드 계정(Google Cloud: BigQuery)의 데이터만 받는다. FOLDER는 시작할 때 FILES로 옮기는 예전 값이다.
    /// 예전 CLOUD 프로젝트에 남은 원격 객체 참조(`RemoteObject`)는 읽기만 하는 호환 항목으로 그대로 둔다.
    pub const fn permits_local_files(self) -> bool {
        matches!(self, Self::Files | Self::Folder)
    }

    pub const fn permits_databases(self) -> bool {
        matches!(self, Self::Database)
    }

    pub const fn permits_cloud(self) -> bool {
        matches!(self, Self::Cloud)
    }

    pub const fn permits_nosql(self) -> bool {
        matches!(self, Self::Nosql)
    }
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Workspace {
    pub id: String,
    pub name: String,
    pub access_model: WorkspaceAccessModel,
    pub created_at: String,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisTab {
    pub id: String,
    pub workspace_id: String,
    pub title: String,
    pub position: i64,
    pub active_view: String,
    pub command_text: String,
    pub last_command: Option<String>,
}

/// 결정적 분석 요청의 저장되는 UI 안전 기록. 런타임 소스 위치와
/// credential은 일부러 여기에 남기지 않는다.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisOperationRecord {
    pub operation: String,
    pub parameters: Value,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisPlanRecord {
    pub source_ids: Vec<String>,
    pub operations: Vec<AnalysisOperationRecord>,
    pub result_limit: u64,
    /// 제한된 엔진 간 join 전에 실행하는 소스 쪽 축약.
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    pub source_operations: std::collections::BTreeMap<String, Vec<AnalysisOperationRecord>>,
}

/// 라이브러리 중립 차트 계약. `reason` 뒤의 필드는 ECharts renderer를 위해
/// 더했다. 저장된 결과와 대시보드를 계속 읽을 수 있도록 선택적이다.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ChartSpecRecord {
    pub kind: String,
    pub title: String,
    pub columns: Vec<String>,
    pub rows: Vec<Value>,
    pub x_field: Option<String>,
    pub y_fields: Vec<String>,
    pub reason: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub encoding: Option<ChartEncodingRecord>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub options: Option<ChartOptionsRecord>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub field_labels: Option<std::collections::BTreeMap<String, String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub units: Option<std::collections::BTreeMap<String, String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub truncated: Option<bool>,
    /// 요청한 차트를 그릴 수 없었던 이유(그때 spec은 표다).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unavailable_reason: Option<String>,
    /// 결과 컬럼의 의미(시간 단위, 주기, 비율 척도, 코드 값의 뜻). sidecar `result_meanings`가 정하고 화면은 값 모양을
    /// 추측하지 않고 이것을 쓴다. 의미를 기록하기 전의 결과와 카드에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub field_meanings: Option<std::collections::BTreeMap<String, FieldMeaningRecord>>,
    /// 사용자가 요청했지만 이 차트에 쓸 수 없어 기본 모양으로 그린 모양의 이름(사용자 언어). 예전 결과에는 없다.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub unsupported_looks: Vec<String>,
    /// 지표 카드의 이전 기간 값(sidecar `previous_value`): 같은 질의를 바로 앞 같은 길이 기간으로 다시 계산한 값과 그 기간.
    /// 비교할 수 없는 카드와 예전 결과에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub comparison: Option<ChartComparisonRecord>,
}

/// 지표 카드의 이전 기간 값과 적용한 이전 기간(하나).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ChartComparisonRecord {
    pub value: serde_json::Number,
    pub periods: Vec<AppliedPeriodRecord>,
}

/// 대시보드 새로고침이 새 결과로 다시 정한 카드 표시 정보(sidecar `_card_chart_rows`, wire 형식이 아니다).
/// `field_meanings`가 빈 목록이면 "의미를 정했고 해당 컬럼이 없다"이다. `units`가 없으면(예전 응답) 저장된 단위를 둔다.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct RefreshedCardDisplay {
    pub field_meanings: std::collections::BTreeMap<String, FieldMeaningRecord>,
    pub units: Option<std::collections::BTreeMap<String, String>>,
    /// 지표 카드의 이전 기간 값을 다시 계산한 것. 없으면 카드에서 비교를 지운다(새 결과와 맞지 않는 옛 비교를 두지 않는다).
    pub comparison: Option<ChartComparisonRecord>,
}

/// 결과 컬럼 하나의 의미. 종류에 맞는 값 하나만 있다(TIME은 단위를 모르면 없음).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct FieldMeaningRecord {
    pub kind: FieldMeaningKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub grain: Option<TimeGrain>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cycle: Option<TimeCycle>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scale: Option<RateScale>,
    /// CODE: 저장된 값마다 사용자가 메타데이터에 적은 뜻. 화면이 값 대신 보인다(결과 값은 그대로다).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub values: Option<std::collections::BTreeMap<String, String>>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum FieldMeaningKind {
    Time,
    Cycle,
    Measure,
    Code,
}

/// 시간 값이 뜻하는 단위. INSTANT는 자르지 않은 시각이다.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum TimeGrain {
    Year,
    Quarter,
    Month,
    Week,
    Day,
    Hour,
    Minute,
    Instant,
}

/// 주기 번호(시각, 요일, 월, 분기).
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum TimeCycle {
    HourOfDay,
    DayOfWeek,
    MonthOfYear,
    QuarterOfYear,
}

/// 비율 값의 척도: PERCENT는 0~100, FRACTION은 0~1(표시할 때만 100을 곱한다).
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum RateScale {
    Percent,
    Fraction,
}

/// x/y 밖의 차트 역할을 맡는 결과 컬럼.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ChartEncodingRecord {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub series: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub size: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub hierarchy: Vec<String>,
    /// 콤보 차트에서 선으로 그리는 측정값(y 필드의 일부, 나머지는 막대).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub lines: Vec<String>,
}

/// 사용자가 요청할 수 있는 표시 옵션. 그 밖은 계약에 들어가지 않는다.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ChartOptionsRecord {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub orientation: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stack: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub donut: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sort: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub colors: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub legend: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub value_labels: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub gridlines: Option<bool>,
    /// 막대 두께(thin, normal, thick): 막대 계열의 표시 옵션. 예전 결과에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bar_width: Option<String>,
    /// 100% 누적(막대·영역): 범주마다 합을 100%로 그린다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub percent: Option<bool>,
    /// 둘째 값(콤보는 선)을 오른쪽 보조 축에: 사용자가 요청했거나, 값이 둘이고 크기가 크게 다를 때(막대·선·영역·콤보).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub secondary_axis: Option<bool>,
    /// 선 굵기(thin, normal, thick).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub line_width: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub markers: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub smooth: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub step: Option<bool>,
    /// 분산형 점 크기(small, normal, large).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub point_size: Option<String>,
    /// 분산형의 점을 결과 순서대로 잇는다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub connect_points: Option<bool>,
    /// 방사형 모양을 채운다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub fill: Option<bool>,
}

impl ChartSpecRecord {
    /// 차트가 그리는 데 쓰는 모든 결과 컬럼(x, y, 다른 역할).
    pub fn role_fields(&self) -> Vec<&String> {
        let mut fields: Vec<&String> = self.x_field.iter().chain(self.y_fields.iter()).collect();
        if let Some(encoding) = &self.encoding {
            fields.extend(encoding.series.iter().chain(encoding.size.iter()).chain(encoding.hierarchy.iter()).chain(encoding.lines.iter()));
        }
        fields
    }
}

/// 대시보드 카드의 마지막 다시 만들기가 실패한 이유. 분류만
/// 경계를 넘으며, 드라이버와 파일 시스템 메시지는 대시보드에 닿지 않는다.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum DashboardTileRefreshError {
    SourceUnavailable,
    FieldsChanged,
    RefreshFailed,
    /// 원본 DB에 연결하지 못했다(2026-12-18). 같은 연결의 다른 카드도 같은 이유로 끝난다.
    SourceUnreachable,
    /// 새로 고침 전체 시간 한도 안에 이 카드까지 계산하지 못했다(2026-12-18).
    TimedOut,
}

impl DashboardTileRefreshError {
    pub(crate) fn database_value(self) -> &'static str {
        match self {
            Self::SourceUnavailable => "SOURCE_UNAVAILABLE",
            Self::FieldsChanged => "FIELDS_CHANGED",
            Self::RefreshFailed => "REFRESH_FAILED",
            Self::SourceUnreachable => "SOURCE_UNREACHABLE",
            Self::TimedOut => "TIMED_OUT",
        }
    }

    /// 저장된 값. 모르는 값(이후 버전)은 일반 실패로 읽는다: 카드는 마지막 결과와 함께 보인다.
    pub(crate) fn from_database_value(value: &str) -> Self {
        match value {
            "SOURCE_UNAVAILABLE" => Self::SourceUnavailable,
            "FIELDS_CHANGED" => Self::FieldsChanged,
            "SOURCE_UNREACHABLE" => Self::SourceUnreachable,
            "TIMED_OUT" => Self::TimedOut,
            _ => Self::RefreshFailed,
        }
    }
}

/// 결과가 적용한 기간의 종류(만들기 창의 표시, 2026-12-18): 새로 고칠 때마다 오늘 기준으로 다시 계산하는 상대 기간이 하나라도
/// 있으면 ROLLING, 고정 기간만 있으면 FIXED, 기간이 없으면 NONE.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum ChartPeriodKind {
    Rolling,
    Fixed,
    #[default]
    None,
}

impl ChartPeriodKind {
    pub(crate) fn of(periods: &[AppliedPeriodRecord]) -> Self {
        if periods.iter().any(|period| period.relative.is_some()) {
            Self::Rolling
        } else if periods.is_empty() {
            Self::None
        } else {
            Self::Fixed
        }
    }
}

/// 다시 계산할 수 없어 대시보드에 넣지 않는 결과의 이유(2026-12-18). 만들기 창은 그 결과를 이유와 함께 끄고, 넣기 요청도 거절한다.
/// 저장 계획으로 계산할 수 없음(읽을 수 없거나 쓰는 소스가 없음), 계획이 쓰는 데이터 소스가 프로젝트에서 지워짐, 파일 소스의 파일이 없음. 원격 DB가 지금 꺼진 것은 여기서 알 수 없다
/// (넣은 뒤 계산할 때 카드 실패로 보인다).
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum ChartRecomputeBlock {
    PlanUnusable,
    SourceRemoved,
    SourceFileMissing,
}

/// 대시보드 판의 가로 칸 수와 카드 한 장의 세로 줄 상한(2026-12-19 칸 크기). 카드는 가로 1~12칸, 세로 1~12줄을 차지한다.
pub const DASHBOARD_GRID_COLUMNS: u8 = 12;
pub const DASHBOARD_TILE_MAX_ROWS: u8 = 12;

/// 예전 카드 크기 단계(2026-12-18~19 사이에 저장된 값과 그때의 기록). 읽을 때만 쓰며 가로 칸 수(`columns`)로 바꾼다.
/// 새로 저장하지 않는다(크기는 `DashboardTile::width`·`height`).
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum DashboardTileSize {
    Small,
    Medium,
    Wide,
}

impl DashboardTileSize {
    /// 12칸 판에서 이 단계가 차지하던 몫(4칸 판의 1·2·4칸)과 같은 가로 칸 수.
    pub fn columns(self) -> u8 {
        match self {
            Self::Small => 3,
            Self::Medium => 6,
            Self::Wide => 12,
        }
    }

    /// 저장된 값. 모르는 값은 자동 크기.
    pub(crate) fn from_database_value(value: Option<&str>) -> Option<Self> {
        match value {
            Some("SMALL") => Some(Self::Small),
            Some("MEDIUM") => Some(Self::Medium),
            Some("WIDE") => Some(Self::Wide),
            _ => None,
        }
    }
}

/// 카드 정리 저장 요청의 카드 하나: 순서는 목록 순서, 크기는 가로 칸 수(1~`DASHBOARD_GRID_COLUMNS`)와 세로 줄 수
/// (1~`DASHBOARD_TILE_MAX_ROWS`). 크기가 없으면 화면이 카드 종류로 정한다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct DashboardTileArrangeInput {
    pub tile_id: String,
    #[serde(default)]
    pub width: Option<u8>,
    #[serde(default)]
    pub height: Option<u8>,
}

/// 대시보드를 다시 계산한 계기(기록에 남는다): 만들 때, 화면을 열 때(마지막 계산이 1분보다 오래됐을 때), "새로 고침".
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum DashboardSnapshotTrigger {
    Created,
    Open,
    Manual,
}

impl DashboardSnapshotTrigger {
    pub(crate) fn database_value(self) -> &'static str {
        match self {
            Self::Created => "CREATED",
            Self::Open => "OPEN",
            Self::Manual => "MANUAL",
        }
    }

    pub(crate) fn from_database_value(value: &str) -> Self {
        match value {
            "CREATED" => Self::Created,
            "OPEN" => Self::Open,
            _ => Self::Manual,
        }
    }
}

/// 새로 고침 기록 목록의 한 줄(tests/fixtures/contracts/dashboard-snapshot.json): 언제, 왜, 카드 몇 장 중 몇 장이 실패했는지.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct DashboardSnapshotSummary {
    pub id: String,
    pub dashboard_id: String,
    pub taken_at: String,
    pub trigger: DashboardSnapshotTrigger,
    pub card_count: u32,
    pub failed_count: u32,
}

/// 지난 새로 고침 한 번의 판: 그때 카드들의 모습 그대로(읽기 전용).
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DashboardSnapshot {
    #[serde(flatten)]
    pub summary: DashboardSnapshotSummary,
    pub cards: Vec<DashboardTile>,
}

/// 대시보드 "차트 가져오기" 목록의 한 줄(2026-12-03): 프로젝트의 어느 채팅에서 만든 결과인지와 넣으면 카드에 보일 차트의
/// 종류·제목(tests/fixtures/contracts/project-charts.json). `question`은 AIDA가 계산한 질문(이어 읽은 질문이면 완결 질문).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct ProjectChart {
    pub run_id: String,
    pub chat_id: String,
    pub chat_title: String,
    pub question: String,
    pub chart_kind: String,
    pub chart_title: String,
    pub created_at: String,
    /// 사용자가 맞는 답으로 저장한 결과.
    #[serde(default)]
    pub saved: bool,
    /// 결과가 적용한 기간의 종류(만들기 창이 "열 때마다 오늘 기준"/"고정 기간"으로 보인다).
    #[serde(default)]
    pub period_kind: ChartPeriodKind,
    /// 다시 계산할 수 없는 결과면 그 이유(만들기 창이 고르지 못하게 끈다). 없으면 넣을 수 있다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub blocked: Option<ChartRecomputeBlock>,
}

/// 프로젝트 대시보드의 카드 하나. 카드는 만들어진 분석 계획과 마지막으로
/// 렌더링한 차트를 유지한다.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DashboardTile {
    pub id: String,
    pub dashboard_id: String,
    pub position: i64,
    pub source_run_id: Option<String>,
    pub request_text: String,
    pub chart_spec: ChartSpecRecord,
    pub snapshot_at: String,
    #[serde(default)]
    pub refresh_error: Option<DashboardTileRefreshError>,
    /// 카드가 결과의 어느 부분을 보여 주는지. 범위를 기록하기 전에 저장한
    /// 카드에는 없다.
    #[serde(default)]
    pub scope: Option<DashboardTileScope>,
    /// 카드가 저장한 분석 계획. 화면이 답 화면과 같은 규칙으로 시간 컬럼을
    /// 정하는 데 쓴다. Rust는 해석하지 않고 전달만 한다. 읽을 수 없는 저장
    /// 계획과 이전 payload에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub plan: Option<AnalysisPlanRecord>,
    /// AIDA가 계산한 질문(이어 읽은 질문은 앞 답의 대상을 채운 완결 질문, `planning.followUp.question`). 카드가 무엇을 셌는지
    /// 한 줄로 보인다. 이어 읽지 않은 질문과 이 기록 전의 카드에는 없다(화면은 `requestText`를 쓴다).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub question: Option<String>,
    /// 사용자가 정한 가로 칸 수(12칸 판). 없으면 화면이 카드 종류로 정한다(tests/fixtures/contracts/project-dashboard.json).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub width: Option<u8>,
    /// 사용자가 정한 세로 줄 수. 없으면 화면이 카드 종류로 정한다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub height: Option<u8>,
    /// 예전 크기 단계(읽기만, 예전 기록의 카드): `with_legacy_size`가 `width`로 옮긴다. 다시 내보내지 않는다.
    #[serde(default, skip_serializing)]
    pub size: Option<DashboardTileSize>,
    /// 사용자가 붙인 카드 이름. 없으면 차트 제목을 쓴다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    /// 카드 편집기로 만든 카드의 정의("카드 편집"으로 다시 연다). 채팅 결과에서 온 카드에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub definition: Option<MetricDefinition>,
}

impl DashboardTile {
    /// 예전 크기 단계만 있는 카드(그때 남긴 기록)는 같은 몫의 가로 칸 수로 읽는다. 칸 크기가 있으면 그대로.
    pub fn with_legacy_size(mut self) -> Self {
        if self.width.is_none() {
            self.width = self.size.map(DashboardTileSize::columns);
        }
        self.size = None;
        self
    }
}

/// 대시보드 카드 편집기의 정의(tests/fixtures/contracts/metric-definition.json): 시작 테이블, 이을 테이블(사용자가 고른 키),
/// 날짜 조건, 그 밖의 조건, 값 여러 개(계산 값 포함), 나눌 기준 여러 개, 남길 개수(큰 쪽·작은 쪽 N개 또는 N%), 차트 종류.
/// Rust는 모양만 읽고 범위·조합·필드 검사와 질의 작성은 sidecar(`metric_builder`)가 한다. 첫 모양(값 하나·`groupBy`·`limit`)으로
/// 저장된 카드는 `dashboard_repository`가 읽을 때 이 모양으로 옮긴다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct MetricDefinition {
    pub source_id: String,
    #[serde(default)]
    pub joins: Vec<MetricJoin>,
    pub period: Option<MetricPeriod>,
    #[serde(default)]
    pub filters: Vec<MetricFilter>,
    pub measures: Vec<MetricMeasure>,
    #[serde(default)]
    pub groups: Vec<MetricGroup>,
    pub rank: Option<MetricRank>,
    pub chart: MetricChart,
    /// 문서형 컬렉션(MongoDB) 카드에서 배열마다 사용자가 고른 읽는 법(tests/fixtures/contracts/metric-definition-arrays.json).
    /// 테이블 카드와 이 필드가 생기기 전에 저장한 카드에는 없다. 경로가 그 컬렉션의 배열인지는 sidecar(`mongo_card`)가 확인한다.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub arrays: Vec<MetricArrayChoice>,
}

/// 배열 하나를 카드가 읽는 법: 펼치기(원소 하나가 한 행), 원소 개수, 포함 여부(조건만), 첫 값.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum MetricArrayHandling {
    Unwind,
    Size,
    Any,
    First,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct MetricArrayChoice {
    pub path: String,
    pub handling: MetricArrayHandling,
}

impl MetricDefinition {
    /// 카드가 읽는 테이블: 시작 테이블, 이은 순서.
    pub fn source_ids(&self) -> Vec<String> {
        std::iter::once(self.source_id.clone()).chain(self.joins.iter().map(|join| join.source_id.clone())).collect()
    }
}

/// 어느 테이블(소스 id)의 어느 컬럼인지.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct MetricFieldRef {
    pub source_id: String,
    pub field: String,
}

/// 이을 테이블과 잇는 키. `keep_unmatched`면 짝이 없는 앞 테이블 행도 남긴다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct MetricJoin {
    pub source_id: String,
    pub on: Vec<MetricJoinKey>,
    pub keep_unmatched: bool,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct MetricJoinKey {
    pub left: MetricFieldRef,
    pub right: MetricFieldRef,
}

/// 값 하나: 집계(`kind`, 개수가 아니면 필드) 또는 이름을 붙인 계산 값(`kind` = EXPRESSION).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(untagged)]
pub enum MetricMeasure {
    Expression { kind: MetricMeasureKind, name: String, expression: MetricExpression },
    Aggregate { kind: MetricMeasureKind, field: Option<MetricFieldRef> },
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum MetricMeasureKind {
    Count,
    CountDistinct,
    Sum,
    Avg,
    Min,
    Max,
    Expression,
}

/// 계산 값 식 나무의 마디: 사칙연산, 집계, 수(10진 글자).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(untagged)]
pub enum MetricExpression {
    Operation { operator: MetricExpressionOperator, left: Box<MetricExpression>, right: Box<MetricExpression> },
    Aggregate { aggregate: MetricMeasureKind, field: Option<MetricFieldRef> },
    Number { number: String },
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum MetricExpressionOperator {
    Add,
    Sub,
    Mul,
    Div,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct MetricGroup {
    pub field: MetricFieldRef,
    /// 시간 필드를 묶는 단위. 시간이 아닌 기준은 null.
    pub grain: Option<MetricTimeGrain>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum MetricTimeGrain {
    Day,
    Week,
    Month,
    Quarter,
    Year,
}

/// 남길 개수: `by`번째 값의 큰 쪽(TOP)·작은 쪽(BOTTOM)에서 `count`개 또는 `percent`%(둘 중 하나).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct MetricRank {
    pub direction: MetricRankDirection,
    #[serde(default)]
    pub by: u8,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub count: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub percent: Option<f64>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum MetricRankDirection {
    Top,
    Bottom,
}

/// 날짜 조건: 상대 기간(`relative`) 또는 날짜 범위(`start`·`end`, 끝 포함) 중 하나.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct MetricPeriod {
    pub field: MetricFieldRef,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub relative: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub start: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub end: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct MetricFilter {
    pub field: MetricFieldRef,
    pub operator: MetricFilterOperator,
    /// 비교할 값(글자나 숫자). 연산자에 맞는 개수인지는 sidecar가 확인한다.
    #[serde(default)]
    pub values: Vec<Value>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum MetricFilterOperator {
    Eq,
    Ne,
    In,
    NotIn,
    Gt,
    Gte,
    Lt,
    Lte,
    IsNull,
    NotNull,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum MetricChart {
    Table,
    Metric,
    Bar,
    Line,
    Area,
    Pie,
    Combo,
    Scatter,
    Heatmap,
    Treemap,
    Sunburst,
    Funnel,
    Pareto,
    Waterfall,
    Radar,
    Sankey,
}

/// 단계마다 남는 행 수(카드 편집기의 빈칸 아래 숫자): 시작 테이블, 이은 뒤, 조건 뒤, 묶음 수(기준이 있을 때). 원본 행은 보이지 않는다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct MetricSteps {
    pub rows: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub joined_rows: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub kept_rows: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub groups: Option<u64>,
}

/// sidecar `metric-preview`의 응답(tests/fixtures/contracts/metric-preview.json): 확인한 정의, 저장할 계획, 채팅 답과 같은 모양의
/// 결과(`chartSpec`, 적용 기간), 카드 제목, 단계 수(세지 못하면 null). 화면은 미리 보기로 보이고, 카드로 넣거나 고칠 때 Rust가 같은 응답을 저장한다.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct MetricPreview {
    pub definition: MetricDefinition,
    pub plan: AnalysisPlanRecord,
    pub result: AnalysisResultRecord,
    pub title: String,
    #[serde(default)]
    pub steps: Option<MetricSteps>,
}

/// sidecar `metric-estimate`의 응답(tests/fixtures/contracts/metric-estimate.json): 카드로 넣을 때 실행할 질의의 예상 비용.
/// 질의마다 요금이 붙지 않는 소스(로컬 파일·일반 DB)는 `estimate`가 null이다. 실행하지 않으므로 요금이 없다(BigQuery dry run).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct MetricEstimate {
    pub estimate: Option<QueryCostEstimate>,
}

/// 예상 비용 하나: 종류와 그 종류의 양, 연결에 걸린 질의당 상한(없으면 null), 어느 질의든 상한을 넘어 거절될지.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct QueryCostEstimate {
    pub kind: QueryCostKind,
    pub amount: u64,
    pub limit: Option<u64>,
    pub exceeds_limit: bool,
}

/// 비용의 종류(클라우드마다 청구 방식이 다르다). `BYTES_READ`: 읽을 바이트(BigQuery on-demand).
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum QueryCostKind {
    BytesRead,
}

/// 카드가 보여 주는 분석 결과의 부분. 카드는 제한된 수의 행을 유지하므로
/// 제한된 결과는 제한됐다고 표시해야 한다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct DashboardTileScope {
    pub shown_rows: u64,
    /// 결과가 보고했다면 전체 결과의 행 수.
    #[serde(default)]
    pub total_rows: Option<u64>,
    /// 카드가 결과의 모든 행을 보여 주지 않으면 true.
    pub truncated: bool,
    pub coverage: String,
    /// 카드의 질의가 마지막으로 적용한 기간(사용자 현지 시각 [start, end)). 상대 기간은 새로고침 시각으로 다시
    /// 계산한 것이다. 기간이 없는 질의와 이 기록을 남기기 전의 카드에는 없다.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub periods: Vec<AppliedPeriodRecord>,
}

/// 질의가 적용한 기간 하나(sidecar `sql_periods`의 기록): 기준 필드, 현지 시각 [start, end), 상대 기간이면 그 토큰.
/// 고정 값과의 비교로 쓴 기간(`<=2021-12-31` 등)은 `comparison`이 있다: 열린 범위는 있는 쪽 경계만, `<>`와 시점 비교는
/// 경계 없이 comparison만 둔다(`tests/fixtures/contracts/period-comparison.json`). 예전 기록은 언제나 start와 end가 있다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AppliedPeriodRecord {
    pub field: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub start: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub end: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub relative: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub comparison: Option<PeriodComparison>,
}

impl AppliedPeriodRecord {
    /// 기록의 모양이 맞는지(sidecar `sql_periods._fixed_record`와 같은 규칙): 비교가 아니면 start와 end가 둘 다 있어야 하고,
    /// 비교로 쓴 기간은 경계가 없어도 된다(<>, 시점 비교). 필드만 있는 기록은 받지 않는다.
    pub fn is_well_formed(&self) -> bool {
        self.comparison.is_some() || (self.start.is_some() && self.end.is_some())
    }
}

/// 비교로 쓴 기간의 연산자(<, <=, >, >=, =, <>)와 비교한 값(사용자 현지 달력의 단위나 시점 글).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct PeriodComparison {
    pub operator: String,
    pub value: String,
}

/// 사용자가 추가한 분석 결과로 구성한 프로젝트 범위 대시보드.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ProjectDashboard {
    pub id: String,
    pub workspace_id: String,
    pub name: String,
    pub created_at: String,
    pub updated_at: String,
    /// 마지막으로 다시 계산한 시각(가장 최근 기록). 한 번도 계산하지 않은 대시보드(예전 판)에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub refreshed_at: Option<String>,
    pub tiles: Vec<DashboardTile>,
}

/// 차트 이미지를 쓴 곳. 경로는 사용자 자신의 위치(세션 차트 폴더나
/// 사용자가 고른 폴더)이며 사용자에게 다시 보여 준다.
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SavedChartImage {
    pub path: String,
    pub file_name: String,
}

/// 제한된 분석 결과에 붙는 버전 있는 provenance graph. 중첩 문서는
/// 일부러 JSON 값으로 두어서 이전/이후 sidecar가 데이터베이스 migration 없이
/// 개별 근거 필드를 바꿀 수 있게 한다.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ProvenanceBundleRecord {
    pub version: String,
    pub investigation_id: String,
    pub source_scopes: Vec<Value>,
    pub executions: Vec<Value>,
    pub result_artifacts: Vec<Value>,
    pub evidence: Vec<Value>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisResultRecord {
    pub source_ids: Vec<String>,
    pub executor: String,
    pub columns: Vec<String>,
    pub rows: Vec<Value>,
    pub row_limit: u64,
    #[serde(default)]
    pub row_count: u64,
    pub truncated: bool,
    pub scanned_rows: u64,
    pub scan_limited: bool,
    pub applied_operations: Vec<String>,
    pub coverage: String,
    pub execution_detail: Value,
    #[serde(default)]
    pub chart_spec: Option<ChartSpecRecord>,
    /// 제한된 조사 루프가 만든 선택적 근거 기반 해석. 결과 JSON 안에 두어서
    /// 기존 analysis_runs 행과 예전 데이터베이스와의
    /// 호환을 유지한다.
    #[serde(default)]
    pub insight: Option<Value>,
    /// 조사가 결론에 어떻게 이르렀는지 보여 주기 위한 선택적 단계
    /// 메타데이터. 런타임 소스 위치는 넣지 않는다.
    #[serde(default)]
    pub investigation: Option<Value>,
    /// 선택적인 버전 있는 근거/provenance graph. 예전 분석 실행을 계속 읽을 수 있도록
    /// 기존 결과 JSON 안에 저장한다.
    #[serde(default)]
    pub provenance: Option<ProvenanceBundleRecord>,
    /// 데스크톱이 이 결과를 저장할 때 선택한 각 소스의 schema fingerprint.
    /// 예전 실행에는 없으므로 오래됨으로 보고되지 않는다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source_schema_fingerprints: Option<std::collections::BTreeMap<String, String>>,
    /// 어느 모델이 실행을 계획했는지, 그 가정/대응 못한 용어와 사용량.
    /// GPT로 계획한 실행에만 있다. 예전 결과도 계속 읽을 수 있다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub planning: Option<Value>,
    /// 집계 뒤에 어떤 단계가 돌았는지: insight(요청이 why를 물음)와 chart(요청이
    /// 차트를 요청함). 예전 결과에는 없으며 계속 읽을 수 있다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub routing: Option<AnalysisRoutingRecord>,
    /// 결과 컬럼별 표시 이름(planner의 것, 없으면 메타데이터, 없으면 이름).
    /// 예전 결과에는 없으며 계속 읽을 수 있다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub column_labels: Option<std::collections::BTreeMap<String, String>>,
    /// insight가 돌지 않았을 때의 답 문장: 결과 행으로 채운 템플릿, 또는
    /// sidecar가 쓴 요약. 예전 결과에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub answer: Option<AnalysisAnswerRecord>,
    /// 화면이 읽기 쉽게 그릴 답의 조각(답 문장·목록 항목·안내). `answer.text`와 같은 내용이며, 예전 결과에는 없다
    /// (`tests/fixtures/contracts/analysis-answer.json`의 `answerParts`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub answer_parts: Option<AnalysisAnswerParts>,
}

/// 답의 조각: 답 문장(목록만 있는 요약이면 없음), 목록형 결과의 항목, 참고·확인 필요 안내(한 줄씩).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisAnswerParts {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lead: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub list: Option<AnalysisAnswerList>,
    /// 모든 행에서 값이 같은 분류. 예전 결과에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub fixed: Option<Vec<AnalysisAnswerFixedValue>>,
    /// 한 줄 목록으로 읽히지 않는 결과의 표(`list` 대신). 예전 결과에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub table: Option<AnalysisAnswerTable>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub notes: Option<Vec<String>>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisAnswerFixedValue {
    pub label: String,
    pub value: String,
}

/// 답 표: 열(이름 먼저, 값 나중), 앞 행들의 글, 순위 여부, 나머지 행 수.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisAnswerTable {
    pub columns: Vec<AnalysisAnswerTableColumn>,
    pub ranked: bool,
    pub more: u64,
    pub rows: Vec<Vec<String>>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisAnswerTableColumn {
    pub label: String,
    /// 값 열이면 true(오른쪽 정렬), 행의 이름이면 false.
    pub value: bool,
}

/// 목록형 결과의 항목(앞 몇 개)과 나머지 개수. 값 글은 sidecar가 답 문장과 같은 서식으로 채운다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisAnswerList {
    /// 항목 값의 이름(값 컬럼마다 하나).
    pub value_labels: Vec<String>,
    /// 순위로 정렬한 결과면 true(화면이 순위 번호를 단다).
    pub ranked: bool,
    /// 나열하지 않은 나머지 항목 수(상세 결과표에서 본다).
    pub more: u64,
    pub items: Vec<AnalysisAnswerListItem>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisAnswerListItem {
    pub name: String,
    pub values: Vec<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisRoutingRecord {
    /// 해석 경로 판단. 예전 결과(2026-11-15 이전)에만 있다. 새 실행은 차트 판단만 보낸다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub insight: Option<bool>,
    pub chart: bool,
    /// 사용자가 이 답을 대시보드에 넣어 달라고 했다(그때만 있다). 데스크톱이 답을 저장한 뒤 카드로 추가한다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dashboard: Option<bool>,
    /// 사용자가 말한 대시보드 이름(없으면 기본 이름으로 새로 만든다).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dashboard_name: Option<String>,
}

/// `kind`는 "TEMPLATE"(결과 값을 넣은 planner의 문장) 또는 "SUMMARY"
/// (템플릿이 없거나 맞지 않아 sidecar가 쓴 것).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisAnswerRecord {
    pub text: String,
    pub kind: String,
    /// 답을 어떻게 계산했는지(planner의 말, 답 앞에 보임). 예전 실행에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub approach: Option<String>,
    /// 결과가 달랐던 질문의 다른 읽기: `{approach, text}`, 답 뒤에 보인다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub alternative: Option<AnalysisAlternativeAnswer>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisAlternativeAnswer {
    pub approach: String,
    pub text: String,
}

/// 요청의 측정값에 대해 AIDA가 한 질문에 사용자가 한 답(계획 결과
/// NEEDS_CLARIFICATION): 같은 요청과 함께 다시 보내서, sidecar가 그 답으로 계획하고
/// 다시 묻지 않게 한다. 공유 fixture: `tests/fixtures/contracts/analysis-clarification.json`.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisClarificationAnswer {
    pub question: String,
    pub answer: String,
}

/// 한 메시지에서 계산하는 질문 수 상한(sidecar `follow_up.MAX_QUESTIONS`와 같다, 2026-12-02 사용자 결정).
pub const MAX_GROUP_QUESTIONS: usize = 7;

/// 한 메시지의 여러 질문 중 하나를 계산하는 요청의 묶음 정보(sidecar `request_group.py`, 결과의 `planning.requestGroup`).
/// 데스크톱이 질문마다 싣고, 화면은 실패한 질문 하나를 다시 계산할 때 같은 값을 보낸다.
/// 공유 fixture: `tests/fixtures/contracts/analysis-request-group.json`.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisRequestGroup {
    pub id: String,
    pub text: String,
    pub index: usize,
    pub total: usize,
    #[serde(default)]
    pub depends_on: Vec<usize>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub skipped: Vec<String>,
}

impl AnalysisRequestGroup {
    /// sidecar와 같은 검사(묶음 id 64자, 원래 메시지 1~4,000자, 질문 수 2~MAX_GROUP_QUESTIONS, 번호는 질문 수 안,
    /// 기대는 질문은 앞 질문만)를 통과한 값, 또는 오류.
    pub fn validated(&self) -> Result<Self, String> {
        let text = self.text.trim();
        if self.id.trim().is_empty() || self.id.len() > 64 {
            return Err("The question group id is invalid.".to_string());
        }
        if text.is_empty() || text.len() > 4_000 {
            return Err("Analysis requests must contain 1 to 4,000 characters.".to_string());
        }
        if !(2..=MAX_GROUP_QUESTIONS).contains(&self.total) || self.index >= self.total {
            return Err("The question is not part of its group.".to_string());
        }
        if self.depends_on.iter().any(|earlier| *earlier >= self.index) {
            return Err("A question can only need earlier questions of its group.".to_string());
        }
        if self.skipped.iter().any(|item| item.trim().is_empty() || item.chars().count() > 1_200) {
            return Err("The skipped questions of the group are invalid.".to_string());
        }
        let mut depends_on = self.depends_on.clone();
        depends_on.sort_unstable();
        depends_on.dedup();
        Ok(Self { text: text.to_string(), depends_on, ..self.clone() })
    }
}

/// clarification이 담는 가장 긴 질문이나 답(sidecar도 같은 방식으로 제한한다).
pub const MAX_CLARIFICATION_CHARS: usize = 300;

impl AnalysisClarificationAnswer {
    /// trim하고 제한한 값(각각 1에서 MAX_CLARIFICATION_CHARS자), 또는 사용자가 읽을 수 있는 오류.
    pub fn validated(&self) -> Result<Self, String> {
        let question = self.question.trim();
        let answer = self.answer.trim();
        for text in [question, answer] {
            if text.is_empty() || text.chars().count() > MAX_CLARIFICATION_CHARS {
                return Err(format!("A clarification must contain 1 to {MAX_CLARIFICATION_CHARS} characters."));
            }
        }
        Ok(Self { question: question.to_string(), answer: answer.to_string() })
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AnalysisRun {
    pub id: String,
    pub tab_id: String,
    pub workspace_id: String,
    pub request_text: String,
    pub selected_source_ids: Vec<String>,
    pub plan: AnalysisPlanRecord,
    pub result: AnalysisResultRecord,
    pub repaired: bool,
    pub repair_note: Option<String>,
    pub created_at: String,
    /// 사용자가 이 답을 맞다고 표시한 때. 확인된 답만 풀이 예시로 재사용한다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub confirmed_at: Option<String>,
    /// 이 결과를 만든 뒤 schema가 바뀐 선택 소스(실행을 불러올 때
    /// 계산하며 저장하지 않는다).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub stale_source_ids: Vec<String>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceState {
    pub workspaces: Vec<Workspace>,
    pub selected_workspace_id: Option<String>,
    pub selected_tab_id: Option<String>,
    pub tabs: Vec<AnalysisTab>,
    pub analysis_runs: Vec<AnalysisRun>,
    /// 선택한 프로젝트의 대시보드(채팅 세션 하나의 것이 아님).
    #[serde(default)]
    pub project_dashboards: Vec<ProjectDashboard>,
    pub data_sources: Vec<DataSource>,
    pub schema_profiles: Vec<SchemaProfile>,
    pub log_parser_profiles: Vec<LogParserProfile>,
    /// 애플리케이션 전체 profile은 선택한 Workspace와 무관하게 불러와서
    /// 프로젝트와 세션을 넘어 재사용할 수 있게 한다.
    #[serde(default)]
    pub global_metadata_profiles: Vec<GlobalMetadataProfile>,
    #[serde(default)]
    pub global_metadata_settings: GlobalMetadataSettings,
    pub selected_data_source_id: Option<String>,
    pub preferences: AppPreferences,
    /// 선택한 프로젝트 소스에 대한 메모와 AIDA가 그것에서 이해한 것.
    #[serde(default)]
    pub source_notes: Vec<SourceNote>,
    /// 선택한 프로젝트의 마지막 수동 구조 검사(`check_source_changes`). 검사 전에는 없다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub schema_check: Option<SchemaCheck>,
    /// 연결 시 관찰한 선택 프로젝트 소스의 저장값: `{sourceId: {field: [value]}}`.
    /// 메타데이터 편집기가 아무도 의미를 적지 않은 코드를 가리킬 수 있게 한다. 관찰한 것이 없으면 없다.
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    pub observed_values: std::collections::BTreeMap<String, serde_json::Value>,
    /// 연결 시 관찰한 컬럼이 읽히는 방식(`{source: {field: {type?, storedAs?}}}`). 메타데이터 편집기에 보인다.
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    pub observed_columns: std::collections::BTreeMap<String, serde_json::Value>,
    /// 저장된 내용이 손상돼 읽지 못한 항목들. 나머지는 그대로 열리고, 화면은 그 자리에 안내를 보인다. 없으면 없다.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub unreadable_records: Vec<UnreadableRecord>,
    /// 저장된 클라우드 계정(프로젝트와 무관하게 앱 전체). 없으면 빈 목록이다.
    #[serde(default)]
    pub cloud_accounts: Vec<CloudAccountState>,
}

/// 읽지 못한 저장 항목의 종류.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum UnreadableRecordKind {
    /// 선택한 채팅의 답(`ownerId`: 채팅).
    Answer,
    /// 선택한 프로젝트의 데이터.
    DataSource,
    /// 대시보드의 카드(`ownerId`: 대시보드).
    DashboardCard,
    /// 저장해 둔 메타데이터·로그 형식 묶음.
    SavedProfile,
}

/// 저장된 내용이 손상돼 읽지 못한 항목 하나(`tests/fixtures/contracts/unreadable-records.json`). 저장 행은 고치거나 지우지 않는다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct UnreadableRecord {
    pub kind: UnreadableRecordKind,
    pub id: String,
    /// 답은 질문, 데이터·카드·묶음은 이름. 이름까지 읽지 못하면 "".
    pub name: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub created_at: Option<String>,
}

/// 저장 파일을 연 결과(`tests/fixtures/contracts/startup-state.json`). `RECOVERY`면 프로젝트 대신 복구 화면을 보인다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct StartupState {
    pub status: StartupStatus,
    /// `RECOVERY`일 때만: 열지 못한 이유.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<StartupProblem>,
    /// `RECOVERY`일 때 고를 수 있는 사본(최근 것부터).
    #[serde(default)]
    pub copies: Vec<SavedCopy>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum StartupStatus {
    Ready,
    Recovery,
}

/// 저장 파일을 열지 못한 이유.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum StartupProblem {
    /// 파일 내용이 손상됨.
    Damaged,
    /// 사본은 있는데 저장 파일이 없거나 비어 있음.
    Missing,
    /// 다른 프로그램이 쓰고 있거나 권한이 없어 지금 열 수 없음.
    Unavailable,
    /// 파일은 정상이지만 이 버전의 구조로 바꾸지 못함.
    UpdateFailed,
    /// 데이터 폴더를 쓸 수 없음. 사본도 볼 수 없다.
    FolderUnavailable,
}

/// 자동으로 남긴 저장 파일의 사본 하나.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct SavedCopy {
    pub id: String,
    /// UTC, ISO 8601.
    pub taken_at: String,
    pub trigger: SavedCopyTrigger,
    pub project_count: u32,
    pub chat_count: u32,
    pub dashboard_count: u32,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum SavedCopyTrigger {
    Daily,
    /// 다른 빌드의 AIDA가 처음 열기 직전.
    BeforeUpdate,
}

/// 등록된 테이블 하나가 추가되거나 마지막으로 새로 고친 뒤 바뀐 것.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct SourceSchemaChange {
    /// MISSING: 테이블이 데이터베이스에 더 이상 없다(또는 계정에 보이지 않는다). 그 밖에는 CHANGED.
    pub kind: String,
    #[serde(default)]
    pub added_columns: Vec<String>,
    #[serde(default)]
    pub removed_columns: Vec<String>,
    #[serde(default)]
    pub retyped_columns: Vec<String>,
    #[serde(default)]
    pub keys_changed: bool,
    /// 필드는 파일 문서의 표본에서 온다: 사실이 아니라 변화의 신호다.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub sampled: bool,
}

/// 선택한 프로젝트의 마지막 검사: id별 바뀐 소스와 검사한 데이터베이스에 새로 생긴 테이블.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct SchemaCheck {
    pub checked_at: String,
    #[serde(default)]
    pub sources: std::collections::BTreeMap<String, SourceSchemaChange>,
    #[serde(default)]
    pub new_tables: Vec<String>,
    /// 읽을 수 없었던 연결(그 소스는 마지막 상태를 유지하며 표시하지 않는다).
    #[serde(default)]
    pub unreachable: usize,
}

/// 소스를 아는 사람이 쓴 자유 텍스트와, sidecar가 그것에서 이해한 정의
/// (metrics, conditions, summary, noteHash). 이해하기 전에는 `definitions`가 null이다.
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SourceNote {
    pub source_id: String,
    pub note: String,
    #[serde(default)]
    pub definitions: Option<serde_json::Value>,
    pub updated_at: String,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SchemaProfile {
    pub id: String,
    pub workspace_id: String,
    pub name: String,
    pub format: String,
    pub structure_fingerprint: String,
    pub schema: SourceSchema,
    pub column_metadata: Vec<ColumnMetadata>,
    pub created_at: String,
    pub updated_at: String,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct LogParserProfile {
    pub id: String,
    pub workspace_id: String,
    pub name: String,
    pub format: String,
    pub field_bindings: Vec<EventFieldBinding>,
    pub created_at: String,
    pub updated_at: String,
}

/// 애플리케이션 전체 메타데이터 profile. schema 서명은 정확한 컬럼 이름/타입 집합을
/// 정렬된 순서로 담는다. 소스 안의 필드 순서는 상관없다.
#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct GlobalMetadataProfile {
    pub id: String,
    pub name: String,
    pub schema_signature: String,
    pub schema: SourceSchema,
    pub column_metadata: Vec<ColumnMetadata>,
    pub created_at: String,
    pub updated_at: String,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum GlobalMetadataApplyMode {
    Auto,
    Manual,
}

#[derive(Clone, Copy, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct GlobalMetadataSettings {
    pub apply_mode: GlobalMetadataApplyMode,
    pub binding_mode: GlobalMetadataBindingMode,
}

impl Default for GlobalMetadataSettings {
    fn default() -> Self {
        Self {
            apply_mode: GlobalMetadataApplyMode::Manual,
            binding_mode: GlobalMetadataBindingMode::Linked,
        }
    }
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct GlobalMetadataProfileCompatibility {
    pub source_id: String,
    pub global_metadata_profile_id: String,
    pub exact_match: bool,
    pub compatible: bool,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SchemaProfileFieldBinding {
    pub profile_field_name: String,
    pub source_field_name: Option<String>,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SchemaProfileCompatibility {
    pub source_id: String,
    pub schema_profile_id: String,
    pub exact_match: bool,
    pub compatible: bool,
    pub bindings: Vec<SchemaProfileFieldBinding>,
    pub unmatched_source_fields: Vec<String>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AppPreferences {
    pub theme: String,
    pub locale: String,
    /// 기준 시간대(`tests/fixtures/contracts/user-time-zone.json`): ""이면 PC 시간대, 아니면 "+09:00" 같은 UTC offset.
    pub user_time_zone: String,
    pub sidebar_sections: SidebarSections,
    pub llm_connection: LlmConnectionState,
    pub result_display: ResultDisplayPreferences,
    /// "메타데이터 AI 초안"(`tests/fixtures/contracts/metadata-ai-draft-setting.json`): 데이터를 연결하면 연결된 모델이 설명을 쓴다(기본 켜짐).
    /// 꺼져 있으면 저장된 값·타입·기간만 읽고 모델을 부르지 않는다.
    pub metadata_ai_draft: bool,
}

/// 분석 결과를 보여 주는 방식.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ResultDisplayPreferences {
    /// "상세 집계 표 함께 보기": 답 아래의 상세 결과 표(기본 꺼짐).
    pub show_result_table: bool,
    /// "상세 정보 표시": 모델 이름, 실행 세부, 조사 단계(개발 빌드에서 켜짐, 릴리스에서 꺼짐).
    pub show_developer_details: bool,
}

/// AIDA가 검증한 GPT 모델. 설정에서 먼저 나열하고 표시한다. 실제 키로
/// 확인하기 전까지는 잠정적이다. 모두 `OFFERED_OPENAI_MODELS` 안에 있어야 한다.
pub(crate) const VERIFIED_OPENAI_MODELS: &[&str] = &["gpt-6.1-sol", "gpt-6-astra", "gpt-6-luna"];
/// 설정 목록에 내놓는 GPT 모델(최신 세대부터). Codex가 제공하는 구성과 같게 손으로 관리한다(2026-12-01 사용자 결정:
/// 옛 세대·o 시리즈·미리보기·날짜 스냅샷은 보이지 않게). 연결 확인 뒤에는 이 key로 쓸 수 있는 것 중 이 목록에 있는 것만 보인다.
/// 새 모델은 이 목록에 더해야 보인다. 다른 provider를 붙일 때도 provider마다 같은 목록을 둔다.
pub(crate) const OFFERED_OPENAI_MODELS: &[&str] = &["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-astra", "gpt-6-luna"];
/// AIDA가 검증한 Claude 모델. 아직 없다(AIDA 분석 정확도 평가 전, 2026-12-01). 평가 뒤에 더한다.
pub(crate) const VERIFIED_ANTHROPIC_MODELS: &[&str] = &[];
/// 설정 목록에 내놓는 Claude 모델(Claude Code가 제공하는 구성과 같게 손으로 관리, `/model-list-update anthropic`).
pub(crate) const OFFERED_ANTHROPIC_MODELS: &[&str] = &["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"];
pub(crate) const MAX_LISTED_MODELS: usize = 100;

/// sidecar의 모델 ID 검사와 같은 규칙(문자, 숫자, `._:-`, 최대 100자).
pub(crate) fn is_model_id(value: &str) -> bool {
    let mut bytes = value.bytes();
    matches!(bytes.next(), Some(first) if first.is_ascii_alphanumeric())
        && value.len() <= 100
        && bytes.all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-'))
}

/// AIDA가 LLM provider에 인증하는 방식. `ChatgptPlan`(Sign in with ChatGPT)은 OpenAI에만 있고,
/// 설정의 `llm.auth_method`는 OpenAI의 인증 방식이다(Anthropic은 늘 API key). 방식 사이에 자동으로 바꾸지 않는다.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum LlmAuthMethod {
    ApiKey,
    ChatgptPlan,
}

impl LlmAuthMethod {
    pub const fn as_setting(self) -> &'static str {
        match self {
            Self::ApiKey => "API_KEY",
            Self::ChatgptPlan => "CHATGPT_PLAN",
        }
    }

    pub const fn is_available(self) -> bool {
        matches!(self, Self::ApiKey | Self::ChatgptPlan)
    }
}

/// API key를 받는 LLM provider(2026-12-01: GPT와 Claude). 키·모델 목록·선택한 모델은 provider마다 따로 저장한다.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum LlmProvider {
    Openai,
    Anthropic,
}

impl LlmProvider {
    pub const ALL: [LlmProvider; 2] = [LlmProvider::Openai, LlmProvider::Anthropic];

    pub const fn as_setting(self) -> &'static str {
        match self {
            Self::Openai => "OPENAI",
            Self::Anthropic => "ANTHROPIC",
        }
    }

    pub fn from_setting(value: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|provider| provider.as_setting() == value)
    }

    /// 사용자에게 보이는 문장의 회사 이름.
    pub const fn vendor(self) -> &'static str {
        match self {
            Self::Openai => "OpenAI",
            Self::Anthropic => "Anthropic",
        }
    }

    /// 사용자에게 보이는 문장의 모델 계열 이름.
    pub const fn family(self) -> &'static str {
        match self {
            Self::Openai => "GPT",
            Self::Anthropic => "Claude",
        }
    }

    pub fn verified_models(self) -> &'static [&'static str] {
        match self {
            Self::Openai => VERIFIED_OPENAI_MODELS,
            Self::Anthropic => VERIFIED_ANTHROPIC_MODELS,
        }
    }

    pub fn offered_models(self) -> &'static [&'static str] {
        match self {
            Self::Openai => OFFERED_OPENAI_MODELS,
            Self::Anthropic => OFFERED_ANTHROPIC_MODELS,
        }
    }

    /// 붙여 넣은 `.env` 줄에서 벗겨 낼 변수 이름.
    const fn env_name(self) -> &'static str {
        match self {
            Self::Openai => "OPENAI_API_KEY",
            Self::Anthropic => "ANTHROPIC_API_KEY",
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct LlmAuthMethodOption {
    pub method: LlmAuthMethod,
    pub available: bool,
}

/// LLM 연결의 설정 view. 비밀을 담지 않는다: 키가
/// 등록됐는지와 표시용 마지막 네 글자만.
/// 위쪽 필드(`provider`부터 `modelsCheckedAt`)는 지금 쓰는 provider(없으면 OpenAI)의 값이다(예전 화면 호환).
/// `activeProvider`·`providers`는 2026-12-01에 더한 선택 필드다.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct LlmConnectionState {
    pub provider: String,
    pub auth_method: LlmAuthMethod,
    pub auth_methods: Vec<LlmAuthMethodOption>,
    pub api_key_registered: bool,
    pub api_key_hint: Option<String>,
    pub model: Option<String>,
    /// 설정에서 제공하는 모델: 키를 확인하기 전까지는 AIDA의 검증 목록,
    /// 그 뒤에는 키가 쓸 수 있는 텍스트 모델(검증된 것 먼저).
    pub models: Vec<LlmModelOption>,
    /// 키의 모델 목록을 마지막으로 가져온 때(UTC). 가져온 적이 있으면.
    pub models_checked_at: Option<String>,
    /// 분석에 쓰는 provider. 키가 하나도 없거나 쓰던 키를 지웠으면 없다(그때는 내장 planner).
    #[serde(default)]
    pub active_provider: Option<LlmProvider>,
    /// provider마다의 키·모델 상태(OpenAI, Anthropic 순).
    #[serde(default)]
    pub providers: Vec<LlmProviderConnection>,
    /// ChatGPT 구독 로그인 상태(2026-12-23에 더한 선택 필드). 비밀은 없다.
    #[serde(default)]
    pub chatgpt_plan: Option<ChatgptPlanState>,
}

/// ChatGPT 구독 로그인의 설정 view: 로그인했는지, 계정 이메일(로그인했을 때만), 플랜이 내놓는 모델과 고른 모델.
/// token·client id·host id는 담지 않는다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ChatgptPlanState {
    pub signed_in: bool,
    pub email: Option<String>,
    pub signed_in_at: Option<String>,
    pub model: Option<String>,
    /// 마지막 확인에서 플랜이 내놓은 모델(AIDA가 검증한 것 표시). 확인 전에는 비어 있다.
    pub models: Vec<LlmModelOption>,
    pub models_checked_at: Option<String>,
}

/// ChatGPT 로그인 시작의 답: 브라우저에 연 로그인 주소(브라우저가 열리지 않았을 때 사용자가 복사해 연다).
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ChatgptSignInStart {
    pub authorize_url: String,
    /// 브라우저를 열었는지. 못 열었으면 화면이 주소를 복사하게 한다.
    pub browser_opened: bool,
}

/// provider 하나의 키·모델 상태. 비밀은 없다(마지막 네 글자만).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct LlmProviderConnection {
    pub provider: LlmProvider,
    pub api_key_registered: bool,
    pub api_key_hint: Option<String>,
    pub model: Option<String>,
    pub models: Vec<LlmModelOption>,
    pub models_checked_at: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct LlmModelOption {
    pub id: String,
    pub verified: bool,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct LlmVerification {
    pub verified: bool,
    pub models: Vec<LlmModelOption>,
}

/// 붙여 넣은 OpenAI 키나 `OPENAI_API_KEY=...` 줄을 받아 키 값만 돌려준다.
#[cfg(test)]
pub(crate) fn normalize_openai_api_key(input: &str) -> Result<String, String> {
    normalize_llm_api_key(LlmProvider::Openai, input)
}

/// 붙여 넣은 키나 `OPENAI_API_KEY=...`·`ANTHROPIC_API_KEY=...` 줄을 받아 그 provider의 키 값만 돌려준다.
pub(crate) fn normalize_llm_api_key(provider: LlmProvider, input: &str) -> Result<String, String> {
    let mut value = input.trim();
    if let Some(rest) = value.strip_prefix(provider.env_name()) {
        value = rest.trim_start().strip_prefix('=').unwrap_or(rest).trim();
    }
    for quote in ['"', '\''] {
        if value.len() >= 2 && value.starts_with(quote) && value.ends_with(quote) {
            value = &value[1..value.len() - 1];
        }
    }
    if !(20..=512).contains(&value.len()) || !value.bytes().all(|byte| (0x21..=0x7e).contains(&byte)) {
        return Err(format!("Paste an {} API key (20 to 512 characters, no spaces).", provider.vendor()));
    }
    Ok(value.to_string())
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SidebarSections {
    pub workspaces: bool,
    pub chat_sessions: bool,
    pub data_sources: bool,
    pub schema_explorer: bool,
}

#[cfg(test)]
mod tests {
    /// `tests/fixtures/contracts/analysis-request-group.json`: 묶음 정보는 sidecar와 같은 검사를 통과하고, 잘못된 것은 거절한다.
    #[test]
    fn request_groups_validate_like_the_sidecar() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../tests/fixtures/contracts/analysis-request-group.json")).unwrap();
        for key in ["requestGroup", "requestGroupWithSkipped"] {
            let group: super::AnalysisRequestGroup = serde_json::from_value(fixture[key].clone()).unwrap();
            let validated = group.validated().unwrap();
            assert_eq!(validated, group, "{key} is already valid");
            assert_eq!(serde_json::to_value(&validated).unwrap(), fixture[key], "{key} round-trips");
        }
        for invalid in fixture["invalidRequestGroups"].as_array().unwrap() {
            let group: super::AnalysisRequestGroup = serde_json::from_value(invalid.clone()).unwrap();
            assert!(group.validated().is_err(), "{invalid} is rejected");
        }
    }

    use super::{
        validate_direct_database_config, AnalysisAnswerParts, AnalysisAnswerRecord, AnalysisResultRecord, AnalysisRun, AppliedPeriodRecord,
        DirectDatabaseConnectionConfig,
    };

    /// `tests/fixtures/contracts/direct-database-discovery.json`을 sidecar 테스트와 공유한다:
    /// 발견한 테이블은 primary key를 가질 수 있고, 키가 없는 것(이전 sidecar)도 여전히 읽힌다.
    #[test]
    fn discovered_tables_carry_an_optional_primary_key() {
        let discovery: super::DirectDatabaseDiscovery =
            serde_json::from_str(include_str!("../../tests/fixtures/contracts/direct-database-discovery.json")).unwrap();
        assert_eq!(discovery.tables[0].primary_key, vec!["customer_id".to_string()]);
        let orders = &discovery.tables[1];
        assert_eq!(
            (orders.foreign_keys[0].columns.clone(), orders.foreign_keys[0].referenced_table.as_str(), orders.foreign_keys[0].referenced_columns.clone()),
            (vec!["customer_id".to_string()], "public.customers", vec!["customer_id".to_string()]),
            "declared relationships come with the table"
        );
        assert!(discovery.tables[2].primary_key.is_empty() && discovery.tables[2].foreign_keys.is_empty());
        let written = serde_json::to_value(&discovery.tables[2]).unwrap();
        assert!(written.get("primaryKey").is_none() && written.get("foreignKeys").is_none(), "no key is written as absent, as before");
    }

    /// 예전 sidecar가 결과마다 붙이던 `dashboardSpec`(화면이 쓰지 않던 대표 차트·보조 표 묶음, 2026-12-02 D0에서 제거)이 있는
    /// 저장된 결과도 그대로 읽힌다. 다시 저장할 때 그 칸은 남지 않는다(쓰는 곳이 없다).
    #[test]
    fn a_saved_result_with_the_retired_dashboard_spec_still_reads() {
        let document = serde_json::json!({
            "sourceIds": ["source-1"],
            "executor": "duckdb-local",
            "columns": ["sum_revenue"],
            "rows": [{"sum_revenue": 120}],
            "rowLimit": 100,
            "truncated": false,
            "scannedRows": 1,
            "scanLimited": false,
            "appliedOperations": ["aggregate"],
            "coverage": "FULL",
            "executionDetail": {"engine": "duckdb"},
            "chartSpec": {"kind": "metric", "title": "sum_revenue", "columns": ["sum_revenue"], "rows": [{"sum_revenue": 120}],
                          "xField": null, "yFields": ["sum_revenue"], "reason": "Single aggregate metric result."},
            "dashboardSpec": {"title": "Analysis dashboard", "primary": {"role": "primary", "priority": 0, "chartSpec": {}, "reason": "r"},
                              "supportingViews": []}
        });

        let result: AnalysisResultRecord = serde_json::from_value(document).unwrap();
        assert_eq!(result.chart_spec.as_ref().unwrap().kind, "metric");
        let persisted = serde_json::to_value(&result).unwrap();
        assert!(persisted.get("dashboardSpec").is_none());
    }

    #[test]
    fn old_result_json_without_a_chart_remains_readable() {
        let document = serde_json::json!({
            "sourceIds": [],
            "executor": "duckdb-local",
            "columns": [],
            "rows": [],
            "rowLimit": 100,
            "truncated": false,
            "scannedRows": 0,
            "scanLimited": false,
            "appliedOperations": [],
            "coverage": "FULL",
            "executionDetail": {}
        });

        let result: AnalysisResultRecord = serde_json::from_value(document).unwrap();
        assert!(result.chart_spec.is_none());
    }

    /// `tests/fixtures/contracts/direct-database-tls.json`을 sidecar와 프론트엔드 테스트와 공유한다.
    #[test]
    fn direct_database_tls_modes_match_the_shared_contract_fixture() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/contracts/direct-database-tls.json"
        ))
        .unwrap();
        let check = |key: &str, expected_ok: bool| {
            for (provider, modes) in fixture[key].as_object().unwrap() {
                for mode in modes.as_array().unwrap() {
                    let config: DirectDatabaseConnectionConfig = serde_json::from_value(serde_json::json!({
                        "provider": provider,
                        "host": "127.0.0.1",
                        "port": 1433,
                        "database": "analytics",
                        "username": "reader",
                        "sslMode": mode,
                    }))
                    .unwrap();
                    assert_eq!(
                        validate_direct_database_config(&config).is_ok(),
                        expected_ok,
                        "{provider} sslMode {mode}"
                    );
                }
            }
        };
        check("acceptedSslModes", true);
        check("rejectedSslModes", false);
    }

    /// `tests/fixtures/contracts/schema-check.json`을 프론트엔드 테스트와 공유한다.
    #[test]
    fn schema_check_matches_the_shared_contract_fixture() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../tests/fixtures/contracts/schema-check.json")).unwrap();
        let check: super::SchemaCheck = serde_json::from_value(fixture["check"].clone()).unwrap();
        assert!(check.sources["sample-file"].sampled);
        assert!(!check.sources["orders"].sampled);
        assert_eq!(serde_json::to_value(&check).unwrap(), fixture["check"]);
        let older: super::SchemaCheck = serde_json::from_value(fixture["olderCheck"].clone()).unwrap();
        assert!(!older.sources["orders"].sampled, "a check saved before the field reads as exact");
    }

    /// `tests/fixtures/contracts/analysis-run-staleness.json`을 프론트엔드 테스트와 공유한다.
    #[test]
    fn analysis_run_staleness_fields_match_the_shared_contract_fixture() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/contracts/analysis-run-staleness.json"
        ))
        .unwrap();
        let stale: AnalysisRun = serde_json::from_value(fixture["staleRun"].clone()).unwrap();
        assert_eq!(stale.stale_source_ids, vec!["source-1".to_string()]);
        assert!(stale.result.source_schema_fingerprints.as_ref().unwrap().contains_key("source-1"));
        assert_eq!(serde_json::to_value(&stale).unwrap()["staleSourceIds"], fixture["staleRun"]["staleSourceIds"]);

        // 이 필드가 생기기 전에 저장한 실행도 계속 읽히고 이 필드 없이 직렬화된다.
        let legacy: AnalysisRun = serde_json::from_value(fixture["legacyRun"].clone()).unwrap();
        assert!(legacy.stale_source_ids.is_empty());
        let written = serde_json::to_value(&legacy).unwrap();
        assert!(written.get("staleSourceIds").is_none());
        assert!(written["result"].get("sourceSchemaFingerprints").is_none());
    }

    /// `tests/fixtures/contracts/analysis-run-confirmation.json`을 프론트엔드 테스트와 공유한다.
    #[test]
    fn analysis_run_confirmation_matches_the_shared_contract_fixture() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/contracts/analysis-run-confirmation.json"
        ))
        .unwrap();
        let confirmed: AnalysisRun = serde_json::from_value(fixture["confirmedRun"].clone()).unwrap();
        assert_eq!(confirmed.confirmed_at.as_deref(), Some("2026-11-03 09:30:00"));
        assert_eq!(serde_json::to_value(&confirmed).unwrap()["confirmedAt"], fixture["confirmedRun"]["confirmedAt"]);
        // 아무도 확인하지 않은(또는 이 필드가 생기기 전에 저장한) 실행은 이 필드 없이 읽고 직렬화한다.
        let plain: AnalysisRun = serde_json::from_value(fixture["unconfirmedRun"].clone()).unwrap();
        assert!(plain.confirmed_at.is_none());
        assert!(serde_json::to_value(&plain).unwrap().get("confirmedAt").is_none());
    }

    /// `tests/fixtures/contracts/direct-database-connection.json`을 sidecar와 프론트엔드 테스트와 공유한다.
    #[test]
    fn direct_database_connection_ca_certificate_matches_the_shared_contract_fixture() {
        use super::direct_database_safe_config;
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/contracts/direct-database-connection.json"
        ))
        .unwrap();
        let folder = std::env::temp_dir().join(format!("aida-ca-contract-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&folder).unwrap();
        let ca = folder.join("company-ca.crt");
        std::fs::write(&ca, "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n").unwrap();
        let not_pem = folder.join("notes.txt");
        std::fs::write(&not_pem, "not a certificate").unwrap();

        let mut with_ca = fixture["withCaCertificate"].clone();
        with_ca["caCertificatePath"] = serde_json::Value::String(ca.to_string_lossy().to_string());
        let config: DirectDatabaseConnectionConfig = serde_json::from_value(with_ca).unwrap();
        assert!(validate_direct_database_config(&config).is_ok());
        assert_eq!(direct_database_safe_config(&config)["caCertificatePath"], ca.to_string_lossy().as_ref());

        let without: DirectDatabaseConnectionConfig = serde_json::from_value(fixture["withoutCaCertificate"].clone()).unwrap();
        assert!(without.ca_certificate_path.is_none(), "older saved connections stay readable");
        assert!(direct_database_safe_config(&without).get("caCertificatePath").is_none());

        for path in ["company-ca.crt".to_string(), not_pem.to_string_lossy().to_string(), folder.join("missing.crt").to_string_lossy().to_string()] {
            let mut bad = fixture["withCaCertificate"].clone();
            bad["caCertificatePath"] = serde_json::Value::String(path.clone());
            let config: DirectDatabaseConnectionConfig = serde_json::from_value(bad).unwrap();
            assert!(validate_direct_database_config(&config).is_err(), "{path}");
        }
        for provider in fixture["caCertificateRejectedFor"].as_array().unwrap() {
            let mut sqlserver = fixture["withCaCertificate"].clone();
            sqlserver["provider"] = provider.clone();
            sqlserver["sslMode"] = serde_json::Value::String("required".to_string());
            sqlserver["caCertificatePath"] = serde_json::Value::String(ca.to_string_lossy().to_string());
            let config: DirectDatabaseConnectionConfig = serde_json::from_value(sqlserver).unwrap();
            assert!(validate_direct_database_config(&config).is_err());
        }
        let _ = std::fs::remove_dir_all(folder);
    }

    /// `tests/fixtures/contracts/llm-connection.json`을 sidecar와 프론트엔드 테스트와 공유한다.
    #[test]
    fn llm_connection_contract_matches_the_shared_fixture() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/contracts/llm-connection.json"
        ))
        .unwrap();
        for case in fixture["pastedKeys"].as_array().unwrap() {
            let key = super::normalize_openai_api_key(case["input"].as_str().unwrap()).unwrap();
            assert_eq!(key, case["key"].as_str().unwrap());
        }
        for rejected in fixture["rejectedKeys"].as_array().unwrap() {
            assert!(super::normalize_openai_api_key(rejected.as_str().unwrap()).is_err(), "{rejected}");
        }
        let state: super::LlmConnectionState = serde_json::from_value(fixture["connectionState"].clone()).unwrap();
        assert_eq!(serde_json::to_value(&state).unwrap(), fixture["connectionState"]);
        // Claude 키: `ANTHROPIC_API_KEY=...` 줄도 받고, 오류 문장은 Anthropic을 말한다(2026-12-01).
        let claude_key = fixture["anthropic"]["analysisRequestLlm"]["apiKey"].as_str().unwrap();
        let pasted = format!("ANTHROPIC_API_KEY=\"{claude_key}\"");
        assert_eq!(super::normalize_llm_api_key(super::LlmProvider::Anthropic, &pasted).unwrap(), claude_key);
        assert!(super::normalize_llm_api_key(super::LlmProvider::Anthropic, "short").unwrap_err().contains("Anthropic API key"));
        let empty: super::LlmConnectionState = serde_json::from_value(fixture["unconfiguredState"].clone()).unwrap();
        assert_eq!(serde_json::to_value(&empty).unwrap(), fixture["unconfiguredState"]);
        assert_eq!(empty.active_provider, None);
        let verification: super::LlmVerification = serde_json::from_value(fixture["verifyResponse"].clone()).unwrap();
        assert_eq!(serde_json::to_value(&verification).unwrap(), fixture["verifyResponse"]);

        let mut result = serde_json::json!({"sourceIds": [], "executor": "duckdb-local", "columns": [], "rows": [], "rowLimit": 100,
            "truncated": false, "scannedRows": 0, "scanLimited": false, "appliedOperations": [], "coverage": "FULL", "executionDetail": {}});
        let without: AnalysisResultRecord = serde_json::from_value(result.clone()).unwrap();
        assert!(serde_json::to_value(&without).unwrap().get("planning").is_none(), "older results stay unchanged");
        result["planning"] = fixture["planning"].clone();
        let planned: AnalysisResultRecord = serde_json::from_value(result).unwrap();
        assert_eq!(serde_json::to_value(&planned).unwrap()["planning"], fixture["planning"]);
    }

    /// `tests/fixtures/contracts/analysis-routing.json`을 sidecar 테스트와 공유한다.
    #[test]
    fn analysis_routing_round_trips_and_older_results_stay_readable() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/contracts/analysis-routing.json"
        ))
        .unwrap();
        let older: AnalysisResultRecord = serde_json::from_value(fixture["resultWithoutRouting"].clone()).unwrap();
        assert!(older.routing.is_none());
        assert!(serde_json::to_value(&older).unwrap().get("routing").is_none(), "older results stay unchanged");
        let routes = fixture["routes"].as_array().unwrap().iter().chain(fixture["olderRoutes"].as_array().unwrap());
        for route in routes {
            let mut result = fixture["resultWithoutRouting"].clone();
            result["routing"] = route["routing"].clone();
            let routed: AnalysisResultRecord = serde_json::from_value(result).unwrap();
            assert_eq!(serde_json::to_value(&routed).unwrap()["routing"], route["routing"], "{}", route["case"]);
        }
    }

    /// 차트 종류 추가(콤보·100% 누적·파레토·폭포·선 옵션·점을 잇는 분산형·채운 방사형)와 쓸 수 없던 모양:
    /// `tests/fixtures/contracts/chart-kinds-extended.json`을 sidecar·TS 테스트와 공유한다. 저장했다 읽어도 같아야 한다.
    #[test]
    fn extended_chart_kinds_and_looks_round_trip() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/contracts/chart-kinds-extended.json"
        ))
        .unwrap();
        for case in fixture["specs"].as_array().unwrap() {
            let spec: super::ChartSpecRecord = serde_json::from_value(case["spec"].clone()).unwrap();
            assert_eq!(serde_json::to_value(&spec).unwrap(), case["spec"], "{}", case["case"]);
        }
        let combo: super::ChartSpecRecord = serde_json::from_value(fixture["specs"][0]["spec"].clone()).unwrap();
        assert_eq!(combo.role_fields(), vec!["month", "revenue", "orders", "orders"], "combo line fields are chart roles");
    }

    #[test]
    fn chart_specs_with_roles_and_options_round_trip_and_older_specs_stay_readable() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/contracts/chart-spec.json"
        ))
        .unwrap();
        for case in fixture["specs"].as_array().unwrap() {
            let spec: super::ChartSpecRecord = serde_json::from_value(case["spec"].clone()).unwrap();
            assert_eq!(serde_json::to_value(&spec).unwrap(), case["spec"], "{}", case["case"]);
        }
        let older: super::ChartSpecRecord = serde_json::from_value(fixture["olderSpec"].clone()).unwrap();
        assert!(older.encoding.is_none() && older.options.is_none() && older.unavailable_reason.is_none());
        assert_eq!(serde_json::to_value(&older).unwrap(), fixture["olderSpec"], "older specs are written back unchanged");
        let grouped: super::ChartSpecRecord = serde_json::from_value(fixture["specs"][0]["spec"].clone()).unwrap();
        assert_eq!(grouped.role_fields(), vec!["region", "revenue", "channel"]);
    }

    #[test]
    fn analysis_answer_and_column_labels_round_trip_and_older_results_stay_readable() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../tests/fixtures/contracts/analysis-answer.json"
        ))
        .unwrap();
        let answered: AnalysisResultRecord = serde_json::from_value(fixture["resultWithAnswer"].clone()).unwrap();
        let written = serde_json::to_value(&answered).unwrap();
        assert_eq!(written["answer"], fixture["resultWithAnswer"]["answer"]);
        assert_eq!(written["columnLabels"], fixture["resultWithAnswer"]["columnLabels"]);
        for case in fixture["answerKinds"].as_array().unwrap() {
            let answer: AnalysisAnswerRecord = serde_json::from_value(case["answer"].clone()).unwrap();
            assert_eq!(serde_json::to_value(&answer).unwrap(), case["answer"], "{}", case["case"]);
        }
        let older: AnalysisResultRecord = serde_json::from_value(fixture["resultWithoutAnswer"].clone()).unwrap();
        assert!(older.answer.is_none() && older.column_labels.is_none() && older.answer_parts.is_none());
        let unchanged = serde_json::to_value(&older).unwrap();
        assert!(unchanged.get("answer").is_none() && unchanged.get("columnLabels").is_none() && unchanged.get("answerParts").is_none(),
                "older results stay unchanged");
        // 답의 조각은 저장해도 그대로 남는다(필드가 빠지지 않는다). 결과에 실어도 같다.
        for case in fixture["answerParts"].as_array().unwrap() {
            let parts: AnalysisAnswerParts = serde_json::from_value(case["parts"].clone()).unwrap();
            assert_eq!(serde_json::to_value(&parts).unwrap(), case["parts"], "{}", case["case"]);
            let mut with_parts = fixture["resultWithAnswer"].clone();
            with_parts["answerParts"] = case["parts"].clone();
            let saved: AnalysisResultRecord = serde_json::from_value(with_parts).unwrap();
            assert_eq!(serde_json::to_value(&saved).unwrap()["answerParts"], case["parts"], "{} on a result", case["case"]);
        }
    }

    /// 비교로 쓴 기간 기록(`tests/fixtures/contracts/period-comparison.json`)을 읽고 그대로 쓴다. 열린 쪽·경계 없는 기록은
    /// start·end를 만들지 않고, 예전 기록(start·end·relative)은 바뀌지 않는다.
    #[test]
    fn applied_periods_written_as_a_comparison_match_the_shared_fixture() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../tests/fixtures/contracts/period-comparison.json")).unwrap();
        for case in fixture["cases"].as_array().unwrap() {
            let record: AppliedPeriodRecord = serde_json::from_value(case["record"].clone()).unwrap();
            assert_eq!(serde_json::to_value(&record).unwrap(), case["record"], "{} round-trips unchanged", case["span"]);
            assert!(record.is_well_formed(), "{} is a well-formed record", case["span"]);
        }
        let bare: AppliedPeriodRecord = serde_json::from_value(serde_json::json!({"field": "orders.ordered_at"})).unwrap();
        assert!(!bare.is_well_formed(), "a field alone is not a period");
        let half: AppliedPeriodRecord = serde_json::from_value(serde_json::json!({"field": "orders.ordered_at", "end": "2026-12-01T00:00"})).unwrap();
        assert!(!half.is_well_formed(), "one boundary without a comparison is not a period");
        let open: AppliedPeriodRecord = serde_json::from_value(fixture["cases"][0]["record"].clone()).unwrap();
        assert_eq!((open.start.as_deref(), open.end.as_deref()), (None, Some("2022-01-01T00:00")));
        assert_eq!(open.comparison.as_ref().map(|comparison| comparison.operator.as_str()), Some("<="));
        let older = serde_json::json!({"field": "orders.ordered_at", "start": "2026-11-01T00:00", "end": "2026-12-01T00:00", "relative": "this_month"});
        let record: AppliedPeriodRecord = serde_json::from_value(older.clone()).unwrap();
        assert_eq!(serde_json::to_value(&record).unwrap(), older, "an older record is unchanged");
    }
}
