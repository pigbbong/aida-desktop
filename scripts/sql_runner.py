"""모델이 쓴 읽기 전용 질의(``sql`` 계획 연산)를 요청 자신의 엔진에서 실행한다.

- 로컬 파일(CSV, TSV, JSON/JSONL, Parquet): 메모리의 DuckDB, ``table_names``로 이름 붙인 파일당 view 하나.
- SQLite 파일 하나: 그 파일 자체를 읽기 전용(``mode=ro``)으로 연다.
- PostgreSQL / MySQL / MariaDB 연결 하나: 읽기 전용 세션(``direct_database``). 계정에 쓰기 권한이 있어도 서버가 쓰기를 거부한다.
- SQL Server 연결 하나: 세션을 읽기 전용으로 만들 수 없으므로(read-only intent는 라우팅만 한다) 모든 질의를 commit하지
  않는 transaction 안에서 돌리고 끝나면 rollback한다. 계정이 쓸 수 있으면 답에 읽기 전용 계정을 권하는 안내를 남긴다(sidecar).
- ODBC DSN 하나(연결할 때 사용자가 고르고 드라이버로 확인한 DBMS): 그 DBMS의 위 방식 그대로(``_fetch_odbc``).
직접 연결은 모든 소스의 연결 설정이 같을 때만 한 엔진이다. 데스크톱은 같은 데이터베이스(provider·host·port·database)의 테이블을
연결 하나로 묶으므로(계정·TLS를 바꿔 다시 연결하면 그 연결의 설정이 바뀐다), 소스 순서로 설정을 고르는 일은 없다. 그 밖의 조합
(데이터베이스와 섞인 파일, 여러 데이터베이스, 묶이지 않은 예전 연결, DBMS를 모르는 ODBC)은 엔진이 없다: 모델이 연결된 질문은 이유를
말하고 끝난다(``sidecar._configured_planning_model``).

모든 문장은 먼저 ``sql_guard``가 검사하고 시간 한도 안에서 실행하며, 결과는 최대 한 페이지만 유지한다.
DuckDB는 연결 자체도 그 요청의 소스 파일만 열게 제한하고(``lock_duckdb_to_sources``), 질의가 도는 동안 소스 파일에
아무도 쓸 수 없게 운영체제에서 막는다(``_write_protected``).
질의 자체 외에도 이 모듈은 결과 검사의 작은 질문(값이 존재하는지, 키가 반복되는지)에 답한다.
"""

from __future__ import annotations

import contextlib
import datetime
import decimal
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from dataclasses import replace
from typing import Any, Iterator, Mapping, Sequence

from analysis_limits import MAX_ANSWER_ROWS, MAX_RESULT_ROWS
from analysis_models import (
    AnalysisCoverage, AnalysisError, AnalysisOperationType, AnalysisPlan, AnalysisResult, AnalysisSource, ExecutionKind,
    AnalysisTimeLimitError, SourceConnectionError,
)
from sql_compiler import duckdb_file_reader
from sql_guard import check_read_only
from user_time import user_now

# 모델이 쓴 질의는 부주의할 수 있다(cross join). 이보다 오래 돌지 않는다.
MODEL_SQL_TIMEOUT_SECONDS = 60.0
# planner가 선언한 결과 형태 -> 답 문장과 차트가 그것을 읽는 연산.
SHAPE_OPERATIONS = {
    "value": AnalysisOperationType.AGGREGATE,
    "ranking": AnalysisOperationType.RANK,
    "list": AnalysisOperationType.GROUP_BY,
    "timeseries": AnalysisOperationType.TIMESERIES,
}
_FILE_KINDS = {ExecutionKind.LOCAL_FILE, ExecutionKind.EVENT_LOG}
# AIDA가 세션을 읽기 전용으로 여는 데이터베이스. 그래서 계정 권한과 상관없이 쓰기는 서버에서 실패한다.
# BigQuery에는 읽기 전용 세션이 없지만 질의마다 dry run으로 SELECT인지 확인한 뒤에만 실행한다(bigquery_source).
READ_ONLY_DATABASES = {"postgresql", "mysql", "mariadb", "bigquery"}
# 모델이 쓴 질의를 실행할 수 있는 데이터베이스(SQL Server는 rollback되는 transaction으로).
SQL_DATABASES = READ_ONLY_DATABASES | {"sqlserver"}


def engine_for(sources: Mapping[str, AnalysisSource]) -> str | None:
    """``duckdb``, ``sqlite``, 데이터베이스 dialect, 또는 소스들이 한 엔진을 함께 쓰지 않으면 None."""
    if not sources:
        return None
    kinds = {source.execution_kind for source in sources.values()}
    if kinds <= _FILE_KINDS and all(duckdb_file_reader(source) for source in sources.values()):
        return "duckdb"
    if kinds == {ExecutionKind.QUERYABLE} and len({os.path.normcase(str(s.location)) for s in sources.values()}) == 1:
        return "sqlite"
    if kinds == {ExecutionKind.DIRECT_DATABASE}:
        from direct_database import validate_direct_database_config

        configs = {repr(sorted((source.database_config or {}).items())) for source in sources.values()}
        if len(configs) == 1:
            first = next(iter(sources.values()))
            try:
                engine = validate_direct_database_config(first.dialect, first.database_config).provider.value.lower()
            except (AnalysisError, ValueError, TypeError):
                return None
            return engine if engine in SQL_DATABASES else None
    if kinds == {ExecutionKind.ODBC}:
        # 연결할 때 사용자가 고르고 드라이버가 알려 준 이름으로 확인한 DBMS(데스크톱의 dialect). 모르면 엔진이 없다.
        dsns = {str(source.dsn or "") for source in sources.values()}
        dialects = {str(source.dialect or "").lower() for source in sources.values()}
        if len(dsns) == 1 and "" not in dsns and len(dialects) == 1 and next(iter(dialects)) in SQL_DATABASES:
            return next(iter(dialects))
    return None


