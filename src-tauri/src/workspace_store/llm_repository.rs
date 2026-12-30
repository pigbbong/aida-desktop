//! 애플리케이션 데이터 폴더 하나의 LLM 연결 설정(GPT·Claude API key, 2026-12-01부터 provider 둘).
//!
//! `app_settings`는 인증 방식, 지금 쓰는 provider, 그리고 provider마다 선택한 모델, 표시용 키 마지막 네 글자,
//! 키로 마지막에 가져온 모델 목록, 불투명한 credential 참조를 가진다. OpenAI는 예전 키 이름(`llm.*`)을
//! 그대로 쓰고 Anthropic은 `llm.anthropic.*`를 쓴다(예전 데이터를 옮기지 않는다).
//! API key 자체는 Windows Credential Manager에만 있고(provider마다 다른 참조) sidecar 실행 직전에 읽는다.
//! `llm.auth_method`는 OpenAI의 인증 방식이다: ChatGPT 플랜이면 OpenAI 연결은 ChatGPT 로그인(`chatgpt_repository.rs`)으로 쓴다.

use rusqlite::{params, Connection, OptionalExtension};
#[cfg(target_os = "windows")]
use serde_json::{json, Value};
#[cfg(target_os = "windows")]
use uuid::Uuid;

#[cfg(target_os = "windows")]
use crate::contracts::normalize_llm_api_key;
use crate::contracts::{is_model_id, MAX_LISTED_MODELS};
use crate::{
    LlmAuthMethod, LlmAuthMethodOption, LlmConnectionState, LlmModelOption, LlmProvider, LlmProviderConnection, LlmVerification,
    WorkspaceState,
};

use super::AppDatabase;

pub(super) const AUTH_METHOD_KEY: &str = "llm.auth_method";
/// 분석에 쓰는 provider: `OPENAI` | `ANTHROPIC` | `NONE`(쓰던 키를 지움). 없으면 예전 데이터: OpenAI 키가 있으면 OpenAI.
pub(super) const ACTIVE_PROVIDER_KEY: &str = "llm.provider";
const NO_PROVIDER: &str = "NONE";
/// 사용량 장부에 남기는 실패한 실행의 오류(사용자가 본 문장. 드라이버 메시지나 경로는 아님).
const MAX_FAILURE_MESSAGE_CHARS: usize = 500;

/// provider 하나의 설정 키.
struct ProviderKeys {
    model: &'static str,
    reference: &'static str,
    hint: &'static str,
    models: &'static str,
    checked_at: &'static str,
    /// 키를 저장할 때마다 바뀌고 삭제하면 지워진다. 그래서 이전 키로 시작한 확인
    /// (참조 자체는 재사용됨)을 알아보고 버릴 수 있다.
    generation: &'static str,
}

const OPENAI_KEYS: ProviderKeys = ProviderKeys {
    model: "llm.model",
    reference: "llm.api_key_reference",
    hint: "llm.api_key_hint",
    models: "llm.models",
    checked_at: "llm.models_checked_at",
    generation: "llm.api_key_generation",
};

const ANTHROPIC_KEYS: ProviderKeys = ProviderKeys {
    model: "llm.anthropic.model",
    reference: "llm.anthropic.api_key_reference",
    hint: "llm.anthropic.api_key_hint",
    models: "llm.anthropic.models",
    checked_at: "llm.anthropic.models_checked_at",
    generation: "llm.anthropic.api_key_generation",
};

fn keys(provider: LlmProvider) -> &'static ProviderKeys {
    match provider {
        LlmProvider::Openai => &OPENAI_KEYS,
        LlmProvider::Anthropic => &ANTHROPIC_KEYS,
    }
}

impl AppDatabase {
    pub(super) fn llm_connection_state(connection: &Connection) -> Result<LlmConnectionState, String> {
        let active = Self::active_llm_provider(connection)?;
        let providers = LlmProvider::ALL
            .into_iter()
            .map(|provider| Self::llm_provider_connection(connection, provider))
            .collect::<Result<Vec<_>, String>>()?;
        // 위쪽 필드는 지금 쓰는 provider(없으면 OpenAI)의 값이다(예전 화면 호환).
        let focus = providers
            .iter()
            .find(|state| state.provider == active.unwrap_or(LlmProvider::Openai))
            .cloned()
            .expect("every provider has a state");
        Ok(LlmConnectionState {
            provider: focus.provider.as_setting().to_string(),
            auth_method: Self::llm_auth_method(connection)?,
            auth_methods: [LlmAuthMethod::ApiKey, LlmAuthMethod::ChatgptPlan]
                .into_iter()
                .map(|method| LlmAuthMethodOption { method, available: method.is_available() })
                .collect(),
            api_key_registered: focus.api_key_registered,
            api_key_hint: focus.api_key_hint,
            model: focus.model,
            models: focus.models,
            models_checked_at: focus.models_checked_at,
            active_provider: active,
            providers,
            chatgpt_plan: Some(Self::chatgpt_plan_state(connection)?),
        })
    }

    fn llm_provider_connection(connection: &Connection, provider: LlmProvider) -> Result<LlmProviderConnection, String> {
        let keys = keys(provider);
        let hint = Self::setting(connection, keys.hint)?;
        let registered = hint.is_some() && Self::setting(connection, keys.reference)?.is_some();
        Ok(LlmProviderConnection {
            provider,
            api_key_registered: registered,
            api_key_hint: if registered { hint } else { None },
            model: Self::setting(connection, keys.model)?.filter(|model| is_model_id(model)),
            models: Self::llm_models(connection, provider)?,
            models_checked_at: Self::setting(connection, keys.checked_at)?,
        })
    }

    fn llm_key_registered(connection: &Connection, provider: LlmProvider) -> Result<bool, String> {
        let keys = keys(provider);
        Ok(Self::setting(connection, keys.hint)?.is_some() && Self::setting(connection, keys.reference)?.is_some())
    }

    /// provider를 분석에 쓸 수 있다: OpenAI가 ChatGPT 플랜 방식이면 로그인돼 있고, 그 밖에는 API key가 등록돼 있다.
    /// 방식 사이에 대체하지 않는다(플랜 로그인이 없으면 등록된 OpenAI 키가 있어도 쓰지 않는다).
    fn llm_provider_ready(connection: &Connection, provider: LlmProvider) -> Result<bool, String> {
        if Self::uses_chatgpt_plan(connection, provider)? {
            return Self::chatgpt_signed_in(connection);
        }
        Self::llm_key_registered(connection, provider)
    }

