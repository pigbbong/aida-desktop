//! Sign in with ChatGPT의 desktop 쪽(2026-12-23): 로그인 창 열기, loopback callback 받기, token 보관과 갱신.
//!
//! - 로그인: `127.0.0.1`의 빈 port에 callback 서버를 열고(OpenAI가 port만 바뀌는 loopback 주소를 받는다) sidecar가 만든
//!   로그인 주소(PKCE)를 기본 브라우저로 연다. callback의 `state`가 맞아야 code를 받고, code는 sidecar가 token으로 바꾼다.
//! - 보관: refresh token은 Credential Manager에(`chatgpt_repository.rs`), access token은 이 프로세스 메모리에만 둔다.
//! - 갱신: 모델을 부르는 sidecar 요청을 보내기 직전에 access token을 붙인다(`attach_plan_token`). 남은 시간이 짧으면
//!   먼저 갱신하며, 갱신은 한 번에 하나만 한다(refresh token은 한 번 쓰면 바뀌므로 동시에 쓰면 로그인이 끊긴다).
//!   다시 로그인해야 하는 실패면 저장된 로그인을 지우고, 네트워크 실패면 그대로 둔다. API key로 자동으로 바꾸지 않는다.
//! - 브라우저로는 고정된 두 주소(OpenAI 로그인, ChatGPT 사용량)만 연다.

use std::future::Future;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::Deserialize;
use serde_json::{json, Value};
use tauri::{AppHandle, Manager};

use crate::workspace_store::{is_client_id, ChatgptLogin, REQUEST_SIGN_IN_FIELD};
use crate::{AppDatabase, ChatgptSignInStart, WorkspaceState};

const AUTHORIZE_PREFIX: &str = "https://auth.openai.com/api/accounts/authorize?";
/// "사용량 관리"가 여는 ChatGPT 사용량 화면.
pub(crate) const USAGE_URL: &str = "https://chatgpt.com/settings/usage";
const CALLBACK_PATH: &str = "/auth/callback";
const SIGN_IN_TIMEOUT: Duration = Duration::from_secs(10 * 60);
/// access token의 남은 시간이 이보다 짧으면 보내기 전에 갱신한다(분석 한 번이 도는 동안 끊기지 않게).
const REFRESH_MARGIN: Duration = Duration::from_secs(10 * 60);
const MAX_CALLBACK_REQUEST_BYTES: usize = 8 * 1024;
const CONNECTION_TIME: Duration = Duration::from_secs(5);
const PLAN: &str = "CHATGPT_PLAN";

/// sidecar(`llm_provider.LlmErrorKind.SIGN_IN_REQUIRED`)와 같은 문장: 화면이 한 번에 번역한다.
pub(crate) const SIGN_IN_REQUIRED: &str = "The ChatGPT sign-in is no longer valid. Sign in with ChatGPT again in Settings.";
/// sidecar의 OpenAI 연결 실패와 같은 문장.
const UNREACHABLE: &str = "OpenAI could not be reached or is temporarily unavailable. Check the network and try again.";
const SIGN_IN_FAILED: &str = "ChatGPT sign-in could not be completed. Sign in with ChatGPT again.";
const NOT_STARTED: &str = "Start the ChatGPT sign-in again.";
const CANCELED: &str = "ChatGPT sign-in was canceled.";
const TIMED_OUT: &str = "ChatGPT sign-in timed out. Start the sign-in again.";
/// 요청을 만든 뒤 다른 로그인으로 바뀌었거나 로그아웃했다: 그 요청은 보내지 않는다.
const SIGN_IN_CHANGED: &str = "The ChatGPT sign-in changed while this request was waiting. Try again.";
const DENIED: &str = "ChatGPT sign-in was not allowed. Sign in again and allow AIDA to use the ChatGPT plan.";

/// 메모리의 비밀 문자열. drop할 때 지운다.
struct Secret(String);

impl Drop for Secret {
    fn drop(&mut self) {
        unsafe { self.0.as_mut_vec().fill(0) };
    }
}

struct PendingSignIn {
    listener: TcpListener,
    redirect_uri: String,
    state: Secret,
    nonce: Secret,
    verifier: Secret,
    saved_client_id: Option<String>,
    cancel: Arc<AtomicBool>,
    /// 이 로그인 시도의 번호(`ChatgptSession::attempt`). 저장 직전에 아직 지금 시도인지 본다.
    attempt: u64,
    /// 로그인 시간 한도는 시작한 때부터 센다(기다리지 않아도 callback 서버가 끝없이 열려 있지 않게).
    started: Instant,
}

struct CachedAccess {
    token: Secret,
    expires_at: Instant,
    generation: String,
}

/// 로그인 진행과 access token(앱 상태로 관리).
#[derive(Default)]
pub(crate) struct ChatgptSession {
    /// 시작했지만 아직 기다리지 않는 로그인.
    pending: Mutex<Option<PendingSignIn>>,
    /// 기다리는 중인 로그인의 취소 표시.
    waiting: Mutex<Option<Arc<AtomicBool>>>,
    /// 지금 로그인 시도의 번호. 새 시도·취소·로그아웃이 올린다: 그 전 시도의 늦은 응답은 저장하지 않는다.
    attempt: AtomicU64,
    /// 갱신을 하나씩 하도록 async lock 아래에 둔다.
    access: tauri::async_runtime::Mutex<Option<CachedAccess>>,
}

impl ChatgptSession {
    /// 시간 한도가 지난, 기다리지 않은 로그인의 callback 서버를 닫는다.
    fn drop_expired_pending(&self) {
        if let Ok(mut pending) = self.pending.lock() {
            if pending.as_ref().is_some_and(|pending| pending.started.elapsed() >= SIGN_IN_TIMEOUT) {
                *pending = None;
            }
        }
    }

    fn start_attempt(&self) -> u64 {
        self.attempt.fetch_add(1, Ordering::SeqCst) + 1
    }

