"""모델이 계획하는 planner의 공통 부분: 요청 하나의 메모·가정, 다음 단계 판단(차트, 대시보드), 답 힌트, "왜?" 질문과
"답할 데이터 없음", 자동 수정 상한과 수정 기록, 계획 요약, 모델에게 보내는 카탈로그 문서.

계획 자체는 ``sql_planning.SqlPlanningModel``이 쓴다(소스 엔진의 읽기 전용 SELECT 하나). 모델이 블록 계획을 쓰던
경로는 2026-12-14에 걷어냈다: 모델이 연결된 질문은 SQL 경로로만 답하고, 갈 수 없으면 sidecar가 이유를 말하고 끝낸다.
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Callable, Mapping, Sequence

from analysis_agent import PlannerRequest, PlannerSource
from analysis_engine import AnalysisError, AnalysisPlan
from chart_styles import look_schema
from llm_provider import LlmError, LlmErrorKind, LlmProvider
from sidecar_protocol import plan_payload
from user_time import user_zone

MAX_FIELDS_PER_SOURCE = 120
MAX_DESCRIPTION_CHARACTERS = 300
MAX_VALUE_MEANINGS_PER_FIELD = 50
MAX_NOTES = 12
MAX_NOTE_CHARACTERS = 300
MAX_COLUMN_LABELS = 40

# 모델 답 schema에서 planner 호출들이 함께 쓰는 칸(sql_planning의 테이블 선택·질의·단일 호출 schema가 가져다 쓴다).
SHARED_ANSWER_PROPERTIES: Mapping[str, Any] = {
    # 원인·이유를 묻는 질문인지. 그렇다면 계획하지 않고 비교 집계 질문을 제안한다(WhyQuestionError).
    "whyQuestion": {"type": "boolean"},
    "compareSuggestions": {"type": "array", "items": {"type": "string"}},
    # 사용자가 이 답을 대시보드에 넣어 달라고 했는지와 말한 대시보드 이름(데스크톱이 답을 저장한 뒤 카드로 추가한다).
    "wantsDashboard": {"type": "boolean"},
    "dashboardName": {"type": ["string", "null"]},
    "chartRequest": {
        "type": ["object", "null"],
        "properties": {
            "type": {"type": "string"},
            # type이 table이고 route.chart가 false일 때: 표를 요청한 사용자의 말 그대로(요청 문장에 있어야 받는다).
            "quote": {"type": "string"},
            "x": {"type": "string"}, "y": {"type": "array", "items": {"type": "string"}},
            "series": {"type": "string"}, "size": {"type": "string"},
            "hierarchy": {"type": "array", "items": {"type": "string"}},
            "orientation": {"type": "string", "enum": ["vertical", "horizontal"]},
            "stack": {"type": "boolean"}, "donut": {"type": "boolean"},
            "sort": {"type": "string", "enum": ["asc", "desc"]},
            "colors": {"type": "array", "items": {"type": "string"}},
            "title": {"type": "string"},
            # 100% 누적(막대·영역), 콤보의 보조 축과 선으로 그릴 측정값.
            "percent": {"type": "boolean"}, "secondaryAxis": {"type": "boolean"},
            "lines": {"type": "array", "items": {"type": "string"}},
            **look_schema(),
            # 사용자가 말했지만 모양 옵션 목록에 없는 모양(사용자의 말 그대로). 화면이 기본 모양으로 그렸다고 알린다.
            "unsupportedLooks": {"type": "array", "items": {"type": "string"}},
        },
    },
    # 사용자가 차트 종류를 말하지 않았을 때 모델이 이 결과에 가장 알맞다고 고른 차트(종류와 축만, 이유 없음).
    # 차트 builder가 실제 결과로 그릴 수 있는지 확인하고, 안 되면 결과 모양 규칙으로 그린다(chart_builder.build_chart).
    "chartChoice": {
        "type": ["object", "null"],
        "properties": {
            "type": {"type": "string"},
            "x": {"type": "string"}, "y": {"type": "array", "items": {"type": "string"}},
            "series": {"type": "string"},
            "hierarchy": {"type": "array", "items": {"type": "string"}},
            "orientation": {"type": "string", "enum": ["vertical", "horizontal"]},
            "stack": {"type": "boolean"}, "donut": {"type": "boolean"}, "percent": {"type": "boolean"},
            "lines": {"type": "array", "items": {"type": "string"}},
        },
    },
    "columnLabels": {"type": "object", "additionalProperties": {"type": "string"}},
}


_HANGUL = re.compile(r"[가-힣]")
MAX_DASHBOARD_NAME = 80

# 검증된 예시(데스크톱의 ``verifiedExamples``: 사용자가 저장했거나 AIDA 검사를 깨끗하게 통과한 이전 답과 그 질의):
# 요청당 고려하는 후보 수와 모델에 보내는 수. SQL과 MongoDB planner가 같은 규칙으로 고른다.
MAX_EXAMPLE_POOL = 30
MAX_EXAMPLES = 2


def example_pool(examples: Sequence[Any]) -> list[dict[str, Any]]:
    """요청의 예시 후보: 객체인 항목만, 데스크톱이 보낸 순서(저장한 답 먼저, 그다음 새것부터)로 ``MAX_EXAMPLE_POOL``개."""
    return [dict(item) for item in examples if isinstance(item, Mapping)][:MAX_EXAMPLE_POOL]


def similar_examples(pool: Sequence[Mapping[str, Any]], request_text: str) -> list[Mapping[str, Any]]:
    """질문이 요청과 가장 많은 단어를 공유하는 예시 최대 ``MAX_EXAMPLES``개(하나도 겹치지 않으면 보내지 않는다).
    겹침이 같으면 사용자가 둔 것(checkedBy USER)이 AIDA 검사를 통과한 것(AIDA)보다 먼저 오고, 그다음은 후보 순서(새것)."""
    words = _example_words(request_text)
    scored = sorted(((len(words & _example_words(str(item.get("question", "")))), item.get("checkedBy") != "AIDA", -index)
                     for index, item in enumerate(pool)), reverse=True)
    return [pool[-index] for score, _, index in scored[:MAX_EXAMPLES] if score > 0]


def checked_by(item: Mapping[str, Any]) -> str:
    """예시를 확인한 쪽: AIDA라고 적힌 것만 AIDA, 나머지는 사용자가 저장한 답(USER)."""
    return "AIDA" if item.get("checkedBy") == "AIDA" else "USER"


def _example_words(text: str) -> set[str]:
    return {word for word in re.findall(r"[0-9A-Za-z가-힣]+", text.lower()) if len(word) > 1}


CHART_CHOICE_KEYS = ("type", "x", "y", "series", "hierarchy", "orientation", "stack", "donut", "percent", "lines")


def chart_choice_from(answer: Mapping[str, Any]) -> dict[str, Any] | None:
    """모델 답의 ``chartChoice``: 종류 이름이 있는 것만, 알려진 칸만 남긴다(모양 옵션·제목·이유는 받지 않는다). 없으면 None."""
    choice = answer.get("chartChoice")
    if not isinstance(choice, Mapping) or not isinstance(choice.get("type"), str) or not choice["type"].strip():
        return None
    return {key: choice[key] for key in CHART_CHOICE_KEYS if key in choice}


def route_from(answer: Mapping[str, Any]) -> dict[str, Any]:
    """모델 답의 다음 단계 판단: 차트, 대시보드에 넣기(사용자가 말할 때만)와 말한 대시보드 이름. 계획 모델들이 함께 쓴다."""
    route: dict[str, Any] = {"chart": answer.get("wantsChart") is True}
    if answer.get("wantsDashboard") is True:
        route["dashboard"] = True
        name = answer.get("dashboardName")
        if isinstance(name, str) and name.strip():
            route["dashboardName"] = name.strip()[:MAX_DASHBOARD_NAME]
    return route


# 결과를 표로 보여 달라고 형식을 지정하는 말(한국어·영어): "표로", "표 형태로", "테이블로 정리", "as a table". 순위·범위·대상을 말하는 표현("상위 3곳",
# "orders 테이블의 매출")이나 "대표", "표시"처럼 글자만 겹치는 말은 형식을 지정하는 말이 아니다. 표를 가리키는 말 바로 뒤에 형식 표지가 오는 꼴만 센다.
_NAMES_A_TABLE_FORMAT = re.compile(
    r"(?<![가-힣])(?:표\s*(?:로|으로|를|에|형태|형식|모양|처럼)|테이블\s*(?:로|으로|형태|형식|모양|처럼))"
    r"|(?<![a-z])(?:(?:as|in)\s+(?:a\s+)?(?:table|tabular)|table\s+(?:format|form)|tabular)(?![a-z])",
    re.IGNORECASE,
)


def _asks_for_table(quote: Any, text: str) -> bool:
    """``quote``가 요청 문장 ``text`` 속 말이면서, 그 자리에서 표 형식을 지정하는 말인지(둘 다여야 사용자의 표 요청 근거다).
    공백·대소문자만 맞춰 비교한다(``calculation_overrides``의 근거 표현 확인과 같은 방식). 단어 경계는 인용문만 떼어 보지 않고 원문 속
    위치에서 본다: "대표로"에서 잘라 낸 "표로"는 앞 글자가 "대"라 거르고, "매출을 표로 보여줘"의 "표로"는 받는다."""
    if not isinstance(quote, str) or not quote.strip():
        return False
    normal_text, normal_quote = " ".join(text.lower().split()), " ".join(quote.lower().split())
    # 인용문이 원문에서 차지하는 모든 구간에서, 그 구간 안에서 시작해 구간 안에서 끝나는 표 표현이 있는지 본다. 구간마다 그 자리에서 맞춰 보므로
    # 원문의 앞 낱말이 다른 일치("in tabular")와 겹쳐도 인용문 자신의 표현("tabular")을 놓치지 않고, 앞뒤 경계는 원문 글자로 확인한다.
    at = normal_text.find(normal_quote)
    while at >= 0:
        end = at + len(normal_quote)
        for start in range(at, end):
            found = _NAMES_A_TABLE_FORMAT.match(normal_text, start)
            if found and found.end() <= end:
                return True
        at = normal_text.find(normal_quote, at + 1)
    return False


def chart_request_from(answer: Mapping[str, Any], routing: Mapping[str, Any], request_text: str) -> dict[str, Any] | None:
    """모델 답의 ``chartRequest``: 차트를 요청했을 때(route.chart) 사용자가 말한 것. 표로 보여 달라는 말(``type: table``)은 차트 요청이
    아니라 route.chart가 false여도 사용자가 정한 표현이므로 남기되, 모델이 그 말을 ``quote``로 내고 그것이 요청 문장에 실제로 있을 때만
    받는다(표를 말하지 않은 질문에 모델이 "목록으로 본다"는 뜻으로 table을 내거나, "상위 3곳" 같은 요청 속 다른 말을 인용하는 것을 사용자의 요청으로 믿지
    않는다). 표 형식을 지정하는 말인지는 `_NAMES_A_TABLE_FORMAT`으로 확인한다. ``quote``는 검사용이라 뺀다."""
    chart = answer.get("chartRequest")
    if not isinstance(chart, Mapping):
        return None
    request = {key: value for key, value in chart.items() if key != "quote"}
    if routing["chart"]:
        return request
    if str(request.get("type", "")).strip().lower() == "table" and _asks_for_table(chart.get("quote"), request_text):
        return request
    return None


def reason_for_user(reason: Any, request_text: str) -> str | None:
    """사용자에게 보이는 모델의 cannotAnswerReason. 없거나 사용자 언어가 아니면(한국어 질문에
    영어 답) None이며, 그때 화면은 자기 문장을 대신 보여 준다."""
    if not isinstance(reason, str) or not reason.strip():
        return None
    if _HANGUL.search(request_text) and not _HANGUL.search(reason):
        return None
    return reason.strip()[:MAX_NOTE_CHARACTERS]


class NoMatchingDataError(AnalysisError):
    """모델이 요청에 답할 프로젝트 데이터를 찾지 못했다(실패가 아닌 유효한 답)."""

    def __init__(self, reason: str | None) -> None:
        self.reason = reason
        super().__init__("The GPT model found no project data that answers this request." + (f" {reason}" if reason else ""))


# 되묻는 질문: 그 텍스트와 제시하는 각 답(2개에서 MAX_CLARIFICATION_OPTIONS개), 제한된 길이.
MAX_CLARIFICATION_CHARACTERS = 300
MAX_CLARIFICATION_OPTION_CHARACTERS = 80
MAX_CLARIFICATION_OPTIONS = 3


class NeedsClarificationError(AnalysisError):
    """요청한 측정값을 다르게 답하는 여러 방법으로 계산할 수 있고 아무것도 정해 주지 않는다:
    모델이 사용자에게 어느 것인지 묻는다(실패가 아닌 유효한 답). 아무것도 실행하지 않았다. 실행은
    질문과 함께 저장되고(planning.clarification) 사용자의 답이 요청과 함께 돌아온다(clarification_answer)."""

    def __init__(self, question: str, options: Sequence[str]) -> None:
        self.question = question
        self.options = tuple(options)
        super().__init__("The GPT model asks which measure the request means.")


# "왜?" 질문 대신 제안하는 비교 집계 질문: 최대 개수와 길이.
MAX_WHY_SUGGESTIONS = 3
MAX_WHY_SUGGESTION_CHARACTERS = 120


class WhyQuestionError(AnalysisError):
    """원인·이유를 묻는 질문이다. AIDA는 원인을 추정하지 않으므로 아무것도 실행하지 않는다(실패가 아닌 유효한 답).
    실행은 사용자가 고를 수 있는 비교 집계 질문(0~3개)과 함께 저장된다(planning.whyGuide)."""

    def __init__(self, suggestions: Sequence[str]) -> None:
        self.suggestions = tuple(suggestions)
        super().__init__("AIDA does not estimate causes; the request asks why something happened.")


def why_suggestions_from_wire(value: Any, request_text: str) -> tuple[str, ...]:
    """모델의 ``compareSuggestions``를 제안 목록으로. 문자열만, 중복 없이, 길이와 개수를 제한한다.
    사용자 언어가 아닌 제안(한국어 질문에 영어 문장)은 뺀다. 쓸 수 있는 것이 없으면 빈 목록이다."""
    if not isinstance(value, list):
        return ()
    kept: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            continue
        text = item.strip()[:MAX_WHY_SUGGESTION_CHARACTERS]
        if _HANGUL.search(request_text) and not _HANGUL.search(text):
            continue
        if text not in kept:
            kept.append(text)
    return tuple(kept[:MAX_WHY_SUGGESTIONS])


def clarification_from_wire(value: Any) -> tuple[str, tuple[str, ...]] | None:
    """모델의 ``askBack``을 (question, options)로. 없거나 쓸 수 있는 질문이 아니면(빈 질문, 서로 다른
    답이 둘 미만) None이다. 형식이 잘못된 질문이 답을 막지 않는다."""
    if not isinstance(value, Mapping):
        return None
    question = value.get("question")
    options = value.get("options")
    if not isinstance(question, str) or not question.strip() or not isinstance(options, list):
        return None
    labels: list[str] = []
    for item in options:
        if isinstance(item, str) and item.strip() and item.strip()[:MAX_CLARIFICATION_OPTION_CHARACTERS] not in labels:
            labels.append(item.strip()[:MAX_CLARIFICATION_OPTION_CHARACTERS])
    if len(labels) < 2:
        return None
    return question.strip()[:MAX_CLARIFICATION_CHARACTERS], tuple(labels[:MAX_CLARIFICATION_OPTIONS])


def clarification_answer_from_payload(value: Any) -> dict[str, str] | None:
    """데스크톱의 ``clarification``({question, answer}: AIDA가 한 질문과 사용자의 답)을 경계에서
    검사한다. 없으면 None, 형식이 잘못되면 ValueError."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("clarification must be an object.")
    answer: dict[str, str] = {}
    for key in ("question", "answer"):
        text = value.get(key)
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_CLARIFICATION_CHARACTERS:
            raise ValueError(f"clarification.{key} must contain 1 to {MAX_CLARIFICATION_CHARACTERS} characters.")
        answer[key] = text.strip()
    return answer