    /// OpenAI 연결이 ChatGPT 플랜 방식이다(Anthropic은 늘 API key).
    fn uses_chatgpt_plan(connection: &Connection, provider: LlmProvider) -> Result<bool, String> {
        Ok(provider == LlmProvider::Openai && Self::llm_auth_method(connection)? == LlmAuthMethod::ChatgptPlan)
    }

    /// 분석에 쓰는 provider. 고른 적이 없는 예전 데이터는 OpenAI 키가 있으면 OpenAI다.
    /// 고른 provider를 쓸 수 없으면(키가 외부에서 지워짐, 플랜 로그아웃 등) 없음으로 본다. 고른 값을 읽을 수 없어도 없음이다:
    /// 사용자가 고르지 않은 provider로 데이터를 보내지 않는다.
    fn active_llm_provider(connection: &Connection) -> Result<Option<LlmProvider>, String> {
        let chosen = match Self::saved_setting(connection, ACTIVE_PROVIDER_KEY)? {
            Some(value) => value.as_deref().filter(|value| *value != NO_PROVIDER).and_then(LlmProvider::from_setting),
            None => Some(LlmProvider::Openai),
        };
        match chosen {
            Some(provider) if Self::llm_provider_ready(connection, provider)? => Ok(Some(provider)),
            _ => Ok(None),
        }
    }

    /// 확인 전에는 AIDA의 검증 모델, 확인 뒤에는 확인한 목록 중 내놓는 모델(provider의 허용 목록)만.
    /// 허용 목록 전에 저장된 옛 목록도 다시 확인하지 않고 바로 걸러진다. 키가 내놓는 모델을 하나도 쓸 수 없으면 비어 있다.
    fn llm_models(connection: &Connection, provider: LlmProvider) -> Result<Vec<LlmModelOption>, String> {
        let offered = provider.offered_models();
        Ok(match Self::setting(connection, keys(provider).models)? {
            None => provider
                .verified_models()
                .iter()
                .map(|id| LlmModelOption { id: id.to_string(), verified: true })
                .collect(),
            // 읽을 수 없는 저장 목록은 확인하지 않은 기본값 대신 아무것도 제공하지 않는다.
            Some(text) => serde_json::from_str::<Vec<LlmModelOption>>(&text)
                .unwrap_or_default()
                .into_iter()
                .filter(|option| offered.contains(&option.id.as_str()))
                .collect(),
        })
    }

    /// 키 확인이 돌려준 텍스트 모델을 설정 목록용으로 유지한다(검증하고 제한).
    /// 단, 그 provider의 키가 확인을 시작할 때의 키와 여전히 같을 때만(`generation`).
    pub fn record_llm_models(&self, provider: LlmProvider, verification: LlmVerification, generation: &str) -> Result<WorkspaceState, String> {
        let checked_at = {
            let connection = self.lock()?;
            connection
                .query_row("SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')", [], |row| row.get::<_, String>(0))
                .map_err(|_| format!("Unable to record the {} model list.", provider.family()))?
        };
        self.record_llm_models_at(provider, verification, generation, &checked_at)
    }

    fn record_llm_models_at(&self, provider: LlmProvider, verification: LlmVerification, generation: &str, checked_at: &str) -> Result<WorkspaceState, String> {
        let family = provider.family();
        if !verification.verified {
            return Err(format!("The {} API key could not be verified.", provider.vendor()));
        }
        let mut models: Vec<LlmModelOption> = Vec::new();
        for option in verification.models.into_iter().take(MAX_LISTED_MODELS) {
            if !is_model_id(&option.id) {
                return Err(format!("The {family} model list contained an invalid model ID."));
            }
            // 내놓지 않는 모델(옛 세대 등)은 저장하지 않는다.
            if provider.offered_models().contains(&option.id.as_str()) && !models.iter().any(|known| known.id == option.id) {
                // 어느 모델을 검증된 것으로 볼지는 sidecar 답이 아니라 AIDA가 정한다.
                let verified = provider.verified_models().contains(&option.id.as_str());
                models.push(LlmModelOption { id: option.id, verified });
            }
        }
        let list = serde_json::to_string(&models).map_err(|_| format!("Unable to record the {family} model list."))?;
        let keys = keys(provider);
        {
            // 비교와 쓰기를 같은 lock 아래에서 해서 키 저장이나 삭제가 그 사이에 끼어들 수 없게 한다.
            let connection = self.lock()?;
            if Self::setting(&connection, keys.generation)?.as_deref() != Some(generation) {
                return Err(format!("The {} API key changed while it was being checked. Check the connection again.", provider.vendor()));
            }
            Self::set_setting(&connection, keys.models, &list)?;
            Self::set_setting(&connection, keys.checked_at, checked_at)?;
        }
        self.snapshot()
    }

    /// 가져온 목록은 그것을 가져올 때 쓴 키의 것이다.
    fn clear_llm_models(connection: &Connection, provider: LlmProvider) -> Result<(), String> {
        let keys = keys(provider);
        connection
            .execute("DELETE FROM app_settings WHERE key = ?1 OR key = ?2", params![keys.models, keys.checked_at])
            .map(|_| ())
            .map_err(|_| format!("Unable to clear the {} model list.", provider.family()))
    }

