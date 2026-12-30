use crate::{AnalysisPlanRecord, AnalysisResultRecord};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::{HashMap, HashSet},
    sync::atomic::{AtomicBool, Ordering},
    sync::{Arc, Mutex},
    time::Duration,
};
use std::path::{Path, PathBuf};
use tauri::async_runtime::Receiver;
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_shell::{
    process::{Command, CommandChild, CommandEvent},
    ShellExt,
};

/// sidecar는 앱 리소스로 배포하는 PyInstaller 폴더 빌드다(`tauri.conf.json`
/// `bundle.resources`, `scripts/build-sidecar.ps1`로 빌드). 1초 안에 시작하며,
/// 단일 파일 빌드는 시작할 때마다 압축을 풀었다.
pub(crate) const SIDECAR_FOLDER: &str = "aida-analysis-sidecar";
pub(crate) const SIDECAR_EXECUTABLE: &str = "aida-analysis-sidecar.exe";

/// 앱 리소스 폴더 안의 sidecar 실행 파일.
pub(crate) fn sidecar_executable(resource_dir: &Path) -> PathBuf {
    resource_dir.join(SIDECAR_FOLDER).join(SIDECAR_EXECUTABLE)
}

/// 하위 명령 하나(`health`, `analyze`, ...)로 번들 sidecar를 실행하는 명령.
fn sidecar_command(app: &AppHandle, subcommand: &str) -> Result<Command, String> {
    let resource_dir = app
        .path()
        .resource_dir()
        .map_err(|_| "Unable to resolve the bundled Python analysis sidecar.".to_string())?;
    let executable = sidecar_executable(&resource_dir);
    if !executable.is_file() {
        return Err("Unable to resolve the bundled Python analysis sidecar.".to_string());
    }
    let command = app.shell().command(executable).args([subcommand]);
    // 설정의 기준 시간대가 있으면 sidecar가 PC 시간대 대신 그것으로 "지금"과 기간을 읽는다(`scripts/user_time.py`).
    let time_zone = app.try_state::<crate::AppDatabase>().and_then(|database| database.user_time_zone().ok()).unwrap_or_default();
    Ok(if time_zone.is_empty() { command } else { command.env(USER_UTC_OFFSET_ENV, time_zone) })
}

/// 기준 시간대를 sidecar에 넘기는 환경 변수(`tests/fixtures/contracts/user-time-zone.json`).
pub(crate) const USER_UTC_OFFSET_ENV: &str = "AIDA_USER_UTC_OFFSET";

/// 분석이 도는 동안 창이 듣는 event(`tests/fixtures/contracts/analysis-progress.json`).
pub(crate) const ANALYSIS_PROGRESS_EVENT: &str = "analysis-progress";
const PROGRESS_PREFIX: &str = "AIDA_PROGRESS ";
const PROGRESS_STAGES: [&str; 4] = ["PLANNING", "WRITING_QUERY", "AGGREGATING", "CHARTING"];
/// 이보다 긴 stderr 줄은 진행 줄이 아니다.
const MAX_PROGRESS_LINE_BYTES: usize = 256;

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct AnalysisProgressEvent {
    pub operation_id: String,
    pub stage: &'static str,
    /// 한 메시지의 여러 질문 중 몇 번째 질문의 단계인지(0부터). 질문이 하나면 없다.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub question_index: Option<usize>,
}

/// 분석 하나의 진행을 알릴 곳: 창이 아는 작업 id와, 한 메시지의 여러 질문이면 그 질문 번호.
#[derive(Clone, Debug)]
pub(crate) struct ProgressLabel {
    pub operation_id: String,
    pub question_index: Option<usize>,
}

/// 묶음의 질문 하나를 취소 목록에 올리는 key: `<작업 id>#<질문 번호>`. 작업 id를 취소하면 그 질문들도 멈춘다.
pub(crate) fn group_member_key(operation_id: &str, index: usize) -> String {
    format!("{operation_id}#{index}")
}

fn operation_of(key: &str) -> &str {
    key.split('#').next().unwrap_or(key)
}

/// stderr event 하나가 가리키는 단계, 또는 None.
///
/// shell plugin은 stderr를 줄 모드로 읽는다(raw 출력 없는 `spawn`): 각 event는 `\n`, `\r`, `\r\n`으로
/// 끝나는 완전한 줄 하나이며, 프로세스가 끝날 때 줄 끝이 없는 마지막 꼬리만 예외다.
/// 각 event를 따로 판단하므로 한 줄에서 다음 줄로 넘어가는 것은 없다:
/// 알려진 단계를 가진 정확히 `AIDA_PROGRESS <STAGE>`인 줄 전체만 센다.
/// 줄 끝이 없는 꼬리, 더 긴 줄, 다른 모든 stderr 텍스트(경로, 값, 드라이버
/// 메시지)는 무시하며 sidecar를 떠나지 않는다.
pub(crate) fn progress_stage(event: &[u8]) -> Option<&'static str> {
    if event.len() > MAX_PROGRESS_LINE_BYTES {
        return None;
    }
    let line = event
        .strip_suffix(b"\r\n")
        .or_else(|| event.strip_suffix(b"\n"))
        .or_else(|| event.strip_suffix(b"\r"))?;
    let stage = std::str::from_utf8(line).ok()?.strip_prefix(PROGRESS_PREFIX)?;
    PROGRESS_STAGES.iter().copied().find(|known| *known == stage)
}

/// 앱이 시작했고 아직 끝나는 것을 보지 못한 모든 sidecar 프로세스. 주 창을 닫으면
/// 모두 멈춘다(분석, 결과 페이지, 대시보드 갱신, 데이터베이스 명령).
static RUNNING_SIDECARS: Mutex<RunningSidecars> = Mutex::new(RunningSidecars { shutting_down: false, pids: Vec::new() });

struct RunningSidecars {
    shutting_down: bool,
    pids: Vec<u32>,
}

/// 프로세스를 시작한 요청이 끝나면 `RUNNING_SIDECARS`에서 그 프로세스를 지운다.
pub(crate) struct SidecarSlot(u32);

impl Drop for SidecarSlot {
    fn drop(&mut self) {
        if let Ok(mut running) = RUNNING_SIDECARS.lock() {
            running.pids.retain(|pid| *pid != self.0);
        }
    }
}

/// sidecar를 시작하고 기록한다. 종료 확인과 등록이 같은 lock 아래에서 일어나므로
/// `stop_all_sidecars`가 시작된 뒤에는 아무것도 시작할 수 없다.
fn spawn_tracked(command: Command) -> Result<(Receiver<CommandEvent>, CommandChild, SidecarSlot), String> {
    let mut running = RUNNING_SIDECARS
        .lock()
        .map_err(|_| "The analysis sidecar state is unavailable.".to_string())?;
    if running.shutting_down {
        return Err("AIDA is closing, so the analysis sidecar was not started.".to_string());
    }
    let (receiver, child) = command
        .spawn()
        .map_err(|_| "Unable to start the bundled Python analysis sidecar.".to_string())?;
    let pid = child.pid();
    running.pids.push(pid);
    Ok((receiver, child, SidecarSlot(pid)))
}

/// 새 sidecar를 거부하고 실행 중인 모든 것을 끝낸다. 주 창이 사라졌을 때 부른다.
pub(crate) fn stop_all_sidecars() {
    let pids = match RUNNING_SIDECARS.lock() {
        Ok(mut running) => {
            running.shutting_down = true;
            std::mem::take(&mut running.pids)
        }
        Err(_) => return,
    };
    for pid in pids {
        terminate_process(pid);
    }
}

