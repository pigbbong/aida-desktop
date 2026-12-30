//! Cloud 연결의 desktop 경계: 서비스 계정 키 파일 읽기와 sidecar 요청 만들기.
//! 키 내용은 화면(IPC)으로 오가지 않는다. 화면은 키 파일 경로만 주고, desktop이 파일을 읽어 필요한 필드만 남긴 뒤
//! sidecar stdin으로 보내거나(확인·발견) Windows 자격 증명 관리자에 둔다(등록). 이 PC의 gcloud 로그인은 desktop이 읽지 않는다.

use crate::{CloudCredentialKind, CloudSignIn, DirectDatabasePassword};
use serde_json::{Map, Value};

/// 키 파일로 받아들이는 최대 크기. Google이 내려 주는 서비스 계정 키는 2-3KB다.
const MAX_KEY_FILE_BYTES: u64 = 64 * 1024;
/// Windows 자격 증명 관리자의 비밀 하나의 상한(CRED_MAX_CREDENTIAL_BLOB_SIZE).
const MAX_STORED_KEY_BYTES: usize = 2560;
/// 키에서 남기는 필드. 로그인(서명된 JWT로 access token 받기)에 필요한 것만 둔다.
const KEY_FIELDS: [&str; 7] = ["type", "project_id", "private_key_id", "private_key", "client_email", "client_id", "token_uri"];

/// 로그인에 쓸 비밀. 키 파일이면 필요한 필드만 남긴 JSON, 이 PC의 gcloud 로그인이면 빈 값이다.
/// 저장된 계정(`accountId`)의 비밀은 workspace store가 읽는다(`AppDatabase::cloud_sign_in`). 여기서는 받지 않는다.
pub(crate) fn sign_in_secret(sign_in: &CloudSignIn) -> Result<DirectDatabasePassword, String> {
    if sign_in.account_id.is_some() {
        return Err("A saved cloud account is read from the workspace store.".to_string());
    }
    match (sign_in.credential_kind, sign_in.key_file.as_deref()) {
        (CloudCredentialKind::LocalGcloudLogin, None) => Ok(DirectDatabasePassword::new(String::new())),
        (CloudCredentialKind::LocalGcloudLogin, Some(_)) => {
            Err("A key file is not used with this PC's Google Cloud login.".to_string())
        }
        (CloudCredentialKind::ServiceAccountKey, Some(path)) => read_service_account_key(path),
        (CloudCredentialKind::ServiceAccountKey, None) => Err("Choose the service account key file.".to_string()),
    }
}

/// 서비스 계정 키 파일(JSON)을 읽어 필요한 필드만 남긴다. 읽은 원문은 바로 지운다.
pub(crate) fn read_service_account_key(path: &str) -> Result<DirectDatabasePassword, String> {
    let path = std::path::Path::new(path.trim());
    let size = std::fs::metadata(path)
        .map_err(|_| "The service account key file could not be read.".to_string())?
        .len();
    if size == 0 || size > MAX_KEY_FILE_BYTES {
        return Err("The service account key file is not a Google Cloud key (JSON, under 64 KB).".to_string());
    }
    let mut raw = std::fs::read(path).map_err(|_| "The service account key file could not be read.".to_string())?;
    let parsed = serde_json::from_slice::<Value>(&raw);
    raw.fill(0);
    let mut parsed = parsed.map_err(|_| "The service account key file is not valid JSON.".to_string())?;
    let minimal = minimal_key(&parsed);
    scrub(&mut parsed);
    let mut minimal = minimal?;
    let text = serde_json::to_string(&minimal).map_err(|_| "The service account key could not be prepared.".to_string());
    scrub(&mut minimal);
    let text = text?;
    if text.len() > MAX_STORED_KEY_BYTES {
        let mut text = text;
        unsafe { text.as_mut_vec().fill(0) };
        return Err("The service account key is larger than Windows Credential Manager can hold.".to_string());
    }
    Ok(DirectDatabasePassword::new(text))
}