# 이 프로세스에서 연결과 테이블별로 한 SQL Server 쓰기 검사의 답(질문당 검사 한 번).
_SQLSERVER_READ_ONLY: dict[str, bool | None] = {}


def sqlserver_reads_only(sources: Mapping[str, AnalysisSource]) -> bool | None:
    """소스의 SQL Server 계정이 쓸 수 없으면 True, 쓸 수 있으면 False, 검사할 수 없었으면 None. 질의는 어느 경우든
    검사(``sql_guard``)를 거쳐 rollback되는 transaction 안에서 돈다. False면 답에 읽기 전용 계정을 권하는 안내를 붙인다
    (``sidecar._sqlserver_write_note``)."""
    from direct_database import sqlserver_write_access, validate_direct_database_config

    first = next(iter(sources.values()))
    tables = sorted(table_names(sources).values())
    key = repr((sorted((first.database_config or {}).items()), tables))
    if key not in _SQLSERVER_READ_ONLY:
        try:
            config = validate_direct_database_config(first.dialect, first.database_config)
            _SQLSERVER_READ_ONLY[key] = None if first.database_password is None else not sqlserver_write_access(config, first.database_password, tables)
        except AnalysisError:
            _SQLSERVER_READ_ONLY[key] = None
    return _SQLSERVER_READ_ONLY[key]


def table_names(sources: Mapping[str, AnalysisSource]) -> dict[str, str]:
    """각 소스가 질의에서 갖는 이름: 파일의 view 이름, 또는 데이터베이스 테이블(schema 한정)."""
    names: dict[str, str] = {}
    for source_id, source in sources.items():
        if source.execution_kind in _FILE_KINDS:
            stem = re.sub(r"\W+", "_", os.path.splitext(os.path.basename(str(source.location or source_id)))[0]).strip("_").lower() or "source"
            stem = stem if not stem[0].isdigit() else f"t_{stem}"
            name, number = stem, 2
            while name in names.values():
                name, number = f"{stem}_{number}", number + 1
            names[source_id] = name
        else:
            relational = source.metadata.relational_metadata
            schema = relational.schema if relational and source.execution_kind in {ExecutionKind.DIRECT_DATABASE, ExecutionKind.ODBC} else ""
            names[source_id] = ".".join(part for part in (schema, source.table or (relational.table if relational else "")) if part)
    return names


def execute(plan: AnalysisPlan, sources: Mapping[str, AnalysisSource], page: int, include_row_count: bool) -> AnalysisResult:
    """유일한 연산이 ``sql``인 계획을 실행하고 결과의 한 페이지를 돌려준다."""
    operation = plan.operations[0]
    statement = str(operation.parameters.get("statement", ""))
    engine = str(operation.parameters.get("engine", ""))
    scoped = {source_id: sources[source_id] for source_id in plan.source_ids if source_id in sources}
    if engine_for(scoped) != engine:
        raise AnalysisError("The query's engine does not match its sources.")
    names = table_names(scoped)
    check_read_only(statement, engine, names.values())
    started = time.monotonic()
    skip = page * plan.result_limit
    # 첫 페이지는 답과 차트를 위해 결과 전체(최대 MAX_ANSWER_ROWS)도 읽는다. 뒤 페이지는
    # 자기 행까지만 읽는다.
    wanted = MAX_ANSWER_ROWS + 1 if page == 0 else skip + plan.result_limit + 1
    columns, records, more = _fetch(engine, scoped, statement, (), wanted)
    visible = records[skip:skip + plan.result_limit]
    row_count = len(records) if include_row_count and not more else 0
    if include_row_count and more:
        row_count = _count(engine, scoped, statement)
    from analysis_engine import _rows_from_records

    shape = SHAPE_OPERATIONS.get(str(operation.parameters.get("shape", "")), AnalysisOperationType.GROUP_BY)
    # 값은 DB가 준 그대로다. 월로 자른 날짜가 "3월"로 보이는 것은 표시가 결과 의미(result_meanings)로 정한다.
    rows = _rows_from_records(columns, visible)
    complete = _rows_from_records(columns, records[:MAX_ANSWER_ROWS]) if page == 0 else None
    return AnalysisResult(
        source_ids=plan.source_ids, executor=f"sql-{engine}", columns=tuple(columns), rows=rows,
        row_limit=plan.result_limit, truncated=len(records) > skip + plan.result_limit, scanned_rows=0, scan_limited=False,
        applied_operations=(AnalysisOperationType.SQL, shape), coverage=AnalysisCoverage.FULL,
        execution_detail={"engine": engine, "statement": statement, "page": page, "read_only": True,
                          "elapsed_ms": round((time.monotonic() - started) * 1000, 3)},
        row_count=max(row_count, len(visible)) if include_row_count else 0,
        complete_rows=complete,
        complete_truncated=page == 0 and (len(records) > MAX_ANSWER_ROWS or more),
    )