# 요청 하나의 자동 수정 상한: 기술 수정(형식이 잘못된 답, 거부된 계획, 실행 오류)과
# 결과 검사 수정(sql_planning)을 합쳐 센다.
MAX_CORRECTIONS = 2


class LlmPlannerBase:
    """``LlmProvider`` 기반 planner의 공통 부분. 모델 호출로 계획 하나를 만드는 ``_plan``은 하위 클래스
    (``sql_planning.SqlPlanningModel``)가 정한다.

    ``create_plan``마다 수정 호출은 모든 종류를 합쳐 최대 MAX_CORRECTIONS번이다. 수정한 답이 다시 형식·검증에서
    거부되면 남은 횟수 안에서 그 이유로 다시 고친다. 횟수를 다 쓰면 마지막 이유로 끝난다.
    """

    def __init__(self, provider: LlmProvider, clock: Callable[[], datetime.datetime] | None = None) -> None:
        self.provider = provider
        # 요청의 기준 시각(UTC offset이 붙은 현지 시각). 요청당 한 번 정하고 모든 모델 호출과 기간 계산이 같은 값을 쓴다.
        # 시계를 주지 않으면 지금 한 번 읽어 고정한다.
        if clock is None:
            fixed = datetime.datetime.now().astimezone(user_zone())
            clock = lambda: fixed  # noqa: E731
        self._clock = clock
        self.assumptions: list[str] = []
        # 요청을 어떻게 계획했는지에 대한 AIDA 자신의 메모(가정과 함께, 가정 앞에 보인다).
        self.planner_notes: list[str] = []
        self.unmatched_terms: list[str] = []
        # 모델이 "답할 프로젝트 데이터가 없다"고 답했을 때 설정한다. 그때 실행은 그렇게 저장된다.
        self.no_matching_data: NoMatchingDataError | None = None
        # 모델이 요청이 뜻하는 측정값을 물을 때 설정한다(NEEDS_CLARIFICATION). 실행은 그것과 함께 저장된다.
        self.clarification_needed: NeedsClarificationError | None = None
        # 그 질문에 대한 사용자의 답({question, answer}). 요청과 함께 돌아오며, 모델은
        # 그 답으로 요청을 읽고 다시 묻지 않는다.
        self.clarification_answer: Mapping[str, str] | None = None
        # 모델이 원인·이유를 묻는 질문으로 읽었을 때 설정한다(WHY_UNSUPPORTED). 실행은 제안과 함께 저장된다.
        self.why_question: WhyQuestionError | None = None
        # 모델이 사용자 자신의 요청에 고른 다음 단계(수정 계획은 바꾸지 않는다).
        self._routing = {"chart": False}
        # 사용자 자신의 요청에 대한 답 템플릿(placeholder만)과 결과 컬럼 표시 이름.
        self._answer_template: str | None = None
        # 답을 어떻게 계산했는지 한두 문장(답의 첫 문단).
        self._approach: str | None = None
        # 요청이 데이터 변경을 요구했을 때 그 요청 문구(계획이 조회로 바꿨다는 표시).
        self.requested_change: str | None = None
        self._column_labels: dict[str, str] = {}
        # 사용자가 차트에 대해 지정한 것만(종류, 필드, 디자인). 나머지는 차트 builder가 채운다.
        self._chart_request: dict[str, Any] | None = None
        # 사용자가 종류를 말하지 않았을 때 모델이 고른 차트(chart_choice_from). 사용자 요청의 종류가 언제나 우선한다.
        self._chart_choice: dict[str, Any] | None = None
        self._planning_rounds = 0
        # 이 요청에 남은 자동 수정 횟수(MAX_CORRECTIONS에서 시작해 수정 호출마다 하나씩 준다).
        self._corrections_left = 0
        # 계획의 각 수정, 내부 기록용: 원인, 바뀐 계획, 결과.
        self.revisions: list[dict[str, Any]] = []
        # 이번 차례 메모가 시작되는 곳. 수정은 이번 차례 메모만 바꾼다.
        self._round_notes_start = (0, 0)

    def create_plan(self, request: PlannerRequest) -> AnalysisPlan:
        self._planning_rounds += 1
        self._corrections_left = MAX_CORRECTIONS
        self._round_notes_start = (len(self.assumptions), len(self.unmatched_terms))
        try:
            return self._plan(request, feedback=None)
        except LlmError as error:
            if error.kind != LlmErrorKind.INVALID_PLAN and not error.repairable:
                raise
            reason = error.reason or "The answer was not a JSON plan object matching the format and the catalog."
            return self._repair(request, {"validationError": reason}, "MALFORMED_ANSWER", reason)

    def repair_plan(self, request: PlannerRequest, rejected: AnalysisPlan, reason: str) -> AnalysisPlan:
        """검증이 계획을 거부한 뒤의 수정 호출."""
        return self._repair(
            request, {"rejectedPlan": _plan_document(rejected), "validationError": reason[:500]}, "PLAN_REJECTED", reason, replaced=rejected
        )

    def can_revise(self) -> bool:
        """이 요청에 자동 수정이 남았는지."""
        return self._corrections_left > 0

    def _use_correction(self) -> bool:
        """자동 수정 하나를 쓴다. 남은 것이 없으면 False."""
        if self._corrections_left <= 0:
            return False
        self._corrections_left -= 1
        return True

    def chart_request(self) -> Mapping[str, Any] | None:
        """사용자가 차트에 요구한 것(자기 요청에 대한 답에서), 또는 None."""
        return dict(self._chart_request) if self._chart_request else None

    def chart_choice(self) -> Mapping[str, Any] | None:
        """사용자가 차트 종류를 말하지 않았을 때 모델이 고른 차트(종류와 축), 또는 None."""
        return dict(self._chart_choice) if self._chart_choice else None

    def answer_hints(self) -> Mapping[str, Any]:
        """사용자 요청에 대한 답 템플릿과 모델이 고른 결과 컬럼 표시 이름."""
        hints: dict[str, Any] = {"template": self._answer_template, "columnLabels": dict(self._column_labels)}
        if self._approach:
            hints["approach"] = self._approach
        if self.requested_change:
            hints["requestedChange"] = self.requested_change
        return hints

    def routing(self) -> Mapping[str, Any]:
        """사용자 요청이 차트를 요구하는지, 답을 대시보드에 넣어 달라고 했는지."""
        return dict(self._routing)

    def now_text(self) -> str:
        """planner가 보내는 현재 현지 시간."""
        return _now_text(self._clock())

    def rejected_plan_error(self, error: AnalysisError) -> LlmError:
        """수정한 계획도 검증에 실패할 때의 최종 오류."""
        if self.revisions:
            self.revisions[-1]["outcome"] = "FAILED"
        return LlmError(LlmErrorKind.INVALID_PLAN, str(error)[:MAX_NOTE_CHARACTERS])

    def _repair(
        self, request: PlannerRequest, feedback: Mapping[str, Any], trigger: str, reason: str, replaced: AnalysisPlan | None = None
    ) -> AnalysisPlan:
        """수정 호출 하나(자동 수정 하나를 쓴다). 수정한 답의 메모가 이번 차례 메모를 대체한다."""
        if not self._use_correction():
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason=reason[:MAX_NOTE_CHARACTERS])
        revision: dict[str, Any] = {
            "trigger": trigger,
            "reason": reason[:MAX_NOTE_CHARACTERS],
            "replacedPlan": _plan_document(replaced) if replaced is not None else None,
            "droppedConditions": [],
            "outcome": "FAILED",
        }
        self.revisions.append(revision)
        self._drop_round_notes()
        try:
            corrected = self._plan(request, feedback=feedback)
        except LlmError as error:
            if error.kind == LlmErrorKind.INVALID_PLAN or error.repairable:
                if self.can_revise():
                    # 수정한 답도 형식·검증에서 거부됐다: 남은 수정 횟수 안에서 새 이유를 알려 다시 고치게 한다
                    # (앞의 다른 오류에 수정을 썼다고 상대 기간 거부 같은 다음 오류가 바로 최종 오류가 되지 않게).
                    next_reason = error.reason or "The corrected answer was not a valid plan."
                    return self._repair(request, {**feedback, "validationError": next_reason[:500]}, "MALFORMED_ANSWER", next_reason, replaced=replaced)
                # 최종 오류는 무엇이 잘못됐는지 말한다(AIDA 자신의 parser 텍스트, 모델 출력 없음).
                raise LlmError(LlmErrorKind.INVALID_PLAN, error.reason, reason=error.reason) from error
            raise
        revision["outcome"] = "USED"
        return corrected

    def _drop_round_notes(self) -> None:
        """이번 차례의 메모를 비운다: 고친 답의 가정이 버린 질의의 가정을 대체한다(기술 수정과 결과 검사의 수정이 함께 쓴다)."""
        del self.assumptions[self._round_notes_start[0]:]
        del self.unmatched_terms[self._round_notes_start[1]:]

    def planning_summary(self) -> Mapping[str, Any]:
        """선택적 ``result.planning`` 문서: 모델 식별, 결과, 메모, 사용량만."""
        usage = self.provider.usage
        summary: dict[str, Any] = {
            "planner": "LLM",
            "provider": self.provider.provider_name,
            "model": self.provider.model,
            "outcome": self._outcome(),
            # 이 요청의 기준 시각. 상대 기간("최근 7일", "이번 달")은 이 시각에서 계산했다.
            "requestedAt": self._clock().astimezone(user_zone()).isoformat(timespec="seconds"),
            "cannotAnswerReason": self.no_matching_data.reason if self.no_matching_data else None,
            "assumptions": [*self.planner_notes, *self.assumptions],
            "unmatchedTerms": list(self.unmatched_terms),
            "usage": {
                "calls": usage.calls,
                "attempts": usage.attempts,
                "inputTokens": usage.input_tokens,
                "outputTokens": usage.output_tokens,
                "cachedInputTokens": usage.cached_input_tokens,
                "reasoningTokens": usage.reasoning_tokens,
                "byCall": [
                    {
                        "name": call.name,
                        "inputTokens": call.input_tokens,
                        "cachedInputTokens": call.cached_input_tokens,
                        "outputTokens": call.output_tokens,
                        "reasoningTokens": call.reasoning_tokens,
                    }
                    for call in usage.by_call
                ],
            },
        }
        summary["revisions"] = [dict(revision) for revision in self.revisions]
        if self.clarification_needed is not None:
            # AIDA가 사용자에게 묻는 것(채팅에 보임). 답은 요청의 clarification으로 돌아온다.
            summary["clarification"] = {"question": self.clarification_needed.question, "options": list(self.clarification_needed.options)}
        if self.clarification_answer is not None:
            summary["clarificationAnswer"] = dict(self.clarification_answer)
        if self.why_question is not None:
            # "왜?" 질문의 지원 범위 안내(화면이 문장을 쓴다)와 사용자가 고를 비교 집계 질문.
            summary["whyGuide"] = {"suggestions": list(self.why_question.suggestions)}
        return summary

    def _outcome(self) -> str:
        """실행의 계획 결과. 아무것도 실행하지 않은 답(데이터 없음, 되묻기, "왜?" 안내)이 계획보다 먼저다."""
        if self.no_matching_data:
            return "NO_MATCHING_DATA"
        if self.clarification_needed:
            return "NEEDS_CLARIFICATION"
        if self.why_question:
            return "WHY_UNSUPPORTED"
        return "PLANNED"

    def _check_why(self, answer: Mapping[str, Any], request_text: str) -> None:
        """모델이 원인·이유를 묻는 질문으로 읽었으면(``whyQuestion``) 계획 전에 멈춘다."""
        if answer.get("whyQuestion") is True:
            self.why_question = WhyQuestionError(why_suggestions_from_wire(answer.get("compareSuggestions"), request_text))
            raise self.why_question

    def _plan(self, request: PlannerRequest, feedback: Mapping[str, Any] | None) -> AnalysisPlan:
        """모델 호출로 계획 하나를 만든다(``feedback``은 수정 호출이 알리는 앞 시도의 문제). 하위 클래스가 정한다."""
        raise NotImplementedError

    @staticmethod
    def _remember(values: Any, into: list[str]) -> None:
        if not isinstance(values, list):
            return
        for value in values:
            if isinstance(value, str) and value.strip():
                text = value.strip()[:MAX_NOTE_CHARACTERS]
                if text not in into and len(into) < MAX_NOTES:
                    into.append(text)