#[cfg(target_os = "windows")]
fn terminate_process(pid: u32) {
    use windows::Win32::{
        Foundation::CloseHandle,
        System::Threading::{OpenProcess, TerminateProcess, PROCESS_TERMINATE},
    };
    unsafe {
        if let Ok(process) = OpenProcess(PROCESS_TERMINATE, false, pid) {
            let _ = TerminateProcess(process, 1);
            let _ = CloseHandle(process);
        }
    }
}

#[cfg(not(target_os = "windows"))]
fn terminate_process(_pid: u32) {}
pub(crate) const ANALYSIS_CANCELED: &str = "ANALYSIS_CANCELED";

/// 쓰는 모델이 없을 때 질문을 거절하는 문장. 앞부분은 화면이 "설정 열기"로 안내하는 분류(`llmConnectionErrors.ts` notConfigured)다.
pub(crate) const NO_ANALYSIS_MODEL: &str = "The model connection is not configured. Connect a model in Settings before asking a question.";

/// 질문 요청에 계획할 모델(`llm`)이 있는지. 질문은 모델이 계획한다: 모델 연결이 확인한 뒤에 사라져(키 삭제, 플랜 로그아웃)
/// `llm` 없이 만들어진 요청은 sidecar로 보내지 않는다. sidecar도 같은 문장(`scripts/sidecar.py` NO_ANALYSIS_MODEL)으로 거절한다.
pub(crate) fn require_question_model(request: &Value) -> Result<(), String> {
    if request.get("llm").is_some_and(Value::is_object) {
        Ok(())
    } else {
        Err(NO_ANALYSIS_MODEL.to_string())
    }
}

#[derive(Default)]
pub(crate) struct AnalysisCancellationRegistry {
    state: Mutex<AnalysisCancellationState>,
}

#[derive(Default)]
struct AnalysisCancellationState {
    active_children: HashMap<String, CommandChild>,
    canceled_operations: HashSet<String>,
}

impl AnalysisCancellationRegistry {
    fn register(&self, operation_id: &str, child: CommandChild) -> Result<(), String> {
        let child_to_stop = {
            let mut state = self
                .state
                .lock()
                .map_err(|_| "The analysis cancellation state is unavailable.".to_string())?;
            if state.canceled_operations.contains(operation_id) || state.canceled_operations.contains(operation_of(operation_id)) {
                Some(child)
            } else {
                state
                    .active_children
                    .insert(operation_id.to_string(), child);
                None
            }
        };
        if let Some(child) = child_to_stop {
            child
                .kill()
                .map_err(|_| "Unable to stop the analysis sidecar.".to_string())?;
            return Err(ANALYSIS_CANCELED.to_string());
        }
        Ok(())
    }

    fn complete(&self, operation_id: &str) {
        if let Ok(mut state) = self.state.lock() {
            state.active_children.remove(operation_id);
        }
    }

    /// 작업을 취소로 표시하지 않고 작업에 등록된 프로세스를 멈춘다.
    fn stop(&self, operation_id: &str) {
        let child = self.state.lock().ok().and_then(|mut state| state.active_children.remove(operation_id));
        if let Some(child) = child {
            let _ = child.kill();
        }
    }

    /// 마감을 넘긴 실행을 멈춘다. 표시는 `complete`가 쓰는 같은 lock 아래에서 정하므로 먼저 끝난
    /// 실행은 멈춘 것으로 보고되지 않고, 멈춘 실행은 항상 그렇게 보고된다.
    fn stop_overrun(&self, operation_id: &str, stopped: &AtomicBool) {
        let child = self.state.lock().ok().and_then(|mut state| {
            let child = state.active_children.remove(operation_id);
            if child.is_some() {
                stopped.store(true, Ordering::SeqCst);
            }
            child
        });
        if let Some(child) = child {
            let _ = child.kill();
        }
    }

    /// 작업이 취소됐는지(표시를 지우지 않는다). 묶음의 다음 질문을 시작하기 전에 본다.
    pub(crate) fn is_canceled(&self, operation_id: &str) -> bool {
        self.state.lock().map(|state| state.canceled_operations.contains(operation_id)).unwrap_or(false)
    }

    pub(crate) fn take_cancellation(&self, operation_id: &str) -> bool {
        self.state
            .lock()
            .map(|mut state| state.canceled_operations.remove(operation_id))
            .unwrap_or(false)
    }

    pub(crate) fn discard(&self, operation_id: &str) {
        if let Ok(mut state) = self.state.lock() {
            state.active_children.remove(operation_id);
            state.canceled_operations.remove(operation_id);
        }
    }

    /// 작업을 취소한다: 그 작업의 프로세스와, 한 메시지의 여러 질문이면 실행 중인 질문들(`<작업 id>#<번호>`)을 모두 멈춘다.
    pub(crate) fn cancel(&self, operation_id: &str) -> Result<(), String> {
        let children = {
            let mut state = self
                .state
                .lock()
                .map_err(|_| "The analysis cancellation state is unavailable.".to_string())?;
            state.canceled_operations.insert(operation_id.to_string());
            let keys: Vec<String> = state
                .active_children
                .keys()
                .filter(|key| key.as_str() == operation_id || operation_of(key) == operation_id)
                .cloned()
                .collect();
            keys.iter().filter_map(|key| state.active_children.remove(key)).collect::<Vec<_>>()
        };
        let mut failed = false;
        for child in children {
            failed |= child.kill().is_err();
        }
        if failed {
            return Err("Unable to stop the analysis sidecar.".to_string());
        }
        Ok(())
    }
}

#[derive(Serialize)]
pub(crate) struct SidecarHealth {
    reachable: bool,
    status: String,
    service: String,
    version: String,
}

#[derive(Deserialize)]
struct SidecarHealthPayload {
    status: String,
    service: String,
    version: String,
}

/// Python 경계에서 받는 유일한 분석 결과. 계획과 제한된
/// 실행 근거를 담으며 런타임 경로나 credential은 담지 않는다.
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct SidecarAnalysisResponse {
    pub selected_source_ids: Vec<String>,
    pub plan: AnalysisPlanRecord,
    pub result: AnalysisResultRecord,
    pub repaired: bool,
    pub repair_note: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct SidecarAnalysisPageResponse {
    result: AnalysisResultRecord,
    /// 대시보드 새로고침이 상대 기간을 다시 계산했을 때만 있다.
    #[serde(default)]
    applied_periods: Option<Vec<crate::AppliedPeriodRecord>>,
    /// 대시보드 카드를 다시 그릴 행(요청에 카드의 `chart`가 있을 때만): 표 한 페이지가 아니라 전체 결과에서 카드 상한까지,
    /// 답의 차트와 같은 순서로 sidecar가 정한다.
    #[serde(default)]
    chart_rows: Option<Vec<Value>>,
    #[serde(default)]
    chart_rows_truncated: Option<bool>,
    /// 새 결과의 컬럼 의미(카드의 `chart`가 있을 때만). 의미를 기록하기 전에 만든 카드도 다시 만들면 이것을 얻는다.
    #[serde(default)]
    field_meanings: Option<std::collections::BTreeMap<String, crate::FieldMeaningRecord>>,
    /// 새 결과의 컬럼 단위(답의 차트와 같은 규칙). 의미와 함께 온다.
    #[serde(default)]
    units: Option<std::collections::BTreeMap<String, String>>,
    /// 지표 카드의 이전 기간 값(계획에 이전 기간 질의가 있을 때만). 의미와 함께 온다.
    #[serde(default)]
    comparison: Option<crate::ChartComparisonRecord>,
}

impl SidecarAnalysisPageResponse {
    /// 카드를 다시 만들 결과: `chartRows`가 있으면 그 행과 잘림을 쓰고(표 페이지 크기와 무관), 없으면(예전 sidecar) 결과 페이지 그대로.
    fn into_page(self) -> AnalysisPage {
        let mut result = self.result;
        if let Some(rows) = self.chart_rows {
            result.row_limit = rows.len().max(1) as u64;
            result.truncated = self.chart_rows_truncated.unwrap_or(false);
            result.row_count = if result.truncated { 0 } else { rows.len() as u64 };
            result.rows = rows;
        }
        let (units, comparison) = (self.units, self.comparison);
        let display = self.field_meanings.map(|field_meanings| crate::RefreshedCardDisplay { field_meanings, units, comparison });
        AnalysisPage { result, applied_periods: self.applied_periods, display }
    }
}

/// 결과 페이지 하나와, 대시보드 새로고침이 다시 계산한 기간(있으면).
pub(crate) struct AnalysisPage {
    pub result: AnalysisResultRecord,
    pub applied_periods: Option<Vec<crate::AppliedPeriodRecord>>,
    /// 새 결과의 카드 표시 정보(카드의 `chart`를 실은 새로고침만, 예전 sidecar는 없음).
    pub display: Option<crate::RefreshedCardDisplay>,
}

/// 한 메시지의 질문 하나(sidecar `requestSplit.questions`): 혼자 계산할 문장, 기대는 앞 질문 번호(0부터), 넣을 대시보드 묶음 key.
#[derive(Clone, Debug, Deserialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct SplitQuestion {
    pub question: String,
    #[serde(default)]
    pub depends_on: Vec<usize>,
    #[serde(default)]
    pub dashboard: Option<String>,
}

