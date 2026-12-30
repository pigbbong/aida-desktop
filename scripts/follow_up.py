"""같은 채팅의 이전 질문 이어받기.

사용자는 되묻기 대신 답을 보고 말로 고친다("교환도 포함해서 다시", "그럼 지난주는?"). 데스크톱이 같은 채팅의 이전 질문들
(``previousTurns``)을 실으면, 계획 전에 모델 호출 하나로 이번 말이 새 질문인지, 직전 답을 고치는 것인지(CORRECTION), 이전
질문에 기대는 새 질문인지(FOLLOW_UP)를 정하고, 앞의 둘이 아니면 채팅 없이 계산할 수 있는 한 문장 질문으로 바꾼다
(Snowflake Cortex Analyst의 다중 턴 방식과 같다). 이후 계획·실행·검사는 그 질문으로 평소대로 돈다.

- 대화 맥락은 채팅(탭) 단위다. 다른 채팅의 질문은 오지 않는다.
- 계속 지킬 규칙("앞으로 매출은 환불 빼고")은 ``rule``로 돌려준다. 데스크톱이 답이 읽은 소스의 메모에 더한다.
- 고친 것(CORRECTION)이 앞으로도 적용할 기준이면(어느 테이블·컬럼으로 재는지, 용어의 뜻, 어떤 행을 세는지, 답의 모양) 같은 호출이
  ``preference``(선호 문장과 그 용어)로 돌려준다. 이번 한 번의 변경(기간·그룹·필터 값)은 선호가 아니다. 데스크톱이 프로젝트 선호로
  저장한다(``answer_preferences``). 새 질문(NEW)이라도 직전 질문과 같은 것을 다른 기준으로 다시 묻는 말("○○를 이렇게 계산해줘")이면
  그 기준을 선호로 돌려준다: 답은 새 질문으로 계산하고, 기억만 배운다.
- 이전 질문이 없거나 호출이 실패하면 이번 말을 그대로 질문으로 쓴다(새 질문으로 본다).
- 한 메시지의 여러 질문(2026-12-02): 같은 호출이 이번 말이 따로 계산할 결과를 둘 이상 묻는지 읽고, 그렇다면 ``questions``(각각 혼자
  계산할 수 있는 한 문장, 이 메시지의 앞 질문 결과가 필요하면 그 번호, 넣을 대시보드 묶음)와 ``dashboards``(묶음마다 이름, 새로 만들지)를
  돌려준다. 그래서 데스크톱이 질문 나누기를 켠 사용자 메시지(요청의 ``splitQuestions``)는 채팅의 첫 메시지에서도 provider가 있으면 이 호출을 한다(``split``). 첫 메시지에서는 질문 나누기만 쓰고 규칙·선호·차트 모양은
  읽지 않는다(첫 질문의 규칙은 지금처럼 계획 모델이 찾는다). 질문은 MAX_QUESTIONS개까지 계산하고 나머지는 ``skipped``로 남긴다.
- 저장한 답(2026-12-08): 데스크톱이 프로젝트의 저장한 답(``savedAnswers``)을 실으면 같은 호출이 번호로 가리킨다. 있는 답을 대시보드에 넣어
  달라는 말이면 그 답들 자체를 넣고(다시 계산하지 않는다), 같은 것을 다른 말로 묻는 질문은 저장한 답이 계산한 질문 그대로 계산한다.
  어느 답을 가리키는지는 모델이 읽고, 번호가 목록에 없으면 쓰지 않는다.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from chart_styles import look_schema, style_from_follow_up
from llm_provider import JsonRequest, LlmError
from prompt_files import load_prompt

NEW, CORRECTION, FOLLOW_UP, DASHBOARD = "NEW", "CORRECTION", "FOLLOW_UP", "DASHBOARD"
# 대시보드 안의 자리, 위에서 아래로: 핵심 숫자, 시간 흐름, 나눠 보기(범주·구성), 순위. 실제 BI 대시보드의 흔한 짜임이며,
# 데스크톱은 같은 대시보드에 넣는 결과를 이 순서로(같은 자리는 질문 순서로) 넣는다. 화면 배치는 그 순서를 따른다.
DASHBOARD_SECTIONS = ("KPI", "TREND", "BREAKDOWN", "RANKING")
MAX_DASHBOARD_NAME = 80
# 데스크톱은 최근 세 차례를 싣는다. 여러 질문을 한 메시지로 물은 차례는 질문마다 한 항목이라 한 차례가 여러 항목일 수 있다.
MAX_TURNS = 9
MAX_TEXT = 600
# 모델에 보내는 저장한 답 수 상한(데스크톱이 최근에 저장한 것부터 싣는다).
MAX_SAVED_ANSWERS = 20
# 한 메시지에서 계산하는 질문 수 상한(2026-12-02 사용자 결정). 넘는 질문은 계산하지 않고 그 문장을 남긴다.
MAX_QUESTIONS = 7
MAX_DASHBOARD_KEY = 40
# 직전 결과 비교에 쓰는 행 수 상한(데스크톱이 싣는 저장 결과 첫 페이지와 같다). 모델에는 보내지 않는다.
MAX_RESULT_ROWS = 100
_INSTRUCTIONS = load_prompt("follow_up")
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": [NEW, CORRECTION, FOLLOW_UP, DASHBOARD]},
        # DASHBOARD: 앞 답을 대시보드에 넣어 달라는 말뿐. 사용자가 말한 대시보드 이름.
        "dashboardName": {"type": ["string", "null"]},
        # DASHBOARD: 넣을 저장한 답 번호(직전 답이면 []).
        "savedNumbers": {"type": "array", "items": {"type": "integer"}},
        # 이번 질문이 저장한 답과 같은 것을 묻는 번호.
        "savedNumber": {"type": ["integer", "null"]},
        # CORRECTION·FOLLOW_UP: 고치거나 기대는 이전 질문의 번호(previousTurns의 number). 없으면 가장 최근 질문.
        "previousNumber": {"type": ["integer", "null"]},
        "question": {"type": "string"},
        "change": {"type": ["string", "null"]},
        "rule": {"type": ["string", "null"]},
        "preference": {
            "type": ["object", "null"],
            "properties": {"text": {"type": "string"}, "terms": {"type": "array", "items": {"type": "string"}}},
            "required": ["text", "terms"],
        },
        # 나눈 질문 여럿에 걸리는 기간을 메시지의 말 그대로(없으면 null). 질문보다 먼저 답해 질문마다 빠뜨리지 않게 한다.
        "sharedPeriod": {"type": ["string", "null"]},
        # 따로 계산할 결과를 둘 이상 묻는 말: 질문마다 혼자 계산할 문장, 기대는 이 메시지의 앞 질문 번호(1부터), 넣을 대시보드 묶음 key.
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "dependsOn": {"type": "array", "items": {"type": "integer"}},
                    "dashboard": {"type": ["string", "null"]},
                    # 대시보드에 넣는 결과의 자리(DASHBOARD_SECTIONS): 데스크톱이 이 순서로 카드를 넣는다.
                    "section": {"type": ["string", "null"], "enum": [*DASHBOARD_SECTIONS, None]},
                    # sharedPeriod가 이 결과에도 걸리는지(메시지가 다른 기간을 주거나 기간과 무관하다고 한 결과만 false).
                    "usesSharedPeriod": {"type": "boolean"},
                    # 이 결과를 어떻게 그릴지 메시지가 말한 그대로("숫자 카드로"). 여러 결과에 한 번 말한 것도 각각. 없으면 null.
                    "chartWords": {"type": ["string", "null"]},
                    # 이 결과가 저장한 답과 같은 것을 묻는 번호.
                    "savedNumber": {"type": ["integer", "null"]},
                },
                "required": ["question", "dependsOn", "dashboard"],
            },
        },
        # 질문의 대시보드 묶음: key와 사용자가 말한 이름.
        "dashboards": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"key": {"type": "string"}, "name": {"type": ["string", "null"]}},
                "required": ["key", "name"],
            },
        },
        # 정정이 가르친 차트 모양(chart_styles): 어떤 차트 종류(없으면 모든 차트)에 어떤 표시 옵션을 앞으로 쓸지.
        "chartStyle": {
            "type": ["object", "null"],
            "properties": {
                "kind": {"type": ["string", "null"]},
                "options": {"type": "object", "properties": look_schema()},
            },
            "required": ["kind", "options"],
        },
    },
    "required": ["kind", "question"],
}


@dataclass(frozen=True)
class SubQuestion:
    """한 메시지의 질문 하나: 혼자 계산할 문장, 기대는 이 메시지의 앞 질문(0부터의 번호), 넣을 대시보드 묶음 key."""

    question: str
    depends_on: tuple[int, ...] = ()
    dashboard: str | None = None
    # 대시보드에 넣을 때의 자리(DASHBOARD_SECTIONS). 대시보드에 넣지 않으면 None.
    section: str | None = None


@dataclass(frozen=True)
class DashboardTarget:
    """질문들을 넣어 새로 만들 대시보드 하나: 묶음 key, 사용자가 말한 이름(없으면 None)."""

    key: str
    name: str | None = None


@dataclass(frozen=True)
class FollowUp:
    """이번 말을 읽은 결과: 계산할 질문, 종류, 바뀐 점, 기댄 이전 질문(그 실행 id), 계속 지킬 규칙, 정정에서 배운 선호
    (문장, 다루는 용어, 그것이 대체하는 기존 선호 id), 정정에서 배운 차트 모양(차트 종류 또는 "*", 검증한 옵션)."""

    question: str
    kind: str = NEW
    change: str | None = None
    previous_question: str | None = None
    previous_run_id: str | None = None
    rule: str | None = None
    preference: str | None = None
    preference_terms: tuple[str, ...] = ()
    replaces: tuple[str, ...] = ()
    chart_style: tuple[str, Mapping[str, Any]] | None = None
    # DASHBOARD: 사용자가 말한 대시보드 이름(없으면 데스크톱이 기본 이름으로 만든다).
    dashboard_name: str | None = None
    # CORRECTION·FOLLOW_UP: 기댄 직전 답의 결과({columns, rows, rowCount}, 저장 형식). 다시 계산한 결과와 비교만 하고 기록하지 않는다.
    previous_result: Mapping[str, Any] | None = None
    # CORRECTION·FOLLOW_UP: 기댄 답의 질의(모델이 쓴 원래 질의, 없으면 실행한 질의). 정정은 이것을 참고해 다시 계획한다
    # (sql_planning ``correct_from``). 자르지 않고, 기록하지 않는다.
    previous_query: str | None = None
    # 따로 계산할 질문이 둘 이상일 때만: 계산할 질문들(MAX_QUESTIONS개까지), 그 대시보드 묶음, 상한을 넘어 계산하지 않을 질문 문장.
    questions: tuple[SubQuestion, ...] = ()
    dashboards: tuple[DashboardTarget, ...] = ()
    skipped: tuple[str, ...] = ()
    # 이번 질문이 같은 것을 묻는 저장한 답({runId, askedAt, question, reuse?}): question은 그 답의 질문이다.
    saved: Mapping[str, Any] | None = None
    # DASHBOARD: 새 대시보드에 넣을 저장한 답의 실행 id들.
    dashboard_run_ids: tuple[str, ...] = ()

    def _dashboard_order(self, key: str) -> list[int]:
        """대시보드 ``key``에 넣을 질문 번호(0부터): 자리(DASHBOARD_SECTIONS) 순, 자리가 없는 질문은 끝, 같은 자리는 질문 순."""
        rank = {section: place for place, section in enumerate(DASHBOARD_SECTIONS)}
        numbers = [index for index, item in enumerate(self.questions) if item.dashboard == key]
        return sorted(numbers, key=lambda index: rank.get(self.questions[index].section or "", len(DASHBOARD_SECTIONS)))

    def split_payload(self) -> dict[str, Any]:
        """데스크톱에 돌려줄 질문 나누기(``requestSplit``): 질문마다 ``question``, ``dependsOn``(0부터), ``dashboard``(key 또는 null),
        대시보드에 넣는 질문은 ``section``(DASHBOARD_SECTIONS). 대시보드마다 ``order``: 넣을 질문 번호의 순서(자리 순, 같은 자리는 질문 순)."""
        return {
            "kind": self.kind,
            "questions": [{"question": item.question, "dependsOn": list(item.depends_on), "dashboard": item.dashboard,
                           **({"section": item.section} if item.section else {})} for item in self.questions],
            "dashboards": [{"key": target.key, "name": target.name, "order": self._dashboard_order(target.key)}
                           for target in self.dashboards],
            "skipped": list(self.skipped),
        }

    def record(self, asked: str) -> Mapping[str, Any] | None:
        """결과의 ``planning.followUp``. 새 질문을 그대로 계산했고 규칙도 선호도 없으면 None."""
        if self.kind == NEW and not self.rule and not self.preference and self.saved is None:
            return None
        record: dict[str, Any] = {"kind": self.kind, "asked": asked, "question": self.question}
        for key, value in (("change", self.change), ("previousQuestion", self.previous_question), ("previousRunId", self.previous_run_id),
                           ("rule", self.rule), ("dashboardName", self.dashboard_name)):
            if value:
                record[key] = value
        if self.preference:
            record["preference"] = {"text": self.preference, "terms": list(self.preference_terms), "replaces": list(self.replaces)}
        if self.chart_style:
            record["chartStyle"] = {"kind": self.chart_style[0], "options": dict(self.chart_style[1])}
        return record


def saved_answers(value: Any) -> list[Mapping[str, Any]]:
    """요청의 ``savedAnswers``(최근에 저장한 것부터) 중 형식이 맞는 MAX_SAVED_ANSWERS개."""
    answers = [item for item in (value if isinstance(value, list) else [])
               if isinstance(item, Mapping) and isinstance(item.get("runId"), str)
               and isinstance(item.get("question"), str) and item["question"].strip()]
    return answers[:MAX_SAVED_ANSWERS]


def _saved_number(number: Any, saved: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """모델이 말한 저장한 답 번호(1부터). 목록에 없는 번호는 없는 것으로 본다."""
    if isinstance(number, int) and not isinstance(number, bool) and 1 <= number <= len(saved):
        return saved[number - 1]
    return None


def _previous_turn(number: Any, turns: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """모델이 가리킨 이전 질문(번호는 1부터). 한 메시지의 여러 질문 중 하나를 고치는 말이 그 질문의 실행·결과·대시보드 카드에 이어지게 한다.
    목록에 없거나 비었으면 가장 최근 질문이다."""
    if isinstance(number, int) and not isinstance(number, bool) and 1 <= number <= len(turns):
        return turns[number - 1]
    return turns[-1]


def _dashboard_name(answer: Mapping[str, Any]) -> str | None:
    name = answer.get("dashboardName")
    return name.strip()[:MAX_DASHBOARD_NAME] if isinstance(name, str) and name.strip() else None


def previous_turns(value: Any) -> list[Mapping[str, Any]]:
    """요청의 ``previousTurns``(오래된 것부터) 중 형식이 맞는 마지막 MAX_TURNS개. 질문·답 글은 MAX_TEXT자로 자른다.
    ``answer``(그 차례의 답 문장)와 ``rowCount``는 모델이 이전 답을 읽는 데 쓰고, ``result``(컬럼과 저장 행)는 비교에만,
    ``query``(그 답의 질의: 모델이 쓴 원래 질의, 없으면 실행한 질의)는 정정의 계획 참고에만 쓴다(둘 다 말을 읽는 모델에는 보내지 않는다)."""
    turns = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, Mapping) and isinstance(item.get("question"), str) and item["question"].strip():
            turn = {"question": item["question"].strip()[:MAX_TEXT]}
            if isinstance(item.get("runId"), str):
                turn["runId"] = item["runId"]
            if isinstance(item.get("approach"), str) and item["approach"].strip():
                turn["approach"] = item["approach"].strip()[:MAX_TEXT]
            assumptions = [str(text)[:200] for text in item.get("assumptions") or [] if isinstance(text, str)][:3]
            if assumptions:
                turn["assumptions"] = assumptions
            if isinstance(item.get("answer"), str) and item["answer"].strip():
                turn["answer"] = item["answer"].strip()[:MAX_TEXT]
            if isinstance(item.get("rowCount"), int) and not isinstance(item["rowCount"], bool) and item["rowCount"] >= 0:
                turn["rowCount"] = item["rowCount"]
            if isinstance(item.get("query"), str) and item["query"].strip():
                turn["query"] = item["query"].strip()
            result = _turn_result(item.get("result"), turn.get("rowCount"))
            if result is not None:
                turn["result"] = result
            turns.append(turn)
    return turns[-MAX_TURNS:]


def resolve(provider: Any, message: str, turns: Sequence[Mapping[str, Any]], split: bool = True,
            saved: Sequence[Mapping[str, Any]] = (), correction_of: str | None = None) -> FollowUp:
    """이번 말(``message``)을 이전 질문들로 읽는다. provider가 없거나 답이 쓸 수 없으면 새 질문이다.
    ``split``이면 이전 질문이 없어도 읽어 따로 계산할 질문이 둘 이상인지 본다. 아니면 이전 질문이 없을 때 읽지 않는다
    (이미 나눈 질문 하나를 계산할 때).
    ``correction_of``: 사용자가 답 아래 "정정"으로 보낸 말이면 그 답의 실행 id. 어느 답을 고치는지는 화면이 아는 사실이므로
    모델이 추측하지 않는다: 이전 질문 목록에 그 답이 있으면 이어 묻는 말(FOLLOW_UP)이어도 그 답의 정정(CORRECTION)으로 읽는다.
    새 질문(NEW)과 대시보드 요청(DASHBOARD)은 모델이 읽은 그대로이고, 목록에 없는 답이면 쓰지 않는다."""
    if provider is None or (not turns and not split):
        return FollowUp(question=message)
    # 실행 id, 결과 행, 질의는 모델에 보내지 않는다(결과 행은 직전 결과 비교에, 질의는 정정의 계획 참고에만 쓴다). 번호(1부터, 오래된 것이 1)로 어느 질문을 고치는지 가리키게 한다.
    corrected = next((number for number, turn in enumerate(turns, 1) if correction_of and turn.get("runId") == correction_of), None)
    document: dict[str, Any] = {"previousTurns": [{"number": number, **{key: value for key, value in turn.items() if key not in ("runId", "result", "query")}}
                                                  for number, turn in enumerate(turns, 1)],
                                "message": message}
    if corrected is not None:
        document["correcting"] = corrected
    if saved:
        # 고를 때 볼 것: 질문과, 그 답이 읽은 데이터와 적용한 기간(저장된 기록 그대로). 결과 행은 보내지 않는다.
        document["savedAnswers"] = [{"number": number, "question": item["question"].strip()[:MAX_TEXT],
                                     **{key: item[key] for key in ("data", "periods") if isinstance(item.get(key), list) and item[key]}}
                                    for number, item in enumerate(saved, 1)]
    try:
        answer = provider.complete_json(JsonRequest(name="follow_up", instructions=_INSTRUCTIONS,
                                                    input_text=json.dumps(document, ensure_ascii=False, separators=(",", ":")), schema=_SCHEMA))
    except LlmError:
        return FollowUp(question=message)
    kind = answer.get("kind") if answer.get("kind") in (NEW, CORRECTION, FOLLOW_UP, DASHBOARD) else NEW
    if corrected is not None and kind == FOLLOW_UP:
        kind = CORRECTION
    if kind == DASHBOARD:
        picked = {item["runId"]: item for item in (_saved_number(number, saved) for number in answer.get("savedNumbers") or []) if item}
        if picked:
            # 저장한 답들을 넣어 달라는 말: 그 답들 자체를 카드로 넣는다(다시 계산하지 않는다).
            return FollowUp(question=message, kind=DASHBOARD, dashboard_name=_dashboard_name(answer), dashboard_run_ids=tuple(picked))
    # 저장한 답과 같은 것을 묻는 말. 규칙을 말하는 말은 계획이 읽어야 하므로 그대로 계산한다.
    same = _saved_number(answer.get("savedNumber"), saved) if kind in (NEW, FOLLOW_UP) and not answer.get("rule") else None
    if not turns:
        # 채팅의 첫 메시지: 기댈 이전 질문이 없다. 질문 나누기와 저장한 답만 쓴다.
        questions, dashboards, skipped = _questions(answer, message, saved) if split else ((), (), ())
        if questions or same is None:
            return FollowUp(question=message, questions=questions, dashboards=dashboards, skipped=skipped)
        return FollowUp(question=same["question"].strip(), saved=same)
    if kind == DASHBOARD:
        # 앞 답을 대시보드에 넣어 달라는 말뿐: 질문은 앞 답의 것이고 다시 계산하지 않는다(sidecar가 DASHBOARD_ADD로 돌려준다).
        latest = turns[-1]
        return FollowUp(question=latest["question"], kind=DASHBOARD, previous_question=latest["question"], previous_run_id=latest.get("runId"),
                        dashboard_name=_dashboard_name(answer))
    question = answer.get("question") if isinstance(answer.get("question"), str) and answer["question"].strip() else message
    rule = answer.get("rule").strip()[:MAX_TEXT] if isinstance(answer.get("rule"), str) and answer["rule"].strip() else None
    preference, terms = _preference(answer.get("preference")) if kind in (CORRECTION, NEW) and rule is None else (None, ())
    questions, dashboards, skipped = _questions(answer, message, saved) if split and kind in (NEW, FOLLOW_UP) else ((), (), ())
    if preference is not None:
        same = None
    if same is not None:
        question = same["question"]
    if questions:
        # 따로 계산할 질문이 둘 이상: 각 질문은 이미 혼자 계산할 수 있게 쓰였다. 규칙은 그대로 남기고(메모에 더한다) 선호는 배우지 않는다.
        return FollowUp(question=message, kind=kind, rule=rule, questions=questions, dashboards=dashboards, skipped=skipped)
    if kind == NEW:
        return FollowUp(question=question.strip() if same is not None else message, rule=rule, preference=preference,
                        preference_terms=terms, saved=same)
    change = answer.get("change").strip()[:200] if isinstance(answer.get("change"), str) and answer["change"].strip() else None
    latest = turns[corrected - 1] if corrected is not None else _previous_turn(answer.get("previousNumber"), turns)
    # 차트 모양은 답을 고치는 말(CORRECTION)에서만 배운다: 이어지는 새 질문(FOLLOW_UP)의 모양 요청은 그 질문의 차트 요청이다.
    style = style_from_follow_up(answer.get("chartStyle")) if kind == CORRECTION else None
    return FollowUp(question=question.strip()[:MAX_TEXT * 2], kind=kind, change=change, previous_question=latest["question"],
                    previous_run_id=latest.get("runId"), rule=rule, preference=preference, preference_terms=terms, chart_style=style,
                    previous_result=latest.get("result"), previous_query=latest.get("query"), saved=same)


def _quotes(text: str, period: str) -> bool:
    """``text``에 ``period``가 그 말 그대로 있는지. 숫자 중간부터(까지)의 일치는 아니다("11월" 안의 "1월")."""
    before = r"(?<!\d)" if period[0].isdigit() else ""
    after = r"(?!\d)" if period[-1].isdigit() else ""
    return re.search(before + re.escape(period) + after, text) is not None


def _complete_question(item: Mapping[str, Any], period: str | None, message: str) -> str:
    """나눈 질문 하나의 문장. 이 결과에 걸리는 메시지의 말(공통 기간, 그리는 방식)이 문장에 없으면 뒤에 괄호로 붙인다: 기간이
    빠지면 전체 기간으로 계산되고, 그리는 방식이 빠지면 "경로 수"가 경로별 표가 되는 것처럼 묻는 것이 달라진다.
    메시지에 실제로 있는 말만 붙인다(모델이 지어낸 말은 붙이지 않는다)."""
    question = item["question"].strip()[:MAX_TEXT * 2]
    chart = item.get("chartWords")
    chart = chart.strip() if isinstance(chart, str) and chart.strip() and _quotes(message, chart.strip()) else None
    added = [words for words in (period if item.get("usesSharedPeriod") is not False else None, chart)
             if words is not None and not _quotes(question, words)]
    return f"{question} ({', '.join(added)})" if added else question


def _questions(answer: Mapping[str, Any], message: str,
               saved: Sequence[Mapping[str, Any]] = ()) -> tuple[tuple[SubQuestion, ...], tuple[DashboardTarget, ...], tuple[str, ...]]:
    """모델이 나눈 질문들. 쓸 수 있는 질문이 둘 이상일 때만 돌려준다(하나면 지금처럼 그 말 하나로 계산한다).
    MAX_QUESTIONS개까지 계산하고 나머지 문장은 skipped로. 기대는 번호는 이 메시지의 앞 질문만 남기고, 대시보드 key는 정의된 묶음만 남긴다."""
    items = [item for item in answer.get("questions") or [] if isinstance(item, Mapping)
             and isinstance(item.get("question"), str) and item["question"].strip()]
    if len(items) < 2:
        return (), (), ()
    targets: dict[str, DashboardTarget] = {}
    for item in answer.get("dashboards") or []:
        if not isinstance(item, Mapping) or not isinstance(item.get("key"), str) or not item["key"].strip():
            continue
        key = item["key"].strip()[:MAX_DASHBOARD_KEY]
        name = item.get("name").strip()[:MAX_DASHBOARD_NAME] if isinstance(item.get("name"), str) and item["name"].strip() else None
        targets.setdefault(key, DashboardTarget(key=key, name=name))
    # 공통 기간은 메시지에 실제로 있는 말일 때만 쓴다(모델이 지어낸 기간을 붙이지 않는다).
    period = answer.get("sharedPeriod")
    period = period.strip() if isinstance(period, str) and period.strip() and _quotes(message, period.strip()) else None
    kept, skipped = items[:MAX_QUESTIONS], tuple(_complete_question(item, period, message) for item in items[MAX_QUESTIONS:])
    questions = []
    for index, item in enumerate(kept):
        # 모델은 1부터 센다. 이 질문보다 앞의 질문만 기댈 수 있다.
        depends = sorted({number - 1 for number in item.get("dependsOn") or []
                          if isinstance(number, int) and not isinstance(number, bool) and 1 <= number <= index})
        key = item.get("dashboard").strip()[:MAX_DASHBOARD_KEY] if isinstance(item.get("dashboard"), str) and item["dashboard"].strip() else None
        dashboard = key if key in targets else None
        section = item.get("section") if dashboard and item.get("section") in DASHBOARD_SECTIONS else None
        # 저장한 답과 같은 결과는 그 답의 질문 그대로 보낸다(데스크톱이 글자가 같은 저장한 답을 다시 쓴다). 이번 말이 그리는 방식을
        # 정한 결과는 그 말이 빠지지 않게 평소대로 만든다.
        same = _saved_number(item.get("savedNumber"), saved) if not depends and not item.get("chartWords") else None
        text = same["question"].strip() if same is not None else _complete_question(item, period, message)
        questions.append(SubQuestion(question=text, depends_on=tuple(depends),
                                     dashboard=dashboard, section=section))
    used = {question.dashboard for question in questions if question.dashboard}
    return tuple(questions), tuple(target for key, target in targets.items() if key in used), skipped


def _turn_result(value: Any, row_count: Any) -> Mapping[str, Any] | None:
    """차례의 결과 ``{columns, rows}``를 비교용 ``{columns, rows, rowCount}``로. 형식이 다르거나 행이 상한보다 많으면 None."""
    if not isinstance(value, Mapping) or not isinstance(row_count, int):
        return None
    columns, rows = value.get("columns"), value.get("rows")
    if not isinstance(columns, list) or not all(isinstance(column, str) for column in columns):
        return None
    if not isinstance(rows, list) or len(rows) > MAX_RESULT_ROWS or not all(isinstance(row, Mapping) for row in rows):
        return None
    return {"columns": list(columns), "rows": [dict(row) for row in rows], "rowCount": row_count}


def _preference(value: Any) -> tuple[str | None, tuple[str, ...]]:
    """모델이 돌려준 선호: 문장과, 다루는 용어가 하나 이상 있어야 쓴다(용어가 없으면 다음 질문에 고를 수 없다)."""
    from answer_preferences import clean_terms, clean_text

    if not isinstance(value, Mapping):
        return None, ()
    text, terms = clean_text(value.get("text")), clean_terms(value.get("terms"))
    return (text, terms) if text and terms else (None, ())
