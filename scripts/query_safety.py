"""planner 입력과 생성된 읽기 전용 SQL의 검증 경계."""

from __future__ import annotations

import re
from dataclasses import replace
from analysis_contracts import SourceField
from typing import Any, Mapping, Sequence

from analysis_limits import DEFAULT_RESULT_ROWS, MAX_RESULT_ROWS, MAX_SEARCH_FIELDS, MAX_SEARCH_TERM_LENGTH
from analysis_models import (
    AnalysisError,
    AnalysisOperation,
    AnalysisOperationType,
    AnalysisPlan,
    AnalysisSource,
    ExecutionKind,
    UnsupportedAnalysisError,
)
from analysis_registry import CapabilityRegistry

_SAFE_TABLE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SQL_DESTRUCTIVE_TOKEN = re.compile(
    r"\b(?:ALTER|ATTACH|CALL|COPY|CREATE|DELETE|DETACH|DROP|EXPORT|IMPORT|"
    r"INSERT|INSTALL|LOAD|MERGE|PRAGMA|REPLACE|TRUNCATE|UPDATE|VACUUM)\b",
    re.IGNORECASE,
)


# TIMESERIES 버킷의 닫힌 단위 어휘. DBMS dialect가 번역한다.
_TIME_BUCKETS = frozenset({"hour", "day", "month", "year"})
# 기간으로 묶는 TIMESERIES는 첫 필드를 단위로 묶고, 이 수까지의 분할 필드도
# 저장된 그대로 묶을 수 있다(예: 월 x 지역).
MAX_TIME_BREAKDOWN_FIELDS = 3
# 집계나 그룹 연산 하나가 나란히 계산할 수 있는 집계 수(예: 환불과 전체 주문). box plot은
# 다섯 개가 필요하다(최솟값, p25, 중앙값, p75, 최댓값).
MAX_AGGREGATES = 5
# 모든 컴파일러가 계산하는 집계 함수. count는 필드에 값이 있는 행을 센다.
# box plot의 사분위수(최솟값, p25, 중앙값, p75, 최댓값): SQL 형식을 아는 곳(DuckDB,
# PostgreSQL, SQL Server, MariaDB)에서 계산한다. 다른 엔진은 지원하지 않는다며 거부한다.
QUANTILES = {"p25": 0.25, "median": 0.5, "p75": 0.75}
AGGREGATE_FUNCTIONS = frozenset({"count", "sum", "avg", "min", "max", *QUANTILES})
# 값이 없는 조건: NULL이거나 trim했을 때 빈 텍스트이면 필드에 값이 없는 것이다.
EMPTY_OPERATORS = frozenset({"is_empty", "not_empty"})
_VALUE_OPERATORS = frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "contains", "starts_with", "in"})


