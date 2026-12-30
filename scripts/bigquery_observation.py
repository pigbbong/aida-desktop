"""BigQuery 테이블을 연결·새로고침할 때 하는 관찰(``draft-metadata`` 명령). 보통 테이블마다 질의 두 건.

BigQuery는 질의마다 읽은 컬럼 전체 크기로 요금을 매기고 왕복이 느리다. 그래서 다른 데이터베이스처럼 필드마다 probe하지
않고(``data_profile``, ``column_reading``, ``metadata_draft.code_maps``), 같은 정보를 묶어서 읽는다.

1. 모든 필드를 한 번 읽어 필드별 범위·고유값 수(근사)와 앞 행 표본을 얻는다. 표본으로 저장 형식과 작은 코드표를 본다.
2. 고유값이 적은 텍스트 필드만 다시 읽어 저장값과 행 수를 정확히 센다("모든 저장값"으로 쓰이므로 근사로 두지 않는다).

두 단계는 각각 테이블당 ``MAX_BYTES_PER_STEP``까지만 읽고, 질의 하나는 연결의 조회량 상한도 지킨다. 상한을 넘는 질의는 요금
없이 거절되므로 총량에 세지 않고 필드를 반으로 나눠 따로 읽는다. 총량이나 단계의 시간을 다 쓰면 남은 필드를 읽지 않는다(시간,
텍스트, 숫자 순으로 먼저 읽는다). 읽을 권한이 없는 컬럼이 하나라도 있으면 BigQuery가 질의 전체를 거절하므로, 요금 없는 dry run으로
그 컬럼만 가려내고 나머지를 읽는다. dry run은 통과하고 실행만 거절되거나 다른 이유로 거절되면(파티션 조건이 필수인 테이블) 거기서
멈추고 그때까지 읽은 필드만 남긴다(한 번에 읽는 보통 테이블은 관찰이 빈다). 초안과 질문은 그대로 돈다.
"""

from __future__ import annotations

import datetime
import json
import math
import time
from dataclasses import dataclass, field as dataclass_field, replace
from typing import Any, Callable, Mapping, Sequence

from analysis_models import AnalysisError, AnalysisSource
from bigquery_source import MIN_MAX_BYTES_BILLED, BigQueryAccessError, BigQuerySizeLimitError, quote_identifier
from data_profile import MAX_VALUE_CHARACTERS, SourceProfile, _listable, _number, _ordered, _text_moment
from time_ranges import MAX_PROBED_FIELDS, _bound

# 한 단계가 테이블 하나에서 읽을 수 있는 총량(두 단계이므로 테이블당 최대 1GB). 사용자가 부른 질의가 아니므로 연결 상한이 커도 넘지 않는다.
MAX_BYTES_PER_STEP = 512 * 1024 ** 2
OBSERVATION_TIMEOUT_SECONDS = 30.0
# 한 단계가 테이블 하나에 쓰는 시간(잘게 나눠 읽는 테이블도 여기서 멈춘다).
MAX_SECONDS_PER_STEP = 120.0
MAX_OBSERVED_FIELDS = 200
# 저장값을 나열하는 필드 수: 로컬 파일과 같다(값이 모델과 응답에 실리므로 넓은 테이블에서도 양을 제한한다).
MAX_LISTED_FIELDS = MAX_PROBED_FIELDS
# 한 단계에서 보내는 질의 수(요금 없이 거절된 것 포함): 모든 필드를 하나씩까지 나눠도 이 안이다. 읽는 양은 총량이 제한한다.
MAX_STATEMENTS_PER_STEP = 2 * MAX_OBSERVED_FIELDS
# 표본: 코드표 판단(전체를 담았는지)에 한 행이 더 필요하다.
MAX_SAMPLED_ROWS = 501
MAX_SAMPLED_FIELDS = 60
MAX_SAMPLED_CHARACTERS = 120
_TIME_TYPES = {"DATE", "DATETIME", "TIMESTAMP", "TIME"}
_NUMBER_TYPES = {"INT64", "FLOAT64", "NUMERIC", "BIGNUMERIC"}
# 표본에 담는 타입: 값의 글자가 저장 형식을 보여 줄 수 있는 것(날짜·실수 타입은 타입이 이미 말한다).
_SAMPLED_TYPES = {"STRING", "INT64", "NUMERIC", "BIGNUMERIC"}


