"""MongoDB 컬렉션의 질문을 읽기 전용 집계(aggregation pipeline) 하나로 계획하는 GPT planner.

프로젝트의 소스가 모두 같은 MongoDB 연결의 컬렉션일 때 쓴다(``mongo_runner.connection_of``). 흐름은 SQL planner
(``sql_planning.SqlPlanningModel``)와 같다: 컬렉션 선택 호출(작은 프로젝트는 건너뛰고 모든 컬렉션을 보는 단일 호출) →
집계 호출 → 검사(``mongo_guard``) → 실행(``mongo_runner``) → 결과 검사(``mongo_result_checks``, 자동 수정 합계
최대 2회). 무엇이 어긋났는지는 검사가 정하고, 다시 쓸지와 답의 상태는 공통 부모가 정한다.
메모, routing, 답 힌트, 수정 상한, 사용량 기록은 ``llm_planning.LlmPlannerBase``에, 실행한 뒤의 검사·수정과 답에 딸린 상태는 두 질의 planner의
공통 부모 ``query_planner.QueryPlanner``에 있다.

모델은 MongoDB 자신의 집계 문법을 쓴다. 기간은 ``{"<path>": {"$aidaPeriod": "<기간>"}}`` 자리로 쓰고 AIDA가 사용자 현지 달력의
경계(UTC 시각)로 바꾼다(``mongo_periods``). 컬렉션마다 모델은 필드 목록과 함께 표본에서 읽은 구조(있는 비율, 배열과 그 안의
필드, 섞인 타입)를 받는다(``mongo_structure.planner_structure``): 행이 아니라 구조만 간다.

소스 메모의 정의는 SQL planner와 같은 규칙으로 적용한다(``mongo_definitions``):
확인된 조건은 AIDA가 그 컬렉션을 읽는 모든 자리에 넣고, 지표는 모델이 ``$group`` 출력에 ``{"$aidaMetric": "<이름>"}``으로 쓰면 AIDA가
그 구조의 식으로 바꾼다. 질문이 확인된 정의와 다른 기준을 말하면 이번 계산 변경(overrides, ``calculation_overrides``)으로 받는다.
검증된 예시(사용자가 저장했거나 결과 검사를 깨끗하게 통과한 이전 답의 질문과 집계, 데스크톱의 ``verifiedExamples``)는 SQL planner와 같은 규칙으로
요청과 비슷한 것만 고르고(``llm_planning.similar_examples``), 컬렉션 선택에는 그 집계가 읽은 컬렉션을, 집계 호출에는 집계를 보낸다. 깨끗하게 끝난
답은 결과의 ``planning.checkedClean``으로 알린다(``clean_answer``): 데스크톱이 그 답을 다음 질문의 예시로 쓴다.
SQL planner와 다른 점(v1 한계): 같은 질문의 이전 답을 다시 쓰지 않는다(plan_reuse).
"""

from __future__ import annotations

import datetime
import hashlib
import json
from typing import Any, Mapping, Sequence

from analysis_agent import PlannerRequest
from analysis_limits import DEFAULT_RESULT_ROWS, MAX_ANSWER_ROWS
from analysis_models import AnalysisError, AnalysisOperation, AnalysisOperationType, AnalysisPlan, AnalysisResult, AnalysisSource
from llm_planning import (
    MAX_NOTE_CHARACTERS, SHARED_ANSWER_PROPERTIES, NoMatchingDataError, _now_text, _source_document, checked_by, reason_for_user, route_from,
    similar_examples,
)
from llm_provider import JsonRequest, LlmError, LlmErrorKind, LlmProvider
from progress import report as report_progress
from prompt_files import load_prompt
import answer_preferences
import calculation_overrides
import period_coverage
from mongo_definitions import condition_paths, with_conditions, with_metrics
from mongo_expressions import within
from mongo_facts import PipelineFacts, pipeline_facts
from mongo_guard import check_pipeline, parse_pipeline
from mongo_periods import PLACEHOLDER, RECENT_DAYS, expand
from mongo_result_checks import NUMBER_TYPES, ResultChecks, data_range
from mongo_runner import collection_names, connection_of, pipeline_json, stored_pipeline
from mongo_connection import ENGINE
from mongo_structure import planner_structure
from planner_answers import (
    DECLARED_PROPERTIES, OVERRIDE_PROPERTIES, column_times, column_units, definitions_of, metric_record, status_of, without_none,
)
from query_planner import MAX_READING_CHARACTERS, QueryPlanner, single_call_limit
from sql_periods import previous_period
from sql_runner import SHAPE_OPERATIONS
from user_time import user_zone

