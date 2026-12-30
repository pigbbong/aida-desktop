//! ChatGPT 구독 로그인(Sign in with ChatGPT)의 저장 상태(2026-12-23).
//!
//! `app_settings`에는 비밀이 아닌 것만 둔다: 이 앱 설치의 host id(`urn:uuid:`), OpenAI가 준 client id, 계정 이메일·subject,
//! 로그인 시각, 불투명한 credential 참조, 로그인 generation, 플랜이 내놓은 모델 목록과 고른 모델.
//! refresh token은 Windows Credential Manager에만 있고(`credentials::*_chatgpt_refresh_token`), access token은 저장하지 않는다
//! (`chatgpt.rs`가 메모리에만 둔다). 로그아웃하거나 다시 로그인해야 하면 token·계정을 지우고 host id·client id·이메일(다음 로그인의
//! 계정 힌트)은 남긴다. OpenAI가 client id를 거절했을 때만 client id도 버린다.

use rusqlite::Connection;
#[cfg(target_os = "windows")]
use serde_json::{json, Value};
use uuid::Uuid;

use crate::contracts::{is_model_id, MAX_LISTED_MODELS};
use crate::{ChatgptPlanState, LlmModelOption, LlmProvider, LlmVerification, WorkspaceState};

use super::AppDatabase;

pub(super) const HOST_ID_KEY: &str = "llm.chatgpt.host_id";
pub(super) const CLIENT_ID_KEY: &str = "llm.chatgpt.client_id";
pub(super) const REFERENCE_KEY: &str = "llm.chatgpt.reference";
pub(super) const EMAIL_KEY: &str = "llm.chatgpt.email";
pub(super) const SUBJECT_KEY: &str = "llm.chatgpt.subject";
pub(super) const SIGNED_IN_AT_KEY: &str = "llm.chatgpt.signed_in_at";
pub(super) const MODEL_KEY: &str = "llm.chatgpt.model";
pub(super) const MODELS_KEY: &str = "llm.chatgpt.models";
pub(super) const MODELS_CHECKED_AT_KEY: &str = "llm.chatgpt.models_checked_at";
/// refresh token을 새 참조에 쓰는 동안만 있는 그 참조(쓰는 도중 꺼지면 다음 저장·정리가 지운다).
pub(super) const PENDING_REFERENCE_KEY: &str = "llm.chatgpt.pending_reference";
/// 로그인할 때마다 바뀌고 로그아웃하면 지워진다. 이전 로그인으로 시작한 갱신·확인 결과를 알아보고 버린다.
pub(super) const GENERATION_KEY: &str = "llm.chatgpt.generation";

/// 모델 요청이 어느 로그인으로 만들어졌는지(`generation`). desktop 안에서만 쓰고 sidecar로 보내기 전에 뺀다
/// (`chatgpt::attach_plan_token`): 요청이 기다리는 사이 다른 로그인으로 바뀌었으면 보내지 않는다.
pub(crate) const REQUEST_SIGN_IN_FIELD: &str = "signInGeneration";

/// 로그인한 계정으로 token을 갱신하는 데 필요한 것(비밀 아님).
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct ChatgptLogin {
    pub client_id: String,
    pub reference: String,
    pub subject: String,
    pub generation: String,
}

/// 로그인을 시작할 때 쓰는 것: host id(없으면 만든다), 받은 적 있는 client id, 계정 힌트(이메일).
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct ChatgptSignInContext {
    pub host_id: String,
    pub client_id: Option<String>,
    pub login_hint: Option<String>,
}

pub(crate) fn is_client_id(value: &str) -> bool {
    (1..=200).contains(&value.len())
        && value.bytes().all(|byte| byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'-')
        && value != "dynamic_agent_client"
}

fn is_subject(value: &str) -> bool {
    (1..=255).contains(&value.len()) && value.bytes().all(|byte| (0x21..=0x7e).contains(&byte))
}

fn is_email(value: &str) -> bool {
    (3..=254).contains(&value.len()) && value.contains('@') && !value.chars().any(|character| character.is_control() || character.is_whitespace())
}

impl AppDatabase {
    pub(super) fn chatgpt_plan_state(connection: &Connection) -> Result<ChatgptPlanState, String> {
        let signed_in = Self::chatgpt_signed_in(connection)?;
        Ok(ChatgptPlanState {
            signed_in,
            email: if signed_in { Self::setting(connection, EMAIL_KEY)?.filter(|email| is_email(email)) } else { None },
            signed_in_at: if signed_in { Self::setting(connection, SIGNED_IN_AT_KEY)? } else { None },
            model: Self::setting(connection, MODEL_KEY)?.filter(|model| is_model_id(model)),
            models: if signed_in { Self::chatgpt_models(connection)? } else { Vec::new() },
            models_checked_at: if signed_in { Self::setting(connection, MODELS_CHECKED_AT_KEY)? } else { None },
        })
    }

