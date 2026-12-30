"""소스 자신의 dialect로 읽기 전용 SQL 질의 하나를 쓰는 GPT planner.

소스들이 엔진 하나를 공유하는 요청에 쓴다(``sql_runner.engine_for``): DuckDB 위의 로컬 파일,
SQLite 파일 하나, 또는 PostgreSQL / MySQL / MariaDB / SQL Server 연결 하나. 모델이 연결된 질문은 모두 이 planner가
계획한다(그 밖의 소스 조합은 sidecar가 이유를 말하고 끝낸다). 메모, routing, 답 힌트, 수정 상한, 사용량 기록은
``llm_planning.LlmPlannerBase``에, 실행한 뒤의 검사·수정과 답에 딸린 상태는 두 질의 planner의 공통 부모
``query_planner.QueryPlanner``에 있다.

모델 호출은 둘이고 각각 자기 지시를 가진다. 테이블 선택은 모든 테이블의 지도
(``schema_explorer``: 이름, 개요, 컬럼, 키, 선언되거나 확인된 join)를 보고 테이블, 질문을 읽은 방식,
route(원인 질문 여부, 차트)를 돌려준다. 질의 호출은 질문 원문, 그 읽은 방식과 route, 고른 테이블의 저장된
카탈로그 항목만(지도 없이) 받고 그 테이블만 읽을 수 있다. 테이블 전체 항목이
SINGLE_CALL_MAX_CHARACTERS에 들어가는 프로젝트는 선택을 건너뛴다: 호출 하나가 모든 테이블의 전체 항목을
보고 route와 질의를 함께 돌려준다. 질문 시점에 데이터로 프로필을 만들지 않고, 어떤 호출도 행을 보지 않는다.
AIDA는 질의를 검사하고(``sql_guard``), 정의를 적용하고(확인된 소스 조건, 지표 식, 이번 계산 변경
``calculation_overrides``), 읽기 전용으로 실행한 뒤(``sql_runner``) 결과를 검사한다(``result_checks``). 질의 호출은
질의 옆에 무엇을 계산하는지 선언하고(``measureKind``: count, sum, average, rate, other.
``rowsAre``: groups 또는 records. 컬럼마다 단위와 비율 척도는 ``columnUnits``), 결과는 컬럼 이름이 아니라 그 선언과 형태로 검사한다. 지적은 둘로 나뉜다:
- 다시 쓰기: 확인된 지표를 쓰지 않음, 요청이 말한 컬럼을 쓰지 않음, 자기 자신으로 나눈 비율, 척도를 벗어난 rate,
  여러 행으로 돌아온 단일 값, AIDA 행 한도에 닿은 그룹, join된 키가 반복되는 join 위의 합계, 지표의 기간 기준 컬럼과
  다른 기간. 모델이 질의를 고치고, 고친 질의도 같은 검사를 거친다. 끝내 남으면 결과 상태는 "수정 실패"다.
- 경고: 행 없음, 0이거나 빈 답, 모든 그룹에서 같은 rate, 늘어나는 깔때기, 데이터에 없는 비교 값, 쓰지 않은 초안 지표.
  질의를 다시 쓰지 않고 답 뒤에 알린다.
요청당 모델 호출: 테이블 선택과 질의(또는 단일 호출), 그리고 자동 수정 합계 최대 2회(형식이 잘못된 답, 거부되거나
실패한 질의, 결과 검사의 다시 쓰기; llm_planning.MAX_CORRECTIONS). 원인·이유를 묻는 질문은 테이블 선택(또는 단일
호출)에서 멈추고 질의를 실행하지 않는다(llm_planning.WhyQuestionError).
"""

from __future__ import annotations

import datetime
import json
import re
from typing import Any, Mapping, Sequence

from analysis_agent import PlannerRequest
from analysis_limits import DEFAULT_RESULT_ROWS, MAX_ANSWER_ROWS
from analysis_models import AnalysisError, AnalysisOperation, AnalysisOperationType, AnalysisPlan, AnalysisResult, AnalysisSource, ExecutionKind
from llm_planning import (
    MAX_NOTE_CHARACTERS, SHARED_ANSWER_PROPERTIES, NoMatchingDataError, checked_by, reason_for_user, route_from, similar_examples, _now_text, _time_zone,
)
from llm_provider import JsonRequest, LlmError, LlmErrorKind, LlmProvider
from progress import report as report_progress
from prompt_files import load_prompt
from planner_answers import (
    DECLARED_PROPERTIES, OVERRIDE_PROPERTIES, column_times, column_units, definitions_of, metric_record, status_of, without_none,
)
from query_planner import MAX_READING_CHARACTERS, QueryPlanner, single_call_limit
from schema_explorer import SchemaExplorer
import answer_preferences
import calculation_overrides
import period_coverage
import plan_reuse
import result_checks
from sql_guard import QueryFacts, condition_texts, query_facts, repeated_total_probes
from sql_guard import branches as _branches, cte_query as _cte_query, projection as _projection
from sql_guard import projection_at as _projection_at, projection_position as _projection_position
from sql_local_time import local_select_list, shifted_columns, without_local_reads
from sql_periods import PERIOD as PERIOD_REFERENCE, PeriodField, expand_periods_with_template, period_is_timed, previous_period, stored_offset
from sql_runner import SHAPE_OPERATIONS, condition_matches, engine_for, key_repeats, table_names, probe_number, value_bounds, value_examples, value_occurs
from user_time import user_zone

# 길이 없는 "최근"(``{{period:<field>:recent}}``)이 뜻하는 날 수. 데이터가 그 전에 끝나면 마지막 값의 날까지 이 날 수다.
RECENT_DAYS = 30
# 결과 검사가 데이터를 읽는 확인(기간 범위, 키와 합계의 되풀이) 하나의 시간 한도(초). 넘으면 확인하지 못한 것이다.
COVERAGE_TIMEOUT_SECONDS = 10.0
_METRIC = re.compile(r"\{\{\s*metric\s*:\s*([^{}]+?)\s*\}\}")


def _parseable(statement: str) -> str:
    """모델이 쓴 질의의 자리표시자를 어느 방언에서나 parse되는 값으로 바꾼 글자(구조만 읽을 때 쓴다; 실행할 질의는 원문에서 만든다).
    기간 참조는 참인 조건 ``1 = 1``(SQL Server에는 TRUE가 없다), 지표 참조는 숫자 ``1``이다."""
    return _METRIC.sub("1", PERIOD_REFERENCE.sub("1 = 1", statement))


# 기간 참조 끝의 ``:recent}}``(길이 없는 "최근"). 그 자리만 실제 기간으로 바꾼다.
_RECENT_TOKEN = re.compile(r":\s*recent\s*\}\}$", re.IGNORECASE)
_INSTRUCTIONS = load_prompt("sql_planner", max_result_rows=MAX_ANSWER_ROWS, context=load_prompt("sql_context_chosen").rstrip())
_SINGLE_INSTRUCTIONS = load_prompt("sql_planner", max_result_rows=MAX_ANSWER_ROWS, context=load_prompt("sql_context_all").rstrip())
_CHOICE_INSTRUCTIONS = load_prompt("sql_table_choice")
_CHOICE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tables": {"type": "array", "items": {"type": "string"}},
        "reading": {"type": "string"},
        "whyQuestion": SHARED_ANSWER_PROPERTIES["whyQuestion"],
        "compareSuggestions": SHARED_ANSWER_PROPERTIES["compareSuggestions"],
        "wantsChart": {"type": "boolean"},
        "wantsDashboard": SHARED_ANSWER_PROPERTIES["wantsDashboard"],
        "dashboardName": SHARED_ANSWER_PROPERTIES["dashboardName"],
        "cannotAnswerReason": {"type": ["string", "null"]},
        # 사용자가 질문에서 계속 지킬 규칙으로 말한 것(2026-11-25 "답 먼저", 데스크톱이 소스 메모에 더한다).
        "rule": {"type": ["string", "null"]},
    },
    "required": ["tables", "reading", "whyQuestion", "wantsChart"],
}
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "sql": {"type": ["string", "null"]},
        **DECLARED_PROPERTIES,
        # 질문이 확인된 정의와 다르게 명시한 기준(이번 계산에만, calculation_overrides).
        "overrides": {"type": ["array", "null"], "items": {"type": "object", "properties": {"sqlTable": {"type": "string"}, **OVERRIDE_PROPERTIES}}},
    },
    "required": ["sql", "shape", "assumptions", "unmatchedTerms"],
}
# 단일 호출의 답: 질의 필드와 테이블 선택이 줄 route.
_SINGLE_SCHEMA: dict[str, Any] = {
    **_SCHEMA,
    "properties": {**_SCHEMA["properties"], **{key: _CHOICE_SCHEMA["properties"][key]
                                               for key in ("whyQuestion", "compareSuggestions", "wantsChart", "wantsDashboard", "dashboardName", "rule")}},
    "required": [*_SCHEMA["required"], "whyQuestion", "wantsChart"],
}
_TEXT_TYPES = ("CHAR", "TEXT", "STRING", "VARCHAR", "UNKNOWN", "JSON")
# 표본 값(examples)을 모델에게 보여 줄 컬럼 수의 상한(테이블당).
MAX_EXAMPLE_FIELDS = 60


