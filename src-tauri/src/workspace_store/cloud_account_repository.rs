//! 저장된 클라우드 계정(2026-12-23 사용자 요청). 한 번 로그인한 계정을 여러 프로젝트가 함께 쓴다.
//!
//! `cloud_accounts`에는 비밀이 아닌 것만 둔다: 제공자, 로그인 방식, 같은 계정인지 가리는 이름(`identity`), 화면에 보일 계정
//! (서비스 계정의 client_email), 만든 때. 서비스 계정 키는 계정마다 Windows 자격 증명 관리자에 하나 있고
//! (`credentials::*_cloud_account_key`), 이 PC의 gcloud 로그인은 AIDA가 갖지 않는다(sidecar가 그 자리에서 읽는다).
//! 연결(`queryable_connections`)은 `cloud_account_id`로 계정을 가리킨다. 그 값이 없는 예전 연결은 자기 참조 아래의 비밀을 쓰며,
//! 시작할 때 계정으로 옮긴다(`migrate_cloud_connections_to_accounts`, 연결 자신의 키는 그 연결이 없어질 때까지 남는다).
//! 제공자·로그인 방식은 등록표(`contracts::CLOUD_CREDENTIAL_KINDS`)로 정하므로 새 제공자가 이 저장 방식을 그대로 쓴다.

use rusqlite::{params, Connection, OptionalExtension};

use crate::{CloudAccountProject, CloudAccountState, CloudCredentialKind, CloudProvider};

use super::AppDatabase;

/// 같은 계정인지 가리는 이름: 제공자, 로그인 방식, 그 방식의 계정(`cloud::account_subject`).
fn account_identity(kind: CloudCredentialKind, subject: &str) -> String {
    format!("{}|{}|{}", kind.spec().provider.as_value(), kind.as_value(), subject)
}

/// 로그인에 쓸 것이 정해진 클라우드 로그인: 방식, 비밀(이 PC의 gcloud 로그인이면 빈 값), 저장된 계정이면 그 id.
#[cfg(target_os = "windows")]
pub(crate) struct ResolvedCloudSignIn {
    pub kind: CloudCredentialKind,
    pub secret: crate::DirectDatabasePassword,
    pub account_id: Option<String>,
}

/// 저장된 계정 한 행의 로그인 방식(제공자와 함께 등록표로 읽는다). 등록표에 없는 값이면 없음이다.
fn saved_account_kind(connection: &Connection, account_id: &str) -> Result<Option<CloudCredentialKind>, String> {
    let row: Option<(String, String)> = connection
        .query_row("SELECT provider, credential_kind FROM cloud_accounts WHERE id = ?1", [account_id], |row| Ok((row.get(0)?, row.get(1)?)))
        .optional()
        .map_err(|_| "Unable to read the saved cloud account.".to_string())?;
    Ok(row.and_then(|(provider, kind)| {
        let kind = CloudCredentialKind::from_value(&kind)?;
        (Some(kind.spec().provider) == CloudProvider::from_value(&provider)).then_some(kind)
    }))
}

impl AppDatabase {
    /// 연결을 저장하는 transaction 안에서 계정이 아직 그 방식으로 저장돼 있는지 다시 확인한다. 확인(sidecar)과 저장 사이에
    /// 계정이 지워졌으면 없는 계정을 가리키는 연결을 만들지 않는다(계정 삭제는 같은 lock 안에서 연결을 확인하고 지운다).
    pub(super) fn require_cloud_account(connection: &Connection, account_id: &str, kind: CloudCredentialKind) -> Result<(), String> {
        match saved_account_kind(connection, account_id)? {
            None => Err("The cloud account is no longer saved.".to_string()),
            Some(saved) if saved != kind => Err("The saved cloud account uses a different sign-in method.".to_string()),
            Some(_) => Ok(()),
        }
    }

    /// 화면의 로그인(`CloudSignIn`)을 로그인에 쓸 것으로 바꾼다. 저장된 계정이면 그 계정의 비밀을 읽고(키 파일은 받지 않음,
    /// 방식이 그 계정과 같아야 함), 아니면 키 파일을 읽거나 이 PC의 gcloud 로그인을 쓴다.
    #[cfg(target_os = "windows")]
    pub(crate) fn cloud_sign_in(&self, sign_in: &crate::CloudSignIn) -> Result<ResolvedCloudSignIn, String> {
        if sign_in.credential_kind.spec().provider != sign_in.provider {
            return Err("This sign-in method does not belong to the chosen cloud.".to_string());
        }
        let Some(account_id) = sign_in.account_id.as_deref() else {
            return Ok(ResolvedCloudSignIn { kind: sign_in.credential_kind, secret: crate::cloud::sign_in_secret(sign_in)?, account_id: None });
        };
        if sign_in.key_file.is_some() {
            return Err("A key file is not used with a saved cloud account.".to_string());
        }
        let kind = saved_account_kind(&*self.lock()?, account_id)?.ok_or_else(|| "The cloud account is no longer saved.".to_string())?;
        if kind != sign_in.credential_kind {
            return Err("The saved cloud account uses a different sign-in method.".to_string());
        }
        Ok(ResolvedCloudSignIn { kind, secret: Self::cloud_account_secret(account_id, kind)?, account_id: Some(account_id.to_string()) })
    }

