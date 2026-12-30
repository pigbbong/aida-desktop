"""질의 planner 둘(``sql_planning``, ``mongo_planning``)이 같이 쓰는 답의 선언(결과 형태·단위·시간·힌트·차트)과 계산 근거의 기록 모양."""

from __future__ import annotations

from typing import Any, Mapping

from analysis_models import AnalysisSource
from calculation_overrides import is_quoted
from llm_planning import SHARED_ANSWER_PROPERTIES as _SHARED
from sql_runner import SHAPE_OPERATIONS

# 질의 옆에 모델이 선언하는 것. 질의 자체의 필드는 planner마다 이 앞에, 이번 계산 변경(overrides)은 뒤에 둔다.
DECLARED_PROPERTIES: Mapping[str, Any] = {
    "shape": {"type": "string", "enum": list(SHAPE_OPERATIONS)},
    "valueColumn": {"type": ["string", "null"]},
    "timeColumn": {"type": ["string", "null"]},
    # 결과 컬럼별 시간 단위·주기(result_meanings가 결과 값과 대조한 뒤에만 쓴다).
    "columnTimes": {"type": ["array", "null"], "items": {"type": "object", "properties": {
        "column": {"type": "string"}, "kind": {"type": "string", "enum": ["TIME", "CYCLE"]}, "unit": {"type": "string"}}}},
    # 결과 컬럼별 단위와 비율의 척도(answer_text.column_display가 원본 메타데이터 단위가 없을 때만 쓴다).
    "columnUnits": {"type": ["array", "null"], "items": {"type": "object", "properties": {
        "column": {"type": "string"}, "unit": {"type": "string"}, "scale": {"type": ["string", "null"], "enum": ["fraction", "percent", None]}}}},
    "assumptions": {"type": "array", "items": {"type": "string"}},
    # 아무것도 정해 주지 않아 모델이 고른 뜻(chosen_readings가 거른 것만 화면에 "AI가 정한 기준"으로 보인다).
    "chosenReadings": {"type": ["array", "null"], "items": {"type": "object", "properties": {
        "term": {"type": "string"}, "meaning": {"type": "string"}, "other": {"type": "string"}}}},
    # 같은 값을 되풀이해 더한다는 지적(result_checks.REPEATED_TOTALS)을 보고도 그 합계가 맞다고 할 때, 그렇게 세라는 요청의 말.
    "repeatQuote": {"type": ["string", "null"]},
    "unmatchedTerms": {"type": "array", "items": {"type": "string"}},
    "cannotAnswerReason": {"type": ["string", "null"]},
    "answerTemplate": {"type": ["string", "null"]},
    # 요청이 데이터 변경(삭제·수정·추가 등)을 요구했을 때 그 요청 문구. AIDA는 조회로 답하고 답 첫머리에 알린다.
    "requestedChange": {"type": ["string", "null"]},
    "approach": {"type": ["string", "null"]},
    "chartRequest": _SHARED["chartRequest"],
    "chartChoice": _SHARED["chartChoice"],
    "columnLabels": _SHARED["columnLabels"],
    # 질의가 계산하는 것(결과와 대조하며 표시하지 않음): 주 숫자의 종류, 각 행이 그룹(범주나 기간별 합계)인지 데이터의 기록 하나인지.
    "measureKind": {"type": ["string", "null"], "enum": ["count", "sum", "average", "rate", "other", None]},
    "rowsAre": {"type": ["string", "null"], "enum": ["groups", "records", None]},
}
# 이번 계산 변경 하나의 필드(calculation_overrides). 대상 테이블·컬렉션을 가리키는 필드는 planner마다 앞에 둔다.
OVERRIDE_PROPERTIES: Mapping[str, Any] = {
    "kind": {"type": "string", "enum": ["CONDITION", "METRIC"]}, "target": {"type": "string"},
    "component": {"type": "string", "enum": ["WHOLE", "TIME_COLUMN", "PART_ROWS", "UNIT"]}, "part": {"type": ["string", "null"]},
    "action": {"type": "string", "enum": ["DROP", "REPLACE"]}, "value": {"type": ["string", "array", "null"], "items": {"type": "string"}},
    "quote": {"type": "string"},
}


# 화면에 보이는 "AI가 정한 기준"의 수와 항목 글자 수의 상한.
MAX_CHOSEN_READINGS = 2
MAX_READING_PART_CHARACTERS = 80


