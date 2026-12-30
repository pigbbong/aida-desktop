"""모델이 쓴 MongoDB 집계 문법의 안전 검사(집계에서 사실을 읽는 것은 ``mongo_facts``).

MongoDB에는 읽기 전용 세션이 없다. 그래서 이 검사가 실행 전 마지막 방어선이다(``mongo_source``가 실행하기 직전에 다시 부른다).
- 허용 단계만: 읽고 모양을 바꾸는 단계(``$match``, ``$group``, ``$unwind``, ``$project``, ``$lookup`` 등). 데이터를 쓰는 단계(``$out``,
  ``$merge``), 서버 측 코드(``$where``, ``$function``, ``$accumulator``), 관리용 단계(``$currentOp``, ``$collStats`` 등)는
  어느 깊이에서도 거부한다.
- 다른 컬렉션을 읽는 단계(``$lookup``, ``$graphLookup``, ``$unionWith``)는 프로젝트가 고른 컬렉션만 읽고, 안쪽 집계도 같은 검사를 거친다.
- 단계 수·크기 상한. 결과가 늘 같도록 무작위 단계(``$sample``)는 쓰지 않는다.
"""

from __future__ import annotations

import datetime
import json
import re
from typing import Any, Iterable, Mapping, Sequence

from analysis_models import AnalysisError

MAX_STAGES = 40
# 집계 글(공백 없는 JSON)의 상한: SQL 질의 글과 같은 크기(근거가 한 줄 글로 남긴다).
MAX_PIPELINE_CHARACTERS = 20_000
MAX_DEPTH = 40
# 허용 단계. 값은 그 단계가 안쪽 집계를 갖는지(검사할 위치).
ALLOWED_STAGES = frozenset({
    "$match", "$project", "$addFields", "$set", "$unset", "$unwind", "$group", "$sort", "$limit", "$skip", "$count",
    "$bucket", "$bucketAuto", "$sortByCount", "$facet", "$lookup", "$graphLookup", "$unionWith", "$replaceRoot",
    "$replaceWith", "$setWindowFields", "$densify", "$fill", "$documents",
})
# 어느 깊이에서도 쓸 수 없는 키: 데이터 쓰기, 서버 측 JavaScript, 관리·진단 단계, 외부 검색.
FORBIDDEN_KEYS = frozenset({
    "$out", "$merge", "$where", "$function", "$accumulator", "$currentOp", "$collStats", "$indexStats", "$listSessions",
    "$listLocalSessions", "$planCacheStats", "$changeStream", "$changeStreamSplitLargeEvent", "$listSearchIndexes",
    "$search", "$searchMeta", "$vectorSearch", "$sample", "$geoNear", "$redact", "$shardedDataDistribution",
    "$listSampledQueries", "$queryStats", "$querySettings", "$listClusterCatalog",
})
_AIDA_KEY = re.compile(r"^\$aida", re.IGNORECASE)


def parse_pipeline(value: Any) -> list[dict[str, Any]]:
    """모델 답의 ``pipeline``(JSON 배열 또는 그 글자)을 단계 목록으로. 확장 JSON 값(``{"$date": ...}``,
    ``{"$oid": ...}``, ``{"$numberDecimal": ...}``)은 BSON 값으로 바꾼다."""
    if isinstance(value, str):
        text = value.strip()
        if len(text) > MAX_PIPELINE_CHARACTERS:
            raise AnalysisError(f"The pipeline is longer than {MAX_PIPELINE_CHARACTERS} characters.")
        try:
            value = json.loads(text)
        except json.JSONDecodeError as error:
            raise AnalysisError(f"The pipeline is not valid JSON ({error.msg} at character {error.pos}).") from error
        except RecursionError as error:
            raise AnalysisError("The pipeline nests deeper than AIDA reads.") from error
    if not isinstance(value, list):
        raise AnalysisError("The pipeline must be a JSON array of stages.")
    try:
        return [_extended(stage) for stage in value]
    except RecursionError as error:
        raise AnalysisError("The pipeline nests deeper than AIDA reads.") from error


def check_pipeline(pipeline: Sequence[Mapping[str, Any]], collections: Iterable[str], placeholders: bool = False) -> None:
    """집계가 읽기 단계만으로 고른 컬렉션만 읽는지. 어기면 이유를 밝힌 AnalysisError.
    ``placeholders``: 모델이 쓴 그대로의 집계(AIDA가 바꿀 ``$aida…`` 자리가 남아 있음)를 정의·기간을 넣기 전에 검사할 때 True다.
    자리 말고는 같은 검사다. 자리를 바꾼 뒤의 집계는 다시 False로 검사한다(실행 직전에도 다시 검사한다)."""
    allowed = set(collections)
    if len(json.dumps(pipeline, separators=(",", ":"), default=str)) > MAX_PIPELINE_CHARACTERS:
        raise AnalysisError(f"The pipeline is longer than {MAX_PIPELINE_CHARACTERS} characters.")
    _check_stages(pipeline, allowed, nested=False, placeholders=placeholders)


