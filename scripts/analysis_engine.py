"""AIDA의 capability 우선 결정적 분석 실행.

계획은 typed이고 연산 어휘를 일부러 작게 둔다. LLM이 아니라 이 모듈이
계획을 검증하고 결정적 엔진용으로 컴파일한다. 로컬 분석 연산은 DuckDB에서 소스 전체를 대상으로 돌고,
UI/agent에 돌려주는 최종 결과만 제한한다.
"""

from __future__ import annotations

import datetime
import decimal
import sqlite3
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Mapping, Sequence

import duckdb

from analysis_limits import (
    DEFAULT_RESULT_ROWS,
    MAX_RESULT_ROWS,
    MAX_SEARCH_FIELDS,
    MAX_SEARCH_TERM_LENGTH,
)
from analysis_models import (
    AnalysisCoverage,
    AnalysisError,
    AnalysisOperation,
    AnalysisOperationType,
    AnalysisPlan,
    AnalysisResult,
    AnalysisSource,
    ExecutionKind,
    RemoteAnalysisClient,
    UnsupportedAnalysisError,
    ValueTypeMismatchError,
)
from analysis_registry import (
    AnalysisExecutor,
    CapabilityRegistry,
    DuckDbResourcePolicy,
    ExecutorRegistry,
    SqliteResourcePolicy,
)
from query_safety import ExecutionGuard
from user_time import local_time
from sql_compiler import _SqlCompiler