/// 질문들을 넣을 대시보드 하나(sidecar `requestSplit.dashboards`).
#[derive(Clone, Debug, Deserialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct SplitDashboard {
    pub key: String,
    #[serde(default)]
    pub name: Option<String>,
    /// 이 대시보드에 넣을 질문 번호(0부터)의 순서. sidecar가 질문의 대시보드 자리로 정한다(`follow_up.DASHBOARD_SECTIONS`).
    /// 없으면(예전 sidecar) 질문 순서.
    #[serde(default)]
    pub order: Vec<usize>,
}

/// 따로 계산할 질문이 둘 이상인 메시지를 읽은 결과(계약 fixture `analysis-request-group.json`의 `split`).
#[derive(Clone, Debug, Deserialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct SidecarRequestSplit {
    #[serde(default)]
    pub kind: String,
    pub questions: Vec<SplitQuestion>,
    #[serde(default)]
    pub dashboards: Vec<SplitDashboard>,
    #[serde(default)]
    pub skipped: Vec<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct SidecarSplitResponse {
    request_split: SidecarRequestSplit,
    #[serde(default)]
    planning: Option<Value>,
}

/// sidecar `analyze`의 답: 계산한 결과, 또는 계산하지 않고 나눈 질문들(과 그 메시지를 읽은 호출의 사용량).
pub(crate) enum SidecarAnalysisOutcome {
    Answer(Box<SidecarAnalysisResponse>),
    Split { split: SidecarRequestSplit, planning: Option<Value> },
}

#[derive(Deserialize)]
struct SidecarError {
    code: String,
    message: String,
}

#[derive(Deserialize)]
struct SidecarFailureResponse {
    error: SidecarError,
    /// 실패한 GPT 계획 실행의 GPT 사용량(다른 실패에는 없음).
    #[serde(default)]
    planning: Option<Value>,
}

/// 실패한 분석: 사용자용 메시지와, GPT가 계획했다면 그 사용량.
#[derive(Debug)]
pub(crate) struct SidecarAnalysisFailure {
    pub message: String,
    pub planning: Option<Value>,
}

impl From<String> for SidecarAnalysisFailure {
    fn from(message: String) -> Self {
        Self { message, planning: None }
    }
}

pub(crate) async fn health(app: AppHandle) -> Result<SidecarHealth, String> {
    let command = sidecar_command(&app, "health")?;
    let (mut receiver, _child, _slot) = spawn_tracked(command)?;
    let mut stdout = Vec::new();
    while let Some(event) = receiver.recv().await {
        if let CommandEvent::Stdout(bytes) = event {
            stdout.extend_from_slice(&bytes);
        }
    }

    let payload: SidecarHealthPayload = serde_json::from_slice(&stdout)
        .map_err(|_| "The Python analysis sidecar returned an invalid response.".to_string())?;
    if payload.status != "ok" {
        return Err("The Python analysis sidecar is unhealthy.".to_string());
    }
    Ok(SidecarHealth {
        reachable: true,
        status: payload.status,
        service: payload.service,
        version: payload.version,
    })
}

/// sidecar가 답하지 않는 실행의 backstop: sidecar는 5분(`MAX_RUN_SECONDS`)에 사용량과 함께 스스로 끝난다.
/// 그렇게 되지 않으면(돌아오지 않는 호출) 조금 뒤에 이것이 프로세스를 멈춘다.
const ANALYSIS_BACKSTOP: Duration = Duration::from_secs(345);
/// 시간 한도를 넘겨 멈춘 실행의 오류(sidecar 자신의 마감도 같은 문장을 쓴다).
pub(crate) const ANALYSIS_OVERRUN: &str = "The analysis ran past its time limit and was stopped.";

/// backstop. 격리 점검에서만 줄이며(`AIDA_ANALYSIS_BACKSTOP_SECONDS`, 기본값보다 길게는 안 됨)
/// 몇 분을 기다리지 않고 실제 프로세스가 멈추는 것을 볼 수 있게 한다.
fn analysis_backstop() -> Duration {
    std::env::var("AIDA_ANALYSIS_BACKSTOP_SECONDS")
        .ok()
        .and_then(|value| value.parse::<u64>().ok())
        .filter(|seconds| *seconds > 0)
        .map(|seconds| Duration::from_secs(seconds).min(ANALYSIS_BACKSTOP))
        .unwrap_or(ANALYSIS_BACKSTOP)
}

/// `delay` 뒤에도 돌고 있으면 작업의 프로세스를 멈춘다. 표시가 실제로 멈췄는지 알려 준다.
fn stop_after(app: &AppHandle, operation_id: &str, delay: Duration) -> Arc<AtomicBool> {
    let stopped = Arc::new(AtomicBool::new(false));
    let (app, operation_id, flag) = (app.clone(), operation_id.to_string(), stopped.clone());
    std::thread::spawn(move || {
        std::thread::sleep(delay);
        app.state::<AnalysisCancellationRegistry>().stop_overrun(&operation_id, &flag);
    });
    stopped
}

/// 한 메시지의 여러 질문의 실행 순서를 정하는 sidecar(`group-schedule`)를 띄운다. 줄 단위로 주고받으므로 stdin을 열어 둔다
/// (`analysis_group`). 앱이 닫힐 때 다른 sidecar처럼 끝난다.
pub(crate) fn start_group_schedule(app: &AppHandle) -> Result<(Receiver<CommandEvent>, CommandChild, SidecarSlot), String> {
    spawn_tracked(sidecar_command(app, "group-schedule")?)
}

