"""결과 컬럼의 의미(``ChartSpec.fieldMeanings``): 답 문장, 차트 행 순서, 화면의 차트·표, 대시보드 새로고침이 같이 쓰는 한 곳.

컬럼마다 하나다(근거가 없는 컬럼은 없다).
- ``{"kind": "TIME", "grain": "MONTH"}``: 시간. ``grain``은 그 값이 뜻하는 단위(YEAR, QUARTER, MONTH, WEEK, DAY, HOUR,
  MINUTE, INSTANT). 계획이 시간 컬럼이라고 했지만 단위를 읽을 수 없으면(월 번호 1~12, "1분기") ``grain``이 없다.
- ``{"kind": "CYCLE", "cycle": "HOUR_OF_DAY"}``: 시각·요일·월 같은 주기 번호(HOUR_OF_DAY, DAY_OF_WEEK, MONTH_OF_YEAR, QUARTER_OF_YEAR).
- ``{"kind": "MEASURE", "scale": "PERCENT"}``: 비율 값(%)과 비율의 차이(%p)의 척도. PERCENT는 0~100, FRACTION은 0~1이며 표시할 때만
  100을 곱한다. 계획이 컬럼마다 선언한다(``declared_column_units``). 값의 크기나 컬럼 이름으로 정하지 않는다.
- ``{"kind": "CODE", "values": {"F": "여자"}}``: 저장된 값마다 사용자가 메타데이터에 적은 뜻. 결과 값은 그대로 두고 보일 때만 바꾼다.
  원본 컬럼의 메타데이터가 근거라 ``answer_text.column_display``가 정한다(``field_meanings``는 계획과 값만 본다).

근거 우선순위: 질의의 출력식(``sql_guard.output_meanings``, 맞게 읽는 것으로 확인한 식만) → 모델의 컬럼 선언(SQL
``columnTimes``) → 계획 선언(블록 연산의 ``bucket``, SQL ``timeColumn``·``columnUnits``) → 값의 타입(date·datetime)과 연-월-일 글.
시간·주기 의미는 어느 근거에서 왔든 결과 값과 맞는지 확인한다(``_consistent``): 월이라면 모든 값이 그달 1일 0시나 연-월 글,
시각이라면 0~23 정수다. 맞지 않으면 그 근거를 버리고 다음 근거를 본다. 근거가 없으면 추측하지 않는다: 계획이 말하지 않은
"2026-07" 같은 글은 코드와 구분할 수 없으므로 의미가 없다. 결과 값은 바꾸지 않는다. 표시가 단위에 맞춘다(``time_text``).
"""

from __future__ import annotations

import datetime
import decimal
import math
import re
from typing import Any, Mapping, Sequence

from analysis_models import AnalysisOperationType, AnalysisPlan, AnalysisResult

TIME = "TIME"
CYCLE = "CYCLE"
MEASURE = "MEASURE"
CODE = "CODE"
GRAINS = ("YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "INSTANT")
CYCLES = ("HOUR_OF_DAY", "DAY_OF_WEEK", "MONTH_OF_YEAR", "QUARTER_OF_YEAR")
SCALES = ("PERCENT", "FRACTION")
# 척도가 있는 단위: 비율과, 비율 둘의 차이(퍼센트포인트).
PERCENT_UNITS = ("%", "%p")
_DECLARED_SCALES = {"percent": "PERCENT", "fraction": "FRACTION"}
# 값 뒤에 붙는 짧은 단위 말. 숫자나 부호로 시작하면 값과 이어져 다른 수로 읽힌다("5" + "1000원").
_UNIT_TEXT = re.compile(r"^[^\W\d_][^\r\n]{0,15}$|^[%‰°$€£¥₩][^\r\n]{0,15}$")

# 날짜·시각 글: 연-월-일 뒤에 공백이나 T와 시[:분[:초[.소수]]].
_DATE_TEXT = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2})(?::(\d{2})(?::(\d{2})(?:\.(\d+))?)?)?)?$")
# 계획이 시간 컬럼이라고 한 글만 연-월·연으로 읽는다.
_YEAR_MONTH_TEXT = re.compile(r"^(\d{4})-(\d{2})$")
_YEAR_TEXT = re.compile(r"^(\d{4})$")
_BUCKET_GRAINS = {"year": "YEAR", "month": "MONTH", "day": "DAY", "hour": "HOUR"}
# 주기 번호가 가질 수 있는 값(요일은 엔진마다 0이나 1부터, 7까지).
_CYCLE_RANGES = {"HOUR_OF_DAY": (0, 23), "DAY_OF_WEEK": (0, 7), "MONTH_OF_YEAR": (1, 12), "QUARTER_OF_YEAR": (1, 4)}


