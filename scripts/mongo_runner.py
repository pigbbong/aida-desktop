"""MongoDB 집계 계획의 결정적 실행(``AnalysisOperationType.PIPELINE``).

계획의 유일한 연산은 ``{engine: "mongodb", collection, pipeline, shape, ...}``이다. ``pipeline``은 확장 JSON 글자
(날짜는 ``{"$date": ...}``, 예전 저장본은 객체 배열)이고, 실행할 때 BSON 값으로 되돌린 뒤 ``mongo_guard``로 다시 검사한다(저장된 대시보드 카드도 같다).
결과의 모양은 다른 엔진(``sql_runner.execute``)과 같다: 첫 페이지는 답과 차트를 위해 결과 전체(최대 MAX_ANSWER_ROWS)도 읽는다.
뒤 페이지는 서버가 앞 페이지를 건너뛰게 하고(``$skip``) 그 페이지의 문서만 받는다.
"""

from __future__ import annotations

import json
import time
from typing import Any, Mapping, Sequence

from analysis_limits import MAX_ANSWER_ROWS
from analysis_models import (AnalysisCoverage, AnalysisError, AnalysisOperationType, AnalysisPlan, AnalysisResult, AnalysisSource,
                             ExecutionKind)
from mongo_guard import check_pipeline, parse_pipeline
from mongo_connection import ENGINE, MongoConfig, validate_mongo_config
from mongo_source import aggregate, count
from mongo_values import rows_from_documents

# 값 확인(결과 검사) 질의 하나의 시간 한도(초).
PROBE_TIMEOUT_SECONDS = 10.0


def is_document_plan(plan: AnalysisPlan) -> bool:
    return any(operation.operation == AnalysisOperationType.PIPELINE for operation in plan.operations)


def connection_of(sources: Mapping[str, AnalysisSource]) -> tuple[MongoConfig, str] | None:
    """소스들이 모두 같은 MongoDB 연결의 컬렉션이면 그 연결 설정과 비밀번호, 아니면 None."""
    if not sources or any(source.execution_kind != ExecutionKind.DOCUMENT_DATABASE for source in sources.values()):
        return None
    keys = {json.dumps(dict(source.database_config or {}), sort_keys=True) for source in sources.values()}
    if len(keys) != 1:
        return None
    first = next(iter(sources.values()))
    try:
        return validate_mongo_config(first.database_config), first.database_password or ""
    except AnalysisError:
        return None


def collection_names(sources: Mapping[str, AnalysisSource]) -> dict[str, str]:
    """소스 ID → 컬렉션 이름."""
    return {source_id: str(source.table) for source_id, source in sources.items()}


def pipeline_json(pipeline: Sequence[Mapping[str, Any]]) -> list[Any]:
    """BSON 값(날짜 등)이 든 집계를 JSON 값(확장 JSON)으로. 모델에게 보이는 문서에 쓴다."""
    from bson import json_util

    return json.loads(json_util.dumps(list(pipeline), json_options=json_util.RELAXED_JSON_OPTIONS))


def stored_pipeline(pipeline: Sequence[Mapping[str, Any]]) -> str:
    """계획에 저장하는 집계: 확장 JSON 글자 하나(SQL의 ``statement``처럼).

    객체 배열로 두면 desktop이 계획을 저장하며 객체 키를 알파벳순으로 다시 쓴다(Rust ``serde_json::Value``).
    ``$sort``·``sortBy``는 키 순서가 정렬 순서라 다시 실행(대시보드 갱신·결과표 다음 페이지)할 때 다른 행이 나온다.
    글자는 그대로 오간다. 읽는 쪽(``parse_pipeline``)은 글자와 예전 저장본(객체 배열)을 모두 받는다."""
    return json.dumps(pipeline_json(pipeline), ensure_ascii=False, separators=(",", ":"))


