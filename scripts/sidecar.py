"""AIDA 데스크톱 애플리케이션을 위한 최소 Python sidecar 계약."""

from __future__ import annotations

import argparse
import datetime
import os
import json
import sys
import threading
from typing import Any, Mapping, Sequence, TypedDict

# 분석 실행이 더해지기 전에도 패키징된 Python sidecar가 검증된 메타데이터 계약을
# 담도록 앞으로의 분석 경계를 import한다.
from analysis_agent import AnalysisAgent, PlanningModel
from answer_text import (answer_parts, column_display, column_labels, compose_answer, key_columns, fewer_rows_text, is_korean, requested_change_text,
                         result_warning_parts, same_as_previous_text, single_measure, unconfirmed_period)
from chart_builder import apply_style_layers, build_chart, with_close_value_labels
from column_reading import with_read_types
from progress import enable as enable_progress, report as report_progress, stage_seconds, start_timing, stop_timing
from analysis_contracts import AnalysisSourceMetadata
from analysis_limits import DEFAULT_RESULT_ROWS
from evidence_builder import ExecutedStep, build_evidence_bundle
from evidence_models import EvidenceBundle, EvidenceValidationError, evidence_bundle_from_payload
from visualization_agent import ChartSpec, VisualizationAgent
from query_criteria import query_criteria
from user_time import user_now
from analysis_engine import (
    AnalysisEngine,
    AnalysisCoverage,
    AnalysisError,
    AnalysisOperation,
    AnalysisOperationType,
    AnalysisPlan,
    AnalysisResult,
    AnalysisSource,
    CapabilityRegistry,
    DuckDbResourcePolicy,
    ExecutionGuard,
    ExecutionKind,
    ExecutorRegistry,
    SqliteResourcePolicy,
)
from sidecar_protocol import (
    analysis_plan_from_payload,
    analysis_sources_from_payload,
    chart_spec_payload,
    evidence_bundle_payload,
    plan_payload,
    required_mapping,
    required_string,
    requested_at_from_payload,
    result_payload,
)

__all__ = [
    "AnalysisEngine",
    "AnalysisCoverage",
    "AnalysisOperation",
    "AnalysisOperationType",
    "AnalysisPlan",
    "AnalysisResult",
    "AnalysisSource",
    "AnalysisSourceMetadata",
    "CapabilityRegistry",
    "DuckDbResourcePolicy",
    "ExecutionGuard",
    "ExecutionKind",
    "ExecutorRegistry",
    "SqliteResourcePolicy",
    "analysis_plan_from_payload",
    "analysis_sources_from_payload",
    "AnalysisAgent",
    "ChartSpec",
    "VisualizationAgent",
    "health_payload",
    "run_analysis_payload",
    "run_analysis_page_payload",
    "EvidenceBundle",
    "EvidenceValidationError",
    "evidence_bundle_from_payload",
]


class HealthPayload(TypedDict):
    status: str
    service: str
    version: str


class AnalysisRunPayload(TypedDict, total=False):
    """Tauri 경계가 쓰는 안정적인 camelCase 성공 payload."""

    selectedSourceIds: list[str]
    plan: Mapping[str, Any]
    result: Mapping[str, Any]
    repaired: bool
    repairNote: str


class AnalysisFailurePayload(TypedDict, total=False):
    error: Mapping[str, str]
    planning: Mapping[str, Any]


# 데스크톱에서 오는 요청 한 줄: 소스 메타데이터가 함께 실린다(107개 테이블에서 테이블당 약 4 KB로 측정).
# 그래서 MAX_REQUEST_SOURCES개 테이블에 맞춰 크기를 정하되 요청이 담을 수 있는 양은 여전히 제한한다.
MAX_IPC_REQUEST_BYTES = 8_000_000


def health_payload() -> HealthPayload:
    """민감한 설정 없이 안정적이고 제한된 상태 문서를 돌려준다."""
    return {
        "status": "ok",
        "service": "analysis-sidecar",
        "version": "0.1.0",
    }


def _with_planning(run: Any) -> Any:
    """분석 진입점 하나를 실행하고, 실패하면 GPT 사용량을 오류에 붙인다.

    ``main``이 그것을 오류 코드 옆에 두므로 데스크톱이 실패한 실행의 비용을 기록할 수 있다.
    아무것도 실행하지 않은 답("맞는 데이터 없음", 되묻기, "왜?" 안내)은 실패가 아니라 결과로 저장된다.
    """
    def wrapped(payload: Mapping[str, Any], *args: Any, planning_model: PlanningModel | None = None, **kwargs: Any) -> Any:
        if planning_model is None and isinstance(payload, Mapping):
            planning_model = _configured_planning_model(payload)
        _ACTIVE_PLANNING[0] = planning_model
        if isinstance(payload, Mapping) and hasattr(planning_model, "clarification_answer"):
            # 측정값에 대한 AIDA의 질문(NEEDS_CLARIFICATION)에 대한 사용자의 답. 요청과 함께 다시 보낸다.
            from llm_planning import clarification_answer_from_payload

            try:
                planning_model.clarification_answer = clarification_answer_from_payload(payload.get("clarification"))  # type: ignore[union-attr]
            except ValueError as error:
                raise AnalysisError(str(error)) from error
        try:
            return run(payload, *args, planning_model=planning_model, **kwargs)
        except AnalysisError as error:
            if any(getattr(planning_model, name, None) is not None for name in ("no_matching_data", "clarification_needed", "why_question")):
                return _with_request_group(payload, _no_matching_data_response(planning_model))
            summary = getattr(planning_model, "planning_summary", None)
            if callable(summary):
                error.planning = _with_timings(dict(summary()))  # type: ignore[attr-defined]
            raise

    wrapped.__name__ = run.__name__
    wrapped.__doc__ = run.__doc__
    return wrapped


def _with_request_group(payload: Any, response: AnalysisRunPayload) -> AnalysisRunPayload:
    """아무것도 계산하지 않은 답에도 묶음 정보(``planning.requestGroup``)를 남긴다: 화면이 그 답을 원래 메시지 아래 제자리에 둔다."""
    from request_group import request_group_from_payload

    try:
        group = request_group_from_payload(payload.get("requestGroup")) if isinstance(payload, Mapping) else None
    except ValueError:
        group = None
    planning = response["result"].get("planning")
    if group is not None and isinstance(planning, dict):
        planning["requestGroup"] = group.record()
    return response