/// 분석 하나를 sidecar로 실행한다. `operation_id`는 취소 목록 key(묶음의 질문은 `group_member_key`), `progress`는 창에 알릴 곳이다.
pub(crate) async fn analyze(
    app: AppHandle,
    mut request: Value,
    operation_id: String,
    progress: ProgressLabel,
    cancellation: &AnalysisCancellationRegistry,
) -> Result<SidecarAnalysisOutcome, SidecarAnalysisFailure> {
    // 질문 요청(일반·정정·되묻기, 묶음의 질문과 그 다시 시도)을 보내는 유일한 곳: 모델 없는 요청은 보내지 않는다.
    require_question_model(&request)?;
    // ChatGPT 플랜 연결이면 보내기 직전에 access token을 붙인다(필요하면 먼저 갱신).
    #[cfg(target_os = "windows")]
    crate::chatgpt::attach_plan_token(&app, &mut request).await?;
    let mut request_bytes = serde_json::to_vec(&request)
        .map_err(|_| "Unable to prepare the analysis request.".to_string())?;
    zeroize_secret_fields(&mut request);
    let events = app.clone();
    let command = match sidecar_command(&app, "analyze") {
        Ok(command) => command,
        Err(error) => {
            request_bytes.fill(0);
            return Err(error.into());
        }
    };
    let (mut receiver, mut child, _slot) = match spawn_tracked(command) {
        Ok(started) => started,
        Err(error) => {
            request_bytes.fill(0);
            return Err(error.into());
        }
    };
    request_bytes.push(b'\n');
    let write_result = child.write(&request_bytes);
    request_bytes.fill(0);
    write_result.map_err(|_| "Unable to send the analysis request to the sidecar.".to_string())?;
    if let Err(error) = cancellation.register(&operation_id, child) {
        cancellation.discard(&operation_id);
        return Err(error.into());
    }
    let backstop = analysis_backstop();
    let timed_out = stop_after(&app, &operation_id, backstop);

    let mut stdout = Vec::new();
    let mut terminated_successfully = false;
    while let Some(event) = receiver.recv().await {
        match event {
            CommandEvent::Stdout(bytes) => stdout.extend_from_slice(&bytes),
            CommandEvent::Terminated(status) => terminated_successfully = status.code == Some(0),
            // Python 경계는 구조화된 사용자 안전 오류를 stdout으로 돌려줘야 한다.
            // stderr에는 경로가 들어 있을 수 있으므로 고정된 진행 줄만 읽는다.
            CommandEvent::Stderr(line) => {
                if let Some(stage) = progress_stage(&line) {
                    // 진행 보고는 최선 노력이다. 닫힌 창이 분석을 실패시키지 않는다.
                    let _ = events.emit(
                        ANALYSIS_PROGRESS_EVENT,
                        AnalysisProgressEvent { operation_id: progress.operation_id.clone(), stage, question_index: progress.question_index },
                    );
                }
            }
            CommandEvent::Error(_) => {}
            _ => {}
        }
    }
    cancellation.complete(&operation_id);
    if timed_out.load(Ordering::SeqCst) {
        // 답이 오지 않았으므로 남길 사용량이 없다. 기록에는 여전히 실행 시간이 남는다.
        return Err(SidecarAnalysisFailure {
            message: ANALYSIS_OVERRUN.to_string(),
            planning: Some(serde_json::json!({ "stageSeconds": { "TOTAL": backstop.as_secs() } })),
        });
    }
    if !terminated_successfully {
        return Err("The analysis sidecar could not complete the request.".to_string().into());
    }
    if let Ok(failure) = serde_json::from_slice::<SidecarFailureResponse>(&stdout) {
        let message = if failure.error.code == "ANALYSIS_REJECTED" {
            failure.error.message
        } else {
            "The analysis sidecar rejected the request.".to_string()
        };
        #[cfg(target_os = "windows")]
        crate::chatgpt::note_sidecar_failure(&app, &message);
        return Err(SidecarAnalysisFailure { message, planning: failure.planning });
    }
    if let Ok(split) = serde_json::from_slice::<SidecarSplitResponse>(&stdout) {
        return Ok(SidecarAnalysisOutcome::Split { split: split.request_split, planning: split.planning });
    }
    serde_json::from_slice(&stdout)
        .map(|response| SidecarAnalysisOutcome::Answer(Box::new(response)))
        .map_err(|_| "The analysis sidecar returned an invalid analysis result.".to_string().into())
}

pub(crate) async fn analysis_page(
    app: AppHandle,
    request: Value,
) -> Result<AnalysisResultRecord, String> {
    analysis_page_with_periods(app, request).await.map(|page| page.result)
}

/// `analysis_page`와 같고, 대시보드 새로고침이 다시 계산한 기간도 함께 돌려준다.
pub(crate) async fn analysis_page_with_periods(
    app: AppHandle,
    request: Value,
) -> Result<AnalysisPage, String> {
    let request = serde_json::to_vec(&request)
        .map_err(|_| "Unable to prepare the analysis result page request.".to_string())?;
    let command = sidecar_command(&app, "analysis-page")?;
    let (mut receiver, mut child, _slot) = spawn_tracked(command)?;
    child
        .write(&[request, b"\n".to_vec()].concat())
        .map_err(|_| {
            "Unable to send the analysis result page request to the sidecar.".to_string()
        })?;

    let mut stdout = Vec::new();
    let mut terminated_successfully = false;
    while let Some(event) = receiver.recv().await {
        match event {
            CommandEvent::Stdout(bytes) => stdout.extend_from_slice(&bytes),
            CommandEvent::Terminated(status) => terminated_successfully = status.code == Some(0),
            CommandEvent::Stderr(_) | CommandEvent::Error(_) => {}
            _ => {}
        }
    }
    if !terminated_successfully {
        return Err("The analysis sidecar could not load this result page.".to_string());
    }
    if let Ok(failure) = serde_json::from_slice::<SidecarFailureResponse>(&stdout) {
        if failure.error.code == "ANALYSIS_REJECTED" {
            return Err(failure.error.message);
        }
        return Err("The analysis sidecar rejected this result page request.".to_string());
    }
    serde_json::from_slice::<SidecarAnalysisPageResponse>(&stdout)
        .map(SidecarAnalysisPageResponse::into_page)
        .map_err(|_| "The analysis sidecar returned an invalid analysis result page.".to_string())
}

/// Python을 거치는 backend 전용 메타데이터 관계 발견/확인.
pub(crate) async fn relationships(
    app: AppHandle,
    request: Value,
) -> Result<crate::RelationshipsResponse, String> {
    let request = serde_json::to_vec(&request)
        .map_err(|_| "Unable to prepare relationship request.".to_string())?;
    let command = sidecar_command(&app, "relationships")?;
    let (mut receiver, mut child, _slot) = spawn_tracked(command)?;
    child
        .write(&[request, b"\n".to_vec()].concat())
        .map_err(|_| "Unable to send relationship request.".to_string())?;
    let mut stdout = Vec::new();
    let mut successful = false;
    while let Some(event) = receiver.recv().await {
        match event {
            CommandEvent::Stdout(bytes) => {
                if stdout.len() + bytes.len() > 2 * 1024 * 1024 {
                    let _ = child.kill();
                    return Err("Relationship response exceeds its size limit.".to_string());
                }
                stdout.extend_from_slice(&bytes);
            }
            CommandEvent::Terminated(status) => successful = status.code == Some(0),
            _ => {}
        }
    }
    if !successful {
        return Err("The relationship request could not complete.".to_string());
    }
    if let Ok(failure) = serde_json::from_slice::<SidecarFailureResponse>(&stdout) {
        return Err(failure.error.message);
    }
    serde_json::from_slice(&stdout)
        .map_err(|_| "The sidecar returned an invalid relationship response.".to_string())
}

pub(crate) async fn database_test(
    app: AppHandle,
    request: Value,
) -> Result<crate::DirectDatabaseTestResult, String> {
    let response = database_request(app, "database-test", request, 64 * 1024).await?;
    serde_json::from_value(response)
        .map_err(|_| "The sidecar returned an invalid database test response.".to_string())
}

/// MongoDB 연결 확인(`nosql-test`): 서버 버전, 이 계정의 쓰기 권한, 컬렉션 수.
pub(crate) async fn nosql_test(app: AppHandle, request: Value) -> Result<crate::NosqlTestResult, String> {
    let response = database_request(app, "nosql-test", request, 64 * 1024).await?;
    serde_json::from_value(response).map_err(|_| "The sidecar returned an invalid MongoDB test response.".to_string())
}