def value_occurs(engine: str, sources: Mapping[str, AnalysisSource], table: str, column: str, value: str) -> bool | None:
    """``value``가 ``table.column``에 저장돼 있는지(검사할 수 없었으면 None)."""
    quote = _quoter(engine)
    statement = f"SELECT 1 FROM {_qualified(table, quote)} WHERE {quote(column)} = {_literal(value, engine)}"
    try:
        _, records, _ = _fetch(engine, sources, statement, (), 1, checked=False)
    except AnalysisError:
        return None
    return bool(records)


def condition_matches(engine: str, sources: Mapping[str, AnalysisSource], table: str, condition: str, timeout: float) -> bool | None:
    """``table``에 ``condition``(컬럼 하나를 상수와 비교하는 조건, sql_guard.Condition.sql)에 맞는 행이 하나라도 있는지.
    결과가 비었을 때 어느 조건이 데이터에 없는지 보는 결과 검사가 쓴다(sql_planning). 질의 하나, ``timeout`` 초 안.
    읽을 수 없거나 시간이 넘으면 None."""
    statement = f"SELECT 1 FROM {_qualified(table, _quoter(engine))} WHERE {condition}"
    try:
        _, records, _ = _fetch(engine, sources, statement, (), 1, checked=False, timeout=timeout)
    except AnalysisError:
        return None
    return bool(records)


# 값 표본(value_examples): 컬럼마다 앞 행에서 서로 다른 표기의 대표 값을 몇 개만 읽어 모델이 값이 적힌 방식을 보게 한다.
EXAMPLE_SAMPLE_ROWS = 2_000
EXAMPLE_VALUES = 3
EXAMPLE_MAX_CHARACTERS = 40


def value_examples(engine: str, sources: Mapping[str, AnalysisSource], table: str, columns: Sequence[str]) -> dict[str, list[str]]:
    """``table``의 ``columns``마다 모델이 값이 적힌 방식(날짜 순서, 접두어, 앞뒤 공백)을 읽을 표본 값 최대 ``EXAMPLE_VALUES``개.

    표 앞 ``EXAMPLE_SAMPLE_ROWS``행을 한 번 읽고(질의 하나, 행 수 상한으로 끊는다), 값의 형태(숫자 한 자리는 9, 글자 묶음은 A)가
    다른 것마다 먼저 나온 값을 대표로 많은 형태부터 고른다: 대부분 ``1964``이고 일부가 ``I 1964``이면 둘 다 보인다.
    비었거나 읽을 수 없는 컬럼은 빠진다. 읽지 못하면 비어 있다."""
    if not columns:
        return {}
    quote = _quoter(engine)
    statement = f"SELECT {', '.join(quote(column) for column in columns)} FROM {_qualified(table, quote)}"
    try:
        _, records, _ = _fetch(engine, sources, statement, (), EXAMPLE_SAMPLE_ROWS, checked=False)
    except AnalysisError:
        return {}
    found: dict[str, list[str]] = {}
    for index, column in enumerate(columns):
        values = [str(record[index]) for record in records
                  if record[index] is not None and not isinstance(record[index], (bytes, bytearray)) and str(record[index]).strip()]
        if not values:
            continue
        shapes: dict[str, list[Any]] = {}
        for value in values:
            if len(value) > EXAMPLE_MAX_CHARACTERS:
                continue
            shape = re.sub(r"[^\W\d_]+", "A", re.sub(r"\d", "9", value))
            shapes.setdefault(shape, [0, value])[0] += 1
        ranked = sorted(shapes.values(), key=lambda item: -item[0])[:EXAMPLE_VALUES]
        if ranked:
            found[column] = [item[1] for item in ranked]
    return found


def key_repeats(engine: str, sources: Mapping[str, AnalysisSource], table: str, column: str, timeout: float) -> tuple[int, int] | None:
    """``table.column``의 ``(키가 있는 행 수, 고유 키 수)``. 검사할 수 없었으면 None."""
    quote = _quoter(engine)
    statement = f"SELECT COUNT({quote(column)}), COUNT(DISTINCT {quote(column)}) FROM {_qualified(table, quote)}"
    try:
        _, records, _ = _fetch(engine, sources, statement, (), 1, checked=False, timeout=timeout)
    except AnalysisError:
        return None
    return (int(records[0][0] or 0), int(records[0][1] or 0)) if records else None


def probe_number(engine: str, sources: Mapping[str, AnalysisSource], statement: str, timeout: float) -> int | None:
    """AIDA가 모델의 질의에서 만든 확인 질의(``join_repeats``)의 숫자 하나. 모델이 쓴 부분이 들어 있으므로 읽기 전용 검사를 거친다.
    행이 없으면 0, 실행하지 못했으면 None."""
    try:
        _, records, _ = _fetch(engine, sources, statement, (), 1, timeout=timeout)
    except AnalysisError:
        return None
    return int(records[0][0] or 0) if records else 0


def latest_value(engine: str, sources: Mapping[str, AnalysisSource], table: str, column: str) -> Any:
    """``table.column``의 가장 큰 값(길이 없는 "최근"을 데이터 마지막 날에 맞출 때, sql_planning). 읽을 수 없으면 None."""
    quote = _quoter(engine)
    statement = f"SELECT MAX({quote(column)}) FROM {_qualified(table, quote)}"
    try:
        _, records, _ = _fetch(engine, sources, statement, (), 1, checked=False)
    except AnalysisError:
        return None
    return records[0][0] if records else None