def _no_matching_data_response(planning_model: Any) -> AnalysisRunPayload:
    """프로젝트 데이터가 요청에 답하지 못하는 이유를 ``planning``이 말하는(NO_MATCHING_DATA), 어느
    측정값인지 묻는(NEEDS_CLARIFICATION, ``planning.clarification`` 포함), 또는 원인 추정을 지원하지 않는다고
    안내하는(WHY_UNSUPPORTED, ``planning.whyGuide`` 포함) 빈 저장 결과. 아무것도 실행하지 않았다."""
    return {
        "selectedSourceIds": [],
        "plan": {"sourceIds": [], "operations": [], "resultLimit": 1},
        "result": {
            "sourceIds": [], "executor": "none", "columns": [], "rows": [], "rowLimit": 0, "rowCount": 0,
            "truncated": False, "scannedRows": 0, "scanLimited": False, "appliedOperations": [],
            "coverage": "NONE", "executionDetail": {}, "planning": dict(planning_model.planning_summary()),
        },
        "repaired": False,
    }


def _dashboard_request_response(planning_model: Any, follow: Any, asked: str) -> AnalysisRunPayload:
    """앞 답을 대시보드에 넣어 달라는 말의 빈 저장 결과(DASHBOARD_ADD): 아무것도 계산하지 않았고 ``planning.dashboardRequest``가
    넣을 답(``runId``, 앞 답이 없으면 없음)과 말한 대시보드 이름을 담는다. 이 말을 읽은 호출의 사용량은 기록에 남는다."""
    response = _no_matching_data_response(planning_model)
    planning = response["result"]["planning"]
    request: dict[str, Any] = {}
    if follow.dashboard_run_ids:
        # 저장한 답들: 데스크톱이 그 답들을 카드로 넣고, 새 대시보드면 배치한다.
        request["runIds"] = list(follow.dashboard_run_ids)
    elif follow.previous_run_id:
        request["runId"] = follow.previous_run_id
    if follow.dashboard_name:
        request["dashboardName"] = follow.dashboard_name
    planning.update({"outcome": "DASHBOARD_ADD", "dashboardRequest": request})
    record = follow.record(asked)
    if record:
        planning["followUp"] = dict(record)
    return response


def _request_split_response(planning_model: Any, follow: Any) -> dict[str, Any]:
    """따로 계산할 질문이 둘 이상인 메시지의 답(``requestSplit``): 아무것도 계산하지 않았다. 데스크톱이 질문마다 분석을 따로 실행하고
    ``planning``(이 메시지를 읽은 호출의 사용량)을 사용량 장부에 남긴다. 계약 fixture: ``analysis-request-group.json``의 ``split``."""
    summary = getattr(planning_model, "planning_summary", None)
    return {"requestSplit": follow.split_payload(), "planning": _with_timings(dict(summary()) if callable(summary) else {})}