@dataclass(frozen=True)
class TableObservation:
    """테이블 하나의 관찰. ``sample``은 ``{필드: 앞 행 값(글자)}``이고 텍스트 필드 값이 잘렸으면 그 필드는 ``cut_fields``에 있다."""

    profile: SourceProfile = SourceProfile()
    sample: Mapping[str, list[str | None]] = dataclass_field(default_factory=dict)
    text_fields: tuple[str, ...] = ()
    cut_fields: frozenset[str] = frozenset()
    row_count: int = 0
    aligned: bool = False  # 표본의 같은 번째 값이 같은 행인지


def observe_table(source: AnalysisSource, max_listed: int) -> TableObservation:
    """``source``(BigQuery 테이블 하나)의 관찰. 연결하거나 읽을 수 없으면 비어 있다(초안은 그대로 진행한다)."""
    from direct_database import open_direct_database, validate_direct_database_config

    kinds = {item.name: item.data_type.upper().split("(")[0].strip() for item in source.metadata.fields}
    ranked = [name for wanted in (_TIME_TYPES, {"STRING"}, _NUMBER_TYPES) for name, kind in kinds.items() if kind in wanted]
    if not ranked or source.database_password is None:
        return TableObservation()
    try:
        config = validate_direct_database_config(source.dialect, source.database_config)
        connection = open_direct_database(config, source.database_password)
    except AnalysisError:
        return TableObservation()
    try:
        table = _table_name(source)
        parts = _read_in_parts(connection, table, ranked[:MAX_OBSERVED_FIELDS], lambda names: _overview_statement(table, names, kinds))
        observed, few = _merged([_read_overview(rows[0], names, kinds, max_listed) for names, rows in parts])
        counted = _read_in_parts(connection, table, few, lambda names: _values_statement(table, names)) if few else []
        stored = tuple(item for names, rows in counted for item in _stored_values(names, rows, max_listed))
        return replace(observed, profile=replace(observed.profile, stored_values=stored))
    except Exception:  # noqa: BLE001 - 읽을 수 없는 답이면 이 테이블의 관찰만 비운다(같은 요청의 다른 테이블과 초안은 그대로)
        return TableObservation()
    finally:
        connection.close()


def _table_name(source: AnalysisSource) -> str:
    from sql_runner import table_names

    return ".".join(quote_identifier(part) for part in table_names({source.metadata.source_id: source})[source.metadata.source_id].split("."))


def _read_in_parts(connection: Any, table: str, names: Sequence[str],
                   statement: Callable[[Sequence[str]], str]) -> list[tuple[list[str], list[tuple[Any, ...]]]]:
    """``(함께 읽은 필드, 행)``의 목록. 권한 없는 필드는 빼고, 상한을 넘는 묶음은 반으로 나눠 따로 읽는다.
    총량이나 시간을 다 쓰면 거기서 멈춘다."""
    allowed, left = connection.config, MAX_BYTES_PER_STEP
    deadline = time.monotonic() + MAX_SECONDS_PER_STEP
    waiting, read = [list(names)], []
    try:
        for _ in range(MAX_STATEMENTS_PER_STEP):
            seconds = deadline - time.monotonic()
            if not waiting or left < MIN_MAX_BYTES_BILLED or seconds <= 0:
                break
            part = waiting.pop(0)
            connection.timeout = min(OBSERVATION_TIMEOUT_SECONDS, seconds)
            connection.config = replace(allowed, max_bytes_billed=min(allowed.max_bytes_billed, left))
            cursor = connection.cursor()
            try:
                rows = cursor.execute(statement(part)).fetchall()
            except BigQuerySizeLimitError:
                waiting[:0] = _halves(part)
                continue
            except BigQueryAccessError:
                remaining = [name for group in (part, *waiting) for name in group]
                permitted = _permitted(connection, table, remaining, deadline)
                if not permitted or len(permitted) == len(remaining):
                    break  # 읽을 것이 없거나, dry run으로는 막힌 필드를 알 수 없다: 실행해 보며 찾으면 요금이 붙으므로 멈춘다
                waiting = [permitted]
                continue
            left -= max(cursor.bytes_read, MIN_MAX_BYTES_BILLED)  # BigQuery는 질의마다 최소 10MB를 청구한다
            read.append((part, rows))
    except Exception:  # noqa: BLE001 - 거절되거나 읽을 수 없는 값이 있어도 읽은 데까지로 초안을 만든다(값이 담긴 오류 문구는 내보내지 않는다)
        pass
    finally:
        connection.config = allowed
    return read


