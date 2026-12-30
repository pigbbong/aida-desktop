//! 대시보드 새로 고침의 시간 한도와 진행(2026-12-18): 카드 여러 장을 sidecar `dashboard-refresh` 프로세스 하나에 보내고
//! 카드 줄을 끝나는 대로 받는다. 한도는 둘이다.
//!
//! - 카드 하나의 한도(`card`): 앞 카드의 줄이 온 뒤(첫 카드는 프로세스 시작 뒤) 다음 줄이 이 시간 안에 오지 않으면
//!   프로세스를 멈추고 그 카드만 시간 초과로 둔다. 뒤 카드는 새 프로세스에서 이어 계산한다.
//! - 전체 안전 한도(`total`): 지나면 멈추고 아직 끝나지 않은 카드를 모두 시간 초과로 둔다.
//!
//! 이미 끝난 카드의 결과는 어느 경우에도 그대로 남는다. 앞 프로세스에서 연결하지 못한 DB는 새 프로세스에도 알려(`unreachable`)
//! 새로 고침 한 번 동안 다시 연결하지 않는다. 프로세스를 띄우는 방법은 `start`로 받아(실제 앱은 sidecar,
//! 테스트는 가짜 프로세스) 이 진행 규칙을 따로 시험한다. 요청에는 DB 비밀번호가 있을 수 있어 보낸 바이트는 바로 지운다.
use crate::sidecar::{read_refresh_line, zeroize_secret_fields, CardRefresh};
use serde_json::Value;
use std::{
    collections::HashMap,
    sync::mpsc::{Receiver, RecvTimeoutError},
    time::{Duration, Instant},
};

/// 한 줄(카드 결과 하나)의 크기 상한. 카드 결과는 행 수가 제한돼 있다.
const MAX_REFRESH_LINE_BYTES: usize = 32 * 1024 * 1024;

#[derive(Clone, Copy, Debug)]
pub(crate) struct RefreshLimits {
    pub(crate) card: Duration,
    pub(crate) total: Duration,
}

/// 실제 앱의 한도. 카드 하나는 원본 질의 시간 한도(sidecar `MODEL_SQL_TIMEOUT_SECONDS` 60초)에 연결·시작 여유를 더한 값이다.
pub(crate) const STANDARD_LIMITS: RefreshLimits = RefreshLimits { card: Duration::from_secs(75), total: Duration::from_secs(300) };

/// 실제 앱의 한도. `AIDA_DASHBOARD_CARD_LIMIT_SECONDS`가 있으면 카드 한도를 그만큼 **줄인다**(늘리지 않는다). 실제 sidecar로
/// 시간 초과 경로를 확인할 때 쓰는 시험용 조절이다(`AIDA_ANALYSIS_BACKSTOP_SECONDS`와 같은 방식).
pub(crate) fn standard_limits() -> RefreshLimits {
    let card = std::env::var("AIDA_DASHBOARD_CARD_LIMIT_SECONDS")
        .ok()
        .and_then(|value| value.parse::<u64>().ok())
        .filter(|seconds| *seconds > 0)
        .map(|seconds| Duration::from_secs(seconds).min(STANDARD_LIMITS.card))
        .unwrap_or(STANDARD_LIMITS.card);
    RefreshLimits { card, ..STANDARD_LIMITS }
}

/// 실행 중인 새로 고침 프로세스 하나. `output`은 stdout 조각이고 프로세스가 끝나면 닫힌다. `stop`은 프로세스를 멈춘다.
pub(crate) struct RefreshProcess {
    pub(crate) output: Receiver<Vec<u8>>,
    pub(crate) stop: Box<dyn FnMut() + Send>,
}

enum Round {
    /// 프로세스가 스스로 끝났다.
    Ended,
    /// 카드 하나가 한도를 넘었다.
    CardOverran,
    /// 전체 한도가 지났다.
    TotalOverran,
    /// 한 줄이 크기 상한을 넘었다.
    Oversized,
}