    /// 계정의 로그인 비밀. 비밀을 두지 않는 방식(이 PC의 gcloud 로그인)은 빈 값이다.
    #[cfg(target_os = "windows")]
    fn cloud_account_secret(account_id: &str, kind: CloudCredentialKind) -> Result<crate::DirectDatabasePassword, String> {
        if kind.spec().stores_secret {
            crate::credentials::read_cloud_account_key(account_id)
        } else {
            Ok(crate::DirectDatabasePassword::new(String::new()))
        }
    }

    /// 연결이 가리키는 저장된 계정의 로그인 비밀(실행·미리보기). 계정이 없는 예전 연결이면 `None`이다(그 연결의 비밀을 쓴다).
    /// 연결 설정의 로그인 방식(`credentialKind`)이 계정의 방식과 다르면(예전 빌드가 다른 방식으로 다시 연결한 경우) 계정을 쓰지 않고
    /// 연결 자신의 비밀을 쓴다: 사용자가 마지막에 고른 로그인으로 실행한다.
    #[cfg(target_os = "windows")]
    pub(super) fn connection_account_secret(
        connection: &Connection,
        connection_reference_id: &str,
        config: &serde_json::Value,
    ) -> Result<Option<crate::DirectDatabasePassword>, String> {
        let account_id: Option<String> = connection
            .query_row("SELECT cloud_account_id FROM queryable_connections WHERE id = ?1", [connection_reference_id], |row| row.get(0))
            .optional()
            .map_err(|_| "Unable to resolve the database connection reference.".to_string())?
            .flatten();
        let Some(account_id) = account_id else {
            return Ok(None);
        };
        let kind = saved_account_kind(connection, &account_id)?
            .ok_or_else(|| "The cloud account of this connection is no longer saved. Connect the cloud data again.".to_string())?;
        if config["credentialKind"].as_str() != Some(kind.as_value()) {
            return Ok(None);
        }
        Self::cloud_account_secret(&account_id, kind).map(Some)
    }

    /// 확인한 로그인을 저장된 계정으로 둔다(같은 계정이 있으면 그것을 쓴다). 돌려주는 값은 계정 id다.
    /// 이미 저장된 계정이면 `replace_key`일 때 방금 확인한 키로 바꾼다(같은 서비스 계정의 더 새 키). 계정이 테이블을 더하기 전에
    /// 저장되므로 더하기가 실패해도 계정은 남는다(확인한 로그인이고, 설정에서 지울 수 있다). 새 계정은 행을 먼저 저장하고
    /// 비밀을 쓴다: 쓰지 못하면 행을 지운다(추적되지 않는 비밀을 남기지 않는다).
    #[cfg(target_os = "windows")]
    pub(crate) fn keep_cloud_account(&self, resolved: &ResolvedCloudSignIn) -> Result<String, String> {
        if let Some(account_id) = &resolved.account_id {
            // 확인하는 동안 지워졌으면 없는 계정을 가리키는 연결을 만들지 않는다.
            return match saved_account_kind(&*self.lock()?, account_id)? {
                Some(_) => Ok(account_id.clone()),
                None => Err("The cloud account is no longer saved.".to_string()),
            };
        }
        self.keep_cloud_account_with(resolved.kind, &resolved.secret, true, &crate::credentials::cloud_account_key_present)
    }

    /// `key_present`는 계정 키가 자격 증명 관리자에 있는지 본다(테스트는 대역을 준다). 없다는 것이 확인될 때만 채우고, 읽지
    /// 못했으면 오류로 멈춘다: 일시적인 읽기 실패로 있는 키를 덮어쓰지 않는다.
    #[cfg(target_os = "windows")]
    fn keep_cloud_account_with(
        &self,
        kind: CloudCredentialKind,
        secret: &crate::DirectDatabasePassword,
        replace_key: bool,
        key_present: &dyn Fn(&str) -> Result<bool, String>,
    ) -> Result<String, String> {
        let (subject, display) = crate::cloud::account_subject(kind, secret)?;
        let identity = account_identity(kind, &subject);
        let connection = self.lock()?;
        let existing: Option<String> = connection
            .query_row("SELECT id FROM cloud_accounts WHERE identity = ?1", [&identity], |row| row.get(0))
            .optional()
            .map_err(|_| "Unable to read the saved cloud accounts.".to_string())?;
        if let Some(account_id) = existing {
            // 키를 잃은 계정(자격 증명 관리자에서 지워짐 등)은 지금 확인한 키로 채운다.
            if kind.spec().stores_secret && (replace_key || !key_present(&account_id)?) {
                crate::credentials::store_cloud_account_key(&account_id, secret.expose())?;
            }
            return Ok(account_id);
        }
        let account_id = uuid::Uuid::new_v4().to_string();
        connection
            .execute(
                "INSERT INTO cloud_accounts (id, provider, credential_kind, identity, account) VALUES (?1, ?2, ?3, ?4, ?5)",
                params![account_id, kind.spec().provider.as_value(), kind.as_value(), identity, display],
            )
            .map_err(|_| "Unable to save the cloud account.".to_string())?;
        if kind.spec().stores_secret {
            if let Err(error) = crate::credentials::store_cloud_account_key(&account_id, secret.expose()) {
                let _ = connection.execute("DELETE FROM cloud_accounts WHERE id = ?1", [&account_id]);
                return Err(error);
            }
        }
        Ok(account_id)
    }