# 지도에 보이는 개요 글자 수(SQL 지도와 같다).
MAX_MAP_OVERVIEW_CHARACTERS = 300
# 한 요청이 고를 수 있는 컬렉션 수.
MAX_CHOSEN_COLLECTIONS = 8
_INSTRUCTIONS = load_prompt("mongo_planner", max_result_rows=MAX_ANSWER_ROWS, context=load_prompt("mongo_context_chosen").rstrip())
_SINGLE_INSTRUCTIONS = load_prompt("mongo_planner", max_result_rows=MAX_ANSWER_ROWS, context=load_prompt("mongo_context_all").rstrip())
_CHOICE_INSTRUCTIONS = load_prompt("mongo_collection_choice")
_SHARED = SHARED_ANSWER_PROPERTIES
_CHOICE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "collections": {"type": "array", "items": {"type": "string"}},
        "reading": {"type": "string"},
        "whyQuestion": _SHARED["whyQuestion"],
        "compareSuggestions": _SHARED["compareSuggestions"],
        "wantsChart": {"type": "boolean"},
        "wantsDashboard": _SHARED["wantsDashboard"],
        "dashboardName": _SHARED["dashboardName"],
        "cannotAnswerReason": {"type": ["string", "null"]},
        "rule": {"type": ["string", "null"]},
    },
    "required": ["collections", "reading", "whyQuestion", "wantsChart"],
}
# 집계 호출의 답: SQL 답과 같은 선언(형태, 단위, 시간, 힌트, 차트, 이번 계산 변경)에 ``sql`` 대신 시작 컬렉션과 집계.
# 이번 계산 변경은 정의의 소스를 테이블 이름(sqlTable) 대신 컬렉션 이름(collection)으로 가리킨다.
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "collection": {"type": ["string", "null"]},
        "pipeline": {"type": ["array", "string", "null"], "items": {"type": "object"}},
        **DECLARED_PROPERTIES,
        "overrides": {"type": ["array", "null"], "items": {"type": "object", "properties": {"collection": {"type": "string"}, **OVERRIDE_PROPERTIES}}},
    },
    "required": ["collection", "pipeline", "shape", "assumptions", "unmatchedTerms"],
}
_SINGLE_SCHEMA: dict[str, Any] = {
    **_SCHEMA,
    "properties": {**_SCHEMA["properties"], **{key: _CHOICE_SCHEMA["properties"][key]
                                               for key in ("whyQuestion", "compareSuggestions", "wantsChart", "wantsDashboard", "dashboardName", "rule")}},
    "required": [*_SCHEMA["required"], "whyQuestion", "wantsChart"],
}