def _permitted(connection: Any, table: str, names: Sequence[str], deadline: float) -> list[str]:
    """함께 읽으면 거절되는 ``names`` 중 이 계정이 읽을 수 있는 필드(순서 유지). 요금 없는 dry run만 보낸다.
    필드를 하나도 쓰지 않는 질의도 거절되면 테이블 자체를 읽을 수 없는 것이므로 거기서 끝낸다."""
    def denied(columns: str) -> bool:
        connection.timeout = min(OBSERVATION_TIMEOUT_SECONDS, deadline - time.monotonic())
        try:
            connection.cursor().estimate(f"SELECT {columns} FROM {table}")
        except BigQueryAccessError:
            return True
        return False

    if denied("COUNT(*)"):
        return []
    found: list[str] = []
    waiting = _halves(names)
    while waiting and time.monotonic() < deadline:
        part = waiting.pop(0)
        if denied(", ".join(quote_identifier(name) for name in part)):
            waiting[:0] = _halves(part)
        else:
            found += part
    return found


def _halves(names: Sequence[str]) -> list[list[str]]:
    """두 묶음으로. 하나뿐이면 더 나눌 것이 없으므로 비어 있다."""
    middle = len(names) // 2
    return [list(names[:middle]), list(names[middle:])] if middle else []


def _merged(parts: Sequence[tuple[TableObservation, list[str]]]) -> tuple[TableObservation, list[str]]:
    """나눠 읽은 관찰을 하나로. 표본은 묶음마다 다른 행일 수 있어 필드 사이의 대응(코드표)에는 쓰지 않는다(``aligned``)."""
    if not parts:
        return TableObservation(), []
    seen = [part for part, _ in parts]
    return TableObservation(
        SourceProfile(numeric_ranges=tuple(item for part in seen for item in part.profile.numeric_ranges),
                      time_ranges=tuple(item for part in seen for item in part.profile.time_ranges)),
        {name: values for part in seen for name, values in part.sample.items()},
        tuple(name for part in seen for name in part.text_fields), frozenset().union(*(part.cut_fields for part in seen)),
        seen[0].row_count, len(seen) == 1,
    ), [name for _, few in parts for name in few][:MAX_LISTED_FIELDS]


# ---- 질의 1: 범위·고유값 수·표본 ------------------------------------------------------------------


def _sampled(names: Sequence[str], kinds: Mapping[str, str]) -> list[str]:
    return [name for name in names if kinds[name] in _SAMPLED_TYPES][:MAX_SAMPLED_FIELDS]