class SqlPlanningModel(QueryPlanner):
    """모델이 소스 엔진의 읽기 전용 SQL 질의 하나를 계획으로 쓴다."""

    OPERATION = AnalysisOperationType.SQL
    QUERY_PARAMETERS = ("statement", "shape", "valueColumn")
    ANSWER_STATE = (*QueryPlanner.ANSWER_STATE, "_local", "_period_fragments", "_accepted")

    def __init__(self, provider: LlmProvider, sources: Mapping[str, AnalysisSource], clock: Any = None,
                 examples: Sequence[Mapping[str, Any]] = (), reusable_plans: Sequence[Mapping[str, Any]] = (),
                 preferences: Sequence[answer_preferences.Preference] = ()) -> None:
        super().__init__(provider, clock=clock, preferences=preferences, examples=examples)
        # 같은 질문의 이전 답(요청의 reusablePlans, plan_reuse). 첫 계획에서 키가 같은 하나를 모델 호출 없이 다시 쓴다.
        self.reusable_plans = [dict(item) for item in reusable_plans if isinstance(item, Mapping)]
        self._reuse_tried = False
        self.reused_from: Mapping[str, Any] | None = None
        self._replayed_statement: str | None = None
        self._replayed_rules = ""  # 다시 쓴 답이 처음 받은 규칙의 표시: 지금 규칙을 받은 답으로 적지 않는다.
        # 계획으로 받아들인 답: (실행할 질의 문장, 모델이 쓴 답, 그 답이 받은 규칙의 표시). 답에 딸린 상태라 고친 답을 쓰지 못하면 함께 돌아온다.
        # 다시 쓸 기록은 보여 줄 답이 정해진 뒤 이것으로 만든다(``_replay_record``).
        self._accepted: tuple[str, Mapping[str, Any], str] | None = None
        self._plan_key: str | None = None
        # 다시 쓴 답이 처음 계산된 질문: 그 답의 "이번 계산 변경" 근거 문구는 그 질문에 있다.
        self._override_text: str | None = None
        self.sources = dict(sources)
        engine = engine_for(self.sources)
        if engine is None:
            raise AnalysisError("These sources cannot be queried together.")
        self.engine = engine
        self.tables = table_names(self.sources)
        self._explorer: SchemaExplorer | None = None
        # 이번 질의에서 현지 시각으로 바꿔 읽는 컬럼(``_local_reads``).
        self._local: dict[str, dict[str, int]] = {}
        # 적용 기간마다 질의의 그 자리에 넣은 조건 글자(적용 기록과 같은 순서). 결과 검사가 그 조건을 알아보는 데 쓴다.
        self._period_fragments: list[str] = []

    # ---- 계획 ------------------------------------------------------------------------------

    def _plan(self, request: PlannerRequest, feedback: Mapping[str, Any] | None) -> AnalysisPlan:
        self._catalog_sources = {source.source_id: source for source in request.catalog.sources}
        if self._explorer is None:
            self._explorer = SchemaExplorer(request.catalog.sources, self.tables, self._described)
            self.check_record["exploration"] = self._explorer.calls
        self._request_text = request.request_text
        answer = self._replayed_answer(request) if feedback is None and self._planning_rounds <= 1 else None
        replayed = answer is not None
        if answer is None:
            answer = self._fresh_answer(request, feedback)
        self._take_basis(answer)
        self._remember(answer.get("assumptions"), self.assumptions)
        self._remember(answer.get("unmatchedTerms"), self.unmatched_terms)
        self._take_requested_change(answer)
        if self._planning_rounds <= 1:
            self._take_hints(answer)
        if "sql" not in answer:
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason='The answer has no "sql" field; use "sql": null only when the catalog cannot answer.')
        if answer["sql"] is None:
            self.no_matching_data = NoMatchingDataError(reason_for_user(answer.get("cannotAnswerReason"), self._request_text))
            raise self.no_matching_data
        plan, definitions = self._sql_plan(answer)
        self.check_record["definitions"] = definitions
        statement = str(plan.operations[0].parameters["statement"])
        if replayed:
            self._replayed_statement = statement
        self._accepted = (statement, answer, self._replayed_rules if replayed else self._rules_mark())
        return plan

    def _fresh_answer(self, request: PlannerRequest, feedback: Mapping[str, Any] | None) -> Mapping[str, Any]:
        """모델에게 받는 답: 테이블을 아직 고르지 않았으면 고르고(작은 프로젝트는 모든 테이블로 단일 호출), 질의를 받는다."""
        assert self._explorer is not None
        if self._chosen is None:
            everything = self._explorer.describe_all() if not self._explorer.omitted else []
            size = len(json.dumps(everything, ensure_ascii=False, separators=(",", ":"), default=str))
            if everything and size <= single_call_limit():
                self._chosen, self._single = everything, True
                self._explorer.calls.append({"tool": "describe_tables", "tables": [str(entry.get("sqlTable")) for entry in everything]})
            else:
                # 앞선 시도(선택이 지도에 없는 이름을 댄 것 등)는 선택이 받는다. 질의 단계는 새 선택으로 처음 쓴다.
                self._choose(request, feedback)
                feedback = None
                report_progress("WRITING_QUERY")
        answer = self._query(request, None if self._single else self._reading, feedback, "sql_answer" if self._single else "sql_query")
        if self._single and self._planning_rounds <= 1:
            self._check_why(answer, request.request_text)
            self._routing = route_from(answer)
            self._take_rule(answer)
        return answer

    # ---- 같은 질문의 이전 계산 방식 (계획 W8, plan_reuse) -----------------------------------------------

    def plan_key(self, request_text: str | None = None) -> str:
        """질문(주지 않으면 이 요청의 질문)의 계획 키(plan_reuse.plan_key). 이 요청의 키는 한 번 계산한다."""
        if request_text is not None:
            return self._key_for(request_text)
        if self._plan_key is None:
            self._plan_key = self._key_for(self._request_text)
        return self._plan_key

    def _key_for(self, request_text: str) -> str:
        offset = self._clock().utcoffset()
        instructions: tuple[Any, ...] = (_INSTRUCTIONS, _SINGLE_INSTRUCTIONS, _CHOICE_INSTRUCTIONS, _SCHEMA, _SINGLE_SCHEMA, _CHOICE_SCHEMA)
        # 이 질문에 적용될 선호도 계획에 영향을 준다: 선호가 생기거나 바뀌기 전의 답은 다시 쓰지 않는다. 선호가 없으면 키는 예전과 같다.
        applied = [preference.text for preference in self._preferences_for(request_text)]
        if applied:
            instructions = (*instructions, ("userPreferences", applied))
        return plan_reuse.plan_key(
            request_text, engine=self.engine, tables=self.tables, sources=self.sources,
            model=(self.provider.provider_name, self.provider.model), utc_offset=str(offset), instructions=instructions)

    def _preferences_for(self, request_text: str) -> list[answer_preferences.Preference]:
        """계획 키에 드는 선호: 모델에 보내는 것 중 용어가 질문에 있는 것 모두와 이번 말이 가르친 것(보내는 순서). 보내는 것을 모두 키에
        넣으면 다른 주제의 선호가 하나 늘 때마다 저장한 답이 모두 다시 계획된다."""
        sent = answer_preferences.to_send(self.preferences, request_text, self._learned)
        related = answer_preferences.relevant(sent, request_text)
        return [preference for preference in sent if preference is self._learned or preference in related]

    def _rules_mark(self) -> str:
        """이 요청이 모델에 보내는 선호 전체의 표시(plan_reuse.rules_mark)."""
        return plan_reuse.rules_mark([item.text for item in answer_preferences.to_send(self.preferences, self._request_text, self._learned)])

    def learn_preference(self, text: str, terms: Sequence[str]) -> None:
        """배운 선호는 계획 키에도 들어간다: 저장된 뒤 같은 질문에 같은 선호 집합이 적용될 때만 키가 같아 이 답을 다시 쓰고, 그 선호의 용어가
        질문에 없거나 더 관련 있는 선호로 집합이 바뀌면 키가 달라 다시 계획한다(다른 기준의 답을 다시 쓰지 않는다)."""
        super().learn_preference(text, terms)
        self._plan_key = None

    def drop_preferences(self, ids: Sequence[str]) -> None:
        super().drop_preferences(ids)
        self._plan_key = None

    def correct_from(self, question: str, query: str, change: str | None) -> None:
        """이번 요청이 이전 답을 고치는 정정이면(follow_up CORRECTION) 그 답의 질문·실행 질의·바꿀 점을 계획의 참고로 둔다. 표 고르기에는
        그 질의가 읽은 표를, 질의 쓰기에는 질의를 보낸다: 사용자가 바꾸라고 하지 않은 표·정의·조건이 처음부터 다시 계획되며 바뀌지 않게 한다."""
        text = without_local_reads(query).strip()
        if text:
            self._correcting = {"question": question.strip()[:600], "query": text, **({"change": change.strip()[:200]} if change and change.strip() else {})}

    def use_saved(self, answer: Mapping[str, Any]) -> None:
        """이번 말이 저장한 답과 같은 것을 물으면(follow_up) 그 답을 이 요청의 첫 재사용 후보로 둔다. 키 비교는 그대로라
        테이블·메타데이터·모델·선호가 바뀌었으면 다시 계획한다."""
        if isinstance(answer.get("reuse"), Mapping):
            self.reusable_plans = [{"runId": answer.get("runId"), "askedAt": answer.get("askedAt"), "confirmed": True,
                                    "reuse": dict(answer["reuse"])}, *self.reusable_plans]

    def _replayed_answer(self, request: PlannerRequest) -> Mapping[str, Any] | None:
        """키가 같은 이전 답이 있으면 그 답(모델 호출 없음)과, 그 답이 받았던 테이블·읽은 방식·차트 판단을 되살린다.
        사용자가 AIDA의 질문에 답한 요청은 질문 글자만으로 같은 요청이 아니므로 다시 쓰지 않는다. 이후 검사·실행은
        새 답과 같다. 거부되면 일반 수정(같은 수정 횟수)으로 이어지고, 그때 모델은 되살린 테이블로 새 질의를 쓴다."""
        assert self._explorer is not None
        if self._reuse_tried or not self.reusable_plans or self.clarification_answer is not None:
            return None
        self._reuse_tried = True
        candidate = plan_reuse.chosen_candidate(self.reusable_plans, self.plan_key(), self._rules_mark())
        if candidate is None:
            return None
        record = candidate["reuse"]["replay"]
        self._replayed_rules = record["rules"] if isinstance(record.get("rules"), str) else ""
        if record.get("single") is True:
            if self._explorer.omitted:
                return None
            chosen = list(self._explorer.describe_all())
        else:
            chosen = list(self._explorer.run("describe_tables", {"tables": list(record["tables"])}).get("tables") or [])
            if len(chosen) != len(record["tables"]):
                return None
        self._chosen, self._single = chosen, record.get("single") is True
        self._reading = str(record.get("reading") or "")[:MAX_READING_CHARACTERS]
        self._routing = route_from({"wantsChart": record.get("chart"), "wantsDashboard": record.get("dashboard"), "dashboardName": record.get("dashboardName")})
        if not self._single:
            self.check_record["reading"] = self._reading
        self.reused_from = plan_reuse.reused_from(candidate)
        if isinstance(record.get("question"), str) and record["question"].strip():
            self._override_text = record["question"]
        return dict(record["answer"])

    def _quoted_request(self) -> str:
        """다시 쓴 답이 인용한 말은 그 답이 처음 계산된 질문에 있다."""
        return self._override_text or self._request_text

    def _replay_record(self, statement: str) -> Mapping[str, Any] | None:
        """보여 주는 답(실행한 질의 ``statement``)을 다시 쓸 기록. 답이 정해진 뒤의 상태로 만들어 다시 쓴 답이 보여 준 답과 같다.
        받아들인 답이 이 질의의 것이 아니면 None이다."""
        if self._accepted is None or self._accepted[0] != statement:
            return None
        _, answer, rules = self._accepted
        # 이 요청에서 정해진 변경 요청 표시와 이 실행이 쓴 차트 선택은 답이 그 필드를 뺐어도 남긴다: 다시 쓸 때 알림과 차트가 같다.
        stored = {key: value for key, value in answer.items() if key != "chartChoice"}
        if self.requested_change:
            stored["requestedChange"] = self.requested_change
        if self._chart_choice:
            stored["chartChoice"] = dict(self._chart_choice)
        return plan_reuse.replay_record(stored, tables=[str(entry.get("sqlTable")) for entry in self._chosen or ()] if not self._single else [],
                                        single=self._single, reading=self._reading, chart=self._routing["chart"],
                                        question=self._override_text or self._request_text, route=self._routing, rules=rules)

    def reuse_summary(self, plan: AnalysisPlan) -> Mapping[str, Any]:
        """결과의 ``planning.reuse``: 이 요청의 계획 키, 실행한 계획을 다시 쓸 기록(정상으로 끝났고 되묻기 답이 없는 답만. 쓰이는 것은
        사용자가 저장한 답뿐이다), 이전 답을 다시 썼으면 그 답(``reusedFrom``). 다시 쓴 계획이 거부돼 새 질의를 실행했으면 ``reusedFrom``은 남기지 않는다."""
        operation = plan.operations[0] if len(plan.operations) == 1 else None
        statement = str(operation.parameters.get("statement")) if operation is not None and operation.operation == AnalysisOperationType.SQL else None
        summary: dict[str, Any] = {"planKey": self.plan_key()}
        # 사용자가 AIDA의 되묻기에 답한 요청의 계획은 그 답에 기대므로, 같은 질문 글자의 다음 요청이 다시 쓰지 않게 남기지 않는다(``_finished_clean``).
        record = self._replay_record(statement) if statement is not None and self._finished_clean() else None
        if record is not None:
            summary["replay"] = dict(record)
        if self.reused_from is not None:
            used = statement is not None and statement == self._replayed_statement
            # 다시 쓴 계획이 검사·실행에서 거부돼 새 질의로 답했으면 시도만 기록한다(내부용).
            summary["reusedFrom" if used else "reuseRejectedFrom"] = dict(self.reused_from)
            # 실제로 채택한 재사용 계획에 반영된 선호(계획 키에 든 것). 모델에 보낸 것(preferencesApplied)과 따로 남기고,
            # 데스크톱이 같이 사용 기록을 갱신한다. 후보를 찾기만 하고 거부된 재사용은 남기지 않는다.
            reused = [preference.id for preference in self._preferences_for(self._request_text) if preference.id]
            if used and reused:
                summary["preferencesUsed"] = reused
        return summary

    def _query(self, request: PlannerRequest, reading: str | None, feedback: Mapping[str, Any] | None, name: str) -> Mapping[str, Any]:
        """질의 호출 하나: 질문 원문, 그것을 읽은 방식, route, 고른 테이블. 읽은 방식이 없으면
        단일 호출: 모든 테이블을 주고 모델이 route를 질의와 함께 돌려준다."""
        assert self._chosen is not None
        if reading is None:
            # 고정된 부분 먼저(모든 테이블, 프로젝트의 요청마다 같음), 요청은 그 뒤에.
            document: dict[str, Any] = {"engine": self.engine, "tables": self._chosen,
                                        "request": request.request_text, "now": _now_text(self._clock())}
            instructions, schema, cache_key = _SINGLE_INSTRUCTIONS, _SINGLE_SCHEMA, self._cache_key("answer")
        else:
            # 고정된 부분 먼저(엔진, 요청, 고른 테이블), 늘어나는 부분은 마지막에.
            document = {
                "engine": self.engine,
                "request": request.request_text,
                "now": _now_text(self._clock()),
                "reading": reading,
                "route": {"chart": self._routing["chart"]},
                "tables": self._chosen,
            }
            instructions, schema, cache_key = _INSTRUCTIONS, _SCHEMA, self._cache_key()
        if self.clarification_answer is not None:
            # 측정값에 대한 AIDA의 질문에 사용자가 한 답: 질의는 사용자가 고른 것을 센다.
            document["userAnswer"] = dict(self.clarification_answer)
        if self._correcting is not None:
            # 사용자가 고치는 답의 질문·질의·바꿀 점: 바꾸라는 것만 바꾸고 나머지는 그 질의대로 쓴다.
            document["correcting"] = dict(self._correcting)
        examples = self._examples(request.request_text)
        if examples:
            document["verifiedExamples"] = examples
        preferences = self._user_preferences(request.request_text)
        if preferences:
            document["userPreferences"] = preferences
        if feedback is not None:
            document["previousAttempt"] = feedback
        return self.provider.complete_json(JsonRequest(
            name=name, instructions=instructions,
            input_text=json.dumps(document, ensure_ascii=False, separators=(",", ":"), default=str),
            schema=schema, cache_key=cache_key,
        ))

    def plan_written_query(self, catalog: Any, answer: Mapping[str, Any],
                           compare_previous: bool = True) -> tuple[AnalysisPlan, Mapping[str, Any]]:
        """코드가 쓴 질의(대시보드 지표 빌더, metric_builder)를 모델 답과 같은 결정적 단계로 계획한다(모델 호출 없음).
        ``answer``는 모델 답과 같은 모양(``sql``, ``shape``, 선택 ``valueColumn``·``timeColumn``)이다. 기간 계산, 확인된 조건,
        현지 시각 읽기, 지표 정의, 읽기 전용 검사가 채팅 답과 같게 적용되므로 같은 조건의 숫자가 채팅 결과와 같다.
        이 계획기의 소스 전부를 고른 테이블로 본다. 거부되면 이유를 밝힌 LlmError다.
        ``compare_previous=False``면 이전 기간 비교를 만들지 않는다: 비교는 데이터 범위를 읽는 질의(``_comparable``)가
        필요하고 저장되면 계산마다 질의 하나가 더 붙는다. 질의마다 요금이 붙는 소스(클라우드)의 카드가 이것을 쓴다."""
        self._catalog_sources = {source.source_id: source for source in catalog.sources}
        self._chosen = [{"sqlTable": table} for table in self.tables.values()]
        self._request_text = ""
        return self._sql_plan(answer, compare_previous)

    def _sql_plan(self, answer: Mapping[str, Any], compare_previous: bool = True) -> tuple[AnalysisPlan, Mapping[str, Any]]:
        """답의 SQL을 다른 모든 질의처럼 검사한다: 고른 테이블에 대한 읽기 전용 SELECT 하나, 정의된 지표와
        조건 적용. 형식이 잘못됐거나 거부된 질의는 이유를 밝힌 LlmError다."""
        statement = answer.get("sql")
        if not isinstance(statement, str) or not statement.strip():
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason="sql must be one SELECT or null.")
        statement = statement.strip().rstrip(";").strip()
        shape = answer.get("shape") if answer.get("shape") in SHAPE_OPERATIONS else "list"
        self._overrides = ()
        try:
            self._overrides = calculation_overrides.checked_overrides(
                calculation_overrides.with_source_ids(answer.get("overrides"), self.tables), self._override_text or self._request_text, {source_id: definitions_of(source) for source_id, source in self.sources.items()},
                {source_id: [field.name for field in getattr(self._catalog_sources.get(source_id), "fields", ())] for source_id in self.sources},
                self.tables)
        except ValueError as error:
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason=str(error)[:MAX_NOTE_CHARACTERS]) from error
        self._check_written_periods(statement)
        written = statement
        # AIDA가 현지 시각으로 바꿔 읽을 컬럼: 아래의 기간 계산과 테이블 읽기 자리가 같은 결정을 쓴다.
        self._local = self._local_reads(statement)
        try:
            statement, periods, template, relative, fixed = self._with_periods(statement)
            statement, metrics, metric_records = self._with_metrics(statement)
            if template is not None:
                template, _, _ = self._with_metrics(template)
            facts = query_facts(statement, self.engine, self.tables.values())
        except AnalysisError as error:
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason=str(error)[:MAX_NOTE_CHARACTERS]) from error
        self._check_relative_intent(periods)
        used = [source_id for source_id, table in self.tables.items() if _key(table) in facts.tables]
        if not used:
            # 카탈로그 테이블을 하나도 읽지 않는 질의는 아무것도 없는 데서 답한다.
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason="The query reads no catalog table; answer from the data or return sql null.")
        chosen = {_key(str(entry.get("sqlTable"))) for entry in self._chosen}
        others = [self.tables[source_id] for source_id in used if _key(self.tables[source_id]) not in chosen]
        if others:
            names = ", ".join(str(entry.get("sqlTable")) for entry in self._chosen)
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason=f"The query reads {', '.join(others)}, which was not chosen; use only: {names}.")
        self._check_override_scope(used, metrics)
        wanted, condition_records, unapplied = self._source_conditions(used)
        try:
            statement, conditions = self._with_conditions(statement, wanted)
            if template is not None:
                template, _ = self._with_conditions(template, wanted)
        except AnalysisError as error:
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason=str(error)[:MAX_NOTE_CHARACTERS]) from error
        parameters: dict[str, Any] = {"engine": self.engine, "statement": statement, "shape": shape}
        if template is not None:
            # 대시보드 새로고침이 상대 기간만 다시 계산하는 질의(지표·조건은 이미 들어 있다, sql_periods).
            parameters["statementTemplate"] = template
            parameters["relativePeriods"] = relative
            parameters["fixedPeriods"] = fixed
        for key in ("valueColumn", "timeColumn"):
            if isinstance(answer.get(key), str) and answer[key].strip():
                parameters[key] = answer[key].strip()
        times = column_times(answer.get("columnTimes"))
        if times:
            # 저장된 계획(대시보드 카드)도 같은 선언을 다시 쓴다. 맞는지는 결과마다 값으로 확인한다(result_meanings).
            parameters["columnTimes"] = times
        units = column_units(answer.get("columnUnits"))
        if units:
            parameters["columnUnits"] = units
        # 컬럼별 선언 전에 저장한 답(같은 질문의 재사용)은 주 숫자의 척도만 있다. 읽는 쪽(result_meanings)이 둘을 같이 읽는다.
        if answer.get("measureKind") == "rate" and answer.get("rateScale") in ("fraction", "percent"):
            parameters["rateScale"] = answer["rateScale"]
        if compare_previous and shape == "value" and template is None:
            comparison = self._previous_period_query(written, wanted, periods)
            if comparison is not None:
                parameters["comparison"] = comparison
        plan = AnalysisPlan(tuple(used), (AnalysisOperation(AnalysisOperationType.SQL, parameters),), DEFAULT_RESULT_ROWS)
        # 계산 근거: 사용한 정의와 상태(초안 지표는 실제 적용한 구성 요소 포함), 적용하지 않은 초안 조건, 이번 계산 변경.
        definitions: dict[str, Any] = {"metrics": metrics, "conditions": conditions}
        if metric_records or condition_records:
            definitions["used"] = metric_records + condition_records
        if unapplied:
            definitions["unappliedConditions"] = unapplied
        if self._overrides:
            definitions["overrides"] = [calculation_overrides.override_record(override, self.tables[override.source_id], definitions_of(self.sources[override.source_id]))
                                        for override in self._overrides]
        if periods:
            definitions["periods"] = periods
        if self._recent_periods:
            definitions["recentPeriods"] = list(self._recent_periods)
        mappings = self._code_mappings_read(statement, used)
        if mappings:
            definitions["codeMappings"] = mappings
        return plan, definitions

    def _previous_period_query(self, written: str, wanted: Mapping[str, Sequence[str]],
                               current: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        """값 하나를 내는 질의가 고정 기간 하나(연·월·일과 그 범위)로 계산했으면, 그 기간만 바로 앞 같은 길이 기간으로 바꾼
        질의(지표 카드의 이전 기간 비교, ``sql_periods.previous_period``). 기간을 뺀 나머지(지표 정의, 확인된 조건)는 본 질의와
        같은 단계로 만든다. 비교는 보조 정보다: 만들 수 없거나(기간이 둘 이상, 상대 기간, 시각) 두 기간을 견줄 수 없으면
        (``_comparable``) None이고 본 계획은 그대로다.
        기록 ``{"statement", "periods"}``의 기간은 실제 적용한 이전 기간이다."""
        matches = list(PERIOD_REFERENCE.finditer(written))
        if len(matches) != 1:
            return None
        reference = matches[0]
        field, _, span = reference.group(1).rpartition(":")
        previous = previous_period(span)
        if previous is None or not field.strip():
            return None
        shifted = written[:reference.start()] + "{{period:" + field.strip() + ":" + previous + "}}" + written[reference.end():]
        # 기간 펼치기는 계산 근거용 상태(최근 기간, 시각 단위)를 남긴다: 본 질의의 것을 지킨다.
        kept = (list(self._recent_periods), list(self._period_timed), list(self._period_fragments))
        try:
            statement, periods, template, _, _ = self._with_periods(shifted)
            statement, _, _ = self._with_metrics(statement)
            statement, _ = self._with_conditions(statement, wanted)
        except (AnalysisError, LlmError):
            return None
        finally:
            self._recent_periods, self._period_timed, self._period_fragments = kept
        if template is not None or len(periods) != 1 or len(current) != 1 or not period_coverage.comparable(
                current[0], periods[0], self._data_range(self._stored_field(str(current[0].get("field", "")))), self._local_now()):
            return None
        return {"statement": statement, "periods": periods}

    def _data_range(self, stored: tuple[str, str, str] | None) -> period_coverage.DataRange | None:
        """저장 필드(``_stored_field``)의 데이터 범위(현지). 저장 필드가 아니거나 읽지 못하거나 시간이 넘으면 None."""
        if stored is None:
            return None
        table, column, reading = stored
        bounds = value_bounds(self.engine, self.sources, table, column, COVERAGE_TIMEOUT_SECONDS)
        first, last = (self._local_moment(value, reading) for value in bounds) if bounds is not None else (None, None)
        return period_coverage.DataRange.of(first, last) if first is not None and last is not None else None

    def _local_now(self) -> datetime.datetime:
        """요청의 기준 시각(사용자 현지, 시간대 표시 없음: 기간 기록과 같은 모양)."""
        return self._clock().astimezone(user_zone()).replace(tzinfo=None)

    def _code_mappings_read(self, statement: str, used: Sequence[str]) -> list[dict[str, Any]]:
        """질의가 읽는 테이블의 필드 중 코드표의 대응(``codeMeanings``, llm_planning.code_meanings)을 받은 필드와 그 코드표.
        계산 근거에 "이 필드는 코드표의 대응을 함께 보고 계산했다"로 남긴다(확인 단계 없음, 2026-11-25 계획). 질의가 그 필드
        이름을 쓰지 않으면 남기지 않는다."""
        tables = {_key(self.tables[source_id]) for source_id in used}
        found: list[dict[str, Any]] = []
        for entry in self._chosen or ():
            table = str(entry.get("sqlTable") or "")
            if _key(table) not in tables:
                continue
            for field in entry.get("fields") or ():
                meanings = field.get("codeMeanings") if isinstance(field, Mapping) else None
                name = str(field.get("name") or "") if isinstance(field, Mapping) else ""
                if not isinstance(meanings, Mapping) or not name:
                    continue
                if re.search(r"(?<![0-9A-Za-z_])" + re.escape(name) + r"(?![0-9A-Za-z_])", statement, re.IGNORECASE):
                    values = meanings.get("values") if isinstance(meanings.get("values"), Mapping) else {}
                    found.append({"field": f"{table}.{name}", "codeTable": str(meanings.get("table") or ""), "codes": len(values)})
        return found

    def _check_override_scope(self, used: Sequence[str], metrics: Sequence[str]) -> None:
        """변경은 이번 질의가 읽는 소스와 쓰는 지표에만 걸린다. 쓰지 않는 대상의 변경은 기술 수정 대상이다."""
        written = {name.lower() for name in metrics}
        for override in self._overrides:
            table = self.tables[override.source_id]
            if override.source_id not in used:
                problem = f"the query does not read {table}"
            elif override.kind == "METRIC" and f"{table}:{override.target}".lower() not in written:
                problem = f"the query does not use {{{{metric:{table}:{override.target}}}}}"
            else:
                continue
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason=f"An override changes '{override.target}' of {table}, but {problem}.")

    def _columns(self, source_id: str) -> set[str]:
        return {field.name.lower() for field in getattr(self._catalog_sources.get(source_id), "fields", ())}

    def _source_conditions(self, used: Sequence[str]) -> tuple[dict[str, list[str]], list[dict[str, Any]], list[dict[str, Any]]]:
        """읽는 소스마다 자동 적용할 조건: 확인된 조건에 이번 계산 변경을 반영한 것. 초안 조건은 적용하지 않고
        (질문이 말하면 모델이 질의에 직접 쓴다) 적용하지 않은 조건으로 기록한다. (소스별 조건, 사용한 조건 기록, 미적용 기록).
        확인된 조건이라도 모든 엔진에서 같은 뜻으로 쓸 수 없는 식(예전에 저장된 정의)은 AIDA가 넣지 않는다: 모델이 그 엔진의
        SQL로 직접 쓰고(``planner_definitions``의 ``appliedByAida: false``), 미적용 기록에 이유(``NOT_PORTABLE``)를 남긴다."""
        from note_definitions import portable_problem

        wanted: dict[str, list[str]] = {}
        records: list[dict[str, Any]] = []
        unapplied: list[dict[str, Any]] = []
        for source_id in used:
            table = self.tables[source_id]
            items = [item for item in ((definitions_of(self.sources[source_id]) or {}).get("conditions") or [])
                     if isinstance(item, Mapping) and item.get("condition")]
            confirmed = [item for item in items if status_of(item) == "CONFIRMED"]
            overridden = calculation_overrides.overridden_conditions(confirmed, [item for item in self._overrides if item.source_id == source_id])
            applied = [item for item in overridden if portable_problem(str(item["condition"]), metric=False) is None]
            unapplied.extend(without_none({"table": table, "condition": str(item["condition"]), "description": item.get("description") or None,
                                            "reason": "NOT_PORTABLE"}) for item in overridden if item not in applied)
            if applied:
                wanted[source_id] = [str(item["condition"]) for item in applied]
            records.extend(without_none({"kind": "CONDITION", "table": table, "condition": str(item["condition"]), "status": "CONFIRMED",
                                          "description": item.get("description") or None, "overridden": item.get("overridden")}) for item in applied)
            unapplied.extend(without_none({"table": table, "condition": str(item["condition"]), "description": item.get("description") or None})
                             for item in items if status_of(item) != "CONFIRMED")
        return wanted, records, unapplied

    def _choose(self, request: PlannerRequest, feedback: Mapping[str, Any] | None) -> None:
        """테이블 선택: 지도와 질문을 넣고 테이블, 읽은 방식, route를 받는다.

        어떤 테이블로도 답할 수 없는 요청은 여기서 끝난다(맞는 데이터 없음). 알려진 테이블을 하나도
        대지 않은 답은 형식이 잘못된 답이다(planner의 단일 수정이 다시 묻는다)."""
        assert self._explorer is not None
        document: dict[str, Any] = {"engine": self.engine, "map": self._explorer.map(),
                                    "request": request.request_text, "now": _now_text(self._clock())}
        if self.clarification_answer is not None:
            document["userAnswer"] = dict(self.clarification_answer)
        if self._correcting is not None:
            # 사용자가 고치는 답이 읽은 표: 바꾸라는 말이 없으면 같은 표를 고른다.
            read = self._read_tables(self._correcting["query"])
            if read:
                document["correcting"] = {"question": self._correcting["question"], "tables": read}
        # 지도의 digest: 테이블이나 메타데이터가 바뀌지 않으면 프로젝트의 모든 요청에서 같다(캐시된 앞부분).
        self.check_record["mapDigest"] = _digest({"instructions": _CHOICE_INSTRUCTIONS, "engine": self.engine, "map": document["map"]})
        # 사용자가 대시보드에 둔, 이것과 비슷한 질문과 그 질의가 읽는 테이블.
        examples = [{"question": item["question"], "tables": self._read_tables(item["sql"]), "checkedBy": item["checkedBy"]}
                    for item in self._examples(request.request_text)]
        examples = [item for item in examples if item["tables"]]
        if examples:
            document["verifiedExamples"] = examples
        preferences = self._user_preferences(request.request_text)
        if preferences:
            document["userPreferences"] = preferences
        if feedback is not None:
            document["previousAttempt"] = feedback
        answer = self.provider.complete_json(JsonRequest(
            name="sql_tables", instructions=_CHOICE_INSTRUCTIONS,
            input_text=json.dumps(document, ensure_ascii=False, separators=(",", ":"), default=str),
            schema=_CHOICE_SCHEMA, cache_key=self._cache_key("tables"),
        ))
        self._check_why(answer, request.request_text)
        tables = answer.get("tables") if isinstance(answer.get("tables"), list) else []
        reason = answer.get("cannotAnswerReason")
        if not tables and isinstance(reason, str) and reason.strip():
            self.no_matching_data = NoMatchingDataError(reason_for_user(reason, request.request_text))
            raise self.no_matching_data
        described = self._explorer.run("describe_tables", {"tables": tables})
        if not described.get("tables"):
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason="Choose tables by their sqlTable names in the map.")
        self._chosen = list(described["tables"])
        reading = answer.get("reading")
        self._reading = reading.strip()[:MAX_READING_CHARACTERS] if isinstance(reading, str) else ""
        self._routing = route_from(answer)
        self._take_rule(answer)
        self.check_record["reading"] = self._reading

    def _read_tables(self, statement: str) -> list[str]:
        """질의가 읽는 카탈로그 테이블(지도가 나열하는 이름). 검증된 예시의 실행 질의와, 정정이 고치는 답의 모델이 쓴 질의(자리표시자
        그대로)를 읽는다. 읽을 수 없으면 비어 있다."""
        try:
            facts = query_facts(_parseable(statement), self.engine, self.tables.values())
        except AnalysisError:
            return []
        return [table for table in self.tables.values() if _key(table) in facts.tables]

    def _cache_key(self, call: str = "query") -> str:
        """테이블과 호출이 같으면 키도 같다: 한 프로젝트의 테이블 선택은 캐시된 지시와 지도를 공유하고,
        질의 호출은 자기 지시를 공유한다. 호출마다 키가 따로 있어서 두 프롬프트가 따로 라우팅된다."""
        import hashlib

        return f"aida-{call}-" + hashlib.sha256("\n".join(sorted(self.tables.values())).encode("utf-8")).hexdigest()[:24]

    def _described(self, document: Mapping[str, Any]) -> Mapping[str, Any]:
        """테이블 하나의 전체 planner 항목: 저장된 카탈로그 문서와 질의할 때 쓰는 이름. AIDA가 현지 시각으로 바꿔 읽는 컬럼
        (``sql_local_time``)은 LOCAL로 알려 모델이 옮기지 않게 한다."""
        entry = {**document, "sqlTable": self.tables[document["sourceId"]]}
        source = self._catalog_sources.get(document["sourceId"])
        shifts = shifted_columns(source, self._user_offset()) if source is not None else {}
        if shifts:
            entry["fields"] = [{**item, "timeZone": "LOCAL"} if str(item.get("name", "")).lower() in shifts else item
                               for item in document.get("fields", ())]
        return self._with_examples(entry)

    def _with_examples(self, entry: dict[str, Any]) -> dict[str, Any]:
        """값을 나열하지 않은 텍스트 컬럼에 표본 값(``examples``)을 붙인다: 모델이 날짜 순서·접두어·공백 같은 값의 표기를
        보고 변환을 쓰게 한다(sql_runner.value_examples). 원격 소스는 읽지 않고, 읽지 못하면 붙이지 않는다."""
        source = self.sources.get(entry["sourceId"])
        if source is None or source.execution_kind == ExecutionKind.REMOTE:
            return entry
        wanted = [str(item["name"]) for item in entry.get("fields", ()) if _wants_examples(item)][:MAX_EXAMPLE_FIELDS]
        found = value_examples(self.engine, self.sources, self.tables[entry["sourceId"]], wanted)
        if found:
            entry["fields"] = [{**item, "examples": found[item["name"]]} if item.get("name") in found else item for item in entry["fields"]]
        return entry

    def _user_offset(self) -> datetime.timedelta:
        return self._clock().astimezone(user_zone()).utcoffset() or datetime.timedelta(0)

    def _local_reads(self, written: str) -> dict[str, dict[str, int]]:
        """``{source id: {컬럼: 더할 분}}``: 지정 시간대 컬럼을 기간 조건 밖(묶기·표시·정렬·계산, ``*``)에서 쓰는 테이블.
        설정한 시간대는 항상 적용한다. 모델이 쓴 계산은 해석하지 않는다(다른 시간대를 요청하면 모델이 현지 시각에서 바꾼다).
        질의를 읽지 못하면 빈 결과다(뒤의 검사가 질의를 거부한다). 이름으로만 보므로 같은 이름의 다른 테이블 컬럼은 함께
        바꿔 읽을 수 있다(결과는 같고 그 질의의 기간 조건이 인덱스를 못 탈 수 있다)."""
        import sqlglot

        from sqlglot import exp

        from sql_guard import _DIALECTS, _reference_key, table_key

        offset = self._user_offset()
        candidates = {source_id: shifts for source_id in self.tables
                      if (source := self._catalog_sources.get(source_id)) is not None and (shifts := shifted_columns(source, offset))}
        if not candidates:
            return {}
        text = PERIOD_REFERENCE.sub("1 = 1", written)
        try:
            text = self._with_metrics(text)[0]
        except (AnalysisError, LlmError):
            pass
        try:
            tree = sqlglot.parse_one(text, read=_DIALECTS.get(self.engine, self.engine))
        except Exception:  # noqa: BLE001 - 어떤 parse 실패든 뒤의 검사가 이유를 밝힌다.
            return {}
        read = {_reference_key(table) for table in tree.find_all(exp.Table) if isinstance(table.this, exp.Identifier)}
        names = {identifier.name.lower() for identifier in tree.find_all(exp.Identifier)}
        every = any(not isinstance(star.parent, exp.Count) and not isinstance(getattr(star.parent, "parent", None), exp.Count)
                    for star in tree.find_all(exp.Star))
        return {source_id: shifts for source_id, shifts in candidates.items()
                if table_key(self.tables[source_id]) in read and (every or names & set(shifts))}

    # ---- 메모 정의 --------------------------------------------------------------------------

    def _metrics(self) -> dict[str, list[tuple[str, Mapping[str, Any]]]]:
        """``{name (소문자): [(source id, metric), ...]}``: 각 소스가 이해한 지표(확인·초안 모두), 이번 계산 변경을 반영한 것.
        두 소스가 정의한 이름은 지표 둘로 남고, 질의가 쓸 소스를 지정한다(``table:name``)."""
        found: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
        for source_id, source in self.sources.items():
            for metric in ((definitions_of(source) or {}).get("metrics") or []):
                if isinstance(metric, Mapping) and metric.get("name") and metric.get("expression"):
                    mine = [override for override in self._overrides if override.source_id == source_id]
                    metric = calculation_overrides.overridden_metric(metric, mine, self._columns(source_id)) if mine else metric
                    found.setdefault(str(metric["name"]).strip().lower(), []).append((source_id, metric))
        return found

    def _with_metrics(self, statement: str) -> tuple[str, list[str], list[dict[str, Any]]]:
        """각 ``{{metric:name}}``(또는 ``{{metric:<sqlTable>:name}}``)을 그 소스의 정의된 식으로 바꾼다.
        (질의, 쓴 지표 이름, 사용한 지표 기록: 상태와 실제 적용한 구성 요소).

        식의 컬럼은 질의가 부르는 그대로의 지표 소스 테이블에, 같은 질의 수준(FROM 또는 JOIN)에서
        묶이므로, 다른 테이블의 같은 이름 컬럼이 대신 합산될 수 없다."""
        from sqlglot import exp
        import sqlglot

        from note_definitions import for_engine, portable_problem
        from sql_guard import _DIALECTS, _reference_key, is_cte_reference, table_key

        if not _METRIC.search(statement):
            return statement, [], []
        metrics = self._metrics()
        chosen: list[tuple[str, Mapping[str, Any]]] = []

        def mark(match: re.Match) -> str:
            reference = match.group(1).strip()
            table, separator, name = reference.rpartition(":")
            candidates = metrics.get(name.strip().lower(), [])
            if separator:
                candidates = [item for item in candidates if table_key(self.tables[item[0]]) == table_key(table.strip())]
            if not candidates:
                raise AnalysisError(f"'{reference}' is not a defined metric; use a name from definitions.metrics.")
            if len(candidates) > 1:
                tables = ", ".join(f"{{{{metric:{self.tables[item[0]]}:{item[1]['name']}}}}}" for item in candidates)
                raise AnalysisError(f"Several sources define '{name.strip()}'; name the one you mean: {tables}.")
            chosen.append(candidates[0])
            return f"aida_metric_{len(chosen) - 1}()"

        dialect = _DIALECTS.get(self.engine, self.engine)
        tree = sqlglot.parse_one(_METRIC.sub(mark, statement), read=dialect)
        # 지표 자리마다 넣을 식. 질의는 다시 쓰지 않고 원문의 그 자리 글자만 바꾼다(모델이 쓴 나머지는 글자 그대로 실행한다).
        texts: dict[int, str] = {}
        for marker in list(tree.find_all(exp.Anonymous)):
            match = re.fullmatch(r"aida_metric_(\d+)", str(marker.name))
            if not match:
                continue
            source_id, metric = chosen[int(match.group(1))]
            name, expression = str(metric["name"]), str(metric["expression"])
            problem = portable_problem(expression, metric=True)
            if problem is not None:
                raise AnalysisError(f"Metric '{name}' is stored with {problem}, which AIDA cannot write the same way in every engine; "
                                    "compute it in the query from the note's words instead of {{metric:...}}.")
            select = marker.find_ancestor(exp.Select)
            here = [item for item in ([select.args.get("from")] + list(select.args.get("joins") or [])) if item is not None] if select else []
            tables = [item.this for item in here if isinstance(item.this, exp.Table) and isinstance(item.this.this, exp.Identifier)
                      and not is_cte_reference(item.this) and _reference_key(item.this) == table_key(self.tables[source_id])]
            if len(tables) != 1:
                problem = "is not" if not tables else "appears more than once"
                raise AnalysisError(f"Metric '{name}' sums {self.tables[source_id]}'s columns, but {self.tables[source_id]} {problem} "
                                    "in the FROM or JOIN of the query level that computes it.")
            alias = tables[0].alias_or_name
            formula = for_engine(sqlglot.parse_one(expression), dialect)
            for column in formula.find_all(exp.Column):
                column.set("table", exp.to_identifier(alias))
            texts[int(match.group(1))] = exp.Paren(this=formula).sql(dialect=dialect)
        if set(texts) != set(range(len(chosen))):
            raise AnalysisError("Write each {{metric:...}} as a value of the query, not inside a string or comment.")
        counter = iter(range(len(chosen)))
        expanded = _METRIC.sub(lambda _: texts[next(counter)], statement)
        names = list(dict.fromkeys(f"{self.tables[source_id]}:{metric['name']}" for source_id, metric in chosen))
        records = {f"{self.tables[source_id]}:{metric['name']}": metric_record(self.tables[source_id], metric) for source_id, metric in chosen}
        return expanded, [f"{self.tables[source_id]}:{metric['name']}" for source_id, metric in chosen], [records[name] for name in names]

    def _with_periods(self, statement: str) -> tuple[str, list[dict[str, str]], str | None, list[dict[str, Any]], list[dict[str, Any]]]:
        """각 ``{{period:<field>:<기간>}}``을 AIDA가 계산한 경계 조건으로 바꾼다(``sql_periods``). 상대 기간은 이 요청의
        기준 시각에서 계산하고, 경계는 그 시각의 UTC offset으로 옮긴다. 상대 기간이 있으면 그 자리만 남긴 템플릿과
        상대·고정 기간 기록도 돌려준다."""
        from sql_guard import _DIALECTS

        now = self._clock().astimezone(user_zone())
        offset = now.utcoffset() or datetime.timedelta(0)
        dialect = _DIALECTS.get(self.engine, self.engine)
        self._recent_periods = []
        matches = list(PERIOD_REFERENCE.finditer(statement))
        recent = [index for index, match in enumerate(matches) if match.group(1).rsplit(":", 1)[-1].strip().lower() == "recent"]
        if not recent:
            self._period_timed = _timed_references(statement)
            return expand_periods_with_template(statement, dialect, offset, self._period_field, now, self._period_fragments)
        # 길이 없는 "최근"(``recent``): 먼저 최근 RECENT_DAYS일로 펼쳐 기간 필드를 찾는다. 그 필드의 마지막 값이 이 창보다 앞이면
        # (데이터가 지금 전에 끝남) 마지막 값의 날까지 RECENT_DAYS일 구간으로 다시 쓴다. 빈 결과 대신 데이터가 있는 최근을 보이고,
        # 어느 쪽으로 계산했는지 기록한다(``definitions.recentPeriods``, 계산 근거에 한 줄).
        def with_token(text: str, index: int, token: str) -> str:
            match = matches[index]
            reference = _RECENT_TOKEN.sub(":" + token + "}}", match.group(0))
            return text[:match.start()] + reference + text[match.end():]

        plain = statement
        for index in reversed(recent):
            plain = with_token(plain, index, f"last_{RECENT_DAYS}_days")
        expanded = expand_periods_with_template(plain, dialect, offset, self._period_field, now, self._period_fragments)
        applied = expanded[1]
        anchored = statement
        moved = False
        for index in reversed(range(len(matches))):
            if index not in recent:
                continue
            period = applied[index] if index < len(applied) else {}
            label = str(period.get("field") or "")
            record: dict[str, Any] = {"field": label, "days": RECENT_DAYS}
            latest = self._latest_day(label)
            start = str(period.get("start") or "")[:10]
            if latest is not None and start and latest.isoformat() < start:
                first = latest - datetime.timedelta(days=RECENT_DAYS - 1)
                anchored = with_token(anchored, index, f"{first.isoformat()}..{latest.isoformat()}")
                record["latest"] = latest.isoformat()
                moved = True
            else:
                anchored = with_token(anchored, index, f"last_{RECENT_DAYS}_days")
            self._recent_periods.insert(0, record)
        if not moved:
            self._period_timed = _timed_references(plain)
            return expanded
        self._period_timed = _timed_references(anchored)
        return expand_periods_with_template(anchored, dialect, offset, self._period_field, now, self._period_fragments)

    def _latest_day(self, label: str) -> datetime.date | None:
        """기간 필드의 마지막 값의 현지 날짜. 현지 시각으로 옮긴 필드면 그 원본 필드를 읽는다(``period_coverage.period_base``).
        원본이 카탈로그 필드가 아니거나 읽을 수 없으면 None."""
        from sql_runner import latest_value

        stored = self._stored_field(label)
        if stored is None:
            return None
        table, column, reading = stored
        moment = self._local_moment(latest_value(self.engine, self.sources, table, column), reading)
        return moment.date() if isinstance(moment, datetime.datetime) else moment

    def _stored_field(self, label: str) -> tuple[str, str, str] | None:
        """기간 기록의 필드가 가리키는 저장 필드 ``(table, column, 시간대 읽기)``. 카탈로그 필드가 아니면 None."""
        table, _, column = period_coverage.period_base(label).rpartition(".")
        source_id = next((key for key, name in self.tables.items() if name == table), None)
        if source_id is None:
            return None
        field = self._catalog_field(source_id, column)
        if field is None:
            return None
        return table, field.name, _time_zone(field, self._catalog_sources[source_id].system) or ""

    def _local_moment(self, value: Any, reading: str) -> datetime.datetime | datetime.date | None:
        """저장된 시각 값을 사용자 현지 시각(시간대 없는 datetime)으로. 날짜는 그대로. 시간대가 있는 값은 현지로 바꾸고,
        없는 값은 필드의 저장 시간대(UTC, 고정 offset)에서 옮긴다. 현지·모름은 그대로다. 읽을 수 없으면 None."""
        if isinstance(value, str) and re.match(r"^\d{4}-\d{2}-\d{2}", value.strip()):
            text = value.strip().replace(" ", "T", 1)
            try:
                value = datetime.datetime.fromisoformat(text) if len(text) > 10 else datetime.date.fromisoformat(text)
            except ValueError:
                return None
        user = self._clock().astimezone(user_zone()).utcoffset() or datetime.timedelta(0)
        if isinstance(value, datetime.datetime):
            if value.tzinfo is not None:
                return (value.astimezone(datetime.timezone.utc) + user).replace(tzinfo=None)
            return value - stored_offset(reading, user) + user
        if isinstance(value, datetime.date):
            return value
        return None

    def _check_written_periods(self, statement: str) -> None:
        """모델이 ``{{period:...}}`` 대신 날짜·시각 필드에 경계를 직접 쓴 비교(``billed_on >= CAST('2026-11-01' AS DATE)``)를
        거부한다. 그렇게 쓴 기간은 AIDA가 계산·기록하지 않아 계산 근거에 보이지 않고, 상대 기간("이번 달")이면 저장된
        대시보드 카드가 다음 달에도 같은 날짜를 읽는다. 거부는 기존 수정 경로(기술 수정)가 받는다.
        대상은 한쪽이 날짜 리터럴(``'YYYY-MM-DD…'`` 문자열이나 그 CAST)뿐이고 다른 쪽 컬럼이 날짜·시각 필드로 풀리는 비교다.
        날짜가 아닌 값('2026-10' 같은 텍스트 월), 컬럼끼리의 비교, 무엇인지 알 수 없는 컬럼은 대상이 아니다."""
        import sqlglot
        from sqlglot import exp

        from sql_guard import _DIALECTS

        try:
            tree = sqlglot.parse_one(_parseable(statement), read=_DIALECTS.get(self.engine, self.engine))
        except Exception:  # noqa: BLE001 - 파싱은 뒤의 읽기 전용 검사가 이유와 함께 거부한다
            return

        def literal_side(node: Any) -> bool:
            if node is None or node.find(exp.Column) is not None:
                return False
            texts = [item for item in node.find_all(exp.Literal) if item.is_string]
            return bool(texts) and all(_DATE_LITERAL.match(str(item.this)) for item in texts)

        for node in tree.find_all(exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ, exp.NEQ, exp.Between):
            if isinstance(node, exp.Between):
                column_side, bounds = node.this, [node.args.get("low"), node.args.get("high")]
            elif literal_side(node.expression):
                column_side, bounds = node.this, [node.expression]
            elif literal_side(node.this):
                column_side, bounds = node.expression, [node.this]
            else:
                continue
            if not all(literal_side(bound) for bound in bounds):
                continue
            column = column_side.find(exp.Column) if column_side is not None else None
            select = column.find_ancestor(exp.Select) if column is not None else None
            if select is None:
                continue
            try:
                field = self._field_at(select, column, tree, 0)
            except AnalysisError:
                continue
            if any(word in field.data_type.lower() for word in ("date", "time")):
                raise LlmError(LlmErrorKind.INVALID_PLAN, reason=(
                    # 300자 안에 지시와 비교 기간 예시가 모두 들어가게 짧게, 지시를 먼저 쓴다(잘리면 모델이 못 본다).
                    f"The query bounds {field.label} itself ({node.sql()[:40]}); never write a boundary yourself. Write each period as "
                    "{{period:<field>:<period>}}, e.g. {{period:<field>:<=2021-12-31}} for an open range or one date, or this_month "
                    "when the question names it.")[:MAX_NOTE_CHARACTERS])

    def _check_relative_intent(self, periods: Sequence[Mapping[str, Any]]) -> None:
        """질문이 지원 상대 기간("이번 달", "최근 7일")을 말했는데 계획이 그 기간을 고정 날짜로 계산해 쓴 경우를 거부한다
        (``{{period:billed_on:2026-11}}``). 그렇게 저장된 카드는 다음 달에도 같은 달을 읽는다. 계획이 그 토큰을 상대 기간으로
        이미 썼으면 통과하고, 고정 기간이 그 토큰의 지금 범위와 정확히 같을 때만 거부한다: "작년 이번 달"(2025-11)처럼 다른
        고정 기간에 쓴 정상 계획은 거부하지 않는다. 거부는 기존 수정 경로(기술 수정)가 받는다."""
        from sql_periods import relative_period, stated_relative_periods

        relative = {str(period.get("relative")) for period in periods if period.get("relative")}
        # 비교로 쓴 기간(<=2021-12-31 등)은 상대 기간의 지금 범위와 같을 수 없다: 대조하지 않는다.
        fixed = [(str(period.get("start")), str(period.get("end")), str(period.get("field"))) for period in periods
                 if not period.get("relative") and not period.get("comparison")]
        if not fixed:
            return
        now = self._clock().astimezone(user_zone()).replace(tzinfo=None)
        for words, token in stated_relative_periods(self._request_text):
            if token in relative:
                continue
            ranges = set()
            for date_only in (False, True):
                try:
                    span = relative_period(token, now, date_only=date_only)
                except AnalysisError:
                    continue
                ranges.add((span.start.isoformat(timespec="minutes"), span.end.isoformat(timespec="minutes")))
            for start, end, field in fixed:
                if (start, end) in ranges:
                    raise LlmError(LlmErrorKind.INVALID_PLAN, reason=(
                        f"The question says '{words}', a period relative to now, but the query fixes it as {start} to {end} on {field}; "
                        f"write {{{{period:<field>:{token}}}}} so the period moves with time.")[:MAX_NOTE_CHARACTERS])

    def _period_field(self, marker: Any, column: Any) -> PeriodField:
        """기간 참조의 컬럼이 그 질의 수준(FROM 또는 JOIN)에서 가리키는 필드. 카탈로그 테이블의 컬럼이면 그 필드의
        타입과 시간대를 쓴다. CTE나 subquery의 컬럼이면 그 안으로 따라간다: 원본 컬럼을 그대로 넘긴 것이면 그
        원본 필드, 질의가 계산한 값(시간 규칙대로 현지 시각으로 옮긴 값 등)이면 현지 시각으로 읽는다."""
        from sqlglot import exp

        select = marker.find_ancestor(exp.Select)
        if select is None:
            raise AnalysisError(f"The period field {column.sql()} is not inside a query.")
        if not isinstance(column, exp.Column):
            # 기간 자리에 쓴 식(현지 시각으로 옮긴 값, CAST 등)은 CTE가 내보낸 같은 식과 같은 검사로 판정한다.
            return self._traced(select, column, marker.root(), 0, column.sql())
        return self._field_at(select, column, marker.root(), 0)

    def _field_at(self, select: Any, column: Any, root: Any, depth: int) -> PeriodField:
        from sqlglot import exp

        from sql_guard import _reference_key, is_cte_reference, table_key

        problem = AnalysisError(f"The period field {column.sql()} must be a column of one table, CTE or subquery in the FROM or JOIN "
                                "of the query level where the period is written.")
        here = [item.this for item in ([select.args.get("from")] + list(select.args.get("joins") or [])) if item is not None]
        by_key = {table_key(table): source_id for source_id, table in self.tables.items()}
        if column.table:
            here = [item for item in here if item.alias_or_name.lower() == column.table.lower()]
        catalog, derived = [], []
        for item in here:
            if isinstance(item, exp.Table) and isinstance(item.this, exp.Identifier) and not is_cte_reference(item) and _reference_key(item) in by_key:
                source_id = by_key[_reference_key(item)]
                field = self._catalog_field(source_id, column.name)
                if field is not None or column.table:
                    catalog.append((source_id, field))
            elif isinstance(item, (exp.Subquery, exp.Table, exp.Lateral)):
                # LATERAL은 subquery처럼 따라간다(모델이 현지 시각을 계산하는 흔한 형태).
                inner = item.this if isinstance(item, (exp.Subquery, exp.Lateral)) else _cte_query(root, item.name)
                branches = _branches(inner)
                if branches and (column.table or _projection(branches[0], column.name) is not None):
                    derived.append(branches)
        if not catalog and not derived and depth < 8:
            # 이 수준에 없는 컬럼: LATERAL 안의 SELECT는 바깥 질의의 테이블을 볼 수 있다. 그 바깥 수준에서 찾는다.
            # CTE나 FROM의 subquery는 바깥을 볼 수 없으므로 올라가지 않는다.
            enclosing = select.find_ancestor(exp.Lateral, exp.CTE, exp.Select)
            outer = enclosing.find_ancestor(exp.Select) if isinstance(enclosing, exp.Lateral) else None
            if outer is not None:
                return self._field_at(outer, column, root, depth + 1)
        if len(catalog) + len(derived) != 1:
            raise problem
        if catalog:
            source_id, field = catalog[0]
            if field is None:
                raise problem
            source = self._catalog_sources[source_id]
            # AIDA가 현지로 바꿔 읽는 컬럼의 경계는 옮기지 않는다.
            reading = "LOCAL" if field.name.lower() in self._local.get(source_id, {}) else _time_zone(field, source.system) or ""
            return PeriodField(f"{self.tables[source_id]}.{field.name}", field.data_type or "", reading)
        # UNION의 각 갈래는 첫 갈래의 컬럼과 같은 위치의 식을 내보낸다. 갈래마다 따라가고, 모두 같은 방식으로
        # 시각을 읽을 때만 받는다(한 갈래는 UTC 원본, 다른 갈래는 현지로 옮긴 값이면 경계 하나로 자를 수 없다).
        branches = derived[0]
        position = _projection_position(branches[0], column.name)
        fields = []
        for branch in branches:
            projection = _projection(branch, column.name) if position is None else _projection_at(branch, position)
            if projection is None:
                raise problem
            fields.append(self._traced(branch, projection, root, depth + 1, column.sql()))
        if len({(field.data_type.lower(), field.reading) for field in fields}) != 1:
            raise AnalysisError(f"The parts of the UNION behind {column.sql()} read the time differently; give each part the same reading "
                                "or write the period in each part.")
        return fields[0]

    def _traced(self, select: Any, node: Any, root: Any, depth: int, label: str) -> PeriodField:
        """CTE·subquery가 내보내는 식이 담는 시각. 시간 의미를 바꾸지 않는 식(괄호, 날짜·시각 타입으로의 CAST,
        같은 방식으로 읽는 값끼리의 COALESCE)은 원본 필드의 타입과 시간대를 그대로 쓴다. 원본의 저장 시간대에서
        사용자 시간대로 정확히 옮긴 식(``+ INTERVAL``, ``DATE_ADD``, ``DATEADD``)은 현지 시각이다. 그 밖의 식은
        무엇을 담는지 알 수 없으므로 추정하지 않고 이유와 함께 거부한다."""
        from sqlglot import exp

        unknown = AnalysisError(f"AIDA cannot tell what time {label} holds ({node.sql()[:120]}); write the period on the stored field, "
                                "on a plain copy or CAST of it, or on its shift to local time.")
        if depth > 8:
            raise unknown
        if isinstance(node, exp.Paren):
            return self._traced(select, node.this, root, depth + 1, label)
        if isinstance(node, exp.Column):
            return self._field_at(select, node, root, depth + 1)
        if isinstance(node, (exp.Cast, exp.TryCast)):
            inner = self._traced(select, node.this, root, depth + 1, label)
            target = node.to.sql().lower()
            if not any(word in target for word in ("date", "time")) or target.split("(")[0].strip() in {"time", "timetz"}:
                raise unknown
            if target.split("(")[0].strip() == "date" and inner.reading not in {"", "LOCAL", "DECLARED"}:
                # UTC·offset으로 저장된 시각을 날짜로 자르면 저장된 시간대의 날짜다. 현지 날짜로 볼 수 없다.
                raise AnalysisError(f"{label} cuts {inner.label}, stored as {inner.reading}, to a date in that zone, not in local time; "
                                    "write the period on the time itself.")
            return PeriodField(inner.label, target, inner.reading)
        if isinstance(node, exp.Coalesce):
            fields = [self._traced(select, item, root, depth + 1, label) for item in [node.this, *node.expressions]]
            if len({(field.data_type.lower(), field.reading) for field in fields}) != 1:
                raise unknown
            return fields[0]
        shift = _time_shift(node)
        if shift is None:
            raise unknown
        base_node, minutes = shift
        base = self._traced(select, base_node, root, depth + 1, label)
        if base.reading not in {"UTC"} and not re.fullmatch(r"[+-]\d{2}:\d{2}", base.reading):
            raise AnalysisError(f"{label} shifts {base.label}, which is already read in local time; write the period on {base.label} itself.")
        user = self._clock().astimezone(user_zone()).utcoffset() or datetime.timedelta(0)
        needed = int((user - stored_offset(base.reading, user)).total_seconds() // 60)
        if minutes != needed:
            raise AnalysisError(f"{label} shifts {base.label} by {minutes} minutes, but moving it to local time needs {needed}; "
                                "write the period on the stored field instead.")
        return PeriodField(f"{label} (shifted to local time from {base.label})", base.data_type, "LOCAL")

    def _catalog_field(self, source_id: str, name: str) -> Any:
        source = self._catalog_sources.get(source_id)
        return next((item for item in (source.fields if source else ()) if item.name.lower() == name.lower()), None)

    def _with_conditions(self, statement: str, conditions_by_source: Mapping[str, Sequence[str]]) -> tuple[str, list[str]]:
        """각 소스를 자동 적용 조건(``_source_conditions``)과 현지 시각 변환(``self._local``)을 거쳐 읽는다: FROM·JOIN에 쓴 그 테이블
        이름 자리만 ``(SELECT * FROM 테이블 WHERE 조건) 별칭``으로 바꾼다. 변환할 컬럼이 있으면 ``*`` 대신 컬럼 목록이며,
        조건은 안쪽에서 저장값을 읽는다. 질의의 나머지는 다시 쓰지 않고 원문 글자 그대로 둔다.
        이름 자리는 tokenizer 위치로 찾고(``sql_guard.table_spans``), parse한 트리가 센 참조 수와 같을 때만 바꾼다.
        다르면(같은 이름의 CTE, FROM 밖에 쓴 이름) 자리를 확신할 수 없으므로 이유와 함께 모델에게 돌려보낸다."""
        from collections import Counter

        from sqlglot import exp
        import sqlglot

        from sql_guard import _DIALECTS, _reference_key, is_cte_reference, table_key, table_spans

        wanted = {table_key(self.tables[source_id]): (self.tables[source_id], list(conditions_by_source.get(source_id) or ()), source_id)
                  for source_id in self.tables if conditions_by_source.get(source_id) or source_id in self._local}
        if not wanted:
            return statement, []
        dialect = _DIALECTS.get(self.engine, self.engine)
        tree = sqlglot.parse_one(statement, read=dialect)
        counted = Counter(_reference_key(table) for table in tree.find_all(exp.Table)
                          if isinstance(table.this, exp.Identifier) and not is_cte_reference(table) and _reference_key(table) in wanted)
        spans = [span for span in table_spans(statement, self.engine) if span.key in wanted]
        if Counter(span.key for span in spans) != counted:
            names = ", ".join(wanted[key][0] for key in counted)
            raise AnalysisError(f"AIDA applies the confirmed conditions and local time of {names} where each is read; write each of them right after FROM "
                                "or JOIN (not hidden by a CTE of the same name).")
        applied: list[str] = []
        expanded = statement
        for span in sorted(spans, key=lambda item: item.start, reverse=True):
            name, conditions, source_id = wanted[span.key]
            shifts = self._local.get(source_id)
            columns = local_select_list([field.name for field in self._catalog_sources[source_id].fields], shifts, dialect) if shifts else "*"
            where = " AND ".join(f"({_condition_text(condition, dialect)})" for condition in conditions)
            reader = f"(SELECT {columns} FROM {statement[span.start:span.end]}{' WHERE ' + where if where else ''})"
            expanded = expanded[:span.start] + reader + ("" if span.has_alias else f" {span.last_part}") + expanded[span.end:]
            applied.extend(condition for condition in conditions if condition not in applied)
        return expanded, applied

    def _examples(self, request_text: str) -> list[Mapping[str, str]]:
        """요청과 비슷한 검증된 예시(llm_planning.similar_examples)의 질문과 질의."""
        return [{"question": str(item.get("question", ""))[:300], "sql": without_local_reads(str(item.get("sql", ""))), "checkedBy": checked_by(item)}
                for item in similar_examples(self.examples, request_text)]

    # ---- 수정 -----------------------------------------------------------------------------

    def _attempt_of(self, plan: AnalysisPlan) -> dict[str, Any]:
        return {"sql": without_local_reads(str(plan.operations[0].parameters.get("statement")))}

    def _examined(self, parameters: Mapping[str, Any], result: AnalysisResult) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        try:
            facts = query_facts(str(parameters.get("statement", "")), self.engine, self.tables.values())
        except AnalysisError:
            facts = QueryFacts(frozenset())
        return self._checks(parameters, result, facts), self._basis(facts)

    def _basis(self, facts: QueryFacts) -> dict[str, Any]:
        """질의의 계산 기준: 읽는 테이블, 적용 기간, 텍스트 비교 조건과 그 연산자(첫 질의와 대조해 달라진 것을 보인다)."""
        names = {_key(table): table for table in self.tables.values()}
        return {
            "tables": sorted(names[key] for key in facts.tables if key in names),
            "periods": [dict(period) for period in (self.check_record.get("definitions") or {}).get("periods") or []],
            "filters": sorted(({"field": f"{names.get(comparison.table, comparison.table)}.{comparison.column}", "operator": comparison.operator,
                                "values": list(comparison.values)}
                               for comparison in facts.comparisons), key=lambda entry: (entry["field"], entry["operator"], entry["values"])),
        }

    def _checks(self, parameters: Mapping[str, Any], result: AnalysisResult, facts: QueryFacts) -> list[dict[str, Any]]:
        """결과 검사의 모든 지적(result_checks): 질의의 실수(쓰지 않은 정의된 지표, 요청이 말한 컬럼을 쓰지 않음,
        자기 자신으로 나눈 비율, 선언과 어긋난 결과 형태, join이 반복시킨 행 위의 SUM/AVG, 지표의 기간 기준 컬럼과
        다른 기간)와 맥락에 따라 맞을 수 있는 신호(행 없음, 0이거나 빈 답, 같은 비율, 늘어나는 깔때기, 데이터에 없는
        비교 값, count 아래의 반복 join 키). 0이나 빈 답만으로 원인(요약 테이블 지연 등)을 추정하지 않는다."""
        found: list[dict[str, Any]] = []
        definitions = self.check_record.get("definitions") or {}
        # 요청이 정의된 단어로 부르는 지표를 질의가 정의에서 가져오지 않았다. 확인된 지표면 다시 쓰기, 초안이면 경고.
        # 질문의 같은 구간에서 겹친 이름은 더 긴 이름만 부른 것으로 본다. 한 단어가 여러 소스의 정의를 가리키면 이름만으로는
        # 어느 것인지 모르므로 요구하지 않는다.
        applied = set(definitions.get("metrics") or [])
        used = {_key(self.tables[source_id]) for source_id in self.tables if _key(self.tables[source_id]) in facts.tables} or set(map(_key, self.tables.values()))
        metrics_by_key: dict[str, tuple[str, Mapping[str, Any]]] = {}
        for source_id, source in self.sources.items():
            if _key(self.tables[source_id]) not in used:
                continue
            for metric in ((definitions_of(source) or {}).get("metrics") or []):
                metrics_by_key[f"{self.tables[source_id]}:{metric.get('name')}"] = (source_id, metric)
        called = result_checks.mentioned_names(self._request_text, {
            qualified: [str(metric.get("name", ""))] + [str(alias) for alias in metric.get("aliases") or []]
            for qualified, (_, metric) in metrics_by_key.items()})
        wanted = [next(iter(keys)) for keys in called.values() if len(keys) == 1]
        for qualified in dict.fromkeys(wanted):
            source_id, metric = metrics_by_key[qualified]
            if qualified not in applied:
                found.append(result_checks.item(
                    "UNUSED_METRIC", f"The request asks for '{metric['name']}', which the note of {self.tables[source_id]} defines; "
                                     f"write {{{{metric:{qualified}}}}} where it is computed.",
                    metric=str(metric["name"]), table=self.tables[source_id], status=status_of(metric)))
        found.extend(period_coverage.period_column_items(definitions))
        found.extend(self._unused_stated_conditions(str(parameters.get("statement", ""))))
        found.extend(result_checks.self_division_items(str(parameters.get("statement", "")), self.engine))
        if (self._chart_request or {}).get("type") == "funnel":
            found.extend(result_checks.growing_funnel_items(result, parameters.get("valueColumn")))
        found.extend(result_checks.declaration_items(self._spec, parameters, result, MAX_ANSWER_ROWS))
        found.extend(result_checks.value_items(result, parameters.get("valueColumn"), "query"))
        # 데이터를 읽는 검사(각각 자기 읽기 전용 질의)는 나란히 돈다. 결과는 이 순서를 유지한다.
        checks: list[Any] = []
        by_table = {_key(table): source_id for source_id, table in self.tables.items()}
        for comparison in facts.comparisons:
            source_id = by_table.get(comparison.table)
            if source_id is None or not self._has_field(source_id, comparison.column) or not self._is_text(source_id, comparison.column):
                continue
            stored = self._stored(source_id, comparison.column)
            for value in comparison.values[:5]:
                # 나열된 값은 존재한다. 나열된 집합을 완전하다고 보지 않는다(비거나 길거나 출력할 수 없는
                # 값은 나열하지 않고, 그 뒤에 값이 더해졌을 수 있다). 그 밖은 데이터에서 검사하고,
                # 없다고 확인된 것만 알린다(경고: 조건을 추측으로 바꾸지 않는다).
                if stored is not None and value in stored:
                    continue
                # 같음·IN으로 찾는 값이 없으면 질의의 실수일 수 있다(모델에게 알린다). 제외 조건(<>, NOT IN)의 없는 값은
                # 결과를 비우지 않으므로 경고로만 남는다.
                checks.append(self._absent_value_check(source_id, comparison.column, value, stored, comparison.operator in {"=", "IN"}))
        if any(entry["code"] in {"NO_ROWS", "ZERO_VALUE", "EMPTY_VALUE"} for entry in found):
            # 결과가 비었거나 값이 없다: 조건마다 그 조건만으로 맞는 행이 있는지 본다. 다른 검사가 맡은 바로 그 조건식만
            # 건너뛴다(같은 컬럼의 다른 조건은 본다): 글자 같음·IN은 위의 값 검사가, 범위 검사가 맡는 기간이 넣은 경계는 아래가 맡는다.
            applied = list(definitions.get("periods") or [])
            period_conditions: set[tuple[str, str]] = set()
            for period, fragment in zip(applied, self._period_fragments if len(self._period_fragments) == len(applied) else []):
                stored_period = self._stored_field(str(period.get("field", "")))
                if stored_period is not None and period.get("start") and period.get("end") and not period.get("comparison"):
                    period_conditions.update((_key(stored_period[0]), text) for text in condition_texts(fragment, self.engine))
            conditions = [condition for condition in facts.conditions
                          if by_table.get(condition.table) is not None and self._has_field(by_table[condition.table], condition.column)
                          and not (condition.text_equality and self._is_text(by_table[condition.table], condition.column))
                          and (condition.table, condition.sql) not in period_conditions]
            for condition in conditions[:result_checks.MAX_CHECKED_CONDITIONS]:
                source_id = by_table[condition.table]
                checks.append(self._unmatched_condition_check(source_id, self._field_name(source_id, condition.column), condition.sql))
        if facts.aggregates:
            totals = self._repeated_totals(str(parameters.get("statement", "")), by_table)
            found.extend(totals)
            # 합·평균·건수의 되풀이는 위에서 확인했다. 그 밖(``COUNT(*)`` 등)은 join 뒤 테이블의 키가 반복되면 경고로만 남긴다.
            told = {entry["table"] for entry in totals}
            for join in facts.joins:
                source_id = by_table.get(join.joined_table)
                if source_id is not None and self.tables[source_id] not in told:
                    checks.append(self._repeated_key_check(source_id, join.joined_column, join.other_table))
        # 적용 기간마다 그 기간 필드(옮긴 시각이면 원본)의 데이터 범위가 기간을 덮는지. 필드마다 질의 하나.
        by_field: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
        for period in period_coverage.requested(definitions.get("periods") or [], self._period_timed):
            stored = self._stored_field(str(period.get("field", "")))
            if stored is not None:
                by_field.setdefault(stored, []).append(period)
        checks.extend(self._coverage_check(stored, periods) for stored, periods in by_field.items())
        if checks:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=min(len(checks), result_checks.MAX_PARALLEL_CHECKS)) as pool:
                found.extend(entry for entry in pool.map(lambda check: check(), checks) if entry)
        return found

    def _coverage_check(self, stored: tuple[str, str, str], periods: Sequence[Mapping[str, Any]]) -> Any:
        """적용 기간이 그 필드의 데이터 범위 밖으로 나가는지(``period_coverage.coverage_item``). 어느 표가 기간을 덮는지는 표 선택이 연결 때
        관찰한 범위(지도의 ``timeRanges``)로 미리 본다. 여기서는 실행 시점의 실제 범위로 알린다(저장된 범위는 새로고침 시점의 것이다)."""
        def check() -> dict[str, Any] | None:
            data = self._data_range(stored)
            return period_coverage.coverage_item(f"{stored[0]}.{stored[1]}", periods, data, self._local_now(), "row") if data is not None else None
        return check

    def _absent_value_check(self, source_id: str, column: str, value: str, stored: set[str] | None, ask: bool = True) -> Any:
        def check() -> dict[str, Any] | None:
            if value_occurs(self.engine, self.sources, self.tables[source_id], column, value) is not False:
                return None
            hint = f" Stored values include: {', '.join(sorted(stored)[:12])}." if stored else ""
            return result_checks.item("VALUE_NOT_FOUND", f"'{value}' does not occur in {self.tables[source_id]}.{column}.{hint}",
                                      field=f"{self.tables[source_id]}.{column}", column=column, value=value, ask=True if ask else None)
        return check

    def _unmatched_condition_check(self, source_id: str, column: str, condition: str) -> Any:
        """결과가 비었거나 값이 0·빈 값일 때: 질의의 조건 하나(컬럼 하나와 상수, 타입·연산자 무관)만으로 그 표에 맞는 행이
        있는지. 없으면 그 조건이 데이터에 없다는 사실과 그 컬럼의 실제 최솟값·최댓값을 알린다(모델에게, 답 뒤 참고로).
        조건이 무엇을 뜻하는지(연도인지 금액인지)는 보지 않는다: 모델이 쓴 조건을 그대로 다시 물을 뿐이다.
        조건 하나씩만 본다: 각각은 맞는 행이 있는데 함께는 없는 경우는 알 수 없다. 읽지 못하거나 시간이 넘으면 지적 없음."""
        def check() -> dict[str, Any] | None:
            table = self.tables[source_id]
            if condition_matches(self.engine, self.sources, table, condition, COVERAGE_TIMEOUT_SECONDS) is not False:
                return None
            bounds = None if self._is_text(source_id, column) else value_bounds(self.engine, self.sources, table, column, COVERAGE_TIMEOUT_SECONDS)
            first, last = (_bound_text(value) for value in bounds) if bounds is not None else (None, None)
            held = f" {table}.{column} holds values from {first} to {last}." if first is not None and last is not None else ""
            return result_checks.item("CONDITION_UNMATCHED", f"No row of {table} satisfies {condition}.{held}",
                                      field=f"{table}.{column}", column=column, condition=condition[:result_checks.MAX_CONDITION_CHARACTERS],
                                      first=first, last=last, ask=True)
        return check

    def _repeated_totals(self, statement: str, by_table: Mapping[str, str]) -> list[dict[str, Any]]:
        """join 때문에 같은 행을 한 묶음에서 여러 번 더하거나 세는 집계(``join_repeats``). 질의가 읽는 바로 그 행에서 확인한다.

        합계·평균은 너무 커지므로 다시 쓰기다. 건수는 일부러 복사본마다 세는 질의도 있다("주문당 항목 수"): 모델이 판단할 근거로 알린다.
        확인 질의가 실패하거나(시간, 엔진 문법) 수 상한을 넘거나 값이 온 길을 따라갈 수 없으면 되풀이된다고 단정하지 않는다: 모델에게 한 번 묻고, 남으면 확인하지 못했다고 알린다."""
        owners = {self.tables[source_id]: source_id for source_id in by_table.values()}
        known: dict[tuple[str, str], bool] = {}

        def unique(table: str, column: str) -> bool:
            column = self._field_name(owners[table], column)
            if (table, column) not in known:
                known[table, column] = self._one_row_per_key(table, column) is True
            return known[table, column]

        try:
            found = repeated_total_probes(statement, self.engine, {key: self.tables[source_id] for key, source_id in by_table.items()},
                                          {table: getattr(self._catalog_sources.get(source_id), "fields", ()) or () for table, source_id in owners.items()}, unique)
        except AnalysisError:
            return []
        if not found:
            return []
        # 집계마다 질의 하나라 수를 제한한다. 넘친 집계는 확인하지 못한 것으로 알린다.
        checked = [total for total in found if total.probe is not None][:result_checks.MAX_REPEAT_PROBES]
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=result_checks.MAX_PARALLEL_CHECKS) as pool:
            measured = dict(zip((total.probe for total in checked),
                                pool.map(lambda total: probe_number(self.engine, self.sources, str(total.probe), COVERAGE_TIMEOUT_SECONDS), checked)))
        items: list[dict[str, Any]] = []
        for total in found:
            times = measured.get(total.probe)
            if times is not None and times <= 1:
                continue
            valued, where = " and ".join(total.valued), f"{total.by}.{total.column}" if total.column else total.by
            proven = times is not None
            text = f"{where} repeats, so a matching {valued} row enters one group of the result up to {times} times." if proven else \
                f"{where} may repeat, and AIDA could not check whether a {valued} row enters one group of the result more than once."
            if total.counts:
                text += (f" The query counts {valued} columns over it without DISTINCT: if the question counts {valued} rows themselves, count them "
                         "before joining or with DISTINCT.")
            else:
                text += (f" The query sums or averages {valued} columns over it: reduce {total.by} to one row per "
                         f"{total.column or valued + ' row'} before joining (a subquery with DISTINCT or GROUP BY, or EXISTS for a condition), or total "
                         f"{valued} first.")
            code = "REPEATS_UNCHECKED" if not proven else "REPEATED_COUNT" if total.counts else "REPEATED_KEY_SUM"
            items.append(result_checks.item(code, text + (result_checks.REPEAT_QUOTE_REQUEST if code == "REPEATED_KEY_SUM" else ""), table=total.by,
                                            column=total.column, valued=" + ".join(total.valued), ask=None if code == "REPEATED_KEY_SUM" else True))
        return items

    def _one_row_per_key(self, table: str, column: str) -> bool | None:
        """``table.column``의 값마다 행이 하나뿐인지. 읽지 못하면 None."""
        counts = key_repeats(self.engine, self.sources, table, column, COVERAGE_TIMEOUT_SECONDS)
        return counts[0] == counts[1] if counts is not None else None

    def _repeated_key_check(self, source_id: str, column: str, other_table: str) -> Any:
        def check() -> dict[str, Any] | None:
            counts = key_repeats(self.engine, self.sources, self.tables[source_id], column, COVERAGE_TIMEOUT_SECONDS)
            if not counts or counts[0] <= counts[1]:
                return None
            table = self.tables[source_id]
            return result_checks.item("REPEATED_KEY", f"{table}.{column} repeats ({counts[0]} rows, {counts[1]} distinct keys), so each matching "
                                                      f"{other_table} row is counted once per copy in totals over the join.", table=table, column=column)
        return check

    def _unused_stated_conditions(self, statement: str) -> list[dict[str, Any]]:
        """요청이 컬럼 용어로 말한 조건과 식("laps > 50", "MAX(Birthday)") 중 질의가 그 컬럼을 전혀 쓰지
        않은 것. 고른 테이블의 컬럼인 이름만 세므로 평범한 문장을 조건으로 읽지 않고, 값의 의미를 설명하는
        문장("label = '+' means ...")도 조건이 아니다. 값은 비교하지 않는다: 말한 값은 오타이거나 여러 의미 중
        하나일 수 있고, 질의가 컬럼을 쓰는 방식(연산자, 값, MAX를 위한 ORDER BY)은 질의 자신의 것이다."""
        columns = {str(field.get("name", "")).lower() for table in self._chosen or () for field in table.get("fields", ())
                   if isinstance(field, Mapping)}
        if not columns:
            return []
        used_columns = _sql_column_names(statement, self.engine)
        found: list[dict[str, Any]] = []
        for column, stated in _stated_conditions(self._request_text):
            if column.lower() in columns and column.lower() not in used_columns and stated not in {entry["stated"] for entry in found}:
                found.append(result_checks.item("UNUSED_CONDITION", f"The request states {stated}, but the query does not use {column}.",
                                                column=column, stated=stated))
            if len(found) >= 3:
                break
        return found

    def _stored(self, source_id: str, field: str) -> set[str] | None:
        source = self._catalog_sources.get(source_id)
        # 데이터를 연결할 때 관찰한 값(질문 시점의 질의 없음).
        observed = (getattr(source, "observed_values", None) or {}).get(field)
        return {str(value) for value in observed} if observed else None

    def _field_name(self, source_id: str, field: str) -> str:
        """질의가 쓴 컬럼 이름의 카탈로그 표기(대소문자만 다른 이름). 카탈로그에 없으면 쓴 그대로."""
        source = self._catalog_sources.get(source_id)
        return next((item.name for item in (getattr(source, "fields", ()) or ()) if item.name.lower() == field.lower()), field)

    def _has_field(self, source_id: str, field: str) -> bool:
        """질의가 비교한 이름이 그 테이블의 실제 컬럼인지. 질의가 붙인 결과 이름(``CASE ... END AS era``를 ORDER BY에서 비교)은
        테이블의 컬럼이 아니므로 데이터에서 찾지 않는다. 카탈로그에 컬럼 목록이 없으면 판단하지 않는다(True)."""
        fields = getattr(self._catalog_sources.get(source_id), "fields", ()) or ()
        return not fields or any(item.name.lower() == field.lower() for item in fields)

    def _is_text(self, source_id: str, field: str) -> bool:
        source = self._catalog_sources.get(source_id)
        for item in (getattr(source, "fields", ()) or ()):
            if item.name == field:
                return any(word in (item.data_type or "").upper() for word in _TEXT_TYPES)
        return True

    # ---- 힌트 -----------------------------------------------------------------------------------