/// 키의 필요한 필드만 남긴 사본. 서비스 계정 키가 아니면 거부한다(사용자 OAuth client 파일 등).
fn minimal_key(parsed: &Value) -> Result<Value, String> {
    let object = parsed
        .as_object()
        .filter(|object| object.get("type").and_then(Value::as_str) == Some("service_account"))
        .ok_or_else(|| "This file is not a Google Cloud service account key.".to_string())?;
    for required in ["client_email", "private_key"] {
        if object.get(required).and_then(Value::as_str).is_none_or(str::is_empty) {
            return Err("The service account key is missing its account or private key.".to_string());
        }
    }
    let mut kept = Map::new();
    for field in KEY_FIELDS {
        if let Some(value) = object.get(field).filter(|value| value.is_string()) {
            kept.insert(field.to_string(), value.clone());
        }
    }
    Ok(Value::Object(kept))
}

/// 파싱한 키의 문자열을 0으로 덮어 지운다(메모리에 private key가 남는 시간을 줄인다).
fn scrub(value: &mut Value) {
    match value {
        Value::String(text) => {
            unsafe { text.as_mut_vec().fill(0) };
            text.clear();
        }
        Value::Array(items) => items.iter_mut().for_each(scrub),
        Value::Object(fields) => fields.values_mut().for_each(scrub),
        _ => {}
    }
}

/// 계정 확인 요청(sidecar `cloud-account`).
pub(crate) fn account_request(kind: CloudCredentialKind, secret: &DirectDatabasePassword) -> Value {
    serde_json::json!({
        "credentialKind": kind.as_value(),
        "credential": secret.expose(),
    })
}

/// 이 PC의 gcloud 로그인으로 만든 계정의 정체(PC마다 하나다).
pub(crate) const LOCAL_LOGIN_SUBJECT: &str = "this-pc";

/// 로그인 비밀이 가리키는 계정: (같은 계정인지 가리는 이름, 화면에 보일 계정). 서비스 계정 키는 client_email이고
/// 이 PC의 gcloud 로그인은 PC마다 하나다(누구로 로그인했는지는 AIDA가 저장하지 않는다). 새 로그인 방식은 여기에 더한다.
pub(crate) fn account_subject(kind: CloudCredentialKind, secret: &DirectDatabasePassword) -> Result<(String, Option<String>), String> {
    match kind {
        CloudCredentialKind::LocalGcloudLogin => Ok((LOCAL_LOGIN_SUBJECT.to_string(), None)),
        CloudCredentialKind::ServiceAccountKey => {
            let mut parsed = serde_json::from_str::<Value>(secret.expose())
                .map_err(|_| "The saved Google Cloud key is invalid.".to_string())?;
            let email = parsed.get("client_email").and_then(Value::as_str).map(|email| email.trim().to_ascii_lowercase());
            scrub(&mut parsed);
            let email = email
                .filter(|email| !email.is_empty() && email.len() <= 320 && !email.chars().any(char::is_control))
                .ok_or_else(|| "The service account key is missing its account or private key.".to_string())?;
            Ok((email.clone(), Some(email)))
        }
    }
}