    /// provider의 키를 저장(또는 교체)한다. 참조를 credential보다 먼저 저장해서 충돌이
    /// 추적되지 않는 비밀을 남기지 않게 한다. 붙여 넣은 텍스트는 그 뒤에 지운다.
    /// 분석에 쓰는 provider가 없었으면 이 provider를 쓴다(첫 키가 바로 쓰이게).
    #[cfg(target_os = "windows")]
    pub fn save_llm_api_key(&self, provider: LlmProvider, mut input: String) -> Result<WorkspaceState, String> {
        let normalized = normalize_llm_api_key(provider, &input);
        unsafe { input.as_mut_vec().fill(0) };
        let mut api_key = normalized?;
        let hint: String = api_key.chars().rev().take(4).collect::<Vec<_>>().into_iter().rev().collect();
        let keys = keys(provider);
        let reference = {
            let connection = self.lock()?;
            match Self::setting(&connection, keys.reference)? {
                Some(reference) => reference,
                None => {
                    let reference = Uuid::new_v4().to_string();
                    Self::set_setting(&connection, keys.reference, &reference)?;
                    reference
                }
            }
        };
        let stored = crate::credentials::store_llm_api_key(&reference, &api_key, provider.vendor());
        unsafe { api_key.as_mut_vec().fill(0) };
        stored?;
        {
            let connection = self.lock()?;
            Self::set_setting(&connection, keys.hint, &hint)?;
            Self::set_setting(&connection, keys.generation, &Uuid::new_v4().to_string())?;
            Self::clear_llm_models(&connection, provider)?;
            if Self::active_llm_provider(&connection)?.is_none() {
                Self::set_setting(&connection, ACTIVE_PROVIDER_KEY, provider.as_setting())?;
            }
        }
        self.snapshot()
    }

    /// provider의 키를 지운다. 그 키로 분석하던 provider였으면 쓰는 provider가 없어진다(다른 provider로 넘어가지 않는다).
    /// ChatGPT 플랜으로 쓰는 OpenAI는 이 키와 상관없으므로 그대로 둔다.
    #[cfg(target_os = "windows")]
    pub fn delete_llm_api_key(&self, provider: LlmProvider) -> Result<WorkspaceState, String> {
        let keys = keys(provider);
        let reference = {
            let connection = self.lock()?;
            Self::setting(&connection, keys.reference)?
        };
        if let Some(reference) = reference {
            crate::credentials::delete_llm_api_key(&reference, provider.vendor())?;
        }
        {
            let connection = self.lock()?;
            let was_active = Self::active_llm_provider(&connection)? == Some(provider) && !Self::uses_chatgpt_plan(&connection, provider)?;
            connection
                .execute(
                    "DELETE FROM app_settings WHERE key = ?1 OR key = ?2 OR key = ?3",
                    params![keys.reference, keys.hint, keys.generation],
                )
                .map_err(|_| format!("Unable to clear the {} connection settings.", provider.vendor()))?;
            Self::clear_llm_models(&connection, provider)?;
            if was_active {
                Self::set_setting(&connection, ACTIVE_PROVIDER_KEY, NO_PROVIDER)?;
            }
        }
        self.snapshot()
    }

