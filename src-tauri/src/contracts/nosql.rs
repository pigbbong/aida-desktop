//! NoSQL(문서형 데이터베이스) 연결의 계약. 지금은 MongoDB 하나다(`tests/fixtures/contracts/nosql-connection.json`,
//! `nosql-discovery.json`). 연결 설정에는 비밀번호가 없고, 비밀번호는 한 번 쓰는 요청에만 담겨 Windows 자격 증명 관리자로 간다.
//! 검증 규칙은 sidecar `mongo_source.validate_mongo_config`와 같다(어느 쪽도 상대를 믿지 않고 각자 검사한다).

use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::{DirectDatabasePassword, DirectDatabaseTable};
use crate::data_source::SourceField;

/// 연결할 수 있는 NoSQL 제품.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum NosqlProvider {
    Mongodb,
}

/// 호스트와 포트로 연결(`STANDARD`)하거나 DNS SRV 주소(`mongodb+srv`, Atlas 등)로 연결한다.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum MongoConnectionMode {
    Standard,
    Srv,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum MongoTlsMode {
    Disabled,
    Required,
    TrustServerCertificate,
}

/// 저장되는 MongoDB 연결 설정. 비밀번호 필드가 일부러 없다. 사용자 이름이 비면 인증 없이 연결한다.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct MongoConnectionConfig {
    pub mode: MongoConnectionMode,
    pub host: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub port: Option<u16>,
    pub database: String,
    #[serde(default)]
    pub username: String,
    #[serde(default)]
    pub auth_source: String,
    pub tls_mode: MongoTlsMode,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ca_certificate_path: Option<String>,
}

/// 한 번 쓰는 연결 입력(연결 확인, 컬렉션 목록, 추가). 애플리케이션 상태로 직렬화하지 않는다.
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NosqlConnectionRequest {
    pub provider: NosqlProvider,
    pub connection: MongoConnectionConfig,
    /// 인증 없는 연결이면 빈 값이다.
    #[serde(default = "empty_password")]
    pub password: DirectDatabasePassword,
}

fn empty_password() -> DirectDatabasePassword {
    DirectDatabasePassword::new(String::new())
}

/// 연결 확인의 답: 서버 버전, 이 계정이 데이터를 쓸 수 있는지(경고용), 컬렉션 수.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct NosqlTestResult {
    pub provider: NosqlProvider,
    pub server_version: String,
    pub write_access: bool,
    pub collection_count: u64,
}

/// 컬렉션 하나. 목록에서는 이름·종류·문서 수 추정만 있고, 설명하면(`collections`를 주면) 필드·표본 구조·색인이 붙는다.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct NosqlCollection {
    pub name: String,
    pub kind: String,
    pub document_estimate: Option<u64>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub fields: Vec<SourceField>,
    /// 표본에서 읽은 경로별 구조(있는 비율·배열·섞인 타입, sidecar `mongo_structure`). 모양은 sidecar가 검증한다.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub document_structure: Option<Value>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub indexes: Vec<Vec<String>>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct NosqlDiscovery {
    pub provider: NosqlProvider,
    pub database: String,
    pub collections: Vec<NosqlCollection>,
}

impl NosqlDiscovery {
    /// 설명한 컬렉션을 등록 경로가 받는 테이블 모양으로(`schema` = 데이터베이스 이름, `table` = 컬렉션 이름).
    pub(crate) fn into_tables(self) -> Vec<DirectDatabaseTable> {
        let database = self.database;
        self.collections
            .into_iter()
            .filter(|collection| !collection.fields.is_empty())
            .map(|collection| DirectDatabaseTable {
                catalog: String::new(),
                schema: database.clone(),
                table: collection.name,
                fields: collection.fields,
                primary_key: vec!["_id".to_string()],
                foreign_keys: Vec::new(),
                document_structure: collection.document_structure,
            })
            .collect()
    }
}

const SRV_PORTLESS: &str = "An SRV address has no port; the DNS record gives it.";

fn valid_text(value: &str, max_length: usize, required: bool) -> bool {
    value == value.trim() && value.len() <= max_length && !value.chars().any(char::is_control) && (!required || !value.is_empty())
}

/// sidecar와 같은 규칙으로 연결 설정을 검사한다. 비밀번호는 보지 않는다.
pub(crate) fn validate_mongo_config(config: &MongoConnectionConfig) -> Result<(), String> {
    let host_is_valid = valid_text(&config.host, 255, true)
        && config.host.chars().all(|character| character.is_ascii_alphanumeric() || "._-[]:".contains(character));
    if !host_is_valid {
        return Err("MongoDB host may contain letters, digits, dots, hyphens and brackets only.".to_string());
    }
    match config.mode {
        MongoConnectionMode::Standard => {
            if config.port.unwrap_or(0) == 0 {
                return Err("MongoDB port must be an integer from 1 to 65535.".to_string());
            }
            if config.host.trim_matches(|character| character == '[' || character == ']').contains(':') && !config.host.starts_with('[') {
                return Err("Give the MongoDB port in its own field, not in the host.".to_string());
            }
        }
        MongoConnectionMode::Srv => {
            if config.port.is_some() {
                return Err(SRV_PORTLESS.to_string());
            }
            if config.tls_mode == MongoTlsMode::Disabled {
                return Err("An SRV address (mongodb+srv) always uses TLS; choose REQUIRED.".to_string());
            }
        }
    }
    if !valid_text(&config.database, 63, true) || config.database.chars().any(|character| "/\\. \"$*<>:|?".contains(character)) {
        return Err("The MongoDB database name contains a character MongoDB does not allow.".to_string());
    }
    if !valid_text(&config.username, 255, false) {
        return Err("MongoDB username must be text of at most 255 characters.".to_string());
    }
    if !valid_text(&config.auth_source, 63, false) || config.auth_source.chars().any(|character| "@/?#,".contains(character)) {
        return Err("MongoDB authSource contains a character used in connection strings.".to_string());
    }
    if let Some(path) = &config.ca_certificate_path {
        super::validate_ca_certificate_file(path)?;
    }
    Ok(())
}

