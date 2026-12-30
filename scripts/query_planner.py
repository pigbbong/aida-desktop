"""질의 하나를 쓰는 planner 둘(``sql_planning``, ``mongo_planning``)의 공통 부모: 결과 검사 수명 주기와 답에 딸린 상태.

엔진마다 다른 것은 하위 클래스가 정한다: 계획(``_plan``), 결과 검사(``_examined``), 모델에게 돌려줄 질의 글(``_attempt_of``), 질의를 이루는
parameters(``QUERY_PARAMETERS``). 여기에는 엔진과 상관없는 것만 둔다.

상태는 두 가지다.
- 답에 딸린 상태(``ANSWER_STATE``): 지금 보여 줄 답의 힌트·선언·정의 기록·검사 결과·상태. 고친 질의를 쓰지 못하면 검사한 답의 것으로 **모두 함께**
  돌아온다. 답마다 바뀌는 상태를 하위 클래스에 더하면 그 이름을 이 목록에 더한다.
- 요청의 기록: 한 번 있었던 일(남은 수정 횟수, 수정 기록, 이미 알린 근거와 그중 답을 받은 것, 보낸 선호, 사용량, 데이터 변경 요청 표시). 답이 바뀌어도 되돌리지 않는다.
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from analysis_agent import PlannerRequest
from analysis_models import AnalysisError, AnalysisOperationType, AnalysisPlan, AnalysisResult
from llm_planning import (
    MAX_NOTE_CHARACTERS, LlmPlannerBase, NoMatchingDataError, _column_labels, _plan_document, chart_choice_from, chart_request_from, example_pool,
)
from llm_provider import LlmProvider
from planner_answers import chosen_readings, is_quoted, statement_spec
import answer_preferences
import result_checks

# 질의와 함께 돌려보내는 finding 수. 더 있으면 기록만 하고 보내지 않는다.
MAX_FINDINGS = 6
# 테이블(컬렉션) 선택이 질문을 읽은 방식. 질의 호출에 그대로 넘긴다.
MAX_READING_CHARACTERS = 600
MAX_APPROACH_CHARACTERS = 300
MAX_REQUESTED_CHANGE_CHARACTERS = 200
# 테이블 전체 항목이 이 글자 수(JSON) 안에 들어가는 프로젝트는 모두를 보는 호출 하나로 답하며
# 그 호출이 테이블과 route를 스스로 고른다. 더 큰 프로젝트는 먼저 지도에서 테이블을 고른다.
# 알려진 질문 세트로 측정(M16 문서, 2026-11-03): 테이블 3~13개 프로젝트(단일 호출 입력 4k~13k 토큰)에서
# 호출 하나가 정확도는 같고 약 3초 빨랐다. 더 큰 프로젝트는 provider 입력 한도 아래에서 측정하지 않았으므로
# 한도는 측정한 가장 큰 크기를 글자 수로 추정한 것이다(한국어/영어가 섞인 메타데이터는 토큰당 약 3자).
# AIDA_SINGLE_CALL_MAX_CHARACTERS는 측정용으로 이 값을 덮어쓴다(0: 항상 호출 둘).
SINGLE_CALL_MAX_CHARACTERS = 30_000


def single_call_limit() -> int:
    try:
        return int(os.environ.get("AIDA_SINGLE_CALL_MAX_CHARACTERS", SINGLE_CALL_MAX_CHARACTERS))
    except ValueError:
        return SINGLE_CALL_MAX_CHARACTERS


@dataclass(frozen=True)
class _CheckedAnswer:
    """검사를 마치고 다시 쓰기를 요청한 답: 그때의 상태(이름 → 값)와 그 전까지의 수정 기록 수."""

    state: Mapping[str, Any]
    revisions: int


class QueryPlanner(LlmPlannerBase):
    """질의 하나를 계획하고, 실행한 결과를 검사해 필요하면 모델에게 고치게 한다."""

    # 이 planner가 만드는 계획의 연산과, 그 연산에서 질의를 이루는 parameters(형태만 고친 것도 다른 계획이다).
    OPERATION: AnalysisOperationType
    QUERY_PARAMETERS: tuple[str, ...]
    # 답에 딸린 상태의 이름(모듈 설명). 하위 클래스가 자기 것을 더한다.
    ANSWER_STATE: tuple[str, ...] = (
        "_routing", "_answer_template", "_column_labels", "_chart_request", "_chart_choice", "_approach", "assumptions", "unmatched_terms",
        "no_matching_data", "clarification_needed", "why_question", "_reading", "_spec", "_overrides", "_recent_periods", "_period_timed",
        "check_record", "_shown", "_rewrites_made", "_chosen_readings", "_repeat_quote",
    )

    def __init__(self, provider: LlmProvider, clock: Any = None, preferences: Sequence[answer_preferences.Preference] = (),
                 examples: Sequence[Mapping[str, Any]] = ()) -> None:
        super().__init__(provider, clock=clock)
        # 정정에서 배운 프로젝트 선호(answer_preferences). 질문마다 관련 있는 것만 보내고, 실제로 보낸 것의 id를 결과에 남긴다.
        self.preferences = tuple(preferences)
        self._applied_preferences: list[str] = []
        # 이번 말이 가르친 선호(follow_up): 저장은 답 뒤에 데스크톱이 하지만, 그 정정의 답에도 바로 쓴다(learn_preference).
        self._learned: answer_preferences.Preference | None = None
        # 이 요청이 고치는 답(correct_from): {question, query, change?}. 정정이 아니면 None.
        self._correcting: dict[str, Any] | None = None
        # 사용자가 질문에서 계속 지킬 규칙으로 말한 것(첫 답의 ``rule``). 데스크톱이 소스 메모에 더한다.
        self.rule: str | None = None
        # 이 프로젝트의 검증된 예시 후보(질문과 질의). 요청과 비슷할 때 보낸다.
        self.examples = example_pool(examples)
        self._request_text = ""
        self._catalog_sources: dict[str, Any] = {}
        # 고른 테이블(컬렉션)의 카탈로그 항목과, 선택이 질문을 읽은 방식. 이 요청의 모든 질의 호출(수정 포함)이 같은 것을 받는다.
        self._chosen: list[Mapping[str, Any]] | None = None
        self._reading = ""
        # 이 요청을 단일 호출로 답할 때 True(모든 테이블의 전체 항목, 선택 없음).
        self._single = False
        # 최근 질의가 계산한다고 선언한 것(measureKind, rateScale, rowsAre).
        self._spec: dict[str, Any] = {}
        # 최근 답에서 모델이 스스로 정한 뜻(planner_answers.chosen_readings)과, 되풀이해 더하라는 요청의 말(요청에 실제로 있는 것만).
        self._chosen_readings: list[dict[str, str]] = []
        self._repeat_quote: str | None = None
        # 최근 답의 이번 계산 변경(검사를 통과한 것). 지표 식과 소스 조건에 적용한다.
        self._overrides: tuple[Any, ...] = ()
        # 최근 질의의 길이 없는 "최근" 기간: 필드, 날 수, 데이터가 일찍 끝나 옮겼으면 그 마지막 날(``latest``).
        self._recent_periods: list[dict[str, Any]] = []
        # 마지막으로 펼친 질의의 기간 참조마다 시각 단위인지(기간 기록과 같은 순서). 범위 검사의 앞부분 판정이 쓴다.
        self._period_timed: list[bool] = []
        # 결과 검사의 내부 기록(planning.sqlChecks, 두 planner가 같은 모양). 사용자에게 보이지 않는다.
        self.check_record: dict[str, Any] = {"findings": [], "outcome": result_checks.NOT_NEEDED}
        # 결과 상태(planning.correction, result_checks): 수정 실패의 남은 지적과 첫 질의와 달라진 기준.
        self.correction: dict[str, Any] = {"status": result_checks.NOT_NEEDED}
        # 보여 주는 결과의 검사(다시 쓰기·경고 지적과 계산 기준), 첫 질의의 계산 기준, 이 답이 결과 검사로 다시 쓴 횟수.
        self._shown: dict[str, Any] | None = None
        self._first_basis: dict[str, Any] | None = None
        self._rewrites_made = 0
        # 모델에게 이미 알린 근거(경고의 finding). 다시 쓴 질의에 같은 근거가 남아도 한 번만 알린다.
        self._asked: set[str] = set()
        # 그중 모델의 답을 받은 근거와, 방금 물어 답을 기다리는 근거. 물었다는 것만으로는 확인된 것이 아니다(``_finished_clean``).
        self._answered: set[str] = set()
        self._awaiting: set[str] = set()
        self._checked: _CheckedAnswer | None = None
        # 보여 주는 결과에서 답 뒤에 알릴 것(모델 호출 없음).
        self.result_warnings: list[dict[str, Any]] = []

    # ---- 엔진마다 정하는 것 ------------------------------------------------------------------

    def _examined(self, parameters: Mapping[str, Any], result: AnalysisResult) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """실행한 질의와 결과의 지적(result_checks 항목)과 계산 기준(첫 질의와 대조할 테이블·기간·조건)."""
        raise NotImplementedError

    def _attempt_of(self, plan: AnalysisPlan) -> dict[str, Any]:
        """수정 호출에 돌려줄, 모델이 쓴 질의."""
        raise NotImplementedError

    # ---- 답 힌트와 선호 ---------------------------------------------------------------------

    def _take_rule(self, answer: Mapping[str, Any]) -> None:
        """첫 답의 ``rule``: 사용자가 계속 지킬 기준으로 말한 것(한 문장). 없으면 None."""
        rule = answer.get("rule")
        if self.rule is None and isinstance(rule, str) and rule.strip():
            self.rule = rule.strip()[:600]

    def _take_requested_change(self, answer: Mapping[str, Any]) -> None:
        """답의 ``requestedChange``: 요청이 데이터 변경을 요구했다는 계획 단계의 표시(그 요청 문구). 요청의 성격이므로
        한 번 정해지면 같은 요청의 수정 답에서도 유지한다. 무엇을 실행할지에는 영향을 주지 않는다(질의는 늘 조회 하나)."""
        change = answer.get("requestedChange")
        if self.requested_change is None and isinstance(change, str) and change.strip():
            self.requested_change = change.strip()[:MAX_REQUESTED_CHANGE_CHARACTERS]

    def _quoted_request(self) -> str:
        """답이 인용한 말을 찾을 요청 문장."""
        return self._request_text

    def _take_basis(self, answer: Mapping[str, Any]) -> None:
        """답의 계산 기준 선언: 질의가 계산하는 것, 모델이 스스로 정한 뜻, 되풀이해 더하라는 요청의 말."""
        self._spec = statement_spec(answer)
        self._chosen_readings = chosen_readings(answer.get("chosenReadings"), self._quoted_request())
        quote = answer.get("repeatQuote")
        self._repeat_quote = str(quote).strip() if is_quoted(quote, self._quoted_request()) else None

    def _take_hints(self, answer: Mapping[str, Any]) -> None:
        """답의 표시 힌트(approach, template, labels, chart)."""
        approach = answer.get("approach")
        self._approach = approach.strip()[:MAX_APPROACH_CHARACTERS] if isinstance(approach, str) and approach.strip() else None
        template = answer.get("answerTemplate")
        self._answer_template = template.strip() if isinstance(template, str) and template.strip() else None
        self._column_labels = _column_labels(answer.get("columnLabels"))
        self._chart_request = chart_request_from(answer, self._routing, self._request_text)
        # 같은 라운드의 기술 수정 답이 선택을 빠뜨리면 앞 답의 선택을 유지한다. 새로 쓴 선택은 그것으로 바뀐다.
        self._chart_choice = chart_choice_from(answer) or self._chart_choice

    def learn_preference(self, text: str, terms: Sequence[str]) -> None:
        """이번 정정이 가르친 선호를 이 요청의 계획에도 넣는다. 아직 저장 전이라 id가 없고 사용 기록 대상이 아니다."""
        self._learned = answer_preferences.Preference(id="", text=text, terms=tuple(terms))

    def drop_preferences(self, ids: Sequence[str]) -> None:
        """이번 정정이 대체하는 선호는 이 요청에서 쓰지 않는다(정정한 내용과 어긋날 수 있다)."""
        dropped = set(ids)
        self.preferences = tuple(preference for preference in self.preferences if preference.id not in dropped)

    def _user_preferences(self, request_text: str) -> list[str]:
        """모델에 보낼 선호 문장. 보낸 선호의 id를 기록한다(결과의 planning.preferencesApplied)."""
        chosen = answer_preferences.to_send(self.preferences, request_text, self._learned)
        for preference in chosen:
            if preference.id and preference.id not in self._applied_preferences:
                self._applied_preferences.append(preference.id)
        return [preference.text for preference in chosen]

    # ---- 실행 뒤 ----------------------------------------------------------------------------

    def repair_after_execution(self, request: PlannerRequest, plan: AnalysisPlan, error: str) -> AnalysisPlan:
        """질의가 엔진에서 실패한 뒤의 단일 수정(알 수 없는 컬럼, 타입 오류)."""
        # 이 호출은 엔진의 오류만 본다: 여기서 온 질의는 앞서 물은 근거에 대한 답이 아니다.
        self._awaiting = set()
        return self._repair(request, {**self._attempt_of(plan), "executionError": error[:500]}, "EXECUTION_ERROR", error, replaced=plan)

    def review_result(self, request: PlannerRequest, plan: AnalysisPlan, result: AnalysisResult) -> AnalysisPlan | None:
        """실행한 결과마다 검사한다. 다시 쓴 질의의 결과도 같은 검사를 거치며 기준은 첫 질의가 아니라 요청과 정의다.

        다시 쓰기 지적이 있고 자동 수정이 남았으면 모델에게 질의와 지적을 보내 고친 질의를 돌려준다. 고치지 못하면
        (수정이 남지 않음, 모델 실패, 같은 질의) 결과 상태는 "수정 실패"다. 모델이 유지해도 되는 지적(행 수 상한에
        닿은 그룹)만 있었으면 같은 질의를 받아들인다(KEPT). 경고는 질의를 다시 쓰는 이유가 되지 않는다."""
        if not self._planned(plan):
            return None
        # 근거를 보고 다시 쓴 질의가 실행됐다: 그 근거가 남아 있어도 모델이 보고 둔 것이다.
        self._answered |= self._awaiting
        self._awaiting = set()
        found, basis = self._examined(plan.operations[0].parameters, result)
        rewrites, warnings = result_checks.split(found)
        self._shown = {"rewrites": rewrites, "warnings": warnings, "basis": basis}
        if self._first_basis is None:
            self._first_basis = basis
        self.check_record["findings"] = [entry["finding"] for entry in rewrites][:MAX_FINDINGS]
        self.check_record["warnings"] = [entry["finding"] for entry in warnings]
        # 근거가 있는 경고(조건 값이 데이터에 없음, 반복 키 위의 건수)는 모델에게 한 번 알린다: 실수인지는 질문과 메타데이터를
        # 아는 모델이 판단한다. 맞으면 같은 질의를 돌려주고 경고는 답 뒤에 그대로 남는다. 같은 근거는 다시 알리지 않는다.
        asks = [entry for entry in warnings if entry.get("ask") and entry["finding"] not in self._asked]
        if not rewrites and not asks or not self._use_correction():
            self._settle_checked()
            self._withhold_repeated()
            return None
        self._asked.update(entry["finding"] for entry in asks)
        sent = [entry["finding"] for entry in (*rewrites, *asks)]
        self._awaiting = set(sent[:MAX_FINDINGS])
        # 수정 호출은 답에 딸린 상태를 바꾼다. 고친 질의를 쓰지 못하면 모두 이 결과의 것으로 돌아온다(보여 주는 결과는 이 질의의 것이다).
        self._checked = checked = _CheckedAnswer(self._answer_state(), len(self.revisions))
        revision = {"trigger": "RESULT_CHECK", "reason": " ".join(sent)[:MAX_NOTE_CHARACTERS],
                    "replacedPlan": _plan_document(plan), "droppedConditions": [], "outcome": "KEPT_FIRST_PLAN"}
        self.revisions.append(revision)
        self._drop_round_notes()
        try:
            corrected = self._plan(request, {**self._attempt_of(plan), "findings": sent[:MAX_FINDINGS]})
        except AnalysisError:
            # 모델 실패뿐 아니라 되묻기·"왜?"·데이터 없음도 이 결과에 대한 답이 아니다.
            self.keep_checked_result()
            return None
        # 같은 질의라도 선언(measureKind·rateScale·rowsAre)을 바로잡았으면 새 계획이다: 고친 선언으로 결과를 다시 검사한다.
        if self._same_query(corrected, plan) and self._spec == checked.state["_spec"]:
            self._answered |= self._awaiting
            quote = self._repeat_quote
            self._return_to(checked)
            self._repeat_quote = quote or self._repeat_quote
            self._settle_checked(confirmed=True)
            self._withhold_repeated()
            return None
        revision["outcome"] = "USED"
        self._rewrites_made += 1
        return corrected

    def keep_checked_result(self) -> None:
        """고친 질의를 쓰지 못했다(모델 실패, 실행 실패). 검사한 결과를 그 자신의 상태와 함께 보여 주고, 남은 다시 쓰기 지적이
        있으면 "수정 실패"가 된다. 그 뒤의 수정은 어느 것도 답에 쓰이지 않았다."""
        checked = self._checked
        if checked is None:
            return
        for revision in self.revisions[checked.revisions:]:
            if revision["outcome"] == "USED":
                revision["outcome"] = "KEPT_FIRST_PLAN"
        self._return_to(checked)
        self._settle_checked()
        self._withhold_repeated()

    def _withhold_repeated(self) -> None:
        """같은 값을 여러 번 더했다고 데이터로 확인된 합계·평균(``result_checks.REPEATED_TOTALS``)이 남았으면 숫자를 보이지 않고 이유로 끝낸다.
        모델이 같은 질의를 다시 낸 것만으로는 풀리지 않는다: 요청이 그렇게 세라고 한 말(``repeatQuote``)이 있을 때만 "확인 필요"와 함께 보인다."""
        assert self._shown is not None
        repeated = next((entry for entry in self._shown["rewrites"] if entry["code"] in result_checks.REPEATED_TOTALS), None)
        if repeated is None or self._repeat_quote is not None:
            return
        self.check_record["withheld"] = repeated["code"]
        self.no_matching_data = NoMatchingDataError(result_checks.withheld_reason(repeated, self._request_text))
        raise self.no_matching_data

    def note_result(self, plan: AnalysisPlan, result: AnalysisResult) -> None:
        """보여 주는 결과의 경고 중 답 뒤에 알릴 것(sidecar, 모델 호출 없음). 보여 주는 결과의 검사에서 온다."""
        if not self._planned(plan) or self._shown is None:
            return
        self.result_warnings = [result_checks.shown(entry) for entry in self._shown["warnings"]
                                if entry["code"] in result_checks.SHOWN_WARNING_CODES]
        # 유지한 결과의 고치지 못한 지적은 답 뒤에 "확인 필요"로 알린다.
        if self.correction["status"] == result_checks.KEPT:
            self.result_warnings += [dict(entry, unresolved=True) for entry in self.correction.get("unresolved", [])]

    def planning_summary(self) -> Mapping[str, Any]:
        summary = dict(super().planning_summary())
        summary["sqlChecks"] = {**self.check_record, "statement": dict(self._spec), "resultWarnings": list(self.result_warnings)}
        if self.correction["status"] in {result_checks.CORRECTED, result_checks.CORRECTION_FAILED} or self.correction.get("unresolved"):
            summary["correction"] = dict(self.correction)
        if self._chosen_readings and summary["outcome"] == "PLANNED":
            summary["chosenReadings"] = [dict(reading) for reading in self._chosen_readings]
        if self._applied_preferences:
            # 모델에 보낸 선호의 id(내부 기록, 화면에 보이지 않음). 데스크톱이 사용 시각·횟수를 갱신한다.
            summary["preferencesApplied"] = list(self._applied_preferences)
        return summary

    def _same_query(self, first: AnalysisPlan, second: AnalysisPlan) -> bool:
        """같은 질의와 같은 답 형태(모델이 형태만 고친 것은 다른 계획이다)."""
        return all(first.operations[0].parameters.get(name) == second.operations[0].parameters.get(name) for name in self.QUERY_PARAMETERS)

    def _planned(self, plan: AnalysisPlan) -> bool:
        """이 planner가 만드는 종류의 계획인지."""
        return bool(plan.operations) and plan.operations[0].operation == self.OPERATION

    def _finished_clean(self) -> bool:
        """결과 검사가 수정 없이 또는 수정해서 끝났고, 알릴 경고도 모델의 답을 받지 못한 근거도 없으며, 되묻기 답에 기대지 않은 답인지.
        다음 질문에 다시 쓰거나 예시로 쓸 수 있는 답이다. 화면에 보이지 않는 근거(``SHOWN_WARNING_CODES`` 밖)도 확인되지 않았으면 막는다."""
        warned = any(entry["code"] not in result_checks.INFORMATIVE_CODES for entry in self.result_warnings)
        return (self.correction["status"] in {result_checks.NOT_NEEDED, result_checks.CORRECTED} and not warned
                and not self._unanswered() and self.clarification_answer is None)

    def _unanswered(self) -> list[str]:
        """보여 주는 결과의 경고 중 모델에게 물어야 하는데 답을 받지 못한 근거(수정 실패, 남은 수정 없음)."""
        warnings = self._shown["warnings"] if self._shown is not None else []
        return [entry["finding"] for entry in warnings if entry.get("ask") and entry["finding"] not in self._answered]

    def _answer_state(self) -> dict[str, Any]:
        return {name: copy.copy(getattr(self, name)) for name in self.ANSWER_STATE}

    def _return_to(self, checked: _CheckedAnswer) -> None:
        for name, value in checked.state.items():
            setattr(self, name, copy.copy(value))

    def _settle_checked(self, confirmed: bool = False) -> None:
        """보여 주는 결과의 상태를 그 결과의 검사로 정한다. ``confirmed``는 모델이 지적을 보고도 같은 질의를 돌려준 것이다. 남은 다시 쓰기
        지적이 있으면 그 지적을, 첫 질의와 기준이 달라졌으면 그 차이를 남긴다."""
        assert self._shown is not None
        rewrites = self._shown["rewrites"]
        if not rewrites:
            status = result_checks.CORRECTED if self._rewrites_made else result_checks.NOT_NEEDED
        else:
            # 되풀이가 확인된 합계(``_withhold_repeated``)가 아니면 자동 수정 뒤에도 남은 지적은 답을 가리지 않는다(2026-11-27 사용자 결정: 상식으로 답할 수 있는 것까지 막지 말고 근거를 보여 줄 것).
            # 결과를 유지(KEPT)하고 남은 지적은 ``correction.unresolved``와 답 뒤 "확인 필요" 경고로 남는다. 예전 결과의 CORRECTION_FAILED는 그대로 읽힌다.
            status = result_checks.KEPT
        self.check_record["outcome"] = status
        self.correction = {"status": status}
        if rewrites and not (confirmed and all(entry.get("keepable") for entry in rewrites)):
            self.correction["unresolved"] = [
                {**result_checks.shown(entry), **({"quote": self._repeat_quote} if self._repeat_quote and entry["code"] in result_checks.REPEATED_TOTALS else {})}
                for entry in rewrites]
        changes = result_checks.basis_changes(self._first_basis or {}, self._shown["basis"])
        if changes:
            self.correction["changes"] = changes
