"""소스 개요와 아무도 설명하지 않은 컬럼 메타데이터의 AI 초안(``draft-metadata`` 명령).

사람들은 모든 컬럼을 문서화하는 일이 드물다. 소스 구조마다 한 번, 데이터를 연결할 때 데스크톱이
GPT 호출 한 번으로 여러 소스의 초안을 요청한다. 호출은 각 소스의 컬럼 이름을 보고, 설명이 없는
컬럼은 타입과 제한된 데이터 프로필이 보여 주는 것(값 종류가 적은 필드의 저장값, 숫자·시간 범위.
행은 보지 않음)도 본다. 사용자 메모가 없는 소스마다 한두 문장의 개요를, 설명이 없는 컬럼마다 짧은
설명을 쓰고, 값 자체로 분명할 때만 저장값의 의미를 쓴다("Y"/"N", "paid"). 데이터가 의미를 보여 주지
못하는 맨 코드("3", "R")는 추측하지 않고 빼며, 모델이 알 수 없는 것도 뺀다. 모든 값 의미는 그 필드의
저장값을 가리켜야 한다. 이미 메타데이터가 있는 컬럼은 보내지도 덮어쓰지도 않는다. 데스크톱은 초안을
AI_DRAFT로 저장하고, 편집하면 사용자 것이 되며, 사용자 메모는 개요를 대체한다.

관찰은 요청마다 한 번이다(원격 소스는 읽을 때마다 과금된다). 모델 호출이 실패하면 관찰을 다시 하지 않고 테이블을 반으로 나눠
한 번씩 더 묻고, 그래도 실패한 소스는 관찰과 이유(``failure``)만 돌려준다.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Mapping, Sequence

from analysis_engine import AnalysisEngine
from analysis_models import AnalysisError, AnalysisSource, ExecutionKind
from column_reading import stored_formats
from data_profile import SourceProfile
from llm_provider import JsonRequest, llm_provider_from_payload
from prompt_files import load_prompt
from sidecar_protocol import analysis_sources_from_payload
from sql_runner import engine_for

MAX_DESCRIPTION = 300
MAX_RULE = 300
# 행이 이 수 이하인 테이블은 코드 대응을 찾기 위해 한 번 통째로 읽는다(code_maps()).
MAX_CODE_TABLE_ROWS = 500
MAX_CODE_TABLE_COLUMNS = 12
MIN_CODE_VALUES = 2
MAX_CODE_MAP_VALUES = 200
MAX_CODE_MAPS = 20
# 고유값이 이 수 이하인 텍스트 필드는 연결 시 한 번, 저장된 그대로 관찰한다.
MAX_OBSERVED_VALUES = 100
MAX_OBSERVED_VALUE_CHARACTERS = 120
MAX_OVERVIEW = 600
MAX_MEANINGS = 20
# 모델이 보는 컬럼 저장값의 최대 개수(어차피 그 이상에는 의미를 줄 수 없다). 관찰한
# MAX_OBSERVED_VALUES개 값은 모두 질의 검사를 위해 유지한다.
MAX_SENT_VALUES = MAX_MEANINGS
_INSTRUCTIONS = load_prompt("metadata_draft")
# 호출당 소스와 컬럼 수(데스크톱도 이 아래로 묶어 보낸다).
MAX_SOURCES = 8
# BigQuery 테이블을 동시에 관찰하는 수.
OBSERVATION_WORKERS = 5
MAX_FIELDS = 200
# 데스크톱이 받는 응답 크기(UTF-8 바이트, Rust ``DRAFT_RESPONSE_MAX_BYTES``와 같다: ``metadata-draft.json`` fixture).
MAX_RESPONSE_BYTES = 256 * 1024
_COLUMNS = {"type": "array", "items": {"type": "object", "properties": {
    "field": {"type": "string"}, "description": {"type": "string"}, "rule": {"type": ["string", "null"]},
    "valueMeanings": {"type": "array", "items": {"type": "object", "properties": {"value": {"type": "string"}, "meaning": {"type": "string"}}}},
}}}
_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "properties": {"tables": {"type": "array", "items": {"type": "object", "properties": {
        "key": {"type": "string"}, "overview": {"type": ["string", "null"]}, "columns": _COLUMNS}}}},
    "required": ["tables"],
}


def draft_metadata_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """요청의 ``sources``에 대한 ``{drafts: [{sourceId, overview, columns: [{fieldName, description, valueMeanings}], observedValues}], planning}``:
    GPT 호출 한 번, 빠진 것이 없으면 호출 없음.

    ``observedValues``({field: [stored value, ...]})는 값 종류가 적은 모든 텍스트 필드의 저장값이고
    ``observedColumns``는 컬럼이 읽히는 방식(``column_reading``)이고 ``observedTimeRanges``({field: [earliest, latest]})는
    시간 필드의 데이터 범위다(표 선택이 요청 기간을 덮는 표를 고른다). 모두 설명이 있든 없든 모든 소스에 대해
    여기서 한 번 읽으므로(새로고침하면 다시), 질문이 데이터를 볼 필요가 없다. ``observeOnly``(이전에 초안을 만든 구조)는
    모델에 다시 묻지 않고 관찰만 한다. ``failure``는 모델 호출이 실패해 초안 없이 관찰만 담은 소스의 이유다."""
    items = payload.get("sources")
    if not isinstance(items, list) or not items or len(items) > MAX_SOURCES:
        raise AnalysisError(f"Draft 1 to {MAX_SOURCES} sources per request.")
    sources = list(analysis_sources_from_payload({"sources": items}).values())
    observe_only = payload.get("observeOnly") is True
    # 초안이 필요한 소스와 설명 없는 컬럼. 아주 넓은 테이블은 첫 MAX_FIELDS개만 만든다. 물을 수 없는 요청은 관찰 전에 멈춘다.
    wanted = {}
    for source in sources:
        described = {item.field_name for item in source.metadata.column_metadata}
        missing = [field for field in source.metadata.fields if field.name not in described][:MAX_FIELDS]
        wants_overview = not source.metadata.source_note.strip()
        if not observe_only and (missing or wants_overview):
            wanted[source.metadata.source_id] = (missing, wants_overview)
    if sum(len(missing) for missing, _ in wanted.values()) > MAX_FIELDS:
        raise AnalysisError(f"Draft at most {MAX_FIELDS} columns per request.")
    provider = llm_provider_from_payload(payload.get("llm")) if wanted else None
    if wanted and provider is None:
        raise AnalysisError("A GPT connection is needed to draft metadata.")
    tables, asked, observed, readings, spans, maps = [], {}, {}, {}, {}, {}
    for index, (source, (profile, reading, code_table)) in enumerate(zip(sources, _observe(sources))):
        readings[source.metadata.source_id], maps[source.metadata.source_id] = reading, code_table
        spans[source.metadata.source_id] = {name: [low, high] for name, low, high in profile.time_ranges}
        observed[source.metadata.source_id] = {
            name: [str(value)[:MAX_OBSERVED_VALUE_CHARACTERS] for value, _ in values] for name, values in profile.stored_values}
        if source.metadata.source_id not in wanted:
            continue
        missing, wants_overview = wanted[source.metadata.source_id]
        stored = observed[source.metadata.source_id]
        numbers = {name: (low, high) for name, low, high in profile.numeric_ranges}
        times = {name: (low, high) for name, low, high in profile.time_ranges}
        key = f"T{index + 1}"
        asked[source.metadata.source_id] = key
        tables.append({
            "key": key,
            "name": source.metadata.display_name or (source.table or source.metadata.source_id),
            "wantsOverview": wants_overview,
            "columns": [field.name for field in source.metadata.fields],
            "fields": [{"name": field.name, "type": reading.get(field.name, {}).get("type", field.data_type),
                        **(_stored_values(stored[field.name]) if field.name in stored else {}),
                        **({"range": numbers[field.name]} if field.name in numbers else {}),
                        **({"timeRange": times[field.name]} if field.name in times else {})} for field in missing],
        })
    drafts = [{"sourceId": source.metadata.source_id, "overview": None, "columns": [], "observedValues": observed[source.metadata.source_id],
               "observedColumns": readings[source.metadata.source_id], "observedTimeRanges": spans[source.metadata.source_id],
               "codeMaps": maps[source.metadata.source_id]} for source in sources]
    if not tables:
        return _within_response({"drafts": drafts})
    answers = _drafted(provider, "ko" if payload.get("language") != "en" else "en", tables, observed_of={
        key: observed[source_id] for source_id, key in asked.items()})
    for draft in drafts:
        draft.update(answers.get(asked.get(draft["sourceId"]), {}))
    usage = provider.usage
    return _within_response({"drafts": drafts, "planning": {"provider": provider.provider_name, "model": provider.model, "usage": {
        "calls": usage.calls, "attempts": usage.attempts, "inputTokens": usage.input_tokens, "outputTokens": usage.output_tokens,
        "cachedInputTokens": usage.cached_input_tokens, "reasoningTokens": usage.reasoning_tokens}}})


def _drafted(provider: Any, language: str, tables: Sequence[Mapping[str, Any]], observed_of: Mapping[str, Mapping[str, list[str]]],
             may_split: bool = True) -> dict[str, dict[str, Any]]:
    """테이블 key마다 초안의 바뀔 칸(``overview``, ``columns`` 또는 ``failure``). 실패하면 테이블을 반으로 나눠 각각 한 번 더 묻는다."""
    document = {"language": language, "tables": tables}
    try:
        answer = provider.complete_json(JsonRequest(name="metadata_draft", instructions=_INSTRUCTIONS,
                                                    input_text=json.dumps(document, ensure_ascii=False, default=str), schema=_SCHEMA))
        by_key = {str(item.get("key")): item for item in answer.get("tables") or [] if isinstance(item, Mapping)}
        found: dict[str, dict[str, Any]] = {}
        for table in tables:
            item = by_key.get(table["key"])
            if item is None:
                continue
            overview = item.get("overview")
            kept = overview.strip()[:MAX_OVERVIEW] if table["wantsOverview"] and isinstance(overview, str) else ""
            found[table["key"]] = {"overview": kept or None, "columns": checked_draft(
                item, [field["name"] for field in table["fields"]], observed_of[table["key"]])}
        return found
    except Exception as error:  # noqa: BLE001 - 답이 어떻게 잘못됐든 이미 읽은 관찰을 버리지 않는다
        if may_split and len(tables) > 1:
            middle = len(tables) // 2
            return {**_drafted(provider, language, tables[:middle], observed_of, may_split=False),
                    **_drafted(provider, language, tables[middle:], observed_of, may_split=False)}
        reason = str(error) if isinstance(error, AnalysisError) else "The draft answer could not be read."
        return {table["key"]: {"failure": reason} for table in tables}


def _within_response(document: dict[str, Any]) -> dict[str, Any]:
    """데스크톱이 받는 크기 안으로 줄인 답. 넘으면 관찰을 큰 것부터 필드(코드 대응은 대응) 단위로 통째로 뺀다: 저장값과 코드 대응을
    먼저, 그래도 넘으면 시간 범위와 읽는 방식을. 남은 저장값 목록은 항상 온전하고, 빠진 필드는 값이 너무 많은 필드처럼 다뤄진다."""
    excess = _size(document) - (MAX_RESPONSE_BYTES - 1024)
    for kinds in (("observedValues", "codeMaps"), ("observedTimeRanges",), ("observedColumns",)):
        if excess <= 0:
            break
        # 큰 것부터: (크기, 초안 번호, 종류, 필드 이름이나 대응 번호)
        items = sorted(((_size(value if kind == "codeMaps" else {key: value}), number, kind, key)
                        for number, draft in enumerate(document["drafts"]) for kind in kinds
                        for key, value in (enumerate(draft[kind]) if kind == "codeMaps" else draft[kind].items())),
                       key=lambda item: item[0], reverse=True)
        dropped = set()
        for size, *place in items:
            if excess <= 0:
                break
            dropped.add(tuple(place))
            excess -= size
        for number, draft in enumerate(document["drafts"]):
            for kind in kinds:
                if kind == "codeMaps":
                    draft[kind] = [value for key, value in enumerate(draft[kind]) if (number, kind, key) not in dropped]
                else:
                    draft[kind] = {key: value for key, value in draft[kind].items() if (number, kind, key) not in dropped}
    return document


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8", errors="replace"))


def _observe(sources: list[AnalysisSource]) -> list[tuple[SourceProfile, dict[str, dict[str, str]], list[Mapping[str, Any]]]]:
    """소스마다 ``(프로필, 컬럼 읽기, 코드 대응)``. BigQuery 테이블은 질의마다 과금되고 왕복이 느리므로 테이블당 두 건으로 묶어
    (``bigquery_observation``) 여러 테이블을 동시에 읽고, 그 밖의 소스는 필드마다 확인한다."""
    from column_reading import observe_columns
    from data_profile import source_profile

    if all(engine_for({source.metadata.source_id: source}) == "bigquery" for source in sources):
        with ThreadPoolExecutor(max_workers=OBSERVATION_WORKERS) as pool:
            return list(pool.map(_observe_bigquery, sources))
    if sources and all(source.execution_kind == ExecutionKind.DOCUMENT_DATABASE for source in sources):
        # MongoDB 컬렉션: 컬렉션마다 집계 하나로 관찰한다(mongo_observation). 컬럼 읽기·코드표는 아직 없다.
        from mongo_observation import observe_collection

        with ThreadPoolExecutor(max_workers=OBSERVATION_WORKERS) as pool:
            return list(pool.map(lambda source: (observe_collection(source, MAX_OBSERVED_VALUES), {}, []), sources))
    return [(source_profile(source, AnalysisEngine(), max_listed=MAX_OBSERVED_VALUES), observe_columns(source, AnalysisEngine()),
             code_maps(source, AnalysisEngine())) for source in sources]


def _observe_bigquery(source: AnalysisSource) -> tuple[SourceProfile, dict[str, dict[str, str]], list[Mapping[str, Any]]]:
    from bigquery_observation import observe_table

    table = observe_table(source, MAX_OBSERVED_VALUES)
    names = [name for name in table.text_fields if name not in table.cut_fields][:MAX_CODE_TABLE_COLUMNS]
    whole = table.aligned and 0 < table.row_count <= MAX_CODE_TABLE_ROWS
    rows = [dict(zip(names, values)) for values in zip(*(table.sample[name] for name in names))] if whole else []
    return table.profile, stored_formats(table.sample), _code_maps_in(rows, names)


def checked_draft(answer: Mapping[str, Any], fields: list[str], stored: Mapping[str, list[str]]) -> list[Mapping[str, Any]]:
    """요청한 필드의 설명과, 필드가 저장하는 값에 대한 값 의미만 남긴다."""
    columns, seen = [], set()
    for item in answer.get("columns") or []:
        if not isinstance(item, Mapping):
            continue
        field = str(item.get("field") or "")
        if field not in fields or field in seen:
            continue
        seen.add(field)
        description = str(item.get("description") or "").strip()[:MAX_DESCRIPTION]
        meanings = []
        for entry in item.get("valueMeanings") or []:
            value = str(entry.get("value", "")).strip() if isinstance(entry, Mapping) else ""
            meaning = str(entry.get("meaning", "")).strip()[:200] if isinstance(entry, Mapping) else ""
            if value and meaning and value in stored.get(field, []) and len(meanings) < MAX_MEANINGS:
                meanings.append({"value": value, "meaning": meaning})
        rule = str(item.get("rule") or "").strip()[:MAX_RULE]
        if description or meanings or rule:
            columns.append({"fieldName": field, "description": description, "valueMeanings": meanings, **({"rule": rule} if rule else {})})
    return columns


def code_maps(source: Any, engine: Any) -> list[Mapping[str, Any]]:
    """소스가 작은 코드표(최대 MAX_CODE_TABLE_ROWS행)일 때의 ``[{from, to, values: {code: value}}]``:
    한 컬럼의 모든 값이 다른 컬럼의 값 하나를 정확히 가리키고, 모든 값이 자기 자신을 가리키지는 않는
    텍스트 컬럼 쌍(code_mappings.source_code -> standard_code). 여기서 한 번 읽고 질문은 다시 읽지 않는다."""
    from analysis_models import AnalysisOperation, AnalysisOperationType, AnalysisPlan

    texts = [item.name for item in source.metadata.fields][:MAX_CODE_TABLE_COLUMNS]
    if len(texts) < 2:
        return []
    source_id = source.metadata.source_id
    plan = AnalysisPlan(source_ids=(source_id,), operations=(AnalysisOperation(AnalysisOperationType.PROJECT, {"fields": texts}),),
                        result_limit=MAX_CODE_TABLE_ROWS)
    try:
        result = engine.execute(plan, {source_id: source})
    except AnalysisError:
        return []
    if result.truncated or not result.rows:
        return []
    rows = [{name: row.get(name) for name in texts} for row in result.rows]
    return _code_maps_in(rows, [name for name in texts if all(isinstance(row[name], str) or row[name] is None for row in rows)])


def _code_maps_in(rows: list[Mapping[str, Any]], text_columns: list[str]) -> list[Mapping[str, Any]]:
    """테이블 전체 행 ``rows``의 텍스트 컬럼 쌍 중 코드 대응인 것(``code_maps``)."""
    maps = []
    for from_field in text_columns:
        for to_field in text_columns:
            if from_field == to_field:
                continue
            lookup: dict[str, str] = {}
            functional = True
            for row in rows:
                code, value = row[from_field], row[to_field]
                if code is None or value is None:
                    continue
                if lookup.setdefault(code, value) != value:
                    functional = False
                    break
            # 값 하나로 가는 대응(모든 코드 -> "ORDER_STATUS")은 각 코드가 무엇인지가 아니라 그룹을 가리킨다.
            if (functional and MIN_CODE_VALUES <= len(lookup) <= MAX_CODE_MAP_VALUES and len(set(lookup.values())) >= MIN_CODE_VALUES
                    and any(code != value for code, value in lookup.items())):
                maps.append({"from": from_field, "to": to_field, "values": dict(sorted(lookup.items()))})
    return maps[:MAX_CODE_MAPS]


def _stored_values(values: list[str]) -> dict[str, Any]:
    """모델에게 보이는 저장값: 앞의 MAX_SENT_VALUES개, 더 있으면 전체 개수."""
    shown: dict[str, Any] = {"storedValues": values[:MAX_SENT_VALUES]}
    if len(values) > MAX_SENT_VALUES:
        shown["storedValueCount"] = len(values)
    return shown
