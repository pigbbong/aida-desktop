//! 한 메시지의 여러 질문(2026-12-02): sidecar가 메시지를 읽어 따로 계산할 질문이 둘 이상이라고 돌려주면(`requestSplit`),
//! 질문마다 지금의 분석을 따로 실행하고 저장한다.
//!
//! 무엇을 언제 시작할지(동시 실행 수, 앞 질문의 답을 기다림, 그 답이 실패하면 계산하지 않음, 취소되면 기다리던 질문을 끝냄)는
//! sidecar `group-schedule`(`scripts/group_schedule.py`)이 정한다. 여기서는 그 프로세스와 줄 단위 JSON으로
//! 주고받으며, 시작하라는 질문마다 `analyze` sidecar를 띄우고(프로세스 추적·취소·시간 상한), 답을 저장하고, 저장한 결과를
//! 알려 준다. 진행은 `analysis-group` event로 창에 알린다(QUEUED, RUNNING, SAVED, FAILED, CANCELED). 모든 질문을 마치면
//! 대시보드 묶음(`dashboards`)마다 저장된 결과를 질문 순서대로 만들기 제안(`planning.dashboardOffer`)으로 남긴다(대시보드는 화면에서 만든다).
//! 실패한 질문 하나를 다시 계산할 때도 같은 스케줄러를 거쳐, 앞 질문의 저장된 답이 있는지 같은 기준으로 확인한다.
//! 계약 fixture: `analysis-group-schedule.json`(주고받는 줄), `analysis-request-group.json`(event).

use crate::sidecar::{self, AnalysisCancellationRegistry, ProgressLabel, SidecarAnalysisOutcome, SidecarRequestSplit, SplitDashboard};
use crate::workspace_store::AppDatabase;
use crate::AnalysisRequestGroup;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::time::{Duration, Instant};
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_shell::process::{CommandChild, CommandEvent};

/// 묶음의 질문마다 진행을 알리는 event(계약 fixture `analysis-request-group.json`의 `groupEvent`).
pub(crate) const ANALYSIS_GROUP_EVENT: &str = "analysis-group";
/// 계산 중인 질문이 없는데 스케줄러가 이만큼 아무 줄도 쓰지 않으면 멈춘 것으로 보고 끝낸다.
const SCHEDULE_IDLE_LIMIT: Duration = Duration::from_secs(60);
const SCHEDULE_TICK: Duration = Duration::from_secs(5);
const SCHEDULE_FAILED: &str = "The analysis sidecar could not complete the request.";

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct AnalysisGroupEvent {
    pub operation_id: String,
    pub group_id: String,
    pub index: usize,
    pub total: usize,
    pub question: String,
    pub status: &'static str,
    /// 이 질문이 기대는 앞 질문 번호(0부터). 화면이 실패한 질문 하나를 다시 계산할 때 같은 묶음 정보로 보낸다.
    pub depends_on: Vec<usize>,
    /// 질문 수 상한을 넘어 계산하지 않은 질문들(묶음 전체에 같다).
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub skipped: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub run_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// 스케줄러가 계산하기로 한 질문 하나(`PLAN`).
#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct PlannedQuestion {
    pub index: usize,
    pub question: String,
    #[serde(default)]
    pub depends_on: Vec<usize>,
}

/// 스케줄러가 쓰는 지시 한 줄(`analysis-group-schedule.json`의 sidecar 쪽 줄).
#[derive(Clone, Debug, Deserialize, PartialEq)]
#[serde(tag = "type", rename_all = "UPPERCASE")]
pub(crate) enum ScheduleCommand {
    Plan {
        total: usize,
        #[serde(default)]
        skipped: Vec<String>,
        questions: Vec<PlannedQuestion>,
    },
    Start {
        index: usize,
        #[serde(rename = "requestGroup")]
        request_group: AnalysisRequestGroup,
        #[serde(rename = "previousTurns", default)]
        previous_turns: Option<Vec<Value>>,
    },
    End {
        index: usize,
        status: String,
        #[serde(default)]
        error: Option<String>,
    },
    Done,
}