def run_analysis_payload(payload: Mapping[str, Any], planning_model: PlanningModel) -> AnalysisRunPayload:
    """데스크톱 경계로 받은 제한된 분석 요청 하나를 실행한다.

    입력은 ``{requestText, sources:[{metadata, execution}]}``이다. planner는 메타데이터에서만 만든
    축소 카탈로그를 받는다. 실행 세부는 경계의 이쪽에 남고 AnalysisEngine에만 전달된다.
    """
    if not isinstance(payload, Mapping):
        raise AnalysisError("Analysis request must be an object.")
    asked = required_string(payload, "requestText")
    # 같은 채팅의 이전 질문으로 이번 말을 읽는다(follow_up): 고쳐 달라는 말이나 이전 질문에 기대는 말은 채팅 없이 계산할 수 있는
    # 한 문장 질문이 되고, 이후 계획·실행·검사는 그 질문으로 돈다. 이전 질문이 없으면 이번 말 그대로다.
    import follow_up
    from request_group import request_group_from_payload

    try:
        group = request_group_from_payload(payload.get("requestGroup"))
    except ValueError as error:
        raise AnalysisError(str(error)) from error
    provider, turns = getattr(planning_model, "provider", None), follow_up.previous_turns(payload.get("previousTurns"))
    saved = follow_up.saved_answers(payload.get("savedAnswers"))
    if group is None:
        # 메시지를 읽는다. 데스크톱이 질문 나누기를 켠 사용자 메시지(``splitQuestions``)면 채팅의 첫 메시지도 읽고, 따로 계산할 질문이
        # 둘 이상이면 계산하지 않고 질문 목록을 돌려준다(데스크톱이 질문마다 실행한다). 켜지 않은 요청은 나누지 않는다.
        correction_of = payload.get("correctionOf") if isinstance(payload.get("correctionOf"), str) else None
        follow = follow_up.resolve(provider, asked, turns, split=payload.get("splitQuestions") is True, saved=saved, correction_of=correction_of)
        if follow.questions:
            return _request_split_response(planning_model, follow)  # type: ignore[return-value]
    elif group.depends_on:
        # 이 메시지의 앞 질문 결과에 기대는 질문: 데스크톱이 그 답들을 이전 대화로 실었다. 다시 나누지 않는다.
        follow = follow_up.resolve(provider, asked, turns, split=False, saved=saved)
        if follow.kind == follow_up.DASHBOARD:
            follow = follow_up.FollowUp(question=asked)
    else:
        # 이미 혼자 계산할 수 있게 나눈 질문: 다시 읽지 않는다.
        follow = follow_up.FollowUp(question=asked)
    if follow.kind == follow_up.DASHBOARD:
        # 앞 답을 대시보드에 넣어 달라는 말뿐: 다시 계산하지 않는다. 데스크톱이 저장한 뒤 그 답을 카드로 추가한다.
        return _dashboard_request_response(planning_model, follow, asked)
    request_text = follow.question
    use_saved = getattr(planning_model, "use_saved", None)
    if follow.saved is not None and callable(use_saved):
        use_saved(follow.saved)
    # 정정은 고치는 답의 질의를 참고해 다시 계획한다: 사용자가 바꾸라고 하지 않은 표·정의·조건은 그대로 둔다.
    correct_from = getattr(planning_model, "correct_from", None)
    if follow.kind == follow_up.CORRECTION and follow.previous_query and callable(correct_from):
        correct_from(follow.previous_question or follow.question, follow.previous_query, follow.change)
    # 정정에서 배운 선호(answer_preferences): 새 선호가 같은 용어를 다루는 기존 선호를 대체한다. 저장은 데스크톱이 한다.
    from answer_preferences import preferences_from_payload, replaced_by

    if follow.preference:
        from dataclasses import replace as _replace_follow

        follow = _replace_follow(follow, replaces=tuple(replaced_by(preferences_from_payload(payload.get("answerPreferences")), follow.preference_terms)))
        drop = getattr(planning_model, "drop_preferences", None)
        if callable(drop) and follow.replaces:
            drop(follow.replaces)
        # 이번 말이 가르친 선호는 그 답에도 쓴다(저장은 답 뒤에 데스크톱이 한다).
        learn = getattr(planning_model, "learn_preference", None)
        if callable(learn):
            learn(follow.preference, follow.preference_terms)
    # 차트 모양 기본값(chart_styles): 이번 질문이 정하지 않은 표시 옵션에만 쓴다. 이번 정정이 가르친 모양은 그 답에도 쓰고,
    # 저장된 기본값보다 먼저 적용한다. 우선순위: 이번 요청 > 이번 정정 > 프로젝트(정정으로 배운 것, 종류별 > 전체)
    # > AIDA 전체 설정(차트 종류 팝업에서 저장한 것, ``systemChartDefaults``).
    from chart_styles import defaults_from_payload, learned_layer

    style_layers = (learned_layer(follow.chart_style), defaults_from_payload(payload.get("chartDefaults")),
                    defaults_from_payload(payload.get("systemChartDefaults")))
    # 관찰 전의 새 CSV처럼 타입이 비어 있는 로컬 파일 필드는 파일 reader의 타입으로 채워 계획한다(계획 W6).
    sources = {source_id: with_read_types(source) for source_id, source in analysis_sources_from_payload(payload).items()}

    analysis_agent = AnalysisAgent(planning_model=planning_model)
    try:
        # 데스크톱은 최대 DEFAULT_RESULT_ROWS행을 요청한다(모델이 더 작은 한도를 적어도 같은 한도로 실행한다).
        state = analysis_agent.run(request_text, sources, result_limit=DEFAULT_RESULT_ROWS)
    except AnalysisError:
        raise
    except ValueError as error:
        # 입력 검증 실패도 분석 거부로 보고한다. 그래야 실패한 실행의 계획 사용량이 오류와 함께 남는다(_with_planning).
        raise AnalysisError(str(error)) from error
    plan = state["plan"]
    result = state["result"]
    if request_routing(analysis_agent.planning_model)["chart"]:
        report_progress("CHARTING")
    # 답과 차트는 결과 전체(최대 MAX_ANSWER_ROWS)를 읽고, 저장 결과는 첫 페이지를 유지한다.
    chart_spec = _chart_for(plan, result.whole(), sources, analysis_agent.planning_model, request_text)
    chart_spec, style_applied = apply_style_layers(chart_spec, *style_layers)
    chart_spec = with_close_value_labels(chart_spec)
    result_document = result_payload(result)
    result_document["chartSpec"] = chart_spec_payload(chart_spec)
    response: AnalysisRunPayload = {
        "selectedSourceIds": list(plan.source_ids),
        "plan": plan_payload(plan),
        "result": result_document,
        "repaired": bool(state.get("repaired", False)),
    }
    repair_note = state.get("repair_note")
    if repair_note:
        response["repairNote"] = repair_note
    # 출처 기록: 채택한 실행(수정했다면 수정한 계획과 그 결과) 하나를 단계로 남긴다.
    result_document["provenance"] = evidence_bundle_payload(
        build_evidence_bundle((ExecutedStep("step-1", plan, result),), sources)
    )
    result_document["routing"] = dict(request_routing(analysis_agent.planning_model))
    if group is not None:
        # 묶음의 대시보드는 데스크톱이 모든 질문을 마친 뒤 질문 순서대로 넣는다: 질문 하나의 대시보드 판단은 쓰지 않는다.
        result_document["routing"].pop("dashboard", None)
        result_document["routing"].pop("dashboardName", None)
    # 직전 답에 기댄 말(정정, 이어지는 질문)이면 직전 답의 결과와 비교한다(같으면 그렇다고 말한다). 같은 말을 모델이 어느 쪽으로
    # 읽든("5곳 모두 알려줘") 다시 계산한 결과가 같다는 사실은 같다. 새 질문은 비교하지 않는다.
    previous_result = follow.previous_result if follow.kind in (follow_up.CORRECTION, follow_up.FOLLOW_UP) else None
    _attach_answer(result_document, plan, result.whole(), sources, analysis_agent.planning_model, request_text, previous_result)
    _attach_planning_summary(result_document, planning_model)
    _attach_criteria(result_document, plan)
    if style_applied and isinstance(result_document.get("planning"), dict):
        # 프로젝트 기본값으로 채운 차트 옵션(내부 기록, 화면에 보이지 않음).
        result_document["planning"]["chartStyleApplied"] = {"kind": chart_spec.kind, "options": dict(style_applied)}
    _attach_reuse(result_document, planning_model, plan)
    _attach_clean(result_document, planning_model, plan)
    # 계속 지킬 규칙: 이전 질문을 읽으며 찾은 것, 없으면 계획 모델이 첫 답에서 찾은 것(채팅의 첫 질문에도).
    planner_rule = getattr(analysis_agent.planning_model, "rule", None)
    if not follow.rule and isinstance(planner_rule, str) and planner_rule:
        from dataclasses import replace as _replace

        follow = _replace(follow, rule=planner_rule)
    followed = follow.record(asked)
    if followed is not None and isinstance(result_document.get("planning"), dict):
        result_document["planning"]["followUp"] = dict(followed)
    if group is not None:
        result_document.setdefault("planning", {})
        if isinstance(result_document["planning"], dict):
            result_document["planning"]["requestGroup"] = group.record()
    return response


def _attach_reuse(result_document: dict[str, Any], planning_model: PlanningModel | None, plan: Any) -> None:
    """``planning.reuse``(계획 W8): 계획 키, 다시 쓸 기록, 다시 쓴 이전 답. SQL planner만 남긴다."""
    reuse_of = getattr(planning_model, "reuse_summary", None)
    if callable(reuse_of) and isinstance(result_document.get("planning"), dict):
        result_document["planning"]["reuse"] = dict(reuse_of(plan))


def _attach_clean(result_document: dict[str, Any], planning_model: PlanningModel | None, plan: Any) -> None:
    """``planning.checkedClean``: 다시 쓸 기록(``planning.reuse.replay``)을 남기지 않는 planner(MongoDB)가 깨끗하게 끝난 답을 알린다.
    데스크톱이 이 답을 프로젝트의 검증된 예시로 쓴다(note_repository::verified_examples_for)."""
    clean_of = getattr(planning_model, "clean_answer", None)
    if callable(clean_of) and isinstance(result_document.get("planning"), dict) and clean_of(plan):
        result_document["planning"]["checkedClean"] = True


def _verified_examples(payload: Mapping[str, Any]) -> Sequence[Any]:
    """데스크톱이 보낸 프로젝트의 검증된 예시 후보(``verifiedExamples``). 목록이 아니면 없다."""
    examples = payload.get("verifiedExamples")
    return examples if isinstance(examples, list) else ()


