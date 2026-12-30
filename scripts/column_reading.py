"""데이터를 연결할 때 한 번 관찰하는, 소스 컬럼이 읽히는 방식(``draft-metadata`` 명령).

누구도 이것을 손으로 설정할 필요가 없어야 하며, 모든 소스 종류에 공통이다. 소스가 타입을 선언하지 않는
컬럼(CSV 파일)은 파일 reader가 타입을 준다. 모든 소스에서 제한된 표본 행이 타입만으로는 숨겨지는
저장 형식을 보여 준다: YYYYMMDD 숫자로 둔 날짜, 텍스트로 쓴 날짜나 숫자.
값에서 읽을 수 있는 것만, 표본의 모든 값이 일치할 때만 알린다. 판단할 수 없는 컬럼은
항목이 없다. 결과는 메타데이터(타입, 형식 이름)이지 값이 아니며, 질문은 읽기만 한다.
원격 소스와 planner에게 숨긴 필드는 표본을 보지 않는다. 질의마다 과금되는 BigQuery는 표본을 ``bigquery_observation``이
다른 관찰과 묶어 읽고, 여기서는 그 값의 형식만 판단한다(``stored_formats``).
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Mapping, Sequence

from analysis_models import AnalysisError, AnalysisOperation, AnalysisOperationType, AnalysisPlan, AnalysisSource, ExecutionKind

MAX_SAMPLED_ROWS = 500
# 이보다 값이 적으면 말할 만한 패턴이 없다.
MIN_SAMPLED_VALUES = 3
MIN_YEAR, MAX_YEAR = 1900, 2100
_DATE_TEXT = {"YYYY.MM.DD": re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})\.?$"), "YYYY/MM/DD": re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$")}
_COMPACT_DATE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_GROUPED_NUMBER = re.compile(r"^-?\d{1,3}(,\d{3})+(\.\d+)?$")
_PLAIN_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")
_UNDECLARED = {"", "UNKNOWN"}


def observe_columns(source: AnalysisSource, engine: Any) -> dict[str, dict[str, str]]:
    """무언가를 읽어 낼 수 있었던 필드의 ``{field: {"type"?, "storedAs"?}}``."""
    if source.execution_kind == ExecutionKind.REMOTE:
        return {}
    declared = {field.name: field.data_type for field in source.metadata.fields}
    types = _file_types(source) if any(kind.upper() in _UNDECLARED for kind in declared.values()) else {}
    observed: dict[str, dict[str, str]] = {name: {"type": kind} for name, kind in types.items() if name in declared and declared[name].upper() in _UNDECLARED}
    for name, reading in stored_formats(_sample(source, engine, list(declared))).items():
        observed.setdefault(name, {}).update(reading)
    return observed


def stored_formats(sample: Mapping[str, Sequence[Any]]) -> dict[str, dict[str, str]]:
    """표본 값에서 저장 형식을 읽어 낼 수 있었던 필드의 ``{field: {"storedAs"}}``."""
    formats = {name: storage_format(values) for name, values in sample.items()}
    return {name: {"storedAs": stored_as} for name, stored_as in formats.items() if stored_as}


def with_read_types(source: AnalysisSource) -> AnalysisSource:
    """관찰(``observe_columns``) 전의 로컬 파일 소스: 타입을 선언하지 않은 필드(UNKNOWN)를 파일 reader가 보는 타입으로 채운다.
    CSV는 감지할 때 타입이 없고 연결 직후의 관찰이 끝나야 타입이 생긴다. 그 전에 질문해도 날짜 컬럼이 날짜로 읽혀야
    기간 조건과 기록이 맞다(계획 W6). 이미 타입이 있는 필드와 다른 소스는 그대로 둔다. 읽을 수 없으면 그대로다."""
    from dataclasses import replace

    if source.execution_kind not in {ExecutionKind.LOCAL_FILE, ExecutionKind.EVENT_LOG}:
        return source
    if not any(field.data_type.upper() in _UNDECLARED for field in source.metadata.fields):
        return source
    types = _file_types(source)
    if not types:
        return source
    fields = tuple(replace(field, data_type=types[field.name]) if field.data_type.upper() in _UNDECLARED and field.name in types else field
                   for field in source.metadata.fields)
    return replace(source, metadata=replace(source.metadata, fields=fields))


def storage_format(values: Sequence[Any]) -> str | None:
    """컬럼의 모든 값이 쓰인 형식이 타입이 말하는 것보다 많을 때 그 형식, 아니면 None."""
    present = [value for value in values if value is not None and value != ""]
    if len(present) < MIN_SAMPLED_VALUES or any(isinstance(value, (bool, float, datetime.date)) for value in present):
        return None
    texts = [str(value).strip() for value in present]
    if all(_is_compact_date(text) for text in texts) and len(set(texts)) > 1:
        return "YYYYMMDD"
    formats = {_date_text_format(text) for text in texts}
    if None not in formats:
        return ", ".join(sorted(formats))
    if all(_GROUPED_NUMBER.match(text) or _PLAIN_NUMBER.match(text) for text in texts) and any(_GROUPED_NUMBER.match(text) for text in texts):
        return "number with thousands commas"
    return None


def _is_compact_date(text: str) -> bool:
    match = _COMPACT_DATE.match(text)
    return bool(match) and _valid_date(*match.groups())


def _date_text_format(text: str) -> str | None:
    for name, pattern in _DATE_TEXT.items():
        match = pattern.match(text)
        if match and _valid_date(*match.groups()):
            return name
    return None


def _valid_date(year: str, month: str, day: str) -> bool:
    if not MIN_YEAR <= int(year) <= MAX_YEAR:
        return False
    try:
        datetime.date(int(year), int(month), int(day))
    except ValueError:
        return False
    return True


def _file_types(source: AnalysisSource) -> dict[str, str]:
    """로컬 파일의 reader가 보는 컬럼 타입. 다른 소스이거나 읽을 수 없으면 비어 있다."""
    import duckdb

    from sql_compiler import duckdb_file_reader

    reader = duckdb_file_reader(source) if source.execution_kind in {ExecutionKind.LOCAL_FILE, ExecutionKind.EVENT_LOG} else None
    if reader is None:
        return {}
    connection = duckdb.connect()
    try:
        return {str(row[0]): str(row[1]) for row in connection.execute(f"DESCRIBE SELECT * FROM {reader}").fetchall()}
    except duckdb.Error:
        return {}
    finally:
        connection.close()


def _sample(source: AnalysisSource, engine: Any, fields: Sequence[str]) -> Mapping[str, list[Any]]:
    """각 필드의 앞 행 값. 읽을 수 없으면 비어 있다."""
    if not fields:
        return {}
    operation = AnalysisOperation(AnalysisOperationType.PROJECT, {"fields": list(fields)})
    try:
        result = engine.execute(AnalysisPlan((source.metadata.source_id,), (operation,), MAX_SAMPLED_ROWS), {source.metadata.source_id: source})
    except AnalysisError:
        return {}
    return {name: [row.get(name) for row in result.rows] for name in fields}