def _now_text(now: datetime.datetime) -> str:
    """UTC offset이 붙은 분 단위 ISO 날짜와 시간. 예: 2026-10-26T14:05+09:00."""
    if now.tzinfo is None:
        now = now.astimezone(user_zone())
    return now.isoformat(timespec="minutes")


# planner가 보는 소스 종류. 로그 파일은 modality로 구분한다.
_ORIGINS = {"LOCAL_FILE": "FILE", "DATABASE_CONNECTION": "DATABASE"}


def _origin(source: PlannerSource) -> str:
    if source.modality.upper() == "EVENT_LOG":
        return "LOG"
    return _ORIGINS.get(source.source_kind.upper(), source.source_kind.upper() or "UNKNOWN")


def _column_labels(value: Any) -> dict[str, str]:
    """답에서 온 표시 이름: 문자열에서 비어 있지 않은 문자열로만, 제한된 길이."""
    if not isinstance(value, Mapping):
        return {}
    labels: dict[str, str] = {}
    for column, label in value.items():
        if isinstance(column, str) and isinstance(label, str) and label.strip() and len(labels) < MAX_COLUMN_LABELS:
            labels[column] = label.strip()[:MAX_NOTE_CHARACTERS]
    return labels


# 필드의 저장값 중 최소 이 수(그리고 절반 이상)가 코드일 때 코드 대응과 맞는다.
MIN_CODES_MATCHED = 2
MAX_CODE_MEANINGS = 30


