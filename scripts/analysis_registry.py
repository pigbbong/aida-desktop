"""결정적 분석을 위한 capability·실행기 registry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Protocol, Sequence

from analysis_models import (
    AnalysisError,
    AnalysisOperationType,
    AnalysisPlan,
    AnalysisSource,
    ExecutionKind,
    UnsupportedAnalysisError,
)


class CapabilityRegistry:
    _requirements: Mapping[AnalysisOperationType, frozenset[str]] = {
        AnalysisOperationType.FILTER: frozenset({"FILTER"}),
        AnalysisOperationType.PROJECT: frozenset({"PROJECT"}),
        AnalysisOperationType.AGGREGATE: frozenset({"AGGREGATE"}),
        AnalysisOperationType.GROUP_BY: frozenset({"GROUP_BY"}),
        AnalysisOperationType.RANK: frozenset({"AGGREGATE"}),
        AnalysisOperationType.COMPARE: frozenset({"AGGREGATE"}),
        AnalysisOperationType.JOIN: frozenset({"JOIN"}),
        AnalysisOperationType.TIMESERIES: frozenset({"TIMESERIES"}),
        AnalysisOperationType.DISTRIBUTION: frozenset({"AGGREGATE"}),
        AnalysisOperationType.CORRELATION: frozenset({"AGGREGATE"}),
        AnalysisOperationType.SEARCH: frozenset({"SEARCH"}),
        AnalysisOperationType.PATTERN_SEARCH: frozenset({"PATTERN_SEARCH"}),
        AnalysisOperationType.RATIO: frozenset({"AGGREGATE"}),
        # 질의는 sql_guard가 검사하고, 소스들이 공유하는 엔진에서 sql_runner가 실행한다.
        AnalysisOperationType.SQL: frozenset(),
    }

    def requirements_for(self, operation: AnalysisOperationType) -> frozenset[str]:
        return self._requirements[operation]

    def validate(self, plan: AnalysisPlan, sources: Mapping[str, AnalysisSource]) -> None:
        for source_id in plan.source_ids:
            source = sources.get(source_id)
            if source is None:
                raise UnsupportedAnalysisError(f"Analysis source '{source_id}' is not available.")
            available = {capability.upper() for capability in source.metadata.capabilities}
            for operation in plan.operations:
                missing = sorted(self.requirements_for(operation.operation) - available)
                if missing:
                    raise UnsupportedAnalysisError(
                        f"Source '{source_id}' cannot run {operation.operation.value}: missing capability {', '.join(missing)}."
                    )


class AnalysisExecutor(Protocol):
    name: str

    def supports(self, source: AnalysisSource, plan: AnalysisPlan) -> bool:
        ...


class DuckDbExecutor:
    name = "duckdb-local"

    def supports(self, source: AnalysisSource, plan: AnalysisPlan) -> bool:
        return source.execution_kind in {ExecutionKind.LOCAL_FILE, ExecutionKind.EVENT_LOG}


class QueryableExecutor:
    name = "sqlite-read-only"

    def supports(self, source: AnalysisSource, plan: AnalysisPlan) -> bool:
        return source.execution_kind == ExecutionKind.QUERYABLE


class OdbcExecutor:
    """DSN 전용 ODBC 실행기를 원격 API로 취급하지 않고 고른다."""

    name = "odbc-read-only"

    def supports(self, source: AnalysisSource, plan: AnalysisPlan) -> bool:
        return source.execution_kind == ExecutionKind.ODBC


class DirectDatabaseExecutor:
    """설정된 DSN 없이 host/port/database 커넥터를 고른다."""

    name = "direct-rdb-read-only"

    def supports(self, source: AnalysisSource, plan: AnalysisPlan) -> bool:
        return source.execution_kind == ExecutionKind.DIRECT_DATABASE


class RemoteExecutor:
    name = "remote"

    def supports(self, source: AnalysisSource, plan: AnalysisPlan) -> bool:
        return source.execution_kind == ExecutionKind.REMOTE and source.remote_client is not None


class ExecutorRegistry:
    """파일 이름이 아니라 런타임 요구로 실행기를 고른다."""

    def __init__(self, executors: Sequence[AnalysisExecutor] | None = None) -> None:
        self._executors = list(executors or (DuckDbExecutor(), QueryableExecutor(), OdbcExecutor(), DirectDatabaseExecutor(), RemoteExecutor()))

    def select(self, source: AnalysisSource, plan: AnalysisPlan) -> AnalysisExecutor:
        for executor in self._executors:
            if executor.supports(source, plan):
                return executor
        raise UnsupportedAnalysisError(
            f"No executor is registered for source '{source.metadata.source_id}' with execution kind '{source.execution_kind.value}'."
        )


@dataclass(frozen=True)
class DuckDbResourcePolicy:
    """선택적 명시 한도. 일반 로컬 분석은 DuckDB 기본값을 따른다."""

    memory_limit: str | None = None
    execution_timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.memory_limit is not None and not self.memory_limit.strip():
            raise AnalysisError("DuckDB memory limit must be non-empty when configured.")
        if self.execution_timeout_seconds is not None and self.execution_timeout_seconds <= 0:
            raise AnalysisError("DuckDB timeout must be positive when configured.")


@dataclass(frozen=True)
class SqliteResourcePolicy:
    """선택적 명시 timeout. 일반 읽기 전용 질의에는 시간 제한이 없다."""

    execution_timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.execution_timeout_seconds is not None and self.execution_timeout_seconds <= 0:
            raise AnalysisError("SQLite execution timeout must be positive when configured.")