class ExecutionGuard:
    """어떤 소스를 열기 전에 planner 입력과 컴파일러 출력을 검증한다.

    일부러 특정 실행기와 독립적으로 둔다. agent가 만든 계획은 분석 의도를 설명할 수 있지만,
    이 경계를 넘어 SQL, 경로, URL, 실행 가능한 도구 인자를 나를 수 없다.
    """

    _allowed_parameters: Mapping[AnalysisOperationType, frozenset[str]] = {
        AnalysisOperationType.FILTER: frozenset({"field", "operator", "value"}),
        AnalysisOperationType.PROJECT: frozenset({"fields"}),
        AnalysisOperationType.AGGREGATE: frozenset({"field", "function", "as", "where", "aggregates"}),
        AnalysisOperationType.GROUP_BY: frozenset({"fields", "aggregate", "aggregates"}),
        AnalysisOperationType.RANK: frozenset({"by", "descending", "top"}),
        AnalysisOperationType.COMPARE: frozenset({"fields", "aggregate", "aggregates"}),
        AnalysisOperationType.JOIN: frozenset({"right_source_id", "left_field", "right_field", "relationship_id"}),
        AnalysisOperationType.TIMESERIES: frozenset({"fields", "aggregate", "aggregates", "bucket"}),
        AnalysisOperationType.DISTRIBUTION: frozenset({"field"}),
        AnalysisOperationType.CORRELATION: frozenset({"left_field", "right_field"}),
        AnalysisOperationType.SEARCH: frozenset({"term", "fields"}),
        AnalysisOperationType.PATTERN_SEARCH: frozenset({"term", "fields"}),
        AnalysisOperationType.RATIO: frozenset({"numerator", "denominator", "as"}),
    }

    def validate(
        self,
        plan: AnalysisPlan,
        sources: Mapping[str, AnalysisSource],
        capabilities: CapabilityRegistry,
    ) -> None:
        """실행기를 고르기 전에 안전하지 않거나 표현할 수 없는 계획을 거부한다."""

        if any(operation.operation == AnalysisOperationType.SQL for operation in plan.operations):
            self._validate_sql_plan(plan, sources)
            return
        if any(operation.operation == AnalysisOperationType.PIPELINE for operation in plan.operations):
            self._validate_pipeline_plan(plan, sources)
            return
        self._validate_plan_shape(plan)
        selected_sources: dict[str, AnalysisSource] = {}
        for source_id in plan.source_ids:
            source = sources.get(source_id)
            if source is None:
                raise UnsupportedAnalysisError(f"Analysis source '{source_id}' is not available.")
            self._validate_source(source_id, source)
            selected_sources[source_id] = source
        capabilities.validate(plan, selected_sources)
        for source_id, operations in plan.source_operations.items():
            stage = AnalysisPlan((source_id,), tuple(operations), plan.result_limit)
            self.validate(stage, selected_sources, capabilities)
            fields = {f.name: f for f in selected_sources[source_id].metadata.fields}
            for operation in operations:
                if operation.operation == AnalysisOperationType.PROJECT:
                    fields = {key: fields[key] for key in operation.parameters["fields"]}
                elif operation.operation == AnalysisOperationType.AGGREGATE:
                    fields = {name: SourceField(name, "DOUBLE") for name in aggregate_aliases(operation.operation, operation.parameters)}
                elif operation.operation == AnalysisOperationType.GROUP_BY:
                    fields = {key: fields[key] for key in operation.parameters["fields"]}
                    fields.update({name: SourceField(name, "DOUBLE") for name in aggregate_aliases(operation.operation, operation.parameters)})
                elif operation.operation == AnalysisOperationType.RATIO:
                    fields[operation.parameters["as"]] = SourceField(operation.parameters["as"], "DOUBLE")
            source = selected_sources[source_id]
            selected_sources[source_id] = replace(source, metadata=replace(source.metadata, fields=tuple(fields.values())))
        self._validate_operations(plan, selected_sources)

    def validate_compiled_sql(self, statement: str) -> None:
        """다중 방어: 생성된 SQL은 읽기 전용 문장 하나로 남아야 한다."""

        if not isinstance(statement, str) or not statement.strip():
            raise AnalysisError("Compiled SQL must be a non-empty statement.")
        code = _sql_code_without_quoted_literals(statement)
        if ";" in code:
            raise AnalysisError("Compiled SQL must contain exactly one statement.")
        if not re.match(r"^\s*(?:SELECT|WITH)\b", code, re.IGNORECASE):
            raise AnalysisError("Compiled SQL must be SELECT or WITH only.")
        if _SQL_DESTRUCTIVE_TOKEN.search(code):
            raise AnalysisError("Compiled SQL contains a non-read-only operation.")

    def _validate_sql_plan(self, plan: AnalysisPlan, sources: Mapping[str, AnalysisSource]) -> None:
        """모델이 쓴 질의: 유일한 연산이며, 엔진 하나를 공유하는 소스 위에서, 읽기 전용이다."""
        from sql_guard import check_read_only
        from sql_runner import SHAPE_OPERATIONS, engine_for, table_names

        if len(plan.operations) != 1 or plan.source_operations:
            raise AnalysisError("A query must be the plan's only operation.")
        selected = {source_id: sources[source_id] for source_id in plan.source_ids if source_id in sources}
        if not plan.source_ids or len(selected) != len(plan.source_ids):
            raise UnsupportedAnalysisError("The query names a source that is not available.")
        parameters = plan.operations[0].parameters
        engine = engine_for(selected)
        if engine is None or parameters.get("engine") != engine:
            raise UnsupportedAnalysisError("These sources cannot be queried together.")
        if parameters.get("shape") not in SHAPE_OPERATIONS:
            raise AnalysisError(f"A query's shape must be one of {', '.join(SHAPE_OPERATIONS)}.")
        check_read_only(str(parameters.get("statement", "")), engine, table_names(selected).values())

    def _validate_pipeline_plan(self, plan: AnalysisPlan, sources: Mapping[str, AnalysisSource]) -> None:
        """모델이 쓴 MongoDB 집계: 유일한 연산이며, 한 연결의 컬렉션 위에서, 읽기 전용 단계만 쓴다(mongo_guard)."""
        from mongo_guard import check_pipeline, parse_pipeline
        from mongo_runner import collection_names, connection_of
        from mongo_connection import ENGINE
        from sql_runner import SHAPE_OPERATIONS

        if len(plan.operations) != 1 or plan.source_operations:
            raise AnalysisError("A pipeline must be the plan's only operation.")
        selected = {source_id: sources[source_id] for source_id in plan.source_ids if source_id in sources}
        if not plan.source_ids or len(selected) != len(plan.source_ids):
            raise UnsupportedAnalysisError("The pipeline names a collection that is not available.")
        parameters = plan.operations[0].parameters
        if connection_of(selected) is None or parameters.get("engine") != ENGINE:
            raise UnsupportedAnalysisError("These collections cannot be queried together.")
        if parameters.get("shape") not in SHAPE_OPERATIONS:
            raise AnalysisError(f"A pipeline's shape must be one of {', '.join(SHAPE_OPERATIONS)}.")
        names = set(collection_names(selected).values())
        if parameters.get("collection") not in names:
            raise AnalysisError("A pipeline must start from one of its collections.")
        check_pipeline(parse_pipeline(parameters.get("pipeline")), names)

    def _validate_plan_shape(self, plan: AnalysisPlan) -> None:
        if not isinstance(plan, AnalysisPlan):
            raise AnalysisError("Analysis execution requires an AnalysisPlan.")
        if not 1 <= plan.result_limit <= MAX_RESULT_ROWS:
            raise AnalysisError(f"Analysis result_limit must be between 1 and {MAX_RESULT_ROWS}.")
        if not plan.operations:
            raise AnalysisError("An AnalysisPlan needs at least one operation.")
        for operation in plan.operations:
            if not isinstance(operation, AnalysisOperation) or not isinstance(operation.operation, AnalysisOperationType):
                raise AnalysisError("AnalysisPlan contains an unsupported operation.")

    def _validate_source(self, source_id: str, source: AnalysisSource) -> None:
        if _has_unsafe_identifier_characters(source_id) or source.metadata.source_id != source_id:
            raise AnalysisError("Analysis source identifiers must be registered safe identifiers.")
        if not source.metadata.fields:
            raise AnalysisError(f"Analysis source '{source_id}' has no declared schema fields.")
        for field in source.metadata.fields:
            if _has_unsafe_identifier_characters(field.name):
                raise AnalysisError(f"Analysis source '{source_id}' has an unsafe schema field identifier.")
        if source.execution_kind in {ExecutionKind.LOCAL_FILE, ExecutionKind.EVENT_LOG, ExecutionKind.QUERYABLE}:
            assert source.location is not None
            if "\x00" in source.location or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", source.location):
                raise AnalysisError("Analysis sources must use registered local paths, not URLs.")
        if source.execution_kind == ExecutionKind.QUERYABLE:
            assert source.table is not None
            if not _SAFE_TABLE_IDENTIFIER.fullmatch(source.table):
                raise AnalysisError("Queryable analysis requires a safe registered table identifier.")
        if source.execution_kind == ExecutionKind.ODBC:
            assert source.dsn is not None and source.table is not None
            # ODBC 실행기가 유일한 `DSN=<name>` 표현을 가진다. 세미콜론, 등호,
            # 중괄호를 거부해서 런타임 payload가 여기를 넘어 연결 문자열이나
            # credential 옵션을 몰래 넣을 수 없게 한다.
            from odbc_executor import validate_dsn_reference

            validate_dsn_reference(source.dsn)
            if _has_unsafe_identifier_characters(source.table):
                raise AnalysisError("ODBC analysis requires a safe registered table identifier.")
            if source.dialect is not None and (
                len(source.dialect) > 128 or _has_unsafe_identifier_characters(source.dialect)
            ):
                raise AnalysisError("ODBC analysis received an invalid dialect profile.")
            relational = source.metadata.relational_metadata
            if relational is not None:
                for identifier in (relational.catalog, relational.schema, relational.table):
                    if identifier and _has_unsafe_identifier_characters(identifier):
                        raise AnalysisError("ODBC analysis requires safe registered relational metadata.")
        if source.execution_kind == ExecutionKind.DIRECT_DATABASE:
            assert source.database_config is not None and source.database_password is not None and source.table is not None
            from direct_database import validate_direct_database_config

            validate_direct_database_config(source.dialect, source.database_config)
            if _has_unsafe_identifier_characters(source.table):
                raise AnalysisError("Direct database analysis requires a safe registered table identifier.")
            relational = source.metadata.relational_metadata
            if relational is not None:
                for identifier in (relational.catalog, relational.schema, relational.table):
                    if identifier and _has_unsafe_identifier_characters(identifier):
                        raise AnalysisError("Direct database analysis requires safe registered relational metadata.")

    def _validate_operations(self, plan: AnalysisPlan, sources: Mapping[str, AnalysisSource]) -> None:
        primary_fields = {field.name for field in sources[plan.primary_source_id].metadata.fields}
        available_fields = set(primary_fields)
        for operation in plan.operations:
            allowed = self._allowed_parameters[operation.operation]
            unknown = set(operation.parameters) - allowed
            if unknown:
                raise AnalysisError(
                    f"{operation.operation.value} contains unsupported executable parameter(s): {', '.join(sorted(unknown))}."
                )
            kind = operation.operation
            if kind == AnalysisOperationType.FILTER:
                self._require_fields(operation.parameters, ("field",), available_fields)
                self._validate_filter(operation)
            elif kind == AnalysisOperationType.PROJECT:
                fields = self._field_list(operation.parameters, "fields", available_fields)
                available_fields = set(fields)
            elif kind == AnalysisOperationType.AGGREGATE:
                available_fields = set(self._aggregate_list(kind, operation.parameters, available_fields))
            elif kind in {AnalysisOperationType.GROUP_BY, AnalysisOperationType.TIMESERIES, AnalysisOperationType.COMPARE}:
                fields = self._field_list(operation.parameters, "fields", available_fields)
                bucket = operation.parameters.get("bucket")
                if bucket is not None and (
                    kind != AnalysisOperationType.TIMESERIES
                    or not isinstance(bucket, str)
                    or bucket not in _TIME_BUCKETS
                    or not 1 <= len(fields) <= 1 + MAX_TIME_BREAKDOWN_FIELDS
                    or len(set(fields)) != len(fields)
                ):
                    raise AnalysisError(
                        "A time bucket needs one time field first (optionally followed by up to "
                        f"{MAX_TIME_BREAKDOWN_FIELDS} distinct breakdown fields) and a unit of hour, day, month, or year."
                    )
                available_fields = set(fields) | set(self._aggregate_list(kind, operation.parameters, available_fields))
            elif kind == AnalysisOperationType.RATIO:
                self._require_fields(operation.parameters, ("numerator", "denominator"), available_fields)
                alias = operation.parameters.get("as")
                if not isinstance(alias, str) or not alias or _has_unsafe_identifier_characters(alias) or alias in available_fields:
                    raise AnalysisError("A ratio needs a new safe column name in 'as'.")
                available_fields = available_fields | {alias}
            elif kind == AnalysisOperationType.RANK:
                self._require_fields(operation.parameters, ("by",), available_fields)
                _positive_int_parameter(operation, "top", DEFAULT_RESULT_ROWS)
                if "descending" in operation.parameters and not isinstance(operation.parameters["descending"], bool):
                    raise AnalysisError("rank descending must be a boolean.")
            elif kind == AnalysisOperationType.DISTRIBUTION:
                self._require_fields(operation.parameters, ("field",), available_fields)
                available_fields = {_string_parameter(operation, "field"), "count"}
            elif kind == AnalysisOperationType.CORRELATION:
                self._require_fields(operation.parameters, ("left_field", "right_field"), available_fields)
                available_fields = {"correlation"}
            elif kind in {AnalysisOperationType.SEARCH, AnalysisOperationType.PATTERN_SEARCH}:
                self._validate_search(operation, available_fields)
            elif kind == AnalysisOperationType.JOIN:
                right_source_id = _string_parameter(operation, "right_source_id")
                if right_source_id not in sources or right_source_id == plan.primary_source_id:
                    raise AnalysisError("Join right_source_id must be a distinct registered plan source.")
                self._require_fields(operation.parameters, ("left_field",), available_fields)
                right_fields = {field.name for field in sources[right_source_id].metadata.fields}
                right_field = _string_parameter(operation, "right_field")
                if right_field not in right_fields:
                    raise AnalysisError(f"Join field '{right_field}' is not declared by source '{right_source_id}'.")
                relationship_id = operation.parameters.get("relationship_id")
                if relationship_id is not None:
                    matches = [r for r in sources[plan.primary_source_id].metadata.relationships if r["id"] == relationship_id and r["origin"] == "USER_CONFIRMED" and r["rightSourceId"] == right_source_id and r["leftField"] == operation.parameters["left_field"] and r["rightField"] == right_field]
                    if not matches:
                        raise AnalysisError("Join relationship is not confirmed for these source fields.")
                available_fields |= {f"{right_source_id}.{field}" for field in right_fields}

    def _require_fields(self, parameters: Mapping[str, Any], names: Sequence[str], available_fields: set[str]) -> None:
        for name in names:
            field = _string_parameter_from(parameters, name)
            if field not in available_fields:
                raise AnalysisError(f"Analysis field '{field}' is not declared for this operation.")

    def _field_list(self, parameters: Mapping[str, Any], name: str, available_fields: set[str]) -> list[str]:
        fields = _string_list_parameter_from(parameters, name)
        undeclared = [field for field in fields if field not in available_fields]
        if undeclared:
            raise AnalysisError(f"Analysis field '{undeclared[0]}' is not declared for this operation.")
        return fields

    def _aggregate_list(self, kind: AnalysisOperationType, parameters: Mapping[str, Any], available_fields: set[str]) -> list[str]:
        """집계나 그룹 연산이 계산하는 집계를 검증하고 그 컬럼 이름을 돌려준다."""
        listed = parameters.get("aggregates")
        if listed is not None:
            single = {"field", "function", "as", "where"} if kind == AnalysisOperationType.AGGREGATE else {"aggregate"}
            if single & set(parameters):
                raise AnalysisError("Give either one aggregate or an 'aggregates' list, not both.")
            if not isinstance(listed, Sequence) or isinstance(listed, (str, bytes)) or not 1 <= len(listed) <= MAX_AGGREGATES:
                raise AnalysisError(f"'aggregates' must list 1 to {MAX_AGGREGATES} aggregates.")
            # aggregate_specs가 목록을 읽기 전에 나열된 모든 항목을 본다: 잘못된 항목 하나는 계획을 거부하며, 줄이지 않는다.
            if not all(isinstance(spec, Mapping) for spec in listed):
                raise AnalysisError("Each aggregate must be an object.")
        elif kind != AnalysisOperationType.AGGREGATE and parameters.get("aggregate") is not None and not isinstance(parameters["aggregate"], Mapping):
            raise AnalysisError("group_by aggregate must be an object.")
        specs = aggregate_specs(kind, parameters)
        for spec in specs:
            if not isinstance(spec, Mapping):
                raise AnalysisError("Each aggregate must be an object.")
            self._require_aggregate(spec, available_fields)
        aliases = aggregate_aliases(kind, parameters)
        if len(set(aliases)) != len(aliases):
            raise AnalysisError("Aggregate column names must be distinct.")
        return aliases

    def _require_aggregate(self, aggregate: Mapping[str, Any], available_fields: set[str]) -> None:
        unknown = set(aggregate) - {"field", "function", "as", "where"}
        if unknown:
            raise AnalysisError(f"Aggregate contains unsupported parameter(s): {', '.join(sorted(unknown))}.")
        self._require_fields(aggregate, ("field",), available_fields)
        function = _string_parameter_from(aggregate, "function").lower()
        if function not in AGGREGATE_FUNCTIONS:
            raise AnalysisError(f"Unsupported aggregate function '{function}'; use one of {', '.join(sorted(AGGREGATE_FUNCTIONS))}.")
        self._aggregate_alias(aggregate)
        where = aggregate.get("where")
        if where is not None:
            # 집계 하나에만 거는 조건: 필터와 같은 형태와 연산자.
            if not isinstance(where, Mapping) or set(where) - {"field", "operator", "value"}:
                raise AnalysisError("An aggregate 'where' must be a filter object {field, operator, value}.")
            self._require_fields(where, ("field",), available_fields)
            self._validate_filter(AnalysisOperation(AnalysisOperationType.FILTER, dict(where)))

    def _aggregate_alias(self, aggregate: Mapping[str, Any]) -> str:
        field = _string_parameter_from(aggregate, "field")
        function = _string_parameter_from(aggregate, "function").lower()
        alias = aggregate.get("as", f"{function}_{field}")
        if not isinstance(alias, str) or _has_unsafe_identifier_characters(alias):
            raise AnalysisError("Aggregate alias must be a safe non-empty identifier.")
        return alias

    def _validate_search(self, operation: AnalysisOperation, available_fields: set[str]) -> None:
        term = _string_parameter(operation, "term")
        if len(term) > MAX_SEARCH_TERM_LENGTH:
            raise AnalysisError(f"Search term must be at most {MAX_SEARCH_TERM_LENGTH} characters.")
        fields_value = operation.parameters.get("fields")
        if fields_value is None:
            fields = sorted(available_fields)
        else:
            fields = self._field_list(operation.parameters, "fields", available_fields)
        if len(fields) > MAX_SEARCH_FIELDS:
            raise AnalysisError(f"Search may target at most {MAX_SEARCH_FIELDS} declared fields.")
        if operation.operation == AnalysisOperationType.PATTERN_SEARCH and ("(?" in term or "\\" in term):
            raise AnalysisError("Pattern search does not allow lookaround or backreference syntax.")

    def _validate_filter(self, operation: AnalysisOperation) -> None:
        operator = _string_parameter(operation, "operator")
        value = operation.parameters.get("value")
        if operator in EMPTY_OPERATORS:
            if value is not None:
                raise AnalysisError(f"A filter with operator '{operator}' takes no value.")
            return
        if operator not in _VALUE_OPERATORS:
            raise AnalysisError(f"Unsupported filter operator '{operator}'.")
        if value is None:
            # SQL은 NULL과 같다고 비교되는 것이 없으므로 "= null"은 조용히 아무 행과도 맞지 않는다.
            raise AnalysisError(f"A filter with operator '{operator}' needs a value; use is_empty or not_empty for a missing value.")
        if operator == "in":
            if (
                not isinstance(value, Sequence)
                or isinstance(value, (str, bytes))
                or not value
                or len(value) > MAX_RESULT_ROWS
                or not all(_is_scalar_parameter(item) for item in value)
            ):
                raise AnalysisError(f"A filter with operator 'in' needs 1 to {MAX_RESULT_ROWS} scalar values.")
        elif not _is_scalar_parameter(value):
            raise AnalysisError("Filter values must be scalar JSON-compatible values.")