/// 스케줄러의 한 줄을 읽는다. 오류 줄(`{"error": ...}`)이면 그 사용자용 문장, 모르는 줄이면 고정 문장.
pub(crate) fn schedule_command(line: &[u8]) -> Result<ScheduleCommand, String> {
    let value: Value = serde_json::from_slice(line).map_err(|_| SCHEDULE_FAILED.to_string())?;
    if let Some(message) = value["error"]["message"].as_str() {
        return Err(message.to_string());
    }
    serde_json::from_value(value).map_err(|_| SCHEDULE_FAILED.to_string())
}

/// 질문 하나의 결과를 스케줄러에 알리는 줄: 저장(그 답의 이전 대화 항목), 취소, 실패.
pub(crate) fn schedule_result(index: usize, outcome: &Result<Value, String>) -> Value {
    match outcome {
        Ok(turn) => json!({"type": "SAVED", "index": index, "turn": turn}),
        Err(error) if error == sidecar::ANALYSIS_CANCELED => json!({"type": "CANCELED", "index": index}),
        Err(_) => json!({"type": "FAILED", "index": index}),
    }
}

/// 처음 실행의 첫 줄: 나눈 질문 전부(번호는 순서대로, 상한과 기대는 질문 정리는 스케줄러가 한다).
pub(crate) fn first_run_request(group_id: &str, message: &str, split: &SidecarRequestSplit) -> Value {
    let questions: Vec<Value> = split.questions.iter().map(|item| json!({"question": item.question, "dependsOn": item.depends_on})).collect();
    json!({"groupId": group_id, "text": message, "questions": questions, "skipped": split.skipped, "answers": []})
}

/// 다시 계산의 첫 줄: 그 질문 하나와, 저장돼 있는 앞 질문의 답(번호와 함께). 빠진 답은 스케줄러가 보고 계산하지 않는다.
pub(crate) fn retry_request(group: &AnalysisRequestGroup, question: &str, answers: Vec<(usize, Value)>) -> Value {
    let answers: Vec<Value> = answers.into_iter().map(|(index, turn)| json!({"index": index, "turn": turn})).collect();
    json!({
        "groupId": group.id, "text": group.text, "total": group.total, "skipped": group.skipped,
        "questions": [{"index": group.index, "question": question, "dependsOn": group.depends_on}],
        "answers": answers,
    })
}

/// 나눈 질문 하나의 sidecar 요청: 그 질문으로 만든 지금의 요청에 묶음 정보를 싣고, 스케줄러가 앞 질문의 답을 주면 그것을 이전 대화로 싣는다.
pub(crate) fn member_request(
    database: &AppDatabase,
    tab_id: &str,
    question: &str,
    group: &AnalysisRequestGroup,
    previous_turns: Option<Vec<Value>>,
) -> Result<Value, String> {
    let group = group.validated()?;
    let mut request = database.analysis_request_with_clarification(tab_id.to_string(), question.to_string(), None)?;
    request["requestGroup"] = serde_json::to_value(&group).map_err(|_| "Unable to prepare the analysis request.".to_string())?;
    if let Some(turns) = previous_turns {
        request["previousTurns"] = Value::Array(turns);
    }
    Ok(request)
}

/// 나눈 질문 하나를 실행하고 저장한다. 저장한 실행 id, 또는 사용자용 오류(취소면 `ANALYSIS_CANCELED`).
async fn run_member(
    app: &AppHandle,
    tab_id: &str,
    operation_id: &str,
    question: &str,
    group: &AnalysisRequestGroup,
    previous_turns: Option<Vec<Value>>,
) -> Result<String, String> {
    let database = app.state::<AppDatabase>();
    let cancellation = app.state::<AnalysisCancellationRegistry>();
    let request = member_request(&database, tab_id, question, group, previous_turns)?;
    let key = sidecar::group_member_key(operation_id, group.index);
    let progress = ProgressLabel { operation_id: operation_id.to_string(), question_index: Some(group.index) };
    match sidecar::analyze(app.clone(), request, key.clone(), progress, &cancellation).await {
        Ok(SidecarAnalysisOutcome::Answer(response)) => {
            if cancellation.is_canceled(operation_id) {
                return Err(sidecar::ANALYSIS_CANCELED.to_string());
            }
            database.insert_analysis_run(tab_id.to_string(), question.to_string(), *response)
        }
        Ok(SidecarAnalysisOutcome::Split { .. }) => Err("The analysis sidecar returned an invalid analysis result.".to_string()),
        Err(failure) => {
            cancellation.discard(&key);
            let error = if cancellation.is_canceled(operation_id) { sidecar::ANALYSIS_CANCELED.to_string() } else { failure.message };
            if let Some(planning) = failure.planning.as_ref() {
                // 실패한 질문의 모델 사용량도 남긴다. 장부 쓰기 오류가 분석 오류를 대신하지 않는다.
                let _ = database.record_failed_run(tab_id, planning, &error);
            }
            Err(error)
        }
    }
}