def request_routing(planning_model: Any) -> Mapping[str, Any]:
    """계획 모델의 다음 단계 판단: 차트 요청과, 사용자가 말했을 때만 대시보드에 넣기(``dashboard``, 말한 이름 ``dashboardName``).
    판단이 없는 계획 모델은 요청하지 않는다. 대시보드에 넣는 일은 답을 저장한 뒤 데스크톱이 한다."""
    routing = getattr(planning_model, "routing", None)
    decided = routing() if callable(routing) else {}
    route: dict[str, Any] = {"chart": decided.get("chart") is True}
    if decided.get("dashboard") is True:
        route["dashboard"] = True
        if isinstance(decided.get("dashboardName"), str) and decided["dashboardName"].strip():
            route["dashboardName"] = decided["dashboardName"].strip()
    return route


# 모델 연결 없이 온 질문의 거절 사유. 데스크톱(Rust ``sidecar::NO_ANALYSIS_MODEL``)과 같은 문장이라 화면이 같은 안내로 바꾼다.
NO_ANALYSIS_MODEL = "The model connection is not configured. Connect a model in Settings before asking a question."


def _configured_planning_model(payload: Mapping[str, Any]) -> PlanningModel:
    """데스크톱이 보낸 ``llm`` 연결의 SQL planner. 연결이 없으면 계산하지 않고 거절한다(모델 없이 답하는 planner는 없다).

    모델은 프로젝트 소스가 함께 쓰는 엔진(``sql_runner.engine_for``)의 읽기 전용 질의 하나를 쓴다. 엔진이 하나로 정해지지
    않는 소스(DBMS를 모르는 ODBC, 엔진이 다른 소스를 섞은 예전 프로젝트)는 계산하지 않고 이유를 말한다. 데스크톱이 질문을
    만들 때 같은 경우를 먼저 막으므로, 이것은 경계의 마지막 확인이다."""
    from llm_provider import llm_provider_from_payload
    from sql_planning import SqlPlanningModel
    from sql_runner import engine_for

    llm = payload.get("llm")
    provider = llm_provider_from_payload(llm)
    if provider is None:
        raise AnalysisError(NO_ANALYSIS_MODEL)
    # 요청의 기준 시각: 요청이 주면 그것, 아니면 지금 한 번(모델이 고정한다).
    requested_at = requested_at_from_payload(payload)
    clock = (lambda: requested_at) if requested_at is not None else None
    sources = analysis_sources_from_payload(payload)
    from answer_preferences import preferences_from_payload
    from mongo_planning import MongoPlanningModel, is_document_project

    if is_document_project(sources):
        # MongoDB 컬렉션: 모델이 읽기 전용 집계 하나를 쓴다(mongo_planning). 검증된 예시는 SQL과 같이 받고, 같은 질문의 답 재사용은 아직 없다.
        return MongoPlanningModel(provider, sources, clock=clock, preferences=preferences_from_payload(payload.get("answerPreferences")),
                                  examples=_verified_examples(payload))
    if engine_for(sources) is None:
        raise AnalysisError(
            "This project's data sources do not share one query engine. A project analyzes one database, or local files only; "
            "reconnect an ODBC source after choosing its DBMS, or move the other data to a new project."
        )
    examples = _verified_examples(payload)
    # 이 질문의 저장한 답(계획 W8): 키가 같은 하나를 첫 계획으로 다시 쓴다(plan_reuse).
    reusable = payload.get("reusablePlans") if isinstance(payload.get("reusablePlans"), list) else ()
    # 정정에서 배운 프로젝트 선호(answer_preferences): 요청마다 관련 있는 것만 계획 지시에 넣는다.
    preferences = preferences_from_payload(payload.get("answerPreferences"))
    model = SqlPlanningModel(provider, sources, clock=clock, examples=examples, reusable_plans=reusable, preferences=preferences)
    note = _sqlserver_write_note(sources, payload.get("requestText"))
    if note:
        model.planner_notes.append(note)
    return model


def _sqlserver_write_note(sources: Mapping[str, AnalysisSource], request_text: Any) -> str | None:
    """SQL Server 계정이 데이터를 바꿀 수 있을 때 답에 남기는 안내(sql_runner.sqlserver_reads_only). SQL Server 세션은 읽기
    전용으로 만들 수 없어서 AIDA는 질의를 rollback되는 transaction 안에서만 돌린다. 그래도 읽기 전용 계정을 권한다."""
    from sql_runner import sqlserver_reads_only

    if not sources or any(source.execution_kind != ExecutionKind.DIRECT_DATABASE or str(source.dialect or "").upper() != "SQLSERVER"
                          for source in sources.values()):
        return None
    if sqlserver_reads_only(sources) is not False:
        return None
    if is_korean(str(request_text or "")):
        return ("연결한 SQL Server 계정에 데이터를 바꿀 수 있는 권한이 있습니다. AIDA는 질의를 되돌리는 트랜잭션 안에서 읽기만 실행하지만, "
                "읽기 전용 계정으로 연결하기를 권합니다.")
    return ("The connected SQL Server account can change data. AIDA runs each query inside a transaction it rolls back, "
            "but connecting with a read-only account is recommended.")


def _chart_for(
    plan: AnalysisPlan,
    result: AnalysisResult,
    sources: Mapping[str, AnalysisSource],
    planning_model: Any,
    request_text: str,
) -> ChartSpec:
    """결과의 ChartSpec: planner의 차트 요청(GPT) 또는 자동 선택, 라벨과 단위 포함."""
    hints_of = getattr(planning_model, "answer_hints", None)
    hints = hints_of() if callable(hints_of) else {}
    request_of = getattr(planning_model, "chart_request", None)
    chart_request = request_of() if callable(request_of) else None
    choice_of = getattr(planning_model, "chart_choice", None)
    chart_choice = choice_of() if callable(choice_of) else None
    labels = column_labels(plan, result, sources, hints.get("columnLabels"))
    meanings, units = column_display(plan, result, sources)
    spec = build_chart(result, plan, chart_request, labels, units, request_text, key_columns(plan, result, sources), choice=chart_choice, meanings=meanings)
    return _with_previous_value(spec, plan, sources)


def _with_previous_value(spec: ChartSpec, plan: AnalysisPlan, sources: Mapping[str, AnalysisSource]) -> ChartSpec:
    """지표 카드에 이전 기간 값을 붙인다: 계획이 함께 둔 이전 기간 질의(``comparison``, sql_planning)를 같은 읽기 전용 검사와
    실행 경로(``sql_runner.execute``)로 돌려 같은 측정값 컬럼의 값 하나를 읽는다. 비교는 보조 정보라 실행할 수 없거나 값이
    하나가 아니면 붙이지 않고 답은 그대로다."""
    from dataclasses import replace

    previous = previous_value(spec.y_fields[0] if spec.y_fields else None, plan, sources) if spec.kind == "metric" else None
    return replace(spec, comparison=previous) if previous is not None else spec