def field_meanings(plan: AnalysisPlan | None, result: AnalysisResult) -> dict[str, dict[str, str]]:
    """결과 컬럼별 의미. 계획이 없으면(예전 경로) 값의 타입만 근거로 쓴다."""
    columns = tuple(result.columns)
    rows = result.rows
    meanings: dict[str, dict[str, str]] = {}
    query = _query(plan)

    def propose(column: str, meaning: dict[str, str]) -> None:
        # 앞선 근거가 이미 정했으면 그대로, 아니면 결과 값과 맞을 때만 받는다.
        if column in columns and column not in meanings and _consistent([row.get(column) for row in rows], meaning):
            meanings[column] = meaning

    if query is not None:
        for column, (_, scale) in declared_column_units(query).items():
            if scale is not None and column in columns:
                meanings[column] = {"kind": MEASURE, "scale": scale}
        for column, meaning in _made_meanings(query, columns).items():
            propose(column, meaning)
        for column, meaning in declared_column_times(query).items():
            propose(column, meaning)
    for column, grain in _bucket_grains(plan, columns).items():
        propose(column, {"kind": TIME, "grain": grain})
    declared = declared_time_column(plan, columns)
    if declared is not None and declared not in meanings:
        grain = _declared_grain(rows, declared)
        meanings[declared] = {"kind": TIME, "grain": grain} if grain else {"kind": TIME}
    for column in columns:
        if column not in meanings:
            grain = _value_grain([row.get(column) for row in rows])
            if grain is not None:
                meanings[column] = {"kind": TIME, "grain": grain}
    return {column: meanings[column] for column in columns if column in meanings}


def declared_column_times(query: Mapping[str, Any] | None) -> dict[str, dict[str, str]]:
    """모델이 계획에 선언한 컬럼별 시간 단위·주기(``columnTimes``, sql_planning이 형태를 검사해 저장). 값과의 대조는
    ``field_meanings``가 한다. 형태가 맞지 않는 항목은 버린다(저장된 계획에서도 온다)."""
    declared: dict[str, dict[str, str]] = {}
    items = query.get("columnTimes") if query is not None else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping) or not isinstance(item.get("column"), str):
            continue
        kind, unit = item.get("kind"), item.get("unit")
        if kind == TIME and unit in GRAINS:
            declared[item["column"]] = {"kind": TIME, "grain": unit}
        elif kind == CYCLE and unit in CYCLES:
            declared[item["column"]] = {"kind": CYCLE, "cycle": unit}
    return declared


def declared_column_units(query: Mapping[str, Any] | None) -> dict[str, tuple[str, str | None]]:
    """계획이 선언한 컬럼별 ``(단위, 척도)``(``columnUnits``). 척도는 %와 %p에만 있고, 그 둘은 척도가 있어야 한다: 0~1인지
    0~100인지 말하지 않은 %는 어떻게 보일지 정할 수 없으므로 버린다. 주 숫자 하나의 척도만 적던 예전 계획
    (``rateScale``)은 그 컬럼의 % 선언으로 읽는다."""
    declared: dict[str, tuple[str, str | None]] = {}
    if query is None:
        return declared
    scale, value_column = _DECLARED_SCALES.get(str(query.get("rateScale"))), query.get("valueColumn")
    if scale is not None and isinstance(value_column, str):
        declared[value_column] = ("%", scale)
    items = query.get("columnUnits")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping) or not isinstance(item.get("column"), str) or not isinstance(item.get("unit"), str):
            continue
        unit = item["unit"].strip()
        scale = _DECLARED_SCALES.get(str(item.get("scale"))) if unit in PERCENT_UNITS else None
        if _UNIT_TEXT.match(unit) and (scale is not None or unit not in PERCENT_UNITS):
            declared[item["column"]] = (unit, scale)
    return declared