def code_meanings(source: PlannerSource, field: str, values: Sequence[str], others: Sequence[PlannerSource]) -> Mapping[str, Any] | None:
    """프로젝트의 코드표가 말하는 필드 저장값의 의미: 다른 소스의 가장 잘 맞는 코드 대응에 대한
    ``{"table", "values": {code: value}}``, 또는 None. 값은 저장된 그대로 정확히 맞춘다. 이름에서
    추론하지 않으며, 각 값을 반복하기만 하는 대응은 대응이 아니다.

    필드 자신의 값을 모으는 대응만 센다: 저장값 둘 이상이 필드가 저장하기도 하는 값 하나로
    대응한다(옛 코드와 새 코드: "D"와 "DELIVERED" -> "DELIVERED"). 각 값을 다른 말이나 다른 속성으로
    부르는 lookup(다른 언어의 도시 이름, 과정의 과목)은 묶이는 것을 바꾸므로 제공하지 않는다."""
    # 같은 수의 값을 덮는 대응 중에서는 대상이 그 필드의 저장값이기도 한 것이 이긴다:
    # 옛 코드를 다른 속성이 아니라 필드의 현재 어휘로 옮긴다("D" -> "DELIVERED").
    best: tuple[tuple[int, int], Mapping[str, Any]] | None = None
    wanted = [str(value) for value in values]
    for other in others:
        if other.source_id == source.source_id:
            continue
        table = other.table_name or other.name or other.source_id
        for from_field, to_field, pairs in other.code_maps:
            lookup = dict(pairs)
            matched = [value for value in wanted if value in lookup]
            if len(matched) < MIN_CODES_MATCHED or len(matched) * 2 < len(wanted) or all(lookup[value] == value for value in matched):
                continue
            stored = set(wanted)
            gathered = {target for target in (lookup[value] for value in matched)
                        if target in stored and sum(1 for value in matched if lookup[value] == target) >= MIN_CODES_MATCHED}
            if not gathered:
                continue
            score = (len(matched), len({lookup[value] for value in matched} & set(wanted)))
            if best is None or score > best[0]:
                best = (score, {"table": f"{table}.{from_field} -> {to_field}",
                                "values": {value: lookup[value] for value in matched[:MAX_CODE_MEANINGS]}})
    return best[1] if best else None