/// 카드(id, sidecar 요청)를 차례로 다시 계산하고 카드 id별 결과를 돌려준다. 결과가 없는 카드는 없다:
/// 한도를 넘은 카드는 `TimedOut`, 프로세스가 답하지 않고 끝난 카드는 `Failed`다.
pub(crate) fn run_dashboard_refresh(
    cards: &[(String, Value)],
    limits: RefreshLimits,
    mut start: impl FnMut(&mut Vec<u8>) -> Result<RefreshProcess, String>,
) -> HashMap<String, CardRefresh> {
    let began = Instant::now();
    let mut results: HashMap<String, CardRefresh> = HashMap::new();
    let mut next = 0;
    // 이번 새로 고침에서 연결하지 못한 카드의 소스들(비밀번호는 지움). 프로세스를 새로 띄울 때 함께 보내, 앞 프로세스가
    // 연결하지 못한 DB에 다시 연결하지 않게 한다(sidecar `unreachable`).
    let mut unreachable: Vec<Value> = Vec::new();
    let left = |began: Instant| limits.total.saturating_sub(began.elapsed());
    while next < cards.len() {
        if left(began).is_zero() {
            break;
        }
        let batch: Vec<Value> = cards[next..]
            .iter()
            .map(|(id, request)| serde_json::json!({ "id": id, "request": request }))
            .collect();
        // 이번 회차의 요청 사본(비밀번호 포함 가능)은 직렬화한 뒤 바로 지운다.
        let mut body = serde_json::json!({ "cards": batch });
        if !unreachable.is_empty() {
            body["unreachable"] = Value::Array(unreachable.clone());
        }
        let serialized = serde_json::to_vec(&body);
        zeroize_secret_fields(&mut body);
        let Ok(mut payload) = serialized else { break };
        payload.push(b'\n');
        let started = start(&mut payload);
        payload.fill(0);
        let Ok(mut process) = started else { break };
        let answered_before = next;
        let mut pending: Vec<u8> = Vec::new();
        let mut card_began = Instant::now();
        let round = loop {
            let wait = limits.card.saturating_sub(card_began.elapsed()).min(left(began));
            match process.output.recv_timeout(wait) {
                Ok(bytes) => {
                    pending.extend_from_slice(&bytes);
                    let before = next;
                    while let Some(end) = pending.iter().position(|byte| *byte == b'\n') {
                        let line: Vec<u8> = pending.drain(..=end).collect();
                        if let Some((id, outcome)) = read_refresh_line(&line) {
                            record(&cards[next..], id, outcome, &mut results, &mut unreachable);
                        }
                    }
                    while next < cards.len() && results.contains_key(&cards[next].0) {
                        next += 1;
                    }
                    if next != before {
                        card_began = Instant::now();
                    }
                    if pending.len() > MAX_REFRESH_LINE_BYTES {
                        break Round::Oversized;
                    }
                }
                Err(RecvTimeoutError::Timeout) if left(began).is_zero() => break Round::TotalOverran,
                Err(RecvTimeoutError::Timeout) => break Round::CardOverran,
                Err(RecvTimeoutError::Disconnected) => break Round::Ended,
            }
        };
        if !matches!(round, Round::Ended) {
            (process.stop)();
        } else if !pending.is_empty() {
            if let Some((id, outcome)) = read_refresh_line(&pending) {
                record(&cards[next..], id, outcome, &mut results, &mut unreachable);
            }
            while next < cards.len() && results.contains_key(&cards[next].0) {
                next += 1;
            }
        }
        if next >= cards.len() {
            break;
        }
        match round {
            Round::TotalOverran => break,
            Round::CardOverran => {
                results.insert(cards[next].0.clone(), CardRefresh::TimedOut);
                next += 1;
            }
            Round::Oversized => {
                results.insert(cards[next].0.clone(), CardRefresh::Failed);
                next += 1;
            }
            // 카드 하나도 답하지 못하고 끝났으면(요청 거절·시작 실패) 다시 띄워도 같다: 남은 카드는 모두 실패다.
            Round::Ended if next == answered_before => break,
            // 계산하던 카드에서 프로세스가 끝났다: 그 카드만 실패로 두고 뒤 카드를 이어 계산한다.
            Round::Ended => {
                results.insert(cards[next].0.clone(), CardRefresh::Failed);
                next += 1;
            }
        }
    }
    let timed_out = left(began).is_zero();
    for (id, _) in &cards[next.min(cards.len())..] {
        results.entry(id.clone()).or_insert(if timed_out { CardRefresh::TimedOut } else { CardRefresh::Failed });
    }
    results
}

