"""분석 planner와 결정적 실행기가 공유하는 typed 모델."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Protocol

from analysis_contracts import AnalysisSourceMetadata
from analysis_limits import DEFAULT_RESULT_ROWS, MAX_ANSWER_ROWS, MAX_RESULT_ROWS


class AnalysisError(ValueError):
    """사용자에게 보여도 안전한 분석 계획·실행 오류.

    ``correctable``: 질의를 다시 쓰면 풀릴 수 있는 오류인지. 실행 루프(``analysis_agent``)는 이 값으로만 모델에게 다시 물을지
    정한다: 같은 질의를 다시 써도 그대로인 오류로 모델 호출과 실행 시간을 쓰지 않는다."""

    correctable = True


class UnsupportedAnalysisError(AnalysisError):
    """소스가 연산을 지원하지 못할 때 실행 전에 발생한다."""


class SourceConnectionError(AnalysisError):
    """원본 DB에 연결하지 못했거나 실행 중에 연결이 끊겼다. 대시보드 새로 고침은 같은 연결을 쓰는 다른 카드를 다시 시도하지 않는다."""

    correctable = False


class AnalysisTimeLimitError(AnalysisError):
    """질의가 시간 한도를 넘어 멈췄다. 어느 엔진이든 이 문장 하나로 알린다."""

    correctable = False

    def __init__(self, seconds: float) -> None:
        super().__init__(f"The query ran longer than {int(seconds)} seconds and was stopped.")


class ValueTypeMismatchError(AnalysisError):
    """필드의 저장 타입이 담을 수 없는 값과 비교하는 필터(숫자 필드에 텍스트)."""

    def __init__(self) -> None:
        super().__init__("A filter value does not match the type of its field (for example text compared with numbers). Use a value of the field's type.")


class AnalysisOperationType(str, Enum):
    FILTER = "filter"
    PROJECT = "project"
    AGGREGATE = "aggregate"
    GROUP_BY = "group_by"
    RANK = "rank"
    COMPARE = "compare"
    JOIN = "join"
    TIMESERIES = "timeseries"
    DISTRIBUTION = "distribution"
    CORRELATION = "correlation"
    SEARCH = "search"
    PATTERN_SEARCH = "pattern_search"
    RATIO = "ratio"
    # 모델이 소스의 SQL dialect로 쓴 읽기 전용 질의 하나(sql_runner). 항상 유일한 연산이다.
    SQL = "sql"
    # 모델이 쓴 MongoDB 읽기 전용 집계 하나(mongo_runner). 항상 유일한 연산이다.
    PIPELINE = "pipeline"


class ExecutionKind(str, Enum):
    LOCAL_FILE = "local_file"
    QUERYABLE = "queryable"
    ODBC = "odbc"
    DIRECT_DATABASE = "direct_database"
    # 문서형 데이터베이스(MongoDB)의 컬렉션 하나. table은 컬렉션 이름이다.
    DOCUMENT_DATABASE = "document_database"
    EVENT_LOG = "event_log"
    REMOTE = "remote"


class AnalysisCoverage(str, Enum):
    FULL = "FULL"
    SAMPLED = "SAMPLED"
    TIME_WINDOWED = "TIME_WINDOWED"




@dataclass(frozen=True)
class AnalysisOperation:
    """AnalysisPlan 안의 실행 불가능한 JSON 형태 연산 하나."""

    operation: AnalysisOperationType
    parameters: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.parameters, Mapping):
            raise AnalysisError("Analysis operation parameters must be an object.")


@dataclass(frozen=True)
class AnalysisPlan:
    source_ids: tuple[str, ...]
    operations: tuple[AnalysisOperation, ...]
    result_limit: int = DEFAULT_RESULT_ROWS
    source_operations: Mapping[str, tuple[AnalysisOperation, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.source_ids or any(not source_id.strip() for source_id in self.source_ids):
            raise AnalysisError("An AnalysisPlan needs at least one source ID.")
        if len(set(self.source_ids)) != len(self.source_ids):
            raise AnalysisError("AnalysisPlan source IDs must be unique.")
        if not self.operations:
            raise AnalysisError("An AnalysisPlan needs at least one operation.")
        if not isinstance(self.source_operations, Mapping) or any(key not in self.source_ids for key in self.source_operations):
            raise AnalysisError("Source operations must reference participating sources.")
        for operations in self.source_operations.values():
            if not operations or any(op.operation not in {AnalysisOperationType.FILTER, AnalysisOperationType.PROJECT, AnalysisOperationType.AGGREGATE, AnalysisOperationType.GROUP_BY} for op in operations):
                raise AnalysisError("Source stages support filter, project and aggregate operations only.")
        if not 1 <= self.result_limit <= MAX_RESULT_ROWS:
            raise AnalysisError(f"Analysis result_limit must be between 1 and {MAX_RESULT_ROWS}.")
        if any(item.operation == AnalysisOperationType.JOIN for item in self.operations) and len(self.source_ids) < 2:
            raise AnalysisError("A join AnalysisPlan needs two source IDs.")

    @property
    def primary_source_id(self) -> str:
        return self.source_ids[0]


@dataclass(frozen=True)
class AnalysisResult:
    """제한된 출력과 결정적 실행 근거."""

    source_ids: tuple[str, ...]
    executor: str
    columns: tuple[str, ...]
    rows: tuple[Mapping[str, Any], ...]
    row_limit: int
    truncated: bool
    scanned_rows: int
    scan_limited: bool
    applied_operations: tuple[AnalysisOperationType, ...]
    coverage: AnalysisCoverage = AnalysisCoverage.FULL
    execution_detail: Mapping[str, Any] = field(default_factory=dict)
    row_count: int = 0
    # 실행기가 읽은 경우, 첫 페이지 뒤의 전체 결과(최대 MAX_ANSWER_ROWS행). 답과
    # 차트는 이것으로 만든다(``whole()``). 저장하거나 보내지 않으며, ``complete_truncated``는 행이 더 있었음을 뜻한다.
    complete_rows: tuple[Mapping[str, Any], ...] | None = None
    complete_truncated: bool = False

    def __post_init__(self) -> None:
        if not 1 <= self.row_limit <= MAX_ANSWER_ROWS or len(self.rows) > self.row_limit:
            raise AnalysisError("AnalysisResult exceeds its bounded row limit.")
        if self.complete_rows is not None and len(self.complete_rows) > MAX_ANSWER_ROWS:
            raise AnalysisError("AnalysisResult exceeds its bounded row limit.")
        if self.scan_limited:
            raise AnalysisError("General analysis results cannot silently use a scan limit.")
        if self.row_count < 0 or (self.row_count and self.row_count < len(self.rows)):
            raise AnalysisError("AnalysisResult row_count is invalid.")

    def whole(self) -> "AnalysisResult":
        """답과 차트가 읽는 결과: 읽은 모든 행(최대 MAX_ANSWER_ROWS)이며, 더 있었을 때만 truncated다.
        전체 행이 없는 결과는 그대로 반환한다."""
        if self.complete_rows is None:
            return self
        from dataclasses import replace

        return replace(self, rows=self.complete_rows, row_limit=max(1, len(self.complete_rows)), truncated=self.complete_truncated,
                       complete_rows=None, complete_truncated=False)


class RemoteAnalysisClient(Protocol):
    def execute_analysis(self, plan: AnalysisPlan, result_limit: int) -> AnalysisResult:
        """계획을 내려보내고 ``result_limit``행 이하만 반환한다."""


@dataclass(frozen=True)
class AnalysisSource:
    """런타임 소스 접근은 planner에게 안전한 메타데이터와 분리해 둔다."""

    metadata: AnalysisSourceMetadata
    execution_kind: ExecutionKind
    location: str | None = None
    table: str | None = None
    format_hint: str | None = None
    text_encoding: str | None = None
    # ODBC 런타임 접근은 일부러 DSN 참조만 쓰고 연결 문자열은
    # 쓰지 않는다. 그 발견과 저장은 데스크톱이 맡는다.
    dsn: str | None = None
    dialect: str | None = None
    database_config: Mapping[str, Any] | None = None
    database_password: str | None = field(default=None, repr=False, compare=False)
    remote_client: RemoteAnalysisClient | None = None

    def __post_init__(self) -> None:
        if self.execution_kind in {ExecutionKind.LOCAL_FILE, ExecutionKind.EVENT_LOG, ExecutionKind.QUERYABLE} and not self.location:
            raise AnalysisError("A local or queryable AnalysisSource needs a location.")
        if self.execution_kind == ExecutionKind.QUERYABLE and not self.table:
            raise AnalysisError("A queryable AnalysisSource needs a table name.")
        if self.execution_kind == ExecutionKind.ODBC:
            if not self.dsn:
                raise AnalysisError("An ODBC AnalysisSource needs a DSN reference.")
            if not self.table:
                raise AnalysisError("An ODBC AnalysisSource needs a table name.")
            if self.location is not None:
                raise AnalysisError("An ODBC AnalysisSource accepts a DSN reference, not a source location or connection string.")
        if self.execution_kind == ExecutionKind.DIRECT_DATABASE:
            if not self.database_config or self.database_password is None or not self.table:
                raise AnalysisError("A direct database AnalysisSource needs a registered connection and table.")
            if self.location is not None or self.dsn is not None:
                raise AnalysisError("A direct database AnalysisSource accepts a registered connection, not a local path or DSN.")
        if self.execution_kind == ExecutionKind.DOCUMENT_DATABASE:
            if not self.database_config or self.database_password is None or not self.table:
                raise AnalysisError("A document database AnalysisSource needs a registered connection and collection.")
            if self.location is not None or self.dsn is not None:
                raise AnalysisError("A document database AnalysisSource accepts a registered connection, not a local path or DSN.")
        if self.execution_kind == ExecutionKind.REMOTE and self.remote_client is None:
            raise AnalysisError("A remote AnalysisSource needs a provider executor.")