def _time_zone(item: Any, system: str = "") -> str | None:
    """모델이 시간 필드를 읽어야 하는 방법. 타입이 시간대를 담거나 세션이 변환하는 경우(timestamptz,
    with time zone, datetimeoffset, MySQL·MariaDB TIMESTAMP, BigQuery TIMESTAMP)는 항상 DECLARED다. 데이터베이스 세션이 사용자
    시간대로 돌기 때문에 값이 이미 현지 시각으로 오며, 사용자가 컬럼에 어떤 시간대를 적었든 같다. 그때
    모델에게 "UTC"라고 하면 offset을 두 번 더하게 된다. 시간대가 없는 타입(DATETIME,
    PostgreSQL timestamp)은 사용자의 선택이 값이 어떻게 쓰였는지 말한다. 아무도 말하지 않았으면 None."""
    kind = (item.data_type or "").lower()
    if "timestamptz" in kind or "with time zone" in kind or "datetimeoffset" in kind:
        return "DECLARED"
    if system.upper() in {"MYSQL", "MARIADB", "BIGQUERY"} and kind.split("(")[0].strip() == "timestamp":
        # BigQuery TIMESTAMP은 절대 시각(UTC)이고 연결의 time_zone 속성이 날짜 함수를 사용자 시간대로 읽는다(`bigquery_source`).
        return "DECLARED"
    return item.time_zone or None