    /// 로그인돼 있다: 참조·generation·client id·subject가 모두 있다(token 자체는 Credential Manager에 있다).
    pub(super) fn chatgpt_signed_in(connection: &Connection) -> Result<bool, String> {
        Ok(Self::setting(connection, REFERENCE_KEY)?.is_some()
            && Self::setting(connection, GENERATION_KEY)?.is_some()
            && Self::setting(connection, CLIENT_ID_KEY)?.is_some_and(|id| is_client_id(&id))
            && Self::setting(connection, SUBJECT_KEY)?.is_some_and(|subject| is_subject(&subject)))
    }

    fn chatgpt_models(connection: &Connection) -> Result<Vec<LlmModelOption>, String> {
        Ok(Self::setting(connection, MODELS_KEY)?
            .map(|text| serde_json::from_str::<Vec<LlmModelOption>>(&text).unwrap_or_default())
            .unwrap_or_default()
            .into_iter()
            .filter(|option| is_model_id(&option.id))
            .collect())
    }

    pub(crate) fn chatgpt_sign_in_context(&self) -> Result<ChatgptSignInContext, String> {
        let connection = self.lock()?;
        let host_id = match Self::setting(&connection, HOST_ID_KEY)?.filter(|id| id.starts_with("urn:uuid:")) {
            Some(id) => id,
            None => {
                let id = format!("urn:uuid:{}", Uuid::new_v4());
                Self::set_setting(&connection, HOST_ID_KEY, &id)?;
                id
            }
        };
        Ok(ChatgptSignInContext {
            host_id,
            client_id: Self::setting(&connection, CLIENT_ID_KEY)?.filter(|id| is_client_id(id)),
            login_hint: Self::setting(&connection, EMAIL_KEY)?.filter(|email| is_email(email)),
        })
    }

    pub(crate) fn chatgpt_login(&self) -> Result<ChatgptLogin, String> {
        let connection = self.lock()?;
        let signed_out = || "Sign in with ChatGPT in Settings first.".to_string();
        if !Self::chatgpt_signed_in(&connection)? {
            return Err(signed_out());
        }
        Ok(ChatgptLogin {
            client_id: Self::setting(&connection, CLIENT_ID_KEY)?.ok_or_else(signed_out)?,
            reference: Self::setting(&connection, REFERENCE_KEY)?.ok_or_else(signed_out)?,
            subject: Self::setting(&connection, SUBJECT_KEY)?.ok_or_else(signed_out)?,
            generation: Self::setting(&connection, GENERATION_KEY)?.ok_or_else(signed_out)?,
        })
    }

    /// 로그인을 저장한다. refresh token은 늘 새 참조에 다 쓴 뒤(쓰기 전에 그 참조를 `PENDING_REFERENCE_KEY`로 적어 두어
    /// 중간에 꺼져도 추적되지 않는 비밀이 남지 않게) 설정의 계정·참조·generation을 transaction 하나로 바꾼다.
    /// 그래서 어느 단계에서 실패해도 설정의 계정과 그 참조의 token은 같은 로그인의 것이다(실패하면 이전 로그인이 그대로 남는다).
    /// 다른 계정이면 그 계정의 모델 목록을 버린다.
    /// 로그인은 사용자가 이 방식을 쓰려고 한 일이므로 OpenAI 인증 방식을 ChatGPT 플랜으로, 쓰는 provider를 OpenAI로 정한다.
    #[cfg(target_os = "windows")]
    pub(crate) fn save_chatgpt_sign_in(&self, client_id: &str, subject: &str, email: Option<&str>, refresh_token: &str) -> Result<String, String> {
        if !is_client_id(client_id) || !is_subject(subject) {
            return Err("ChatGPT sign-in could not be completed. Sign in with ChatGPT again.".to_string());
        }
        let generation = Uuid::new_v4().to_string();
        self.replace_chatgpt_token(refresh_token, |connection| {
            if Self::setting(connection, SUBJECT_KEY)?.as_deref() != Some(subject) {
                Self::delete_settings(connection, &[MODELS_KEY, MODELS_CHECKED_AT_KEY])?;
            }
            Self::set_setting(connection, CLIENT_ID_KEY, client_id)?;
            Self::set_setting(connection, SUBJECT_KEY, subject)?;
            match email.filter(|email| is_email(email)) {
                Some(email) => Self::set_setting(connection, EMAIL_KEY, email)?,
                None => Self::delete_settings(connection, &[EMAIL_KEY])?,
            }
            let now = Self::utc_now(connection)?;
            Self::set_setting(connection, SIGNED_IN_AT_KEY, &now)?;
            Self::set_setting(connection, GENERATION_KEY, &generation)?;
            Self::set_setting(connection, super::llm_repository::AUTH_METHOD_KEY, crate::LlmAuthMethod::ChatgptPlan.as_setting())?;
            Self::set_setting(connection, super::llm_repository::ACTIVE_PROVIDER_KEY, LlmProvider::Openai.as_setting())
        })?;
        Ok(generation)
    }

