"""AIDA의 typed 분석 경계 뒤에 있는 읽기 전용 ODBC 실행.

설정된 Windows DSN 참조만 이 모듈에 닿는다. 연결 문자열, credential,
계획에서 온 임의의 SQL은 받지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from datetime import date, datetime, time as time_value
from decimal import Decimal
from enum import Enum
import re
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

import duckdb

from analysis_contracts import SourceField
from analysis_models import (
    AnalysisCoverage,
    AnalysisError,
    AnalysisOperation,
    AnalysisOperationType,
    AnalysisPlan,
    AnalysisResult,
    AnalysisSource,
    SourceConnectionError,
    UnsupportedAnalysisError,
)
from query_safety import (
    EMPTY_OPERATORS,
    QUANTILES,
    aggregate_aliases,
    aggregate_specs,
    _string_list_parameter,
    _string_list_parameter_from,
    _string_parameter,
    _string_parameter_from,
)

try:  # 패키징된 sidecar 의존성이 없어도 소스 테스트가 돌게 한다.
    import pyodbc  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised by the package build environment.
    pyodbc = None  # type: ignore[assignment]


# 전송 크기는 일부러 소스 행이나 바이트 상한이 아니다. ODBC 단계는
# 정확한 여러 소스 join 전에 모든 batch를 임시 Parquet으로 흘려보낸다.
_ODBC_TRANSFER_BATCH_ROWS = 1_000
_SAFE_DSN_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class OdbcFailureKind(str, Enum):
    """드라이버 진단을 위한 고정된 비민감 분류."""

    DRIVER_OR_DSN = "driver_or_dsn"
    NETWORK = "network"
    AUTHENTICATION = "authentication"
    TLS = "tls"
    CANCELLED = "cancelled"
    QUERY = "query"


@dataclass(frozen=True)
class OdbcDialect:
    """AIDA가 지금 DBMS별로 인증하는 작고 명시적인 SQL 범위."""

    key: str
    identifier_open: str
    identifier_close: str
    pagination: str
    text_cast_type: str
    aggregate_numeric_cast: str | None = None
    parameter_marker: str = "?"
    # 인증된 DBMS profile은 시간 버킷을 합성한다(``time_bucket_expression`` 참고).
    # 다른 profile은 parameter화한 FILTER 연산으로 시간 범위를 표현하고
    # 이미 기간으로 묶인 시간 컬럼을 보통처럼 그룹으로 묶는다.
    time_bucket_behavior: str = "pre_bucketed_only"

    @property
    def supported_operations(self) -> frozenset[AnalysisOperationType]:
        operations = {
            AnalysisOperationType.FILTER,
            AnalysisOperationType.PROJECT,
            AnalysisOperationType.AGGREGATE,
            AnalysisOperationType.GROUP_BY,
            AnalysisOperationType.RATIO,
        }
        if self.time_bucket_behavior == "native_bucket":
            operations.add(AnalysisOperationType.TIMESERIES)
        return frozenset(operations)

    def time_bucket_expression(self, unit: str, quoted_field: str) -> str:
        """날짜/시간 컬럼을 정렬 가능한 텍스트 라벨로 바꾸는 SQL을 돌려준다.

        라벨은 ``YYYY``, ``YYYY-MM``, ``YYYY-MM-DD``, ``YYYY-MM-DD HH``이므로
        모든 인증된 DBMS가 같은 그룹 키와 사전순 순서를 낸다.
        """

        if self.time_bucket_behavior != "native_bucket":
            raise UnsupportedAnalysisError(
                f"ODBC dialect '{self.key}' cannot bucket time values; group a pre-bucketed time column instead."
            )
        if unit not in _TIME_BUCKET_UNITS:
            raise AnalysisError("Time bucket must be hour, day, month, or year.")
        postgres_format, mysql_format, (length, style) = _TIME_BUCKET_UNITS[unit]
        if self.key == "postgresql":
            return f"to_char({quoted_field}, '{postgres_format}')"
        if self.key == "bigquery":
            # DATETIME으로 바꾸면 TIMESTAMP는 질의의 기본 시간대(사용자 시간대, bigquery_source)로 읽힌다.
            return f"FORMAT_DATETIME('{mysql_format}', CAST({quoted_field} AS DATETIME))"
        if self.key in {"mysql", "mariadb"}:
            # PyMySQL의 %s parameter 방식은 SQL 텍스트의 literal %를 placeholder로 본다.
            if self.parameter_marker == "%s":
                mysql_format = mysql_format.replace("%", "%%")
            return f"DATE_FORMAT({quoted_field}, '{mysql_format}')"
        # SQL Server: style 23은 yyyy-mm-dd, style 121은 yyyy-mm-dd hh:mi:ss.mmm.
        return f"CONVERT(VARCHAR({length}), {quoted_field}, {style})"

    def quote_identifier(self, value: str) -> str:
        if not _safe_identifier_part(value):
            raise AnalysisError("ODBC source identifiers must be registered safe identifiers.")
        if self.key == "bigquery":
            from bigquery_source import quote_identifier

            return quote_identifier(value)
        escaped = value.replace(self.identifier_close, self.identifier_close * 2)
        return f"{self.identifier_open}{escaped}{self.identifier_close}"

    def qualified_parts(self, catalog: str, schema: str, table: str) -> tuple[str, ...]:
        """이 DBMS 계열에서 동작한다고 알려진 이름 한정 형식만 쓴다."""

        if self.key == "sqlserver":
            return tuple(part for part in (catalog, schema, table) if part)
        if self.key == "postgresql":
            # PostgreSQL의 catalog는 별도 데이터베이스라서 relation 참조의
            # 접두어가 될 수 없다. 활성 DSN 데이터베이스가 그 범위를 가진다.
            return tuple(part for part in (schema, table) if part)
        if self.key in {"mysql", "mariadb"}:
            # ODBC catalog는 MySQL 데이터베이스 이름이다. 어떤 드라이버는 그것을
            # schema에 넣으므로 namespace 구성요소를 정확히 하나만 고른다.
            return tuple(part for part in (catalog or schema, table) if part)
        if self.key in {"sqlite", "bigquery"}:
            # BigQuery: dataset.table(프로젝트는 연결이 정한다).
            return tuple(part for part in (schema, table) if part)
        # 알 수 없는 ODBC DBMS는 여러 부분으로 된 테이블 이름을 지원하지 않을 수 있다.
        # 등록된 테이블은 여전히 인용하지만 catalog/schema는 추측하지 않는다.
        return (table,)

    def bounded_statement(
        self,
        statement: str,
        *,
        row_limit: int,
        page: int,
        page_size: int | None = None,
        order_by: str | None = None,
    ) -> tuple[str | None, tuple[int, ...]]:
        """DBMS pagination SQL을 돌려주거나, 일반 ODBC에는 cursor streaming을 요청한다.

        ``row_limit``은 다음 페이지를 알아내기 위해 ``page_size``보다 하나 클 수 있다.
        offset은 항상 페이지 단위로 늘어난다. ``order_by``는 그룹 결과를 페이지 사이에서
        안정된 순서로 유지한다.
        """

        offset = page * (page_size or row_limit)
        if self.pagination == "limit_offset":
            ordering = f" ORDER BY {order_by}" if order_by else ""
            return (
                f"SELECT * FROM ({statement}) AS bounded_result{ordering} LIMIT {self.parameter_marker} OFFSET {self.parameter_marker}",
                (row_limit, offset),
            )
        if self.pagination == "offset_fetch":
            return (
                "SELECT * FROM "
                f"({statement}) AS bounded_result ORDER BY {order_by or '(SELECT 0)'} "
                f"OFFSET {self.parameter_marker} ROWS FETCH NEXT {self.parameter_marker} ROWS ONLY",
                (offset, row_limit),
            )
        if self.pagination == "cursor":
            return None, ()
        raise UnsupportedAnalysisError("The configured ODBC dialect has no safe pagination adapter.")


# 단위 -> (PostgreSQL to_char, MySQL DATE_FORMAT, SQL Server (CONVERT 길이, style))
_TIME_BUCKET_UNITS: Mapping[str, tuple[str, str, tuple[int, int]]] = {
    "year": ("YYYY", "%Y", (4, 23)),
    "month": ("YYYY-MM", "%Y-%m", (7, 23)),
    "day": ("YYYY-MM-DD", "%Y-%m-%d", (10, 23)),
    "hour": ("YYYY-MM-DD HH24", "%Y-%m-%d %H", (13, 121)),
}

# 일반 profile은 vendor별 LIMIT 문법을 추측하지 않고 일부러 cursor streaming을
# 쓴다. ANSI 부분집합은 돌릴 수 있지만 인증된 DBMS 통합이라고
# 주장하지 않는다.
ODBC_DIALECTS: Mapping[str, OdbcDialect] = {
    "generic": OdbcDialect("generic", '"', '"', "cursor", "VARCHAR(4000)"),
    "sqlite": OdbcDialect("sqlite", '"', '"', "limit_offset", "TEXT", "REAL"),
    "sqlserver": OdbcDialect("sqlserver", "[", "]", "offset_fetch", "VARCHAR(MAX)", "FLOAT", time_bucket_behavior="native_bucket"),
    "postgresql": OdbcDialect("postgresql", '"', '"', "limit_offset", "TEXT", "DOUBLE PRECISION", time_bucket_behavior="native_bucket"),
    "mysql": OdbcDialect("mysql", "`", "`", "limit_offset", "CHAR", "DOUBLE", time_bucket_behavior="native_bucket"),
    "mariadb": OdbcDialect("mariadb", "`", "`", "limit_offset", "CHAR", "DOUBLE", time_bucket_behavior="native_bucket"),
    # 직접 연결(bigquery_source)만 쓴다. ODBC 드라이버로는 연결하지 않는다.
    "bigquery": OdbcDialect("bigquery", "`", "`", "limit_offset", "STRING", "FLOAT64", time_bucket_behavior="native_bucket"),
}


def resolve_odbc_dialect(value: str | None) -> OdbcDialect:
    """데스크톱 DBMS 메타데이터를 일부러 작게 둔 capability profile로 대응시킨다."""

    if value is None:
        return ODBC_DIALECTS["generic"]
    normalized = " ".join(value.strip().lower().split())
    if not normalized:
        return ODBC_DIALECTS["generic"]
    if normalized in ODBC_DIALECTS:
        return ODBC_DIALECTS[normalized]
    if normalized in {"mssql", "sql server", "microsoft sql server", "azure sql", "azure sql database"}:
        return ODBC_DIALECTS["sqlserver"]
    if "sql server" in normalized or "azure sql" in normalized:
        return ODBC_DIALECTS["sqlserver"]
    if normalized in {"postgres", "postgresql"} or "postgresql" in normalized:
        return ODBC_DIALECTS["postgresql"]
    if "mariadb" in normalized:
        return ODBC_DIALECTS["mariadb"]
    if "mysql" in normalized:
        return ODBC_DIALECTS["mysql"]
    if "sqlite" in normalized:
        return ODBC_DIALECTS["sqlite"]
    return ODBC_DIALECTS["generic"]


def validate_dsn_reference(value: str | None) -> str:
    """DSN 이름만 받아서 credential이 든 연결 문자열이 새어 들어오지 않게 한다."""

    if not isinstance(value, str):
        raise AnalysisError("ODBC analysis requires the name of a configured Windows DSN.")
    dsn = value.strip()
    if (
        not dsn
        or dsn != value
        or len(dsn) > 255
        or _SAFE_DSN_CONTROL.search(dsn)
        or any(character in dsn for character in ("=", ";", "{", "}"))
        or "://" in dsn
    ):
        raise AnalysisError(
            "ODBC analysis requires the name of a configured Windows DSN, not a connection string or credentials."
        )
    return dsn


class OdbcSqlCompiler:
    """닫힌 계획 어휘를 parameter화한 단일 소스 ODBC SQL로 컴파일한다."""

    def __init__(self, plan: AnalysisPlan, source: AnalysisSource, *, parameter_marker: str = "?") -> None:
        if len(plan.source_ids) != 1:
            raise UnsupportedAnalysisError("ODBC analysis currently compiles one source at a time.")
        self.plan = plan
        self.source = source
        if parameter_marker not in {"?", "%s"}:
            raise AnalysisError("Database SQL parameter style is unsupported.")
        self.dialect = dataclass_replace(
            resolve_odbc_dialect(source.dialect),
            parameter_marker=parameter_marker,
        )
        # 집계 alias -> 그 사분위수를 담는 window 컬럼(SQL Server, MariaDB).
        self._window_quantiles: dict[str, str] = {}
        self.parameters: list[Any] = []
        self.source_fields = tuple(field.name for field in source.metadata.fields)

    @property
    def source_count_sql(self) -> str:
        return f"SELECT COUNT(*) FROM {self._qualified_table()}"

    def compile(self) -> tuple[str, list[Any]]:
        current = f"SELECT * FROM {self._qualified_table()}"
        for operation in self.plan.operations:
            if operation.operation not in self.dialect.supported_operations:
                raise UnsupportedAnalysisError(
                    f"ODBC dialect '{self.dialect.key}' does not support {operation.operation.value} analysis yet."
                )
            current = self._compile_operation(current, operation)
        return current, list(self.parameters)

    @property
    def result_order_by(self) -> str | None:
        """페이지로 나뉜 바깥 질의에만 적용하는, 그룹 결과의 안정된 순서.

        안쪽 문장에는 ORDER BY를 두지 않는다(SQL Server는 count wrapper 안에서 거부한다).
        마지막 GROUP_BY/TIMESERIES 뒤의 연산을 따라 컬럼을 추적한다. 모든 그룹 키가 남아 있으면
        (예: FILTER) 키가 페이지 순서를 정한다. PROJECT가 하나를 빼면 모든 출력 컬럼이 정하므로,
        같다고 비교되는 행은 페이지 사이에서 구분되지 않는다.
        """

        columns = list(self.source_fields)
        keys: list[str] | None = None
        for operation in self.plan.operations:
            kind = operation.operation
            if kind == AnalysisOperationType.PROJECT:
                columns = list(_string_list_parameter(operation, "fields"))
            elif kind == AnalysisOperationType.AGGREGATE:
                columns, keys = aggregate_aliases(kind, operation.parameters), None
            elif kind in {AnalysisOperationType.GROUP_BY, AnalysisOperationType.TIMESERIES}:
                keys = list(_string_list_parameter_from(operation.parameters, "fields"))
                columns = [*keys, *aggregate_aliases(kind, operation.parameters)]
            elif kind == AnalysisOperationType.RATIO:
                columns = [*columns, _string_parameter(operation, "as")]
        if keys is None:
            return None
        ordering = keys if all(key in columns for key in keys) else columns
        return ", ".join(self.dialect.quote_identifier(column) for column in ordering)

    def _qualified_table(self) -> str:
        relational = self.source.metadata.relational_metadata
        if relational is not None and relational.table:
            if self.source.table != relational.table:
                raise AnalysisError("ODBC source table does not match its registered relational metadata.")
            parts = self.dialect.qualified_parts(
                relational.catalog,
                relational.schema,
                relational.table,
            )
        else:
            assert self.source.table is not None
            parts = (self.source.table,)
        quoted = [self.dialect.quote_identifier(part) for part in parts if part]
        if not quoted:
            raise AnalysisError("ODBC analysis source has no registered table identifier.")
        return ".".join(quoted)

    def _compile_operation(self, current: str, operation: AnalysisOperation) -> str:
        # MySQL/MariaDB와 SQL Server는 alias 없는 파생 테이블을 거부하고,
        # 16 이전 PostgreSQL도 그렇기 때문에 모든 중첩 단계에 alias를 붙인다.
        relation = f"({current}) AS {self.dialect.quote_identifier('aida_stage')}"
        if operation.operation == AnalysisOperationType.FILTER:
            return f"SELECT * FROM {relation} WHERE {self._filter_expression(operation)}"
        if operation.operation == AnalysisOperationType.PROJECT:
            fields = _string_list_parameter(operation, "fields")
            return f"SELECT {', '.join(self.dialect.quote_identifier(field) for field in fields)} FROM {relation}"
        if operation.operation in {AnalysisOperationType.AGGREGATE, AnalysisOperationType.GROUP_BY, AnalysisOperationType.TIMESERIES}:
            relation = self._with_window_quantiles(relation, operation)
        if operation.operation == AnalysisOperationType.AGGREGATE:
            return f"SELECT {self._measures(operation.operation, operation.parameters)} FROM {relation}"
        if operation.operation in {AnalysisOperationType.GROUP_BY, AnalysisOperationType.TIMESERIES}:
            return self._group_statement(relation, operation.parameters, operation.operation)
        if operation.operation == AnalysisOperationType.RATIO:
            numerator = self._number(self.dialect.quote_identifier(_string_parameter(operation, "numerator")))
            denominator = self._number(self.dialect.quote_identifier(_string_parameter(operation, "denominator")))
            alias = self.dialect.quote_identifier(_string_parameter(operation, "as"))
            # 분모가 0이면 비율은 빈 값(NULL).
            return f"SELECT {self.dialect.quote_identifier('aida_stage')}.*, {numerator} / NULLIF({denominator}, 0) AS {alias} FROM {relation}"
        raise UnsupportedAnalysisError(
            f"ODBC dialect '{self.dialect.key}' does not support {operation.operation.value} analysis yet."
        )

    def _with_window_quantiles(self, relation: str, operation: AnalysisOperation) -> str:
        """SQL Server와 MariaDB: 사분위수마다 window 컬럼 하나를 가진 단계로, 연산의 그룹에 대한
        PERCENTILE_CONT(테이블 전체 집계면 partition 없음). 다른 dialect는 단계를 그대로 둔다."""
        specs = [spec for spec in aggregate_specs(operation.operation, operation.parameters) if str(spec.get("function", "")).lower() in QUANTILES]
        if not specs or self.dialect.key not in {"sqlserver", "mariadb"}:
            return relation
        if any(spec.get("where") for spec in specs):
            raise UnsupportedAnalysisError(f"ODBC dialect '{self.dialect.key}' cannot compute a quartile with a condition.")
        fields = _string_list_parameter_from(operation.parameters, "fields") if operation.operation != AnalysisOperationType.AGGREGATE else []
        bucket = operation.parameters.get("bucket")
        keys = [self.dialect.quote_identifier(field) for field in fields]
        if bucket is not None and keys:
            keys[0] = self.dialect.time_bucket_expression(str(bucket), keys[0])
        partition = f"PARTITION BY {', '.join(keys)}" if keys else ""
        stage = self.dialect.quote_identifier("aida_stage")
        windows = []
        for index, spec in enumerate(specs):
            column = f"aida_quantile_{index}"
            alias = spec.get("as", f"{spec['function'].lower()}_{spec['field']}")
            self._window_quantiles[str(alias)] = column
            value = self._number(self.dialect.quote_identifier(str(spec["field"])))
            windows.append(f"PERCENTILE_CONT({QUANTILES[str(spec['function']).lower()]}) WITHIN GROUP (ORDER BY {value}) OVER ({partition}) "
                           f"AS {self.dialect.quote_identifier(column)}")
        return f"(SELECT {stage}.*, {', '.join(windows)} FROM {relation}) AS {self.dialect.quote_identifier('aida_quantiles')}"

    def _has_value(self, field: str) -> str:
        """필드에 값이 있음: NULL이 아니고, trim했을 때 빈 텍스트가 아니다."""
        return f"NULLIF(LTRIM(RTRIM(CAST({field} AS {self.dialect.text_cast_type}))), '') IS NOT NULL"

    def _filter_expression(self, operation: AnalysisOperation) -> str:
        return self._condition(operation.parameters, self.parameters)

    def _condition(self, condition: Mapping[str, Any], parameters: list[Any]) -> str:
        """필터 조건. 값은 SQL에 나오는 순서대로 ``parameters``에 들어간다."""
        field = self.dialect.quote_identifier(_string_parameter_from(condition, "field"))
        operator = _string_parameter_from(condition, "operator")
        value = condition.get("value")
        comparisons = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
        if operator in comparisons:
            parameters.append(value)
            return f"{field} {comparisons[operator]} {self.dialect.parameter_marker}"
        if operator in EMPTY_OPERATORS:
            return f"NOT ({self._has_value(field)})" if operator == "is_empty" else self._has_value(field)
        if operator in {"contains", "starts_with"}:
            parameters.append(f"{'%' if operator == 'contains' else ''}{str(value).lower()}%")
            return f"LOWER(CAST({field} AS {self.dialect.text_cast_type})) LIKE {self.dialect.parameter_marker}"
        if operator == "in":
            if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not value:
                raise AnalysisError("A filter with operator 'in' needs a non-empty array value.")
            parameters.extend(value)
            return f"{field} IN ({', '.join(self.dialect.parameter_marker for _ in value)})"
        raise AnalysisError(f"Unsupported filter operator '{operator}'.")

    def _number(self, expression: str) -> str:
        # 인증된 profile은 차트에 안전한 부동소수 타입으로 cast한다. 일반 ODBC는 지원되지 않는
        # cast 문법을 추측하지 않고 원래 타입을 유지한다.
        cast = self.dialect.aggregate_numeric_cast
        return f"CAST({expression} AS {cast})" if cast is not None else expression

    def _measures(self, kind: AnalysisOperationType, parameters: Mapping[str, Any]) -> str:
        """집계나 그룹 연산의 select 목록. select 목록의 조건 값은 SQL 텍스트에서 안쪽 문장의 값보다
        앞에 오므로 그 앞에 넣는다."""
        selected: list[Any] = []
        specs = aggregate_specs(kind, parameters)
        measures = [self._aggregate_expression(spec, selected) for spec in specs] or [f"COUNT(*) AS {self.dialect.quote_identifier('count')}"]
        self.parameters[:0] = selected
        return ", ".join(measures)

    def _aggregate_expression(self, parameters: Mapping[str, Any], selected: list[Any]) -> str:
        field_name = _string_parameter_from(parameters, "field")
        field = self.dialect.quote_identifier(field_name)
        function = _string_parameter_from(parameters, "function").lower()
        alias = parameters.get("as", f"{function}_{field_name}")
        if not isinstance(alias, str) or not alias:
            raise AnalysisError("Aggregate alias must be a non-empty string.")
        where = parameters.get("where")
        # 조건은 그것을 만족하는 행만 세거나 더한다(ELSE 없는 CASE는 NULL이 되고 집계는 건너뛴다).
        condition = self._condition(where, selected) if isinstance(where, Mapping) else None
        if function == "count":
            # COUNT(field)처럼 필드에 값이 있는 행을 세며, 빈 텍스트는 값이 없는 것으로 본다.
            counted = f"({condition}) AND {self._has_value(field)}" if condition else self._has_value(field)
            expression = f"COUNT(CASE WHEN {counted} THEN 1 END)"
        elif function in {"sum", "avg"}:
            value = self._number(field)
            expression = f"{function.upper()}({f'CASE WHEN {condition} THEN {value} END' if condition else value})"
            if condition and function == "sum":
                # 조건을 만족하는 행이 없으면 합계는 알 수 없음이 아니라 0이다(아무것도 없는 평균은 비어 있다).
                expression = f"COALESCE({expression}, 0)"
        elif function in {"min", "max"}:
            expression = f"{function.upper()}({f'CASE WHEN {condition} THEN {field} END' if condition else field})"
        elif function in QUANTILES:
            value = self._number(field)
            if self.dialect.key == "postgresql":
                ordered = f"CASE WHEN {condition} THEN {value} END" if condition else value
                expression = f"PERCENTILE_CONT({QUANTILES[function]}) WITHIN GROUP (ORDER BY {ordered})"
            elif alias in self._window_quantiles:
                # SQL Server와 MariaDB는 PERCENTILE_CONT를 window로만 가진다: 그룹의 각 행이 그룹의
                # 값을 담으므로(_with_window_quantiles) 어느 행이든 그 값이다.
                expression = f"MAX({self.dialect.quote_identifier(self._window_quantiles[alias])})"
            else:
                raise UnsupportedAnalysisError(f"ODBC dialect '{self.dialect.key}' cannot compute quartiles (p25, median, p75).")
        else:
            raise AnalysisError(f"Unsupported aggregate function '{function}'.")
        return f"{expression} AS {self.dialect.quote_identifier(alias)}"

    def _group_statement(self, relation: str, parameters: Mapping[str, Any], kind: AnalysisOperationType) -> str:
        fields = _string_list_parameter_from(parameters, "fields")
        bucket = parameters.get("bucket")
        if bucket is not None:
            # 기간으로 묶는 TIMESERIES는 첫(시간) 컬럼으로 묶는다. 라벨은 컬럼 이름을 유지해서
            # 차트와 근거가 같은 필드를 가리킨다. 뒤의 필드는
            # 저장된 그대로 묶는 분할이다(예: 월 x 지역).
            if not fields or not isinstance(bucket, str):
                raise AnalysisError("A time bucket needs one time field first and a unit name.")
            key = self.dialect.quote_identifier(fields[0])
            bucket_expression = self.dialect.time_bucket_expression(bucket, key)
            breakdown = [self.dialect.quote_identifier(field) for field in fields[1:]]
            selected = [f"{bucket_expression} AS {key}", *breakdown]
            group_keys = ", ".join([bucket_expression, *breakdown])
        else:
            selected = [self.dialect.quote_identifier(field) for field in fields]
            group_keys = ", ".join(self.dialect.quote_identifier(field) for field in fields)
        selected.append(self._measures(kind, parameters))
        # 결과 행 수에 쓰는 이식성 있는 `SELECT COUNT(*) FROM (<query>)` wrapper 안에서도
        # 컴파일된 그룹 질의가 유효하게 유지되게 한다.
        # SQL Server는 TOP/OFFSET과 함께가 아니면 그 파생 테이블 안의 ORDER BY를
        # 거부하므로, 표시 순서는 가능한 곳에서 dialect pagination으로만
        # 적용한다.
        return f"SELECT {', '.join(selected)} FROM {relation} GROUP BY {group_keys}"


def execute_odbc(
    engine: Any,
    plan: AnalysisPlan,
    source: AnalysisSource,
    executor: Any,
    page: int,
    include_row_count: bool,
) -> AnalysisResult:
    """읽기 전용 ODBC 계획을 실행하고 최종 UI 행만 메모리에 둔다."""

    dsn = validate_dsn_reference(source.dsn)
    compiler = OdbcSqlCompiler(plan, source)
    statement, parameters = compiler.compile()
    result_count_statement = _result_count_statement(statement)
    engine.guard.validate_compiled_sql(statement)
    engine.guard.validate_compiled_sql(compiler.source_count_sql)
    engine.guard.validate_compiled_sql(result_count_statement)

    started = time.monotonic()
    connection = _open_odbc_connection(dsn)
    try:
        source_count = _scalar(connection, compiler.source_count_sql, ()) if include_row_count else 0
        row_count = _scalar(connection, result_count_statement, parameters) if include_row_count else 0
        fetch_limit = plan.result_limit if include_row_count else plan.result_limit + 1
        bounded_statement, pagination_parameters = compiler.dialect.bounded_statement(
            statement,
            row_limit=fetch_limit,
            page=page,
            page_size=plan.result_limit,
            order_by=compiler.result_order_by,
        )
        cursor = connection.cursor()
        try:
            if bounded_statement is None:
                _execute(cursor, statement, parameters)
                _skip_cursor_rows(cursor, page * plan.result_limit)
            else:
                engine.guard.validate_compiled_sql(bounded_statement)
                _execute(cursor, bounded_statement, [*parameters, *pagination_parameters])
            columns = tuple(column[0] for column in cursor.description or ())
            records = tuple(cursor.fetchmany(fetch_limit))
        finally:
            _close_quietly(cursor)
    except (AnalysisError, MemoryError, OSError):
        raise
    except Exception as error:
        # 드라이버 예외 텍스트를 IPC에 넣지 않는다: 서버, DSN, 사용자 이름,
        # 연결 문자열 조각이 들어 있을 수 있다.
        raise AnalysisError(_odbc_failure_message(error, phase="query")) from error
    finally:
        _close_quietly(connection)

    visible_records = records[: plan.result_limit]
    return AnalysisResult(
        source_ids=plan.source_ids,
        executor=executor.name,
        columns=columns,
        rows=_rows_from_records(columns, visible_records),
        row_limit=plan.result_limit,
        truncated=(page + 1) * plan.result_limit < row_count if include_row_count else len(records) > plan.result_limit,
        scanned_rows=source_count,
        scan_limited=False,
        applied_operations=tuple(operation.operation for operation in plan.operations),
        coverage=AnalysisCoverage.FULL,
        execution_detail={
            "engine": "odbc",
            "dialect": compiler.dialect.key,
            "statement": statement,
            "page": page,
            "row_count_computed": include_row_count,
            **(
                {
                    "source_count_statement": compiler.source_count_sql,
                    "result_count_statement": result_count_statement,
                }
                if include_row_count
                else {}
            ),
            "read_only": True,
            "pagination": compiler.dialect.pagination,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
        },
        # 개수 없이 요청한 페이지는 일부만 읽은 cursor로 합계를 지어내면 안 된다.
        # 저장된 결과가 나중에 개수를 요청할 수 있다.
        row_count=row_count if include_row_count else 0,
    )


def materialize_odbc_stage(
    connection: duckdb.DuckDBPyConnection,
    engine: Any,
    plan: AnalysisPlan,
    source: AnalysisSource,
    index: int,
    directory: str,
) -> tuple[str, tuple[SourceField, ...], int, int, int]:
    """여러 소스 join 전에 ODBC 단계를 통째로 Parquet으로 흘려보낸다."""

    dsn = validate_dsn_reference(source.dsn)
    return materialize_rdb_stage(
        connection,
        engine,
        plan,
        source,
        index,
        directory,
        compiler=OdbcSqlCompiler(plan, source),
        open_remote=lambda: _open_odbc_connection(dsn),
        failure_message=lambda error: _odbc_failure_message(error, phase="stage"),
    )


def materialize_rdb_stage(
    connection: duckdb.DuckDBPyConnection,
    engine: Any,
    plan: AnalysisPlan,
    source: AnalysisSource,
    index: int,
    directory: str,
    *,
    compiler: "OdbcSqlCompiler",
    open_remote: Any,
    failure_message: Any,
) -> tuple[str, tuple[SourceField, ...], int, int, int]:
    """읽기 전용 RDB 단계를 통째로 Parquet으로 흘려보낸다(DSN과 direct 연결이 공유).

    ``open_remote``는 DB-API 연결을 열고 ``failure_message``는 드라이버 오류를 정리된 메시지로
    바꾼다. 단계의 모든 행을 올리거나, 아니면 join을 실행하지 않는다.
    """

    statement, parameters = compiler.compile()
    engine.guard.validate_compiled_sql(statement)
    engine.guard.validate_compiled_sql(compiler.source_count_sql)
    remote_connection = open_remote()
    try:
        scanned_rows = _scalar(remote_connection, compiler.source_count_sql, ())
        cursor = remote_connection.cursor()
        try:
            _execute(cursor, statement, parameters)
            column_names = tuple(column[0] for column in cursor.description or ())
            first_batch = tuple(cursor.fetchmany(_ODBC_TRANSFER_BATCH_ROWS))
            stage_fields, dynamic_types = _odbc_stage_fields(
                source.metadata.fields,
                plan.operations,
                column_names,
                first_batch,
            )
            table_name = f"odbc_stage_{index}"
            table_sql = ", ".join(
                f"{_duckdb_quote_identifier(field.name)} {_odbc_duckdb_type(field.data_type)}"
                for field in stage_fields
            )
            connection.execute(f"CREATE TABLE {_duckdb_quote_identifier(table_name)} ({table_sql})")
            insert_sql = (
                f"INSERT INTO {_duckdb_quote_identifier(table_name)} VALUES "
                f"({', '.join('?' for _ in stage_fields)})"
            )
            row_count = 0
            transfer_batches = 0
            part_index = 0
            batch = first_batch
            while batch:
                _validate_odbc_dynamic_types(stage_fields, dynamic_types, batch)
                connection.executemany(insert_sql, _normalize_odbc_rows(stage_fields, batch))
                row_count += len(batch)
                transfer_batches += 1
                path = str(Path(directory) / f"source-{index}-part-{part_index:08d}.parquet")
                connection.execute(
                    f"COPY {_duckdb_quote_identifier(table_name)} TO {_sql_literal(path)} (FORMAT PARQUET)"
                )
                connection.execute(f"DELETE FROM {_duckdb_quote_identifier(table_name)}")
                part_index += 1
                batch = tuple(cursor.fetchmany(_ODBC_TRANSFER_BATCH_ROWS))
            if transfer_batches == 0:
                path = str(Path(directory) / f"source-{index}-part-00000000.parquet")
                connection.execute(
                    f"COPY {_duckdb_quote_identifier(table_name)} TO {_sql_literal(path)} (FORMAT PARQUET)"
                )
            connection.execute(f"DROP TABLE {_duckdb_quote_identifier(table_name)}")
        finally:
            _close_quietly(cursor)
    except (AnalysisError, MemoryError, OSError, duckdb.Error):
        raise
    except Exception as error:
        raise AnalysisError(failure_message(error)) from error
    finally:
        _close_quietly(remote_connection)

    location = str(Path(directory) / f"source-{index}-part-*.parquet")
    parquet_fields, parquet_rows = _parquet_contract(connection, location)
    if parquet_rows != row_count:
        raise AnalysisError("Cross-source staging did not preserve every database row; the join was not run.")
    if tuple(field.name for field in parquet_fields) != column_names:
        raise AnalysisError("Cross-source staging changed the database output schema; the join was not run.")
    return location, parquet_fields, parquet_rows, scanned_rows, transfer_batches


def _open_odbc_connection(dsn: str) -> Any:
    if pyodbc is None:
        raise UnsupportedAnalysisError("ODBC analysis requires the packaged pyodbc dependency.")
    try:
        # 유일한 런타임 연결 표현을 검증한 DSN 이름으로 여기서 만든다.
        # 비밀번호/token 옵션은 붙일 수 없다.
        return pyodbc.connect(f"DSN={dsn}", autocommit=True)
    except Exception as error:
        raise SourceConnectionError(_odbc_failure_message(error, phase="connect")) from error


def _scalar(connection: Any, statement: str, parameters: Sequence[Any]) -> int:
    cursor = connection.cursor()
    try:
        _execute(cursor, statement, parameters)
        row = cursor.fetchone()
        if row is None:
            raise AnalysisError("ODBC read-only count query returned no result.")
        return int(row[0])
    finally:
        _close_quietly(cursor)


def _execute(cursor: Any, statement: str, parameters: Sequence[Any]) -> Any:
    """parameter를 sequence 하나로 바인딩한다. pyodbc는 이를 받고, direct 연결의 DB-API
    드라이버(psycopg, PyMySQL)는 이것만 받는다."""
    if not parameters:
        return cursor.execute(statement)
    return cursor.execute(statement, tuple(parameters))


def _skip_cursor_rows(cursor: Any, count: int) -> None:
    remaining = count
    while remaining:
        batch = cursor.fetchmany(min(_ODBC_TRANSFER_BATCH_ROWS, remaining))
        if not batch:
            return
        remaining -= len(batch)


def _close_quietly(resource: Any) -> None:
    close = getattr(resource, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _rows_from_records(columns: Sequence[str], records: Sequence[Sequence[Any]]) -> tuple[Mapping[str, Any], ...]:
    return tuple(dict(zip(columns, record, strict=True)) for record in records)


def _result_count_statement(statement: str) -> str:
    return f"SELECT COUNT(*) FROM ({statement}) AS counted_result"


def _safe_identifier_part(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and not any(ord(character) < 32 or ord(character) == 127 for character in value)


def _odbc_stage_fields(
    source_fields: Sequence[SourceField],
    operations: Sequence[AnalysisOperation],
    output_columns: Sequence[str],
    first_batch: Sequence[Sequence[Any]],
) -> tuple[tuple[SourceField, ...], Mapping[str, str | None]]:
    fields = {field.name: field for field in source_fields}
    for operation in operations:
        if operation.operation == AnalysisOperationType.PROJECT:
            fields = {name: fields[name] for name in operation.parameters["fields"]}
        elif operation.operation == AnalysisOperationType.AGGREGATE:
            fields = {_aggregate_alias(spec): _aggregate_field(spec, fields) for spec in aggregate_specs(operation.operation, operation.parameters)}
        elif operation.operation == AnalysisOperationType.GROUP_BY:
            available_fields = fields
            fields = {name: available_fields[name] for name in operation.parameters["fields"]}
            specs = aggregate_specs(operation.operation, operation.parameters)
            if not specs:
                fields["count"] = SourceField("count", "BIGINT")
            for spec in specs:
                fields[_aggregate_alias(spec)] = _aggregate_field(spec, available_fields)
        elif operation.operation == AnalysisOperationType.RATIO:
            fields[operation.parameters["as"]] = SourceField(operation.parameters["as"], "DOUBLE")
    output: list[SourceField] = []
    dynamic_types: dict[str, str | None] = {}
    for column_index, name in enumerate(output_columns):
        declared = fields[name].data_type
        normalized = declared.strip().upper()
        if normalized in {"", "UNKNOWN", "ANY", "NULL", "NONE"}:
            values = [row[column_index] for row in first_batch if row[column_index] is not None]
            data_type = _infer_odbc_runtime_type(values) or "VARCHAR"
            dynamic_types[name] = data_type if values else None
        else:
            data_type = declared
        output.append(SourceField(name, data_type))
    return tuple(output), dynamic_types


def _aggregate_alias(aggregate: Mapping[str, Any]) -> str:
    field_name = aggregate["field"]
    function = aggregate["function"].lower()
    return aggregate.get("as", f"{function}_{field_name}")


def _aggregate_field(aggregate: Mapping[str, Any], source_fields: Mapping[str, SourceField]) -> SourceField:
    function = aggregate["function"].lower()
    alias = _aggregate_alias(aggregate)
    if function in {"sum", "avg", *QUANTILES}:
        return SourceField(alias, "DOUBLE")
    if function == "count":
        return SourceField(alias, "BIGINT")
    return SourceField(alias, source_fields[aggregate["field"]].data_type)


def _odbc_duckdb_type(data_type: str) -> str:
    """안정적인 ODBC 타입 이름을 안전한 DuckDB 단계 타입으로 대응시킨다.

    정밀도를 모르는 DECIMAL은 join 중에 정확한 데이터베이스 숫자를 몰래 이진 float으로
    바꾸지 않도록 VARCHAR로 가져간다.
    """

    normalized = data_type.strip().upper()
    if "BOOL" in normalized or "BIT" == normalized:
        return "BOOLEAN"
    if any(token in normalized for token in ("INT", "SERIAL")):
        return "BIGINT"
    if normalized.startswith(("NUMERIC", "DECIMAL", "MONEY")):
        return "VARCHAR"
    if any(token in normalized for token in ("REAL", "FLOAT", "DOUBLE")):
        return "DOUBLE"
    if "TIMESTAMP" in normalized or "DATETIME" in normalized:
        return "TIMESTAMP"
    if normalized == "DATE":
        return "DATE"
    if normalized == "TIME" or normalized.startswith("TIME "):
        return "TIME"
    if any(token in normalized for token in ("BLOB", "BINARY", "BYTEA", "IMAGE")):
        return "BLOB"
    return "VARCHAR"


def _infer_odbc_runtime_type(values: Sequence[Any]) -> str | None:
    if not values:
        return None
    types = {_odbc_runtime_type(value) for value in values}
    if len(types) == 1:
        return next(iter(types))
    if types <= {"BIGINT", "DOUBLE"}:
        raise AnalysisError("ODBC numeric staging mixes integer and real values; exact cross-source staging was refused.")
    raise AnalysisError("ODBC field contains mixed runtime types; exact cross-source staging was refused.")


def _odbc_runtime_type(value: Any) -> str:
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        return "BIGINT"
    if isinstance(value, float):
        return "DOUBLE"
    if isinstance(value, Decimal):
        return "VARCHAR"
    if isinstance(value, datetime):
        return "TIMESTAMP"
    if isinstance(value, date):
        return "DATE"
    if isinstance(value, time_value):
        return "TIME"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "BLOB"
    return "VARCHAR"


def _validate_odbc_dynamic_types(
    fields: Sequence[SourceField],
    dynamic_types: Mapping[str, str | None],
    batch: Sequence[Sequence[Any]],
) -> None:
    for index, field in enumerate(fields):
        if field.name not in dynamic_types:
            continue
        expected = dynamic_types[field.name]
        for row in batch:
            value = row[index]
            if value is None:
                continue
            if expected is None or _odbc_runtime_type(value) != expected:
                raise AnalysisError(
                    f"ODBC field '{field.name}' contains mixed or unresolved runtime types; exact cross-source staging was refused."
                )


def _normalize_odbc_rows(
    fields: Sequence[SourceField],
    rows: Sequence[Sequence[Any]],
) -> tuple[tuple[Any, ...], ...]:
    normalized_rows: list[tuple[Any, ...]] = []
    for row in rows:
        values: list[Any] = []
        for field, value in zip(fields, row, strict=True):
            # 이식성 있는 정밀도가 없으면 Decimal 값은 텍스트로 저장해서
            # 단계에서도 정확한 표현을 유지한다.
            if value is not None and _odbc_duckdb_type(field.data_type) == "VARCHAR" and isinstance(value, Decimal):
                values.append(str(value))
            elif isinstance(value, memoryview):
                values.append(bytes(value))
            else:
                values.append(value)
        normalized_rows.append(tuple(values))
    return tuple(normalized_rows)


def _parquet_contract(connection: duckdb.DuckDBPyConnection, location: str) -> tuple[tuple[SourceField, ...], int]:
    description = connection.execute("DESCRIBE SELECT * FROM read_parquet(?)", [location]).fetchall()
    fields = tuple(SourceField(row[0], row[1]) for row in description)
    row = connection.execute("SELECT COUNT(*) FROM read_parquet(?)", [location]).fetchone()
    return fields, int(row[0]) if row else 0


def _duckdb_quote_identifier(value: str) -> str:
    if not _safe_identifier_part(value):
        raise AnalysisError("Analysis identifier is invalid.")
    return '"' + value.replace('"', '""') + '"'


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def classify_odbc_failure(error: BaseException) -> OdbcFailureKind:
    """흔한 ODBC 진단을 분류하되 그 텍스트를 넘기지 않는다."""

    details = " ".join(_error_text_parts(error)).lower()
    state = _odbc_sqlstate(error)
    if state == "HY008" or any(token in details for token in ("operation canceled", "operation cancelled", "query cancelled")):
        return OdbcFailureKind.CANCELLED
    if any(token in details for token in ("tls", "ssl", "certificate", "handshake", "trust chain")):
        return OdbcFailureKind.TLS
    if state in {"IM002", "IM003", "IM004", "IM005"} or any(
        token in details
        for token in (
            "data source name not found",
            "driver manager",
            "could not find driver",
            "driver could not be loaded",
            "specified driver",
        )
    ):
        return OdbcFailureKind.DRIVER_OR_DSN
    if state in {"28000", "28001"} or any(
        token in details
        for token in ("login failed", "authentication failed", "authentication error", "invalid authorization", "access denied")
    ):
        return OdbcFailureKind.AUTHENTICATION
    if state in {"08001", "08004", "08S01", "HYT00", "HYT01"} or any(
        token in details
        for token in (
            "network",
            "connection refused",
            "connection timed out",
            "timeout expired",
            "host not found",
            "server is not reachable",
            "could not connect",
        )
    ):
        return OdbcFailureKind.NETWORK
    return OdbcFailureKind.QUERY


def _odbc_failure_message(error: BaseException, *, phase: str) -> str:
    category = classify_odbc_failure(error)
    if category == OdbcFailureKind.DRIVER_OR_DSN:
        return "ODBC could not find the configured DSN or its x64 Windows driver. Check the DSN name and installed driver."
    if category == OdbcFailureKind.NETWORK:
        return "ODBC could not reach the database server. Check network, VPN, DNS, firewall, and server availability."
    if category == OdbcFailureKind.AUTHENTICATION:
        return "ODBC authentication was rejected. Check the DSN's read-only authentication configured outside AIDA."
    if category == OdbcFailureKind.TLS:
        return "ODBC could not establish a trusted TLS connection. Check the database server certificate and TLS configuration."
    if category == OdbcFailureKind.CANCELLED:
        return "Analysis execution was interrupted before completion."
    if phase == "connect":
        return "ODBC could not connect through the configured Windows DSN. Check the installed driver, network, authentication, and TLS configuration."
    if phase == "stage":
        return "ODBC could not complete this read-only source stage. Check source availability and the supported database capabilities."
    return "ODBC could not complete this read-only analysis. Check source availability and the supported database capabilities."


def _error_text_parts(error: BaseException) -> tuple[str, ...]:
    """분류를 위해서만 예외 진단을 살펴보고, 돌려주지 않는다."""

    values = error.args if isinstance(getattr(error, "args", ()), tuple) else ()
    return tuple(str(value) for value in values if isinstance(value, (str, bytes)))


def _odbc_sqlstate(error: BaseException) -> str | None:
    for value in _error_text_parts(error):
        match = re.search(r"\b([0-9A-Z]{5})\b", value.upper())
        if match is not None:
            return match.group(1)
    return None