def _overview_statement(table: str, names: Sequence[str], kinds: Mapping[str, str]) -> str:
    """테이블을 한 번 훑는 집계 한 행: 행 수, 표본(JSON 글자), 필드별 측정값(텍스트 다섯, 그 밖은 최소·최대)."""
    measures = ["COUNT(*)"]
    cells = [f"SUBSTR({quote_identifier(name)}, 1, {MAX_SAMPLED_CHARACTERS + 1})" if kinds[name] == "STRING"
             else f"CAST({quote_identifier(name)} AS STRING)" for name in _sampled(names, kinds)]
    measures.append(f"TO_JSON_STRING(ARRAY_AGG(TO_JSON_STRING([{', '.join(cells)}]) LIMIT {MAX_SAMPLED_ROWS}))" if cells else "''")
    for name in names:
        column = quote_identifier(name)
        if kinds[name] == "STRING":
            text = f"NULLIF(TRIM({column}), '')"
            measures += [f"COUNT({text})", f"APPROX_COUNT_DISTINCT({column})", f"COUNT(SAFE_CAST({text} AS DATETIME))",
                         f"MIN(SUBSTR({text}, 1, {MAX_VALUE_CHARACTERS}))", f"MAX(SUBSTR({text}, 1, {MAX_VALUE_CHARACTERS}))"]
        else:
            measures += [f"MIN({column})", f"MAX({column})"]
    return f"SELECT {', '.join(f'{measure} AS m{index}' for index, measure in enumerate(measures))} FROM {table}"


def _read_overview(row: Sequence[Any], names: Sequence[str], kinds: Mapping[str, str], max_listed: int) -> tuple[TableObservation, list[str]]:
    """``(저장값을 뺀 관찰, 저장값을 셀 텍스트 필드)``."""
    numbers: list[tuple[str, float | int, float | int]] = []
    times: list[tuple[str, str, str]] = []
    few: list[str] = []
    position = 2
    for name in names:
        if kinds[name] == "STRING":
            present, distinct, readable, low, high = row[position:position + 5]
            position += 5
            if not present:
                continue
            start, end = _text_moment(low), _text_moment(high)
            if readable == present and start is not None and end is not None:
                times.append((name, _bound(start), _bound(end)))
            elif distinct <= max_listed * 2:  # 고유값 수는 근사다: 정확한 수는 질의 2가 세고 넘으면 뺀다
                few.append(name)
            continue
        low, high = row[position:position + 2]
        position += 2
        if low is None or high is None:
            continue
        if kinds[name] in _TIME_TYPES:
            times.append((name, _bound(low), _bound(high)))
        elif math.isfinite(low) and math.isfinite(high):
            numbers.append((name, _number(low), _number(high)))
    sampled = _sampled(names, kinds)
    records = [json.loads(record) for record in json.loads(row[1] or "[]") or []]
    sample = {name: [record[index] for record in records] for index, name in enumerate(sampled)}
    cut = frozenset(name for name, values in sample.items() if any(value and len(value) > MAX_SAMPLED_CHARACTERS for value in values))
    return TableObservation(SourceProfile(numeric_ranges=tuple(numbers), time_ranges=tuple(times)), sample,
                            tuple(name for name in sampled if kinds[name] == "STRING"), cut, int(row[0]), True), few


# ---- 질의 2: 저장값 ----------------------------------------------------------------------------


def _values_statement(table: str, names: Sequence[str]) -> str:
    """고유값이 적은 텍스트 필드들의 (필드 번호, 값, 행 수). 컬럼을 한 번씩만 읽는다."""
    pairs = ", ".join(f"STRUCT({index} AS i, {quote_identifier(name)} AS s)" for index, name in enumerate(names))
    return (f"SELECT v.i AS i, v.s AS s, COUNT(*) AS n FROM {table}, UNNEST([{pairs}]) AS v "
            f"WHERE TRIM(v.s) <> '' AND CHAR_LENGTH(v.s) <= {MAX_VALUE_CHARACTERS} GROUP BY v.i, v.s")


def _stored_values(names: Sequence[str], rows: Sequence[tuple[Any, ...]], max_listed: int) -> tuple[tuple[str, tuple[tuple[str, int], ...]], ...]:
    found: dict[str, list[tuple[str, int]]] = {}
    for index, stored, count in rows:
        text = _listable(stored)
        if text is not None:
            found.setdefault(names[int(index)], []).append((text, int(count)))
    return tuple((name, tuple(_ordered(found[name]))) for name in names if name in found and len(found[name]) <= max_listed)