    /// 갱신으로 바뀐 refresh token을 저장한다(로그인 저장과 같이 새 참조에 쓰고 transaction으로 바꾼다).
    /// 그 사이 로그아웃·재로그인했으면(generation이 다르면) 버린다.
    #[cfg(target_os = "windows")]
    pub(crate) fn keep_rotated_chatgpt_token(&self, login: &ChatgptLogin, refresh_token: &str) -> Result<(), String> {
        self.replace_chatgpt_token(refresh_token, |connection| {
            if Self::setting(connection, GENERATION_KEY)?.as_deref() != Some(login.generation.as_str()) {
                return Err("The ChatGPT sign-in changed while it was being refreshed.".to_string());
            }
            Ok(())
        })
    }

    /// refresh token을 새 참조에 쓰고, `update`와 참조 교체를 transaction 하나로 저장한 뒤 이전 참조의 token을 지운다.
    /// 어느 단계든 실패하면 새 참조의 token을 지우고 설정은 그대로 둔다.
    #[cfg(target_os = "windows")]
    fn replace_chatgpt_token(&self, refresh_token: &str, update: impl FnOnce(&Connection) -> Result<(), String>) -> Result<(), String> {
        let reference = Uuid::new_v4().to_string();
        {
            let connection = self.lock()?;
            Self::drop_pending_chatgpt_token(&connection)?;
            Self::set_setting(&connection, PENDING_REFERENCE_KEY, &reference)?;
        }
        let stored = crate::credentials::store_chatgpt_refresh_token(&reference, refresh_token).and_then(|_| {
            let mut connection = self.lock()?;
            let failed = || "Unable to update the ChatGPT sign-in settings.".to_string();
            let transaction = connection.transaction().map_err(|_| failed())?;
            update(&transaction)?;
            let previous = Self::setting(&transaction, REFERENCE_KEY)?;
            Self::set_setting(&transaction, REFERENCE_KEY, &reference)?;
            Self::delete_settings(&transaction, &[PENDING_REFERENCE_KEY])?;
            transaction.commit().map_err(|_| failed())?;
            Ok(previous)
        });
        match stored {
            Ok(previous) => {
                // 이전 token은 이제 어디서도 가리키지 않는다. 지우지 못해도 로그인은 맞다.
                if let Some(previous) = previous.filter(|previous| *previous != reference) {
                    let _ = crate::credentials::delete_chatgpt_refresh_token(&previous);
                }
                Ok(())
            }
            Err(error) => {
                let _ = crate::credentials::delete_chatgpt_refresh_token(&reference);
                if let Ok(connection) = self.lock() {
                    let _ = Self::delete_settings(&connection, &[PENDING_REFERENCE_KEY]);
                }
                Err(error)
            }
        }
    }

    /// 쓰는 도중 앱이 꺼져 남은 새 참조의 token을 지운다(지금 로그인의 참조는 건드리지 않는다).
    #[cfg(target_os = "windows")]
    fn drop_pending_chatgpt_token(connection: &Connection) -> Result<(), String> {
        if let Some(pending) = Self::setting(connection, PENDING_REFERENCE_KEY)? {
            if Self::setting(connection, REFERENCE_KEY)?.as_deref() != Some(pending.as_str()) {
                crate::credentials::delete_chatgpt_refresh_token(&pending)?;
            }
            Self::delete_settings(connection, &[PENDING_REFERENCE_KEY])?;
        }
        Ok(())
    }

    /// 로그아웃 또는 다시 로그인해야 함: token과 계정 표시를 지운다. `generation`이 주어지면 그 로그인일 때만
    /// (그 사이 새로 로그인했으면 그대로 둔다). `forget_client`면 OpenAI가 거절한 client id도 버린다.
    /// token을 먼저 지우고 설정은 transaction 하나로 지운다(설정을 지우지 못하면 로그인은 token이 없어 다시 로그인을 안내한다).
    #[cfg(target_os = "windows")]
    pub(crate) fn clear_chatgpt_sign_in(&self, generation: Option<&str>, forget_client: bool) -> Result<WorkspaceState, String> {
        {
            let mut connection = self.lock()?;
            if generation.is_some() && Self::setting(&connection, GENERATION_KEY)?.as_deref() != generation {
                drop(connection);
                return self.snapshot();
            }
            Self::drop_pending_chatgpt_token(&connection)?;
            if let Some(reference) = Self::setting(&connection, REFERENCE_KEY)? {
                crate::credentials::delete_chatgpt_refresh_token(&reference)?;
            }
            let failed = || "Unable to update the ChatGPT sign-in settings.".to_string();
            let transaction = connection.transaction().map_err(|_| failed())?;
            Self::delete_settings(&transaction, &[REFERENCE_KEY, SUBJECT_KEY, SIGNED_IN_AT_KEY, GENERATION_KEY, MODELS_KEY, MODELS_CHECKED_AT_KEY])?;
            if forget_client {
                Self::delete_settings(&transaction, &[CLIENT_ID_KEY])?;
            }
            transaction.commit().map_err(|_| failed())?;
        }
        self.snapshot()
    }