class AnalysisEngine:
    """행 스캔 상한 없이, 검증된 결정적 실행을 조율한다."""

    def __init__(
        self,
        capability_registry: CapabilityRegistry | None = None,
        executor_registry: ExecutorRegistry | None = None,
        duckdb_policy: DuckDbResourcePolicy | None = None,
        sqlite_policy: SqliteResourcePolicy | None = None,
        execution_guard: ExecutionGuard | None = None,
    ) -> None:
        self.capabilities = capability_registry or CapabilityRegistry()
        self.executors = executor_registry or ExecutorRegistry()
        self.duckdb_policy = duckdb_policy or DuckDbResourcePolicy()
        self.sqlite_policy = sqlite_policy or SqliteResourcePolicy()
        self.guard = execution_guard or ExecutionGuard()

    def execute(self, plan: AnalysisPlan, sources: Mapping[str, AnalysisSource]) -> AnalysisResult:
        return self.execute_page(plan, sources, 0)

    def execute_page(
        self,
        plan: AnalysisPlan,
        sources: Mapping[str, AnalysisSource],
        page: int,
        include_row_count: bool = True,
    ) -> AnalysisResult:
        try:
            return self._execute_page(plan, sources, page, include_row_count)
        except MemoryError as error:
            raise AnalysisError("Analysis could not finish because available memory was exhausted.") from error
        except OSError as error:
            raise AnalysisError("Analysis could not finish because a local file or temporary storage operation failed.") from error

    def _execute_page(
        self,
        plan: AnalysisPlan,
        sources: Mapping[str, AnalysisSource],
        page: int,
        include_row_count: bool,
    ) -> AnalysisResult:
        if not isinstance(page, int) or isinstance(page, bool) or page < 0:
            raise AnalysisError("Analysis result page must be a non-negative integer.")
        if not isinstance(include_row_count, bool):
            raise AnalysisError("Analysis result page count setting must be a boolean.")
        if any(operation.operation == AnalysisOperationType.SQL for operation in plan.operations):
            import sql_runner

            self.guard.validate(plan, sources, self.capabilities)
            return sql_runner.execute(plan, sources, page, include_row_count)
        if any(operation.operation == AnalysisOperationType.PIPELINE for operation in plan.operations):
            import mongo_runner

            self.guard.validate(plan, sources, self.capabilities)
            return mongo_runner.execute(plan, sources, page, include_row_count)
        if len(plan.source_ids) > 1 and (
            plan.source_operations
            or any(
                sources.get(key)
                and sources[key].execution_kind
                in {ExecutionKind.QUERYABLE, ExecutionKind.ODBC, ExecutionKind.DIRECT_DATABASE, ExecutionKind.REMOTE}
                for key in plan.source_ids
            )
        ):
            from cross_source import execute_cross_source
            self.guard.validate(plan, sources, self.capabilities)
            return execute_cross_source(self, plan, sources, page, include_row_count)
        self.guard.validate(plan, sources, self.capabilities)
        participants = [sources[source_id] for source_id in plan.source_ids]
        executors = [self.executors.select(source, plan) for source in participants]
        primary = participants[0]
        if primary.execution_kind == ExecutionKind.REMOTE:
            if len(participants) != 1:
                raise UnsupportedAnalysisError("Cross-source remote plans require a dedicated remote join executor.")
            return self._execute_remote(plan, primary, page)
        if any(source.execution_kind == ExecutionKind.REMOTE for source in participants):
            raise UnsupportedAnalysisError("Cross-source remote plans require a dedicated remote join executor.")
        if primary.execution_kind == ExecutionKind.QUERYABLE:
            if len(participants) != 1:
                raise UnsupportedAnalysisError("Cross-source SQLite plans require a dedicated queryable join executor.")
            return self._execute_sqlite(plan, primary, executors[0], page, include_row_count)
        if any(source.execution_kind == ExecutionKind.QUERYABLE for source in participants):
            raise UnsupportedAnalysisError("Cross-source SQLite plans require a dedicated queryable join executor.")
        if primary.execution_kind == ExecutionKind.ODBC:
            if len(participants) != 1:
                raise UnsupportedAnalysisError("Cross-source ODBC plans require a dedicated queryable join executor.")
            return self._execute_odbc(plan, primary, executors[0], page, include_row_count)
        if primary.execution_kind == ExecutionKind.DIRECT_DATABASE:
            if len(participants) != 1:
                raise UnsupportedAnalysisError("Cross-source direct database plans require a dedicated queryable join executor.")
            return self._execute_direct_database(plan, primary, executors[0], page, include_row_count)
        if any(source.execution_kind in {ExecutionKind.ODBC, ExecutionKind.DIRECT_DATABASE} for source in participants):
            raise UnsupportedAnalysisError("Cross-source database plans require a dedicated queryable join executor.")
        return self._execute_duckdb(plan, sources, executors[0], page, include_row_count)

    def _execute_duckdb(
        self,
        plan: AnalysisPlan,
        sources: Mapping[str, AnalysisSource],
        executor: AnalysisExecutor,
        page: int,
        include_row_count: bool,
    ) -> AnalysisResult:
        compiler = _SqlCompiler(plan, sources, dialect="duckdb")
        statement, parameters = compiler.compile()
        bounded_statement = _bounded_statement(statement)
        result_count_statement = _result_count_statement(statement)
        self.guard.validate_compiled_sql(statement)
        if include_row_count:
            self.guard.validate_compiled_sql(compiler.source_count_sql)
        self.guard.validate_compiled_sql(bounded_statement)
        if include_row_count:
            self.guard.validate_compiled_sql(result_count_statement)
        with TemporaryDirectory(prefix="aida-duckdb-") as spill_directory:
            connection = duckdb.connect(database=":memory:")
            timer = (
                threading.Timer(self.duckdb_policy.execution_timeout_seconds, connection.interrupt)
                if self.duckdb_policy.execution_timeout_seconds is not None
                else None
            )
            started = time.monotonic()
            try:
                if self.duckdb_policy.memory_limit is not None:
                    connection.execute("SET memory_limit = ?", [self.duckdb_policy.memory_limit])
                connection.execute("SET temp_directory = ?", [spill_directory])
                connection.execute("SET preserve_insertion_order = false")
                if timer is not None:
                    timer.start()
                scanned_rows = (
                    _duckdb_source_row_count(connection, compiler.source_count_sql)
                    if include_row_count
                    else 0
                )
                row_count = int(connection.execute(result_count_statement, parameters).fetchone()[0]) if include_row_count else 0
                cursor = connection.execute(bounded_statement, [*parameters, plan.result_limit, page * plan.result_limit])
                columns = tuple(column[0] for column in cursor.description)
                records = cursor.fetchall()
            except duckdb.InterruptException as error:
                raise AnalysisError("Analysis execution was interrupted before completion.") from error
            except duckdb.ConversionException as error:
                # 타입이 없는 파일은 읽을 때 DuckDB가 타입을 정하므로, 텍스트 값이 숫자 컬럼과 만날 수 있다.
                raise ValueTypeMismatchError() from error
            except duckdb.Error as error:
                raise AnalysisError("DuckDB could not complete this analysis. Check available memory or storage space and try again.") from error
            finally:
                if timer is not None:
                    timer.cancel()
                connection.close()
        return AnalysisResult(
            source_ids=plan.source_ids,
            executor=executor.name,
            columns=columns,
            rows=_rows_from_records(columns, records),
            row_limit=plan.result_limit,
            truncated=(page + 1) * plan.result_limit < row_count if include_row_count else len(records) == plan.result_limit,
            scanned_rows=scanned_rows,
            scan_limited=False,
            applied_operations=tuple(operation.operation for operation in plan.operations),
            coverage=AnalysisCoverage.FULL,
            execution_detail={
                "engine": "duckdb",
                "statement": statement,
                "page": page,
                "row_count_computed": include_row_count,
                **({
                    "source_count_statement": compiler.source_count_sql,
                    "result_count_statement": result_count_statement,
                } if include_row_count else {}),
                **({"memory_limit": self.duckdb_policy.memory_limit} if self.duckdb_policy.memory_limit is not None else {}),
                **({"timeout_seconds": self.duckdb_policy.execution_timeout_seconds} if self.duckdb_policy.execution_timeout_seconds is not None else {}),
                "spill_to_disk": True,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
            },
            row_count=row_count,
        )

    def _execute_sqlite(
        self,
        plan: AnalysisPlan,
        source: AnalysisSource,
        executor: AnalysisExecutor,
        page: int,
        include_row_count: bool,
    ) -> AnalysisResult:
        assert source.location is not None
        compiler = _SqlCompiler(plan, {plan.primary_source_id: source}, dialect="sqlite")
        statement, parameters = compiler.compile()
        bounded_statement = _bounded_statement(statement)
        result_count_statement = _result_count_statement(statement)
        self.guard.validate_compiled_sql(statement)
        if include_row_count:
            self.guard.validate_compiled_sql(compiler.source_count_sql)
        self.guard.validate_compiled_sql(bounded_statement)
        if include_row_count:
            self.guard.validate_compiled_sql(result_count_statement)
        uri = Path(source.location).resolve().as_uri() + "?mode=ro"
        started = time.monotonic()
        connection = sqlite3.connect(uri, uri=True)
        timed_out = False
        deadline = (
            started + self.sqlite_policy.execution_timeout_seconds
            if self.sqlite_policy.execution_timeout_seconds is not None
            else None
        )

        def interrupt_if_timed_out() -> int:
            nonlocal timed_out
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                return 1
            return 0

        try:
            if deadline is not None:
                connection.set_progress_handler(interrupt_if_timed_out, 1_000)
            source_count = connection.execute(compiler.source_count_sql).fetchone()[0] if include_row_count else 0
            row_count = int(connection.execute(result_count_statement, parameters).fetchone()[0]) if include_row_count else 0
            cursor = connection.execute(bounded_statement, [*parameters, plan.result_limit, page * plan.result_limit])
            columns = tuple(column[0] for column in cursor.description)
            records = cursor.fetchall()
        except sqlite3.Error as error:
            if timed_out:
                raise AnalysisError("Analysis execution was interrupted before completion.") from error
            raise AnalysisError("SQLite could not complete this read-only analysis. Check source availability and available resources.") from error
        finally:
            if deadline is not None:
                connection.set_progress_handler(None, 0)
            connection.close()
        return AnalysisResult(
            source_ids=plan.source_ids,
            executor=executor.name,
            columns=columns,
            rows=_rows_from_records(columns, records),
            row_limit=plan.result_limit,
            truncated=(page + 1) * plan.result_limit < row_count if include_row_count else len(records) == plan.result_limit,
            scanned_rows=int(source_count),
            scan_limited=False,
            applied_operations=tuple(operation.operation for operation in plan.operations),
            coverage=AnalysisCoverage.FULL,
            execution_detail={
                "engine": "sqlite",
                "statement": statement,
                "page": page,
                "row_count_computed": include_row_count,
                **({
                    "source_count_statement": compiler.source_count_sql,
                    "result_count_statement": result_count_statement,
                } if include_row_count else {}),
                "read_only": True,
                **({"timeout_seconds": self.sqlite_policy.execution_timeout_seconds} if self.sqlite_policy.execution_timeout_seconds is not None else {}),
                "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
            },
            row_count=row_count,
        )

    def _execute_odbc(
        self,
        plan: AnalysisPlan,
        source: AnalysisSource,
        executor: AnalysisExecutor,
        page: int,
        include_row_count: bool,
    ) -> AnalysisResult:
        """DBMS별 읽기 전용 작업을 sidecar ODBC 경계에 맡긴다."""

        from odbc_executor import execute_odbc

        return execute_odbc(self, plan, source, executor, page, include_row_count)

    def _execute_direct_database(
        self,
        plan: AnalysisPlan,
        source: AnalysisSource,
        executor: AnalysisExecutor,
        page: int,
        include_row_count: bool,
    ) -> AnalysisResult:
        """host 기반 데이터베이스 접근을 sidecar provider 경계에 맡긴다."""

        from direct_database import execute_direct_database

        return execute_direct_database(self, plan, source, executor, page, include_row_count)

    def _execute_remote(self, plan: AnalysisPlan, source: AnalysisSource, page: int) -> AnalysisResult:
        if page != 0:
            raise UnsupportedAnalysisError("This DataSource cannot page analysis results yet.")
        assert source.remote_client is not None
        result = source.remote_client.execute_analysis(plan, plan.result_limit)
        if len(result.rows) > plan.result_limit or result.row_limit > MAX_RESULT_ROWS:
            raise AnalysisError("Remote executor returned an unbounded AnalysisResult.")
        return AnalysisResult(
            source_ids=plan.source_ids,
            executor=result.executor,
            columns=result.columns,
            rows=tuple(result.rows),
            row_limit=plan.result_limit,
            truncated=result.truncated,
            scanned_rows=result.scanned_rows,
            scan_limited=False,
            applied_operations=tuple(operation.operation for operation in plan.operations),
            coverage=result.coverage,
            execution_detail=result.execution_detail,
            # provider의 완전성 정보를 보존한다. 여러 소스 실행은
            # 정확한 행 수를 요구하며, 빠지거나 맞지 않는 행 수는 거부한다.
            row_count=result.row_count,
        )