def value_bounds(engine: str, sources: Mapping[str, AnalysisSource], table: str, column: str, timeout: float) -> tuple[Any, Any] | None:
    """``table.column``의 가장 작은 값과 큰 값(결과 검사가 적용 기간이 데이터 범위 안인지 볼 때, sql_planning).
    질의 하나, ``timeout`` 초 안. 읽을 수 없거나 시간이 넘거나 값이 없으면 None."""
    quote = _quoter(engine)
    statement = f"SELECT MIN({quote(column)}), MAX({quote(column)}) FROM {_qualified(table, quote)}"
    try:
        _, records, _ = _fetch(engine, sources, statement, (), 1, checked=False, timeout=timeout)
    except AnalysisError:
        return None
    if not records or records[0][0] is None or records[0][1] is None:
        return None
    return records[0][0], records[0][1]


# ---- 실행 --------------------------------------------------------------------------------


def _fetch(engine: str, sources: Mapping[str, AnalysisSource], statement: str, parameters: Sequence[Any], limit: int,
           checked: bool = True, timeout: float | None = None) -> tuple[list[str], list[tuple[Any, ...]], bool]:
    """``(columns, limit까지의 기록, 행이 더 있는지)``. ``checked=False``는 AIDA 자신의 probe에만 쓴다. ``timeout``은
    질의 시간 한도를 줄인다(늘리지는 않는다)."""
    if engine == "sqlserver":
        statement = sqlserver_statement(statement, user_now().replace(tzinfo=None))
    if checked:
        check_read_only(statement, engine, table_names(sources).values())
    deadline = MODEL_SQL_TIMEOUT_SECONDS if timeout is None else max(1.0, min(MODEL_SQL_TIMEOUT_SECONDS, timeout))
    started = time.monotonic()
    try:
        if engine == "duckdb":
            return _fetch_duckdb(sources, statement, parameters, limit, deadline)
        if engine == "sqlite":
            return _fetch_sqlite(sources, statement, parameters, limit, deadline)
        if any(source.execution_kind == ExecutionKind.ODBC for source in sources.values()):
            return _fetch_odbc(engine, sources, statement, parameters, limit, deadline)
        return _fetch_database(sources, statement, parameters, limit, deadline)
    except AnalysisError:
        raise
    except MemoryError as error:
        raise AnalysisError("The query needed more memory than is available.") from error
    except Exception as error:  # noqa: BLE001 - the engine's own message (no connection details) goes back to the model
        raise _execution_error(engine, error, deadline, time.monotonic() - started) from error


# SQL Server에서 서버 시계(서버 시간대의 현지 시각)를 돌려주는 함수. UTC를 명시한 함수(GETUTCDATE, SYSUTCDATETIME)와
# 자기 offset을 가진 SYSDATETIMEOFFSET은 뜻이 분명하므로 그대로 둔다.
_SQLSERVER_LOCAL_CLOCKS = {"GETDATE", "SYSDATETIME"}