    /// 플랜 모델 확인(`llm-verify`)의 sidecar 입력과 그것을 시작한 로그인 generation. access token은 보낼 때 붙는다
    /// (`chatgpt::attach_plan_token`).
    #[cfg(target_os = "windows")]
    pub(crate) fn chatgpt_verification_request(&self) -> Result<(Value, String), String> {
        let login = self.chatgpt_login()?;
        let request = json!({
            "provider": LlmProvider::Openai.as_setting(),
            "authMethod": crate::LlmAuthMethod::ChatgptPlan.as_setting(),
            "verifiedModels": LlmProvider::Openai.verified_models(),
            REQUEST_SIGN_IN_FIELD: login.generation,
        });
        Ok((request, login.generation))
    }

    /// 플랜이 내놓은 모델을 저장한다(서버 순서, AIDA가 검증한 것 표시). 고른 모델이 없으면 목록에 있는
    /// AIDA 검증 모델 중 첫 것을 고른다(로그인 한 번으로 바로 쓰게). 고른 모델은 목록에서 빠져도 바꾸지 않는다.
    pub(crate) fn record_chatgpt_models(&self, verification: LlmVerification, generation: &str) -> Result<WorkspaceState, String> {
        if !verification.verified {
            return Err("The ChatGPT plan could not be checked.".to_string());
        }
        let verified = LlmProvider::Openai.verified_models();
        let mut models: Vec<LlmModelOption> = Vec::new();
        for option in verification.models.into_iter().take(MAX_LISTED_MODELS) {
            if !is_model_id(&option.id) {
                return Err("The GPT model list contained an invalid model ID.".to_string());
            }
            if !models.iter().any(|known| known.id == option.id) {
                let is_verified = verified.contains(&option.id.as_str());
                models.push(LlmModelOption { id: option.id, verified: is_verified });
            }
        }
        let list = serde_json::to_string(&models).map_err(|_| "Unable to record the GPT model list.".to_string())?;
        {
            let connection = self.lock()?;
            if Self::setting(&connection, GENERATION_KEY)?.as_deref() != Some(generation) {
                return Err("The ChatGPT sign-in changed while it was being checked. Check the connection again.".to_string());
            }
            let now = Self::utc_now(&connection)?;
            Self::set_setting(&connection, MODELS_KEY, &list)?;
            Self::set_setting(&connection, MODELS_CHECKED_AT_KEY, &now)?;
            if Self::setting(&connection, MODEL_KEY)?.filter(|model| is_model_id(model)).is_none() {
                if let Some(first) = models.iter().find(|option| option.verified) {
                    Self::set_setting(&connection, MODEL_KEY, &first.id)?;
                }
            }
        }
        self.snapshot()
    }

    /// 플랜이 내놓은 모델(마지막 확인 목록)만 고를 수 있다.
    pub(crate) fn select_chatgpt_model(&self, model: String) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            if !Self::chatgpt_signed_in(&connection)? {
                return Err("Sign in with ChatGPT in Settings first.".to_string());
            }
            if !Self::chatgpt_models(&connection)?.iter().any(|option| option.id == model) {
                return Err("Choose a GPT model from the list. Check the connection to refresh the list.".to_string());
            }
            Self::set_setting(&connection, MODEL_KEY, &model)?;
        }
        self.snapshot()
    }

    /// 분석 요청의 `llm` 객체(ChatGPT 플랜). access token은 담지 않는다: 보내기 직전에 붙인다.
    /// 만든 때의 로그인(generation)을 담아, 그 로그인이 바뀌면 이 요청은 보내지 않는다.
    #[cfg(target_os = "windows")]
    pub(super) fn chatgpt_analysis_config(connection: &Connection) -> Result<Value, String> {
        let model = Self::setting(connection, MODEL_KEY)?.filter(|model| is_model_id(model)).ok_or_else(|| {
            "Select a GPT model for the ChatGPT plan in Settings before analyzing.".to_string()
        })?;
        let generation = Self::setting(connection, GENERATION_KEY)?.ok_or_else(|| "Sign in with ChatGPT in Settings first.".to_string())?;
        Ok(json!({
            "provider": LlmProvider::Openai.as_setting(),
            "authMethod": crate::LlmAuthMethod::ChatgptPlan.as_setting(),
            "model": model,
            REQUEST_SIGN_IN_FIELD: generation,
        }))
    }

    pub(super) fn chatgpt_model(connection: &Connection) -> Result<Option<String>, String> {
        Ok(Self::setting(connection, MODEL_KEY)?.filter(|model| is_model_id(model)))
    }

    fn delete_settings(connection: &Connection, keys: &[&str]) -> Result<(), String> {
        for key in keys {
            connection
                .execute("DELETE FROM app_settings WHERE key = ?1", [key])
                .map_err(|_| "Unable to update the ChatGPT sign-in settings.".to_string())?;
        }
        Ok(())
    }

    fn utc_now(connection: &Connection) -> Result<String, String> {
        connection
            .query_row("SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')", [], |row| row.get::<_, String>(0))
            .map_err(|_| "Unable to read the current time.".to_string())
    }
}