/// 스케줄러와 주고받은 결과: 계산하기로 한 질문들과 질문마다 저장한 실행 id 또는 오류(취소면 `ANALYSIS_CANCELED`).
struct ScheduleOutcome {
    questions: Vec<PlannedQuestion>,
    results: BTreeMap<usize, Result<String, String>>,
}

enum Incoming {
    Line(Vec<u8>),
    Ended,
    Member(usize, Result<String, String>),
    Tick,
}

fn tell(child: &mut Option<CommandChild>, message: &Value) -> bool {
    let Some(child) = child.as_mut() else { return false };
    let Ok(mut bytes) = serde_json::to_vec(message) else { return false };
    bytes.push(b'\n');
    child.write(&bytes).is_ok()
}

/// 스케줄러를 띄워 첫 줄을 주고, 그 지시대로 질문을 실행·저장하며 결과를 알린다. `emit`이면 질문마다 창에 event를 보낸다.
/// 스케줄러가 오류를 쓰거나 끝나 버리거나 멈추면 실행 중인 질문은 마치게 두고, 결과가 없는 질문은 실패로 둔다.
async fn run_schedule(app: &AppHandle, tab_id: &str, operation_id: &str, group_id: &str, request: Value, emit: bool) -> Result<ScheduleOutcome, String> {
    let (mut events, child, _slot) = sidecar::start_group_schedule(app)?;
    let mut child = Some(child);
    let (sender, mut receiver) = tauri::async_runtime::channel::<Incoming>(64);
    {
        let sender = sender.clone();
        tauri::async_runtime::spawn(async move {
            let mut buffer = Vec::new();
            while let Some(event) = events.recv().await {
                match event {
                    CommandEvent::Stdout(bytes) => {
                        buffer.extend_from_slice(&bytes);
                        while let Some(end) = buffer.iter().position(|byte| *byte == b'\n') {
                            let line: Vec<u8> = buffer.drain(..=end).collect();
                            let _ = sender.send(Incoming::Line(line)).await;
                        }
                    }
                    CommandEvent::Terminated(_) => break,
                    _ => {}
                }
            }
            if buffer.iter().any(|byte| !byte.is_ascii_whitespace()) {
                let _ = sender.send(Incoming::Line(buffer)).await;
            }
            let _ = sender.send(Incoming::Ended).await;
        });
    }
    {
        let sender = sender.clone();
        std::thread::spawn(move || loop {
            std::thread::sleep(SCHEDULE_TICK);
            if sender.blocking_send(Incoming::Tick).is_err() {
                break;
            }
        });
    }
    let mut gone = !tell(&mut child, &request);
    let mut failure: Option<String> = gone.then(|| SCHEDULE_FAILED.to_string());
    let mut done = false;
    let mut cancel_sent = false;
    let mut running = 0usize;
    let mut last_line = Instant::now();
    let mut plan: Option<(usize, Vec<String>, Vec<PlannedQuestion>)> = None;
    let mut results: BTreeMap<usize, Result<String, String>> = BTreeMap::new();
    let cancellation = app.state::<AnalysisCancellationRegistry>();
    let database = app.state::<AppDatabase>();
    let send_event = |plan: &Option<(usize, Vec<String>, Vec<PlannedQuestion>)>, index: usize, status: &'static str, run_id: Option<String>, error: Option<String>| {
        let Some((total, skipped, questions)) = plan.as_ref() else { return };
        let Some(item) = questions.iter().find(|item| item.index == index) else { return };
        if emit {
            let event = AnalysisGroupEvent {
                operation_id: operation_id.to_string(),
                group_id: group_id.to_string(),
                index,
                total: *total,
                question: item.question.clone(),
                status,
                depends_on: item.depends_on.clone(),
                skipped: skipped.clone(),
                run_id,
                error,
            };
            let _ = app.emit(ANALYSIS_GROUP_EVENT, event);
        }
    };
    loop {
        if (done || gone) && running == 0 {
            break;
        }
        let Some(incoming) = receiver.recv().await else { break };
        match incoming {
            Incoming::Line(line) => {
                last_line = Instant::now();
                if done || gone {
                    continue;
                }
                let command = match schedule_command(&line) {
                    Ok(command) => command,
                    Err(error) => {
                        gone = true;
                        failure = Some(error);
                        continue;
                    }
                };
                match command {
                    ScheduleCommand::Plan { total, skipped, questions } => {
                        plan = Some((total, skipped, questions));
                        let indexes: Vec<usize> = plan.as_ref().map(|(_, _, items)| items.iter().map(|item| item.index).collect()).unwrap_or_default();
                        for index in indexes {
                            send_event(&plan, index, "QUEUED", None, None);
                        }
                    }
                    ScheduleCommand::Start { index, request_group, previous_turns } => {
                        let Some(question) = plan.as_ref().and_then(|(_, _, items)| items.iter().find(|item| item.index == index)).map(|item| item.question.clone())
                        else {
                            gone = true;
                            failure = Some(SCHEDULE_FAILED.to_string());
                            continue;
                        };
                        if cancellation.is_canceled(operation_id) {
                            // 시작 지시가 취소를 알기 전에 정해졌다: 시작하지 않고 취소로 알린다.
                            if !cancel_sent {
                                cancel_sent = tell(&mut child, &json!({"type": "CANCEL"}));
                            }
                            let outcome = Err(sidecar::ANALYSIS_CANCELED.to_string());
                            gone |= !tell(&mut child, &schedule_result(index, &outcome));
                            send_event(&plan, index, "CANCELED", None, None);
                            results.insert(index, Err(sidecar::ANALYSIS_CANCELED.to_string()));
                            continue;
                        }
                        send_event(&plan, index, "RUNNING", None, None);
                        running += 1;
                        let (app, tab_id, operation_id, sender) = (app.clone(), tab_id.to_string(), operation_id.to_string(), sender.clone());
                        tauri::async_runtime::spawn(async move {
                            let outcome = run_member(&app, &tab_id, &operation_id, &question, &request_group, previous_turns).await;
                            let _ = sender.send(Incoming::Member(index, outcome)).await;
                        });
                    }
                    ScheduleCommand::End { index, status, error } => {
                        if status == "CANCELED" {
                            send_event(&plan, index, "CANCELED", None, None);
                            results.insert(index, Err(sidecar::ANALYSIS_CANCELED.to_string()));
                        } else {
                            let error = error.unwrap_or_else(|| SCHEDULE_FAILED.to_string());
                            send_event(&plan, index, "FAILED", None, Some(error.clone()));
                            results.insert(index, Err(error));
                        }
                    }
                    ScheduleCommand::Done => done = true,
                }
            }
            Incoming::Member(index, outcome) => {
                running -= 1;
                last_line = Instant::now();
                if !done && !gone && !cancel_sent && cancellation.is_canceled(operation_id) {
                    cancel_sent = tell(&mut child, &json!({"type": "CANCEL"}));
                }
                let reported = match &outcome {
                    Ok(run_id) => {
                        send_event(&plan, index, "SAVED", Some(run_id.clone()), None);
                        // 저장한 답을 뒤 질문이 이전 대화로 읽는 항목으로 알린다(데이터베이스가 만드는 것과 같은 항목).
                        let question = plan.as_ref().and_then(|(_, _, items)| items.iter().find(|item| item.index == index)).map(|item| item.question.clone()).unwrap_or_default();
                        let turn = database
                            .group_dependency_turns(tab_id, group_id, &[index])
                            .ok()
                            .and_then(|turns| turns.into_iter().find(|(saved, _)| *saved == index).map(|(_, turn)| turn))
                            .unwrap_or_else(|| json!({"runId": run_id, "question": question}));
                        Ok(turn)
                    }
                    Err(error) if error == sidecar::ANALYSIS_CANCELED => {
                        send_event(&plan, index, "CANCELED", None, None);
                        Err(error.clone())
                    }
                    Err(error) => {
                        send_event(&plan, index, "FAILED", None, Some(error.clone()));
                        Err(error.clone())
                    }
                };
                if !done && !gone && !tell(&mut child, &schedule_result(index, &reported)) {
                    gone = true;
                    failure.get_or_insert_with(|| SCHEDULE_FAILED.to_string());
                }
                results.insert(index, outcome);
            }
            Incoming::Ended => {
                if !done {
                    gone = true;
                    failure.get_or_insert_with(|| SCHEDULE_FAILED.to_string());
                }
            }
            Incoming::Tick => {
                if !done && !gone && running == 0 && last_line.elapsed() > SCHEDULE_IDLE_LIMIT {
                    gone = true;
                    failure = Some(SCHEDULE_FAILED.to_string());
                }
            }
        }
    }
    if let Some(child) = child.take() {
        if !done {
            let _ = child.kill();
        }
    }
    let Some((_, _, questions)) = plan.clone() else {
        return Err(failure.unwrap_or_else(|| SCHEDULE_FAILED.to_string()));
    };
    let error = failure.unwrap_or_else(|| SCHEDULE_FAILED.to_string());
    for item in &questions {
        if !results.contains_key(&item.index) {
            send_event(&plan, item.index, "FAILED", None, Some(error.clone()));
            results.insert(item.index, Err(error.clone()));
        }
    }
    Ok(ScheduleOutcome { questions, results })
}