/// BigQuery 발견 요청(sidecar `database-discover`, 직접 연결과 같은 꼴). 키는 `password` 자리에 실린다.
pub(crate) fn discover_request(config: &Value, secret: &DirectDatabasePassword) -> Value {
    serde_json::json!({
        "provider": "BIGQUERY",
        "connection": config,
        "password": secret.expose(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn write_key(name: &str, content: &str) -> std::path::PathBuf {
        let root = std::env::temp_dir().join(format!("aida-cloud-key-{}-{name}", std::process::id()));
        std::fs::write(&root, content).unwrap();
        root
    }

    #[test]
    fn a_key_file_keeps_only_the_sign_in_fields() {
        let path = write_key(
            "full",
            r#"{"type":"service_account","project_id":"demo-project","private_key_id":"k1","private_key":"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n","client_email":"reader@demo-project.iam.gserviceaccount.com","client_id":"1","auth_uri":"https://accounts.google.com/o/oauth2/auth","token_uri":"https://oauth2.googleapis.com/token","auth_provider_x509_cert_url":"x","client_x509_cert_url":"y","universe_domain":"googleapis.com"}"#,
        );
        let secret = read_service_account_key(path.to_str().unwrap()).unwrap();
        let kept: Value = serde_json::from_str(secret.expose()).unwrap();
        let mut names: Vec<_> = kept.as_object().unwrap().keys().cloned().collect();
        names.sort();
        assert_eq!(names, ["client_email", "client_id", "private_key", "private_key_id", "project_id", "token_uri", "type"]);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn other_files_are_not_keys() {
        for (name, content, expected) in [
            ("oauth", r#"{"installed":{"client_id":"a","client_secret":"b"}}"#, "not a Google Cloud service account key"),
            ("user", r#"{"type":"authorized_user","refresh_token":"r"}"#, "not a Google Cloud service account key"),
            ("nokey", r#"{"type":"service_account","client_email":"a@b"}"#, "missing its account or private key"),
            ("text", "not json", "not valid JSON"),
        ] {
            let path = write_key(name, content);
            let error = read_service_account_key(path.to_str().unwrap()).err().unwrap();
            assert!(error.contains(expected), "{name}: {error}");
            std::fs::remove_file(path).unwrap();
        }
        let big = format!(
            r#"{{"type":"service_account","client_email":"a@b","private_key":"{}"}}"#,
            "A".repeat(3000)
        );
        let path = write_key("big", &big);
        assert!(read_service_account_key(path.to_str().unwrap()).err().unwrap().contains("Credential Manager"));
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn the_sign_in_kind_decides_whether_a_key_is_read() {
        let local = CloudSignIn {
            provider: crate::CloudProvider::GoogleCloud,
            credential_kind: CloudCredentialKind::LocalGcloudLogin,
            key_file: None,
            account_id: None,
        };
        let secret = sign_in_secret(&local).unwrap();
        assert_eq!(account_request(local.credential_kind, &secret)["credential"], "");
        let mixed = CloudSignIn { key_file: Some("key.json".to_string()), ..local.clone() };
        assert!(sign_in_secret(&mixed).is_err());
        let saved = CloudSignIn { account_id: Some("0f3c".to_string()), ..local.clone() };
        assert!(sign_in_secret(&saved).is_err(), "a saved account is not read here");
        let missing = CloudSignIn { credential_kind: CloudCredentialKind::ServiceAccountKey, ..local };
        assert!(sign_in_secret(&missing).err().unwrap().contains("Choose the service account key file"));
    }

    #[test]
    fn the_account_of_a_key_is_its_service_account_and_the_local_login_is_one_per_pc() {
        let key = DirectDatabasePassword::new(r#"{"type":"service_account","client_email":"Reader@Demo-Project.iam.gserviceaccount.com","private_key":"fixture"}"#.to_string());
        assert_eq!(
            account_subject(CloudCredentialKind::ServiceAccountKey, &key).unwrap(),
            ("reader@demo-project.iam.gserviceaccount.com".to_string(), Some("reader@demo-project.iam.gserviceaccount.com".to_string()))
        );
        let local = DirectDatabasePassword::new(String::new());
        assert_eq!(account_subject(CloudCredentialKind::LocalGcloudLogin, &local).unwrap(), (LOCAL_LOGIN_SUBJECT.to_string(), None));
        let no_account = DirectDatabasePassword::new(r#"{"type":"service_account","private_key":"fixture"}"#.to_string());
        assert!(account_subject(CloudCredentialKind::ServiceAccountKey, &no_account).is_err());
        assert!(account_subject(CloudCredentialKind::ServiceAccountKey, &DirectDatabasePassword::new("not json".to_string())).is_err());
    }
}