def _source_document(source: PlannerSource, others: Sequence[PlannerSource] = ()) -> Mapping[str, Any]:
    """모델에게 보내는 테이블 하나의 메타데이터 전용 항목(경로, DSN, 계정, 행 없음). ``schema_explorer``가 지도와 테이블 항목에 쓴다."""
    origin = _origin(source)
    ranges = {field: {"min": earliest, "max": latest} for field, earliest, latest in source.time_ranges}
    # 연결 시 관찰한 값(정확한 철자, 개수 없음).
    stored: dict[str, Any] = {name: list(values) for name, values in source.observed_values.items()}
    undeclared = any((item.data_type or "").upper() in {"", "UNKNOWN"} for item in source.fields)
    document: dict[str, Any] = {
        "sourceId": source.source_id,
        "origin": origin,
        **({"system": source.system} if source.system else {}),
        "fieldTypes": "UNKNOWN" if undeclared else "DECLARED",
        "fields": [
            {
                key: value
                for key, value in (
                    ("name", item.name),
                    ("type", item.data_type),
                    ("storedAs", item.stored_as or None),
                    ("semanticType", item.semantic_type),
                    ("description", item.description[:MAX_DESCRIPTION_CHARACTERS] if item.description else None),
                    ("unit", item.unit or None),
                    (
                        "valueMeanings",
                        [
                            {"value": value[:MAX_DESCRIPTION_CHARACTERS], "meaning": meaning[:MAX_DESCRIPTION_CHARACTERS]}
                            for value, meaning in item.value_meanings[:MAX_VALUE_MEANINGS_PER_FIELD]
                        ]
                        or None,
                    ),
                    ("rule", item.rule[:MAX_DESCRIPTION_CHARACTERS] if item.rule else None),
                    ("stale", True if item.is_stale else None),
                    ("timeZone", _time_zone(item, source.system)),
                    ("timeRange", ranges.get(item.name)),
                    ("storedValues", stored.get(item.name)),
                    ("codeMeanings", code_meanings(source, item.name, list(stored[item.name]), others) if item.name in stored and others else None),
                )
                if value is not None
            }
            for item in source.fields[:MAX_FIELDS_PER_SOURCE]
        ],
    }
    if source.note:
        document["note"] = source.note[:4000]
    elif source.draft_overview:
        # 개요 하나: 사용자 메모가 있으면 그것, 없으면 연결 시 만든 AI 초안.
        document["overview"] = source.draft_overview
    if source.definitions:
        from note_definitions import planner_definitions

        document["definitions"] = planner_definitions(source.definitions)
    if source.name:
        document["name"] = source.name
    if source.table_name:
        document["table"] = source.table_name
    if source.primary_key:
        document["primaryKey"] = list(source.primary_key)
    if source.foreign_keys:
        document["foreignKeys"] = [
            {"columns": list(item.columns), "referencedTable": item.referenced_table, "referencedColumns": list(item.referenced_columns)}
            for item in source.foreign_keys
        ]
    confirmed = [
        {"rightSourceId": item.get("rightSourceId"), "leftField": item.get("leftField"), "rightField": item.get("rightField")}
        for item in source.relationships
        if item.get("origin") == "USER_CONFIRMED"
    ]
    if confirmed:
        document["confirmedRelationships"] = confirmed
    return document


def _plan_document(plan: AnalysisPlan) -> Mapping[str, Any]:
    return plan_payload(plan)