/// MongoDB 컬렉션 목록, 또는 요청의 `collections`를 표본으로 읽은 구조(`nosql-discover`).
pub(crate) async fn nosql_discover(app: AppHandle, request: Value) -> Result<crate::NosqlDiscovery, String> {
    let response = database_request(app, "nosql-discover", request, 8 * 1024 * 1024).await?;
    serde_json::from_value(response).map_err(|_| "The sidecar returned invalid MongoDB metadata.".to_string())
}

pub(crate) async fn database_discover(
    app: AppHandle,
    request: Value,
) -> Result<crate::contracts::DirectDatabaseDiscovery, String> {
    let response = database_request(app, "database-discover", request, 8 * 1024 * 1024).await?;
    serde_json::from_value(response)
        .map_err(|_| "The sidecar returned invalid database metadata.".to_string())
}

pub(crate) async fn database_preview(
    app: AppHandle,
    request: Value,
) -> Result<crate::data_source::DataPreview, String> {
    let response = database_request(app, "database-preview", request, 8 * 1024 * 1024).await?;
    serde_json::from_value(response)
        .map_err(|_| "The sidecar returned an invalid database preview.".to_string())
}

/// Sign in with ChatGPT의 HTTP 한 단계(`chatgpt-sign-in-start` | `chatgpt-sign-in-finish` | `chatgpt-refresh` | `chatgpt-sign-out`).
/// 요청과 답이 token·code를 담으므로 보낸 요청은 지우고 stderr는 읽지 않는다. 플랜 token을 붙이는 단계를 거치지 않는다.
#[cfg(target_os = "windows")]
pub(crate) async fn chatgpt(app: AppHandle, command_name: &str, request: Value) -> Result<Value, String> {
    send_secret_request(app, command_name, "ChatGPT sign-in", request, 64 * 1024, None).await
}

/// sidecar에서 모델 목록 호출 한 번으로 등록된 OpenAI API key(또는 ChatGPT 플랜 로그인)를 확인한다.
pub(crate) async fn llm_verify(app: AppHandle, request: Value) -> Result<crate::LlmVerification, String> {
    let response = secret_request(app, "llm-verify", "GPT connection", request, 64 * 1024).await?;
    serde_json::from_value(response)
        .map_err(|_| "The sidecar returned an invalid GPT connection check.".to_string())
}

/// 대시보드 카드 하나의 새로 고침 결과(`dashboard-refresh`의 카드 줄, tests/fixtures/contracts/dashboard-refresh.json).
pub(crate) enum CardRefresh {
    Page(AnalysisPage),
    /// 원본 DB에 연결하지 못했다(같은 연결의 뒤 카드도 이것).
    ConnectionFailed,
    Failed,
    /// 카드 하나의 한도나 전체 한도를 넘었다(desktop이 정한다, `dashboard_refresh.rs`).
    TimedOut,
}

/// `dashboard-refresh` 출력 한 줄을 읽는다: 카드 줄이면 (카드 id, 결과), 끝 줄·요청 오류 줄·모르는 줄이면 None.
pub(crate) fn read_refresh_line(line: &[u8]) -> Option<(String, CardRefresh)> {
    let value: Value = serde_json::from_slice(line).ok()?;
    let id = value.get("id")?.as_str()?.to_string();
    if let Some(page) = value.get("page") {
        let page = serde_json::from_value::<SidecarAnalysisPageResponse>(page.clone()).ok()?;
        return Some((id, CardRefresh::Page(page.into_page())));
    }
    let code = value.pointer("/error/code").and_then(Value::as_str);
    Some((id, if code == Some("CONNECTION_FAILED") { CardRefresh::ConnectionFailed } else { CardRefresh::Failed }))
}

/// 대시보드 카드들을 sidecar `dashboard-refresh`로 다시 계산한다. 시간 한도와 다시 띄우기는 `dashboard_refresh::run_dashboard_refresh`가
/// 정하고, 여기서는 프로세스를 띄워 stdout을 넘긴다. 카드 id별 결과를 돌려준다. 요청의 DB 비밀번호는 끝나면 지운다.
/// stderr는 읽지 않는다(드라이버 텍스트).
pub(crate) async fn dashboard_refresh(app: AppHandle, mut cards: Vec<(String, Value)>) -> HashMap<String, CardRefresh> {
    tauri::async_runtime::spawn_blocking(move || {
        let results = crate::dashboard_refresh::run_dashboard_refresh(&cards, crate::dashboard_refresh::standard_limits(), |payload| {
            start_refresh_process(&app, payload)
        });
        for (_, request) in &mut cards {
            zeroize_secret_fields(request);
        }
        results
    })
    .await
    .unwrap_or_default()
}

/// `dashboard-refresh` 프로세스 하나를 띄운다. 요청은 별도 thread에서 stdin으로 보낸다: 프로세스가 읽지 않아 쓰기가 막혀도
/// 카드 한도가 그 시간까지 센다(한도가 지나면 프로세스를 멈추고, 그러면 쓰기도 끝난다).
fn start_refresh_process(app: &AppHandle, payload: &[u8]) -> Result<crate::dashboard_refresh::RefreshProcess, String> {
    let command = sidecar_command(app, "dashboard-refresh")?;
    let (mut receiver, mut child, slot) = spawn_tracked(command)?;
    let pid = child.pid();
    let (sender, output) = std::sync::mpsc::channel::<Vec<u8>>();
    tauri::async_runtime::spawn(async move {
        let _slot = slot;
        while let Some(event) = receiver.recv().await {
            if let CommandEvent::Stdout(bytes) = event {
                if sender.send(bytes).is_err() {
                    break;
                }
            }
        }
    });
    let mut request = payload.to_vec();
    std::thread::spawn(move || {
        if child.write(&request).is_err() {
            terminate_process(pid);
        }
        request.fill(0);
    });
    Ok(crate::dashboard_refresh::RefreshProcess { output, stop: Box::new(move || terminate_process(pid)) })
}

/// 소스 메모를 검사된 정의로 바꾼다(`understand-notes`). 요청이 API key를 담는다.
pub(crate) async fn understand_notes(app: AppHandle, request: Value) -> Result<Value, String> {
    secret_request(app, "understand-notes", "GPT connection", request, 256 * 1024).await
}

/// 초안 응답의 크기 상한. sidecar(`metadata_draft.MAX_RESPONSE_BYTES`)가 이 안으로 줄여 보낸다(공유 fixture `metadata-draft.json`).
pub(crate) const DRAFT_RESPONSE_MAX_BYTES: usize = 256 * 1024;

/// 소스의 설명 없는 컬럼에 대한 메타데이터 초안을 만든다(`draft-metadata`). 요청이 API key를 담는다.
/// 프로세스는 분석 작업 아래에서 돌므로 분석을 취소하면 멈춘다.
pub(crate) async fn draft_metadata(
    app: AppHandle,
    request: Value,
    operation_id: &str,
    cancellation: &AnalysisCancellationRegistry,
) -> Result<Value, String> {
    secret_request_with(app, "draft-metadata", "GPT connection", request, DRAFT_RESPONSE_MAX_BYTES, Some((cancellation, operation_id))).await
}

/// 대시보드 지표 빌더의 미리 보기(`metric-preview`): 정의로 코드가 쓴 질의를 채팅 답과 같은 결정적 단계로 계획·실행한다(모델 호출 없음).
/// 요청이 데이터베이스 비밀번호를 담을 수 있으므로 보낸 뒤 지운다.
pub(crate) async fn metric_preview(app: AppHandle, request: Value) -> Result<crate::MetricPreview, String> {
    let response = secret_request(app, "metric-preview", "metric preview", request, 8 * 1024 * 1024).await?;
    serde_json::from_value(response).map_err(|_| "The sidecar returned an invalid metric preview.".to_string())
}