def _made_meanings(query: Mapping[str, Any], columns: Sequence[str]) -> dict[str, dict[str, str]]:
    """질의의 출력식이 말하는 시간·주기 의미(``sql_guard.output_meanings``)."""
    from mongo_outputs import output_meanings as pipeline_meanings, query_pipeline
    from sql_guard import output_meanings

    pipeline = query_pipeline(query)
    if pipeline is not None:
        return {column: {"kind": kind, ("grain" if kind == TIME else "cycle"): value}
                for column, (kind, value) in pipeline_meanings(pipeline, columns).items()}
    statement, engine = query.get("statement"), query.get("engine")
    if not isinstance(statement, str) or not isinstance(engine, str):
        return {}
    return {column: {"kind": kind, ("grain" if kind == TIME else "cycle"): value}
            for column, (kind, value) in output_meanings(statement, engine).items()}


def _consistent(values: Sequence[Any], meaning: Mapping[str, str]) -> bool:
    """시간·주기 의미가 결과 값과 맞는지. 월은 모든 값이 그달 1일 0시(또는 연-월 글), 분기는 1·4·7·10월 1일, 주는 0시이고
    모두 같은 요일, 일은 0시, 시는 0분, 연은 1월 1일(또는 연도 숫자)이다. 단위 없는 시각(INSTANT)은 읽을 수 있는 시각이면 된다.
    주기는 그 범위의 정수다(글 "07"도 정수로 읽는다). 읽을 수 없는 값이 하나라도 있으면 맞지 않는다. 값이 없으면 반증할 것이
    없으므로 맞다."""
    present = [value for value in values if value is not None]
    kind = meaning.get("kind")
    if kind == CYCLE:
        low, high = _CYCLE_RANGES.get(str(meaning.get("cycle")), (0, -1))
        return all((number := _whole_number(value)) is not None and low <= number <= high for value in present)
    if kind != TIME or meaning.get("grain") is None:
        return True
    grain = str(meaning["grain"])
    weekdays = set()
    for value in present:
        if grain == "YEAR" and not isinstance(value, datetime.date) and (number := _whole_number(value)) is not None:
            if not 1 <= number <= 9999:
                return False
            continue
        parts = _time_parts(value)
        if parts is None:
            return False
        if grain == "INSTANT":
            continue
        year, month, day, hour, minute, second, fraction = parts
        if second or fraction or (minute and grain != "MINUTE") or (hour and grain not in ("HOUR", "MINUTE")):
            return False
        if (grain in ("YEAR", "QUARTER", "MONTH") and day != 1) or (grain == "YEAR" and month != 1) or (grain == "QUARTER" and month not in (1, 4, 7, 10)):
            return False
        weekdays.add(datetime.date(year, month, day).weekday())
    return grain != "WEEK" or len(weekdays) <= 1


def _whole_number(value: Any) -> int | None:
    """정수로 읽히는 값(정수, 소수점 아래가 0인 수, 네 자리까지의 숫자 글). 참거짓·날짜·다른 글은 None."""
    import decimal

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, (float, decimal.Decimal)):
        return int(value) if value == int(value) else None
    if isinstance(value, str) and re.fullmatch(r"\s*\d{1,4}\s*", value):
        return int(value)
    return None


def declared_time_column(plan: AnalysisPlan | None, columns: Sequence[str]) -> str | None:
    """계획이 시간으로 묶었다고 말하는 컬럼: SQL 질의의 ``timeColumn``, 또는 블록 계획의 시계열 연산 첫 필드.
    컬럼 이름이 아니라 계획으로 판단한다."""
    query = _query(plan)
    if query is not None:
        column = query.get("timeColumn")
        return column if isinstance(column, str) and column in columns else None
    if plan is None:
        return None
    for operation in reversed(plan.operations):
        fields = operation.parameters.get("fields")
        timed = operation.operation == AnalysisOperationType.TIMESERIES or (
            operation.operation in {AnalysisOperationType.GROUP_BY, AnalysisOperationType.COMPARE} and operation.parameters.get("bucket") is not None
        )
        if timed and isinstance(fields, list) and fields and fields[0] in columns:
            return fields[0]
    return None