def _check_stages(pipeline: Any, allowed: set[str], nested: bool, placeholders: bool = False) -> None:
    if not isinstance(pipeline, list) or not pipeline and not nested:
        raise AnalysisError("The pipeline must be a non-empty JSON array of stages.")
    if len(pipeline) > MAX_STAGES:
        raise AnalysisError(f"The pipeline has more than {MAX_STAGES} stages.")
    for index, stage in enumerate(pipeline):
        if not isinstance(stage, Mapping) or len(stage) != 1:
            raise AnalysisError(f"Stage {index + 1} must be an object with exactly one stage name such as $match.")
        name, body = next(iter(stage.items()))
        if name in FORBIDDEN_KEYS:
            raise AnalysisError(f"Stage {index + 1} uses {name}, which AIDA does not run (it writes data, runs server code or is not a read stage).")
        if name not in ALLOWED_STAGES:
            raise AnalysisError(f"Stage {index + 1} uses {name}, which is not a read stage AIDA runs. Allowed: {', '.join(sorted(ALLOWED_STAGES))}.")
        if name == "$documents" and (nested is False or index != 0):
            raise AnalysisError("$documents may only start a $unionWith or $lookup pipeline.")
        _check_keys(body, 0, placeholders)
        if name == "$lookup":
            _check_lookup(body, allowed, placeholders)
        elif name == "$graphLookup":
            if not isinstance(body, Mapping) or not _chosen(body.get("from"), allowed):
                raise AnalysisError(f"$graphLookup reads '{_name(body)}', which is not a chosen collection; use only: {_list(allowed)}.")
        elif name == "$unionWith":
            target = body if isinstance(body, str) else body.get("coll") if isinstance(body, Mapping) else None
            inner = body.get("pipeline") if isinstance(body, Mapping) else None
            if target is None and inner is None or (target is not None and not _chosen(target, allowed)):
                raise AnalysisError(f"$unionWith reads '{target}', which is not a chosen collection; use only: {_list(allowed)}.")
            if inner is not None:
                _check_stages(inner, allowed, nested=True, placeholders=placeholders)
        elif name == "$facet":
            if not isinstance(body, Mapping) or not body:
                raise AnalysisError("$facet needs named sub-pipelines.")
            for inner in body.values():
                _check_stages(inner, allowed, nested=True, placeholders=placeholders)


def _check_lookup(body: Any, allowed: set[str], placeholders: bool = False) -> None:
    if not isinstance(body, Mapping):
        raise AnalysisError("$lookup needs an object.")
    target = body.get("from")
    inner = body.get("pipeline")
    if target is None and inner is None:
        raise AnalysisError("$lookup needs 'from' (a chosen collection).")
    if target is not None and not _chosen(target, allowed):
        raise AnalysisError(f"$lookup reads '{target}', which is not a chosen collection; use only: {_list(allowed)}.")
    if inner is not None:
        _check_stages(inner, allowed, nested=True, placeholders=placeholders)


def _chosen(target: Any, allowed: set[str]) -> bool:
    """읽을 컬렉션 이름이 고른 컬렉션 중 하나인지. 이름은 글자여야 한다(객체·배열로 다른 DB를 가리키는 형식은 받지 않는다)."""
    return isinstance(target, str) and target in allowed


def _check_keys(value: Any, depth: int, placeholders: bool = False) -> None:
    """안쪽 어디에도 금지 키가 없는지(식 안의 ``$function``, 하위 집계의 ``$out`` 등)."""
    if depth > MAX_DEPTH:
        raise AnalysisError("The pipeline nests deeper than AIDA reads.")
    if isinstance(value, Mapping):
        for key, inner in value.items():
            if not isinstance(key, str):
                raise AnalysisError("Pipeline keys must be text.")
            if key in FORBIDDEN_KEYS:
                raise AnalysisError(f"The pipeline uses {key}, which AIDA does not run.")
            if _AIDA_KEY.match(key) and not placeholders:
                raise AnalysisError(f"{key} may appear only inside $match as a field's period (AIDA replaces it before running).")
            _check_keys(inner, depth + 1, placeholders)
    elif isinstance(value, list):
        for inner in value:
            _check_keys(inner, depth + 1, placeholders)


# ---- 보조 함수 ------------------------------------------------------------------------------------


def _extended(value: Any) -> Any:
    """확장 JSON의 단일 키 값만 BSON 값으로 바꾼다(그 밖은 그대로)."""
    if isinstance(value, list):
        return [_extended(item) for item in value]
    if not isinstance(value, Mapping):
        return value
    if len(value) == 1:
        key, inner = next(iter(value.items()))
        if key in {"$date", "$oid", "$numberDecimal", "$numberLong"}:
            try:
                from bson import json_util

                # 날짜는 시간대가 있는 UTC 시각으로(기간 경계·데이터 범위와 비교한다).
                options = json_util.JSONOptions(tz_aware=True, tzinfo=datetime.timezone.utc)
                return json_util.loads(json.dumps({key: inner}), json_options=options)
            except Exception as error:  # noqa: BLE001
                raise AnalysisError(f"The pipeline's {key} value is not valid.") from error
    return {key: _extended(inner) for key, inner in value.items()}


def _name(body: Any) -> str:
    return str(body.get("from")) if isinstance(body, Mapping) else ""


def _list(names: Iterable[str]) -> str:
    return ", ".join(sorted(names)) or "(none)"