#[cfg(all(test, target_os = "windows"))]
mod tests {
    use super::*;
    use crate::LlmAuthMethod;

    /// `tests/fixtures/contracts/chatgpt-plan.json`을 sidecar·프론트엔드 테스트와 공유한다.
    fn fixture() -> Value {
        serde_json::from_str(include_str!("../../../tests/fixtures/contracts/chatgpt-plan.json")).unwrap()
    }

    const REFRESH: &str = "fixture-plan-refresh-token-not-real-0000ef56";

    /// 격리된 데이터 폴더. 테스트가 실패해도 Credential Manager 항목을 지운다.
    struct TestDatabase {
        root: std::path::PathBuf,
        database: AppDatabase,
    }

    impl TestDatabase {
        fn open() -> Self {
            let root = std::env::temp_dir().join(format!("aida-chatgpt-plan-{}", Uuid::new_v4()));
            std::fs::create_dir_all(&root).unwrap();
            let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
            Self { root, database }
        }

        fn reopen(&self) -> AppDatabase {
            AppDatabase::open_at(self.root.join("workspace.sqlite3")).unwrap()
        }

        fn setting(&self, key: &str) -> Option<String> {
            AppDatabase::setting(&self.database.lock().unwrap(), key).unwrap()
        }

        /// 로그인하고 fixture의 플랜 모델 목록으로 확인을 마친다.
        fn sign_in(&self) -> String {
            let generation = self.database.save_chatgpt_sign_in("oaiapp_fixture01", "user-fixture-subject", Some("reader@example.com"), REFRESH).unwrap();
            let verification: LlmVerification = serde_json::from_value(fixture()["verifyResponse"].clone()).unwrap();
            self.database.record_chatgpt_models(verification, &generation).unwrap();
            generation
        }
    }