def sqlserver_statement(statement: str, now: datetime.datetime) -> str:
    """SQL Server로 보내는 질의를 다른 DBMS의 세션과 같은 뜻으로 맞춘다(모델 질의와 AIDA probe 모두, 실행 경계 한 곳).
    PostgreSQL·MySQL·MariaDB는 연결할 때 세션을 사용자 시간대·UTF-8로 열지만 SQL Server에는 그런 세션 설정이 없다:
    - ``'앱'``처럼 ``N`` 없는 문자열 값은 서버 코드페이지로 바뀌어 비ASCII 글자가 ``?``가 된다(결과 라벨이 깨지고 조건이
      맞지 않는다). 비ASCII 글자가 있는 문자열 값만 ``N'...'``으로 보낸다. ASCII 값은 그대로 둔다(VARCHAR 비교 그대로).
    - ``GETDATE()``·``SYSDATETIME()``·``CURRENT_TIMESTAMP``는 서버 시계다(예: Azure SQL은 UTC). 사용자 현지 ``now``
      (시간대 없는 값, 함수의 원래 반환형)으로 바꾼다: 다른 DBMS의 NOW()가 세션 시간대로 읽히는 것과 같다.
    - ``AVG(정수 컬럼)``은 정수로 잘린다. 인자를 소수 타입으로 넓혀 보내 다른 DBMS처럼 소수 평균을 낸다(``_decimal_average``).
    sqlglot tsql tokenizer로 위치를 찾으므로 식별자·주석 안의 글자는 건드리지 않는다. 읽을 수 없는 글이면 그대로 돌려준다
    (읽기 전용 검사가 거부한다). 글자를 더하거나 시각 값으로 바꿀 뿐이라 쓰기나 다른 테이블 접근이 생기지 않는다."""
    try:
        import sqlglot
        from sqlglot.tokens import TokenType

        tokens = sqlglot.Dialect.get_or_raise("tsql").tokenize(statement)
    except Exception:  # noqa: BLE001 - 읽을 수 없는 질의는 검사가 다룬다
        return statement
    # 함수마다 원래 반환형을 지킨다: GETDATE·CURRENT_TIMESTAMP는 DATETIME(``GETDATE() - 7`` 같은 일 단위 산술이 된다),
    # SYSDATETIME은 DATETIME2(7). 시각 글은 언어·DATEFORMAT 설정과 무관한 ISO 8601 형식.
    clocks = {
        "GETDATE": f"CAST('{now.strftime('%Y-%m-%dT%H:%M:%S.')}{now.microsecond // 1000:03d}' AS DATETIME)",
        "SYSDATETIME": f"CAST('{now.strftime('%Y-%m-%dT%H:%M:%S.%f')}' AS DATETIME2(7))",
    }
    edits: list[tuple[int, int, str]] = []  # (시작, 끝(포함하지 않음), 바꿀 글)
    for index, token in enumerate(tokens):
        previous = tokens[index - 1] if index else None
        if token.token_type == TokenType.STRING and not statement[token.start:token.end + 1].isascii():
            # ``THEN'앱'``처럼 단어 글자에 붙은 값은 앞에 공백을 둬 ``THENN``이 되지 않게 한다.
            joined = token.start > 0 and (statement[token.start - 1].isalnum() or statement[token.start - 1] == "_")
            edits.append((token.start, token.start, " N" if joined else "N"))
        elif token.token_type == TokenType.CURRENT_TIMESTAMP:
            edits.append((token.start, token.end + 1, clocks["GETDATE"]))
        elif (token.token_type == TokenType.VAR and token.text.upper() in _SQLSERVER_LOCAL_CLOCKS
              and (previous is None or previous.token_type != TokenType.DOT)
              and index + 2 < len(tokens) and tokens[index + 1].token_type == TokenType.L_PAREN
              and tokens[index + 2].token_type == TokenType.R_PAREN):
            edits.append((token.start, tokens[index + 2].end + 1, clocks[token.text.upper()]))
        elif (token.token_type == TokenType.VAR and token.text.upper() == "AVG"
              # 점 뒤(스키마 함수), ``AS``·``)`` 뒤(파생 테이블 별칭 ``AS avg(v)``·``(VALUES ...) avg(v)``)는 집계 함수
              # 호출이 아니다. 단 ``TOP (n)``의 닫는 괄호 뒤는 SELECT 목록이라 호출이다.
              and (previous is None or previous.token_type not in (TokenType.DOT, TokenType.ALIAS, TokenType.R_PAREN)
                   or (previous.token_type == TokenType.R_PAREN and _closes_top(tokens, index - 1)))
              and index + 1 < len(tokens) and tokens[index + 1].token_type == TokenType.L_PAREN):
            edits.extend(_decimal_average(tokens, index + 1))
    for start, end, text in sorted(edits, reverse=True):
        statement = statement[:start] + text + statement[end:]
    return statement


def _closes_top(tokens: Sequence[Any], close_index: int) -> bool:
    """``close_index``의 닫는 괄호가 ``TOP (n)``의 괄호인지: 짝 여는 괄호 바로 앞이 ``TOP``이면 그렇다."""
    from sqlglot.tokens import TokenType

    depth = 0
    for index in range(close_index, -1, -1):
        if tokens[index].token_type == TokenType.R_PAREN:
            depth += 1
        elif tokens[index].token_type == TokenType.L_PAREN:
            depth -= 1
            if depth == 0:
                return index > 0 and tokens[index - 1].token_type == TokenType.TOP
    return False


def _decimal_average(tokens: Sequence[Any], open_index: int) -> list[tuple[int, int, str]]:
    """SQL Server ``AVG(식)``을 ``AVG(CASE WHEN 1 = 0 THEN 0.0 ELSE (식) END)``로: SQL Server의 AVG는 인자 타입을 결과 타입으로
    써서 정수 컬럼의 평균이 잘린다(1과 2의 평균이 1). CASE의 결과 타입은 두 갈래를 모두 담는 타입이라 정수는 소수 타입이
    되고, 이미 소수·실수인 인자는 자기 타입 그대로다(``1.0 * 식``과 달리 ``decimal(38,10)`` 같은 고정밀 값의 자릿수를 줄이지
    않는다). 값은 늘 ``식`` 갈래이므로 바뀌지 않는다. 식 전체를 괄호로 감싸 안의 연산(정수 나눗셈 등) 뜻은 그대로 두고,
    ``DISTINCT``/``ALL``은 앞에 남긴다. 닫는 괄호를 찾지 못하거나 ``avg(v) AS (``처럼 CTE 이름·컬럼 선언이면 바꾸지 않는다."""
    from sqlglot.tokens import TokenType

    depth, close_index = 0, None
    for index in range(open_index, len(tokens)):
        if tokens[index].token_type == TokenType.L_PAREN:
            depth += 1
        elif tokens[index].token_type == TokenType.R_PAREN:
            depth -= 1
            if depth == 0:
                close_index = index
                break
    first = open_index + 1
    if first < len(tokens) and tokens[first].token_type in (TokenType.DISTINCT, TokenType.ALL):
        first += 1
    if close_index is None or first >= close_index:
        return []
    if (close_index + 2 < len(tokens) and tokens[close_index + 1].token_type == TokenType.ALIAS
            and tokens[close_index + 2].token_type == TokenType.L_PAREN):
        return []  # ``WITH avg(v) AS (...)``: CTE 컬럼 선언
    return [(tokens[first].start, tokens[first].start, "CASE WHEN 1 = 0 THEN 0.0 ELSE ("),
            (tokens[close_index].start, tokens[close_index].start, ") END")]