    /// 제공 목록에 있는 모델(검증됐거나 이 키에 나열된 것)만 고를 수 있다.
    pub fn select_llm_model(&self, provider: LlmProvider, model: String) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            if !Self::llm_models(&connection, provider)?.iter().any(|option| option.id == model) {
                return Err(format!("Choose a {} model from the list. Check the connection to refresh the list.", provider.family()));
            }
            Self::set_setting(&connection, keys(provider).model, &model)?;
        }
        self.snapshot()
    }

    /// 분석에 쓸 provider를 바꾼다(설정의 "이 API로 변경하기"). 쓸 수 있는 provider만(키 등록, 플랜이면 로그인).
    pub fn select_llm_provider(&self, provider: LlmProvider) -> Result<WorkspaceState, String> {
        {
            let connection = self.lock()?;
            if !Self::llm_provider_ready(&connection, provider)? {
                if Self::uses_chatgpt_plan(&connection, provider)? {
                    return Err("Sign in with ChatGPT in Settings first.".to_string());
                }
                return Err(format!("Register an {} API key in Settings first.", provider.vendor()));
            }
            Self::set_setting(&connection, ACTIVE_PROVIDER_KEY, provider.as_setting())?;
        }
        self.snapshot()
    }

    /// 명령이 provider를 말하지 않으면(예전 화면) 지금 쓰는 provider, 없으면 OpenAI.
    pub fn llm_provider_or_focus(&self, provider: Option<LlmProvider>) -> Result<LlmProvider, String> {
        match provider {
            Some(provider) => Ok(provider),
            None => {
                let connection = self.lock()?;
                Ok(Self::active_llm_provider(&connection)?.unwrap_or(LlmProvider::Openai))
            }
        }
    }

    /// OpenAI의 인증 방식을 사용자가 고른다. 고른 방식에 연결이 없으면(키 없음, 로그인 안 함) OpenAI를 쓰지 않는다.
    pub fn select_llm_auth_method(&self, method: LlmAuthMethod) -> Result<WorkspaceState, String> {
        if !method.is_available() {
            return Err("This connection method is not available.".to_string());
        }
        {
            let connection = self.lock()?;
            Self::set_setting(&connection, AUTH_METHOD_KEY, method.as_setting())?;
        }
        self.snapshot()
    }

    /// `llm-verify`의 sidecar 입력(호출부가 stdin으로 보내고 0으로 지운다)과
    /// 그것을 만든 키 generation. `record_llm_models`에 다시 넘긴다.
    #[cfg(target_os = "windows")]
    pub fn llm_verification_request(&self, provider: LlmProvider) -> Result<(Value, String), String> {
        let keys = keys(provider);
        let vendor = provider.vendor();
        let connection = self.lock()?;
        let reference = Self::setting(&connection, keys.reference)?
            .filter(|_| Self::setting(&connection, keys.hint).ok().flatten().is_some())
            .ok_or_else(|| format!("Register an {vendor} API key in Settings first."))?;
        let generation = Self::setting(&connection, keys.generation)?
            .ok_or_else(|| format!("Register the {vendor} API key again in Settings."))?;
        drop(connection);
        let api_key = crate::credentials::read_llm_api_key(&reference, provider.vendor())?;
        let request = json!({
            "provider": provider.as_setting(),
            "authMethod": LlmAuthMethod::ApiKey.as_setting(),
            "apiKey": api_key.expose(),
            "verifiedModels": provider.verified_models(),
            "offeredModels": provider.offered_models(),
        });
        Ok((request, generation))
    }

    /// 질문을 계산할 모델이 있는지. 분석 실행 진입점(`commands::run_analysis`)이 요청을 만들기 전에 확인한다.
    /// 쓰는 provider가 없으면 실행하지 않는다(모델 없이 답하는 planner는 없다).
    /// 모델을 고르지 않은 키 같은 나머지 문제는 `llm_analysis_config`가 알린다.
    /// 문장 앞부분은 화면이 "설정 열기"로 안내하는 분류(`llmConnectionErrors.ts` notConfigured)다.
    pub fn require_analysis_model(&self) -> Result<(), String> {
        let connection = self.lock()?;
        match Self::active_llm_provider(&connection)? {
            Some(_) => Ok(()),
            None => Err(crate::sidecar::NO_ANALYSIS_MODEL.to_string()),
        }
    }

    /// 분석 요청의 `llm` 객체(지금 쓰는 provider). 쓰는 provider가 없으면 `None`이다(질문은 `require_analysis_model`이
    /// 먼저 막는다. 모델 없이 요청을 만드는 시뮬레이션 테스트가 이 경로를 쓴다). 쓸 수 있는 모델이 없는 등록된 키는
    /// 조용히 대체하지 않고 오류로 처리한다. ChatGPT 플랜이면 token 없이 만들고 보내기 직전에 붙인다.
    #[cfg(target_os = "windows")]
    pub(super) fn llm_analysis_config(connection: &Connection) -> Result<Option<Value>, String> {
        let Some(provider) = Self::active_llm_provider(connection)? else {
            return Ok(None);
        };
        if Self::uses_chatgpt_plan(connection, provider)? {
            return Self::chatgpt_analysis_config(connection).map(Some);
        }
        let state = Self::llm_provider_connection(connection, provider)?;
        let model = state.model.ok_or_else(|| {
            format!("Select a {} model in Settings before analyzing.", provider.family())
        })?;
        let reference = Self::setting(connection, keys(provider).reference)?
            .ok_or_else(|| format!("Register an {} API key in Settings first.", provider.vendor()))?;
        let api_key = crate::credentials::read_llm_api_key(&reference, provider.vendor())?;
        Ok(Some(json!({
            "provider": provider.as_setting(),
            "authMethod": LlmAuthMethod::ApiKey.as_setting(),
            "model": model,
            "apiKey": api_key.expose(),
        })))
    }

    /// 저장된 결과를 만들지 못한 실행(실패)의 LLM 사용량을 기록한다.
    pub fn record_llm_usage(&self, analysis_run_id: Option<&str>, planning: &serde_json::Value, outcome: &str) -> Result<(), String> {
        let connection = self.lock()?;
        let workspace_id = Self::setting(&connection, "selected_workspace_id")?;
        Self::insert_llm_usage(&connection, workspace_id.as_deref(), analysis_run_id, planning, outcome, None)
    }

    /// 실패한 실행을 기록한다: 사용량, 사용자가 본 오류, 단계별 초를 장부 행 하나에
    /// (`FAILED`). sidecar가 답하기 전에 멈춘 실행은 사용량이 없으며, 지금 쓰는 provider와 모델 이름을 남긴다.
    /// 사용량은 질문한 채팅(`tab_id`)의 프로젝트에 남긴다(분석 중에 다른 프로젝트로 옮겨 가도). 채팅이 지워졌으면 선택한 프로젝트에.
    /// 메시지를 읽어 여러 질문으로 나눈 호출의 사용량(계산한 실행이 없으므로 실행 id 없이 PLANNED로 남긴다).
    pub fn record_split_usage(&self, tab_id: &str, planning: &serde_json::Value) -> Result<(), String> {
        let connection = self.lock()?;
        let workspace_id: Option<String> = connection
            .query_row("SELECT workspace_id FROM analysis_tabs WHERE id = ?1", [tab_id], |row| row.get(0))
            .optional()
            .map_err(|_| "Unable to locate the Analysis Session.".to_string())?;
        Self::insert_llm_usage(&connection, workspace_id.as_deref(), None, planning, "PLANNED", None)
    }

    pub fn record_failed_run(&self, tab_id: &str, planning: &serde_json::Value, error: &str) -> Result<(), String> {
        let connection = self.lock()?;
        let workspace_id = match connection
            .query_row("SELECT workspace_id FROM analysis_tabs WHERE id = ?1", [tab_id], |row| row.get::<_, String>(0))
            .optional()
            .map_err(|_| "Unable to locate the Analysis Session.".to_string())?
        {
            Some(workspace_id) => Some(workspace_id),
            None => Self::setting(&connection, "selected_workspace_id")?,
        };
        let mut planning = planning.clone();
        if planning.get("model").and_then(serde_json::Value::as_str).filter(|model| is_model_id(model)).is_none() {
            let provider = Self::active_llm_provider(&connection)?.unwrap_or(LlmProvider::Openai);
            let model = if Self::uses_chatgpt_plan(&connection, provider)? {
                Self::chatgpt_model(&connection)?
            } else {
                Self::setting(&connection, keys(provider).model)?
            };
            if let (Some(model), Some(object)) = (model, planning.as_object_mut()) {
                object.insert("model".to_string(), serde_json::Value::String(model));
                object.entry("provider").or_insert_with(|| serde_json::Value::String(provider.as_setting().to_string()));
            }
        }
        let error: String = error.chars().take(MAX_FAILURE_MESSAGE_CHARS).collect();
        Self::insert_llm_usage(&connection, workspace_id.as_deref(), None, &planning, "FAILED", Some(&error))
    }

    /// LLM 사용량 장부의 한 행: provider, 모델, 결과, 호출 수, HTTP 시도 수, 토큰
    /// (캐시된 입력과 추론 출력은 입력/출력 합계의 일부. 보고되지 않으면 0),
    /// 계획 기록에 있으면 단계별 실행 초, 실패한 실행의 오류.
    /// 요청 텍스트, 결과, credential은 저장하지 않는다.
    pub(super) fn insert_llm_usage(
        connection: &Connection,
        workspace_id: Option<&str>,
        analysis_run_id: Option<&str>,
        planning: &serde_json::Value,
        outcome: &str,
        error: Option<&str>,
    ) -> Result<(), String> {
        if !matches!(outcome, "PLANNED" | "NO_MATCHING_DATA" | "FAILED" | "METADATA_DRAFT") {
            return Err("The GPT usage outcome is invalid.".to_string());
        }
        let text = |key: &str| planning.get(key).and_then(serde_json::Value::as_str).filter(|value| is_model_id(value) || key == "provider");
        let count = |key: &str| planning.get("usage").and_then(|usage| usage.get(key)).and_then(serde_json::Value::as_i64).filter(|value| *value >= 0).unwrap_or(0);
        let stage_seconds = planning
            .get("stageSeconds")
            .filter(|seconds| seconds.as_object().is_some_and(|stages| stages.values().all(serde_json::Value::is_number)))
            .map(serde_json::Value::to_string);
        connection
            .execute(
                "INSERT INTO llm_usage_events (id, workspace_id, analysis_run_id, provider, model, outcome, calls, attempts, input_tokens, output_tokens, cached_input_tokens, reasoning_tokens, error_message, stage_seconds_json)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14)",
                params![
                    uuid::Uuid::new_v4().to_string(),
                    workspace_id,
                    analysis_run_id,
                    text("provider").unwrap_or("OPENAI"),
                    text("model").unwrap_or("unknown"),
                    outcome,
                    count("calls"),
                    count("attempts"),
                    count("inputTokens"),
                    count("outputTokens"),
                    count("cachedInputTokens"),
                    count("reasoningTokens"),
                    error,
                    stage_seconds,
                ],
            )
            .map(|_| ())
            .map_err(|_| "Unable to record GPT usage.".to_string())
    }

    fn llm_auth_method(connection: &Connection) -> Result<LlmAuthMethod, String> {
        Ok(match Self::setting(connection, AUTH_METHOD_KEY)?.as_deref() {
            Some("CHATGPT_PLAN") => LlmAuthMethod::ChatgptPlan,
            _ => LlmAuthMethod::ApiKey,
        })
    }
}