_SHIFT_UNITS = {"hour": 60, "hours": 60, "minute": 1, "minutes": 1}


def _timed_references(statement: str) -> list[bool]:
    """질의의 기간 참조마다(나오는 순서, 기간 기록과 같은 순서) 시각 단위인지. 참조를 나누는 방식은 sql_periods와 같다."""
    return [period_is_timed(match.group(1).strip().partition(":")[2]) for match in PERIOD_REFERENCE.finditer(statement)]


def _time_shift(node: Any) -> tuple[Any, int] | None:
    """``value + INTERVAL '9 hours'``, ``DATE_ADD(value, INTERVAL 9 HOUR)``, ``DATEADD(HOUR, 9, value)`` 같은
    시간 이동의 (옮긴 값, 분). 빼기는 음수다. 시·분 단위가 아니거나 읽을 수 없으면 None."""
    from sqlglot import exp

    if isinstance(node, (exp.Add, exp.Sub)):
        left, right = node.this, node.expression
        if isinstance(left, exp.Interval) and isinstance(node, exp.Add):
            left, right = right, left
        if not isinstance(right, exp.Interval):
            return None
        amount, unit = right.this, right.args.get("unit")
    elif isinstance(node, (exp.DateAdd, exp.DateSub)):
        left, amount, unit = node.this, node.expression, node.args.get("unit")
    else:
        return None
    if isinstance(amount, exp.Neg) and isinstance(amount.this, exp.Literal):
        text = "-" + amount.this.name
    else:
        text = amount.name if isinstance(amount, exp.Literal) else ""
    match = re.fullmatch(r"\s*([+-]?\d+)\s*([A-Za-z]*)\s*", text)
    if not match:
        return None
    unit_name = (unit.name if unit is not None else match.group(2)).lower()
    if unit_name not in _SHIFT_UNITS or (unit is not None and match.group(2)):
        return None
    minutes = int(match.group(1)) * _SHIFT_UNITS[unit_name]
    return left, -minutes if isinstance(node, (exp.Sub, exp.DateSub)) else minutes