    impl Drop for TestDatabase {
        fn drop(&mut self) {
            for reference in [self.setting(REFERENCE_KEY), self.setting(PENDING_REFERENCE_KEY)].into_iter().flatten() {
                let _ = crate::credentials::delete_chatgpt_refresh_token(&reference);
            }
            for reference in [self.setting("llm.api_key_reference"), self.setting("llm.anthropic.api_key_reference")].into_iter().flatten() {
                let _ = crate::credentials::delete_llm_api_key(&reference, "test");
            }
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    fn state(database: &AppDatabase) -> crate::LlmConnectionState {
        database.snapshot().unwrap().preferences.llm_connection
    }

    fn analysis_llm(database: &AppDatabase) -> Option<Value> {
        AppDatabase::llm_analysis_config(&database.lock().unwrap()).unwrap()
    }

    #[test]
    fn signing_in_keeps_the_token_out_of_app_state_and_survives_a_restart() {
        let test = TestDatabase::open();
        let context = test.database.chatgpt_sign_in_context().unwrap();
        assert!(context.host_id.starts_with("urn:uuid:") && context.client_id.is_none() && context.login_hint.is_none());
        assert_eq!(test.database.chatgpt_sign_in_context().unwrap().host_id, context.host_id, "one host id per app data folder");

        let generation = test.sign_in();
        let mut connection = serde_json::to_value(state(&test.database)).unwrap();
        // 시각은 실행할 때 정해진다. 나머지는 공유 fixture와 같다.
        let plan = connection["chatgptPlan"].as_object_mut().unwrap();
        assert!(plan.remove("signedInAt").unwrap().is_string() && plan.remove("modelsCheckedAt").unwrap().is_string());
        let mut expected = fixture()["connectionState"].clone();
        let expected_plan = expected["chatgptPlan"].as_object_mut().unwrap();
        expected_plan.remove("signedInAt");
        expected_plan.remove("modelsCheckedAt");
        assert_eq!(connection, expected);
        // 고른 모델이 없어 목록의 AIDA 검증 모델을 골랐다. 분석 요청에는 token이 없다(보낼 때 붙는다).
        // 만든 때의 로그인을 담는다(보낼 때 빼고 token을 붙여 fixture의 `analysisRequestLlm`이 된다).
        let mut expected_llm = fixture()["analysisRequestLlm"].as_object().unwrap().iter().filter(|(key, _)| *key != "accessToken")
            .map(|(key, value)| (key.clone(), value.clone())).collect::<serde_json::Map<_, _>>();
        expected_llm.insert(REQUEST_SIGN_IN_FIELD.to_string(), Value::String(generation.clone()));
        assert_eq!(analysis_llm(&test.database), Some(Value::Object(expected_llm.clone())));

        let sqlite = std::fs::read(test.root.join("workspace.sqlite3")).unwrap();
        assert!(!sqlite.windows(REFRESH.len()).any(|window| window == REFRESH.as_bytes()), "no token in app state");
        let reference = test.setting(REFERENCE_KEY).unwrap();
        assert_eq!(crate::credentials::read_chatgpt_refresh_token(&reference).unwrap().expose(), REFRESH);

        let restarted = test.reopen();
        assert!(state(&restarted).chatgpt_plan.unwrap().signed_in);
        assert_eq!(AppDatabase::llm_analysis_config(&restarted.lock().unwrap()).unwrap(), Some(Value::Object(expected_llm)));
        let login = restarted.chatgpt_login().unwrap();
        assert_eq!((login.client_id.as_str(), login.subject.as_str()), ("oaiapp_fixture01", "user-fixture-subject"));
        let again = restarted.chatgpt_sign_in_context().unwrap();
        assert_eq!((again.client_id.as_deref(), again.login_hint.as_deref()), (Some("oaiapp_fixture01"), Some("reader@example.com")));
    }

    #[test]
    fn the_plan_method_never_falls_back_to_the_api_key() {
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        test.database.select_llm_model(LlmProvider::Openai, "gpt-6-astra".to_string()).unwrap();
        assert_eq!(analysis_llm(&test.database).unwrap()["authMethod"], "API_KEY");

        // 플랜을 골랐지만 로그인하지 않았다: OpenAI를 쓰지 않는다(키로 대체하지 않음).
        let connection = test.database.select_llm_auth_method(LlmAuthMethod::ChatgptPlan).unwrap().preferences.llm_connection;
        assert_eq!((connection.auth_method, connection.active_provider), (LlmAuthMethod::ChatgptPlan, None));
        assert!(analysis_llm(&test.database).is_none());
        let refused = test.database.select_llm_provider(LlmProvider::Openai).err().unwrap();
        assert!(refused.contains("Sign in with ChatGPT"), "{refused}");

        test.sign_in();
        assert_eq!(analysis_llm(&test.database).unwrap()["authMethod"], "CHATGPT_PLAN");
        // 플랜으로 쓰는 동안 API key를 지워도 OpenAI 연결은 그대로다.
        let connection = test.database.delete_llm_api_key(LlmProvider::Openai).unwrap().preferences.llm_connection;
        assert_eq!(connection.active_provider, Some(LlmProvider::Openai));
        // API key 방식으로 돌아가면 키가 없으므로 OpenAI를 쓰지 않는다(플랜으로 대체하지 않음).
        let connection = test.database.select_llm_auth_method(LlmAuthMethod::ApiKey).unwrap().preferences.llm_connection;
        assert_eq!(connection.active_provider, None);
        assert!(connection.chatgpt_plan.unwrap().signed_in, "the sign-in stays for later");
    }

    #[test]
    fn signing_out_keeps_only_the_app_registration_and_the_account_hint() {
        let test = TestDatabase::open();
        let generation = test.sign_in();
        let reference = test.setting(REFERENCE_KEY).unwrap();

        // 그 사이 다시 로그인했으면 이전 로그인의 정리는 아무것도 지우지 않는다.
        test.database.clear_chatgpt_sign_in(Some("another-generation"), false).unwrap();
        assert!(state(&test.database).chatgpt_plan.unwrap().signed_in);

        let connection = test.database.clear_chatgpt_sign_in(Some(&generation), false).unwrap().preferences.llm_connection;
        let plan = connection.chatgpt_plan.unwrap();
        assert!(!plan.signed_in && plan.email.is_none() && plan.models.is_empty());
        assert_eq!(connection.active_provider, None, "no provider until the user signs in again or picks another");
        assert_eq!(connection.auth_method, LlmAuthMethod::ChatgptPlan, "the method is not switched");
        assert!(crate::credentials::read_chatgpt_refresh_token(&reference).is_err(), "the token is removed");
        assert!(test.database.chatgpt_login().is_err());
        let context = test.database.chatgpt_sign_in_context().unwrap();
        assert_eq!((context.client_id.as_deref(), context.login_hint.as_deref()), (Some("oaiapp_fixture01"), Some("reader@example.com")));

        // OpenAI가 client id를 거절했으면 그것도 버린다(다음 로그인은 새로 등록한다).
        test.sign_in();
        test.database.clear_chatgpt_sign_in(None, true).unwrap();
        assert!(test.database.chatgpt_sign_in_context().unwrap().client_id.is_none());
    }

    /// 로그아웃은 ChatGPT 로그인만 지운다. 다른 provider(Claude API)를 쓰고 있었으면 그대로 그 provider로 분석한다
    /// (설정 화면의 로그아웃 확인 문구가 이 결과를 따른다).
    #[test]
    fn signing_out_of_the_plan_keeps_another_provider_in_use() {
        let test = TestDatabase::open();
        test.database.select_llm_auth_method(LlmAuthMethod::ChatgptPlan).unwrap();
        let generation = test.sign_in();
        let key = "sk-ant-fixture-not-a-real-key-0000cd34".to_string();
        test.database.save_llm_api_key(LlmProvider::Anthropic, key).unwrap();
        let connection = test.database.select_llm_provider(LlmProvider::Anthropic).unwrap().preferences.llm_connection;
        assert_eq!(connection.active_provider, Some(LlmProvider::Anthropic));
        assert!(connection.chatgpt_plan.unwrap().signed_in);

        let connection = test.database.clear_chatgpt_sign_in(Some(&generation), false).unwrap().preferences.llm_connection;
        assert!(!connection.chatgpt_plan.unwrap().signed_in);
        assert_eq!(connection.active_provider, Some(LlmProvider::Anthropic), "Claude API stays in use after signing out of the plan");
        assert_eq!(connection.auth_method, LlmAuthMethod::ChatgptPlan);
    }

    #[test]
    fn late_refresh_and_check_results_of_an_earlier_sign_in_are_discarded() {
        let test = TestDatabase::open();
        let first = test.sign_in();
        let login = test.database.chatgpt_login().unwrap();
        test.database.keep_rotated_chatgpt_token(&login, "fixture-plan-refresh-token-not-real-0001ef56").unwrap();
        // 바뀐 token은 새 참조에 두고, 더는 가리키지 않는 이전 항목은 지운다.
        let rotated = test.database.chatgpt_login().unwrap();
        assert_ne!(rotated.reference, login.reference);
        assert_eq!(rotated.generation, first, "rotating keeps the sign-in");
        assert_eq!(crate::credentials::read_chatgpt_refresh_token(&rotated.reference).unwrap().expose(), "fixture-plan-refresh-token-not-real-0001ef56");
        assert!(crate::credentials::read_chatgpt_refresh_token(&login.reference).is_err());

        let second = test.sign_in();
        assert_ne!(first, second);
        let current = test.setting(REFERENCE_KEY).unwrap();
        assert!(test.database.keep_rotated_chatgpt_token(&rotated, "fixture-plan-refresh-token-not-real-0002ef56").is_err());
        assert_eq!(test.setting(REFERENCE_KEY).unwrap(), current);
        assert_eq!(crate::credentials::read_chatgpt_refresh_token(&current).unwrap().expose(), REFRESH, "the newer sign-in's token stays");
        assert!(test.setting(PENDING_REFERENCE_KEY).is_none(), "the refused token is not left behind");
        let verification: LlmVerification = serde_json::from_value(fixture()["verifyResponse"].clone()).unwrap();
        let late = test.database.record_chatgpt_models(verification, &first).err().unwrap();
        assert!(late.contains("changed while it was being checked"), "{late}");
    }

    /// 다른 계정으로 다시 로그인하다 SQLite 저장이 실패하면 이전 계정·참조·token이 그대로 남고
    /// 새로 쓴 credential은 지운다. 성공하면 새 참조로 바꾸고 이전 credential을 지우며, 재시작해도 계정과 token이 맞는다.
    #[test]
    fn a_failed_re_sign_in_keeps_the_earlier_account_and_token_and_a_finished_one_survives_a_restart() {
        let test = TestDatabase::open();
        let first = test.sign_in();
        let old_reference = test.setting(REFERENCE_KEY).unwrap();
        let other_token = "fixture-plan-refresh-token-not-real-0003ef56";
        let credential_writes = |reference: &str| crate::credentials::read_chatgpt_refresh_token(reference).is_ok();
        {
            let connection = test.database.lock().unwrap();
            connection
                .execute_batch(
                    "CREATE TEMP TRIGGER fail_generation BEFORE UPDATE ON app_settings WHEN NEW.key = 'llm.chatgpt.generation'
                     BEGIN SELECT RAISE(ABORT, 'injected failure'); END;",
                )
                .unwrap();
        }
        let failed = test.database.save_chatgpt_sign_in("oaiapp_fixture01", "user-other-subject", Some("other@example.com"), other_token);
        assert!(failed.is_err());
        let login = test.database.chatgpt_login().unwrap();
        assert_eq!((login.subject.as_str(), login.generation.as_str(), login.reference.as_str()), ("user-fixture-subject", first.as_str(), old_reference.as_str()));
        assert_eq!(crate::credentials::read_chatgpt_refresh_token(&old_reference).unwrap().expose(), REFRESH);
        assert!(test.setting(PENDING_REFERENCE_KEY).is_none());
        assert_eq!(state(&test.database).chatgpt_plan.unwrap().email.as_deref(), Some("reader@example.com"));
        let restarted = test.reopen();
        assert_eq!(restarted.chatgpt_login().unwrap().subject, "user-fixture-subject");

        test.database.lock().unwrap().execute_batch("DROP TRIGGER fail_generation;").unwrap();
        let second = test.database.save_chatgpt_sign_in("oaiapp_fixture01", "user-other-subject", Some("other@example.com"), other_token).unwrap();
        let new_reference = test.setting(REFERENCE_KEY).unwrap();
        assert_ne!(new_reference, old_reference);
        assert!(!credential_writes(&old_reference), "the earlier account's token is removed");
        let restarted = test.reopen();
        let login = restarted.chatgpt_login().unwrap();
        assert_eq!((login.subject.as_str(), login.generation.as_str(), login.reference.as_str()), ("user-other-subject", second.as_str(), new_reference.as_str()));
        assert_eq!(crate::credentials::read_chatgpt_refresh_token(&login.reference).unwrap().expose(), other_token);
        assert!(state(&restarted).chatgpt_plan.unwrap().models.is_empty(), "the other account's models are checked again");
    }

    /// 이전 실행이 credential을 쓰다 멈춰 남긴 참조는 다음 저장 때 지운다(로그인 참조는 바뀌지 않았다).
    #[test]
    fn a_token_left_by_an_interrupted_save_is_removed_by_the_next_save() {
        let test = TestDatabase::open();
        test.sign_in();
        let reference = test.setting(REFERENCE_KEY).unwrap();
        let orphan = Uuid::new_v4().to_string();
        crate::credentials::store_chatgpt_refresh_token(&orphan, "fixture-plan-refresh-token-not-real-0004ef56").unwrap();
        AppDatabase::set_setting(&test.database.lock().unwrap(), PENDING_REFERENCE_KEY, &orphan).unwrap();
        let restarted = test.reopen();
        assert_eq!(restarted.chatgpt_login().unwrap().reference, reference, "an unfinished save does not change the sign-in");

        let login = test.database.chatgpt_login().unwrap();
        test.database.keep_rotated_chatgpt_token(&login, "fixture-plan-refresh-token-not-real-0005ef56").unwrap();
        assert!(crate::credentials::read_chatgpt_refresh_token(&orphan).is_err());
        assert!(test.setting(PENDING_REFERENCE_KEY).is_none());
    }

    #[test]
    fn only_listed_plan_models_can_be_chosen_and_a_choice_is_not_changed_by_a_new_list() {
        let test = TestDatabase::open();
        assert!(test.database.select_chatgpt_model("gpt-6.1-sol".to_string()).err().unwrap().contains("Sign in with ChatGPT"));
        let generation = test.sign_in();
        test.database.select_chatgpt_model("gpt-6.2-nova".to_string()).unwrap();
        assert!(test.database.select_chatgpt_model("gpt-6-astra".to_string()).is_err(), "not offered by this plan");
        let shorter = LlmVerification { verified: true, models: vec![LlmModelOption { id: "gpt-6.1-sol".to_string(), verified: false }] };
        let plan = test.database.record_chatgpt_models(shorter, &generation).unwrap().preferences.llm_connection.chatgpt_plan.unwrap();
        assert_eq!(plan.model.as_deref(), Some("gpt-6.2-nova"), "the plan rejects it if it is gone; AIDA does not switch silently");
        assert_eq!(plan.models, vec![LlmModelOption { id: "gpt-6.1-sol".to_string(), verified: true }], "AIDA decides what is verified");
        let invalid = LlmVerification { verified: true, models: vec![LlmModelOption { id: "bad id".to_string(), verified: false }] };
        assert!(test.database.record_chatgpt_models(invalid, &generation).is_err());
        assert!(test.database.save_chatgpt_sign_in("dynamic_agent_client", "user-fixture-subject", None, REFRESH).is_err());
    }
}