def _bounded_statement(statement: str) -> str:
    return f"SELECT * FROM ({statement}) AS bounded_result LIMIT ? OFFSET ?"


def _result_count_statement(statement: str) -> str:
    return f"SELECT COUNT(*) FROM ({statement}) AS counted_result"


def _duckdb_source_row_count(
    connection: duckdb.DuckDBPyConnection,
    statement: str,
) -> int:
    row = connection.execute(statement).fetchone()
    return int(row[0]) if row else 0


def _rows_from_records(columns: Sequence[str], records: Sequence[Sequence[Any]]) -> tuple[Mapping[str, Any], ...]:
    return tuple(dict(zip(columns, map(engine_value, record), strict=True)) for record in records)


def bounded_text(value: Any, limit: int) -> Any:
    """``limit``보다 긴 텍스트는 ``limit``자로 잘라 "…"로 끝낸다. 다른 값은 그대로 둔다."""
    return value[: limit - 1] + "…" if isinstance(value, str) and len(value) > limit else value


# JSON 숫자가 화면까지 가는 동안 정확히 유지하는 가장 큰 정수(JavaScript의 Number.MAX_SAFE_INTEGER).
MAX_EXACT_INTEGER = 2**53 - 1


def engine_value(value: Any) -> Any:
    """결과에 담는 데이터베이스 값. 정확한 숫자(Decimal: PostgreSQL/MySQL NUMERIC, 정수의 SUM,
    ROUND, EXTRACT)는 JSON 숫자가 된다. 소수부가 없으면 int, 있으면 float이며 NaN과 무한대는
    None이 된다. 차트, 답, 검사에는 숫자가 필요하고, Decimal은 그대로 두면 텍스트로 닿는다.
    MAX_EXACT_INTEGER를 넘는 정수(부호 무관)는 정확한 10진 텍스트가 된다. 그렇게 큰 JSON 숫자는 화면에서
    자릿수를 잃기 때문이다(tests/fixtures/contracts/large-integers.json). 시간대를 가진 시간(timestamptz)은
    모든 데이터베이스 세션이 쓰는 사용자 현지 시각이 된다(direct_database.open_direct_database).
    그래서 주나 월은 사용자가 묻지 않은 offset 없이 "2026-05-04 00:00:00"으로 읽힌다."""
    if isinstance(value, datetime.datetime) and value.tzinfo is not None and value.utcoffset() is not None:
        return local_time(value).replace(tzinfo=None)
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            return None
        if value != value.to_integral_value():
            return float(value)
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > MAX_EXACT_INTEGER:
        return str(value)
    return value