def time_axis(plan: AnalysisPlan | None, columns: Sequence[str], meanings: Mapping[str, Mapping[str, str]]) -> str | None:
    """차트가 시간 축으로 고르는 컬럼: 계획이 말한 시간 컬럼, 없으면 질의가 기간으로 만들었거나(자르기·형식·생성) 모델이 기간이라고
    선언했고 값과 맞는 첫 컬럼.
    값이 그냥 날짜인 컬럼(주문일 목록)은 기간 묶음이 아니므로 시간 축으로 고르지 않는다."""
    declared = declared_time_column(plan, columns)
    if declared is not None:
        return declared
    query = _query(plan)
    if query is None:
        return None
    made = {**declared_column_times(query), **_made_meanings(query, columns)}
    return next((column for column in columns if made.get(column, {}).get("kind") == TIME and meanings.get(column, {}).get("kind") == TIME), None)


def is_timed(meanings: Mapping[str, Mapping[str, str]] | None, column: str) -> bool:
    """시간이나 주기 컬럼인지(축 순서를 시간 순으로 지키고 값 순위로 바꾸지 않는다)."""
    return (meanings or {}).get(column, {}).get("kind") in {TIME, CYCLE}


def scale_of(meanings: Mapping[str, Mapping[str, str]] | None, column: str) -> str | None:
    return (meanings or {}).get(column, {}).get("scale")


# 앞에 0을 채운 글("01")은 숫자를 쓴 것이 아니라 코드다.
_WRITTEN_INTEGER = re.compile(r"[+-]?(?:0|[1-9][0-9]*)")
_WRITTEN_NUMBER = re.compile(r"[+-]?(?:(?:0|[1-9][0-9]*)(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def code_text(value: Any) -> str | None:
    """메타데이터의 "저장된 값"과 맞춰 볼 글(frontend ``codeKey``와 같은 규칙, tests/fixtures/contracts/value-codes.json).
    참거짓은 true/false, 글은 앞뒤 빈칸 없이(고정 길이 문자 컬럼은 뒤를 빈칸으로 채운다). 숫자는 지수 없이 쓴 십진수다: 두 언어 모두
    실수를 같은 값으로 되돌아오는 가장 짧은 숫자들로 쓰므로 지수 표기만 풀면 같은 글이다(1.0은 "1", 1e-7은 "0.0000001")."""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, str):
        return value.strip(" ")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        text = format(decimal.Decimal(repr(value)), "f")
        text = text.rstrip("0").rstrip(".") if "." in text else text
        return "0" if text == "-0" else text
    return None


def written_number_text(text: str) -> str:
    """사용자가 숫자 컬럼에 적은 저장된 값(``1e-5``, ``1.50``)을 ``code_text``의 글로. 숫자로 읽을 수 없으면 적은 그대로다."""
    if not _WRITTEN_NUMBER.fullmatch(text):
        return text
    return code_text(int(text) if _WRITTEN_INTEGER.fullmatch(text) else float(text)) or text


def code_meaning(meanings: Mapping[str, Mapping[str, Any]] | None, column: str, value: Any) -> str | None:
    """값 하나의 뜻(CODE 컬럼에 적힌 값만), 없으면 None."""
    meaning = (meanings or {}).get(column, {})
    text = code_text(value) if meaning.get("kind") == CODE else None
    return meaning["values"].get(text) if text is not None else None


def time_text(value: Any, grain: str | None, korean: bool) -> str:
    """시간 값을 단위에 맞춘 글로: 한국어는 "2026년 3월", 영어는 "2026-03". 단위가 숨기는 부분이 0이나 1이 아니면
    (월 단위인데 15일) 그 부분까지 보인다. 초 단위 시각, 단위 없음, 읽을 수 없는 값은 저장된 그대로다."""
    parts = _time_parts(value)
    text = str(value)
    if parts is None or grain is None or grain == "INSTANT":
        return text
    year, month, day, hour, minute, second, fraction = parts
    if second or fraction:
        return text
    order = ("YEAR", "MONTH", "DAY", "HOUR", "MINUTE")
    base = {"QUARTER": "MONTH", "WEEK": "DAY"}.get(grain, grain)
    needed = "MINUTE" if minute else "HOUR" if hour else "DAY" if day != 1 else "MONTH" if month != 1 else "YEAR"
    level = order[max(order.index(base), order.index(needed))]
    if grain == "QUARTER" and level == "MONTH" and month in (1, 4, 7, 10):
        quarter = (month - 1) // 3 + 1
        return f"{year}년 {quarter}분기" if korean else f"{year} Q{quarter}"
    if korean:
        words = [f"{year}년", f"{month}월", f"{day}일", f"{hour}시", f"{minute}분"][: order.index(level) + 1]
        return " ".join(words) + (" 주" if grain == "WEEK" and level == "DAY" else "")
    shown = {"YEAR": f"{year:04d}", "MONTH": f"{year:04d}-{month:02d}", "DAY": f"{year:04d}-{month:02d}-{day:02d}",
             "HOUR": f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:00", "MINUTE": f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}"}[level]
    return f"week of {shown}" if grain == "WEEK" and level == "DAY" else shown