def lock_duckdb_to_sources(connection: Any, paths: Sequence[str]) -> None:
    """모델이 쓴 질의를 돌리기 전에 DuckDB 연결 자체를 제한한다: 이 요청의 소스 파일(``allowed_paths``)만 열 수 있고, 다른
    파일·네트워크·확장 설치는 엔진이 거부하며(``enable_external_access=false``), 질의가 이 설정을 되돌릴 수 없다
    (``lock_configuration``). ``allowed_paths``는 읽기 전용 권한이 아니다(그 파일에 쓰는 것도 허용한다): 소스 파일 쓰기는
    ``_write_protected``가 운영체제에서 막는다."""
    connection.execute("SET allowed_paths = ?", [list(paths)])
    connection.execute("SET enable_external_access = false")
    connection.execute("SET lock_configuration = true")


@contextlib.contextmanager
def _write_protected(sources: Mapping[str, AnalysisSource]) -> Iterator[dict[str, AnalysisSource]]:
    """모델 질의가 도는 동안 소스 파일에 아무도 쓸 수 없게 한다. DuckDB 설정과 ``sql_guard``와는 독립된 운영체제 경계다.

    Windows에서는 각 파일을 읽기 공유만 허락하는 핸들(``FILE_SHARE_READ``)로 열어 둔다: 핸들이 열려 있는 동안 DuckDB를
    포함한 어떤 프로세스도 그 파일을 쓰기·삭제·이름 변경으로 열 수 없다(공유 위반). 다른 프로그램이 이미 쓰기로 열고
    있어 그렇게 열 수 없으면(자라는 로그 파일, 편집 중인 파일), 또는 Windows가 아니면, 이 요청 전용 임시 폴더의 사본을
    읽게 한다: 질의가 무엇을 하든 원본은 바뀌지 않는다. 돌려주는 소스는 질의가 읽을 위치(원본 또는 사본)를 가리킨다."""
    handles: list[Any] = []
    copies: tempfile.TemporaryDirectory | None = None
    readable: dict[str, AnalysisSource] = {}
    try:
        for source_id, source in sources.items():
            location = str(source.location)
            handle = _deny_writes(location)
            if handle is not None:
                handles.append(handle)
                readable[source_id] = source
                continue
            if copies is None:
                copies = tempfile.TemporaryDirectory(prefix="aida-source-")
            copy = os.path.join(copies.name, f"{len(readable)}{os.path.splitext(location)[1]}")
            try:
                shutil.copyfile(location, copy)
            except OSError as error:
                raise AnalysisError("A source file could not be read for this question.") from error
            readable[source_id] = replace(source, location=copy)
        yield readable
    finally:
        for handle in handles:
            _release(handle)
        if copies is not None:
            copies.cleanup()