/// 카드 편집기의 넣기 전 예상 비용(`metric-estimate`): 미리 보기와 같은 요청으로 질의를 쓰고 실행하지 않은 채 비용만 묻는다.
pub(crate) async fn metric_estimate(app: AppHandle, request: Value) -> Result<crate::MetricEstimate, String> {
    let response = secret_request(app, "metric-estimate", "metric estimate", request, 64 * 1024).await?;
    serde_json::from_value(response).map_err(|_| "The sidecar returned an invalid metric estimate.".to_string())
}

/// 이 PC에 gcloud 로그인 파일이 있는지(sidecar `cloud-local-login`, 네트워크 없음).
pub(crate) async fn cloud_local_login(app: AppHandle) -> Result<crate::LocalCloudLogin, String> {
    let response = secret_request(app, "cloud-local-login", "Google Cloud", serde_json::json!({}), 4 * 1024).await?;
    serde_json::from_value(response).map_err(|_| "The sidecar returned an invalid Google Cloud login check.".to_string())
}

/// Google Cloud 로그인 확인과 BigQuery 프로젝트 목록(sidecar `cloud-account`). 요청이 키를 담을 수 있어 보낸 뒤 지운다.
pub(crate) async fn cloud_account(app: AppHandle, request: Value) -> Result<crate::CloudAccount, String> {
    let response = secret_request(app, "cloud-account", "Google Cloud", request, 256 * 1024).await?;
    serde_json::from_value(response).map_err(|_| "The sidecar returned an invalid Google Cloud account.".to_string())
}

async fn database_request(
    app: AppHandle,
    command_name: &str,
    request: Value,
    max_response_bytes: usize,
) -> Result<Value, String> {
    secret_request(app, command_name, "database", request, max_response_bytes).await
}

/// stdin이 비밀(데이터베이스 비밀번호나 API key)을 담는 sidecar 명령 하나를 실행한다.
/// 직렬화한 요청과 비밀 필드는 보낸 뒤 0으로 지우며, 드라이버나 네트워크 텍스트에
/// 연결 세부가 들어 있을 수 있으므로 stderr는 무시한다.
async fn secret_request(
    app: AppHandle,
    command_name: &str,
    label: &str,
    request: Value,
    max_response_bytes: usize,
) -> Result<Value, String> {
    secret_request_with(app, command_name, label, request, max_response_bytes, None).await
}

/// `secret_request`. 선택적으로 분석 작업 아래 등록해서 취소하면 프로세스가 멈추게 한다.
/// ChatGPT 플랜 연결이면 보내기 직전에 access token을 붙인다.
async fn secret_request_with(
    app: AppHandle,
    command_name: &str,
    label: &str,
    mut request: Value,
    max_response_bytes: usize,
    cancellable: Option<(&AnalysisCancellationRegistry, &str)>,
) -> Result<Value, String> {
    #[cfg(target_os = "windows")]
    crate::chatgpt::attach_plan_token(&app, &mut request).await?;
    #[cfg(target_os = "windows")]
    let events = app.clone();
    let response = send_secret_request(app, command_name, label, request, max_response_bytes, cancellable).await;
    #[cfg(target_os = "windows")]
    if let Err(message) = &response {
        crate::chatgpt::note_sidecar_failure(&events, message);
    }
    response
}

async fn send_secret_request(
    app: AppHandle,
    command_name: &str,
    label: &str,
    mut request: Value,
    max_response_bytes: usize,
    cancellable: Option<(&AnalysisCancellationRegistry, &str)>,
) -> Result<Value, String> {
    let mut request_bytes = serde_json::to_vec(&request)
        .map_err(|_| format!("Unable to prepare the {label} request."))?;
    if request_bytes.len() > 1_000_000 {
        request_bytes.fill(0);
        return Err(format!("The {label} request exceeds its input size limit."));
    }
    request_bytes.push(b'\n');
    zeroize_secret_fields(&mut request);
    let command = match sidecar_command(&app, command_name) {
        Ok(command) => command,
        Err(error) => {
            request_bytes.fill(0);
            return Err(error);
        }
    };
    let (mut receiver, mut child, _slot) = match spawn_tracked(command) {
        Ok(started) => started,
        Err(error) => {
            request_bytes.fill(0);
            return Err(error);
        }
    };
    let write_result = child.write(&request_bytes);
    request_bytes.fill(0);
    write_result.map_err(|_| format!("Unable to send the {label} request to the sidecar."))?;
    // 취소 가능한 요청은 프로세스를 registry에 넘긴다(이미 취소된 작업은 즉시 멈춘다).
    let mut child = Some(child);
    if let Some((registry, operation_id)) = cancellable {
        registry.register(operation_id, child.take().expect("the child was just spawned"))?;
    }

    let mut stdout = Vec::new();
    let mut terminated_successfully = false;
    while let Some(event) = receiver.recv().await {
        match event {
            CommandEvent::Stdout(bytes) => {
                if stdout.len() + bytes.len() > max_response_bytes {
                    match (child.take(), cancellable) {
                        (Some(child), _) => {
                            let _ = child.kill();
                        }
                        (None, Some((registry, operation_id))) => registry.stop(operation_id),
                        (None, None) => {}
                    }
                    return Err(format!("The {label} response exceeds its size limit."));
                }
                stdout.extend_from_slice(&bytes);
            }
            CommandEvent::Terminated(status) => terminated_successfully = status.code == Some(0),
            // 드라이버 stderr에는 연결 문자열, host 이름, 계정 세부가 들어 있을 수 있다.
            CommandEvent::Stderr(_) | CommandEvent::Error(_) => {}
            _ => {}
        }
    }
    if !terminated_successfully {
        return Err(format!("The sidecar could not complete the {label} request."));
    }
    if let Ok(failure) = serde_json::from_slice::<SidecarFailureResponse>(&stdout) {
        return Err(failure.error.message);
    }
    serde_json::from_slice(&stdout)
        .map_err(|_| format!("The sidecar returned an invalid {label} response."))
}