#[cfg(all(test, target_os = "windows"))]
mod tests {
    use super::*;
    use crate::contracts::{OFFERED_ANTHROPIC_MODELS, OFFERED_OPENAI_MODELS, VERIFIED_ANTHROPIC_MODELS, VERIFIED_OPENAI_MODELS};

    /// `tests/fixtures/contracts/llm-connection.json`을 sidecar와 프론트엔드 테스트와 공유한다.
    fn fixture() -> Value {
        serde_json::from_str(include_str!("../../../tests/fixtures/contracts/llm-connection.json")).unwrap()
    }

    /// 격리된 데이터 폴더. 테스트가 실패해도 Credential Manager 항목을 지운다.
    struct TestDatabase {
        root: std::path::PathBuf,
        database: AppDatabase,
    }

    impl TestDatabase {
        fn open() -> Self {
            let root = std::env::temp_dir().join(format!("aida-llm-settings-{}", Uuid::new_v4()));
            std::fs::create_dir_all(&root).unwrap();
            let database = AppDatabase::open_at(root.join("workspace.sqlite3")).unwrap();
            Self { root, database }
        }

        fn reopen(&self) -> AppDatabase {
            AppDatabase::open_at(self.root.join("workspace.sqlite3")).unwrap()
        }

        fn reference(&self) -> Option<String> {
            let connection = self.database.lock().unwrap();
            AppDatabase::setting(&connection, OPENAI_KEYS.reference).unwrap()
        }

        fn generation(&self) -> String {
            self.database.llm_verification_request(LlmProvider::Openai).unwrap().1
        }

        fn claude_reference(&self) -> Option<String> {
            let connection = self.database.lock().unwrap();
            AppDatabase::setting(&connection, ANTHROPIC_KEYS.reference).unwrap()
        }
    }