def _wants_examples(item: Mapping[str, Any]) -> bool:
    """표본이 필요한 필드: 텍스트로 읽는 타입이고, 저장값 목록·값 의미·저장 형식이 이미 없다."""
    kind = str(item.get("type") or "").upper()
    text_like = not kind or any(word in kind for word in _TEXT_TYPES)
    return (text_like and not any(key in item for key in ("storedValues", "valueMeanings", "storedAs"))
            and bool(item.get("name")))


def _condition_text(condition: str, dialect: str) -> str:
    """확인된 소스 조건을 엔진 문법으로 쓴 것. 조건은 모든 엔진에서 같은 뜻인 문법만 쓴다(``note_definitions.portable_problem``,
    ``_source_conditions``가 걸러 낸다). 그 안에서 엔진마다 쓰는 법이 다른 것(참거짓 literal 등)만 sqlglot이 바꾼다."""
    import sqlglot

    from note_definitions import for_engine

    return for_engine(sqlglot.parse_one(condition), dialect).sql(dialect=dialect)


# 컬럼 용어로 말한 조건: 이름(선택적으로 테이블 한정)을 따옴표나 숫자 literal과 비교한 것,
# 또는 집계 함수 안의 컬럼. 고른 테이블의 컬럼과 맞아야 센다.
_STATED_CONDITION = re.compile(
    r"(?:[`\"]?\w+[`\"]?\.)?[`\"]?(?P<column>[A-Za-z_][\w]*)[`\"]?\s*(?P<operator>==|!=|<>|>=|<=|=|>|<|\bNOT\s+IN\b|\bIN\b|\bLIKE\b)\s*\(?\s*"
    r"(?P<value>'[^']*'|\"[^\"]*\"|-?\d+(?:\.\d+)?)", re.IGNORECASE)