/// 검증한 설정의 저장 모양(비밀 없음). 사용자 이름이 있고 인증 데이터베이스가 비면 sidecar처럼 `admin`이다.
pub(crate) fn mongo_safe_config(config: &MongoConnectionConfig) -> Result<Value, String> {
    validate_mongo_config(config)?;
    let mut saved = config.clone();
    if saved.auth_source.is_empty() && !saved.username.is_empty() {
        saved.auth_source = "admin".to_string();
    }
    serde_json::to_value(saved).map_err(|_| "Unable to prepare the MongoDB connection settings.".to_string())
}

/// sidecar `nosql-test`·`nosql-discover`에 보내는 요청. `collections`가 있으면 그 컬렉션들의 구조를 읽는다.
pub(crate) fn nosql_request_payload(request: &NosqlConnectionRequest, collections: Option<&[String]>) -> Result<Value, String> {
    if request.password.expose().len() > 4096 {
        return Err("MongoDB password must contain at most 4096 characters.".to_string());
    }
    if request.connection.username.is_empty() && !request.password.expose().is_empty() {
        return Err("Enter the MongoDB user name for this password.".to_string());
    }
    let mut payload = serde_json::json!({
        "provider": "MONGODB",
        "connection": mongo_safe_config(&request.connection)?,
        "password": request.password.expose(),
    });
    if let Some(collections) = collections {
        if collections.is_empty() || collections.len() > 100 || collections.iter().any(|name| !valid_text(name, 255, true)) {
            return Err("Choose 1 to 100 collections.".to_string());
        }
        payload["collections"] = serde_json::json!(collections);
    }
    Ok(payload)
}

/// 같은 데이터베이스인지 가르는 정체: 주소·포트·데이터베이스(계정·TLS는 같은 연결의 설정이다).
pub(crate) fn mongo_identity(config: &Value) -> String {
    format!(
        "MONGODB {}:{}/{}",
        config["host"].as_str().unwrap_or_default().trim().to_ascii_lowercase(),
        config["port"].as_u64().unwrap_or_default(),
        config["database"].as_str().unwrap_or_default()
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture(name: &str) -> Value {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join(format!("../tests/fixtures/contracts/{name}.json"));
        serde_json::from_str(&std::fs::read_to_string(path).expect("fixture")).expect("fixture json")
    }

    #[test]
    fn the_shared_connection_shapes_validate_and_keep_no_secret() {
        let fixture = fixture("nosql-connection");
        let request: NosqlConnectionRequest = serde_json::from_value(fixture["standard"]["request"].clone()).expect("standard request");
        let payload = nosql_request_payload(&request, None).expect("valid");
        assert_eq!(payload["connection"], fixture["standard"]["request"]["connection"]);
        assert_eq!(payload["password"], "fixture-password");
        assert!(mongo_safe_config(&request.connection).unwrap().get("password").is_none());
        let test: NosqlTestResult = serde_json::from_value(fixture["standard"]["test"].clone()).expect("test result");
        assert_eq!(serde_json::to_value(&test).unwrap(), fixture["standard"]["test"]);
        for key in ["srv", "noAuth"] {
            let request: NosqlConnectionRequest = serde_json::from_value(fixture[key].clone()).expect(key);
            assert!(nosql_request_payload(&request, None).is_ok(), "{key}");
        }
        assert_eq!(mongo_identity(&fixture["standard"]["request"]["connection"]), "MONGODB mongo.example.internal:27017/shop");
    }

    #[test]
    fn rejected_connections_fail_on_either_side() {
        let fixture = fixture("nosql-connection");
        for connection in fixture["rejected"].as_array().unwrap() {
            let checked = serde_json::from_value::<MongoConnectionConfig>(connection.clone())
                .map_err(|error| error.to_string())
                .and_then(|config| validate_mongo_config(&config));
            assert!(checked.is_err(), "{connection}");
        }
    }

    #[test]
    fn described_collections_become_tables_with_their_structure() {
        let fixture = fixture("nosql-discovery");
        let listed: NosqlDiscovery = serde_json::from_value(fixture["listed"].clone()).expect("listed");
        assert_eq!(serde_json::to_value(&listed).unwrap(), fixture["listed"]);
        assert!(listed.into_tables().is_empty(), "a listed collection has no fields yet");
        let described: NosqlDiscovery = serde_json::from_value(fixture["described"].clone()).expect("described");
        assert_eq!(serde_json::to_value(&described).unwrap(), fixture["described"]);
        let tables = described.into_tables();
        assert_eq!((tables[0].schema.as_str(), tables[0].table.as_str()), ("shop", "orders"));
        assert_eq!(tables[0].document_structure.as_ref(), Some(&fixture["described"]["collections"][0]["documentStructure"]));
    }

    #[test]
    fn a_password_without_a_user_is_refused() {
        let request: NosqlConnectionRequest = serde_json::from_value(serde_json::json!({
            "provider": "MONGODB", "password": "secret",
            "connection": {"mode": "STANDARD", "host": "localhost", "port": 27017, "database": "shop", "username": "", "authSource": "", "tlsMode": "DISABLED"}
        }))
        .unwrap();
        assert!(nosql_request_payload(&request, None).is_err());
    }
}