def aggregate_specs(kind: AnalysisOperationType, parameters: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """집계나 그룹 연산이 계산하는 집계, 출력 순서대로.

    ``aggregates``는 여러 개를 나열한다(각각 ``where`` 조건을 가질 수 있음). 그 밖에는 aggregate
    연산 자체가 spec 하나이고, 그룹은 단일 ``aggregate``를 가지거나 없다(행 수)."""
    listed = parameters.get("aggregates")
    if isinstance(listed, Sequence) and not isinstance(listed, (str, bytes)):
        return [spec for spec in listed if isinstance(spec, Mapping)]
    if kind == AnalysisOperationType.AGGREGATE:
        return [parameters]
    single = parameters.get("aggregate")
    return [single] if isinstance(single, Mapping) else []


def aggregate_alias(spec: Mapping[str, Any]) -> str:
    field = spec.get("field")
    function = str(spec.get("function", "")).lower()
    alias = spec.get("as", f"{function}_{field}")
    return alias if isinstance(alias, str) else ""


def aggregate_aliases(kind: AnalysisOperationType, parameters: Mapping[str, Any]) -> list[str]:
    """집계나 그룹 연산의 출력 컬럼 이름(단순 행 수는 ``count``)."""
    return [aggregate_alias(spec) for spec in aggregate_specs(kind, parameters)] or ["count"]


def _sql_code_without_quoted_literals(statement: str) -> str:
    """문장 수준 키워드를 검사하기 전에 인용된 SQL 조각을 지운다.

    식별자와 고정 reader 옵션은 컴파일러 출력에서 인용된다. 그것들은 SQL 명령이 아니므로
    키워드 검사는 그 내용을 무시해야 한다.
    """

    output: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(statement):
        character = statement[index]
        if quote is None:
            if character in {"'", '"', "`"}:
                quote = character
                output.append(" ")
            elif character == "[":
                quote = "]"
                output.append(" ")
            else:
                output.append(character)
        elif character == quote:
            if index + 1 < len(statement) and statement[index + 1] == quote:
                index += 1
            else:
                quote = None
            output.append(" ")
        else:
            output.append(" ")
        index += 1
    if quote is not None:
        raise AnalysisError("Compiled SQL contains an unterminated quoted value.")
    return "".join(output)


def _has_unsafe_identifier_characters(value: str) -> bool:
    return not value or any(ord(character) < 32 or ord(character) == 127 for character in value)


def _string_parameter(operation: AnalysisOperation, name: str) -> str:
    return _string_parameter_from(operation.parameters, name)



def _is_scalar_parameter(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _string_parameter_from(parameters: Mapping[str, Any], name: str) -> str:
    value = parameters.get(name)
    if not isinstance(value, str) or not value:
        raise AnalysisError(f"Analysis parameter '{name}' must be a non-empty string.")
    return value


def _string_list_parameter(operation: AnalysisOperation, name: str) -> list[str]:
    return _string_list_parameter_from(operation.parameters, name)


def _string_list_parameter_from(parameters: Mapping[str, Any], name: str) -> list[str]:
    value = parameters.get(name)
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not value or not all(isinstance(item, str) and item for item in value):
        raise AnalysisError(f"Analysis parameter '{name}' must be a non-empty list of strings.")
    return list(value)



def _positive_int_parameter(operation: AnalysisOperation, name: str, default: int) -> int:
    value = operation.parameters.get(name, default)
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= MAX_RESULT_ROWS:
        raise AnalysisError(f"Analysis parameter '{name}' must be between 1 and {MAX_RESULT_ROWS}.")
    return value