pub(crate) fn zeroize_secret_fields(value: &mut Value) {
    match value {
        Value::Object(fields) => {
            for (name, child) in fields.iter_mut() {
                if ["password", "apiKey", "credential", "accessToken", "refreshToken", "codeVerifier"]
                    .iter()
                    .any(|secret| name.eq_ignore_ascii_case(secret))
                {
                    if let Value::String(secret) = child {
                        unsafe { secret.as_mut_vec().fill(0) };
                        secret.clear();
                    }
                } else {
                    zeroize_secret_fields(child);
                }
            }
        }
        Value::Array(items) => items.iter_mut().for_each(zeroize_secret_fields),
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::{require_question_model, sidecar_executable, zeroize_secret_fields, NO_ANALYSIS_MODEL, SIDECAR_EXECUTABLE, SIDECAR_FOLDER};

    #[test]
    fn a_question_request_without_a_model_is_not_sent() {
        for request in [serde_json::json!({"requestText": "October revenue"}), serde_json::json!({"requestText": "October revenue", "llm": null})] {
            assert_eq!(require_question_model(&request), Err(NO_ANALYSIS_MODEL.to_string()), "{request}");
        }
        let planned = serde_json::json!({"requestText": "October revenue", "llm": {"provider": "OPENAI", "model": "gpt-6.1-sol"}});
        assert_eq!(require_question_model(&planned), Ok(()));
    }

    /// 빌드 스크립트의 출력 폴더, 번들 리소스, 앱이 시작하는 경로가
    /// 같은 폴더 빌드를 가리켜야 패키징된 앱이 sidecar를 찾을 수 있다.
    #[test]
    fn the_folder_built_sidecar_is_bundled_and_started_from_the_resource_folder() {
        let config: serde_json::Value = serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        let bundle = &config["bundle"];
        assert!(bundle.get("externalBin").is_none(), "no single-file sidecar is bundled");
        assert_eq!(bundle["resources"][format!("sidecar/{SIDECAR_FOLDER}/")], format!("{SIDECAR_FOLDER}/"));

        let build = include_str!("../../scripts/build-sidecar.ps1");
        assert!(build.contains("--onedir") && !build.contains("--onefile"), "a folder build starts without unpacking");
        assert!(build.contains(r#"$targetRoot = Join-Path $projectRoot "src-tauri\sidecar""#));
        assert!(build.contains("Remove-Item -LiteralPath $targetFolder -Recurse -Force"), "an older folder is replaced, not merged");
        assert!(build.contains(&format!("$sidecarName = \"{SIDECAR_FOLDER}\"")));

        let resources = std::path::Path::new("C:/Program Files/AIDA");
        assert_eq!(sidecar_executable(resources), resources.join(SIDECAR_FOLDER).join(SIDECAR_EXECUTABLE));

        let capabilities = include_str!("../capabilities/default.json");
        assert!(!capabilities.contains("shell:allow-spawn"), "the window itself starts no process");
    }

    #[test]
    fn database_passwords_and_the_gpt_api_key_are_cleared_after_sending() {
        let mut request = serde_json::json!({
            "requestText": "q",
            "llm": {"provider": "OPENAI", "model": "gpt-6.1-sol", "apiKey": "sk-fixture-not-a-real-key-0000ab12"},
            "sources": [{"execution": {"password": "db-secret", "dsn": "Kept"}}],
        });
        zeroize_secret_fields(&mut request);
        assert_eq!(request["llm"]["apiKey"], "");
        // ChatGPT 플랜 token과 로그인 비밀도 같다(tests/fixtures/contracts/chatgpt-plan.json).
        let plan: serde_json::Value = serde_json::from_str(include_str!("../../tests/fixtures/contracts/chatgpt-plan.json")).unwrap();
        let mut sent = serde_json::json!({"llm": plan["analysisRequestLlm"], "finish": plan["signInFinishRequest"], "refresh": plan["refreshRequest"]});
        zeroize_secret_fields(&mut sent);
        assert_eq!((&sent["llm"]["accessToken"], &sent["llm"]["model"]), (&serde_json::json!(""), &serde_json::json!("gpt-6.1-sol")));
        assert_eq!((&sent["finish"]["codeVerifier"], &sent["refresh"]["refreshToken"]), (&serde_json::json!(""), &serde_json::json!("")));
        assert_eq!(request["llm"]["model"], "gpt-6.1-sol");
        assert_eq!(request["sources"][0]["execution"]["password"], "");
        assert_eq!(request["sources"][0]["execution"]["dsn"], "Kept");
    }

    #[test]
    fn a_failure_response_keeps_the_gpt_usage_of_the_failed_run() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!("../../tests/fixtures/contracts/llm-connection.json")).unwrap();
        let failure: super::SidecarFailureResponse = serde_json::from_value(fixture["failureWithPlanning"].clone()).unwrap();
        assert_eq!(failure.error.code, "ANALYSIS_REJECTED");
        assert_eq!(failure.planning.unwrap()["usage"]["attempts"], 2);
        let plain: super::SidecarFailureResponse =
            serde_json::from_value(serde_json::json!({"error": {"code": "ANALYSIS_REJECTED", "message": "m"}})).unwrap();
        assert!(plain.planning.is_none(), "failures without GPT stay readable");
    }
}

#[cfg(test)]
mod page_response_tests {
    use super::SidecarAnalysisPageResponse;

    /// `tests/fixtures/contracts/dashboard-refresh.json`: 카드 줄은 결과·연결 실패·그 밖의 실패로 읽고, 끝 줄과 요청 오류 줄은 카드가 아니다.
    #[test]
    fn dashboard_refresh_lines_follow_the_shared_contract() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../tests/fixtures/contracts/dashboard-refresh.json")).unwrap();
        let lines = fixture["lines"].as_array().unwrap();
        let read: Vec<_> = lines.iter().map(|line| super::read_refresh_line(line.to_string().as_bytes())).collect();
        match &read[0] {
            Some((id, super::CardRefresh::Page(page))) => {
                assert_eq!(id, "tile-a");
                assert_eq!(page.result.columns, vec!["city", "sales"]);
            }
            _ => panic!("the first card has a page"),
        }
        assert!(matches!(&read[1], Some((id, super::CardRefresh::ConnectionFailed)) if id == "tile-b"));
        assert!(matches!(&read[2], Some((id, super::CardRefresh::Failed)) if id == "tile-c"));
        assert!(read[3].is_none(), "the done line is not a card");
        assert!(super::read_refresh_line(fixture["rejected"].to_string().as_bytes()).is_none());
        assert!(super::read_refresh_line(b"not json").is_none());
    }

    /// `tests/fixtures/contracts/dashboard-relative-plan.json`: 대시보드 새로고침 응답은 다시 계산한 기간을 함께 싣는다.
    #[test]
    fn a_refresh_response_carries_the_recomputed_periods_and_a_page_response_has_none() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../tests/fixtures/contracts/dashboard-relative-plan.json")).unwrap();
        let refreshed: SidecarAnalysisPageResponse = serde_json::from_value(fixture["refreshResponse"].clone()).unwrap();
        let periods = refreshed.applied_periods.unwrap();
        assert_eq!(serde_json::to_value(&periods).unwrap(), fixture["refreshResponse"]["appliedPeriods"]);
        let page: SidecarAnalysisPageResponse =
            serde_json::from_value(serde_json::json!({"result": fixture["refreshResponse"]["result"].clone()})).unwrap();
        assert!(page.applied_periods.is_none());
    }

    /// `tests/fixtures/contracts/dashboard-card-refresh.json`(6차 평가 S6-02): 새로고침 응답의 카드 재구성 행이 카드의 결과가 된다.
    #[test]
    fn card_rows_of_a_refresh_replace_the_table_page_and_an_old_response_keeps_the_page() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../tests/fixtures/contracts/dashboard-card-refresh.json")).unwrap();
        let response: SidecarAnalysisPageResponse = serde_json::from_value(fixture["response"].clone()).unwrap();
        let page = response.into_page();
        assert_eq!(serde_json::Value::Array(page.result.rows.clone()), fixture["response"]["chartRows"]);
        assert_eq!((page.result.truncated, page.result.row_count, page.result.row_limit), (false, 3, 3));
        let display = page.display.as_ref().unwrap();
        assert_eq!(serde_json::to_value(&display.field_meanings).unwrap(), fixture["response"]["fieldMeanings"], "the new result's meanings reach the card");
        assert_eq!(serde_json::to_value(display.units.as_ref().unwrap()).unwrap(), fixture["response"]["units"], "and its units");

        let mut cut = fixture["response"].clone();
        cut["chartRowsTruncated"] = serde_json::json!(true);
        let page = serde_json::from_value::<SidecarAnalysisPageResponse>(cut).unwrap().into_page();
        assert_eq!((page.result.truncated, page.result.row_count), (true, 0), "a cut card does not claim a total");

        let old: SidecarAnalysisPageResponse =
            serde_json::from_value(serde_json::json!({"result": fixture["response"]["result"].clone()})).unwrap();
        let old = old.into_page();
        assert!(old.display.is_none(), "an older sidecar sends no meanings");
        assert_eq!(serde_json::Value::Array(old.result.rows), fixture["response"]["result"]["rows"], "an older sidecar's page is used as before");
    }
}

#[cfg(test)]
mod progress_tests {
    use super::{progress_stage, AnalysisProgressEvent, MAX_PROGRESS_LINE_BYTES, PROGRESS_PREFIX, PROGRESS_STAGES};

