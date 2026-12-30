"""Python sidecar의 메타데이터 우선 Analysis Agent 오케스트레이션.

graph는 계획, 계획 검증, 결정적 실행을 조율한다.
계획 모델에는 런타임 경로, provider, credential, 소스 행을 일부러 주지 않는다.
계획은 연결된 모델의 planner(``sql_planning.SqlPlanningModel``)가 세운다.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Protocol, TypedDict

from analysis_contracts import AnalysisSourceMetadata, ColumnMetadata, ForeignKeyMetadata, SourceField
from analysis_engine import AnalysisEngine, AnalysisError, AnalysisPlan, AnalysisResult, AnalysisSource
from progress import report as report_progress

try:  # 패키징된 sidecar에는 LangGraph가 설치되며, fallback은 소스 테스트를 가볍게 유지한다.
    from langgraph.graph import END, StateGraph

    LANGGRAPH_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only before sidecar dependencies are installed.
    END = "__end__"
    StateGraph = None  # type: ignore[assignment,misc]
    LANGGRAPH_AVAILABLE = False


MAX_REQUEST_TEXT_LENGTH = 4_000


@dataclass(frozen=True)
class PlannerField:
    """planner에게 줘도 안전한 schema 필드와 승인된 의미 정보."""

    name: str
    data_type: str
    semantic_type: str | None
    description: str
    unit: str
    is_stale: bool
    # 사용자가 적은 저장 코드의 의미. 예: ("refunded", "반품").
    value_meanings: tuple[tuple[str, str], ...] = ()
    # 타입만으로 알 수 없을 때 값이 어떻게 적혀 있는지("YYYYMMDD"), 연결 시 관찰한 것.
    stored_as: str = ""
    # 사용자가 적은 이 컬럼의 집계 규칙.
    rule: str = ""
    # 누군가 알려 준 경우, 시간 컬럼의 저장 방식("UTC", "LOCAL", "+09:00").
    time_zone: str = ""


@dataclass(frozen=True)
class PlannerRelationship:
    columns: tuple[str, ...]
    referenced_table: str
    referenced_columns: tuple[str, ...]


@dataclass(frozen=True)
class PlannerSource:
    """planner에게 안전한 소스 카탈로그 항목: 위치, provider, 행이 없다."""

    source_id: str
    modality: str
    freshness: str
    capabilities: tuple[str, ...]
    fields: tuple[PlannerField, ...]
    table_name: str | None
    primary_key: tuple[str, ...]
    foreign_keys: tuple[PlannerRelationship, ...]
    relationships: tuple[Mapping[str, Any], ...] = ()
    # 로컬 파일 소스의 파일 이름. 테이블은 table_name으로 이름 붙인다.
    name: str | None = None
    # 데이터가 있는 곳과 파일 형식 또는 DBMS(경로, host, 계정 없음).
    source_kind: str = ""
    system: str = ""
    # 각 시간 필드의 가장 이른 값과 늦은 값: 연결·새로고침 때 관찰한 범위(metadata_draft).
    time_ranges: tuple[tuple[str, str, str], ...] = ()
    # 소스 메모와 AIDA가 그것에서 이해한 것(metrics, conditions, summary).
    note: str = ""
    definitions: Mapping[str, Any] | None = None
    # 연결 시 작성한 AI 개요. 메모가 있으면 메모가 대신한다.
    draft_overview: str = ""
    # 연결 시 관찰한, 값 종류가 적은 텍스트 필드의 저장값({field: (value, ...)}).
    observed_values: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # 이 소스가 작은 코드표일 때 가진 코드 대응: (from field, to field, ((code, value), ...)).
    code_maps: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = ()


@dataclass(frozen=True)
class PlannerCatalog:
    sources: tuple[PlannerSource, ...]


@dataclass(frozen=True)
class PlannerRequest:
    request_text: str
    catalog: PlannerCatalog


class PlanningModel(Protocol):
    """Provider 추상화. 구현은 닫힌 계획 어휘만 반환한다."""

    def create_plan(self, request: PlannerRequest) -> AnalysisPlan:
        ...


class AgentState(TypedDict, total=False):
    """LangGraph 노드 사이에 공유하는 typed state. 런타임 소스는 계획에서 빠진다."""

    request: PlannerRequest
    runtime_sources: Mapping[str, AnalysisSource]
    plan: AnalysisPlan
    result: AnalysisResult
    repaired: bool
    repair_note: str
    user_request: str
    route: str
    analysis_plan: AnalysisPlan
    analysis_result: AnalysisResult
    chart_spec: Any
    errors: tuple[str, ...]


class AnalysisAgent:
    """결정적 엔진을 둘러싼, LangGraph로 조율하는 계획 경계."""

    def __init__(self, planning_model: PlanningModel, engine: AnalysisEngine | None = None) -> None:
        # 계획은 연결된 모델만 세운다. 모델 없이 계산하는 대체 planner는 없다(연결이 없으면 sidecar 입구가 거절한다).
        self.planning_model = planning_model
        self.engine = engine or AnalysisEngine()
        self._graph = self._build_graph()

    def run(self, request_text: str, sources: Mapping[str, AnalysisSource], result_limit: int | None = None) -> AgentState:
        """요청 하나를 계획·검증·실행한다. ``result_limit``이 있으면 검증한 계획의 결과 한도를 그 값으로 맞춘 뒤 실행한다
        (데스크톱 경계가 요청하는 한도). 한도만 바뀌고 소스 쪽 필터 같은 계획의 나머지는 그대로다."""
        if not isinstance(request_text, str) or not request_text.strip():
            raise AnalysisError("Analysis requestText must be a non-empty string.")
        if len(request_text) > MAX_REQUEST_TEXT_LENGTH:
            raise AnalysisError(f"Analysis requestText must be at most {MAX_REQUEST_TEXT_LENGTH} characters.")
        report_progress("PLANNING")
        # 카탈로그는 저장된 메타데이터만 읽는다(질문마다 데이터를 probe하지 않는다).
        catalog = PlannerCatalog(tuple(planner_source_from_metadata(source.metadata) for source in sources.values()))
        state: AgentState = {
            "request": PlannerRequest(request_text=request_text.strip(), catalog=catalog),
            "runtime_sources": sources,
            "repaired": False,
            "user_request": request_text.strip(),
            "route": "analysis",
        }
        if self._graph is not None:
            completed_state: AgentState = self._graph.invoke(state)  # type: ignore[assignment]
        else:
            # requirements-sidecar-build.txt가 설치되기 전 개발 환경을 위한
            # 의존성 호환 fallback.
            state.update(self._plan_node(state))
            state.update(self._validate_plan_node(state))
            completed_state = state

        if result_limit is not None and completed_state["plan"].result_limit != result_limit:
            bounded = replace(completed_state["plan"], result_limit=result_limit)
            self.engine.guard.validate(bounded, sources, self.engine.capabilities)
            completed_state["plan"] = bounded

        # LangGraph는 의도적으로 오케스트레이션과 안전한 계획
        # 검증에만 쓴다. 결정적 소스 접근과 계산은 graph 밖,
        # sidecar 런타임 경계에 남는다.
        report_progress("AGGREGATING")
        completed_state["result"] = self._executed(completed_state, sources)
        completed_state["analysis_plan"] = completed_state["plan"]
        completed_state["analysis_result"] = completed_state["result"]
        return completed_state

    def _executed(self, state: AgentState, sources: Mapping[str, AnalysisSource]) -> AnalysisResult:
        """계획을 실행하고, 모델이 쓴 질의(sql_planning)는 실행할 때마다 결과를 검사한다.

        엔진이 질의를 거부하면 모델이 고치고(기술 수정, 다시 써서 풀릴 수 있는 오류만 — ``AnalysisError.correctable``: 시간 한도나
        끊긴 연결은 바로 끝낸다), 결과 검사가 다시 쓰기 지적을 내면 모델이 다시 쓴다.
        자동 수정은 계획 모델이 둘을 합쳐 센다(llm_planning.MAX_CORRECTIONS). 다시 쓴 질의도 실행 뒤 같은 검사를
        거친다. 다시 쓴 질의를 실행하지 못하고 고칠 수도 없으면 검사한 결과가 "수정 실패"로 남고, 검사한 결과가
        없는 실패(첫 질의)는 실행 실패다."""
        from llm_provider import LlmError

        plan = state["plan"]
        repair = getattr(self.planning_model, "repair_after_execution", None)
        review = getattr(self.planning_model, "review_result", None)
        # 다시 쓰기를 요청한 검사한 실행(계획, 결과). 다시 쓴 질의가 끝내 실행되지 않으면 이것을 보여 준다.
        checked: tuple[AnalysisPlan, AnalysisResult, str | None] | None = None
        validated = True
        # 계획 검증 단계가 남긴 수정 기록(데이터에 없는 필터 값). 처음 계획의 결과를 보여 주면 이것으로 돌아간다.
        before = (state.get("repaired", False), state.get("repair_note"))
        while True:
            try:
                if not validated:
                    self.engine.guard.validate(plan, sources, self.engine.capabilities)
                    validated = True
                result = self.engine.execute(plan, sources)
            except AnalysisError as error:
                repaired = None
                if error.correctable and callable(repair):
                    try:
                        # 모델은 질의를 고치도록 엔진의 원래 메시지를 받고, 그것이 실패하면 사용자는 문장으로 된 안내를 받는다.
                        repaired = repair(state["request"], plan, str(error))
                    except LlmError:
                        repaired = None
                    except AnalysisError:
                        # 수정 호출이 어떤 이유로든 계획을 내지 못했다. 계획이 아닌 답(데이터 없음, 되묻기, "왜?")은 보여 줄 결과가 없을 때만
                        # 이 질문의 답이고, 검사한 결과가 있으면 그것을 유지한다.
                        if checked is None:
                            raise
                if repaired is None:
                    if checked is None:
                        raise _for_user(error)
                    getattr(self.planning_model, "keep_checked_result")()
                    plan, result, note_text = checked
                    state["repair_note"] = note_text
                    break
                plan, validated = repaired, False
                state.update({"repaired": True, "repair_note": "The model's query failed on the data and the model corrected it."})
                continue
            revised = review(state["request"], plan, result) if callable(review) else None
            if revised is None:
                break
            checked, plan, validated = (plan, result, state.get("repair_note")), revised, False
            state.update({"repaired": True, "repair_note": "The model corrected its query after AIDA checked the result."})
        if plan is state["plan"]:
            # 고친 질의가 없거나 쓰지 못해 처음 계획의 결과를 보여 준다.
            state["repaired"] = before[0]
            if before[1]:
                state["repair_note"] = before[1]
            else:
                state.pop("repair_note", None)
        state["plan"] = plan
        note = getattr(self.planning_model, "note_result", None)
        if callable(note):
            note(state["plan"], result)
        return result

    def _build_graph(self) -> Any | None:
        if not LANGGRAPH_AVAILABLE:
            return None
        assert StateGraph is not None
        graph = StateGraph(AgentState)
        graph.add_node("plan", self._plan_node)
        graph.add_node("validate_plan", self._validate_plan_node)
        graph.set_entry_point("plan")
        graph.add_edge("plan", "validate_plan")
        graph.add_edge("validate_plan", END)
        return graph.compile()

    def _plan_node(self, state: AgentState) -> AgentState:
        return {"plan": self.planning_model.create_plan(state["request"])}

    def _validate_plan_node(self, state: AgentState) -> AgentState:
        return self._validated_plan(state)

    def _validated_plan(self, state: AgentState) -> AgentState:
        plan = state["plan"]
        runtime_sources = state["runtime_sources"]
        try:
            self.engine.guard.validate(plan, runtime_sources, self.engine.capabilities)
        except AnalysisError as initial_error:
            # 잘못된 계획 모델 출력만, 같은 안전한 카탈로그로 모델이 스스로 고친다.
            # 실행 실패는 재시도하거나 범위를 넓히지 않는다. 자체 복구 단계가 없는 모델의
            # 잘못된 계획은 다른 planner로 바꾸지 않고 거절한다.
            repair = getattr(self.planning_model, "repair_plan", None)
            if callable(repair):
                repaired_plan = repair(state["request"], plan, str(initial_error))
                try:
                    self.engine.guard.validate(repaired_plan, runtime_sources, self.engine.capabilities)
                except AnalysisError as repair_error:
                    rejected = getattr(self.planning_model, "rejected_plan_error", None)
                    raise (rejected(repair_error) if callable(rejected) else repair_error) from repair_error
                return {
                    "plan": repaired_plan,
                    "repaired": True,
                    "repair_note": "The model's first plan did not fit the project data and the model corrected it.",
                }
            raise initial_error
        return {"repaired": False}


def planner_source_from_metadata(metadata: AnalysisSourceMetadata) -> PlannerSource:
    """PlanningModel에 노출하는, 일부러 줄인 카탈로그를 만든다."""
    by_name = {item.field_name: item for item in metadata.column_metadata}
    relational = metadata.relational_metadata
    return PlannerSource(
        source_id=metadata.source_id,
        modality=metadata.modality,
        freshness=metadata.freshness,
        capabilities=metadata.capabilities,
        fields=tuple(_planner_field(field, by_name.get(field.name)) for field in metadata.fields),
        table_name=relational.table if relational else None,
        primary_key=relational.primary_key if relational else (),
        foreign_keys=tuple(_planner_relationship(item) for item in relational.foreign_keys) if relational else (),
        relationships=metadata.relationships,
        name=metadata.display_name,
        source_kind=metadata.source_kind,
        # 로컬 파일은 형식으로, 데이터베이스는 DBMS(provider)로 이름 붙인다.
        system=metadata.format if metadata.provider in {"", "LOCAL_FILESYSTEM"} else metadata.provider,
        time_ranges=metadata.observed_time_ranges,
        note=metadata.source_note,
        definitions=_current_definitions(metadata),
        draft_overview=metadata.draft_overview,
        observed_values=dict(metadata.observed_values),
        code_maps=tuple((item.from_field, item.to_field, item.values) for item in metadata.code_maps),
    )


def _current_definitions(metadata: AnalysisSourceMetadata) -> Mapping[str, Any] | None:
    from note_definitions import current_definitions

    return current_definitions(metadata)


def _planner_field(field: SourceField, semantic: ColumnMetadata | None) -> PlannerField:
    return PlannerField(
        name=field.name,
        data_type=field.data_type,
        semantic_type=semantic.semantic_type.value if semantic and semantic.semantic_type else None,
        description=semantic.description if semantic else "",
        unit=semantic.unit if semantic else "",
        is_stale=semantic.is_stale if semantic else False,
        value_meanings=tuple((item.value, item.meaning) for item in semantic.value_meanings) if semantic else (),
        rule=semantic.rule if semantic else "",
        stored_as=_stored_as(field, semantic),
        time_zone=semantic.time_zone if semantic else "",
    )


def _stored_as(field: SourceField, semantic: ColumnMetadata | None) -> str:
    """planner가 컬럼을 읽는 방식: 사용자 선택, 없으면 관찰값. "AS_IS"는 관찰을 지운다."""
    chosen = semantic.stored_as if semantic else ""
    if chosen == "AS_IS":
        return ""
    return chosen or field.stored_as


def _planner_relationship(relationship: ForeignKeyMetadata) -> PlannerRelationship:
    return PlannerRelationship(relationship.columns, relationship.referenced_table, relationship.referenced_columns)


def _for_user(error: AnalysisError) -> AnalysisError:
    """사용자에게 보이는 오류: 엔진 메시지(모델이 질의를 고칠 때 받은 것)는 문장으로 바꾸고,
    AIDA 자체 오류와 그 하위 클래스(계획 기록을 담음)는 그대로 둔다."""
    from sql_runner import user_query_error

    if type(error) is not AnalysisError:
        return error
    text = user_query_error(str(error))
    if text == str(error):
        return error
    replaced = AnalysisError(text)
    replaced.__cause__ = error
    return replaced