    impl Drop for TestDatabase {
        fn drop(&mut self) {
            for reference in [self.reference(), self.claude_reference()].into_iter().flatten() {
                let _ = crate::credentials::delete_llm_api_key(&reference, "test");
            }
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    fn connection_json(database: &AppDatabase) -> Value {
        serde_json::to_value(database.snapshot().unwrap().preferences.llm_connection).unwrap()
    }

    #[test]
    fn a_new_data_folder_starts_without_a_gpt_connection() {
        let test = TestDatabase::open();
        assert_eq!(connection_json(&test.database), fixture()["unconfiguredState"]);
        assert_eq!(serde_json::json!(VERIFIED_OPENAI_MODELS), fixture()["verifiedModels"]);
        assert_eq!(serde_json::json!(OFFERED_OPENAI_MODELS), fixture()["offeredModels"]);
        assert!(VERIFIED_OPENAI_MODELS.iter().all(|model| OFFERED_OPENAI_MODELS.contains(model)), "every default model is offered");
        let connection = test.database.lock().unwrap();
        assert!(AppDatabase::llm_analysis_config(&connection).unwrap().is_none(), "nothing is prepared for a model");
        drop(connection);
        let refused = test.database.require_analysis_model().unwrap_err();
        assert!(refused.starts_with("The model connection is not configured."), "a question is refused, not planned by keywords: {refused}");
    }

    #[test]
    fn a_pasted_key_is_stored_in_credential_manager_and_survives_a_restart() {
        let test = TestDatabase::open();
        let pasted = fixture()["pastedKeys"][1]["input"].as_str().unwrap().to_string();
        test.database.save_llm_api_key(LlmProvider::Openai, pasted).unwrap();
        let checked = fixture()["connectionState"]["modelsCheckedAt"].as_str().unwrap().to_string();
        let verification: LlmVerification = serde_json::from_value(fixture()["verifyResponse"].clone()).unwrap();
        test.database.record_llm_models_at(LlmProvider::Openai, verification, &test.generation(), &checked).unwrap();
        test.database.select_llm_model(LlmProvider::Openai, "gpt-6.1-sol".to_string()).unwrap();
        assert_eq!(connection_json(&test.database), fixture()["connectionState"]);

        let key = fixture()["analysisRequestLlm"]["apiKey"].as_str().unwrap().to_string();
        let sqlite = std::fs::read(test.root.join("workspace.sqlite3")).unwrap();
        assert!(!sqlite.windows(key.len()).any(|window| window == key.as_bytes()), "no plaintext key in app state");

        let restarted = test.reopen();
        assert_eq!(connection_json(&restarted), fixture()["connectionState"]);
        let connection = restarted.lock().unwrap();
        let request = AppDatabase::llm_analysis_config(&connection).unwrap().unwrap();
        assert_eq!(request, fixture()["analysisRequestLlm"]);
    }

    #[test]
    fn a_provider_choice_that_cannot_be_read_uses_no_provider() {
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        test.database.select_llm_model(LlmProvider::Openai, "gpt-6-astra".to_string()).unwrap();
        // (저장된 값, OpenAI를 쓰는가). None은 고르기 전에 만든 예전 저장 파일이다.
        for (saved, used) in [(None, true), (Some("'OPENAI'"), true), (Some("'NONE'"), false), (Some("CAST(X'4E4F4EFF' AS TEXT)"), false), (Some("'NOME'"), false)] {
            {
                let connection = test.database.lock().unwrap();
                connection.execute("DELETE FROM app_settings WHERE key = ?1", [ACTIVE_PROVIDER_KEY]).unwrap();
                if let Some(value) = saved {
                    connection.execute(&format!("INSERT INTO app_settings (key, value) VALUES (?1, {value})"), [ACTIVE_PROVIDER_KEY]).unwrap();
                }
            }
            let reopened = test.reopen();
            reopened.snapshot().unwrap();
            let connection = reopened.lock().unwrap();
            assert_eq!(AppDatabase::active_llm_provider(&connection).unwrap(), used.then_some(LlmProvider::Openai), "{saved:?}");
            assert_eq!(AppDatabase::llm_analysis_config(&connection).unwrap().is_some(), used, "{saved:?}: nothing is prepared for a model");
            drop(connection);
            assert_eq!(reopened.require_analysis_model().is_ok(), used, "{saved:?}: a question runs only with the provider in use");
        }
    }

    #[test]
    fn a_saved_interpretation_setting_is_neither_shown_nor_sent() {
        // 해석 모드는 제거됐다. 예전에 저장된 설정 행은 읽지 않는다.
        let test = TestDatabase::open();
        {
            let connection = test.database.lock().unwrap();
            AppDatabase::set_setting(&connection, "llm.interpretation", "true").unwrap();
            AppDatabase::set_setting(&connection, "llm.deep_interpretation", "true").unwrap();
        }
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        test.database.select_llm_model(LlmProvider::Openai, "gpt-6-astra".to_string()).unwrap();
        let state = serde_json::to_value(test.database.snapshot().unwrap().preferences.llm_connection).unwrap();
        assert!(state.get("interpretation").is_none(), "the connection state no longer has the setting");
        let connection = test.database.lock().unwrap();
        let request = AppDatabase::llm_analysis_config(&connection).unwrap().unwrap();
        assert!(request.get("interpretation").is_none() && request.get("deepInterpretation").is_none(), "nothing about it is sent");
    }

    #[test]
    fn replacing_and_deleting_the_key_reuse_and_then_drop_its_reference() {
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-first-key-000000000000wxyz".to_string()).unwrap();
        let reference = test.reference().unwrap();
        let state = test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-second-key-00000000000ab12".to_string()).unwrap();
        assert_eq!(state.preferences.llm_connection.api_key_hint.as_deref(), Some("ab12"));
        assert_eq!(test.reference().as_deref(), Some(reference.as_str()));
        assert_eq!(crate::credentials::read_llm_api_key(&reference, "OpenAI").unwrap().expose(), "sk-fixture-second-key-00000000000ab12");

        let state = test.database.delete_llm_api_key(LlmProvider::Openai).unwrap();
        assert!(!state.preferences.llm_connection.api_key_registered);
        assert!(state.preferences.llm_connection.api_key_hint.is_none());
        assert!(test.reference().is_none());
        assert!(crate::credentials::read_llm_api_key(&reference, "OpenAI").is_err(), "the credential is removed");
        test.database.delete_llm_api_key(LlmProvider::Openai).unwrap();
    }

    #[test]
    fn unusable_input_and_settings_are_rejected() {
        let test = TestDatabase::open();
        for rejected in fixture()["rejectedKeys"].as_array().unwrap() {
            assert!(test.database.save_llm_api_key(LlmProvider::Openai, rejected.as_str().unwrap().to_string()).is_err(), "{rejected}");
        }
        assert!(test.reference().is_none(), "a rejected key creates no credential reference");
        assert!(test.database.select_llm_model(LlmProvider::Openai, "gpt-unknown".to_string()).is_err());
        assert!(test.database.select_llm_model(LlmProvider::Openai, "gpt-6.2-sol".to_string()).is_err(), "not listed before a check");
        test.database.select_llm_auth_method(LlmAuthMethod::ApiKey).unwrap();
    }

    #[test]
    fn a_registered_key_without_a_model_does_not_fall_back_to_the_keyword_planner() {
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        let connection = test.database.lock().unwrap();
        let error = AppDatabase::llm_analysis_config(&connection).unwrap_err();
        assert!(error.contains("Select a GPT model"), "{error}");
    }

    #[test]
    fn a_checked_list_offers_unverified_models_until_the_key_changes() {
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        let reported = LlmVerification {
            verified: true,
            models: vec![
                LlmModelOption { id: "gpt-6.2-sol".to_string(), verified: true },
                LlmModelOption { id: "gpt-4o".to_string(), verified: false },
                LlmModelOption { id: "gpt-6.1-sol".to_string(), verified: false },
                LlmModelOption { id: "gpt-6.1-sol".to_string(), verified: false },
            ],
        };
        let state = test.database.record_llm_models_at(LlmProvider::Openai, reported, &test.generation(), "2026-10-22T06:00:00Z").unwrap();
        assert_eq!(
            state.preferences.llm_connection.models,
            vec![
                LlmModelOption { id: "gpt-6.2-sol".to_string(), verified: false },
                LlmModelOption { id: "gpt-6.1-sol".to_string(), verified: true },
            ],
            "AIDA decides what is verified and offered; duplicates are dropped"
        );
        test.database.select_llm_model(LlmProvider::Openai, "gpt-6.2-sol".to_string()).unwrap();
        assert!(test.database.select_llm_model(LlmProvider::Openai, "gpt-4o".to_string()).is_err(), "a model AIDA does not offer cannot be chosen");
        let invalid = LlmVerification { verified: true, models: vec![LlmModelOption { id: "bad id; drop".to_string(), verified: false }] };
        assert!(test.database.record_llm_models(LlmProvider::Openai, invalid, &test.generation()).is_err());

        let state = test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-second-key-00000000000ab12".to_string()).unwrap();
        let connection = state.preferences.llm_connection;
        assert!(connection.models_checked_at.is_none(), "a new key needs a new check");
        assert!(connection.models.iter().all(|option| option.verified));
        assert_eq!(connection.model.as_deref(), Some("gpt-6.2-sol"), "the choice is kept; OpenAI rejects it if unusable");
    }

    /// 허용 목록 전에 저장된 목록(옛 세대 포함)은 읽을 때 걸러지고, 그때 골라 둔 옛 모델은 선택으로 남는다(분석은 그대로 그 모델).
    #[test]
    fn a_list_saved_before_the_allowlist_shows_only_offered_models() {
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        {
            let connection = test.database.lock().unwrap();
            let stored = r#"[{"id":"gpt-6.1-sol","verified":true},{"id":"gpt-3.5-turbo","verified":false},{"id":"gpt-4o","verified":false},{"id":"o3","verified":false},{"id":"gpt-6.1-terra","verified":false}]"#;
            AppDatabase::set_setting(&connection, OPENAI_KEYS.models, stored).unwrap();
            AppDatabase::set_setting(&connection, OPENAI_KEYS.model, "gpt-4o").unwrap();
        }
        let connection = test.database.snapshot().unwrap().preferences.llm_connection;
        assert_eq!(
            connection.models,
            vec![
                LlmModelOption { id: "gpt-6.1-sol".to_string(), verified: true },
                LlmModelOption { id: "gpt-6.1-terra".to_string(), verified: false },
            ]
        );
        assert_eq!(connection.model.as_deref(), Some("gpt-4o"), "an earlier choice is not changed silently");
    }

    #[test]
    fn verification_sends_the_key_and_verified_models() {
        let test = TestDatabase::open();
        assert!(test.database.llm_verification_request(LlmProvider::Openai).is_err());
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        assert_eq!(test.database.llm_verification_request(LlmProvider::Openai).unwrap().0, fixture()["verifyRequest"]);
    }

    fn one_model() -> LlmVerification {
        LlmVerification { verified: true, models: vec![LlmModelOption { id: "gpt-6.1-sol".to_string(), verified: true }] }
    }

    #[test]
    fn a_key_with_no_usable_text_model_offers_an_empty_list_even_after_a_restart() {
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        let empty = LlmVerification { verified: true, models: Vec::new() };
        let state = test.database.record_llm_models_at(LlmProvider::Openai, empty, &test.generation(), "2026-10-22T06:00:00Z").unwrap();
        assert!(state.preferences.llm_connection.models.is_empty(), "checked and empty is not the unchecked default");
        assert_eq!(state.preferences.llm_connection.models_checked_at.as_deref(), Some("2026-10-22T06:00:00Z"));
        assert!(test.database.select_llm_model(LlmProvider::Openai, "gpt-6.1-sol".to_string()).is_err());
        let restarted = test.reopen();
        assert!(restarted.snapshot().unwrap().preferences.llm_connection.models.is_empty());
        assert!(restarted.select_llm_model(LlmProvider::Openai, "gpt-6.1-sol".to_string()).is_err());
    }

    #[test]
    fn a_late_check_result_for_a_replaced_or_deleted_key_is_discarded() {
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-first-key-000000000000wxyz".to_string()).unwrap();
        // 키를 바꿀 때 첫 키에 대한 확인이 아직 진행 중이다.
        let (_, started_with) = test.database.llm_verification_request(LlmProvider::Openai).unwrap();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-second-key-00000000000ab12".to_string()).unwrap();
        let late = test.database.record_llm_models(LlmProvider::Openai, one_model(), &started_with).err().unwrap();
        assert!(late.contains("changed while it was being checked"), "{late}");
        let state = test.database.snapshot().unwrap().preferences.llm_connection;
        assert!(state.models_checked_at.is_none());
        test.database.record_llm_models(LlmProvider::Openai, one_model(), &test.generation()).unwrap();

        // 확인이 도는 동안 삭제해도 같다.
        let (_, started_with) = test.database.llm_verification_request(LlmProvider::Openai).unwrap();
        test.database.delete_llm_api_key(LlmProvider::Openai).unwrap();
        assert!(test.database.record_llm_models(LlmProvider::Openai, one_model(), &started_with).is_err());
        let state = test.database.snapshot().unwrap().preferences.llm_connection;
        assert!(state.models_checked_at.is_none() && !state.api_key_registered);
    }

    // 2026-12-01 사용자 요청: GPT와 Claude 두 provider의 API key. 예시는 공유 fixture의 `anthropic` 절.
    #[test]
    fn the_first_claude_key_is_used_and_switching_needs_a_registered_key() {
        let test = TestDatabase::open();
        let claude = fixture()["anthropic"].clone();
        let key = claude["analysisRequestLlm"]["apiKey"].as_str().unwrap().to_string();
        assert!(test.database.select_llm_provider(LlmProvider::Anthropic).is_err(), "no Claude key yet");
        let connection = test.database.save_llm_api_key(LlmProvider::Anthropic, key).unwrap().preferences.llm_connection;
        assert_eq!(connection.active_provider, Some(LlmProvider::Anthropic), "the first key is used");
        assert_eq!((connection.provider.as_str(), connection.api_key_hint.as_deref()), ("ANTHROPIC", Some("cd34")));
        let claude_state = connection.providers.iter().find(|state| state.provider == LlmProvider::Anthropic).unwrap();
        assert!(claude_state.models.is_empty(), "no default Claude model before a check (not evaluated yet)");
        assert!(!connection.providers[0].api_key_registered, "the GPT side stays empty");

        let (request, generation) = test.database.llm_verification_request(LlmProvider::Anthropic).unwrap();
        assert_eq!(request, claude["verifyRequest"]);
        let verification: LlmVerification = serde_json::from_value(claude["verifyResponse"].clone()).unwrap();
        test.database.record_llm_models(LlmProvider::Anthropic, verification, &generation).unwrap();
        assert!(test.database.select_llm_model(LlmProvider::Anthropic, "claude-haiku-5-5".to_string()).is_err(), "not usable by this key");
        test.database.select_llm_model(LlmProvider::Anthropic, "claude-opus-5-5".to_string()).unwrap();
        {
            let connection = test.database.lock().unwrap();
            assert_eq!(AppDatabase::llm_analysis_config(&connection).unwrap().unwrap(), claude["analysisRequestLlm"]);
        }

        assert!(test.database.select_llm_provider(LlmProvider::Openai).is_err(), "no GPT key yet");
        let state = test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        assert_eq!(state.preferences.llm_connection.active_provider, Some(LlmProvider::Anthropic), "a second key does not switch by itself");
        let state = test.database.select_llm_provider(LlmProvider::Openai).unwrap();
        assert_eq!(state.preferences.llm_connection.active_provider, Some(LlmProvider::Openai));

        let restarted = test.reopen().snapshot().unwrap().preferences.llm_connection;
        assert_eq!(restarted.active_provider, Some(LlmProvider::Openai), "the choice survives a restart");
        let claude_state = restarted.providers.iter().find(|state| state.provider == LlmProvider::Anthropic).unwrap();
        assert_eq!(claude_state.model.as_deref(), Some("claude-opus-5-5"), "each provider keeps its own model");
        assert_eq!(claude_state.models.len(), 3);
    }

    /// 질문의 첫 확인을 지난 뒤 모델 연결이 사라져도(묶음이 도는 중 키 삭제) 다음 질문 요청은 sidecar로 가지 않는다.
    #[test]
    fn a_question_request_made_after_the_model_went_away_is_refused_before_sending() {
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        test.database.select_llm_model(LlmProvider::Openai, "gpt-6-astra".to_string()).unwrap();
        let csv = test.root.join("orders.csv");
        std::fs::write(&csv, "order_date,amount\n2026-10-01,12\n2026-11-01,8\n").unwrap();
        test.database.create_workspace("Orders".to_string(), crate::WorkspaceAccessModel::Files).unwrap();
        test.database.create_tab(None).unwrap();
        let tab = test.database.add_local_data_source(csv.to_string_lossy().to_string()).unwrap().selected_tab_id.unwrap();
        let group = crate::AnalysisRequestGroup {
            id: "group-1".to_string(), text: "October revenue and November revenue".to_string(), index: 1, total: 2,
            depends_on: Vec::new(), skipped: Vec::new(),
        };
        let member = || crate::analysis_group::member_request(&test.database, &tab, "November revenue", &group, None).unwrap();

        test.database.require_analysis_model().unwrap();
        assert_eq!(crate::sidecar::require_question_model(&member()), Ok(()), "a member request carries the model while it is connected");

        test.database.delete_llm_api_key(LlmProvider::Openai).unwrap();
        let request = member();
        assert!(request.get("llm").is_none(), "the request builder still makes a request without a model (simulations use it)");
        assert_eq!(crate::sidecar::require_question_model(&request), Err(crate::sidecar::NO_ANALYSIS_MODEL.to_string()), "it is not sent");
        let single = test.database.analysis_request_with_clarification(tab.clone(), "October revenue".to_string(), None).unwrap();
        assert!(crate::sidecar::require_question_model(&single).is_err(), "nor is a single question made after the model went away");
    }

    #[test]
    fn deleting_the_key_in_use_leaves_no_provider_instead_of_switching() {
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        test.database.save_llm_api_key(LlmProvider::Anthropic, "sk-ant-fixture-not-a-real-key-0000cd34".to_string()).unwrap();
        test.database.select_llm_provider(LlmProvider::Anthropic).unwrap();
        let connection = test.database.delete_llm_api_key(LlmProvider::Anthropic).unwrap().preferences.llm_connection;
        assert_eq!(connection.active_provider, None, "no silent switch to GPT");
        assert!(test.claude_reference().is_none());
        assert!(connection.providers[0].api_key_registered, "the GPT key stays");
        {
            let connection = test.database.lock().unwrap();
            assert!(AppDatabase::llm_analysis_config(&connection).unwrap().is_none(), "nothing is prepared for a model");
            drop(connection);
            assert!(test.database.require_analysis_model().is_err(), "a question waits for a provider choice");
        }
        let state = test.database.select_llm_provider(LlmProvider::Openai).unwrap();
        assert_eq!(state.preferences.llm_connection.active_provider, Some(LlmProvider::Openai));
        let restarted = test.reopen().snapshot().unwrap().preferences.llm_connection;
        assert_eq!(restarted.active_provider, Some(LlmProvider::Openai));
    }

    #[test]
    fn claude_models_follow_the_claude_allowlist_and_their_own_key_generation() {
        assert_eq!(serde_json::json!(OFFERED_ANTHROPIC_MODELS), fixture()["anthropic"]["offeredModels"]);
        assert_eq!(serde_json::json!(VERIFIED_ANTHROPIC_MODELS), fixture()["anthropic"]["verifiedModels"]);
        let test = TestDatabase::open();
        test.database.save_llm_api_key(LlmProvider::Anthropic, "sk-ant-fixture-not-a-real-key-0000cd34".to_string()).unwrap();
        let (_, started_with) = test.database.llm_verification_request(LlmProvider::Anthropic).unwrap();
        // GPT 키를 저장해도 Claude 확인은 버려지지 않는다(provider마다 generation).
        test.database.save_llm_api_key(LlmProvider::Openai, "sk-fixture-not-a-real-key-0000ab12".to_string()).unwrap();
        let reported = LlmVerification {
            verified: true,
            models: ["claude-sonnet-4-6", "gpt-6.1-sol", "claude-sonnet-5-5", "claude-opus-5-5"]
                .into_iter()
                .map(|id| LlmModelOption { id: id.to_string(), verified: true })
                .collect(),
        };
        let state = test.database.record_llm_models(LlmProvider::Anthropic, reported, &started_with).unwrap();
        let claude_state = state.preferences.llm_connection.providers.into_iter().find(|state| state.provider == LlmProvider::Anthropic).unwrap();
        assert_eq!(
            claude_state.models,
            vec![
                LlmModelOption { id: "claude-sonnet-5-5".to_string(), verified: false },
                LlmModelOption { id: "claude-opus-5-5".to_string(), verified: false },
            ],
            "only offered Claude models; nothing is verified yet"
        );
        assert!(test.database.select_llm_model(LlmProvider::Anthropic, "gpt-6.1-sol".to_string()).is_err());
        // Claude 키를 바꾸면 그 확인은 버려진다.
        let (_, old) = test.database.llm_verification_request(LlmProvider::Anthropic).unwrap();
        test.database.save_llm_api_key(LlmProvider::Anthropic, "sk-ant-fixture-second-key-0000000cd34".to_string()).unwrap();
        let late = test.database.record_llm_models(LlmProvider::Anthropic, one_model(), &old).err().unwrap();
        assert!(late.contains("Anthropic API key changed"), "{late}");
    }
}