_STATED_AGGREGATE = re.compile(r"\b(?P<function>MAX|MIN|SUM|AVG|COUNT)\s*\(\s*(?:DISTINCT\s+)?(?:[`\"]?\w+[`\"]?\.)?[`\"]?(?P<column>[A-Za-z_]\w*)[`\"]?\s*\)", re.IGNORECASE)
# 말한 값 바로 뒤에 와서 그것을 적용할 조건이 아니라 값의 설명으로 만드는 단어.
_EXPLAINS_VALUE = re.compile(r"\s*\)?\s*(?:means?|meaning|stands?\s+for|represents?|indicates?|denotes?|은|는|이란|란|의\s*뜻|뜻|의미)", re.IGNORECASE)


def _stated_conditions(text: str) -> list[tuple[str, str]]:
    """텍스트가 말한 순서대로 각 조건("laps > 50")과 집계 컬럼("MAX(Birthday)")의 ``(column, 말한 그대로)``.
    뒤에 의미가 따라오는 값은 설명이므로 뺀다."""
    found: list[tuple[str, str]] = []
    for match in _STATED_CONDITION.finditer(text):
        if _EXPLAINS_VALUE.match(text, match.end()):
            continue
        operator = " ".join(match.group("operator").upper().split())
        found.append((match.group("column"), f"{match.group('column')} {operator} {match.group('value')}"))
    for match in _STATED_AGGREGATE.finditer(text):
        found.append((match.group("column"), f"{match.group('function').upper()}({match.group('column')})"))
    unique: list[tuple[str, str]] = []
    for item in found:
        if item not in unique:
            unique.append(item)
    return unique