/// 나눈 질문들을 스케줄러의 지시대로 실행하고 저장한 뒤 대시보드 묶음을 넣는다. 취소됐으면 `ANALYSIS_CANCELED` 오류(저장된 질문은 남는다).
pub(crate) async fn run_group(app: AppHandle, tab_id: String, operation_id: String, message: String, split: SidecarRequestSplit) -> Result<(), String> {
    let group_id = uuid::Uuid::new_v4().to_string();
    let request = first_run_request(&group_id, &message, &split);
    let outcome = run_schedule(&app, &tab_id, &operation_id, &group_id, request, true).await;
    let cancellation = app.state::<AnalysisCancellationRegistry>();
    if cancellation.take_cancellation(&operation_id) {
        cancellation.discard(&operation_id);
        return Err(sidecar::ANALYSIS_CANCELED.to_string());
    }
    let outcome = outcome?;
    let database = app.state::<AppDatabase>();
    let workspace_id = database.workspace_of_tab(&tab_id)?;
    // 처음 실행의 번호는 나눈 질문의 순서다(스케줄러가 순서대로 매긴다).
    let saved = |index: usize| match outcome.results.get(&index) {
        Some(Ok(run_id)) => Some(run_id.clone()),
        _ => None,
    };
    for target in &split.dashboards {
        let planned: Vec<usize> = outcome.questions.iter().map(|item| item.index).collect();
        let run_ids: Vec<String> = dashboard_order(&split, target, &planned).into_iter().filter_map(saved).collect();
        if run_ids.is_empty() {
            continue;
        }
        // 대시보드는 만들지 않는다(2026-12-18): 넣을 결과들을 묶음의 마지막 답에 만들기 제안으로 남기고, 화면이 만들기 창을 연다.
        let offer = database.dashboard_offer(&workspace_id, &run_ids, target.name.as_deref(), false);
        if let Some(last) = run_ids.last() {
            let _ = database.record_dashboard_offer(last, &offer);
        }
    }
    Ok(())
}