    /// 준비하는 사이 취소·로그아웃·새 시도가 없었을 때만(pending lock 아래에서 확인) 브라우저를 열고 기다릴 로그인으로 둔다.
    /// 취소는 번호를 올린 뒤 이 lock을 잡으므로, 확인을 지나 등록된 시도도 곧바로 취소된다.
    fn register_if_current(&self, pending: PendingSignIn, open: impl FnOnce() -> bool) -> Result<bool, String> {
        let mut slot = self.pending.lock().map_err(|_| CANCELED.to_string())?;
        if self.attempt.load(Ordering::SeqCst) != pending.attempt {
            return Err(CANCELED.to_string());
        }
        let opened = open();
        *slot = Some(pending);
        Ok(opened)
    }

    /// 진행 중인 로그인 시도를 모두 무효로 한다(callback을 이미 받아 token을 바꾸는 중이어도 저장하지 않게).
    fn cancel_sign_in(&self) {
        self.attempt.fetch_add(1, Ordering::SeqCst);
        if let Ok(mut pending) = self.pending.lock() {
            if let Some(pending) = pending.take() {
                pending.cancel.store(true, Ordering::SeqCst);
            }
        }
        if let Ok(waiting) = self.waiting.lock() {
            if let Some(cancel) = waiting.as_ref() {
                cancel.store(true, Ordering::SeqCst);
            }
        }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct StartAnswer {
    authorize_url: String,
    code_verifier: String,
    state: String,
    nonce: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct FinishAnswer {
    access_token: String,
    refresh_token: String,
    expires_in: u64,
    subject: String,
    email: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct RefreshAnswer {
    outcome: String,
    access_token: Option<String>,
    refresh_token: Option<String>,
    expires_in: Option<u64>,
    #[serde(default)]
    client_rejected: bool,
}

/// 갱신 한 번의 결과(sidecar `chatgpt-refresh`의 `outcome`).
pub(crate) enum RefreshOutcome {
    Refreshed { access: String, refresh: Option<String>, expires_in: u64 },
    SignInRequired { client_rejected: bool },
    Unavailable,
}

/// 로그인을 시작한다: callback 서버를 열고 로그인 주소를 브라우저로 연다(전에 시작한 로그인은 취소).
pub(crate) async fn begin_sign_in(app: &AppHandle) -> Result<ChatgptSignInStart, String> {
    let session = app.state::<ChatgptSession>();
    session.cancel_sign_in();
    session.drop_expired_pending();
    // 첫 비동기 작업 전에 이 시도의 번호를 정해 끝까지 쓴다(준비 중 취소·새 시도를 알아보게).
    let attempt = session.start_attempt();
    let prepare_failed = || "AIDA could not prepare the ChatGPT sign-in on this PC.".to_string();
    let listener = TcpListener::bind(("127.0.0.1", 0)).map_err(|_| prepare_failed())?;
    listener.set_nonblocking(true).map_err(|_| prepare_failed())?;
    let port = listener.local_addr().map_err(|_| prepare_failed())?.port();
    let redirect_uri = format!("http://127.0.0.1:{port}{CALLBACK_PATH}");
    let context = app.state::<AppDatabase>().chatgpt_sign_in_context()?;
    let request = json!({
        "redirectUri": redirect_uri,
        "hostId": context.host_id,
        "clientId": context.client_id,
        "loginHint": context.login_hint,
    });
    let answer: StartAnswer = serde_json::from_value(crate::sidecar::chatgpt(app.clone(), "chatgpt-sign-in-start", request).await?)
        .map_err(|_| prepare_failed())?;
    if !answer.authorize_url.starts_with(AUTHORIZE_PREFIX) {
        return Err(prepare_failed());
    }
    let pending = PendingSignIn {
        listener,
        redirect_uri,
        state: Secret(answer.state),
        nonce: Secret(answer.nonce),
        verifier: Secret(answer.code_verifier),
        saved_client_id: context.client_id,
        cancel: Arc::new(AtomicBool::new(false)),
        attempt,
        started: Instant::now(),
    };
    let browser_opened = session.register_if_current(pending, || open_in_browser(&answer.authorize_url))?;
    Ok(ChatgptSignInStart { authorize_url: answer.authorize_url, browser_opened })
}

/// 시작한 로그인의 callback을 기다려 token을 받고 저장한 뒤, 플랜이 내놓는 모델을 확인한다.
/// 모델 확인이 실패해도 로그인은 된 것이다(화면에서 다시 확인한다).
pub(crate) async fn finish_sign_in(app: &AppHandle) -> Result<WorkspaceState, String> {
    let session = app.state::<ChatgptSession>();
    let pending = session.pending.lock().map_err(|_| NOT_STARTED.to_string())?.take().ok_or_else(|| NOT_STARTED.to_string())?;
    if let Ok(mut waiting) = session.waiting.lock() {
        *waiting = Some(pending.cancel.clone());
    }
    let PendingSignIn { listener, redirect_uri, state, nonce, verifier, saved_client_id, cancel, attempt, started } = pending;
    let deadline = started + SIGN_IN_TIMEOUT;
    let callback = tauri::async_runtime::spawn_blocking(move || wait_for_callback(&listener, &state.0, &cancel, deadline))
        .await
        .map_err(|_| SIGN_IN_FAILED.to_string())?;
    if let Ok(mut waiting) = session.waiting.lock() {
        *waiting = None;
    }
    let callback = callback?;
    let client_id = resolve_client_id(callback.client_id.as_deref(), saved_client_id.as_deref())?;
    let request = json!({
        "clientId": client_id,
        "code": callback.code.0.as_str(),
        "codeVerifier": verifier.0.as_str(),
        "redirectUri": redirect_uri,
        "nonce": nonce.0.as_str(),
    });
    let mut answer: FinishAnswer = serde_json::from_value(crate::sidecar::chatgpt(app.clone(), "chatgpt-sign-in-finish", request).await?)
        .map_err(|_| SIGN_IN_FAILED.to_string())?;
    let database = app.state::<AppDatabase>();
    let expires_in = answer.expires_in.clamp(60, 86_400);
    let access_token = Secret(std::mem::take(&mut answer.access_token));
    let stored = store_if_current(&session, attempt, |access| {
        let generation = database.save_chatgpt_sign_in(&client_id, &answer.subject, answer.email.as_deref(), &answer.refresh_token)?;
        *access = Some(CachedAccess { token: access_token, expires_at: Instant::now() + Duration::from_secs(expires_in), generation });
        Ok(())
    })
    .await;
    if stored.is_err() {
        // 취소·로그아웃·새 시도 뒤에 늦게 온 로그인이다: 저장하지 않고 받은 refresh token은 OpenAI에 폐기를 요청한다.
        let request = json!({"clientId": client_id, "refreshToken": answer.refresh_token.as_str()});
        let _ = crate::sidecar::chatgpt(app.clone(), "chatgpt-sign-out", request).await;
    }
    unsafe { answer.refresh_token.as_mut_vec().fill(0) };
    stored?;
    let _ = verify_plan_models(app).await;
    database.snapshot()
}

pub(crate) fn cancel_sign_in(app: &AppHandle) {
    app.state::<ChatgptSession>().cancel_sign_in();
}

/// 플랜이 이 앱에 내놓는 모델을 확인해 설정 목록으로 둔다(모델 목록 호출 한 번).
pub(crate) async fn verify_plan_models(app: &AppHandle) -> Result<WorkspaceState, String> {
    let database = app.state::<AppDatabase>();
    let (request, generation) = database.chatgpt_verification_request()?;
    let verification = crate::sidecar::llm_verify(app.clone(), request).await?;
    database.record_chatgpt_models(verification, &generation)
}

/// 갱신과 겹치지 않게 access lock 아래에서, 이 시도가 아직 지금 시도일 때만 로그인을 저장한다.
async fn store_if_current(
    session: &ChatgptSession,
    attempt: u64,
    store: impl FnOnce(&mut Option<CachedAccess>) -> Result<(), String>,
) -> Result<(), String> {
    let mut access = session.access.lock().await;
    if session.attempt.load(Ordering::SeqCst) != attempt {
        return Err(CANCELED.to_string());
    }
    store(&mut access)
}

/// 로그아웃: 진행 중인 로그인 시도를 무효로 하고, OpenAI에 refresh token 폐기를 요청하고(실패해도) 이 PC의 로그인을 지운다.
pub(crate) async fn sign_out(app: &AppHandle) -> Result<WorkspaceState, String> {
    let session = app.state::<ChatgptSession>();
    let database = app.state::<AppDatabase>();
    session.cancel_sign_in();
    let mut access = session.access.lock().await;
    *access = None;
    if let Ok(login) = database.chatgpt_login() {
        if let Ok(refresh) = crate::credentials::read_chatgpt_refresh_token(&login.reference) {
            let request = json!({"clientId": login.client_id, "refreshToken": refresh.expose()});
            let _ = crate::sidecar::chatgpt(app.clone(), "chatgpt-sign-out", request).await;
        }
    }
    database.clear_chatgpt_sign_in(None, false)
}

/// ChatGPT 사용량 화면을 브라우저로 연다.
pub(crate) fn open_usage() -> Result<(), String> {
    if open_in_browser(USAGE_URL) {
        Ok(())
    } else {
        Err("AIDA could not open the browser.".to_string())
    }
}

/// 모델을 부르는 sidecar 요청이 ChatGPT 플랜 연결이면(`llm.authMethod` 또는 확인 요청의 `authMethod`) access token을 붙인다.
/// 요청을 만든 때의 로그인(`signInGeneration`, sidecar로는 보내지 않음)이 지금 로그인과 다르면 보내지 않는다.
pub(crate) async fn attach_plan_token(app: &AppHandle, request: &mut Value) -> Result<(), String> {
    attach_with(request, |expected| ensure_access(app, expected)).await
}

async fn attach_with<E, Fut>(request: &mut Value, ensure: E) -> Result<(), String>
where
    E: FnOnce(String) -> Fut,
    Fut: Future<Output = Result<String, String>>,
{
    let nested = request.get("llm").and_then(|llm| llm.get("authMethod")).and_then(Value::as_str) == Some(PLAN);
    let top = request.get("authMethod").and_then(Value::as_str) == Some(PLAN);
    if !nested && !top {
        return Ok(());
    }
    let target = if nested { &mut request["llm"] } else { request };
    let expected = target
        .as_object_mut()
        .and_then(|fields| fields.remove(REQUEST_SIGN_IN_FIELD))
        .and_then(|value| value.as_str().map(str::to_string))
        .ok_or_else(|| SIGN_IN_CHANGED.to_string())?;
    let token = ensure(expected).await?;
    target["accessToken"] = Value::String(token);
    Ok(())
}

/// sidecar가 플랜 로그인이 끊겼다고 답했으면 메모리의 access token을 버린다(다음 요청이 갱신부터 한다).
pub(crate) fn note_sidecar_failure(app: &AppHandle, message: &str) {
    if !message.starts_with(SIGN_IN_REQUIRED) {
        return;
    }
    if let Some(session) = app.try_state::<ChatgptSession>() {
        if let Ok(mut access) = session.access.try_lock() {
            *access = None;
        }
    }
}

/// `expected` 로그인의 쓸 수 있는 access token. 남은 시간이 짧으면 갱신한다(한 번에 하나).
async fn ensure_access(app: &AppHandle, expected: String) -> Result<String, String> {
    let session = app.state::<ChatgptSession>();
    let database = app.state::<AppDatabase>();
    ensure_with(
        &session.access,
        &expected,
        || database.chatgpt_login(),
        |login| refresh_with_sidecar(app, login),
        |login, token| database.keep_rotated_chatgpt_token(login, token),
        |login, client_rejected| {
            let _ = database.clear_chatgpt_sign_in(Some(&login.generation), client_rejected);
        },
    )
    .await
}

async fn refresh_with_sidecar(app: &AppHandle, login: ChatgptLogin) -> Result<RefreshOutcome, String> {
    let refresh = crate::credentials::read_chatgpt_refresh_token(&login.reference)?;
    let request = json!({"clientId": login.client_id, "refreshToken": refresh.expose(), "subject": login.subject});
    drop(refresh);
    let answer: RefreshAnswer = serde_json::from_value(crate::sidecar::chatgpt(app.clone(), "chatgpt-refresh", request).await?)
        .map_err(|_| UNREACHABLE.to_string())?;
    Ok(match (answer.outcome.as_str(), answer.access_token) {
        ("REFRESHED", Some(access)) => {
            RefreshOutcome::Refreshed { access, refresh: answer.refresh_token, expires_in: answer.expires_in.unwrap_or(3600) }
        }
        ("SIGN_IN_REQUIRED", _) => RefreshOutcome::SignInRequired { client_rejected: answer.client_rejected },
        _ => RefreshOutcome::Unavailable,
    })
}

/// 갱신 규칙(앱 상태 없이 시험할 수 있게 나눈 부분). `cache` lock을 쥔 채 갱신하므로 동시에 불려도 갱신은 한 번이다.
/// 지금 로그인(`current`)은 lock을 쥔 뒤에 읽고, 요청을 만든 로그인(`expected`)과 다르면 갱신도 token도 없이 끝난다
/// (다른 계정으로 보내지 않고, 이전 로그인으로 갱신해 새 로그인의 refresh token을 써 버리지도 않는다).
async fn ensure_with<L, R, Fut, K, F>(
    cache: &tauri::async_runtime::Mutex<Option<CachedAccess>>,
    expected: &str,
    current: L,
    refresh: R,
    keep_rotated: K,
    forget: F,
) -> Result<String, String>
where
    L: FnOnce() -> Result<ChatgptLogin, String>,
    R: FnOnce(ChatgptLogin) -> Fut,
    Fut: Future<Output = Result<RefreshOutcome, String>>,
    K: FnOnce(&ChatgptLogin, &str) -> Result<(), String>,
    F: FnOnce(&ChatgptLogin, bool),
{
    let mut cached = cache.lock().await;
    let login = current().map_err(|_| SIGN_IN_CHANGED.to_string())?;
    if login.generation != expected {
        return Err(SIGN_IN_CHANGED.to_string());
    }
    let usable = |cached: &Option<CachedAccess>, margin: Duration| {
        cached
            .as_ref()
            .filter(|access| access.generation == login.generation && access.expires_at > Instant::now() + margin)
            .map(|access| access.token.0.clone())
    };
    if let Some(token) = usable(&cached, REFRESH_MARGIN) {
        return Ok(token);
    }
    match refresh(login.clone()).await? {
        RefreshOutcome::Refreshed { access, refresh, expires_in } => {
            if let Some(mut rotated) = refresh {
                let kept = keep_rotated(&login, &rotated);
                unsafe { rotated.as_mut_vec().fill(0) };
                kept?;
            }
            let token = access.clone();
            *cached = Some(CachedAccess {
                token: Secret(access),
                expires_at: Instant::now() + Duration::from_secs(expires_in.clamp(60, 86_400)),
                generation: login.generation.clone(),
            });
            Ok(token)
        }
        RefreshOutcome::SignInRequired { client_rejected } => {
            *cached = None;
            forget(&login, client_rejected);
            Err(SIGN_IN_REQUIRED.to_string())
        }
        // 갱신하지 못했어도 아직 유효한 token이 있으면 그것으로 보낸다.
        RefreshOutcome::Unavailable => usable(&cached, Duration::from_secs(60)).ok_or_else(|| UNREACHABLE.to_string()),
    }
}

/// callback의 client id와 저장된 client id를 맞춘다: 처음 등록이면 callback이 주고, 다시 로그인이면 같아야 한다.
fn resolve_client_id(callback: Option<&str>, saved: Option<&str>) -> Result<String, String> {
    match (callback, saved) {
        (Some(issued), Some(saved)) if issued != saved => Err(SIGN_IN_FAILED.to_string()),
        (Some(issued), _) if is_client_id(issued) => Ok(issued.to_string()),
        (None, Some(saved)) if is_client_id(saved) => Ok(saved.to_string()),
        _ => Err(SIGN_IN_FAILED.to_string()),
    }
}

struct Callback {
    code: Secret,
    client_id: Option<String>,
}

/// callback 하나가 올 때까지 받는다. 다른 경로·`state`가 다른 요청은 거절하고 계속 기다린다.
fn wait_for_callback(listener: &TcpListener, expected_state: &str, cancel: &AtomicBool, deadline: Instant) -> Result<Callback, String> {
    loop {
        if cancel.load(Ordering::SeqCst) {
            return Err(CANCELED.to_string());
        }
        if Instant::now() >= deadline {
            return Err(TIMED_OUT.to_string());
        }
        match listener.accept() {
            Ok((stream, _)) => {
                if let Some(result) = handle_callback(stream, expected_state, cancel) {
                    return result;
                }
            }
            Err(_) => std::thread::sleep(Duration::from_millis(50)),
        }
    }
}

/// 요청 하나에 답한다. callback이 끝났으면(성공·거절) `Some`, 계속 기다리면 `None`.
/// 연결 하나는 `CONNECTION_TIME` 안에 요청을 다 보내야 한다(천천히 보내는 연결이 기다림·취소를 막지 못하게).
fn handle_callback(mut stream: TcpStream, expected_state: &str, cancel: &AtomicBool) -> Option<Result<Callback, String>> {
    let _ = stream.set_nonblocking(false);
    let _ = stream.set_read_timeout(Some(Duration::from_millis(250)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(3)));
    let until = Instant::now() + CONNECTION_TIME;
    let mut request = Vec::new();
    let mut buffer = [0u8; 1024];
    while !request.windows(4).any(|window| window == b"\r\n\r\n") && request.len() < MAX_CALLBACK_REQUEST_BYTES {
        if Instant::now() >= until || cancel.load(Ordering::SeqCst) {
            break;
        }
        match stream.read(&mut buffer) {
            Ok(0) => break,
            Ok(read) => request.extend_from_slice(&buffer[..read]),
            Err(error) if matches!(error.kind(), std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut) => {}
            Err(_) => break,
        }
    }
    // 끝나지 않은 요청(시간이 지났거나 너무 크거나 끊김)에는 답하지 않는다.
    if !request.windows(4).any(|window| window == b"\r\n\r\n") {
        request.fill(0);
        return None;
    }
    let line = request.split(|byte| *byte == b'\r' || *byte == b'\n').next().unwrap_or_default();
    let line = String::from_utf8_lossy(line).into_owned();
    request.fill(0);
    let mut parts = line.split(' ');
    let (method, target) = (parts.next().unwrap_or_default(), parts.next().unwrap_or_default());
    let (path, query) = target.split_once('?').unwrap_or((target, ""));
    if method != "GET" || path != CALLBACK_PATH {
        respond(&mut stream, "404 Not Found", NOT_FOUND_PAGE);
        return None;
    }
    let params = parse_query(query);
    let value = |name: &str| params.iter().find(|(key, _)| key == name).map(|(_, value)| value.as_str());
    if value("state").is_none_or(|state| !same_secret(state, expected_state)) {
        respond(&mut stream, "400 Bad Request", NOT_FOUND_PAGE);
        return None;
    }
    if let Some(error) = value("error") {
        respond(&mut stream, "200 OK", STOPPED_PAGE);
        return Some(Err(if error == "access_denied" { DENIED } else { SIGN_IN_FAILED }.to_string()));
    }
    let Some(code) = value("code").filter(|code| (1..=2048).contains(&code.len()) && code.bytes().all(|byte| (0x21..=0x7e).contains(&byte)))
    else {
        respond(&mut stream, "400 Bad Request", NOT_FOUND_PAGE);
        return None;
    };
    let client_id = value("client_id").map(str::to_string);
    if client_id.as_deref().is_some_and(|id| !is_client_id(id)) {
        respond(&mut stream, "200 OK", STOPPED_PAGE);
        return Some(Err(SIGN_IN_FAILED.to_string()));
    }
    respond(&mut stream, "200 OK", DONE_PAGE);
    Some(Ok(Callback { code: Secret(code.to_string()), client_id }))
}

/// 길이가 같으면 모든 바이트를 비교한다(맞는 앞부분 길이로 state를 짐작하지 못하게).
fn same_secret(left: &str, right: &str) -> bool {
    left.len() == right.len() && left.bytes().zip(right.bytes()).fold(0u8, |acc, (a, b)| acc | (a ^ b)) == 0
}

fn parse_query(query: &str) -> Vec<(String, String)> {
    query
        .split('&')
        .filter(|pair| !pair.is_empty())
        .take(32)
        .map(|pair| {
            let (key, value) = pair.split_once('=').unwrap_or((pair, ""));
            (percent_decode(key), percent_decode(value))
        })
        .collect()
}

fn percent_decode(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        match bytes[index] {
            b'+' => decoded.push(b' '),
            b'%' if index + 2 < bytes.len() => {
                match u8::from_str_radix(std::str::from_utf8(&bytes[index + 1..index + 3]).unwrap_or("zz"), 16) {
                    Ok(byte) => {
                        decoded.push(byte);
                        index += 2;
                    }
                    Err(_) => decoded.push(b'%'),
                }
            }
            byte => decoded.push(byte),
        }
        index += 1;
    }
    String::from_utf8_lossy(&decoded).into_owned()
}

fn respond(stream: &mut TcpStream, status: &str, page: &str) {
    let response = format!(
        "HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {}\r\nCache-Control: no-store\r\nPragma: no-cache\r\n\
         Referrer-Policy: no-referrer\r\nX-Content-Type-Options: nosniff\r\nContent-Security-Policy: default-src 'none'; style-src 'unsafe-inline'\r\n\
         Connection: close\r\n\r\n{page}",
        page.len()
    );
    let _ = stream.write_all(response.as_bytes());
    let _ = stream.flush();
}

const DONE_PAGE: &str = "<!doctype html><html lang=\"ko\"><meta charset=\"utf-8\"><title>AIDA</title>\
<body style=\"font-family:sans-serif;margin:48px\"><h1>AIDA 로그인을 마쳤습니다</h1><p>이 탭을 닫고 AIDA로 돌아가세요.</p>\
<p style=\"color:#666\">Sign-in finished. Close this tab and return to AIDA.</p></body></html>";
const STOPPED_PAGE: &str = "<!doctype html><html lang=\"ko\"><meta charset=\"utf-8\"><title>AIDA</title>\
<body style=\"font-family:sans-serif;margin:48px\"><h1>로그인하지 않았습니다</h1><p>AIDA로 돌아가 다시 시도하세요.</p>\
<p style=\"color:#666\">Sign-in did not finish. Return to AIDA and try again.</p></body></html>";
const NOT_FOUND_PAGE: &str = "<!doctype html><html><meta charset=\"utf-8\"><title>AIDA</title><body>Not found</body></html>";

/// 정해진 두 주소만 기본 브라우저로 연다. 연 것이 확인되면 true.
fn is_openable(url: &str) -> bool {
    (url.starts_with(AUTHORIZE_PREFIX) || url == USAGE_URL)
        && url.len() <= 4096
        && url.bytes().all(|byte| (0x21..=0x7e).contains(&byte) && byte != b'"')
}

fn open_in_browser(url: &str) -> bool {
    if !is_openable(url) {
        return false;
    }
    use windows::core::{w, HSTRING, PCWSTR};
    use windows::Win32::UI::Shell::ShellExecuteW;
    use windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;
    let result = unsafe { ShellExecuteW(None, w!("open"), &HSTRING::from(url), PCWSTR::null(), PCWSTR::null(), SW_SHOWNORMAL) };
    result.0 as isize > 32
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> Value {
        serde_json::from_str(include_str!("../../tests/fixtures/contracts/chatgpt-plan.json")).unwrap()
    }

    fn login(generation: &str) -> ChatgptLogin {
        ChatgptLogin {
            client_id: "oaiapp_fixture01".to_string(),
            reference: uuid::Uuid::new_v4().to_string(),
            subject: "user-fixture-subject".to_string(),
            generation: generation.to_string(),
        }
    }

    /// callback 서버에 요청 한 줄을 보내고 답의 첫 줄을 읽는다.
    fn send(port: u16, target: &str) -> String {
        let mut stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
        write!(stream, "GET {target} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n").unwrap();
        let mut answer = String::new();
        let _ = stream.read_to_string(&mut answer);
        answer.lines().next().unwrap_or_default().to_string()
    }

    fn open_listener() -> (TcpListener, u16) {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        listener.set_nonblocking(true).unwrap();
        let port = listener.local_addr().unwrap().port();
        (listener, port)
    }

    #[test]
    fn the_callback_server_ignores_other_paths_and_states_and_takes_the_real_callback() {
        let callbacks = fixture()["callback"].clone();
        let (listener, port) = open_listener();
        let cancel = Arc::new(AtomicBool::new(false));
        let waiting = std::thread::spawn(move || wait_for_callback(&listener, "fixture-state-not-real", &cancel, Instant::now() + Duration::from_secs(20)));
        assert_eq!(send(port, callbacks["wrongPath"].as_str().unwrap()), "HTTP/1.1 404 Not Found");
        assert_eq!(send(port, callbacks["wrongState"].as_str().unwrap()), "HTTP/1.1 400 Bad Request");
        assert_eq!(send(port, callbacks["newRegistration"].as_str().unwrap()), "HTTP/1.1 200 OK");
        let callback = waiting.join().unwrap().unwrap();
        assert_eq!(callback.code.0, "fixture-authorization-code");
        assert_eq!(callback.client_id.as_deref(), Some("oaiapp_fixture01"));
    }

    #[test]
    fn a_denied_or_canceled_or_late_sign_in_ends_the_wait() {
        let (listener, port) = open_listener();
        let cancel = Arc::new(AtomicBool::new(false));
        let waiting = std::thread::spawn(move || wait_for_callback(&listener, "fixture-state-not-real", &cancel, Instant::now() + Duration::from_secs(20)));
        assert_eq!(send(port, fixture()["callback"]["denied"].as_str().unwrap()), "HTTP/1.1 200 OK");
        assert_eq!(waiting.join().unwrap().err().unwrap(), DENIED);

        let (listener, _) = open_listener();
        let cancel = Arc::new(AtomicBool::new(true));
        assert_eq!(wait_for_callback(&listener, "s", &cancel, Instant::now() + Duration::from_secs(20)).err().unwrap(), CANCELED);
        let cancel = Arc::new(AtomicBool::new(false));
        assert_eq!(wait_for_callback(&listener, "s", &cancel, Instant::now()).err().unwrap(), TIMED_OUT);
    }

    #[test]
    fn a_bad_client_id_in_the_callback_or_a_changed_one_is_refused() {
        let (listener, port) = open_listener();
        let cancel = Arc::new(AtomicBool::new(false));
        let waiting = std::thread::spawn(move || wait_for_callback(&listener, "st", &cancel, Instant::now() + Duration::from_secs(20)));
        send(port, "/auth/callback?code=c&state=st&client_id=bad%20id");
        assert_eq!(waiting.join().unwrap().err().unwrap(), SIGN_IN_FAILED);
        assert_eq!(resolve_client_id(Some("oaiapp_a"), None).unwrap(), "oaiapp_a");
        assert_eq!(resolve_client_id(None, Some("oaiapp_a")).unwrap(), "oaiapp_a");
        assert_eq!(resolve_client_id(Some("oaiapp_a"), Some("oaiapp_a")).unwrap(), "oaiapp_a");
        assert!(resolve_client_id(Some("oaiapp_b"), Some("oaiapp_a")).is_err());
        assert!(resolve_client_id(None, None).is_err());
        assert!(resolve_client_id(Some("dynamic_agent_client"), None).is_err());
    }

    #[test]
    fn query_values_are_percent_decoded() {
        assert_eq!(
            parse_query("a=x%2By+z&b=%ED%95%9C&c&d=%zz%"),
            vec![
                ("a".to_string(), "x+y z".to_string()),
                ("b".to_string(), "한".to_string()),
                ("c".to_string(), String::new()),
                ("d".to_string(), "%zz%".to_string()),
            ]
        );
    }

    #[test]
    fn only_the_sign_in_and_usage_pages_can_be_opened() {
        assert!(is_openable("https://auth.openai.com/api/accounts/authorize?client_id=dynamic_agent_client"));
        assert!(is_openable(USAGE_URL));
        for url in ["https://example.com/", "https://auth.openai.com.evil/api/accounts/authorize?", "file:///C:/x", "https://chatgpt.com/settings/usage/x",
            "https://auth.openai.com/api/accounts/authorize?a=\"b"] {
            assert!(!is_openable(url), "{url}");
        }
    }

    fn refreshed(access: &str, refresh: Option<&str>) -> RefreshOutcome {
        RefreshOutcome::Refreshed { access: access.to_string(), refresh: refresh.map(str::to_string), expires_in: 3600 }
    }

    #[test]
    fn concurrent_requests_refresh_once_and_keep_the_rotated_token() {
        let cache = Arc::new(tauri::async_runtime::Mutex::new(None));
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let kept = Arc::new(Mutex::new(Vec::new()));
        let current = login("g1");
        let tokens: Vec<String> = tauri::async_runtime::block_on(async {
            let tasks: Vec<_> = (0..4)
                .map(|_| {
                    let (cache, calls, kept, current) = (cache.clone(), calls.clone(), kept.clone(), current.clone());
                    tauri::async_runtime::spawn(async move {
                        ensure_with(
                            &cache,
                            "g1",
                            move || Ok(current),
                            |_| async {
                                calls.fetch_add(1, Ordering::SeqCst);
                                std::thread::sleep(Duration::from_millis(50));
                                Ok(refreshed("access-1-fixture-token-000000", Some("refresh-2-fixture-token-000000")))
                            },
                            |_, token| {
                                kept.lock().unwrap().push(token.to_string());
                                Ok(())
                            },
                            |_, _| panic!("no sign-in needed"),
                        )
                        .await
                        .unwrap()
                    })
                })
                .collect();
            let mut tokens = Vec::new();
            for task in tasks {
                tokens.push(task.await.unwrap());
            }
            tokens
        });
        assert_eq!(calls.load(Ordering::SeqCst), 1, "one refresh for four requests");
        assert!(tokens.iter().all(|token| token == "access-1-fixture-token-000000"));
        assert_eq!(*kept.lock().unwrap(), vec!["refresh-2-fixture-token-000000".to_string()]);
    }

    #[test]
    fn a_new_sign_in_or_an_expiring_token_is_refreshed_and_a_terminal_failure_forgets_the_sign_in() {
        tauri::async_runtime::block_on(async {
            let cache = tauri::async_runtime::Mutex::new(Some(CachedAccess {
                token: Secret("old-access".to_string()),
                expires_at: Instant::now() + Duration::from_secs(3600),
                generation: "g0".to_string(),
            }));
            // 다른 로그인의 token은 쓰지 않는다.
            let token = ensure_with(&cache, "g1", || Ok(login("g1")), |_| async { Ok(refreshed("new-access", None)) }, |_, _| Ok(()), |_, _| ()).await;
            assert_eq!(token.unwrap(), "new-access");
            // 남은 시간이 짧으면 갱신하고, 갱신할 수 없으면 아직 유효한 token으로 보낸다.
            cache.lock().await.as_mut().unwrap().expires_at = Instant::now() + Duration::from_secs(300);
            let token = ensure_with(&cache, "g1", || Ok(login("g1")), |_| async { Ok(RefreshOutcome::Unavailable) }, |_, _| Ok(()), |_, _| ()).await;
            assert_eq!(token.unwrap(), "new-access");
            cache.lock().await.as_mut().unwrap().expires_at = Instant::now() + Duration::from_secs(10);
            let token = ensure_with(&cache, "g1", || Ok(login("g1")), |_| async { Ok(RefreshOutcome::Unavailable) }, |_, _| Ok(()), |_, _| ()).await;
            assert_eq!(token.unwrap_err(), UNREACHABLE);

            let forgotten = Mutex::new(None);
            let token = ensure_with(
                &cache,
                "g1",
                || Ok(login("g1")),
                |_| async { Ok(RefreshOutcome::SignInRequired { client_rejected: true }) },
                |_, _| Ok(()),
                |login, rejected| *forgotten.lock().unwrap() = Some((login.generation.clone(), rejected)),
            )
            .await;
            assert_eq!(token.unwrap_err(), SIGN_IN_REQUIRED);
            assert_eq!(*forgotten.lock().unwrap(), Some(("g1".to_string(), true)));
            assert!(cache.lock().await.is_none());
        });
    }

    /// 이전 로그인으로 만든 요청(분석·초안 batch·메모 이해가 같은 `llm` 객체를 쓴다)은 새 로그인의 token으로 보내지 않는다.
    #[test]
    fn a_request_made_with_an_earlier_sign_in_is_not_sent_with_the_new_one() {
        tauri::async_runtime::block_on(async {
            let cache = tauri::async_runtime::Mutex::new(Some(CachedAccess {
                token: Secret("g2-access".to_string()),
                expires_at: Instant::now() + Duration::from_secs(3600),
                generation: "g2".to_string(),
            }));
            let no_refresh = |_| async { panic!("no refresh for a request of another sign-in") };
            let refused = ensure_with(&cache, "g1", || Ok(login("g2")), no_refresh, |_, _| Ok(()), |_, _| ()).await;
            assert_eq!(refused.unwrap_err(), SIGN_IN_CHANGED);
            // 로그아웃한 뒤에도 같다.
            let refused = ensure_with(&cache, "g2", || Err("Sign in with ChatGPT in Settings first.".to_string()), no_refresh, |_, _| Ok(()), |_, _| ()).await;
            assert_eq!(refused.unwrap_err(), SIGN_IN_CHANGED);
            let token = ensure_with(&cache, "g2", || Ok(login("g2")), no_refresh, |_, _| Ok(()), |_, _| ()).await;
            assert_eq!(token.unwrap(), "g2-access");

            // 요청 객체에서: 로그인 표시는 sidecar로 보내지 않고 그 자리에 token이 붙는다. 표시가 없는 플랜 요청은 보내지 않는다.
            let plan: Value = fixture()["analysisRequestLlm"].clone();
            let mut request = json!({"requestText": "q", "llm": {"provider": "OPENAI", "authMethod": "CHATGPT_PLAN", "model": "gpt-6.1-sol", "signInGeneration": "g2"}});
            attach_with(&mut request, |expected| async move {
                assert_eq!(expected, "g2");
                Ok(plan["accessToken"].as_str().unwrap().to_string())
            })
            .await
            .unwrap();
            assert_eq!(request["llm"], fixture()["analysisRequestLlm"]);
            // 분석(`analysis_repository`)·초안 batch(`metadata_draft_repository`)·메모 이해(`note_repository`) 요청은 모두
            // `llm_analysis_config`의 `llm` 객체를 담는다: 이전 로그인으로 만든 것은 어느 것도 보내지 않는다.
            for mut earlier in [
                json!({"requestText": "q", "llm": {"authMethod": "CHATGPT_PLAN", "model": "gpt-6.1-sol", "signInGeneration": "g1"}}),
                json!({"sources": [], "llm": {"authMethod": "CHATGPT_PLAN", "model": "gpt-6.1-sol", "signInGeneration": "g1"}}),
                json!({"source": {}, "llm": {"authMethod": "CHATGPT_PLAN", "model": "gpt-6.1-sol", "signInGeneration": "g1"}}),
            ] {
                let cache = &cache;
                let refused = attach_with(&mut earlier, |expected| async move {
                    ensure_with(cache, &expected, || Ok(login("g2")), no_refresh, |_, _| Ok(()), |_, _| ()).await
                })
                .await;
                assert_eq!(refused.unwrap_err(), SIGN_IN_CHANGED);
                assert!(earlier["llm"].get("accessToken").is_none());
            }
            let mut unmarked = json!({"authMethod": "CHATGPT_PLAN", "verifiedModels": []});
            assert_eq!(attach_with(&mut unmarked, |_| async { Ok("t".to_string()) }).await.unwrap_err(), SIGN_IN_CHANGED);
            let mut api_key = json!({"llm": {"authMethod": "API_KEY", "apiKey": "k"}});
            attach_with(&mut api_key, |_| async { panic!("API key requests are left alone") }).await.unwrap();
            assert!(api_key["llm"].get("accessToken").is_none());
        });
    }

    /// callback을 받은 뒤 취소·로그아웃했거나 새 시도를 시작했으면 늦게 온 로그인은 저장하지 않는다.
    #[test]
    fn a_sign_in_that_finishes_after_cancel_sign_out_or_a_newer_attempt_is_not_stored() {
        tauri::async_runtime::block_on(async {
            let session = ChatgptSession::default();
            let saved = std::cell::Cell::new(0);
            let store = |_: &mut Option<CachedAccess>| {
                saved.set(saved.get() + 1);
                Ok(())
            };
            // token 교환 중 취소(로그아웃도 같은 무효화를 먼저 한다: `sign_out`).
            let first = session.start_attempt();
            session.cancel_sign_in();
            assert_eq!(store_if_current(&session, first, store).await.unwrap_err(), CANCELED);
            // 이전 시도의 응답이 새 시도 뒤에 늦게 도착.
            let older = session.start_attempt();
            let newer = session.start_attempt();
            assert_eq!(store_if_current(&session, older, store).await.unwrap_err(), CANCELED);
            assert_eq!(saved.get(), 0, "nothing was stored");
            store_if_current(&session, newer, store).await.unwrap();
            assert_eq!(saved.get(), 1);
        });
    }

    fn pending_sign_in(attempt: u64) -> PendingSignIn {
        let (listener, _) = open_listener();
        PendingSignIn {
            listener,
            redirect_uri: "http://127.0.0.1:1/auth/callback".to_string(),
            state: Secret("fixture-state".to_string()),
            nonce: Secret("fixture-nonce".to_string()),
            verifier: Secret("fixture-verifier".to_string()),
            saved_client_id: None,
            cancel: Arc::new(AtomicBool::new(false)),
            attempt,
            started: Instant::now(),
        }
    }

    /// 시도 번호는 준비(sidecar 응답) 전에 정해진다. 준비 중 취소·로그아웃했거나 뒤에 시작한 시도가 있으면
    /// 늦게 온 준비 응답은 브라우저를 열지도, 기다릴 로그인으로 두지도 않는다.
    #[test]
    fn a_sign_in_prepared_after_cancel_sign_out_or_a_newer_start_is_not_opened_or_kept() {
        let session = ChatgptSession::default();
        let opened = std::cell::Cell::new(0);
        let open = || {
            opened.set(opened.get() + 1);
            true
        };
        // 준비 응답을 기다리는 사이 취소(로그아웃도 `sign_out`에서 같은 무효화를 먼저 한다).
        let first = session.start_attempt();
        session.cancel_sign_in();
        assert_eq!(session.register_if_current(pending_sign_in(first), open).unwrap_err(), CANCELED);
        assert!(session.pending.lock().unwrap().is_none());
        // 두 준비 응답이 역순으로 도착: 나중 시도가 먼저 등록되고, 먼저 시작한 시도는 그것을 덮지 못한다.
        let older = session.start_attempt();
        let newer = session.start_attempt();
        assert!(session.register_if_current(pending_sign_in(newer), open).unwrap());
        assert_eq!(session.register_if_current(pending_sign_in(older), open).unwrap_err(), CANCELED);
        assert_eq!(session.pending.lock().unwrap().as_ref().map(|pending| pending.attempt), Some(newer));
        assert_eq!(opened.get(), 1, "only the newest sign-in opened the browser");
        // 등록한 뒤 취소하면 기다리던 로그인도 취소된다.
        let cancel = session.pending.lock().unwrap().as_ref().unwrap().cancel.clone();
        session.cancel_sign_in();
        assert!(cancel.load(Ordering::SeqCst) && session.pending.lock().unwrap().is_none());
    }

    #[test]
    fn a_slow_connection_cannot_hold_the_callback_wait() {
        let (listener, port) = open_listener();
        let cancel = Arc::new(AtomicBool::new(false));
        let waiting = std::thread::spawn(move || wait_for_callback(&listener, "st", &cancel, Instant::now() + Duration::from_secs(30)));
        // 요청을 끝내지 않는 연결을 열어 두고 진짜 callback을 보낸다.
        let mut slow = TcpStream::connect(("127.0.0.1", port)).unwrap();
        write!(slow, "GET /auth/callback?code=c&state=st").unwrap();
        let started = Instant::now();
        let answer = send(port, "/auth/callback?code=fixture-code&state=st&client_id=oaiapp_fixture01");
        assert_eq!(answer, "HTTP/1.1 200 OK");
        assert!(started.elapsed() < Duration::from_secs(15), "the slow connection is dropped after its time");
        assert_eq!(waiting.join().unwrap().unwrap().code.0, "fixture-code");
    }

    #[test]
    fn the_sign_in_start_answer_and_refresh_answers_follow_the_shared_contract() {
        let start: StartAnswer = serde_json::from_value(fixture()["signInStartResponse"].clone()).unwrap();
        assert!(start.authorize_url.starts_with(AUTHORIZE_PREFIX));
        let finish: FinishAnswer = serde_json::from_value(fixture()["signInFinishResponse"].clone()).unwrap();
        assert_eq!((finish.expires_in, finish.email.as_deref()), (3600, Some("reader@example.com")));
        let refreshed: RefreshAnswer = serde_json::from_value(fixture()["refreshResponse"].clone()).unwrap();
        assert_eq!((refreshed.outcome.as_str(), refreshed.refresh_token.is_some()), ("REFRESHED", true));
        let again: RefreshAnswer = serde_json::from_value(fixture()["refreshSignInRequired"].clone()).unwrap();
        assert_eq!((again.outcome.as_str(), again.client_rejected), ("SIGN_IN_REQUIRED", false));
        // desktop이 화면에 돌려주는 로그인 시작의 답(`begin_chatgpt_sign_in`). 화면 테스트가 같은 payload를 읽는다.
        let desktop = crate::ChatgptSignInStart { authorize_url: start.authorize_url.clone(), browser_opened: false };
        assert_eq!(serde_json::to_value(&desktop).unwrap(), fixture()["desktopSignInStart"]);
        let read: crate::ChatgptSignInStart = serde_json::from_value(fixture()["desktopSignInStart"].clone()).unwrap();
        assert_eq!((read.authorize_url.as_str(), read.browser_opened), (start.authorize_url.as_str(), false));
    }
}