    /// 저장된 계정의 키를 같은 서비스 계정의 다른 키로 바꾼다(확인은 호출부가 먼저 한다). 다른 계정의 키는 받지 않는다:
    /// 그 계정을 쓰는 모든 프로젝트가 다른 계정으로 바뀌기 때문이다.
    /// 확인과 저장을 lock 하나 안에서 한다(그 사이 계정이 지워져 추적되지 않는 키가 남지 않게).
    #[cfg(target_os = "windows")]
    pub(crate) fn replace_cloud_account_key(&self, account_id: &str, secret: &crate::DirectDatabasePassword) -> Result<crate::WorkspaceState, String> {
        {
            let connection = self.lock()?;
            Self::check_account_key(&connection, account_id, secret)?;
            crate::credentials::store_cloud_account_key(account_id, secret.expose())?;
        }
        self.snapshot()
    }

    /// 새 키가 그 계정의 것인지(sidecar로 키를 확인하기 전에 부른다).
    #[cfg(target_os = "windows")]
    pub(crate) fn check_cloud_account_key(&self, account_id: &str, secret: &crate::DirectDatabasePassword) -> Result<(), String> {
        Self::check_account_key(&*self.lock()?, account_id, secret)
    }

    #[cfg(target_os = "windows")]
    fn check_account_key(connection: &Connection, account_id: &str, secret: &crate::DirectDatabasePassword) -> Result<(), String> {
        let kind = saved_account_kind(connection, account_id)?.ok_or_else(|| "The cloud account is no longer saved.".to_string())?;
        if !kind.spec().stores_secret {
            return Err("This cloud account does not use a key.".to_string());
        }
        let identity: String = connection
            .query_row("SELECT identity FROM cloud_accounts WHERE id = ?1", [account_id], |row| row.get(0))
            .map_err(|_| "Unable to read the saved cloud account.".to_string())?;
        let (subject, _) = crate::cloud::account_subject(kind, secret)?;
        if account_identity(kind, &subject) != identity {
            return Err("This key belongs to a different service account. Add it as a new cloud account.".to_string());
        }
        Ok(())
    }

    /// 저장된 계정을 지운다. 쓰는 프로젝트가 있으면 지우지 않는다. 더는 쓰이지 않는 연결 참조(프로젝트에서 데이터를 뺀 뒤 남은 것)는
    /// 먼저 정리한다. 키를 지우지 못하면 계정을 남긴다(비밀을 추적하지 못하게 두지 않는다).
    #[cfg(target_os = "windows")]
    pub(crate) fn remove_cloud_account(&self, account_id: &str) -> Result<crate::WorkspaceState, String> {
        {
            let connection = self.lock()?;
            let kind = saved_account_kind(&connection, account_id)?;
            let saved: bool = connection
                .query_row("SELECT EXISTS(SELECT 1 FROM cloud_accounts WHERE id = ?1)", [account_id], |row| row.get(0))
                .map_err(|_| "Unable to read the saved cloud account.".to_string())?;
            if !saved {
                return Err("The cloud account is no longer saved.".to_string());
            }
            let linked = Self::account_connection_ids(&connection, account_id)?;
            Self::cleanup_orphaned_queryable_connections(&connection, &linked)?;
            if !Self::account_connection_ids(&connection, account_id)?.is_empty() {
                return Err("This cloud account is used by a project. Remove that project's cloud data first.".to_string());
            }
            // 등록표에 없는 방식(더 새 버전이 저장한 계정)이면 키가 있을 수 있으므로 지워 본다.
            if kind.is_none_or(|kind| kind.spec().stores_secret) {
                crate::credentials::delete_cloud_account_key(account_id)?;
            }
            connection
                .execute("DELETE FROM cloud_accounts WHERE id = ?1", [account_id])
                .map_err(|_| "Unable to remove the cloud account.".to_string())?;
        }
        self.snapshot()
    }