def previous_value(measure: str | None, plan: AnalysisPlan, sources: Mapping[str, AnalysisSource]) -> dict[str, Any] | None:
    """계획의 이전 기간 질의로 계산한 ``measure``의 값과 적용한 이전 기간(``{"value", "periods"}``). 없으면 None."""
    from dataclasses import replace

    from sql_runner import execute

    kind = plan.operations[0].operation if len(plan.operations) == 1 else None
    if measure is None or kind not in {AnalysisOperationType.SQL, AnalysisOperationType.PIPELINE}:
        return None
    parameters = plan.operations[0].parameters
    comparison = parameters.get("comparison")
    # SQL은 이전 기간 질의 ``statement``, MongoDB는 이전 기간 집계 ``pipeline``(같은 검사·실행 경로, mongo_runner).
    body = "statement" if kind == AnalysisOperationType.SQL else "pipeline"
    if not isinstance(comparison, Mapping) or comparison.get(body) is None or not isinstance(comparison.get("periods"), list):
        return None
    kept = {key: value for key, value in parameters.items() if key not in {"comparison", "statementTemplate", "relativePeriods", "fixedPeriods", "pipelineTemplate"}}
    shifted = replace(plan, operations=(AnalysisOperation(kind, {**kept, body: comparison[body]}),))
    if kind == AnalysisOperationType.PIPELINE:
        from mongo_runner import execute
    try:
        result = execute(shifted, sources, 0, False)
    except AnalysisError:
        return None
    rows = result.whole().rows
    value = rows[0].get(measure) if len(rows) == 1 else None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return {"value": value, "periods": [dict(item) for item in comparison["periods"] if isinstance(item, Mapping)]}


def _charted(result_document: Mapping[str, Any]) -> bool:
    """화면이 차트를 그리는 결과인지(frontend ``resultLayout``과 같은 기준): 차트를 요청했고 그릴 수 있었다."""
    spec, routing = result_document.get("chartSpec") or {}, result_document.get("routing") or {}
    return bool(routing.get("chart")) and spec.get("kind") not in (None, "table") and bool(spec.get("rows"))


def _attach_answer(
    result_document: dict[str, Any],
    plan: AnalysisPlan,
    result: AnalysisResult,
    sources: Mapping[str, AnalysisSource],
    planning_model: Any,
    request_text: str,
    previous_result: Mapping[str, Any] | None = None,
) -> None:
    """선택적 ``result.columnLabels``와 ``result.answer``({text, kind, approach?}). 숫자는 결과 행에서 온다.
    ``approach``는 답을 어떻게 계산했는지에 대한 planner의 짧은 설명이다(결과 앞에 보인다).
    ``previous_result``는 직전 답에 기댄 말일 때 그 답의 결과(저장 형식)다: 다시 계산한 결과가 같으면 그 사실을 답에 붙인다."""
    hints_of = getattr(planning_model, "answer_hints", None)
    hints = hints_of() if callable(hints_of) else {}
    labels = column_labels(plan, result, sources, hints.get("columnLabels"))
    result_document["columnLabels"] = labels
    # 수정 한 번 뒤에도 질의 자신의 선언과 여전히 어긋나는 것: 어떤 답이든 그 답과 함께 말하고, 숨기지 않는다.
    warnings = list(getattr(planning_model, "result_warnings", None) or [])
    # 요청 기간 전체가 연결된 데이터 밖이고 값이 없으면 "0건" 대신 확인할 수 없다고 답한다(결과는 그대로).
    unconfirmed = unconfirmed_period(warnings, request_text, single_measure(result))
    if unconfirmed is not None:
        sentence, warnings = unconfirmed
        answer = {"text": sentence, "kind": "SUMMARY"}
    else:
        answer = dict(compose_answer(hints.get("template"), plan, _answer_rows(result), sources, labels, request_text))
    notes = list(result_warning_parts(warnings, labels, request_text))
    if unconfirmed is None:
        # 직전 답에 기댄 결과가 직전과 같음, 결과가 질의가 정한 개수보다 적음(조건에 맞는 항목이 그만큼뿐): 둘 다 결과에서 코드가 확인한 사실이다.
        notes.append(same_as_previous_text(previous_result, result_document, request_text))
        notes.append(fewer_rows_text(plan, result, request_text))
    notes = [note for note in notes if note]
    # 계획이 변경 요청을 조회로 바꿨으면 그 사실을 답 첫머리에 둔다(요청한 작업과 한 작업이 다르다).
    changed = requested_change_text(hints.get("requestedChange"), request_text)
    # 화면이 문장·목록·안내로 나눠 그릴 조각(answerParts). 아래 한 문단 답(answer.text)과 같은 내용이다.
    # 답 문장과 같이 긴 텍스트 셀을 자른 결과로 만든다(목록 항목 이름이 로그 전체를 담지 않게).
    result_document["answerParts"] = answer_parts(answer, plan, _answer_rows(result), sources, labels, request_text, notes, changed,
                                                  listable=unconfirmed is None, template=hints.get("template"), charted=_charted(result_document))
    if notes:
        answer["text"] = f"{answer['text']} {' '.join(notes)}".strip()
    if changed:
        answer["text"] = f"{changed} {answer['text']}".strip()
    if isinstance(hints.get("approach"), str) and hints["approach"].strip():
        answer["approach"] = hints["approach"].strip()
    result_document["answer"] = answer


def _answer_rows(result: AnalysisResult) -> AnalysisResult:
    """답 문장이 읽는 결과: 긴 텍스트 셀은 저장 결과처럼 자른다(sidecar_protocol). 그래서
    문장이 합쳐진 로그 전체를 담지 않는다. 숫자와 분석 자체는 그대로다."""
    from dataclasses import replace

    from analysis_engine import bounded_text
    from analysis_limits import MAX_RESULT_CELL_CHARACTERS

    def cut(rows):
        return None if rows is None else tuple({key: bounded_text(value, MAX_RESULT_CELL_CHARACTERS) for key, value in row.items()} for row in rows)

    return replace(result, rows=cut(result.rows), complete_rows=cut(result.complete_rows))