def _sql_column_names(statement: str, engine: str) -> set[str]:
    """질의가 언급하는 모든 컬럼 이름(소문자). 읽을 수 없으면 비어 있다."""
    import sqlglot
    from sqlglot import exp

    from sql_guard import _DIALECTS

    try:
        tree = sqlglot.parse_one(statement, read=_DIALECTS.get(engine, engine))
    except sqlglot.errors.ParseError:
        return set()
    return {column.name.lower() for column in tree.find_all(exp.Column)}


def _digest(document: Any) -> str:
    import hashlib

    return hashlib.sha256(json.dumps(document, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()[:16]


# 날짜 리터럴: 연-월-일로 시작하는 문자열(뒤에 시각이 올 수 있다). 연-월만인 텍스트 값은 날짜 필드의 경계가 아니다.
_DATE_LITERAL = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}(?::\d{2}){0,2}(?:\.\d+)?)?$")


def _bound_text(value: Any) -> str:
    """컬럼의 최솟값·최댓값을 모델과 화면에 보이는 글자로: 정수인 실수는 정수로, 날짜·시각은 ISO로."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, float):
        # 지수 표기(1e-05)를 쓰지 않는다: 소수 자리로 적고 끝의 0을 뗀다.
        return f"{value:.10f}".rstrip("0").rstrip(".") or "0"
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat(sep=" ", timespec="minutes") if isinstance(value, datetime.datetime) else value.isoformat()
    return str(value)[:40]


def _key(name: str) -> str:
    """query_facts가 보고하는 형태의 카탈로그 테이블 이름(``schema.table`` 소문자)."""
    from sql_guard import _join_key, table_key

    return _join_key(table_key(name))