    fn account_connection_ids(connection: &Connection, account_id: &str) -> Result<Vec<String>, String> {
        let mut statement = connection
            .prepare("SELECT id FROM queryable_connections WHERE cloud_account_id = ?1 ORDER BY id")
            .map_err(|_| "Unable to read the cloud account connections.".to_string())?;
        let ids = statement
            .query_map([account_id], |row| row.get::<_, String>(0))
            .map_err(|_| "Unable to read the cloud account connections.".to_string())?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| "Unable to read the cloud account connections.".to_string())?;
        Ok(ids)
    }

    /// 계정 없이 저장된 예전 BigQuery 연결을 저장된 계정으로 옮긴다(시작할 때, 남은 것만). 같은 계정을 쓰는 연결이 여럿이면
    /// 가장 최근 연결의 키를 계정 키로 둔다(이미 있는 계정의 키는 바꾸지 않고, 키가 없다고 확인된 계정만 채운다). 그 연결의
    /// 키나 계정 키의 유무를 읽지 못하면 이번에는 옮기지 않는다(연결은 자기 키로 그대로 실행되고, 다음 시작 때 다시 옮긴다).
    /// 연결 자신의 키는 지우지 않는다: 이 버전 전의 실행 파일로 같은 데이터 폴더를 열어도 그 연결이 그대로 실행된다. 그 키는 연결에
    /// 묶여 있어 그 연결을 다시 연결하거나(`reconnect_database_with`) 프로젝트에서 빼면(고아 연결 정리) 함께 지워진다.
    #[cfg(target_os = "windows")]
    pub(super) fn migrate_cloud_connections_to_accounts(&self) -> Result<(), String> {
        self.migrate_cloud_connections_to_accounts_with(&crate::credentials::cloud_account_key_present)
    }

    #[cfg(target_os = "windows")]
    fn migrate_cloud_connections_to_accounts_with(&self, key_present: &dyn Fn(&str) -> Result<bool, String>) -> Result<(), String> {
        let pending: Vec<(String, String)> = {
            let connection = self.lock()?;
            let mut statement = connection
                .prepare("SELECT id, locator FROM queryable_connections WHERE provider = 'DIRECT_BIGQUERY' AND cloud_account_id IS NULL ORDER BY created_at DESC, id")
                .map_err(|_| "Unable to read the saved cloud connections.".to_string())?;
            let rows = statement
                .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))
                .map_err(|_| "Unable to read the saved cloud connections.".to_string())?
                .collect::<Result<Vec<_>, _>>()
                .map_err(|_| "Unable to read the saved cloud connections.".to_string())?;
            rows
        };
        for (connection_id, locator) in pending {
            let locator: serde_json::Value = serde_json::from_str(&locator).unwrap_or_default();
            let Some(kind) = locator["credentialKind"].as_str().and_then(CloudCredentialKind::from_value) else {
                continue;
            };
            let secret = if kind.spec().stores_secret {
                match crate::credentials::read_database_password(&connection_id) {
                    Ok(secret) => secret,
                    Err(_) => continue,
                }
            } else {
                crate::DirectDatabasePassword::new(String::new())
            };
            let Ok(account_id) = self.keep_cloud_account_with(kind, &secret, false, key_present) else {
                continue;
            };
            let _ = self.lock()?.execute(
                "UPDATE queryable_connections SET cloud_account_id = ?1 WHERE id = ?2 AND cloud_account_id IS NULL",
                params![account_id, connection_id],
            );
        }
        Ok(())
    }

    /// 화면에 보일 저장된 계정과 그 계정을 쓰는 프로젝트. 읽지 못한 행(등록표에 없는 방식, 깨진 글 등)은 보이지 않고
    /// 나머지 상태는 그대로 열린다.
    pub(super) fn cloud_accounts_for(connection: &Connection) -> Result<Vec<CloudAccountState>, String> {
        let failed = |_| "Unable to load the saved cloud accounts.".to_string();
        let mut statement = connection
            .prepare("SELECT id, provider, credential_kind, account, created_at FROM cloud_accounts ORDER BY created_at, id")
            .map_err(failed)?;
        let rows = statement
            .query_map([], |row| {
                Ok((
                    super::saved_text(row, 0),
                    super::saved_text(row, 1),
                    super::saved_text(row, 2),
                    row.get::<_, Option<String>>(3).unwrap_or(None),
                    super::saved_text(row, 4),
                ))
            })
            .map_err(failed)?
            .collect::<Result<Vec<_>, _>>()
            .map_err(failed)?;
        drop(statement);
        // 계정을 쓰는 프로젝트: 데이터 소스 → 연결 → 계정. 손상된 참조는 건너뛴다(그 행 때문에 목록이 열리지 않으면 안 된다).
        let mut statement = connection
            .prepare(
                "SELECT DISTINCT qc.cloud_account_id, w.id, w.name
                 FROM data_sources ds
                 JOIN queryable_connections qc
                   ON qc.id = CASE WHEN json_valid(ds.source_reference_json) THEN json_extract(ds.source_reference_json, '$.connectionReferenceId') END
                 JOIN workspaces w ON w.id = ds.workspace_id
                 WHERE qc.cloud_account_id IS NOT NULL
                 ORDER BY w.name, w.id",
            )
            .map_err(failed)?;
        let uses = statement
            .query_map([], |row| Ok((super::saved_text(row, 0), super::saved_text(row, 1), super::saved_text(row, 2))))
            .map_err(failed)?
            .collect::<Result<Vec<_>, _>>()
            .map_err(failed)?;
        Ok(rows
            .into_iter()
            .filter(|(id, ..)| !id.is_empty())
            .filter_map(|(id, provider, kind, account, created_at)| {
                let credential_kind = CloudCredentialKind::from_value(&kind)?;
                let provider = CloudProvider::from_value(&provider).filter(|provider| *provider == credential_kind.spec().provider)?;
                let projects = uses
                    .iter()
                    .filter(|(account_id, _, _)| *account_id == id)
                    .map(|(_, workspace_id, name)| CloudAccountProject { workspace_id: workspace_id.clone(), name: name.clone() })
                    .collect();
                Some(CloudAccountState { id, provider, credential_kind, account, created_at, projects })
            })
            .collect())
    }
}