def _query(plan: AnalysisPlan | None) -> Mapping[str, Any] | None:
    """모델이 쓴 질의(``sql`` 연산 하나, 또는 MongoDB ``pipeline`` 연산 하나)의 parameters."""
    if plan is not None and len(plan.operations) == 1 and plan.operations[0].operation in {AnalysisOperationType.SQL, AnalysisOperationType.PIPELINE}:
        return plan.operations[0].parameters
    return None


def _bucket_grains(plan: AnalysisPlan | None, columns: Sequence[str]) -> dict[str, str]:
    """블록 계획이 시간 단위로 묶은 첫 필드(``bucket``)와 그 단위."""
    found: dict[str, str] = {}
    if plan is None or _query(plan) is not None:
        return found
    for operation in plan.operations:
        fields = operation.parameters.get("fields")
        grain = _BUCKET_GRAINS.get(str(operation.parameters.get("bucket")))
        if grain and isinstance(fields, list) and fields and fields[0] in columns:
            found[fields[0]] = grain
    return found


def _declared_grain(rows: Sequence[Mapping[str, Any]], column: str) -> str | None:
    """계획이 시간이라고 한 컬럼의 단위: 값의 타입이나 날짜 글, 아니면 연-월·연 글. 숫자나 다른 글은 단위를 모른다."""
    values = [row.get(column) for row in rows if row.get(column) is not None]
    grain = _value_grain(values)
    if grain is not None:
        return grain
    if values and all(isinstance(value, str) and _YEAR_MONTH_TEXT.match(value) for value in values):
        return "MONTH"
    if values and all(isinstance(value, str) and _YEAR_TEXT.match(value) for value in values):
        return "YEAR"
    return None


def _value_grain(values: Sequence[Any]) -> str | None:
    """값이 모두(빈 값 제외) 날짜·시각이거나 연-월-일 글이면 값이 쓰인 가장 작은 단위(0인 시·분·초는 빼고). 아니면 None.
    값이 모두 1일이어도 월로 줄이지 않는다: 기간이라는 근거는 질의나 계획에서만 온다."""
    present = [value for value in values if value is not None]
    if not present:
        return None
    order = ("DAY", "HOUR", "MINUTE", "INSTANT")
    finest = 0
    for value in present:
        if isinstance(value, bool) or not isinstance(value, (datetime.date, str)):
            return None
        parts = _time_parts(value)
        if parts is None or (isinstance(value, str) and not _DATE_TEXT.match(value.strip())):
            return None
        _, _, _, hour, minute, second, fraction = parts
        finest = max(finest, 3 if second or fraction else 2 if minute else 1 if hour else 0)
    return order[finest]


def _time_parts(value: Any) -> tuple[int, int, int, int, int, int, int] | None:
    """(연, 월, 일, 시, 분, 초, 소수) 또는 읽을 수 없으면 None. 연-월·연 글은 1일·1월로 채운다."""
    if isinstance(value, datetime.datetime):
        return (value.year, value.month, value.day, value.hour, value.minute, value.second, value.microsecond)
    if isinstance(value, datetime.date):
        return (value.year, value.month, value.day, 0, 0, 0, 0)
    if not isinstance(value, str):
        return None
    text = value.strip()
    match = _DATE_TEXT.match(text)
    if match:
        year, month, day, hour, minute, second, fraction = match.groups()
        parts = (int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0), int(fraction or 0))
    elif _YEAR_MONTH_TEXT.match(text):
        parts = (int(text[:4]), int(text[5:7]), 1, 0, 0, 0, 0)
    elif _YEAR_TEXT.match(text):
        parts = (int(text), 1, 1, 0, 0, 0, 0)
    else:
        return None
    try:
        datetime.datetime(*parts[:6])
    except ValueError:
        return None
    return parts
