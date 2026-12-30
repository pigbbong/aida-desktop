"""한 메시지의 여러 질문을 어떤 순서로 계산할지 정하는 sidecar 명령 ``group-schedule``.

메시지를 읽은 sidecar가 따로 계산할 질문이 둘 이상이라고 돌려주면(``requestSplit``), 데스크톱은 이 명령을 하나 띄우고
줄 단위 JSON으로 주고받는다. 무엇을 언제 시작할지, 동시에 몇 개를 돌릴지, 앞 질문의 답을 기다릴지·실패로 둘지, 취소되면
기다리던 질문을 어떻게 끝낼지는 모두 여기서 정한다. 데스크톱은 그 지시대로 질문마다 지금의 ``analyze`` sidecar를 띄우고
(프로세스 추적·취소·시간 상한), 답을 저장하고, 저장한 결과를 알려 준다. 실패한 질문 하나를 다시 계산할 때도 같은 명령을 거쳐
앞 질문의 답이 있는지 같은 기준으로 확인한다. 계약 fixture: ``tests/fixtures/contracts/analysis-group-schedule.json``.

데스크톱 → 여기 (첫 줄): ``groupId``, ``text``(원래 메시지), ``questions``, ``skipped``, ``answers``.
- 처음 실행: ``questions``는 나눈 질문 전부(``question``, ``dependsOn``), 번호는 순서대로. 상한을 넘은 질문은 ``skipped`` 앞에 둔다.
- 다시 계산: ``total``(묶음의 질문 수)과 ``questions`` 하나(``index`` 포함), ``answers``는 저장돼 있는 앞 질문의 답(``index``, ``turn``).
데스크톱 → 여기 (다음 줄들): ``SAVED``(``index``, ``turn``: 저장한 답의 이전 대화 항목), ``FAILED``, ``CANCELED``(``index``), ``CANCEL``.
여기 → 데스크톱: ``PLAN``(계산할 질문들) 한 번, ``START``(``index``, ``requestGroup``, 앞 질문에 기대면 ``previousTurns``),
``END``(계산하지 않고 끝낸 질문: ``status`` FAILED·CANCELED, ``error``), 끝나면 ``DONE``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping, TypedDict

from follow_up import MAX_QUESTIONS, MAX_TEXT
from request_group import MAX_GROUP_ID, MAX_GROUP_TEXT

try:  # 패키징된 sidecar에는 LangGraph가 설치되며, fallback은 소스 테스트를 가볍게 유지한다(analysis_agent와 같다).
    from langgraph.graph import END, StateGraph

    LANGGRAPH_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only before sidecar dependencies are installed.
    END = "__end__"
    StateGraph = None  # type: ignore[assignment,misc]
    LANGGRAPH_AVAILABLE = False

# 동시에 계산하는 질문 수(2026-12-02 사용자 결정): 모델 API 한도와 원본 DB 부하를 고려했다.
MAX_CONCURRENT = 3
DEPENDENCY_FAILED = "This question needs the answer to an earlier question in the same message, which could not be computed."


class QuestionState(Enum):
    WAITING = "WAITING"
    RUNNING = "RUNNING"
    SAVED = "SAVED"
    FAILED = "FAILED"
    CANCELED = "CANCELED"


@dataclass(frozen=True)
class GroupQuestion:
    index: int
    question: str
    depends_on: tuple[int, ...]


@dataclass
class GroupSchedule:
    """묶음 하나의 실행 상태. ``decide()``가 지금 할 일을, ``apply()``가 데스크톱이 알린 결과를 반영한다."""

    group_id: str
    text: str
    total: int
    skipped: tuple[str, ...]
    questions: tuple[GroupQuestion, ...]
    states: dict[int, QuestionState]
    answers: dict[int, Mapping[str, Any]] = field(default_factory=dict)
    canceled: bool = False

    def plan(self) -> dict[str, Any]:
        return {"type": "PLAN", "total": self.total, "skipped": list(self.skipped),
                "questions": [{"index": item.index, "question": item.question, "dependsOn": list(item.depends_on)} for item in self.questions]}

    def decide(self) -> list[dict[str, Any]]:
        """지금 보낼 지시들(질문 순서). 취소됐으면 기다리던 질문을 모두 취소로 끝낸다. 앞 질문이 실패·취소됐거나 그 답이
        없는(다시 계산인데 저장된 답이 없음) 질문은 계산하지 않고 실패로 끝낸다 — 앞에서 실패로 정한 질문에 기대는 뒤 질문도
        같은 차례에 실패가 된다. 앞 질문의 답이 모두 있는 질문만, 실행 중인 수와 합쳐 MAX_CONCURRENT까지 시작한다.
        기다리거나 실행 중인 질문이 없으면 마지막에 DONE."""
        commands: list[dict[str, Any]] = []
        running = sum(1 for state in self.states.values() if state is QuestionState.RUNNING)
        for item in self.questions:
            if self.states[item.index] is not QuestionState.WAITING:
                continue
            if self.canceled:
                self.states[item.index] = QuestionState.CANCELED
                commands.append({"type": "END", "index": item.index, "status": "CANCELED"})
                continue
            if any(self._broken(earlier) for earlier in item.depends_on):
                self.states[item.index] = QuestionState.FAILED
                commands.append({"type": "END", "index": item.index, "status": "FAILED", "error": DEPENDENCY_FAILED})
                continue
            if running < MAX_CONCURRENT and all(earlier in self.answers for earlier in item.depends_on):
                self.states[item.index] = QuestionState.RUNNING
                running += 1
                commands.append(self._start(item))
        if all(state not in (QuestionState.WAITING, QuestionState.RUNNING) for state in self.states.values()):
            commands.append({"type": "DONE"})
        return commands

    def apply(self, message: Mapping[str, Any]) -> None:
        """데스크톱이 알린 결과 하나. 실행 중이 아닌 질문의 결과나 모르는 형식은 ValueError(데스크톱이 만든 값이다)."""
        kind = message.get("type")
        if kind == "CANCEL":
            self.canceled = True
            return
        index = message.get("index")
        if kind not in ("SAVED", "FAILED", "CANCELED") or not _count(index) or self.states.get(index) is not QuestionState.RUNNING:
            raise ValueError("The desktop reported a result for a question that is not running.")
        if kind == "SAVED":
            turn = message.get("turn")
            if not isinstance(turn, Mapping):
                raise ValueError("A saved question must carry its earlier-turn record.")
            self.answers[index] = turn
        self.states[index] = QuestionState(kind)

    def _broken(self, earlier: int) -> bool:
        if earlier in self.answers:
            return False
        state = self.states.get(earlier)
        # 이 묶음에서 계산하지 않는 앞 질문(다시 계산인데 저장된 답이 없음)은 기다려도 오지 않는다.
        return state is None or state in (QuestionState.FAILED, QuestionState.CANCELED)

    def _start(self, item: GroupQuestion) -> dict[str, Any]:
        group: dict[str, Any] = {"id": self.group_id, "text": self.text, "index": item.index, "total": self.total, "dependsOn": list(item.depends_on)}
        if self.skipped:
            group["skipped"] = list(self.skipped)
        command: dict[str, Any] = {"type": "START", "index": item.index, "requestGroup": group}
        if item.depends_on:
            # 앞 질문에 기대는 질문은 그 답들만 이전 대화로 읽는다(질문 순서).
            command["previousTurns"] = [dict(self.answers[earlier]) for earlier in item.depends_on]
        return command


def schedule_from_payload(value: Any) -> GroupSchedule:
    """데스크톱의 첫 줄을 검사해 실행 상태로. 형식이 틀리면 ValueError."""
    if not isinstance(value, Mapping):
        raise ValueError("The group schedule request must be an object.")
    group_id, text = value.get("groupId"), value.get("text")
    if not isinstance(group_id, str) or not group_id.strip() or len(group_id) > MAX_GROUP_ID:
        raise ValueError("groupId must be a short non-empty string.")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_GROUP_TEXT:
        raise ValueError("text must contain 1 to 4,000 characters.")
    raw_questions, raw_skipped = value.get("questions"), value.get("skipped", [])
    if not isinstance(raw_questions, list) or not raw_questions or not all(isinstance(item, Mapping) for item in raw_questions):
        raise ValueError("questions must list the group's questions.")
    if not isinstance(raw_skipped, list) or not all(_question_text(item) for item in raw_skipped):
        raise ValueError("skipped must list question texts.")
    skipped = [item.strip() for item in raw_skipped]
    if "total" in value:
        total = value.get("total")
        if not _count(total) or not 2 <= total <= MAX_QUESTIONS:
            raise ValueError(f"total must be between 2 and {MAX_QUESTIONS}.")
        indexed = [(item.get("index"), item) for item in raw_questions]
        if not all(_count(index) and 0 <= index < total for index, _ in indexed) or len({index for index, _ in indexed}) != len(indexed):
            raise ValueError("Each question must have its own number within the group.")
    else:
        # 처음 실행: 순서대로 번호를 매기고, 상한을 넘은 질문은 계산하지 않고 남긴다.
        skipped = [str(item.get("question", "")).strip() for item in raw_questions[MAX_QUESTIONS:]] + skipped
        indexed = list(enumerate(raw_questions[:MAX_QUESTIONS]))
        total = len(indexed)
    questions = []
    for index, item in sorted(indexed, key=lambda pair: pair[0]):
        question, depends = item.get("question"), item.get("dependsOn", [])
        if not _question_text(question) or not isinstance(depends, list) or not all(_count(number) for number in depends):
            raise ValueError("Each question needs its text and the earlier questions it depends on.")
        # 기대는 질문은 앞 질문만 남긴다: 뒤나 자기 자신을 기다리며 시작하지 못하는 질문이 없게 한다.
        questions.append(GroupQuestion(index, question.strip(), tuple(sorted({number for number in depends if number < index}))))
    raw_answers = value.get("answers", [])
    if not isinstance(raw_answers, list) or not all(isinstance(item, Mapping) and _count(item.get("index")) and isinstance(item.get("turn"), Mapping)
                                                     for item in raw_answers):
        raise ValueError("answers must list saved earlier answers with their numbers.")
    answers = {item["index"]: item["turn"] for item in raw_answers if item["index"] < total}
    return GroupSchedule(group_id=group_id, text=text.strip(), total=total, skipped=tuple(skipped), questions=tuple(questions),
                         states={item.index: QuestionState.WAITING for item in questions}, answers=answers)


class ScheduleState(TypedDict, total=False):
    """그래프 한 차례의 상태: 묶음 실행 상태, 데스크톱이 알린 결과(첫 차례는 없음), 그 결과로 정한 지시들."""

    schedule: GroupSchedule
    message: Mapping[str, Any] | None
    commands: list[dict[str, Any]]


def _apply_node(state: ScheduleState) -> ScheduleState:
    message = state.get("message")
    if message is not None:
        state["schedule"].apply(message)
    return {}


def _decide_node(state: ScheduleState) -> ScheduleState:
    return {"commands": state["schedule"].decide()}


def _build_graph() -> Any | None:
    """결과 반영 → 다음 지시 결정. 데스크톱의 결과 하나마다 한 차례 돈다(모델 호출 없음)."""
    if not LANGGRAPH_AVAILABLE:
        return None
    assert StateGraph is not None
    graph = StateGraph(ScheduleState)
    graph.add_node("apply", _apply_node)
    graph.add_node("decide", _decide_node)
    graph.set_entry_point("apply")
    graph.add_edge("apply", "decide")
    graph.add_edge("decide", END)
    return graph.compile()


def run_group_schedule(first: Mapping[str, Any], read_line: Callable[[], str | None], write: Callable[[Mapping[str, Any]], None]) -> None:
    """데스크톱과 줄을 주고받으며 묶음을 끝까지 정한다. 데스크톱이 입력을 닫으면(EOF, None) 조용히 끝낸다."""
    schedule = schedule_from_payload(first)
    graph = _build_graph()
    write(schedule.plan())
    message: Mapping[str, Any] | None = None
    while True:
        state: ScheduleState = {"schedule": schedule, "message": message}
        if graph is not None:
            commands = graph.invoke(state)["commands"]
        else:
            _apply_node(state)
            commands = _decide_node(state)["commands"]
        for command in commands:
            write(command)
        if commands and commands[-1]["type"] == "DONE":
            return
        line = read_line()
        if line is None:
            return
        parsed = json.loads(line)
        if not isinstance(parsed, Mapping):
            raise ValueError("The desktop sent a message that is not an object.")
        message = parsed


def _question_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= MAX_TEXT * 2


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