#[cfg(all(test, target_os = "windows"))]
mod tests {
    use super::*;
    use crate::{CloudSignIn, DirectDatabasePassword};
    use serde_json::Value;
    use uuid::Uuid;

    /// `tests/fixtures/contracts/cloud-accounts.json`을 프론트엔드 테스트와 공유한다.
    fn fixture() -> Value {
        serde_json::from_str(include_str!("../../../tests/fixtures/contracts/cloud-accounts.json")).unwrap()
    }

    fn key(email: &str, private_key: &str) -> DirectDatabasePassword {
        DirectDatabasePassword::new(
            serde_json::json!({"type": "service_account", "client_email": email, "private_key": private_key, "private_key_id": "fixture"}).to_string(),
        )
    }

    /// 격리된 데이터 폴더. 테스트가 실패해도 Credential Manager 항목을 지운다.
    struct TestDatabase {
        root: std::path::PathBuf,
        database: AppDatabase,
        connections: Vec<String>,
    }

    impl TestDatabase {
        fn open() -> Self {
            let root = std::env::temp_dir().join(format!("aida-cloud-accounts-{}", Uuid::new_v4()));
            std::fs::create_dir_all(&root).unwrap();
            let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
            Self { root, database, connections: Vec::new() }
        }

        fn reopen(&self) -> AppDatabase {
            AppDatabase::open_at(self.root.join("workspace.sqlite3")).unwrap()
        }

        fn accounts(&self) -> Vec<CloudAccountState> {
            self.database.snapshot().unwrap().cloud_accounts
        }

        /// 예전 빌드가 저장한 계정 없는 BigQuery 연결과 그 연결 자신의 키, 그것을 쓰는 프로젝트 데이터 하나.
        fn legacy_connection(&mut self, project: &str, kind: &str, secret: Option<&DirectDatabasePassword>, created_at: &str) -> String {
            let id = Uuid::new_v4().to_string();
            let workspace = Uuid::new_v4().to_string();
            let connection = self.database.lock().unwrap();
            connection.execute("INSERT INTO workspaces (id, name, created_at) VALUES (?1, ?2, ?3)", params![workspace, format!("Project {project}"), created_at]).unwrap();
            let locator = serde_json::json!({"projectId": project, "credentialKind": kind, "maxBytesBilled": 1073741824}).to_string();
            connection
                .execute("INSERT INTO queryable_connections (id, provider, locator, created_at) VALUES (?1, 'DIRECT_BIGQUERY', ?2, ?3)", params![id, locator, created_at])
                .unwrap();
            let reference = serde_json::json!({"kind": "DATABASE_CONNECTION", "connectionReferenceId": id, "resource": "sales.orders"}).to_string();
            connection
                .execute(
                    "INSERT INTO data_sources (id, workspace_id, display_name, source_kind, provider, format, modality, freshness, schema_json,
                       semantic_metadata_json, capabilities_json, source_reference_json, adapter_type, detection_method, detection_detail)
                     VALUES (?1, ?2, 'orders', 'DATABASE', 'BIGQUERY', 'TABLE', 'STRUCTURED', 'LIVE', '{}', '{}', '[]', ?3, 'direct_database', 'TEST', 'test')",
                    params![Uuid::new_v4().to_string(), workspace, reference],
                )
                .unwrap();
            drop(connection);
            if let Some(secret) = secret {
                crate::credentials::store_database_password(&id, secret.expose()).unwrap();
            }
            self.connections.push(id.clone());
            id
        }

