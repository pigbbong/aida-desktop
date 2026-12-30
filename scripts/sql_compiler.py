"""결정적 분석 계획의 닫힌 어휘 SQL 컴파일."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from analysis_limits import DEFAULT_RESULT_ROWS
from analysis_models import (
    AnalysisError,
    AnalysisOperation,
    AnalysisOperationType,
    AnalysisPlan,
    AnalysisSource,
    UnsupportedAnalysisError,
)
from query_safety import (
    EMPTY_OPERATORS,
    QUANTILES,
    aggregate_specs,
    _positive_int_parameter,
    _string_list_parameter,
    _string_list_parameter_from,
    _string_parameter,
    _string_parameter_from,
)

# DuckDB(로컬 파일)와 SQLite가 공유하는 시간 버킷 라벨 형식: 인증된 데이터베이스와 같은 정렬 가능
# 라벨이다. 둘 다 날짜/시간으로 읽히지 않는 값은 라벨이 없다(NULL).
_TIME_BUCKETS = {"year": "%Y", "month": "%Y-%m", "day": "%Y-%m-%d", "hour": "%Y-%m-%d %H"}


class _SqlCompiler:
    """닫힌 AnalysisPlan 연산 어휘만 SQL로 컴파일한다."""

    def __init__(self, plan: AnalysisPlan, sources: Mapping[str, AnalysisSource], dialect: str) -> None:
        self.plan = plan
        self.sources = sources
        self.dialect = dialect
        self.parameters: list[Any] = []
        self.source_fields = {source_id: tuple(field.name for field in source.metadata.fields) for source_id, source in sources.items()}

    @property
    def source_count_sql(self) -> str:
        if self.dialect == "sqlite":
            source = self.sources[self.plan.primary_source_id]
            assert source.table is not None
            return f"SELECT COUNT(*) FROM {_quote_identifier(source.table)}"
        ctes = self._source_ctes()
        counts = " + ".join(f"(SELECT COUNT(*) FROM {_quote_identifier(source_id)})" for source_id in self.plan.source_ids)
        return f"WITH {', '.join(ctes)} SELECT {counts}"

    def compile(self) -> tuple[str, list[Any]]:
        if self.dialect == "sqlite":
            source = self.sources[self.plan.primary_source_id]
            assert source.table is not None
            current = f"SELECT * FROM {_quote_identifier(source.table)}"
        else:
            current = f"SELECT * FROM {_quote_identifier(self.plan.primary_source_id)}"
        for index, operation in enumerate(self.plan.operations):
            current = self._compile_operation(current, operation, index)
        if self.dialect == "sqlite":
            return current, list(self.parameters)
        return f"WITH {', '.join(self._source_ctes())} {current}", list(self.parameters)

    def _source_ctes(self) -> list[str]:
        return [
            f"{_quote_identifier(source_id)} AS (SELECT * FROM {self._duckdb_source_expression(self.sources[source_id])})"
            for source_id in self.plan.source_ids
        ]

    def _duckdb_source_expression(self, source: AnalysisSource) -> str:
        reader = duckdb_file_reader(source)
        if reader is None:
            format_hint = (source.format_hint or source.metadata.format).upper()
            raise UnsupportedAnalysisError(f"DuckDB has no local executor adapter for format '{format_hint}'.")
        return reader

    def _compile_operation(self, current: str, operation: AnalysisOperation, index: int) -> str:
        relation = _parenthesize(current)
        kind = operation.operation
        if kind == AnalysisOperationType.FILTER:
            return f"SELECT * FROM {relation} WHERE {self._filter_expression(operation)}"
        if kind == AnalysisOperationType.PROJECT:
            fields = _string_list_parameter(operation, "fields")
            return f"SELECT {', '.join(_quote_identifier(field) for field in fields)} FROM {relation}"
        if kind == AnalysisOperationType.AGGREGATE:
            return f"SELECT {self._measures(kind, operation.parameters)} FROM {relation}"
        if kind in {AnalysisOperationType.GROUP_BY, AnalysisOperationType.TIMESERIES, AnalysisOperationType.COMPARE}:
            return self._group_statement(relation, operation.parameters, kind)
        if kind == AnalysisOperationType.RATIO:
            numerator = _quote_identifier(_string_parameter(operation, "numerator"))
            denominator = _quote_identifier(_string_parameter(operation, "denominator"))
            alias = _quote_identifier(_string_parameter(operation, "as"))
            # 분모가 0이면 비율은 빈 값(NULL).
            return f"SELECT *, CAST({numerator} AS DOUBLE) / NULLIF(CAST({denominator} AS DOUBLE), 0) AS {alias} FROM {relation}"
        if kind == AnalysisOperationType.RANK:
            by = _string_parameter(operation, "by")
            descending = bool(operation.parameters.get("descending", True))
            top = _positive_int_parameter(operation, "top", DEFAULT_RESULT_ROWS)
            return f"SELECT * FROM {relation} ORDER BY {_quote_identifier(by)} {'DESC' if descending else 'ASC'} LIMIT {top}"
        if kind == AnalysisOperationType.DISTRIBUTION:
            field = _quote_identifier(_string_parameter(operation, "field"))
            return f"SELECT {field}, COUNT(*) AS {_quote_identifier('count')} FROM {relation} GROUP BY {field} ORDER BY {field}"
        if kind == AnalysisOperationType.CORRELATION:
            if self.dialect != "duckdb":
                raise UnsupportedAnalysisError("Correlation requires the DuckDB analytical executor.")
            left = _quote_identifier(_string_parameter(operation, "left_field"))
            right = _quote_identifier(_string_parameter(operation, "right_field"))
            return f"SELECT corr(TRY_CAST({left} AS DOUBLE), TRY_CAST({right} AS DOUBLE)) AS {_quote_identifier('correlation')} FROM {relation}"
        if kind in {AnalysisOperationType.SEARCH, AnalysisOperationType.PATTERN_SEARCH}:
            return f"SELECT * FROM {relation} WHERE {self._search_expression(operation, kind == AnalysisOperationType.PATTERN_SEARCH)}"
        if kind == AnalysisOperationType.JOIN:
            return self._join_statement(relation, operation)
        raise UnsupportedAnalysisError(f"No deterministic implementation for {kind.value}.")

    def _has_value(self, field: str) -> str:
        """필드에 값이 있음: NULL이 아니고, trim했을 때 빈 텍스트가 아니다."""
        return f"NULLIF(LTRIM(RTRIM(CAST({field} AS VARCHAR))), '') IS NOT NULL"

    def _filter_expression(self, operation: AnalysisOperation) -> str:
        return self._condition(operation.parameters, self.parameters)

    def _condition(self, condition: Mapping[str, Any], parameters: list[Any]) -> str:
        """필터 조건. 값은 SQL에 나오는 순서대로 ``parameters``에 들어간다."""
        field = _quote_identifier(_string_parameter_from(condition, "field"))
        operator = _string_parameter_from(condition, "operator")
        value = condition.get("value")
        comparisons = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
        if operator in comparisons:
            parameters.append(value)
            return f"{field} {comparisons[operator]} ?"
        if operator in EMPTY_OPERATORS:
            return f"NOT ({self._has_value(field)})" if operator == "is_empty" else self._has_value(field)
        if operator in {"contains", "starts_with"}:
            parameters.append(f"{'%' if operator == 'contains' else ''}{str(value).lower()}%")
            return f"LOWER(CAST({field} AS VARCHAR)) LIKE ?"
        if operator == "in":
            if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not value:
                raise AnalysisError("A filter with operator 'in' needs a non-empty array value.")
            parameters.extend(value)
            return f"{field} IN ({', '.join('?' for _ in value)})"
        raise AnalysisError(f"Unsupported filter operator '{operator}'.")

    def _measures(self, kind: AnalysisOperationType, parameters: Mapping[str, Any]) -> str:
        """집계나 그룹 연산의 select 목록. select 목록의 조건 값은 SQL 텍스트에서 안쪽 문장의 값보다
        앞에 오므로 그 앞에 넣는다."""
        selected: list[Any] = []
        specs = aggregate_specs(kind, parameters)
        measures = [self._aggregate_expression(spec, selected) for spec in specs] or [f"COUNT(*) AS {_quote_identifier('count')}"]
        self.parameters[:0] = selected
        return ", ".join(measures)

    def _aggregate_expression(self, parameters: Mapping[str, Any], selected: list[Any]) -> str:
        field_name = _string_parameter_from(parameters, "field")
        field = _quote_identifier(field_name)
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
            cast = "TRY_CAST" if self.dialect == "duckdb" else "CAST"
            value = f"{cast}({field} AS DOUBLE)"
            expression = f"{function.upper()}({f'CASE WHEN {condition} THEN {value} END' if condition else value})"
            if condition and function == "sum":
                # 조건을 만족하는 행이 없으면 합계는 알 수 없음이 아니라 0이다(아무것도 없는 평균은 비어 있다).
                expression = f"COALESCE({expression}, 0)"
        elif function in {"min", "max"}:
            expression = f"{function.upper()}({f'CASE WHEN {condition} THEN {field} END' if condition else field})"
        elif function in QUANTILES:
            if self.dialect != "duckdb":
                raise UnsupportedAnalysisError("Quartiles (p25, median, p75) are not available for this source.")
            value = f"TRY_CAST({field} AS DOUBLE)"
            expression = f"quantile_cont({f'CASE WHEN {condition} THEN {value} END' if condition else value}, {QUANTILES[function]})"
        else:
            raise AnalysisError(f"Unsupported aggregate function '{function}'.")
        return f"{expression} AS {_quote_identifier(alias)}"

    def _group_statement(self, relation: str, parameters: Mapping[str, Any], kind: AnalysisOperationType) -> str:
        fields = _string_list_parameter_from(parameters, "fields")
        bucket = parameters.get("bucket")
        if bucket is not None:
            if self.dialect not in {"duckdb", "sqlite"}:
                raise UnsupportedAnalysisError(
                    "Time bucketing is available for local files, SQLite and PostgreSQL, SQL Server, MySQL, and MariaDB sources; "
                    "group a pre-bucketed time column for this source."
                )
            # 라벨은 컬럼 이름을 유지한다. 첫 필드 뒤의 필드는 저장된 그대로 묶는 분할이다(예: 월 x 지역).
            if not fields or bucket not in _TIME_BUCKETS:
                raise AnalysisError("A time bucket needs one time field first and a unit of hour, day, month, or year.")
            key = _quote_identifier(fields[0])
            label = (
                f"strftime(TRY_CAST({key} AS TIMESTAMP), '{_TIME_BUCKETS[bucket]}')"
                if self.dialect == "duckdb"
                # SQLite는 날짜를 텍스트(또는 숫자)로 저장한다. strftime은 ISO 텍스트를 읽고 아니면 NULL을 돌려준다.
                else f"strftime('{_TIME_BUCKETS[bucket]}', {key})"
            )
            breakdown = [_quote_identifier(field) for field in fields[1:]]
            measure = self._measures(kind, parameters)
            groups = [label, *breakdown]
            selected = ", ".join([f"{label} AS {key}", *breakdown, measure])
            return f"SELECT {selected} FROM {relation} GROUP BY {', '.join(groups)} ORDER BY {self._order(groups)}"
        selected = [_quote_identifier(field) for field in fields]
        selected.append(self._measures(kind, parameters))
        quoted = [_quote_identifier(field) for field in fields]
        return f"SELECT {', '.join(selected)} FROM {relation} GROUP BY {', '.join(quoted)} ORDER BY {self._order(quoted)}"

    def _order(self, keys: list[str]) -> str:
        """DuckDB가 정렬하듯 빈(NULL) 키를 마지막에 둔 순서대로의 그룹 키. 모든 소스가 같은 순서를 준다."""
        if self.dialect == "sqlite":
            return ", ".join(f"{key} IS NULL, {key}" for key in keys)
        return ", ".join(keys)

    def _search_expression(self, operation: AnalysisOperation, pattern: bool) -> str:
        term = _string_parameter(operation, "term")
        fields = operation.parameters.get("fields", self.source_fields[self.plan.primary_source_id])
        if not isinstance(fields, Sequence) or isinstance(fields, (str, bytes)) or not fields or not all(isinstance(field, str) and field for field in fields):
            raise AnalysisError("Search fields must be a non-empty array of field names.")
        if pattern:
            self.parameters.extend([term] * len(fields))
            return " OR ".join(f"regexp_matches(CAST({_quote_identifier(field)} AS VARCHAR), ?, 'i')" for field in fields)
        self.parameters.extend([f"%{term.lower()}%"] * len(fields))
        return " OR ".join(f"LOWER(CAST({_quote_identifier(field)} AS VARCHAR)) LIKE ?" for field in fields)

    def _join_statement(self, relation: str, operation: AnalysisOperation) -> str:
        right_source_id = _string_parameter(operation, "right_source_id")
        if right_source_id not in self.plan.source_ids or right_source_id == self.plan.primary_source_id:
            raise AnalysisError("Join right_source_id must be a distinct source in AnalysisPlan.source_ids.")
        left_key = _quote_identifier(_string_parameter(operation, "left_field"))
        right_key = _quote_identifier(_string_parameter(operation, "right_field"))
        right_alias = _quote_identifier("right_source")
        selected = ["left_source.*"]
        selected.extend(
            f"{right_alias}.{_quote_identifier(field)} AS {_quote_identifier(f'{right_source_id}.{field}')}"
            for field in self.source_fields[right_source_id]
        )
        return (
            f"SELECT {', '.join(selected)} FROM {relation} AS left_source "
            f"INNER JOIN {_quote_identifier(right_source_id)} AS {right_alias} ON left_source.{left_key} = {right_alias}.{right_key}"
        )



def duckdb_file_reader(source: AnalysisSource) -> str | None:
    """로컬 파일·로그 소스를 읽는 DuckDB 표현 하나(블록 계획의 CTE, 모델이 쓴 질의의 view, 컬럼 타입 읽기가 함께 쓴다).
    view는 parameter를 받지 않으므로 경로와 인코딩은 literal이다. 읽을 수 없는 형식이면 None이다."""
    kind = (source.format_hint or source.metadata.format).upper()
    path = _sql_string(str(source.location))
    if kind in {"CSV", "DELIMITED"}:
        return f"read_csv_auto({path}, header=true, encoding={_sql_string(_duckdb_text_encoding(source.text_encoding))})"
    if kind == "TSV":
        return f"read_csv_auto({path}, header=true, delim='\\t', encoding={_sql_string(_duckdb_text_encoding(source.text_encoding))})"
    if kind in {"JSON", "JSONL", "JSON_LINES", "EVENT_LOG"}:
        return f"read_json_auto({path}, format='auto', ignore_errors=true)"
    if kind == "PARQUET":
        return f"read_parquet({path})"
    if kind == "ACCESS_LOG":
        return _access_log_expression(path)
    return None


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _access_log_expression(path: str) -> str:
    """DuckDB 안에서 common/combined 로그를 parse하고 형식이 잘못된 줄은 버린다.
    받는 줄은 데스크톱 탐지·미리보기(``src-tauri/src/data_source/event_log.rs`` ``parse_access_log_line``)와 같다:
    앞뒤 공백을 뺀 줄에서 첫 토큰이 client IP, IP와 ``[`` 사이(identity·user)는 무엇이든, ``[시각]`` 뒤 따옴표 안 요청은
    대문자 method와 path가 있고 protocol은 없어도 되며, 그 뒤 숫자 status와 숫자나 ``-``인 bytes, referer·user agent는
    따옴표로 있을 때만 읽는다(없으면 빈 글자).
    시각(``[03/Sep/2026:10:00:00 +0000]``)은 줄에 적힌 offset으로 UTC를 구해 사용자 기준 시간대의 시간대 없는 현지 시각으로
    읽는다. 다른 파일의 시간대 없는 시각 컬럼처럼 현지 시각으로 다뤄지고, 기간 조건·월 묶기가 문자열이 아닌 시각에 걸린다.
    기준 시간대는 고정 offset이다(``user_time``과 같이 서머타임은 따라가지 않는다)."""
    import datetime

    from user_time import user_now

    offset = user_now().utcoffset() or datetime.timedelta(0)
    minutes = int(offset.total_seconds() // 60)
    pattern = (r'^(\S+)[^\[]*\[([^\]]*)\]\s*"\s*([A-Z]+)\s+([^"\s]+)(?:\s+([^"\s]+))?[^"]*"\s*([0-9]+)\s+([0-9]+|-)'
               r'(?:\s+"([^"]*)"(?:\s*"([^"]*)")?)?(?:\s.*)?$')
    line = f"trim({_quote_identifier('line')})"
    raw = f"read_csv({path}, delim='\\x1f', columns={{'line':'VARCHAR'}}, header=false, ignore_errors=true)"
    stamp = f"try_strptime(regexp_extract({line}, '{pattern}', 2), '%d/%b/%Y:%H:%M:%S %z')"
    return (
        "(SELECT "
        f"regexp_extract({line}, '{pattern}', 1) AS {_quote_identifier('client_ip')}, "
        f"CAST(timezone('UTC', {stamp}) AS TIMESTAMP) + INTERVAL ({minutes}) MINUTE AS {_quote_identifier('timestamp')}, "
        f"regexp_extract({line}, '{pattern}', 3) AS {_quote_identifier('method')}, "
        f"regexp_extract({line}, '{pattern}', 4) AS {_quote_identifier('path')}, "
        f"regexp_extract({line}, '{pattern}', 5) AS {_quote_identifier('protocol')}, "
        f"TRY_CAST(regexp_extract({line}, '{pattern}', 6) AS INTEGER) AS {_quote_identifier('status')}, "
        f"TRY_CAST(NULLIF(regexp_extract({line}, '{pattern}', 7), '-') AS BIGINT) AS {_quote_identifier('bytes')}, "
        f"regexp_extract({line}, '{pattern}', 8) AS {_quote_identifier('referer')}, "
        f"regexp_extract({line}, '{pattern}', 9) AS {_quote_identifier('user_agent')} "
        f"FROM {raw} WHERE regexp_matches({line}, '{pattern}'))"
    )



def _duckdb_text_encoding(value: str | None) -> str:
    """데스크톱의 닫힌 인코딩 어휘를 DuckDB용으로만 번역한다."""
    encodings = {
        None: "utf-8",
        "UTF_8": "utf-8",
        "CP949": "CP949",
        "EUC_KR": "EUC_KR",
        "UTF_16_LE": "utf-16le",
        "UTF_16_BE": "utf-16be",
    }
    try:
        return encodings[value]
    except KeyError as error:
        raise AnalysisError("Analysis execution received an unsupported text encoding.") from error


def _parenthesize(statement: str) -> str:
    return statement if statement.startswith("(") and statement.endswith(")") else f"({statement})"


def _quote_identifier(value: str) -> str:
    if not value or "\x00" in value:
        raise AnalysisError("Analysis identifier is invalid.")
    return '"' + value.replace('"', '""') + '"'