def _deny_writes(path: str) -> Any:
    """``path``를 읽기 공유만 허락하는 핸들로 연다(Windows). 열 수 없거나 Windows가 아니면 None."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.HANDLE]
    generic_read, file_share_read, open_existing, normal = 0x80000000, 0x1, 3, 0x80
    handle = kernel32.CreateFileW(path, generic_read, file_share_read, None, open_existing, normal, None)
    invalid = ctypes.c_void_p(-1).value
    return None if handle in (None, 0, invalid) else handle


def _release(handle: Any) -> None:
    import ctypes

    ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(handle))


def _fetch_duckdb(sources, statement, parameters, limit, timeout):
    import duckdb

    with _write_protected(sources) as readable:
        connection = duckdb.connect(database=":memory:")
        timer = threading.Timer(timeout, connection.interrupt)
        try:
            # view 이름은 원본 소스에서 정한다(사본을 읽을 때도 모델이 본 이름 그대로).
            for source_id, name in table_names(sources).items():
                connection.execute(f'CREATE VIEW "{name}" AS SELECT * FROM {duckdb_file_reader(readable[source_id])}')
            lock_duckdb_to_sources(connection, [str(source.location) for source in readable.values()])
            timer.start()
            cursor = connection.execute(statement, list(parameters))
            columns = [column[0] for column in cursor.description or ()]
            records = cursor.fetchmany(limit)
            more = len(records) == limit and cursor.fetchone() is not None
            return columns, records[:limit], more
        except duckdb.InterruptException as error:
            raise AnalysisTimeLimitError(timeout) from error
        finally:
            timer.cancel()
            connection.close()


def _fetch_sqlite(sources, statement, parameters, limit, timeout):
    location = next(iter(sources.values())).location
    connection = sqlite3.connect(f"file:{location}?mode=ro", uri=True)
    deadline = time.monotonic() + timeout
    connection.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
    try:
        cursor = connection.execute(statement, tuple(parameters))
        columns = [column[0] for column in cursor.description or ()]
        records = cursor.fetchmany(limit)
        more = len(records) == limit and cursor.fetchone() is not None
        return columns, records, more
    except sqlite3.OperationalError as error:
        if "interrupted" in str(error).lower():
            raise AnalysisTimeLimitError(timeout) from error
        raise
    finally:
        connection.close()


def _fetch_odbc(engine, sources, statement, parameters, limit, timeout):
    """ODBC DSN 하나로 모델 질의를 실행한다. 직접 연결과 같은 경계다: PostgreSQL·MySQL·MariaDB는 세션을 읽기 전용으로
    만든 뒤 새 transaction에서 실행하고, SQL Server는 commit하지 않는 transaction에서 실행한 뒤 rollback한다. DSN 이름만
    쓰고 비밀번호·연결 문자열은 다루지 않는다(Windows ODBC 설정이 가진다)."""
    from odbc_executor import validate_dsn_reference

    try:
        import pyodbc
    except ImportError as error:
        raise AnalysisError("ODBC analysis requires the packaged pyodbc dependency.") from error
    dsn = validate_dsn_reference(next(iter(sources.values())).dsn)
    try:
        connection = pyodbc.connect(f"DSN={dsn}", autocommit=False, timeout=10)
    except Exception as error:  # noqa: BLE001 - 드라이버 진단에는 연결 정보가 있을 수 있다
        raise SourceConnectionError("The ODBC data source could not be opened for this question.") from error
    try:
        if engine == "sqlserver":
            # 질의 시간 한도: SQL Server는 연결의 질의 timeout(초)으로 건다. psqlODBC 같은 드라이버는 이 연결 속성을 지원하지
            # 않으므로(HY092) 다른 DBMS는 아래 세션 설정(statement_timeout 등)으로 건다.
            connection.timeout = max(1, int(timeout))
        cursor = connection.cursor()
        milliseconds = int(timeout * 1000)
        session = {
            "postgresql": ["SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY", f"SET statement_timeout = {milliseconds}"],
            "mysql": ["SET SESSION TRANSACTION READ ONLY", f"SET SESSION MAX_EXECUTION_TIME = {milliseconds}"],
            "mariadb": ["SET SESSION TRANSACTION READ ONLY", f"SET SESSION max_statement_time = {timeout:.0f}"],
        }.get(engine, [])
        for setting in session:
            cursor.execute(setting)
        if session:
            # 세션 설정은 다음 transaction부터 적용된다: 지금 것을 끝내고 질의는 읽기 전용 transaction에서 시작한다.
            connection.commit()
        cursor.execute(statement, tuple(parameters)) if parameters else cursor.execute(statement)
        columns = [column[0] for column in cursor.description or ()]
        records = list(cursor.fetchmany(limit))
        more = len(records) == limit and cursor.fetchone() is not None
        return columns, records, more
    finally:
        # 무엇이 실행됐든 commit하지 않는다.
        try:
            connection.rollback()
        except Exception:  # noqa: BLE001
            pass
        try:
            connection.close()
        except Exception:  # noqa: BLE001
            pass


def _fetch_database(sources, statement, parameters, limit, timeout):
    from direct_database import open_direct_database, validate_direct_database_config

    first = next(iter(sources.values()))
    config = validate_direct_database_config(first.dialect, first.database_config)
    if first.database_password is None:
        raise AnalysisError("The direct database connection is no longer available.")
    connection = open_direct_database(config, first.database_password)  # 읽기 전용 세션
    provider = config.provider.value.lower()
    try:
        if provider in {"sqlserver", "bigquery"}:
            # pyodbc의 질의 timeout(초): cursor는 만들어질 때 연결의 값을 가져가므로 먼저
            # 설정한다. BigQuery는 이 값을 작업 시간 한도로 건다.
            connection.timeout = max(1, int(timeout))
        cursor = connection.cursor()
        milliseconds = int(timeout * 1000)
        if provider == "postgresql":
            cursor.execute(f"SET statement_timeout = {milliseconds}")
        elif provider == "mysql":
            cursor.execute(f"SET SESSION MAX_EXECUTION_TIME = {milliseconds}")
        elif provider == "mariadb":
            cursor.execute(f"SET SESSION max_statement_time = {timeout:.0f}")
        cursor.execute(statement, tuple(parameters)) if parameters else cursor.execute(statement)
        columns = [column[0] for column in cursor.description or ()]
        records = list(cursor.fetchmany(limit))
        more = len(records) == limit and cursor.fetchone() is not None
        return columns, records, more
    finally:
        if provider == "sqlserver":
            # 세션은 commit하지 않는 transaction이다: 무엇이 실행됐든 rollback된다.
            try:
                connection.rollback()
            except Exception:  # noqa: BLE001
                pass
        try:
            connection.close()
        except Exception:  # noqa: BLE001
            pass


def _count(engine: str, sources: Mapping[str, AnalysisSource], statement: str) -> int:
    """결과 전체의 행 수(엔진이 감쌀 수 없으면 0, 예: 안에 ORDER BY가 있는 SQL Server)."""
    try:
        _, records, _ = _fetch(engine, sources, f"SELECT COUNT(*) FROM ({statement}) AS aida_counted", (), 1, checked=False)
        return int(records[0][0]) if records else 0
    except AnalysisError:
        return 0


# ---- 보조 함수 ----------------------------------------------------------------------------------


def _quoter(engine: str):
    if engine == "bigquery":
        from bigquery_source import quote_identifier

        return quote_identifier
    if engine in {"mysql", "mariadb"}:
        return lambda name: "`" + name.replace("`", "``") + "`"
    if engine == "sqlserver":
        return lambda name: "[" + name.replace("]", "]]") + "]"
    return lambda name: '"' + name.replace('"', '""') + '"'


def _qualified(table: str, quote) -> str:
    return ".".join(quote(part) for part in table.split("."))


def _literal(value: str, engine: str = "") -> str:
    if engine == "bigquery":
        from bigquery_source import quote_text

        return quote_text(value)
    return "'" + str(value).replace("'", "''") + "'"


# 질의 시간 한도에 걸린 서버가 돌려주는 코드: PostgreSQL SQLSTATE, SQL Server ODBC SQLSTATE, MySQL과 MariaDB의 오류 번호.
_TIME_LIMIT_CODES = {"postgresql": "57014", "sqlserver": "HYT00", "mysql": "3024", "mariadb": "1969"}


def _execution_error(engine: str, error: Exception, timeout: float, waited: float) -> AnalysisError:
    """서버 DB 드라이버의 오류를 분류한다: 시간 한도, 끊긴 연결, 그 밖(질의가 잘못됨 — 엔진 문장을 모델이 보고 고친다)."""
    if _over_time_limit(engine, error, timeout, waited):
        return AnalysisTimeLimitError(timeout)
    from direct_database import DirectDatabaseProvider, lost_connection_error

    if engine in {"postgresql", "mysql", "mariadb", "sqlserver"}:
        lost = lost_connection_error(DirectDatabaseProvider(engine.upper()), error)
        if lost is not None:
            return lost
    return AnalysisError(_engine_message(error))


def _over_time_limit(engine: str, error: Exception, timeout: float, waited: float) -> bool:
    from direct_database import driver_error_codes

    if _TIME_LIMIT_CODES.get(engine) in driver_error_codes(error):
        return True
    # PyMySQL은 소켓의 읽기 한도(질의 한도와 같은 60초)가 먼저 차면 "끊긴 연결"로 알리고 원인으로 TimeoutError를 남긴다.
    # 한도보다 일찍 온 것은 네트워크가 끊긴 것이다.
    return isinstance(error.__context__, TimeoutError) and waited >= timeout - 0.5


def _engine_message(error: Exception) -> str:
    """연결 세부 없이 엔진 메시지의 첫 줄."""
    text = str(error).splitlines()[0] if str(error) else type(error).__name__
    text = re.sub(r"(?i)(password|pwd|user(name)?|host|server|uid)\s*=\s*\S+", r"\1=***", text)
    return f"{type(error).__name__}: {text[:300]}"


# _engine_message가 쓴 형태의 엔진 메시지("OperationalError: no such column: t.x"): 모델이 질의를 고칠 때
# 보는 것이다. 어떤 수정도 통하지 않으면 user_query_error가 이를 사용자에게 보이는 문장으로 바꾼다.
_ENGINE_MESSAGE = re.compile(r"^[A-Z][A-Za-z0-9_.]*: ")
_QUERY_ERRORS = (
    (re.compile(r"no such column: (\S+)|column \"?([\w.]+)\"? (does not exist|not found)|Referenced column \"?([\w.]+)\"? not found|Unknown column '([^']+)'|Unrecognized name: ([\w.]+)", re.I),
     "The query used a column that is not in the data ({name})."),
    (re.compile(r"no such table: (\S+)|relation \"?([\w.]+)\"? does not exist|Table with name ([\w.]+) does not exist|Table '([^']+)' doesn't exist|Not found: Table ([\w.:-]+)", re.I),
     "The query used a table that is not in the data ({name})."),
    (re.compile(r"ambiguous column name: (\S+)|column reference \"?([\w.]+)\"? is ambiguous|Ambiguous reference to column name \"?([\w.]+)", re.I),
     "The query named a column that several of its tables have ({name})."),
    (re.compile(r"syntax error|Parser Error", re.I), "The query was not valid SQL."),
    (re.compile(r"no such function: (\S+)|function ([\w.]+)\(.*\) does not exist|Scalar Function with name ([\w.]+) does not exist|Function not found: ([\w.]+)", re.I),
     "The query used a function this database does not have ({name})."),
)


def user_query_error(message: str) -> str:
    """엔진이 거부한 질의에 대해 사용자에게 보이는 문장(엔진 메시지가 아니면 엔진의 원래 문구 그대로).
    드라이버 클래스 이름이나 연결 세부는 넣지 않는다."""
    if not _ENGINE_MESSAGE.match(message):
        return message
    for pattern, sentence in _QUERY_ERRORS:
        match = pattern.search(message)
        if match:
            name = next((group for group in match.groups() if group and group.lower() not in {"does not exist", "not found"}), "")
            return sentence.format(name=name.strip("'\"")) if "{name}" in sentence and name else sentence.replace(" ({name})", "")
    return "The query could not run on the data."


def _column_type(values: Sequence[Any]) -> str:
    kinds = set()
    for value in values:
        if value is None:
            continue
        if isinstance(value, bool):
            kinds.add("BOOLEAN")
        elif isinstance(value, int):
            kinds.add("BIGINT")
        elif isinstance(value, (float, decimal.Decimal)):
            kinds.add("DOUBLE")
        elif isinstance(value, datetime.datetime):
            kinds.add("TIMESTAMP")
        elif isinstance(value, datetime.date):
            kinds.add("DATE")
        else:
            kinds.add("VARCHAR")
    if len(kinds) == 1:
        return next(iter(kinds))
    if kinds and kinds <= {"BIGINT", "DOUBLE"}:
        return "DOUBLE"
    return "VARCHAR"