        fn account_of(&self, connection_id: &str) -> Option<String> {
            self.database
                .lock()
                .unwrap()
                .query_row("SELECT cloud_account_id FROM queryable_connections WHERE id = ?1", [connection_id], |row| row.get(0))
                .unwrap()
        }
    }

    impl Drop for TestDatabase {
        fn drop(&mut self) {
            // 테스트가 lock을 잡은 채 실패해도(poison) 만든 계정의 키를 지운다.
            let connection = self.database.connection.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
            let accounts: Vec<String> = connection
                .prepare("SELECT id FROM cloud_accounts")
                .and_then(|mut statement| statement.query_map([], |row| row.get(0))?.collect())
                .unwrap_or_default();
            drop(connection);
            for account in accounts {
                let _ = crate::credentials::delete_cloud_account_key(&account);
            }
            for connection in &self.connections {
                let _ = crate::credentials::delete_database_password(connection);
            }
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    fn local_sign_in() -> CloudSignIn {
        serde_json::from_value(fixture()["localSignIn"].clone()).unwrap()
    }

    #[test]
    fn the_saved_account_contract_reads_and_writes_the_shared_fixture() {
        let account: CloudAccountState = serde_json::from_value(fixture()["account"].clone()).unwrap();
        assert_eq!(serde_json::to_value(&account).unwrap(), fixture()["account"]);
        assert_eq!((account.provider, account.credential_kind), (CloudProvider::GoogleCloud, CloudCredentialKind::ServiceAccountKey));
        let saved: CloudSignIn = serde_json::from_value(fixture()["savedAccountSignIn"].clone()).unwrap();
        assert_eq!((saved.account_id.as_deref(), saved.key_file.as_deref()), (Some(account.id.as_str()), None));
        assert_eq!(serde_json::to_value(&saved).unwrap(), fixture()["savedAccountSignIn"]);
        // 예전 화면이 보내던 로그인(계정 id 없음)도 그대로 읽는다.
        assert!(local_sign_in().account_id.is_none());
        // 등록표: 모든 방식이 한 제공자에 속하고, 값으로 다시 읽힌다.
        for spec in crate::contracts::CLOUD_CREDENTIAL_KINDS {
            assert_eq!(CloudCredentialKind::from_value(spec.kind.as_value()), Some(spec.kind));
            assert_eq!(spec.kind.spec().provider, spec.provider);
        }
    }

    #[test]
    fn one_account_is_kept_per_service_account_and_the_newer_key_replaces_the_older() {
        let test = TestDatabase::open();
        let first = ResolvedCloudSignIn { kind: CloudCredentialKind::ServiceAccountKey, secret: key("reader@demo-project.iam.gserviceaccount.com", "first"), account_id: None };
        let id = test.database.keep_cloud_account(&first).unwrap();
        let again = ResolvedCloudSignIn { secret: key("Reader@demo-project.iam.gserviceaccount.com", "second"), ..first };
        assert_eq!(test.database.keep_cloud_account(&again).unwrap(), id, "the same service account");
        assert!(crate::credentials::read_cloud_account_key(&id).unwrap().expose().contains("second"));
        let accounts = test.accounts();
        assert_eq!(accounts.len(), 1);
        assert_eq!(accounts[0].account.as_deref(), Some("reader@demo-project.iam.gserviceaccount.com"));
        assert!(accounts[0].projects.is_empty());

        // 이 PC의 gcloud 로그인은 PC마다 하나이고 비밀이 없다.
        let local = ResolvedCloudSignIn { kind: CloudCredentialKind::LocalGcloudLogin, secret: DirectDatabasePassword::new(String::new()), account_id: None };
        let local_id = test.database.keep_cloud_account(&local).unwrap();
        assert_eq!(test.database.keep_cloud_account(&local).unwrap(), local_id);
        assert!(crate::credentials::read_cloud_account_key(&local_id).is_err(), "nothing is stored for this PC's login");
        let state = test.accounts();
        assert_eq!(state.len(), 2);
        assert_eq!(state.iter().find(|account| account.id == local_id).unwrap().account, None);
        // 다시 열어도 그대로다. 행에는 키가 없다.
        let reopened = test.reopen().snapshot().unwrap().cloud_accounts;
        assert_eq!(reopened, state);
        let stored: Vec<String> = test.database.lock().unwrap().prepare("SELECT identity || account FROM cloud_accounts WHERE account IS NOT NULL").unwrap()
            .query_map([], |row| row.get(0)).unwrap().collect::<Result<_, _>>().unwrap();
        assert!(stored.iter().all(|row| !row.contains("private_key") && !row.contains("second")));
    }

    #[test]
    fn a_saved_account_signs_in_without_a_key_file_and_only_with_its_own_method() {
        let test = TestDatabase::open();
        let id = test
            .database
            .keep_cloud_account(&ResolvedCloudSignIn { kind: CloudCredentialKind::ServiceAccountKey, secret: key("reader@demo-project.iam.gserviceaccount.com", "first"), account_id: None })
            .unwrap();
        let saved = CloudSignIn { credential_kind: CloudCredentialKind::ServiceAccountKey, account_id: Some(id.clone()), ..local_sign_in() };
        let resolved = test.database.cloud_sign_in(&saved).unwrap();
        assert_eq!((resolved.kind, resolved.account_id.as_deref()), (CloudCredentialKind::ServiceAccountKey, Some(id.as_str())));
        assert!(resolved.secret.expose().contains("reader@demo-project"));
        assert_eq!(test.database.keep_cloud_account(&resolved).unwrap(), id);

        let with_file = CloudSignIn { key_file: Some("C:\\Keys\\reader.json".to_string()), ..saved.clone() };
        assert!(test.database.cloud_sign_in(&with_file).err().unwrap().contains("key file is not used"));
        let other_method = CloudSignIn { credential_kind: CloudCredentialKind::LocalGcloudLogin, ..saved.clone() };
        assert!(test.database.cloud_sign_in(&other_method).err().unwrap().contains("different sign-in method"));
        let gone = CloudSignIn { account_id: Some(Uuid::new_v4().to_string()), ..saved };
        assert!(test.database.cloud_sign_in(&gone).err().unwrap().contains("no longer saved"));
        // 확인한 뒤 계정이 지워졌으면 그 계정을 가리키는 연결을 만들지 않는다.
        let removed = ResolvedCloudSignIn { account_id: Some(Uuid::new_v4().to_string()), ..resolved };
        assert!(test.database.keep_cloud_account(&removed).err().unwrap().contains("no longer saved"));
        // 계정 없는 로그인은 예전대로다.
        let local = test.database.cloud_sign_in(&local_sign_in()).unwrap();
        assert_eq!((local.kind, local.secret.expose(), local.account_id), (CloudCredentialKind::LocalGcloudLogin, "", None));
    }

    #[test]
    fn a_key_is_replaced_only_by_a_key_of_the_same_service_account() {
        let test = TestDatabase::open();
        let id = test
            .database
            .keep_cloud_account(&ResolvedCloudSignIn { kind: CloudCredentialKind::ServiceAccountKey, secret: key("reader@demo-project.iam.gserviceaccount.com", "first"), account_id: None })
            .unwrap();
        let other = key("writer@demo-project.iam.gserviceaccount.com", "other");
        assert!(test.database.replace_cloud_account_key(&id, &other).err().unwrap().contains("different service account"));
        assert!(crate::credentials::read_cloud_account_key(&id).unwrap().expose().contains("first"), "unchanged");
        test.database.replace_cloud_account_key(&id, &key("reader@demo-project.iam.gserviceaccount.com", "rotated")).unwrap();
        assert!(crate::credentials::read_cloud_account_key(&id).unwrap().expose().contains("rotated"));
        let local_id = test
            .database
            .keep_cloud_account(&ResolvedCloudSignIn { kind: CloudCredentialKind::LocalGcloudLogin, secret: DirectDatabasePassword::new(String::new()), account_id: None })
            .unwrap();
        assert!(test.database.check_cloud_account_key(&local_id, &other).err().unwrap().contains("does not use a key"));
    }

    #[test]
    fn existing_bigquery_connections_move_to_saved_accounts_once_and_keep_working() {
        let mut test = TestDatabase::open();
        let older = test.legacy_connection("demo-project", "SERVICE_ACCOUNT_KEY", Some(&key("reader@demo-project.iam.gserviceaccount.com", "older")), "2026-12-01T00:00:00Z");
        let newer = test.legacy_connection("sales-warehouse", "SERVICE_ACCOUNT_KEY", Some(&key("reader@demo-project.iam.gserviceaccount.com", "newer")), "2026-12-10T00:00:00Z");
        let local = test.legacy_connection("local-project", "LOCAL_GCLOUD_LOGIN", None, "2026-12-05T00:00:00Z");
        let lost = test.legacy_connection("lost-project", "SERVICE_ACCOUNT_KEY", None, "2026-12-06T00:00:00Z");

        let database = test.reopen();
        let accounts = database.snapshot().unwrap().cloud_accounts;
        assert_eq!(accounts.len(), 2, "one service account and this PC's login");
        let key_account = accounts.iter().find(|account| account.credential_kind == CloudCredentialKind::ServiceAccountKey).unwrap();
        assert_eq!(key_account.projects.iter().map(|project| project.name.as_str()).collect::<Vec<_>>(), ["Project demo-project", "Project sales-warehouse"]);
        assert!(crate::credentials::read_cloud_account_key(&key_account.id).unwrap().expose().contains("newer"), "the newest connection's key");
        assert_eq!(test.account_of(&older).as_deref(), Some(key_account.id.as_str()));
        assert_eq!(test.account_of(&newer).as_deref(), Some(key_account.id.as_str()));
        // 연결 자신의 키는 남는다: 이 버전 전의 실행 파일로 열어도 그 연결은 그대로 실행된다.
        assert!(crate::credentials::read_database_password(&older).unwrap().expose().contains("older"));
        assert!(crate::credentials::read_database_password(&newer).unwrap().expose().contains("newer"));
        assert!(test.account_of(&local).is_some());
        assert_eq!(test.account_of(&lost), None, "a connection whose key is gone stays as it was");

        // 실행은 계정의 키를 쓴다. 이 PC의 로그인은 빈 값이고, 옮기지 못한 연결은 예전대로 자기 키를 찾는다.
        let connection = database.lock().unwrap();
        let config = |kind: &str| serde_json::json!({"credentialKind": kind});
        let key_kind = config("SERVICE_ACCOUNT_KEY");
        assert!(AppDatabase::connection_account_secret(&connection, &older, &key_kind).unwrap().unwrap().expose().contains("newer"));
        assert_eq!(AppDatabase::connection_account_secret(&connection, &local, &config("LOCAL_GCLOUD_LOGIN")).unwrap().unwrap().expose(), "");
        assert!(AppDatabase::connection_account_secret(&connection, &lost, &key_kind).unwrap().is_none());
        // 예전 빌드가 다른 방식으로 다시 연결했으면(설정의 방식과 계정의 방식이 다름) 계정을 쓰지 않는다.
        assert!(AppDatabase::connection_account_secret(&connection, &local, &key_kind).unwrap().is_none());
        drop(connection);
        // 다시 시작해도 더 옮기거나 계정을 늘리지 않는다.
        assert_eq!(test.reopen().snapshot().unwrap().cloud_accounts, database.snapshot().unwrap().cloud_accounts);
    }

    /// 계정이 키를 잃었으면(자격 증명 관리자에서 지워짐 등) 옮기는 연결의 키로 채운다. 키가 있는 계정은 바꾸지 않는다.
    #[test]
    fn moving_a_connection_refills_an_account_that_lost_its_key() {
        let mut test = TestDatabase::open();
        let saved = test
            .database
            .keep_cloud_account(&ResolvedCloudSignIn { kind: CloudCredentialKind::ServiceAccountKey, secret: key("reader@demo-project.iam.gserviceaccount.com", "saved"), account_id: None })
            .unwrap();
        crate::credentials::delete_cloud_account_key(&saved).unwrap();
        let connection = test.legacy_connection("demo-project", "SERVICE_ACCOUNT_KEY", Some(&key("reader@demo-project.iam.gserviceaccount.com", "from-connection")), "2026-12-01T00:00:00Z");
        let database = test.reopen();
        assert_eq!(test.account_of(&connection).as_deref(), Some(saved.as_str()));
        assert!(crate::credentials::read_cloud_account_key(&saved).unwrap().expose().contains("from-connection"));

        let other = test.legacy_connection("sales-warehouse", "SERVICE_ACCOUNT_KEY", Some(&key("reader@demo-project.iam.gserviceaccount.com", "older-key")), "2026-11-01T00:00:00Z");
        drop(database);
        test.reopen();
        assert_eq!(test.account_of(&other).as_deref(), Some(saved.as_str()));
        assert!(crate::credentials::read_cloud_account_key(&saved).unwrap().expose().contains("from-connection"), "a kept key is not replaced");
    }

    /// 계정 키가 있는지 읽지 못하면(일시적인 자격 증명 관리자 오류) 있는 키를 덮어쓰지 않고 옮기기를 미룬다. 다음 시작 때 옮긴다.
    #[test]
    fn an_unreadable_account_key_is_not_overwritten_and_the_move_waits() {
        let mut test = TestDatabase::open();
        let saved = test
            .database
            .keep_cloud_account(&ResolvedCloudSignIn { kind: CloudCredentialKind::ServiceAccountKey, secret: key("reader@demo-project.iam.gserviceaccount.com", "saved"), account_id: None })
            .unwrap();
        let connection = test.legacy_connection("demo-project", "SERVICE_ACCOUNT_KEY", Some(&key("reader@demo-project.iam.gserviceaccount.com", "from-connection")), "2026-12-01T00:00:00Z");
        test.database.migrate_cloud_connections_to_accounts_with(&|_| Err("credential vault unavailable".to_string())).unwrap();
        assert_eq!(test.account_of(&connection), None, "the move waits");
        assert!(crate::credentials::read_cloud_account_key(&saved).unwrap().expose().contains("saved"), "the account key is kept");
        // 새로 저장하는 로그인도 읽기 오류면 멈춘다(덮어쓰지 않는다).
        let probe_failed = test.database.keep_cloud_account_with(
            CloudCredentialKind::ServiceAccountKey,
            &key("reader@demo-project.iam.gserviceaccount.com", "other"),
            false,
            &|_| Err("credential vault unavailable".to_string()),
        );
        assert!(probe_failed.is_err());
        assert!(crate::credentials::read_cloud_account_key(&saved).unwrap().expose().contains("saved"));

        test.database.migrate_cloud_connections_to_accounts().unwrap();
        assert_eq!(test.account_of(&connection).as_deref(), Some(saved.as_str()));
        assert!(crate::credentials::read_cloud_account_key(&saved).unwrap().expose().contains("saved"), "a key that is there is not replaced");
    }

    #[test]
    fn an_account_in_use_is_not_removed_and_an_unused_one_takes_its_key_with_it() {
        let mut test = TestDatabase::open();
        let used = test.legacy_connection("demo-project", "SERVICE_ACCOUNT_KEY", Some(&key("reader@demo-project.iam.gserviceaccount.com", "used")), "2026-12-01T00:00:00Z");
        let database = test.reopen();
        let account = database.snapshot().unwrap().cloud_accounts.remove(0);
        assert!(database.remove_cloud_account(&account.id).err().unwrap().contains("used by a project"));
        assert!(crate::credentials::read_cloud_account_key(&account.id).is_ok());

        // 프로젝트에서 그 데이터를 빼면(연결 참조만 남음) 지울 수 있고, 키도 함께 지워진다.
        database.lock().unwrap().execute("DELETE FROM data_sources", []).unwrap();
        let state = database.remove_cloud_account(&account.id).unwrap();
        assert!(state.cloud_accounts.is_empty());
        assert!(crate::credentials::read_cloud_account_key(&account.id).is_err());
        let left: i64 = database.lock().unwrap().query_row("SELECT COUNT(*) FROM queryable_connections WHERE id = ?1", [&used], |row| row.get(0)).unwrap();
        assert_eq!(left, 0, "the unused connection reference was cleaned up first");
        assert!(database.remove_cloud_account(&account.id).err().unwrap().contains("no longer saved"));
    }
}
