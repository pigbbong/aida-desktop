"""planner 카탈로그와 메타데이터 초안에 쓰는, 소스의 제한된 데이터 프로필.

planner는 행이 아니라 메타데이터를 보므로 저장 코드를 추측하거나(데이터는 "paid"인데 "completed")
상태 필드에 문서화된 값이 없으면 포기한다. 이 모듈은 짧은 읽기 전용 확인으로 알 수 있는 것을 더한다:
값 종류가 적은 텍스트 필드의 모든 저장값(행 수와 함께), 숫자 필드의 최솟값과 최댓값,
시간 필드의 시간 범위.

- 로컬 테이블 파일: 값 개수와 숫자 범위에 DuckDB 문장 하나, 값에 하나
  (시간 범위는 ``time_ranges.local_time_ranges``에서 온다).
- capability에 ``group_by``나 ``aggregate``가 있는 그 밖의 모든 소스(지금은 데이터베이스,
  나중에는 문서 저장소나 다른 adapter)는 그 연산으로 일반 guard 실행기를 거쳐 probe하며,
  소스당 최대 ``MAX_PROBES``번이다. 여기서 SQL이나 DBMS에 의존하는 것은 없다.
  값이 많은 텍스트 필드는 최솟값과 최댓값이 timestamp로 읽히고 비어 있지 않은 모든 값이
  소스 자신의 ``timeseries`` 연도 버킷에 들어가면 시간 필드로 본다(SQLite처럼 날짜를 텍스트로 저장한 경우).
  분석이 그것을 버킷으로 묶을 때와 같은 규칙이다.
- 나열하지 않는 것: 의미 타입이 식별자, 개인 정보, 자유 텍스트인 필드, ``MAX_VALUE_CHARACTERS``보다
  길거나 출력할 수 없는 값. 원격 소스는 probe하지 않는다. 질의마다 과금되는 BigQuery 테이블은 필드마다 probe하지 않고
  ``bigquery_observation``이 질의 두 건으로 같은 프로필을 만든다.

실패하거나 시간이 초과된 probe는 그 필드만 빠지며, 프로필 작성이 분석을 실패시키지 않는다.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any, Mapping

import duckdb

from analysis_models import AnalysisError, AnalysisOperation, AnalysisOperationType, AnalysisPlan, AnalysisSource, ExecutionKind
from query_safety import ExecutionGuard
from sql_compiler import _SqlCompiler, _quote_identifier
import threading

import time_ranges
from time_ranges import _TABLE_FORMATS, MAX_PROBED_FIELDS, PROBE_TIMEOUT_SECONDS, _bound, _run

# 이보다 긴 값은 저장값으로 나열하지 않는다.
MAX_VALUE_CHARACTERS = 80
# 고유값이 이 수 이하인 필드는 모든 값을 나열한다.
MAX_LISTED_VALUES = 20
# 검사를 끝내기 위해 텍스트 시간 필드가 걸칠 수 있는 연수(연도 버킷당 하나).
MAX_YEAR_BUCKETS = 500
MAX_PROBES = 14
_TEXT_TYPE_WORDS = ("CHAR", "TEXT", "STRING", "VARCHAR", "UNKNOWN")
_NUMERIC_TYPE_WORDS = ("INT", "DOUBLE", "FLOAT", "DECIMAL", "NUMERIC", "NUMBER", "REAL", "MONEY")
_TIME_TYPE_WORDS = ("DATE", "TIME")


@dataclass(frozen=True)
class SourceProfile:
    """카탈로그가 소스 하나의 데이터에 대해 보여 주는 것(행 없음)."""

    # (field, ((저장값, 행 수), ...)): 값 종류가 적은 필드의 모든 값, 빈도 높은 순.
    stored_values: tuple[tuple[str, tuple[tuple[str, int], ...]], ...] = ()
    # 숫자 필드의 (field, 최솟값, 최댓값).
    numeric_ranges: tuple[tuple[str, float | int, float | int], ...] = ()
    # 시간 필드의 (field, 가장 이른 값, 가장 늦은 값).
    time_ranges: tuple[tuple[str, str, str], ...] = ()


def source_profile(source: AnalysisSource, engine: Any, max_listed: int = MAX_LISTED_VALUES) -> SourceProfile:
    """소스 하나의 프로필. probe할 수 없는 소스는 비어 있다. 값이 ``max_listed`` 이하인 텍스트 필드는
    모든 값을 나열한다(연결 시 초안은 분석에 필요한 것보다 많이 관찰한다)."""
    if source.execution_kind == ExecutionKind.REMOTE:
        return SourceProfile()
    if source.execution_kind == ExecutionKind.LOCAL_FILE and (source.format_hint or source.metadata.format).upper() in _TABLE_FORMATS:
        return _file_profile(source, engine, max_listed)
    capabilities = {item.upper() for item in source.metadata.capabilities}
    if capabilities & {"GROUP_BY", "AGGREGATE"}:
        return _probed_profile(source, engine, capabilities, max_listed)
    return SourceProfile()


def _listable(value: Any) -> str | None:
    if value is None or isinstance(value, (bytes, bytearray)):
        return None
    text = value if isinstance(value, str) else str(value)
    return text if 0 < len(text) <= MAX_VALUE_CHARACTERS and text.isprintable() else None


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
    return int(value) if float(value).is_integer() else float(value)


# ---- 로컬 파일 ----------------------------------------------------------------------------


def _file_profile(source: AnalysisSource, engine: Any, max_listed: int = MAX_LISTED_VALUES) -> SourceProfile:
    if not source.location:
        return SourceProfile()
    policy = engine.duckdb_policy
    times = time_ranges.local_time_ranges(source, policy)
    fields = [field.name for field in source.metadata.fields if field.name not in times][:MAX_PROBED_FIELDS]
    if not fields:
        return SourceProfile(time_ranges=tuple((field, *bounds) for field, bounds in times.items()))
    try:
        stats = _file_stats(source, fields, policy)
    except (AnalysisError, duckdb.Error, MemoryError, OSError):
        stats = {}
    numeric = [(field, *stats[field][2:]) for field in fields if field in stats and stats[field][1] == "NUMBER"]
    few = [field for field in fields if field in stats and stats[field][1] == "TEXT" and stats[field][0] <= max_listed]
    values: dict[str, list[tuple[str, int]]] = {}
    if few:
        try:
            values = _file_values(source, few, policy, max_listed)
        except (AnalysisError, duckdb.Error, MemoryError, OSError):
            values = {}
    return SourceProfile(
        stored_values=tuple((field, tuple(values[field])) for field in few if values.get(field)),
        numeric_ranges=tuple(numeric),
        time_ranges=tuple((field, *bounds) for field, bounds in times.items()),
    )


def _source_cte(source: AnalysisSource, fields: list[str]) -> tuple[str, list[Any]]:
    source_id = source.metadata.source_id
    # 컴파일러가 분석과 같은 읽기 전용 소스 표현을 준다(경로는 literal이라 parameter가 없다).
    plan = AnalysisPlan(source_ids=(source_id,), operations=(AnalysisOperation(AnalysisOperationType.PROJECT, {"fields": fields}),))
    compiler = _SqlCompiler(plan, {source_id: source}, dialect="duckdb")
    return f"WITH {', '.join(compiler._source_ctes())}", []


def _file_stats(source: AnalysisSource, fields: list[str], policy: Any) -> dict[str, tuple[int, str, Any, Any]]:
    """문장 하나에서 얻는 ``{field: (고유값 수, "NUMBER" | "TEXT", min, max)}``."""
    prefix, parameters = _source_cte(source, fields)
    measures = []
    for field in fields:
        stored = f"CAST({_quote_identifier(field)} AS VARCHAR)"
        text = f"NULLIF(TRIM({stored}), '')"
        number = f"TRY_CAST({text} AS DOUBLE)"
        # 저장된 그대로의 고유값: "paid"와 " paid "는 필터가 구분하는 두 값이다.
        measures.append(f"COUNT({text}), COUNT(DISTINCT CASE WHEN {text} IS NOT NULL THEN {stored} END), COUNT({number}), MIN({number}), MAX({number})")
    statement = f"{prefix} SELECT {', '.join(measures)} FROM {_quote_identifier(source.metadata.source_id)}"
    ExecutionGuard().validate_compiled_sql(statement)
    row = _run(statement, parameters, policy)
    stats: dict[str, tuple[int, str, Any, Any]] = {}
    for index, field in enumerate(fields):
        present, distinct, numbers, low, high = row[index * 5:index * 5 + 5]
        if not present:
            continue
        if numbers == present:
            stats[field] = (int(distinct), "NUMBER", _number(low), _number(high))
        else:
            stats[field] = (int(distinct), "TEXT", None, None)
    return stats


def _file_values(source: AnalysisSource, fields: list[str], policy: Any, max_listed: int = MAX_LISTED_VALUES) -> dict[str, list[tuple[str, int]]]:
    """문장 하나에서 얻는, 값 종류가 적은 각 필드의 모든 값과 행 수."""
    prefix, parameters = _source_cte(source, fields)
    table = _quote_identifier(source.metadata.source_id)
    parts = []
    for index, field in enumerate(fields):
        stored = f"CAST({_quote_identifier(field)} AS VARCHAR)"
        parts.append(f"SELECT {index} AS field_index, {stored} AS stored, COUNT(*) AS n FROM {table} WHERE NULLIF(TRIM({stored}), '') IS NOT NULL GROUP BY 2")
    statement = f"{prefix} SELECT field_index, stored, n FROM ({' UNION ALL '.join(parts)}) AS profile_values"
    ExecutionGuard().validate_compiled_sql(statement)
    connection = duckdb.connect(database=":memory:")
    timer = threading.Timer(min(policy.execution_timeout_seconds or PROBE_TIMEOUT_SECONDS, PROBE_TIMEOUT_SECONDS), connection.interrupt)
    try:
        if policy.memory_limit is not None:
            connection.execute("SET memory_limit = ?", [policy.memory_limit])
        timer.start()
        rows = connection.execute(statement, parameters).fetchmany(max_listed * len(fields) + 1)
    finally:
        timer.cancel()
        connection.close()
    values: dict[str, list[tuple[str, int]]] = {}
    for field_index, stored, count in rows:
        text = _listable(stored)
        if text is not None:
            values.setdefault(fields[int(field_index)], []).append((text, int(count)))
    return {field: _ordered(items) for field, items in values.items() if len(items) <= max_listed}


def _ordered(items: list[tuple[str, int]]) -> list[tuple[str, int]]:
    return sorted(items, key=lambda item: (-item[1], item[0]))


# ---- 그 밖의 소스, guard 실행기를 거쳐 ---------------------------------------------


def _probed_profile(source: AnalysisSource, engine: Any, capabilities: set[str], max_listed: int = MAX_LISTED_VALUES) -> SourceProfile:
    probes = _ProbeBudget(engine, source)
    stored: list[tuple[str, tuple[tuple[str, int], ...]]] = []
    numeric: list[tuple[str, float | int, float | int]] = []
    times: list[tuple[str, str, str]] = []
    fields = list(source.metadata.fields)
    # planner에게는 저장값이 가장 중요하므로 먼저 probe하고, 이어서 시간과 숫자 범위를 본다.
    for field in fields if "GROUP_BY" in capabilities else ():
        if _has(field.data_type, _TEXT_TYPE_WORDS) or not field.data_type:
            values = probes.values(field.name, max_listed)
            if values:
                stored.append((field.name, tuple(values)))
    for field in fields if "AGGREGATE" in capabilities else ():
        if _has(field.data_type, _TIME_TYPE_WORDS):
            low, high = probes.bounds(field.name)
            if low is not None and high is not None:
                times.append((field.name, _bound(low), _bound(high)))
    if {"AGGREGATE", "TIMESERIES", "FILTER"} <= capabilities:
        known = {name for name, _, _ in times} | {name for name, _ in stored}
        for field in fields:
            if field.name not in known and (_has(field.data_type, _TEXT_TYPE_WORDS) or not field.data_type):
                span = probes.text_time_bounds(field.name)
                if span is not None:
                    times.append((field.name, *span))
    for field in fields if "AGGREGATE" in capabilities else ():
        if _has(field.data_type, _NUMERIC_TYPE_WORDS) and not _has(field.data_type, _TIME_TYPE_WORDS):
            low, high = (_number(bound) for bound in probes.bounds(field.name))
            if low is not None and high is not None:
                numeric.append((field.name, low, high))
    return SourceProfile(tuple(stored), tuple(numeric), tuple(times))


def _text_moment(value: Any) -> datetime.datetime | None:
    """텍스트로 저장된 ISO 날짜나 날짜-시간, 아니면 None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        return None