/// 대시보드 묶음 `target`에 넣을 질문 번호의 순서: sidecar가 정한 것(질문의 대시보드 자리 순, `order`), 없으면(예전 sidecar)
/// 계산한 질문 순서. 그 묶음에 속한 질문만 남긴다(순서를 정하는 판단은 sidecar `follow_up`에 있다).
fn dashboard_order(split: &SidecarRequestSplit, target: &SplitDashboard, planned: &[usize]) -> Vec<usize> {
    let belongs = |index: &usize| split.questions.get(*index).and_then(|question| question.dashboard.as_deref()) == Some(target.key.as_str());
    let numbers = if target.order.is_empty() { planned.to_vec() } else { target.order.clone() };
    let mut seen = std::collections::BTreeSet::new();
    numbers.into_iter().filter(|index| belongs(index) && seen.insert(*index)).collect()
}

/// 실패한 질문 하나를 다시 계산한다(화면의 다시 시도): 다시 나누지 않고, 처음 실행과 같은 스케줄러가 앞 질문의 저장된 답이
/// 모두 있는지 확인한 뒤 그 질문만 계산해 같은 묶음으로 저장한다. 저장한 실행 id, 또는 사용자용 오류.
pub(crate) async fn retry_member(app: &AppHandle, tab_id: &str, operation_id: &str, question: &str, group: &AnalysisRequestGroup) -> Result<String, String> {
    let group = group.validated()?;
    let answers = app.state::<AppDatabase>().group_dependency_turns(tab_id, &group.id, &group.depends_on)?;
    let request = retry_request(&group, question, answers);
    let mut outcome = run_schedule(app, tab_id, operation_id, &group.id, request, false).await?;
    outcome.results.remove(&group.index).unwrap_or_else(|| Err(SCHEDULE_FAILED.to_string()))
}