    fn fixture() -> serde_json::Value {
        serde_json::from_str(include_str!("../../tests/fixtures/contracts/analysis-progress.json")).unwrap()
    }

    #[test]
    fn only_fixed_progress_lines_name_a_stage() {
        let fixture = fixture();
        assert_eq!(fixture["prefix"], PROGRESS_PREFIX);
        assert_eq!(fixture["stages"], serde_json::json!(PROGRESS_STAGES));
        for case in fixture["events"].as_array().unwrap() {
            let event = case["event"].as_str().unwrap();
            assert_eq!(progress_stage(event.as_bytes()), case["stage"].as_str(), "{event:?}");
        }
    }

    /// shell plugin이 줄 모드에서 하는 방식대로 stderr stream을 나눈다(같은 Tauri reader).
    fn events_from(stream: &[u8]) -> Vec<Vec<u8>> {
        let mut reader = std::io::BufReader::new(stream);
        let mut events = Vec::new();
        loop {
            let mut line = Vec::new();
            if tauri::utils::io::read_line(&mut reader, &mut line).unwrap() == 0 {
                return events;
            }
            events.push(line);
        }
    }

    #[test]
    fn a_stage_after_other_or_overlong_stderr_lines_is_still_read() {
        let mut stream = Vec::new();
        stream.extend_from_slice(b"AIDA_PROGRESS PLANNING\r\n");
        stream.extend_from_slice(b"Traceback (most recent call last): C:\\Users\\someone\\orders.csv\r\n");
        stream.extend_from_slice(&vec![b'x'; MAX_PROGRESS_LINE_BYTES * 4]);
        stream.extend_from_slice(b"\nAIDA_PROGRESS AGGREGATING\r\n");
        stream.extend_from_slice(b"AIDA_PROGRESS WRITING_QUERY\n");
        stream.extend_from_slice(b"AIDA_PROGRESS CHARTING");
        let stages: Vec<_> = events_from(&stream).iter().filter_map(|event| progress_stage(event)).collect();
        assert_eq!(stages, vec!["PLANNING", "AGGREGATING", "WRITING_QUERY"], "the final tail without a line end is not a stage");
    }

    #[test]
    fn each_event_is_judged_alone() {
        // 접두어처럼 보이는 조각과 그 줄의 나머지를 별도 event로.
        assert_eq!(progress_stage(b"AIDA_PROGRESS PLANNING"), None, "no line end: not a complete line");
        assert_eq!(progress_stage(b" extra\n"), None);
        // 줄 끝이 없는 일반 stderr가 다음 줄로 새지 않는다.
        assert_eq!(progress_stage(b"warning: something"), None);
        assert_eq!(progress_stage(b"AIDA_PROGRESS CHARTING\n"), Some("CHARTING"));
        // 단독 CR 줄 끝, 그리고 나뉜 CRLF가 남길 수 있는 빈 event.
        assert_eq!(progress_stage(b"AIDA_PROGRESS PLANNING\r"), Some("PLANNING"));
        assert_eq!(progress_stage(b"\n"), None);
        let mut long = b"AIDA_PROGRESS PLANNING".to_vec();
        long.extend(vec![b' '; MAX_PROGRESS_LINE_BYTES]);
        long.push(b'\n');
        assert_eq!(progress_stage(&long), None);
    }

    #[test]
    fn the_event_matches_the_shared_contract() {
        let event = AnalysisProgressEvent { operation_id: "analysis-1".to_string(), stage: "AGGREGATING", question_index: None };
        assert_eq!(serde_json::to_value(event).unwrap(), fixture()["event"]);
    }

    /// 한 메시지의 여러 질문: 질문 번호가 붙은 진행 event(`analysis-request-group.json`의 `progressEvent`).
    #[test]
    fn a_group_question_s_event_carries_its_index() {
        let group: serde_json::Value =
            serde_json::from_str(include_str!("../../tests/fixtures/contracts/analysis-request-group.json")).unwrap();
        let event = AnalysisProgressEvent { operation_id: "analysis-1".to_string(), stage: "AGGREGATING", question_index: Some(1) };
        assert_eq!(serde_json::to_value(event).unwrap(), group["progressEvent"]);
    }
}

#[cfg(test)]
mod request_split_tests {
    use super::{group_member_key, operation_of, SidecarSplitResponse};

    fn fixture() -> serde_json::Value {
        serde_json::from_str(include_str!("../../tests/fixtures/contracts/analysis-request-group.json")).unwrap()
    }

    /// sidecar가 쓴 나눈 질문들(`split`)을 읽는다: 질문, 기대는 앞 질문(0부터), 대시보드 묶음, 읽은 호출의 사용량.
    #[test]
    fn the_split_response_reads_from_the_shared_fixture() {
        let response: SidecarSplitResponse = serde_json::from_value(fixture()["split"].clone()).unwrap();
        let split = response.request_split;
        assert_eq!(split.questions.len(), 3);
        assert_eq!(split.questions[2].depends_on, vec![0]);
        assert_eq!(split.questions[0].dashboard.as_deref(), Some("A"));
        assert_eq!(split.questions[2].dashboard, None);
        assert_eq!((split.dashboards[0].key.as_str(), split.dashboards[0].name.as_deref()), ("A", Some("출고 현황")));
        assert_eq!(response.planning.unwrap()["usage"]["calls"], 1);
    }

    /// 계산한 결과는 나눈 질문으로 읽히지 않는다(`requestSplit`이 없으면 지금의 결과다).
    #[test]
    fn an_answer_is_not_read_as_a_split() {
        let answer = serde_json::json!({"result": {"rows": []}, "planning": {"usage": {"calls": 1}}});
        assert!(serde_json::from_value::<SidecarSplitResponse>(answer).is_err());
    }

    #[test]
    fn a_group_question_s_key_belongs_to_its_operation() {
        let key = group_member_key("analysis-1", 4);
        assert_eq!(key, "analysis-1#4");
        assert_eq!(operation_of(&key), "analysis-1");
        assert_eq!(operation_of("analysis-1"), "analysis-1");
    }
}

#[cfg(test)]
mod overrun_tests {
    use super::{analysis_backstop, AnalysisCancellationRegistry, ANALYSIS_BACKSTOP};
    use std::sync::atomic::{AtomicBool, Ordering};

    /// 이미 끝난 실행(등록된 프로세스 없음)은 backstop이 멈춘 것으로 보고하지 않는다.
    #[test]
    fn a_finished_run_is_not_reported_as_stopped() {
        let registry = AnalysisCancellationRegistry::default();
        let stopped = AtomicBool::new(false);
        registry.stop_overrun("finished-run", &stopped);
        assert!(!stopped.load(Ordering::SeqCst));
    }

    /// backstop은 실행의 사용량과 함께 답하는 sidecar 자신의 5분 마감 뒤에 온다. 격리
    /// 점검에서는 줄이기만 할 수 있다.
    #[test]
    fn the_backstop_follows_the_sidecar_deadline() {
        assert!(ANALYSIS_BACKSTOP.as_secs() > 300);
        for (value, expected) in [("3", 3), ("900", ANALYSIS_BACKSTOP.as_secs()), ("0", ANALYSIS_BACKSTOP.as_secs()), ("x", ANALYSIS_BACKSTOP.as_secs())] {
            std::env::set_var("AIDA_ANALYSIS_BACKSTOP_SECONDS", value);
            assert_eq!(analysis_backstop().as_secs(), expected, "{value}");
        }
        std::env::remove_var("AIDA_ANALYSIS_BACKSTOP_SECONDS");
        assert_eq!(analysis_backstop(), ANALYSIS_BACKSTOP);
    }
}