/// 아직 답하지 않은 카드(`waiting`)의 결과 줄 하나를 남긴다. 연결 실패면 그 카드의 소스를 비밀번호를 지운 채 기억한다.
fn record(waiting: &[(String, Value)], id: String, outcome: CardRefresh, results: &mut HashMap<String, CardRefresh>, unreachable: &mut Vec<Value>) {
    let Some((_, request)) = waiting.iter().find(|(card_id, _)| card_id == &id) else { return };
    if matches!(outcome, CardRefresh::ConnectionFailed) {
        let mut sources = serde_json::json!({ "sources": request.get("sources").cloned().unwrap_or(Value::Array(Vec::new())) });
        zeroize_secret_fields(&mut sources);
        unreachable.push(sources);
    }
    results.insert(id, outcome);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{
        atomic::{AtomicBool, Ordering},
        mpsc, Arc, Mutex,
    };

    /// 가짜 sidecar의 카드 하나: 답하기까지 걸리는 시간과 답(None이면 답하지 않고 멈춤, Some(None)이면 프로세스가 죽음).
    #[derive(Clone)]
    struct Step {
        delay_ms: u64,
        line: Option<Option<&'static str>>,
    }

    fn page_line(id: &str) -> String {
        let fixture: Value = serde_json::from_str(include_str!("../../tests/fixtures/contracts/dashboard-refresh.json")).unwrap();
        let mut line = fixture["lines"][0].clone();
        line["id"] = Value::String(id.to_string());
        line.to_string()
    }

    /// 받은 요청의 카드를 차례로 처리하는 가짜 프로세스. 시작마다 받은 카드 id 목록과 멈춤 여부를 기록한다.
    struct FakeSidecar {
        steps: HashMap<String, Step>,
        starts: Arc<Mutex<Vec<Vec<String>>>>,
        /// 시작마다 받은 `unreachable`(없으면 Null).
        unreachable: Arc<Mutex<Vec<Value>>>,
        stops: Arc<Mutex<Vec<bool>>>,
    }

    impl FakeSidecar {
        fn new(steps: &[(&str, Step)]) -> Self {
            Self {
                steps: steps.iter().map(|(id, step)| (id.to_string(), step.clone())).collect(),
                starts: Arc::default(),
                unreachable: Arc::default(),
                stops: Arc::default(),
            }
        }

        fn start(&self, payload: &[u8]) -> Result<RefreshProcess, String> {
            let request: Value = serde_json::from_slice(payload).unwrap();
            let ids: Vec<String> = request["cards"].as_array().unwrap().iter().map(|card| card["id"].as_str().unwrap().to_string()).collect();
            self.starts.lock().unwrap().push(ids.clone());
            self.unreachable.lock().unwrap().push(request.get("unreachable").cloned().unwrap_or(Value::Null));
            let (sender, output) = mpsc::channel();
            let stopped = Arc::new(AtomicBool::new(false));
            let steps = self.steps.clone();
            let flag = stopped.clone();
            std::thread::spawn(move || {
                for id in ids {
                    let step = steps[&id].clone();
                    let until = Instant::now() + Duration::from_millis(step.delay_ms);
                    while Instant::now() < until {
                        if flag.load(Ordering::SeqCst) {
                            return;
                        }
                        std::thread::sleep(Duration::from_millis(2));
                    }
                    match step.line {
                        // 멈춘 카드: 멈추라는 신호가 올 때까지 아무것도 내보내지 않는다.
                        None => {
                            while !flag.load(Ordering::SeqCst) {
                                std::thread::sleep(Duration::from_millis(2));
                            }
                            return;
                        }
                        Some(None) => return,
                        Some(Some("page")) => {
                            let _ = sender.send(format!("{}\n", page_line(&id)).into_bytes());
                        }
                        Some(Some(code)) => {
                            let _ = sender.send(format!("{{\"id\":\"{id}\",\"error\":{{\"code\":\"{code}\"}}}}\n").into_bytes());
                        }
                    }
                }
                let _ = sender.send(b"{\"done\":true}\n".to_vec());
            });
            let stops = self.stops.clone();
            let index = { stops.lock().unwrap().push(false); stops.lock().unwrap().len() - 1 };
            Ok(RefreshProcess {
                output,
                stop: Box::new(move || {
                    stopped.store(true, Ordering::SeqCst);
                    stops.lock().unwrap()[index] = true;
                }),
            })
        }
    }

    fn cards(ids: &[&str]) -> Vec<(String, Value)> {
        ids.iter().map(|id| (id.to_string(), serde_json::json!({"plan": {}, "sources": [{"password": "secret"}]}))).collect()
    }

    fn kind(outcome: &CardRefresh) -> &'static str {
        match outcome {
            CardRefresh::Page(_) => "PAGE",
            CardRefresh::ConnectionFailed => "CONNECTION_FAILED",
            CardRefresh::Failed => "FAILED",
            CardRefresh::TimedOut => "TIMED_OUT",
        }
    }

    fn kinds(results: &HashMap<String, CardRefresh>, ids: &[&str]) -> Vec<&'static str> {
        ids.iter().map(|id| kind(&results[*id])).collect()
    }

    const FAST: Step = Step { delay_ms: 5, line: Some(Some("page")) };
    const HANG: Step = Step { delay_ms: 0, line: None };

    #[test]
    fn a_card_past_its_limit_is_the_only_one_timed_out_and_the_cards_after_it_are_calculated_in_a_new_process() {
        let fake = FakeSidecar::new(&[("a", FAST), ("b", HANG), ("c", FAST), ("d", Step { delay_ms: 5, line: Some(Some("CONNECTION_FAILED")) })]);
        let limits = RefreshLimits { card: Duration::from_millis(200), total: Duration::from_secs(10) };
        let began = Instant::now();
        let results = run_dashboard_refresh(&cards(&["a", "b", "c", "d"]), limits, |payload| fake.start(payload));
        assert_eq!(kinds(&results, &["a", "b", "c", "d"]), ["PAGE", "TIMED_OUT", "PAGE", "CONNECTION_FAILED"]);
        // 첫 프로세스는 네 장을 받고 b에서 멈췄고, 둘째 프로세스는 b 뒤의 카드만 받았다.
        assert_eq!(*fake.starts.lock().unwrap(), vec![vec!["a", "b", "c", "d"], vec!["c", "d"]]);
        assert_eq!(*fake.stops.lock().unwrap(), vec![true, false], "the stuck process is stopped, the one that finished is not");
        assert!(began.elapsed() < Duration::from_secs(5), "only the stuck card waited for its limit");
    }

    #[test]
    fn a_database_that_failed_before_a_restart_is_passed_on_without_its_password() {
        // a가 DB에 연결하지 못하고, b에서 멈춰 새 프로세스를 띄운다: 새 프로세스는 a의 소스(비밀번호 지움)를 받는다.
        let fake = FakeSidecar::new(&[("a", Step { delay_ms: 5, line: Some(Some("CONNECTION_FAILED")) }), ("b", HANG), ("c", FAST)]);
        let limits = RefreshLimits { card: Duration::from_millis(200), total: Duration::from_secs(10) };
        let results = run_dashboard_refresh(&cards(&["a", "b", "c"]), limits, |payload| fake.start(payload));
        assert_eq!(kinds(&results, &["a", "b", "c"]), ["CONNECTION_FAILED", "TIMED_OUT", "PAGE"]);
        let sent = fake.unreachable.lock().unwrap().clone();
        assert_eq!(sent[0], Value::Null, "the first process has nothing to skip");
        assert_eq!(sent[1], serde_json::json!([{ "sources": [{ "password": "" }] }]));
        let fixture: Value = serde_json::from_str(include_str!("../../tests/fixtures/contracts/dashboard-refresh.json")).unwrap();
        let shared = &fixture["restartRequest"]["unreachable"][0];
        assert!(shared["sources"].as_array().is_some() && shared.as_object().unwrap().len() == 1, "the shared shape is {{sources}}");
    }

    #[test]
    fn the_limit_of_a_card_starts_when_the_card_before_it_answers() {
        // 카드마다 한도보다 짧게 걸리면 합이 한도를 넘어도 시간 초과가 아니다.
        let slow = Step { delay_ms: 120, line: Some(Some("page")) };
        let fake = FakeSidecar::new(&[("a", slow.clone()), ("b", slow.clone()), ("c", slow)]);
        let limits = RefreshLimits { card: Duration::from_millis(250), total: Duration::from_secs(10) };
        let results = run_dashboard_refresh(&cards(&["a", "b", "c"]), limits, |payload| fake.start(payload));
        assert_eq!(kinds(&results, &["a", "b", "c"]), ["PAGE", "PAGE", "PAGE"]);
        assert_eq!(fake.starts.lock().unwrap().len(), 1);
    }

    #[test]
    fn past_the_total_limit_the_finished_cards_stay_and_the_rest_are_timed_out() {
        let slow = Step { delay_ms: 150, line: Some(Some("page")) };
        let fake = FakeSidecar::new(&[("a", FAST), ("b", slow.clone()), ("c", slow.clone()), ("d", slow)]);
        let limits = RefreshLimits { card: Duration::from_secs(5), total: Duration::from_millis(250) };
        let results = run_dashboard_refresh(&cards(&["a", "b", "c", "d"]), limits, |payload| fake.start(payload));
        let got = kinds(&results, &["a", "b", "c", "d"]);
        assert_eq!(got[0], "PAGE");
        assert_eq!(got[3], "TIMED_OUT");
        assert!(got.iter().skip_while(|kind| **kind == "PAGE").all(|kind| *kind == "TIMED_OUT"), "{got:?}");
        assert_eq!(fake.starts.lock().unwrap().len(), 1, "no new process after the total limit");
        assert_eq!(*fake.stops.lock().unwrap(), vec![true]);
    }

    #[test]
    fn a_process_that_dies_on_a_card_fails_that_card_and_the_rest_go_on() {
        let fake = FakeSidecar::new(&[("a", FAST), ("b", Step { delay_ms: 5, line: Some(None) }), ("c", FAST)]);
        let limits = RefreshLimits { card: Duration::from_secs(5), total: Duration::from_secs(10) };
        let results = run_dashboard_refresh(&cards(&["a", "b", "c"]), limits, |payload| fake.start(payload));
        assert_eq!(kinds(&results, &["a", "b", "c"]), ["PAGE", "FAILED", "PAGE"]);
        assert_eq!(*fake.starts.lock().unwrap(), vec![vec!["a", "b", "c"], vec!["c"]]);
    }

    #[test]
    fn a_process_that_answers_nothing_is_not_started_again() {
        let fake = FakeSidecar::new(&[("a", Step { delay_ms: 5, line: Some(None) }), ("b", FAST)]);
        let limits = RefreshLimits { card: Duration::from_secs(5), total: Duration::from_secs(10) };
        let results = run_dashboard_refresh(&cards(&["a", "b"]), limits, |payload| fake.start(payload));
        assert_eq!(kinds(&results, &["a", "b"]), ["FAILED", "FAILED"]);
        assert_eq!(fake.starts.lock().unwrap().len(), 1);
    }

    #[test]
    fn a_process_that_cannot_start_leaves_every_card_failed() {
        let mut tries = 0;
        let results = run_dashboard_refresh(&cards(&["a", "b"]), STANDARD_LIMITS, |payload| {
            tries += 1;
            assert!(String::from_utf8_lossy(payload).contains("\"id\":\"a\""), "the request reaches the process");
            Err("no sidecar".to_string())
        });
        assert_eq!(kinds(&results, &["a", "b"]), ["FAILED", "FAILED"]);
        assert_eq!(tries, 1);
    }
}