def _attach_planning_summary(result_document: dict[str, Any], planning_model: PlanningModel | None) -> None:
    """선택적 ``result.planning``: 어느 모델이 계획했는지, 그 메모와 사용량(credential 없음)."""
    summary = getattr(planning_model, "planning_summary", None)
    if callable(summary):
        planning = _with_timings(dict(summary()))
        # 모델이 요청한 차트, 요청한 그대로(내부용, 표시하지 않음): 표로 대체된 차트를
        # 그 요청까지 추적할 수 있다.
        request_of = getattr(planning_model, "chart_request", None)
        chart_request = request_of() if callable(request_of) else None
        if chart_request:
            planning["chartRequest"] = dict(chart_request)
        # 사용자가 종류를 말하지 않았을 때 모델이 고른 차트(내부용): 그려진 차트가 그 선택인지 규칙인지 추적할 수 있다.
        choice_of = getattr(planning_model, "chart_choice", None)
        chart_choice = choice_of() if callable(choice_of) else None
        if chart_choice:
            planning["chartChoice"] = dict(chart_choice)
        result_document["planning"] = planning


def _attach_criteria(result_document: dict[str, Any], plan: AnalysisPlan) -> None:
    """채택한 질의에서 읽은 계산 기준(``planning.criteria``): 화면이 조건·집계·묶음·정렬을 보이는 근거(query_criteria.py)."""
    planning = result_document.get("planning")
    operation = plan.operations[0] if plan.operations else None
    if not isinstance(planning, dict) or operation is None:
        return
    if operation.operation == AnalysisOperationType.PIPELINE:
        from mongo_criteria import pipeline_criteria
        from mongo_outputs import query_pipeline

        pipeline = query_pipeline(operation.parameters)
        found = pipeline_criteria(str(operation.parameters.get("collection", "")), pipeline) if pipeline is not None else None
        if found is not None:
            planning["criteria"] = found
        return
    if operation.operation != AnalysisOperationType.SQL:
        return
    criteria = query_criteria(str(operation.parameters.get("statement", "")), str(operation.parameters.get("engine", "")))
    if criteria is not None:
        planning["criteria"] = criteria


def _with_timings(planning: dict[str, Any]) -> dict[str, Any]:
    """실행을 쟀다면 단계별 실행 초를 붙인 계획 기록(내부용, 표시하지 않음)."""
    seconds = stage_seconds()
    if seconds:
        planning["stageSeconds"] = seconds
    return planning


# ---- 프로세스당 답 하나, 그리고 실행 전체의 마감 ---------------------------------

# 분석이나 조사가 요청부터 답까지 돌 수 있는 최대 시간. 각 모델 호출과 질의는 자기 한도가
# 있지만 재시도와 검사가 쌓일 수 있다. 이를 넘으면 실행은 답 없이 계속 돌지 않고, 계획 기록(사용량)을
# 담은 실패로 끝난다.
MAX_RUN_SECONDS = 300.0
# 시간 한도를 넘겨 멈춘 실행의 문장(Rust의 backstop도 같은 문장을 쓴다).
OVERRUN_MESSAGE = "The analysis ran past its time limit and was stopped."


def _run_seconds() -> float:
    """MAX_RUN_SECONDS. 격리 점검에서만 줄인다(``AIDA_MAX_RUN_SECONDS``, 더 길게는 안 됨)."""
    try:
        seconds = float(os.environ.get("AIDA_MAX_RUN_SECONDS", ""))
    except ValueError:
        return MAX_RUN_SECONDS
    return min(seconds, MAX_RUN_SECONDS) if seconds > 0 else MAX_RUN_SECONDS
_ACTIVE_PLANNING: list[Any] = [None]
_OUTPUT_LOCK = threading.Lock()
_ANSWERED = [False]


def _emit(document: Mapping[str, Any]) -> bool:
    """프로세스의 유일한 답 줄을 쓴다. 이미 쓰였으면 False(마감이나 실행이 썼다)."""
    with _OUTPUT_LOCK:
        if _ANSWERED[0]:
            return False
        print(json.dumps(document, separators=(",", ":"), ensure_ascii=False), flush=True)
        _ANSWERED[0] = True
        return True


def _start_run_deadline(seconds: float | None = None) -> threading.Timer:
    timer = threading.Timer(_run_seconds() if seconds is None else seconds, _stop_overrun)
    timer.daemon = True
    timer.start()
    return timer


def _overrun_failure() -> dict[str, Any]:
    failure: dict[str, Any] = {"error": {"code": "ANALYSIS_REJECTED", "message": OVERRUN_MESSAGE}}
    summary = getattr(_ACTIVE_PLANNING[0], "planning_summary", None)
    try:
        planning = dict(summary()) if callable(summary) else {}
    except Exception:  # noqa: BLE001 - the run is being stopped; its record is best effort
        planning = {}
    # 항상 계획 기록을 둔다: GPT 없는 실행은 사용량이 없지만 데스크톱은 여전히 실패와 시간을 기록한다.
    failure["planning"] = _with_timings(planning)
    return failure


def _stop_overrun() -> None:
    """시간 초과 실패로 답하고, 데이터베이스에 실행 중인 문장을 멈추라고 요청한 뒤 프로세스를 끝낸다
    (연결도 함께 닫힌다)."""
    if _emit(_overrun_failure()):
        try:
            from direct_database import cancel_open_queries

            cancel_open_queries()
        except Exception:  # noqa: BLE001 - the process ends either way
            pass
        os._exit(0)


run_analysis_payload = _with_planning(run_analysis_payload)


def run_analysis_page_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """저장된 결정적 계획 하나를 다시 실행해 제한된 결과 페이지를 얻는다."""
    if not isinstance(payload, Mapping):
        raise AnalysisError("Analysis result-page request must be an object.")
    page = payload.get("page")
    if not isinstance(page, int) or isinstance(page, bool) or not 0 <= page <= 1_000_000:
        raise AnalysisError("Analysis result page must be between 0 and 1000000.")
    include_row_count = payload.get("includeRowCount", True)
    if not isinstance(include_row_count, bool):
        raise AnalysisError("Analysis result-page includeRowCount must be a boolean.")
    plan = analysis_plan_from_payload(required_mapping(payload, "plan"))
    refresh = payload.get("refreshRelativePeriods", False)
    if not isinstance(refresh, bool):
        raise AnalysisError("Analysis result-page refreshRelativePeriods must be a boolean.")
    applied: list[dict[str, str]] | None = None
    requested_at = None
    if refresh:
        # 대시보드 새로고침: 저장된 계산식·조건은 그대로 두고 상대 기간만 새로고침 시각으로 다시 계산한다.
        # 결과 페이지 넘기기(refresh 없음)는 저장된 질의를 그대로 실행해 저장한 결과와 같은 행을 보여 준다.
        requested_at = requested_at_from_payload(payload) or user_now()
        plan, applied = _with_refreshed_periods(plan, requested_at)
    sources = analysis_sources_from_payload(payload)
    result = AnalysisEngine().execute_page(
        plan,
        sources,
        page,
        include_row_count=include_row_count,
    )
    response: dict[str, Any] = {"result": result_payload(result)}
    if applied is not None:
        response["appliedPeriods"] = applied
        response["requestedAt"] = requested_at.isoformat(timespec="seconds")
    chart = payload.get("chart")
    if chart is not None:
        response.update(_card_chart_rows(plan, result, chart, sources))
    return response


