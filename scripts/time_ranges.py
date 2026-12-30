"""로컬 파일 각 시간 필드의 가장 이른 값과 늦은 값. 연결·새로고침 때 관찰해(``data_profile`` → ``metadata_draft``) 메타데이터에
저장하고, planner 카탈로그는 그 저장값을 읽는다(질문마다 probe하지 않는다).

상대 시간 표현("최근", "이번 달")은 파일이든 데이터베이스든 요청의 기준 시각으로 읽는다(sql_periods). 이 범위는
데이터가 어느 기간을 덮는지 알려 주는 정보일 뿐이며, 사용자가 "데이터 마지막 날 기준"이라고 말할 때 그 날짜를 찾는 데 쓰인다. 파일마다 읽기 전용 DuckDB 질의 하나가 타입이 선언되지 않았거나,
텍스트이거나(JSON 문서는 날짜를 문자열로 둔다), 날짜/시간 타입인 모든 필드를 검사한다: 비어 있지 않은
모든 값이 timestamp로 읽힐 때만 시간 필드로 본다. 사용자가 정한 의미가 우선한다: 시간이 아닌 의미 타입
(식별자, 범주 등)으로 표시된 필드는 값이 아무리 날짜처럼 보여도 시간으로 읽지 않는다. 이 모듈을 떠나는
것은 두 경계값뿐이고 행은 떠나지 않는다. 데이터베이스는 probe하지 않는다(상대 시간은 오늘을 기준으로 읽고,
질문마다 전체를 훑으면 비싸다). 실패하거나 시간이 초과된 probe는 아무것도 더하지 않을 뿐이다.
"""

from __future__ import annotations

import datetime
import threading
from typing import Any, Mapping

import duckdb

from analysis_contracts import SemanticType
from analysis_models import AnalysisError, AnalysisOperation, AnalysisOperationType, AnalysisPlan, AnalysisSource, ExecutionKind
from analysis_registry import DuckDbResourcePolicy
from query_safety import ExecutionGuard
from sql_compiler import _SqlCompiler, _quote_identifier

MAX_PROBED_FIELDS = 40
PROBE_TIMEOUT_SECONDS = 20.0
# DuckDB가 일반 테이블로 읽는 파일 형식(이벤트·접근 로그는 자기 시간 형식을 유지한다).
_TABLE_FORMATS = {"CSV", "DELIMITED", "TSV", "JSON", "JSONL", "JSON_LINES", "PARQUET"}
_TEMPORAL_TYPE_WORDS = ("DATE", "TIME")
_TEXT_TYPES = {"STRING", "TEXT", "VARCHAR"}
_TIME_SEMANTICS = {SemanticType.EVENT_TIME, SemanticType.DATE}


def local_time_ranges(source: AnalysisSource, policy: DuckDbResourcePolicy | None = None) -> dict[str, tuple[str, str]]:
    """로컬 테이블 파일의 ``{field: (earliest, latest)}``. 다른 소스이거나 실패하면 비어 있다."""
    if source.execution_kind != ExecutionKind.LOCAL_FILE or not source.location:
        return {}
    if (source.format_hint or source.metadata.format).upper() not in _TABLE_FORMATS:
        return {}
    not_times = {item.field_name for item in source.metadata.column_metadata
                 if item.semantic_type is not None and item.semantic_type not in _TIME_SEMANTICS and not item.is_stale}
    fields = [field.name for field in source.metadata.fields
              if _may_hold_times(field.data_type) and field.name not in not_times][:MAX_PROBED_FIELDS]
    if not fields:
        return {}
    try:
        statement, parameters = _probe_statement(source, fields)
        ExecutionGuard().validate_compiled_sql(statement)
        row = _run(statement, parameters, policy or DuckDbResourcePolicy())
    except (AnalysisError, duckdb.Error, MemoryError, OSError):
        return {}
    ranges: dict[str, tuple[str, str]] = {}
    for index, field in enumerate(fields):
        present, readable, earliest, latest = row[index * 4:index * 4 + 4]
        if present and readable == present and earliest is not None and latest is not None:
            ranges[field] = (_bound(earliest), _bound(latest))
    return ranges


def _may_hold_times(data_type: str) -> bool:
    upper = (data_type or "").upper()
    return upper in {"", "UNKNOWN"} | _TEXT_TYPES or any(word in upper for word in _TEMPORAL_TYPE_WORDS)


def _probe_statement(source: AnalysisSource, fields: list[str]) -> tuple[str, list[Any]]:
    source_id = source.metadata.source_id
    # 컴파일러가 분석과 같은 읽기 전용 소스 표현과 parameter를 준다.
    plan = AnalysisPlan(source_ids=(source_id,), operations=(AnalysisOperation(AnalysisOperationType.PROJECT, {"fields": fields}),))
    compiler = _SqlCompiler(plan, {source_id: source}, dialect="duckdb")
    measures = []
    for field in fields:
        column = _quote_identifier(field)
        stamp = f"TRY_CAST(CAST({column} AS VARCHAR) AS TIMESTAMP)"
        measures.append(f"COUNT(NULLIF(TRIM(CAST({column} AS VARCHAR)), '')), COUNT({stamp}), MIN({stamp}), MAX({stamp})")
    statement = f"WITH {', '.join(compiler._source_ctes())} SELECT {', '.join(measures)} FROM {_quote_identifier(source_id)}"
    return statement, []


def _run(statement: str, parameters: list[Any], policy: DuckDbResourcePolicy) -> tuple[Any, ...]:
    connection = duckdb.connect(database=":memory:")
    timeout = min(policy.execution_timeout_seconds or PROBE_TIMEOUT_SECONDS, PROBE_TIMEOUT_SECONDS)
    timer = threading.Timer(timeout, connection.interrupt)
    try:
        if policy.memory_limit is not None:
            connection.execute("SET memory_limit = ?", [policy.memory_limit])
        timer.start()
        row = connection.execute(statement, parameters).fetchone()
    finally:
        timer.cancel()
        connection.close()
    if row is None:
        raise AnalysisError("The time range probe returned no row.")
    return tuple(row)


def _bound(value: Any) -> str:
    """경계값이 자정이면 날짜, 아니면 초까지의 날짜와 시간."""
    if isinstance(value, datetime.datetime):
        if value.time() == datetime.time(0, 0):
            return value.date().isoformat()
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)