def _has(data_type: str, words: tuple[str, ...]) -> bool:
    upper = (data_type or "").upper()
    return any(word in upper for word in words)


class _ProbeBudget:
    """소스 하나에 대한 guard 실행기 probe, 최대 ``MAX_PROBES``번."""

    def __init__(self, engine: Any, source: AnalysisSource) -> None:
        self.engine = engine
        self.source = source
        self.left = MAX_PROBES

    def _rows(self, operations: tuple[AnalysisOperation, ...], limit: int) -> list[Mapping[str, Any]] | None:
        if self.left <= 0:
            return None
        self.left -= 1
        source_id = self.source.metadata.source_id
        plan = AnalysisPlan(source_ids=(source_id,), operations=operations, result_limit=limit)
        scoped = {source_id: self.source}
        try:
            self.engine.guard.validate(plan, scoped, self.engine.capabilities)
            result = self.engine.execute(plan, scoped)
        except AnalysisError:
            return None
        return None if result.truncated else list(result.rows)

    def bounds(self, field: str) -> tuple[Any, Any]:
        found = []
        for function in ("min", "max"):
            rows = self._rows((AnalysisOperation(AnalysisOperationType.AGGREGATE, {"field": field, "function": function, "as": "bound"}),), 1)
            found.append(rows[0].get("bound") if rows else None)
        return found[0], found[1]

    def text_time_bounds(self, field: str) -> tuple[str, str] | None:
        """비어 있지 않은 모든 값이 날짜나 시간인 텍스트 필드의 범위, 아니면 None."""
        low, high = self.bounds(field)
        start, end = _text_moment(low), _text_moment(high)
        if start is None or end is None:
            return None
        rows = self._rows((
            AnalysisOperation(AnalysisOperationType.FILTER, {"field": field, "operator": "ne", "value": ""}),
            AnalysisOperation(AnalysisOperationType.TIMESERIES, {"fields": [field], "bucket": "year"}),
        ), MAX_YEAR_BUCKETS)
        if not rows or any(row.get(field) is None for row in rows):
            return None
        return _bound(start), _bound(end)

    def values(self, field: str, limit: int = MAX_LISTED_VALUES) -> list[tuple[str, int]] | None:
        # 잘린 결과(``limit``보다 많은 값)는 아무것도 나열하지 않는다.
        rows = self._rows((AnalysisOperation(AnalysisOperationType.GROUP_BY, {"fields": [field]}),), limit)
        if rows is None:
            return None
        listed = [(text, int(row.get("count") or 0)) for row in rows if (text := _listable(row.get(field))) is not None]
        return _ordered(listed) or None