def _card_chart_rows(plan: AnalysisPlan, result: Any, chart: Any, sources: Mapping[str, Any]) -> dict[str, Any]:
    """대시보드 카드를 다시 그릴 행: 표 한 페이지가 아니라 첫 페이지 실행이 읽은 전체 결과(``whole()``)의 모든 행을,
    답의 차트와 같은 순서(``chart_builder.chart_rows``)와 같은 상한(``MAX_CHART_ROWS``)으로(표 카드는 화면이 페이지로 나눈다). ``chart``는 저장된 카드의 차트 역할이다.
    새 결과의 컬럼 의미(``fieldMeanings``, result_meanings)와 단위(``units``, 답의 차트와 같은 ``column_display``)도
    돌려준다. 의미는 없어도 빈 목록이다. 그래서 의미를 기록하기 전에 만든 카드도 다시 만들면 답과 같은 규칙으로 보인다
    (0~1 비율에 의미가 생기면 % 단위도 같이 생긴다)."""
    from dataclasses import replace

    from chart_builder import chart_rows
    from sidecar_protocol import result_payload as payload_of
    from visualization_agent import MAX_CHART_ROWS

    if not isinstance(chart, Mapping) or not isinstance(chart.get("kind"), str):
        raise AnalysisError("Analysis result-page chart must give the card's chart kind.")
    y_fields = chart.get("yFields") or []
    encoding = chart.get("encoding") if isinstance(chart.get("encoding"), Mapping) else {}
    options = chart.get("options") if isinstance(chart.get("options"), Mapping) else {}
    if not isinstance(y_fields, list) or not all(isinstance(field, str) for field in y_fields):
        raise AnalysisError("Analysis result-page chart yFields must be a list of column names.")
    x_field = chart.get("xField") if isinstance(chart.get("xField"), str) else None
    series = encoding.get("series") if isinstance(encoding.get("series"), str) else None
    whole = result.whole()
    meanings, units = column_display(plan, whole, sources)
    # 카드 행은 답 차트와 같은 상한(MAX_CHART_ROWS)까지만 간다: 만들 때와 갱신 뒤의 범위가 같고, 카드·기록이 전체 결과로 커지지 않는다.
    ordered = chart_rows(whole.rows[:MAX_CHART_ROWS], chart["kind"], x_field, y_fields, series, options, meanings)
    rows = payload_of(replace(whole, rows=ordered, row_limit=max(1, len(ordered))))["rows"]
    shown: dict[str, Any] = {
        "chartRows": rows,
        "chartRowsTruncated": bool(whole.truncated) or len(whole.rows) > MAX_CHART_ROWS,
        "fieldMeanings": meanings,
        "units": units,
    }
    # 지표 카드의 이전 기간 값도 같은 저장 계획으로 다시 계산한다(답과 같은 규칙, 없으면 카드의 옛 비교를 지운다).
    previous = previous_value(y_fields[0] if y_fields else None, plan, sources) if chart["kind"] == "metric" else None
    if previous is not None:
        shown["comparison"] = previous
    return shown


def _with_refreshed_periods(plan: AnalysisPlan, now: datetime.datetime) -> tuple[AnalysisPlan, list[dict[str, str]] | None]:
    """상대 기간을 담은 저장 질의(``statementTemplate``)면 ``now``로 기간을 다시 계산한 계획과 적용한 기간을 돌려준다.
    템플릿이 없는 질의(예전 카드, 상대 기간이 없는 질의)는 저장된 질의 그대로이며 기간 기록이 없다(None)."""
    from dataclasses import replace

    from sql_guard import _DIALECTS
    from sql_periods import resolve_relative_periods

    if len(plan.operations) == 1 and plan.operations[0].operation == AnalysisOperationType.PIPELINE:
        from mongo_planning import refreshed_parameters

        refreshed = refreshed_parameters(plan.operations[0].parameters, now)
        if refreshed is None:
            return plan, None
        return replace(plan, operations=(AnalysisOperation(AnalysisOperationType.PIPELINE, refreshed[0]),)), refreshed[1]
    if len(plan.operations) != 1 or plan.operations[0].operation != AnalysisOperationType.SQL:
        return plan, None
    parameters = dict(plan.operations[0].parameters)
    template = parameters.get("statementTemplate")
    if template is None:
        return plan, None
    engine = str(parameters.get("engine", ""))
    statement, applied = resolve_relative_periods(template, parameters.get("relativePeriods"), _DIALECTS.get(engine, engine), now,
                                                  parameters.get("fixedPeriods"))
    parameters["statement"] = statement
    operation = AnalysisOperation(AnalysisOperationType.SQL, parameters)
    return replace(plan, operations=(operation,)), applied


def _configure_ipc_streams() -> None:
    """모든 Windows locale에서 JSON 줄 데스크톱 protocol에 UTF-8을 쓴다."""
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="strict")


class _NoRequestLine(AnalysisError):
    """데스크톱이 줄 없이 입력을 닫았다(EOF)."""


def _read_request_line() -> str:
    """데스크톱의 JSON 요청 한 줄. MAX_IPC_REQUEST_BYTES의 UTF-8 바이트로 제한한다(글자 수로
    센 한도는 세 배 큰 한국어 요청을 통과시켰다)."""
    stream = getattr(sys.stdin, "buffer", None)
    if stream is not None:
        line = stream.readline(MAX_IPC_REQUEST_BYTES + 1)
    else:  # 텍스트 전용 stdin: 중요한 것은 UTF-8 길이다
        line = sys.stdin.readline(MAX_IPC_REQUEST_BYTES + 1).encode("utf-8")
    if not line:
        raise _NoRequestLine("Analysis request must contain one JSON line.")
    if len(line) > MAX_IPC_REQUEST_BYTES:
        raise AnalysisError("Analysis request exceeds the IPC size limit.")
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError as error:
        raise AnalysisError("Analysis request must be UTF-8 JSON.") from error


def _run_group_schedule() -> int:
    """한 메시지의 여러 질문의 실행 순서를 데스크톱과 줄을 주고받으며 정한다(``group_schedule``). 답 한 줄로 끝나는 다른
    명령과 달리 지시를 여러 줄 쓴다. 요청이 틀리면 오류 한 줄을 쓰고 끝낸다."""
    from group_schedule import run_group_schedule

    def write(document: Mapping[str, Any]) -> None:
        print(json.dumps(document, separators=(",", ":"), ensure_ascii=False), flush=True)

    def read_line() -> str | None:
        try:
            return _read_request_line()
        except _NoRequestLine:
            return None  # 데스크톱이 입력을 닫았다: 조용히 끝낸다

    try:
        run_group_schedule(json.loads(_read_request_line()), read_line, write)
    except (AnalysisError, ValueError, json.JSONDecodeError) as error:
        write({"error": {"code": "ANALYSIS_REJECTED", "message": str(error)}})
    return 0