#[cfg(test)]
mod tests {
    use super::{dashboard_order, first_run_request, retry_request, schedule_command, schedule_result, AnalysisGroupEvent, ScheduleCommand};
    use crate::sidecar::{SidecarRequestSplit, ANALYSIS_CANCELED};
    use crate::AnalysisRequestGroup;
    use serde_json::{json, Value};

    fn fixture(name: &str) -> Value {
        let text = match name {
            "schedule" => include_str!("../../tests/fixtures/contracts/analysis-group-schedule.json"),
            _ => include_str!("../../tests/fixtures/contracts/analysis-request-group.json"),
        };
        serde_json::from_str(text).unwrap()
    }

    #[test]
    fn every_sidecar_line_of_the_shared_schedule_reads_as_a_command() {
        for scenario in fixture("schedule")["scenarios"].as_array().unwrap() {
            let plan = schedule_command(&serde_json::to_vec(&scenario["plan"]).unwrap()).unwrap();
            let ScheduleCommand::Plan { total, questions, .. } = plan else { panic!("first line is the plan") };
            assert_eq!(total, scenario["plan"]["total"].as_u64().unwrap() as usize);
            assert_eq!(questions.len(), scenario["plan"]["questions"].as_array().unwrap().len());
            for step in scenario["steps"].as_array().unwrap() {
                for line in step[1].as_array().unwrap() {
                    let command = schedule_command(&serde_json::to_vec(line).unwrap()).unwrap();
                    match command {
                        ScheduleCommand::Start { index, request_group, previous_turns } => {
                            assert_eq!(index, request_group.index);
                            assert_eq!(request_group.validated().unwrap(), request_group, "the group the sidecar sends is already valid");
                            assert_eq!(previous_turns.is_some(), !request_group.depends_on.is_empty(), "answers travel only with dependencies");
                            assert_eq!(serde_json::to_value(&request_group).unwrap(), line["requestGroup"]);
                        }
                        ScheduleCommand::End { status, error, .. } => {
                            assert!(status == "FAILED" || status == "CANCELED");
                            assert_eq!(error.is_some(), status == "FAILED");
                        }
                        ScheduleCommand::Done => {}
                        ScheduleCommand::Plan { .. } => panic!("one plan only"),
                    }
                }
            }
        }
    }