def chosen_readings(value: Any, request_text: str) -> list[dict[str, str]]:
    """모델이 정한 뜻 중 사용자에게 보일 것: 요청에 실제로 있는 말이고, 다르게 볼 수 있는 뜻이 함께 있는 것만. 질문에 없는 말과
    다른 뜻이 없는 당연한 가정은 뺀다. 모델이 적지 않은 가정은 알 수 없다."""
    kept: list[dict[str, str]] = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, Mapping):
            continue
        parts = {key: " ".join(item[key].split()) if isinstance(item.get(key), str) else "" for key in ("term", "meaning", "other")}
        if not all(0 < len(text) <= MAX_READING_PART_CHARACTERS for text in parts.values()) or not is_quoted(parts["term"], request_text):
            continue
        if parts["meaning"].lower() == parts["other"].lower() or parts["term"].lower() in {entry["term"].lower() for entry in kept}:
            continue
        kept.append(parts)
    return kept[:MAX_CHOSEN_READINGS]


def definitions_of(source: AnalysisSource) -> Mapping[str, Any] | None:
    from note_definitions import current_definitions

    return current_definitions(source.metadata)


def status_of(definition: Mapping[str, Any]) -> str:
    """정의의 상태. 상태가 없는 예전 정의는 사용자가 확인하지 않은 것으로 본다."""
    return "CONFIRMED" if definition.get("status") == "CONFIRMED" else "DRAFT"


def metric_record(table: str, metric: Mapping[str, Any]) -> dict[str, Any]:
    """사용한 지표의 계산 근거: 상태와 실제로 적용한 구성 요소(부분별 대상 행·집계 단위, 식, 기간 기준 컬럼)."""
    record: dict[str, Any] = {"kind": "METRIC", "table": table, "name": str(metric["name"]), "status": status_of(metric),
                              "description": metric.get("description") or None, "timeColumn": metric.get("timeColumn") or None}
    if metric.get("parts"):
        record["parts"] = [without_none({key: part.get(key) or None for key in ("name", "function", "column", "rows", "unit")}) for part in metric["parts"]]
        record["formula"] = metric.get("formula")
    else:
        record["expression"] = metric.get("expression")
    return without_none(record)


def without_none(document: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in document.items() if value is not None}


def column_times(value: Any) -> list[dict[str, str]]:
    """모델이 선언한 컬럼별 시간 단위·주기 중 형태가 맞는 것(최대 32개). 값과 맞는지는 결과를 본 뒤 정한다."""
    from result_meanings import CYCLES, GRAINS

    kept: list[dict[str, str]] = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, Mapping) or not isinstance(item.get("column"), str) or not item["column"].strip() or len(item["column"]) > 128:
            continue
        kind, unit = item.get("kind"), item.get("unit")
        if (kind == "TIME" and unit in GRAINS) or (kind == "CYCLE" and unit in CYCLES):
            kept.append({"column": item["column"].strip(), "kind": kind, "unit": unit})
    return kept[:32]


def column_units(value: Any) -> list[dict[str, Any]]:
    """모델이 선언한 컬럼별 단위·척도 중 형태가 맞는 것(최대 32개). 단위 글의 검사는 읽는 쪽 하나가 한다(result_meanings)."""
    from result_meanings import declared_column_units

    items = [{**item, "column": item["column"].strip()} for item in (value if isinstance(value, list) else [])
             if isinstance(item, Mapping) and isinstance(item.get("column"), str) and 0 < len(item["column"].strip()) <= 128]
    declared = declared_column_units({"columnUnits": items})
    return [{"column": column, "unit": unit, "scale": scale.lower() if scale else None} for column, (unit, scale) in declared.items()][:32]


def statement_spec(answer: Mapping[str, Any]) -> dict[str, str]:
    """질의가 계산한다고 선언한 것: 주 숫자의 종류, 행의 단위, 주 숫자가 비율(%)이면 그 척도. 비율의 차이(%p)는 음수일 수
    있어 0~100 범위 검사의 대상이 아니다."""
    spec = {key: answer[key] for key in ("measureKind", "rateScale", "rowsAre") if isinstance(answer.get(key), str)}
    for item in column_units(answer.get("columnUnits")):
        if item["column"] == str(answer.get("valueColumn") or "").strip():
            spec.pop("rateScale", None)
            if item["unit"] == "%":
                spec["rateScale"] = item["scale"]
    return spec