def execute(plan: AnalysisPlan, sources: Mapping[str, AnalysisSource], page: int, include_row_count: bool) -> AnalysisResult:
    """유일한 연산이 ``pipeline``인 계획을 실행하고 결과의 한 페이지를 돌려준다."""
    operation = plan.operations[0]
    parameters = operation.parameters
    if str(parameters.get("engine")) != ENGINE:
        raise AnalysisError("The pipeline's engine does not match its sources.")
    scoped = {source_id: sources[source_id] for source_id in plan.source_ids if source_id in sources}
    connection = connection_of(scoped)
    if connection is None or len(scoped) != len(plan.source_ids):
        raise AnalysisError("The pipeline's collections are not one MongoDB connection of this project.")
    config, password = connection
    names = set(collection_names(scoped).values())
    collection = str(parameters.get("collection") or "")
    if collection not in names:
        raise AnalysisError(f"The pipeline starts from '{collection}', which is not one of its collections.")
    pipeline = parse_pipeline(parameters.get("pipeline"))
    check_pipeline(pipeline, names)
    started = time.monotonic()
    skip = page * plan.result_limit
    if page == 0:
        documents, more = aggregate(config, password, collection, pipeline, MAX_ANSWER_ROWS, collections=sorted(names))
        columns, records = rows_from_documents(documents)
        visible = records[:plan.result_limit]
        truncated = len(records) > plan.result_limit or more
        seen = len(records)
    else:
        # 앞 페이지의 문서는 받지 않는다: 서버가 건너뛰고, 받는 문서는 이 페이지의 행 수(+ 더 있는지 볼 하나)까지다.
        documents, more = aggregate(config, password, collection, pipeline, plan.result_limit, collections=sorted(names), skip=skip)
        columns, records = rows_from_documents(documents)
        visible, truncated, seen = records, more, skip + len(records)
    # 결과 끝을 지난 페이지는 앞에 몇 행이 있었는지 모르므로 전체를 센다(더 있을 때와 같다).
    beyond = page > 0 and not records
    row_count = seen if include_row_count and not more and not beyond else 0
    if include_row_count and (more or beyond):
        row_count = count(config, password, collection, pipeline, collections=sorted(names))
    from analysis_engine import _rows_from_records
    from sql_runner import SHAPE_OPERATIONS

    shape = SHAPE_OPERATIONS.get(str(parameters.get("shape", "")), AnalysisOperationType.GROUP_BY)
    rows = _rows_from_records(columns, visible)
    complete = _rows_from_records(columns, records[:MAX_ANSWER_ROWS]) if page == 0 else None
    return AnalysisResult(
        source_ids=plan.source_ids, executor=f"pipeline-{ENGINE}", columns=tuple(columns), rows=rows,
        row_limit=plan.result_limit, truncated=truncated, scanned_rows=0,
        scan_limited=False, applied_operations=(AnalysisOperationType.PIPELINE, shape), coverage=AnalysisCoverage.FULL,
        execution_detail={"engine": ENGINE, "collection": collection, "page": page, "read_only": True,
                          "elapsed_ms": round((time.monotonic() - started) * 1000, 3)},
        row_count=max(row_count, len(visible)) if include_row_count else 0,
        complete_rows=complete,
        complete_truncated=page == 0 and more,
    )


# ---- 결과 검사가 쓰는 값 확인 ----------------------------------------------------------------------


def value_occurs(sources: Mapping[str, AnalysisSource], collection: str, path: str, value: Any) -> bool | None:
    """``collection``의 ``path``에 ``value``가 저장돼 있는지(배열 안의 값 포함). 확인하지 못했으면 None."""
    connection = connection_of(sources)
    if connection is None:
        return None
    try:
        documents, _ = aggregate(*connection, collection, [{"$match": {path: value}}, {"$limit": 1}, {"$project": {"_id": 1}}], 1,
                                 PROBE_TIMEOUT_SECONDS)
    except AnalysisError:
        return None
    return bool(documents)


def value_bounds(sources: Mapping[str, AnalysisSource], collection: str, path: str) -> tuple[Any, Any] | None:
    """``path``의 가장 이른·늦은 날짜 값(날짜 값만 본다). 확인하지 못했거나 값이 없으면 None."""
    connection = connection_of(sources)
    if connection is None:
        return None
    pipeline = [{"$match": {path: {"$type": "date"}}},
                {"$group": {"_id": None, "low": {"$min": f"${path}"}, "high": {"$max": f"${path}"}}}]
    try:
        documents, _ = aggregate(*connection, collection, pipeline, 1, PROBE_TIMEOUT_SECONDS)
    except AnalysisError:
        return None
    if not documents or documents[0].get("low") is None:
        return None
    return documents[0]["low"], documents[0]["high"]


def longest_array(sources: Mapping[str, AnalysisSource], collection: str, before: Sequence[Mapping[str, Any]], path: str) -> int | None:
    """``before`` 단계를 지난 문서의 배열 ``path``에 든 원소 수의 최댓값(배열이 아닌 값은 1). 확인하지 못했으면 None."""
    size = {"$cond": [{"$isArray": [f"${path}"]}, {"$size": {"$cond": [{"$isArray": [f"${path}"]}, f"${path}", []]}}, 1]}
    return probe_number(sources, collection, [*before, {"$group": {"_id": None, "longest": {"$max": size}}}], "longest")


def probe_number(sources: Mapping[str, AnalysisSource], collection: str, pipeline: Sequence[Mapping[str, Any]], name: str) -> int | None:
    """AIDA가 모델의 집계에서 만든 확인 집계의 숫자 ``name`` 하나. 문서가 없으면 0, 확인하지 못했으면 None."""
    connection = connection_of(sources)
    if connection is None:
        return None
    try:
        documents, _ = aggregate(*connection, collection, pipeline, 1, PROBE_TIMEOUT_SECONDS, collections=sorted(collection_names(sources).values()))
    except AnalysisError:
        return None
    if not documents:
        return 0
    number = documents[0].get(name)
    return number if isinstance(number, int) else None


def matching_documents(sources: Mapping[str, AnalysisSource], collection: str, condition: Mapping[str, Any]) -> bool | None:
    """``$match`` 조건 하나만으로 맞는 문서가 있는지(빈 결과의 원인 찾기). 확인하지 못했으면 None."""
    connection = connection_of(sources)
    if connection is None:
        return None
    try:
        documents, _ = aggregate(*connection, collection, [{"$match": dict(condition)}, {"$limit": 1}, {"$project": {"_id": 1}}], 1,
                                 PROBE_TIMEOUT_SECONDS)
    except AnalysisError:
        return None
    return bool(documents)