    #[test]
    fn the_desktop_writes_the_shared_schedule_s_first_lines_and_results() {
        let scenarios = fixture("schedule")["scenarios"].as_array().unwrap().clone();
        // 처음 실행: 나눈 질문(sidecar `requestSplit`)에서 만든 첫 줄.
        let first = &scenarios[0]["request"];
        let split: SidecarRequestSplit = serde_json::from_value(json!({
            "kind": "NEW",
            "questions": first["questions"].as_array().unwrap().iter().map(|item| json!({"question": item["question"], "dependsOn": item["dependsOn"], "dashboard": null})).collect::<Vec<_>>(),
            "skipped": [],
        }))
        .unwrap();
        assert_eq!(first_run_request("g-1", first["text"].as_str().unwrap(), &split), *first);
        // 다시 계산: 화면이 보낸 묶음 정보와 저장된 앞 질문의 답에서 만든 첫 줄.
        for scenario in &scenarios[1..3] {
            let request = &scenario["request"];
            let item = &request["questions"][0];
            let group = AnalysisRequestGroup {
                id: request["groupId"].as_str().unwrap().to_string(),
                text: request["text"].as_str().unwrap().to_string(),
                index: item["index"].as_u64().unwrap() as usize,
                total: request["total"].as_u64().unwrap() as usize,
                depends_on: vec![0],
                skipped: serde_json::from_value(request["skipped"].clone()).unwrap(),
            };
            let answers = request["answers"].as_array().unwrap().iter().map(|answer| (answer["index"].as_u64().unwrap() as usize, answer["turn"].clone())).collect();
            assert_eq!(retry_request(&group, item["question"].as_str().unwrap(), answers), *request);
        }
        // 결과 줄: 저장(이전 대화 항목), 실패, 취소.
        for scenario in &scenarios {
            for step in scenario["steps"].as_array().unwrap() {
                let message = &step[0];
                let (Some(kind), Some(index)) = (message["type"].as_str(), message["index"].as_u64()) else { continue };
                let outcome = match kind {
                    "SAVED" => Ok(message["turn"].clone()),
                    "CANCELED" => Err(ANALYSIS_CANCELED.to_string()),
                    _ => Err("model unavailable".to_string()),
                };
                assert_eq!(schedule_result(index as usize, &outcome), *message);
            }
        }
    }

    #[test]
    fn an_error_line_is_the_sidecar_s_message_and_an_unknown_line_is_refused() {
        assert_eq!(schedule_command(br#"{"error":{"code":"ANALYSIS_REJECTED","message":"groupId must be a short non-empty string."}}"#).unwrap_err(), "groupId must be a short non-empty string.");
        assert!(schedule_command(br#"{"type":"LAUNCH","index":0}"#).is_err());
        assert!(schedule_command(b"not json").is_err());
    }

    #[test]
    fn group_events_match_the_shared_fixture() {
        let fixture = fixture("request-group");
        let saved = AnalysisGroupEvent {
            operation_id: "analysis-1".to_string(),
            group_id: "7d3f1c2a-5b6e-4f80-9a1d-2c4b6e8f0a12".to_string(),
            index: 2,
            total: 3,
            question: "그중 출고가 가장 많은 지역의 월별 출고 추이를 선 그래프로 보여줘".to_string(),
            status: "SAVED",
            depends_on: vec![0],
            skipped: Vec::new(),
            run_id: Some("run-3".to_string()),
            error: None,
        };
        assert_eq!(serde_json::to_value(&saved).unwrap(), fixture["groupEvent"]);
        let failed = AnalysisGroupEvent {
            status: "FAILED",
            run_id: None,
            error: fixture["failedGroupEvent"]["error"].as_str().map(str::to_string),
            ..saved
        };
        assert_eq!(serde_json::to_value(&failed).unwrap(), fixture["failedGroupEvent"]);
    }

    /// 대시보드 설계(D2): 묶음의 결과는 sidecar가 정한 순서(질문의 대시보드 자리 순)로 넣고, 예전 sidecar(순서 없음)는 질문 순서.
    /// 그 묶음에 속하지 않는 번호와 중복은 넣지 않는다.
    #[test]
    fn dashboard_cards_follow_the_sidecar_order_and_only_their_own_questions() {
        let shared = fixture("group");
        let split: SidecarRequestSplit = serde_json::from_value(shared["split"]["requestSplit"].clone()).unwrap();
        let target = &split.dashboards[0];
        assert_eq!(target.order, vec![0, 1]);
        assert_eq!(dashboard_order(&split, target, &[0, 1, 2]), vec![0, 1]);
        let mut reordered = target.clone();
        reordered.order = vec![1, 2, 0, 1];
        assert_eq!(dashboard_order(&split, &reordered, &[0, 1, 2]), vec![1, 0], "question 2 goes on no dashboard; 1 only once");
        let mut older = target.clone();
        older.order = vec![];
        assert_eq!(dashboard_order(&split, &older, &[0, 1, 2]), vec![0, 1]);
    }

}