class MongoPlanningModel(QueryPlanner):
    """모델이 MongoDB 읽기 전용 집계 하나를 계획으로 쓴다."""

    OPERATION = AnalysisOperationType.PIPELINE
    QUERY_PARAMETERS = ("collection", "pipeline", "shape", "valueColumn")

    def __init__(self, provider: LlmProvider, sources: Mapping[str, AnalysisSource], clock: Any = None,
                 preferences: Sequence[answer_preferences.Preference] = (), examples: Sequence[Mapping[str, Any]] = ()) -> None:
        super().__init__(provider, clock=clock, preferences=preferences, examples=examples)
        self.sources = dict(sources)
        if connection_of(self.sources) is None:
            raise AnalysisError("These collections cannot be queried together.")
        self.collections = collection_names(self.sources)
        self._by_name = {name: source_id for source_id, name in self.collections.items()}
        # 실행할 집계(저장 모양 JSON) → 모델이 쓴 집계(기간 자리 그대로). 수정 호출에 모델 자신의 글로 돌려준다.
        self._written: dict[str, list[Any]] = {}

    # ---- 계획 ------------------------------------------------------------------------------

    def _plan(self, request: PlannerRequest, feedback: Mapping[str, Any] | None) -> AnalysisPlan:
        self._catalog_sources = {source.source_id: source for source in request.catalog.sources}
        self._request_text = request.request_text
        answer = self._fresh_answer(request, feedback)
        self._take_basis(answer)
        self._remember(answer.get("assumptions"), self.assumptions)
        self._remember(answer.get("unmatchedTerms"), self.unmatched_terms)
        self._take_requested_change(answer)
        if self._planning_rounds <= 1:
            self._take_hints(answer)
        if "pipeline" not in answer:
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason='The answer has no "pipeline" field; use "pipeline": null only when the collections cannot answer.')
        if answer["pipeline"] is None:
            self.no_matching_data = NoMatchingDataError(reason_for_user(answer.get("cannotAnswerReason"), self._request_text))
            raise self.no_matching_data
        plan, definitions = self._pipeline_plan(answer)
        self.check_record["definitions"] = definitions
        return plan

    def _fresh_answer(self, request: PlannerRequest, feedback: Mapping[str, Any] | None) -> Mapping[str, Any]:
        if self._chosen is None:
            everything = [self._described(source) for source in self._project_sources()]
            size = len(json.dumps(everything, ensure_ascii=False, separators=(",", ":"), default=str))
            if everything and size <= single_call_limit():
                self._chosen, self._single = everything, True
            else:
                self._choose(request, feedback)
                feedback = None
                report_progress("WRITING_QUERY")
        answer = self._query(request, None if self._single else self._reading, feedback,
                             "mongo_answer" if self._single else "mongo_pipeline")
        if self._single and self._planning_rounds <= 1:
            self._check_why(answer, request.request_text)
            self._routing = route_from(answer)
            self._take_rule(answer)
        return answer

    def _project_sources(self) -> list[Any]:
        """이 요청의 컬렉션 카탈로그 항목(데스크톱이 보낸 순서)."""
        return [source for source in self._catalog_sources.values() if source.source_id in self.collections]

    def _choose(self, request: PlannerRequest, feedback: Mapping[str, Any] | None) -> None:
        """컬렉션 선택: 지도와 질문을 넣고 컬렉션, 읽은 방식, route를 받는다."""
        document: dict[str, Any] = {"map": [self._map_entry(source) for source in self._project_sources()],
                                    "request": request.request_text, "now": _now_text(self._clock())}
        if self.clarification_answer is not None:
            document["userAnswer"] = dict(self.clarification_answer)
        if self._correcting is not None and self._correcting.get("collections"):
            document["correcting"] = {"question": self._correcting["question"], "collections": list(self._correcting["collections"])}
        # 비슷한 질문의 검증된 예시가 읽은 컬렉션(집계는 집계 호출에만 보낸다).
        examples = [{"question": item["question"], "collections": item["collections"], "checkedBy": item["checkedBy"]}
                    for item in self._examples(request.request_text)]
        if examples:
            document["verifiedExamples"] = examples
        preferences = self._user_preferences(request.request_text)
        if preferences:
            document["userPreferences"] = preferences
        if feedback is not None:
            document["previousAttempt"] = feedback
        answer = self.provider.complete_json(JsonRequest(
            name="mongo_collections", instructions=_CHOICE_INSTRUCTIONS,
            input_text=json.dumps(document, ensure_ascii=False, separators=(",", ":"), default=str),
            schema=_CHOICE_SCHEMA, cache_key=self._cache_key("collections"),
        ))
        self._check_why(answer, request.request_text)
        names = [name for name in (answer.get("collections") if isinstance(answer.get("collections"), list) else []) if isinstance(name, str)]
        reason = answer.get("cannotAnswerReason")
        if not names and isinstance(reason, str) and reason.strip():
            self.no_matching_data = NoMatchingDataError(reason_for_user(reason, request.request_text))
            raise self.no_matching_data
        chosen = [self._by_name[name] for name in dict.fromkeys(names) if name in self._by_name][:MAX_CHOSEN_COLLECTIONS]
        if not chosen:
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason="Choose collections by their names in the map.")
        self._chosen = [self._described(self._catalog_sources[source_id]) for source_id in chosen if source_id in self._catalog_sources]
        reading = answer.get("reading")
        self._reading = reading.strip()[:MAX_READING_CHARACTERS] if isinstance(reading, str) else ""
        self._routing = route_from(answer)
        self._take_rule(answer)
        self.check_record["reading"] = self._reading

    def _map_entry(self, source: Any) -> dict[str, Any]:
        """지도 한 줄: 컬렉션 이름, 개요, 정의, 모든 필드 경로, 배열 경로, 날짜 필드의 범위."""
        entry: dict[str, Any] = {"collection": self.collections[source.source_id]}
        if source.note:
            entry["overview"], entry["overviewBy"] = source.note[:MAX_MAP_OVERVIEW_CHARACTERS], "USER"
        elif source.draft_overview:
            entry["overview"], entry["overviewBy"] = source.draft_overview[:MAX_MAP_OVERVIEW_CHARACTERS], "AI_DRAFT"
        if source.definitions:
            from note_definitions import planner_definitions

            entry["definitions"] = self._array_conditions_left(source.source_id, planner_definitions(source.definitions))
        entry["fields"] = [item.name for item in source.fields]
        structure = self._structure(source.source_id)
        arrays = [item.path for item in structure.fields if item.array] if structure is not None else \
            [item.name for item in source.fields if (item.data_type or "").startswith("array")]
        if arrays:
            entry["arrays"] = arrays
        references = self._references(source.source_id)
        if references:
            entry["references"] = references
        if source.time_ranges:
            entry["timeRanges"] = {name: {"min": low, "max": high} for name, low, high in source.time_ranges}
        return entry

    def _described(self, source: Any) -> dict[str, Any]:
        """컬렉션 하나의 전체 planner 항목: 카탈로그 문서(경로·계정 없음)와 표본 구조."""
        document = dict(_source_document(source, list(self._catalog_sources.values())))
        document.pop("sourceId", None)
        document.pop("table", None)
        entry: dict[str, Any] = {"collection": self.collections[source.source_id], **document}
        if isinstance(entry.get("definitions"), Mapping):
            entry["definitions"] = self._array_conditions_left(source.source_id, entry["definitions"])
        structure = self._structure(source.source_id)
        if structure is not None:
            entry["structure"] = planner_structure(structure)
            entry["sampleSize"] = structure.sample_size
        references = self._references(source.source_id)
        if references:
            entry["references"] = references
        return entry

    def _references(self, source_id: str) -> list[dict[str, str]]:
        """사용자가 지정한 컬렉션 간 참조(메타데이터 창, ``ColumnMetadata.reference``): 이 컬렉션의 ``field`` 값이
        ``collection``의 ``toField`` 값을 가리킨다. 이 프로젝트에 없는 컬렉션을 가리키는 참조는 뺀다."""
        source = self.sources.get(source_id)
        found: list[dict[str, str]] = []
        for column in getattr(getattr(source, "metadata", None), "column_metadata", ()) or ():
            reference = column.reference
            if reference is not None and reference.source_id in self.collections:
                found.append({"field": column.field_name, "collection": self.collections[reference.source_id], "toField": reference.field})
        return found

    def _reference_pairs(self, collection: str, target: str) -> list[dict[str, str]]:
        """두 컬렉션 사이의 사용자 참조를 ``collection``에서 본 방향으로: (``field``: collection 쪽, ``toField``: target 쪽)."""
        pairs: list[dict[str, str]] = []
        for start, other, flipped in ((collection, target, False), (target, collection, True)):
            source_id = self._by_name.get(start)
            for reference in self._references(source_id) if source_id is not None else []:
                if reference["collection"] == other:
                    pairs.append({"collection": start, "field": reference["field"], "toCollection": other, "toField": reference["toField"],
                                  "local": reference["toField"] if flipped else reference["field"],
                                  "foreign": reference["field"] if flipped else reference["toField"]})
        return pairs

    def _used_references(self, facts: PipelineFacts) -> list[dict[str, str]]:
        """실행한 집계의 ``$lookup``(localField·foreignField)이 쓴 사용자 참조. 계산 근거에 남긴다."""
        used: list[dict[str, str]] = []
        for joined in facts.lookups:
            for pair in self._reference_pairs(joined.source, joined.target) if joined.source is not None else []:
                record = {key: pair[key] for key in ("collection", "field", "toCollection", "toField")}
                if (joined.field, joined.foreign) == (pair["local"], pair["foreign"]) and record not in used:
                    used.append(record)
        return used

    def _structure(self, source_id: str) -> Any:
        source = self.sources.get(source_id)
        return getattr(source.metadata, "document_structure", None) if source is not None else None

    def _array_conditions_left(self, source_id: str, definitions: Mapping[str, Any]) -> dict[str, Any]:
        """모델에게 보내는 정의에서 배열 안 필드의 확인 조건을 ``appliedByAida: false``로: AIDA가 넣지 않으므로(``_source_conditions``)
        모델이 펼친 뒤 원소 단위로 직접 쓴다(프롬프트의 기존 규칙)."""
        conditions = [{**item, "appliedByAida": False}
                      if isinstance(item, Mapping) and item.get("appliedByAida") and self._reads_array(source_id, str(item.get("condition") or ""))
                      else item for item in definitions.get("conditions") or []]
        return {**definitions, "conditions": conditions}

    def _reads_array(self, source_id: str, condition: str) -> bool:
        """조건이 배열이나 배열 원소의 필드를 읽는지(그 경로나 그 앞부분이 배열: 표본 구조, 없으면 필드 타입).
        그런 조건은 문서 단계에서 뜻이 정해지지 않는다("취소된 상품을 뺀다"는 원소 단위다).
        표본의 한 문서에서라도 배열이었던 경로를 배열로 본다. 대표 타입(``array``, 절반 이상)만 보면 null이 더 많은
        배열이 빠진다. 원소 안 경로는 ``within_array``가 그 배열을 가리킨다."""
        arrays = self._array_paths(source_id)
        return any(within(path, array) for path in condition_paths(condition) for array in arrays)

    def _array_paths(self, source_id: str | None) -> set[str]:
        """표본의 한 문서에서라도 배열이었던 경로들(``_reads_array``와 지표 적용이 같은 답을 쓴다)."""
        source = self.sources.get(source_id) if source_id is not None else None
        if source is None:
            return set()
        structure = self._structure(source_id)
        arrays: set[str] = set()
        for item in structure.fields if structure is not None else ():
            if item.array or any(name == "array" for name, _ in item.types):
                arrays.add(item.path)
            if item.within_array:
                arrays.add(item.within_array)
        return arrays | {item.name for item in source.metadata.fields if "array" in (item.data_type or "").lower()}

    def _query(self, request: PlannerRequest, reading: str | None, feedback: Mapping[str, Any] | None, name: str) -> Mapping[str, Any]:
        """집계 호출 하나. 읽은 방식이 없으면 단일 호출: 모든 컬렉션을 주고 모델이 route를 함께 돌려준다."""
        assert self._chosen is not None
        document: dict[str, Any] = {"collections": self._chosen, "request": request.request_text, "now": _now_text(self._clock())}
        if reading is None:
            instructions, schema, cache_key = _SINGLE_INSTRUCTIONS, _SINGLE_SCHEMA, self._cache_key("answer")
        else:
            document["reading"] = reading
            document["route"] = {"chart": self._routing["chart"]}
            instructions, schema, cache_key = _INSTRUCTIONS, _SCHEMA, self._cache_key()
        if self.clarification_answer is not None:
            document["userAnswer"] = dict(self.clarification_answer)
        if self._correcting is not None:
            document["correcting"] = {key: value for key, value in self._correcting.items() if key != "collections"}
        examples = [{"question": item["question"], "collection": item["collection"], "pipeline": item["pipeline"], "checkedBy": item["checkedBy"]}
                    for item in self._examples(request.request_text)]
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

    def _examples(self, request_text: str) -> list[dict[str, Any]]:
        """요청과 비슷한 검증된 예시(llm_planning.similar_examples)를 모델에게 보일 모양으로: 질문, 시작 컬렉션, 집계(쓴 순서 그대로의
        JSON), 그 집계가 읽는 이 프로젝트의 컬렉션, 확인한 쪽. 집계를 읽을 수 없거나 이 프로젝트에 없는 컬렉션에서 시작하는 예시는 뺀다."""
        shown: list[dict[str, Any]] = []
        for item in similar_examples(self.examples, request_text):
            collection, text = item.get("collection"), item.get("pipeline")
            if not isinstance(collection, str) or collection not in self._by_name or not isinstance(text, str):
                continue
            # 실행 경로와 같은 순서로 읽는다: 길이·JSON·배열(parse_pipeline), 단계 모양과 읽는 컬렉션(check_pipeline, 기간 자리 허용).
            # 저장 글자가 손상됐으면 그 예시만 뺀다(질문은 예시 없이 계속된다).
            try:
                parsed = parse_pipeline(text)
                check_pipeline(parsed, list(self.collections.values()), placeholders=True)
                reads = pipeline_facts(collection, parsed).collections
                pipeline = json.loads(text)
            except (AnalysisError, ValueError, RecursionError):
                continue
            shown.append({"question": str(item.get("question", ""))[:300], "collection": collection, "pipeline": pipeline,
                          "collections": [collection, *sorted(name for name in reads - {collection} if name in self._by_name)],
                          "checkedBy": checked_by(item)})
        return shown

    def _cache_key(self, call: str = "pipeline") -> str:
        return f"aida-mongo-{call}-" + hashlib.sha256("\n".join(sorted(self.collections.values())).encode("utf-8")).hexdigest()[:24]

    def plan_written_pipeline(self, catalog: Any, answer: Mapping[str, Any], compare_previous: bool = True) -> tuple[AnalysisPlan, Mapping[str, Any]]:
        """코드가 쓴 집계(대시보드 카드 편집기, mongo_card)를 모델 답과 같은 결정적 단계로 계획한다(모델 호출 없음).
        기간 계산과 읽기 전용 검사가 채팅 답과 같게 적용된다."""
        self._catalog_sources = {source.source_id: source for source in catalog.sources}
        self._chosen = [{"collection": name} for name in self.collections.values()]
        self._request_text = ""
        return self._pipeline_plan(answer, compare_previous)

    def _pipeline_plan(self, answer: Mapping[str, Any], compare_previous: bool = True) -> tuple[AnalysisPlan, dict[str, Any]]:
        """답의 집계를 검사하고 기간을 펼친 계획. 형식이 잘못됐거나 거부된 집계는 이유를 밝힌 LlmError다."""
        assert self._chosen is not None
        chosen = [str(entry.get("collection")) for entry in self._chosen]
        collection = answer.get("collection")
        if not isinstance(collection, str) or collection not in chosen:
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason=f"collection must be one of: {', '.join(chosen)}.")
        self._overrides = ()
        try:
            self._overrides = calculation_overrides.checked_overrides(
                self._override_entries(answer.get("overrides")), self._request_text,
                {source_id: definitions_of(source) for source_id, source in self.sources.items()},
                {source_id: [field.name for field in getattr(self._catalog_sources.get(source_id), "fields", ())] for source_id in self.sources},
                self.collections)
            written = parse_pipeline(answer.get("pipeline"))
            # 쓴 그대로의 모양 검사(자리는 그대로 두고): 빈 집계·빈 단계·null·키 여럿인 단계·잘못된 안쪽 단계를 정의를 넣기 전에 거른다.
            check_pipeline(written, chosen, placeholders=True)
            # 정의를 넣은 집계(기간 자리 그대로): 지표 자리를 식으로 바꾸고, 읽는 컬렉션마다 확인된 조건을 넣는다.
            defined, metrics = with_metrics(written, collection, self._metric, lambda name: self._array_paths(self._by_name.get(name)))
            reads = [self._by_name[name] for name in sorted(pipeline_facts(collection, defined).collections) if name in self._by_name]
            wanted, condition_records, unapplied = self._source_conditions(reads)
            defined = with_conditions(defined, collection, {self.collections[source_id]: items for source_id, items in wanted.items()})
            pipeline, periods, relative = self._with_periods(collection, defined)
            check_pipeline(pipeline, chosen)
            facts = pipeline_facts(collection, pipeline)
        except (AnalysisError, ValueError) as error:
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason=str(error)[:MAX_NOTE_CHARACTERS]) from error
        self._check_override_scope(reads, metrics)
        used = [self._by_name[collection], *(self._by_name[name] for name in sorted(facts.collections - {collection}) if name in self._by_name)]
        shape = answer.get("shape") if answer.get("shape") in SHAPE_OPERATIONS else "list"
        stored = stored_pipeline(pipeline)
        parameters: dict[str, Any] = {"engine": ENGINE, "collection": collection, "pipeline": stored, "shape": shape}
        if relative:
            # 대시보드 갱신이 상대 기간만 다시 계산하는 집계(기간 자리 그대로, 정의는 이미 들어 있다, refreshed_parameters).
            parameters["pipelineTemplate"] = stored_pipeline(defined)
        for key in ("valueColumn", "timeColumn"):
            if isinstance(answer.get(key), str) and answer[key].strip():
                parameters[key] = answer[key].strip()
        times = column_times(answer.get("columnTimes"))
        if times:
            parameters["columnTimes"] = times
        units = column_units(answer.get("columnUnits"))
        if units:
            parameters["columnUnits"] = units
        if compare_previous and shape == "value" and not relative:
            comparison = self._previous_period_pipeline(collection, defined, chosen, periods)
            if comparison is not None:
                parameters["comparison"] = comparison
        self._written[json.dumps(stored, sort_keys=True)] = pipeline_json(written)
        plan = AnalysisPlan(tuple(used), (AnalysisOperation(AnalysisOperationType.PIPELINE, parameters),), DEFAULT_RESULT_ROWS)
        # 계산 근거: 사용한 정의(SQL 경로와 같은 모양, 테이블 자리는 컬렉션 이름), 적용하지 않은 초안 조건, 이번 계산 변경.
        metric_records = {f"{owner}:{metric['name']}": metric_record(owner, metric) for owner, metric in metrics}
        definitions: dict[str, Any] = {"metrics": list(metric_records), "conditions": [text for items in wanted.values() for text in items]}
        if metric_records or condition_records:
            definitions["used"] = [*metric_records.values(), *condition_records]
        if unapplied:
            definitions["unappliedConditions"] = unapplied
        if self._overrides:
            definitions["overrides"] = [calculation_overrides.override_record(override, self.collections[override.source_id],
                                                                              definitions_of(self.sources[override.source_id]))
                                        for override in self._overrides]
        if periods:
            definitions["periods"] = periods
        if self._recent_periods:
            definitions["recentPeriods"] = list(self._recent_periods)
        references = self._used_references(facts)
        if references:
            definitions["references"] = references
        return plan, definitions

    # ---- 정의 ------------------------------------------------------------------------------

    def _override_entries(self, raw: Any) -> Any:
        """모델이 쓴 변경의 대상 컬렉션(``collection``)을 sourceId로 바꾼다. 없거나 모르는 이름은 추측하지 않고 거부한다."""
        if not isinstance(raw, list):
            return raw
        converted = []
        for entry in raw:
            if isinstance(entry, Mapping):
                name = entry.get("collection")
                if name not in self._by_name:
                    raise ValueError(f"Override collection {name!r} is not one collection of this request; give the definition's collection "
                                     f"by its name exactly ({', '.join(sorted(self._by_name))}).")
                entry = {**{key: value for key, value in entry.items() if key != "collection"}, "sourceId": self._by_name[name]}
            converted.append(entry)
        return converted

    def _metric(self, collection: str, name: str) -> Mapping[str, Any]:
        """``collection``의 문서를 읽는 자리에 쓴 지표 ``name``(이번 계산 변경을 반영한 것). 그 컬렉션이 정의한 것이어야 한다."""
        wanted = name.strip().lower()
        owners = {self.collections[source_id]: (source_id, metric) for source_id, source in self.sources.items()
                  for metric in ((definitions_of(source) or {}).get("metrics") or [])
                  if isinstance(metric, Mapping) and str(metric.get("name", "")).strip().lower() == wanted}
        if collection in owners:
            source_id, metric = owners[collection]
            mine = [override for override in self._overrides if override.source_id == source_id]
            known = {field.name.lower() for field in getattr(self._catalog_sources.get(source_id), "fields", ())}
            return calculation_overrides.overridden_metric(metric, mine, known) if mine else metric
        if owners:
            owner = sorted(owners)[0]
            raise ValueError(f"'{name}' is a metric of {owner}, but this $group reads {collection}: compute it in a pipeline over {owner} "
                             f'(the pipeline that starts from it, or the inner pipeline of {{"$unionWith": {{"coll": "{owner}", "pipeline": [...]}}}}).')
        raise ValueError(f"'{name}' is not a defined metric of {collection}; use a name from its definitions.metrics.")

    def _source_conditions(self, reads: Sequence[str]) -> tuple[dict[str, list[str]], list[dict[str, Any]], list[dict[str, Any]]]:
        """읽는 컬렉션마다 자동 적용할 조건(``sql_planning._source_conditions``와 같은 규칙): 확인된 조건에 이번 계산 변경을 반영한 것.
        초안 조건은 적용하지 않고 미적용으로 기록한다. 모든 엔진에서 같은 뜻으로 쓸 수 없는 예전 조건(NOT_PORTABLE)과 배열 안 필드의
        조건(ARRAY_FIELD, ``_reads_array``)은 모델이 쓴다."""
        from note_definitions import portable_problem

        wanted: dict[str, list[str]] = {}
        records: list[dict[str, Any]] = []
        unapplied: list[dict[str, Any]] = []
        for source_id in reads:
            collection = self.collections[source_id]
            items = [item for item in ((definitions_of(self.sources[source_id]) or {}).get("conditions") or [])
                     if isinstance(item, Mapping) and item.get("condition")]
            confirmed = [item for item in items if status_of(item) == "CONFIRMED"]
            overridden = calculation_overrides.overridden_conditions(confirmed, [item for item in self._overrides if item.source_id == source_id])
            portable = [item for item in overridden if portable_problem(str(item["condition"]), metric=False) is None]
            # 배열 안 필드의 조건은 문서 맨 앞에 넣으면 모든 문서가 빠진다(원소 단위의 뜻): 모델이 직접 쓴다(ARRAY_FIELD).
            applied = [item for item in portable if not self._reads_array(source_id, str(item["condition"]))]
            unapplied.extend(without_none({"table": collection, "condition": str(item["condition"]), "description": item.get("description") or None,
                                            "reason": "NOT_PORTABLE" if item not in portable else "ARRAY_FIELD"}) for item in overridden if item not in applied)
            if applied:
                wanted[source_id] = [str(item["condition"]) for item in applied]
            records.extend(without_none({"kind": "CONDITION", "table": collection, "condition": str(item["condition"]), "status": "CONFIRMED",
                                          "description": item.get("description") or None, "overridden": item.get("overridden")}) for item in applied)
            unapplied.extend(without_none({"table": collection, "condition": str(item["condition"]), "description": item.get("description") or None})
                             for item in items if status_of(item) != "CONFIRMED")
        return wanted, records, unapplied

    def _check_override_scope(self, reads: Sequence[str], metrics: Sequence[tuple[str, Mapping[str, Any]]]) -> None:
        """변경은 이번 집계가 읽는 컬렉션과 쓰는 지표에만 걸린다(SQL과 같다)."""
        written = {(owner, str(metric["name"]).lower()) for owner, metric in metrics}
        for override in self._overrides:
            target = self.collections[override.source_id]
            if override.source_id not in reads:
                problem = f"the pipeline does not read {target}"
            elif override.kind == "METRIC" and (target, override.target.lower()) not in written:
                problem = f'the pipeline does not use {{"$aidaMetric": "{override.target}"}}'
            else:
                continue
            raise LlmError(LlmErrorKind.INVALID_PLAN, reason=f"An override changes '{override.target}' of {target}, but {problem}.")

    # ---- 기간 ------------------------------------------------------------------------------

    def _with_periods(self, collection: str, written: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """``$aidaPeriod`` 자리를 이 요청의 기준 시각으로 펼친다. 길이 없는 "최근"은 최근 RECENT_DAYS일이며, 그 필드의 마지막
        값이 이 창보다 앞이면(데이터가 일찍 끝남) 마지막 값의 날까지 RECENT_DAYS일로 다시 쓰고 기록한다(SQL과 같은 규칙)."""
        now = self._clock()
        expansion = expand(written, collection, now, self._field_kind, lambda _path: user_zone())
        self._recent_periods = []
        spans = _spans(written)
        recent = [index for index, span in enumerate(spans) if isinstance(span, str) and span.strip() == "recent"]
        if recent and len(spans) == len(expansion.applied):
            replaced: dict[int, str] = {}
            for index in recent:
                period = expansion.applied[index]
                record: dict[str, Any] = {"field": period["field"], "days": RECENT_DAYS}
                latest = self._latest_day(period["field"])
                start = str(period.get("start") or "")[:10]
                if latest is not None and start and latest.isoformat() < start:
                    first = latest - datetime.timedelta(days=RECENT_DAYS - 1)
                    replaced[index] = f"{first.isoformat()}..{latest.isoformat()}"
                    record["latest"] = latest.isoformat()
                self._recent_periods.append(record)
            if replaced:
                anchored = _with_spans(written, replaced)
                expansion = expand(anchored, collection, now, self._field_kind, lambda _path: user_zone())
                for index in replaced:
                    expansion.applied[index]["relative"] = "recent"
        self._period_timed = list(expansion.timed)
        return expansion.pipeline, expansion.applied, expansion.relative

    def _field_kind(self, collection: str, path: str) -> str:
        """기간을 거는 경로의 저장 타입 종류(카탈로그 필드 타입). 카탈로그에 없는 경로(앞 단계가 만든 필드)는 unknown."""
        source = self._catalog_sources.get(self._by_name.get(collection, ""))
        data_type = next(((item.data_type or "").lower() for item in getattr(source, "fields", ()) or () if item.name == path), None)
        if data_type is None:
            return "unknown"
        if "date" in data_type:
            return "date"
        if data_type == "string":
            return "text"
        return "number" if data_type in NUMBER_TYPES else "other"

    def _latest_day(self, label: str) -> datetime.date | None:
        found = data_range(self.sources, self._by_name, label)
        return found.ends_at.date() if found is not None else None

    def _previous_period_pipeline(self, collection: str, written: list[dict[str, Any]], chosen: Sequence[str],
                                  current: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        """값 하나를 내는 집계가 고정 기간 하나로 계산했으면 그 기간만 바로 앞 같은 길이 기간으로 바꾼 집계(지표 카드의 이전 기간
        비교, SQL과 같은 규칙). 만들 수 없거나 데이터가 두 기간을 덮지 않으면 None."""
        spans = _spans(written)
        if len(spans) != 1 or len(current) != 1 or not isinstance(spans[0], str):
            return None
        previous = previous_period(spans[0].strip())
        if previous is None:
            return None
        kept = (list(self._recent_periods), list(self._period_timed))
        try:
            pipeline, periods, relative = self._with_periods(collection, _with_spans(written, {0: previous}))
            check_pipeline(pipeline, chosen)
        except AnalysisError:
            return None
        finally:
            self._recent_periods, self._period_timed = kept
        if relative or len(periods) != 1 or not period_coverage.comparable(
                current[0], periods[0], data_range(self.sources, self._by_name, str(current[0].get("field", ""))),
                self._clock().astimezone(user_zone()).replace(tzinfo=None)):
            return None
        return {"pipeline": stored_pipeline(pipeline), "periods": periods}

    # ---- 정정 --------------------------------------------------------------------------------

    def correct_from(self, question: str, query: str, change: str | None) -> None:
        """정정이 고치는 이전 답의 질문·집계·바꿀 점. ``query``는 데스크톱이 보낸 이전 계획의 집계 글(``{"collection", "pipeline"}``
        JSON)이다. 컬렉션 선택에는 그 집계가 읽은 컬렉션을, 집계 호출에는 집계를 보낸다."""
        text = query.strip()
        if not text:
            return
        self._correcting = {"question": question.strip()[:600], "query": text[:20000],
                            **({"change": change.strip()[:200]} if change and change.strip() else {})}
        try:
            document = json.loads(text)
            start = document.get("collection") if isinstance(document, Mapping) else None
            facts = pipeline_facts(str(start), parse_pipeline(document.get("pipeline"))) if isinstance(start, str) else None
        except (ValueError, AnalysisError, TypeError, AttributeError, StopIteration):
            facts = None
        if facts is not None:
            self._correcting["collections"] = [name for name in sorted(facts.collections) if name in self._by_name]

    # ---- 실행 뒤 ----------------------------------------------------------------------------

    def _written_of(self, plan: AnalysisPlan) -> list[Any]:
        parameters = plan.operations[0].parameters
        stored = parameters.get("pipeline")
        written = self._written.get(json.dumps(stored, sort_keys=True))
        if written is not None:
            return written
        # 모델이 쓴 원문을 모르는 계획: 저장된 집계(글자, 예전 저장본은 객체 배열)를 그대로 보인다.
        return json.loads(stored) if isinstance(stored, str) else list(stored or [])

    def _attempt_of(self, plan: AnalysisPlan) -> dict[str, Any]:
        return {"collection": plan.operations[0].parameters.get("collection"), "pipeline": self._written_of(plan)}

    def _examined(self, parameters: Mapping[str, Any], result: AnalysisResult) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        collection = str(parameters.get("collection", ""))
        try:
            facts = pipeline_facts(collection, parse_pipeline(parameters.get("pipeline")))
        except AnalysisError:
            facts = PipelineFacts(collections={collection})
        checks = self._result_checks()
        return checks.findings(parameters, result, facts), checks.basis(collection, facts)

    def _result_checks(self) -> ResultChecks:
        """이번 실행의 결과 검사. 검사에 필요한 것만 넘긴다: 검사는 planner의 상태를 바꾸지 않는다."""
        return ResultChecks(sources=self.sources, collections=self._by_name, catalog=self._catalog_sources, clock=self._clock,
                            request_text=self._request_text, statement=self._spec, definitions=self.check_record.get("definitions") or {},
                            period_timed=self._period_timed, chart_type=(self._chart_request or {}).get("type"),
                            reference_pairs=self._reference_pairs)

    def clean_answer(self, plan: AnalysisPlan) -> bool:
        """이 계획이 깨끗하게 끝난 답인지(SQL planner가 다시 쓸 기록을 남기는 조건과 같다, ``_finished_clean``): 이 planner가 계획한 집계 하나를
        실행한 답이어야 한다. 데스크톱이 검증된 예시로 쓴다."""
        return (len(plan.operations) == 1 and self._planned(plan) and self._shown is not None and self._finished_clean()
                and json.dumps(plan.operations[0].parameters.get("pipeline"), sort_keys=True) in self._written)

# ---- 저장된 계획의 기간 다시 계산 ------------------------------------------------------------------


def refreshed_parameters(parameters: Mapping[str, Any], now: datetime.datetime) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """상대 기간을 담은 저장 집계(``pipelineTemplate``)면 ``now``로 기간을 다시 펼친 parameters와 적용한 기간. 템플릿이 없으면 None.
    필드 종류는 저장할 때 이미 검사했으므로 다시 보지 않는다(기간 자리는 날짜 필드에만 있었다)."""
    template = parameters.get("pipelineTemplate")
    if template is None:
        return None
    collection = str(parameters.get("collection", ""))
    expansion = expand(parse_pipeline(template), collection, now, lambda _collection, _path: "unknown", lambda _path: user_zone())
    return {**parameters, "pipeline": stored_pipeline(expansion.pipeline)}, expansion.applied


# ---- 보조 함수 ------------------------------------------------------------------------------------


def _spans(value: Any) -> list[Any]:
    """집계 안의 ``$aidaPeriod`` 값들, 나온 순서(``mongo_periods.expand``가 기록하는 순서와 같다)."""
    found: list[Any] = []
    if isinstance(value, Mapping):
        for key, inner in value.items():
            if key == PLACEHOLDER:
                found.append(inner)
            else:
                found.extend(_spans(inner))
    elif isinstance(value, list):
        for inner in value:
            found.extend(_spans(inner))
    return found


def _with_spans(value: Any, replaced: Mapping[int, str]) -> Any:
    """``_spans`` 순서의 몇 번째 기간 자리를 다른 기간으로 바꾼 사본."""
    counter = [0]

    def walk(item: Any) -> Any:
        if isinstance(item, Mapping):
            copied: dict[str, Any] = {}
            for key, inner in item.items():
                if key == PLACEHOLDER:
                    index = counter[0]
                    counter[0] += 1
                    copied[key] = replaced.get(index, inner)
                else:
                    copied[key] = walk(inner)
            return copied
        if isinstance(item, list):
            return [walk(inner) for inner in item]
        return item
    return walk(value)


def is_document_project(sources: Mapping[str, AnalysisSource]) -> bool:
    """이 요청의 소스가 MongoDB 컬렉션인지(sidecar가 planner를 고른다)."""
    return bool(sources) and connection_of(sources) is not None