def _run_dashboard_refresh() -> int:
    """대시보드 카드 여러 장을 차례로 다시 계산하고 카드마다 한 줄을 쓴다(``dashboard_refresh`` 모듈 설명).

    요청 자체가 틀리면 ``{"error": ...}`` 한 줄로 끝낸다. 카드 하나의 실패는 그 카드 줄에만 남는다."""
    from dashboard_refresh import refresh_cards

    def write(document: Mapping[str, Any]) -> None:
        with _OUTPUT_LOCK:
            print(json.dumps(document, separators=(",", ":"), ensure_ascii=False), flush=True)

    try:
        incoming = json.loads(_read_request_line())
        refresh_cards(incoming, run_analysis_page_payload, write)
    except (AnalysisError, ValueError, json.JSONDecodeError) as error:
        write({"error": {"code": "ANALYSIS_REJECTED", "message": str(error)}})
    return 0


def main() -> int:
    _configure_ipc_streams()
    parser = argparse.ArgumentParser(description="AIDA analysis sidecar")
    parser.add_argument("command", choices=("health", "analyze", "analysis-page", "relationships", "database-test", "database-discover", "database-preview", "nosql-test", "nosql-discover", "cloud-account", "cloud-local-login", "llm-verify", "chatgpt-sign-in-start", "chatgpt-sign-in-finish", "chatgpt-refresh", "chatgpt-sign-out", "understand-notes", "draft-metadata", "dashboard-refresh", "group-schedule", "metric-preview", "metric-estimate"))
    args = parser.parse_args()

    if args.command == "group-schedule":
        return _run_group_schedule()

    if args.command == "dashboard-refresh":
        return _run_dashboard_refresh()

    if args.command == "health":
        print(json.dumps(health_payload(), separators=(",", ":")), flush=True)
        return 0

    if args.command in {"analyze", "analysis-page", "relationships", "database-test", "database-discover", "database-preview", "nosql-test", "nosql-discover", "cloud-account", "cloud-local-login", "llm-verify", "chatgpt-sign-in-start", "chatgpt-sign-in-finish", "chatgpt-refresh", "chatgpt-sign-out", "understand-notes", "draft-metadata", "metric-preview", "metric-estimate"}:
        _ANSWERED[0] = False
        try:
            # Tauri는 JSON 요청 한 줄을 쓰고 stdout을 기다리면서
            # sidecar 프로세스의 stdin을 유지한다. 여기서는
            # json.load를 쓰지 않는다: EOF를 기다려서 이 protocol을 교착시킨다.
            incoming = json.loads(_read_request_line())
            if args.command == "database-test":
                from direct_database import test_direct_database_payload
                response = test_direct_database_payload(incoming)
            elif args.command == "database-discover":
                from direct_database import discover_direct_database_payload
                response = discover_direct_database_payload(incoming)
            elif args.command == "database-preview":
                from direct_database import direct_database_preview_payload
                response = direct_database_preview_payload(incoming)
            elif args.command == "nosql-test":
                from mongo_discovery import test_payload
                response = test_payload(incoming)
            elif args.command == "nosql-discover":
                from mongo_discovery import discover_payload
                response = discover_payload(incoming)
            elif args.command == "cloud-account":
                from bigquery_source import account_check_payload
                response = account_check_payload(incoming)
            elif args.command == "cloud-local-login":
                # 네트워크 없이 이 PC의 gcloud 로그인 파일이 있는지만 본다(연결 화면의 "이 PC의 로그인 사용").
                from gcp_auth import local_login_available
                response = {"available": local_login_available()}
            elif args.command == "llm-verify":
                from llm_provider import verify_llm_payload
                response = verify_llm_payload(incoming)
            elif args.command == "chatgpt-sign-in-start":
                from chatgpt_auth import sign_in_start_payload
                response = sign_in_start_payload(incoming)
            elif args.command == "chatgpt-sign-in-finish":
                from chatgpt_auth import sign_in_finish_payload
                response = sign_in_finish_payload(incoming)
            elif args.command == "chatgpt-refresh":
                from chatgpt_auth import refresh_payload
                response = refresh_payload(incoming)
            elif args.command == "chatgpt-sign-out":
                from chatgpt_auth import sign_out_payload
                response = sign_out_payload(incoming)
            elif args.command == "draft-metadata":
                from metadata_draft import draft_metadata_payload
                response = draft_metadata_payload(incoming)
            elif args.command == "understand-notes":
                from note_definitions import understand_notes_payload
                response = understand_notes_payload(incoming)
            elif args.command == "metric-preview":
                from metric_builder import metric_preview_payload
                response = metric_preview_payload(incoming)
            elif args.command == "metric-estimate":
                from metric_builder import metric_estimate_payload
                response = metric_estimate_payload(incoming)
            elif args.command == "relationships":
                from relationships import run_relationships_payload
                response = run_relationships_payload(incoming)
            elif args.command == "analyze":
                enable_progress()
                start_timing()
                _start_run_deadline()
                response = run_analysis_payload(incoming)
            else:
                response = run_analysis_page_payload(incoming)
            _emit(response)
            return 0
        except MemoryError:
            failure: AnalysisFailurePayload = {
                "error": {
                    "code": "ANALYSIS_RESOURCE_EXHAUSTED",
                    "message": "Analysis could not finish because available memory was exhausted.",
                },
            }
            _emit(failure)
            return 0
        except OSError:
            failure = {
                "error": {
                    "code": "ANALYSIS_STORAGE_FAILURE",
                    "message": "Analysis could not finish because a local file or temporary storage operation failed.",
                },
            }
            _emit(failure)
            return 0
        except (AnalysisError, ValueError, json.JSONDecodeError) as error:
            # 구조화된 응답은 Tauri가 stderr를 parse하지 않고도 이해할 수 있는
            # 오류를 보여 주게 한다. 런타임 위치는 넣지 않는다.
            failure: AnalysisFailurePayload = {
                "error": {"code": "ANALYSIS_REJECTED", "message": str(error)},
            }
            planning = getattr(error, "planning", None)
            if planning is not None:
                # 실패한 GPT 계획 실행의 사용량. 데스크톱이 그 비용을 기록할 수 있다.
                failure["planning"] = planning
            _emit(failure)
            return 0
        finally:
            stop_timing()

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
