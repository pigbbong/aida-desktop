"""질의 안의 기간 참조: 모델은 기간과 기준 필드를 고르고, 경계는 AIDA가 달력과 시간대로 계산한다.

모델은 ``{{period:<field>:<기간>}}``을 조건이 들어갈 자리에 쓴다(``WHERE {{period:o.ordered_at:2026-10}}``).
AIDA는 그 자리 글자만 ``(field >= 시작 AND field < 끝)``으로 바꾸고 질의의 나머지는 원문 그대로 둔다. 날짜를 세거나 UTC로 옮기는 계산을 모델이
하지 않으므로, 월말·연말·윤년이나 시간대 경계에서 하루를 빠뜨리는 실수가 질의에 들어가지 않는다.

기간은 사용자 현지 달력으로 적는다:
- 단위 하나: ``2026``(연), ``2026-10``(월), ``2026-10-05``(일), ``2026-10-05T09``(시). 그 단위 전체다.
- 구간 ``A..B``: A의 시작부터. B가 단위면 B의 끝까지(포함), 분까지 적은 시각(``2026-10-05T09:30``)이면
  그 시각 직전까지(제외).
- 상대 기간: 요청의 기준 시각(요청당 한 번 정한 "now")에서 계산한다.
  - 달력 단위 ``today``, ``yesterday``, ``this_week``, ``last_week``(주는 월요일 시작), ``this_month``, ``last_month``,
    ``this_year``, ``last_year``: 그 단위 전체다.
  - 이어진 길이 ``last_N_days``, ``last_N_hours``, ``last_N_months``: [기준 시각 − N, 기준 시각).
    날짜만 담는 필드는 시각을 모르므로 오늘을 포함한 N일(또는 N개월)이다. 시간 단위는 거부한다.
  대시보드 카드는 상대 기간을 새로고침 시각으로 다시 계산한다: ``expand_periods_with_template``이 상대 기간 자리만
  남긴 템플릿을 만들고, ``resolve_relative_periods``가 그 자리를 채운다.
- 비교 ``<값``, ``<=값``, ``>값``, ``>=값``, ``=값``, ``<>값``(``!=`` 같음): 고정 값 하나와 비교한다(열린 범위, 특정 날짜·시점의 일치·제외).
  값이 단위(연·월·일·시)면 그 단위 전체로 읽는다: ``<2021-12-31``은 그날 0시 전, ``<=2021-12-31``은 다음 날 0시 전,
  ``>2021-12-31``은 다음 날 0시부터, ``>=2021-12-31``은 그날 0시부터, ``=2021-12-31``은 그날 하루(단위 기간과 같다),
  ``<>2021-12-31``은 그날 하루를 뺀 양쪽이다. 분까지 적은 값(``2021-12-31T15:00``)은 한 시점이라 그 시각과 그대로 비교한다
  ("15시 동안"은 ``2021-12-31T15``, "정확히 15시"는 ``=2021-12-31T15:00``). 열린 쪽에는 경계를 채우지 않는다.
  ``<>``는 SQL처럼 값이 없는(NULL) 행을 포함하지 않는다. 상대 기간·구간과는 비교하지 않는다.
경계는 필드가 값을 읽는 방식(``llm_planning._time_zone``)대로 옮긴다: 시간대가 있는 타입(DECLARED)과
현지 시각(LOCAL, 모름)은 현지 경계 그대로(데이터베이스 세션이 사용자 시간대로 돈다), UTC나 고정 offset으로
저장된 값은 경계를 그 시각으로 옮긴다. 필드 쪽은 손대지 않으므로 index를 그대로 쓸 수 있다.
날짜나 시간 타입이 아닌 필드, 날짜만 담는 필드에 시 단위 기간은 거부한다(이유를 밝힌 AnalysisError).
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from typing import Any, Callable

from analysis_models import AnalysisError
from user_time import user_zone

PERIOD = re.compile(r"\{\{\s*period\s*:\s*([^{}]+?)\s*\}\}")
_MARKER = re.compile(r"aida_period_(\d+)")
# 다른 참조(``{{metric:...}}``)는 이 단계에서 그대로 둔다: 해석하는 동안만 함수 표시로 바꾼다(결과 질의는 원문에서 만든다).
_OTHER = re.compile(r"\{\{[^{}]*\}\}")
_TOKEN = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2})(?:[T ](\d{2})(?::(\d{2})(?::(\d{2}))?)?)?)?)?$")
_RELATIVE = re.compile(r"^(?:today|yesterday|this_week|last_week|this_month|last_month|this_year|last_year|last_(\d{1,5})_(days|hours|months))$")
# 템플릿에서 상대 기간 조건 자리(``aida_relative_period_<번호>()``). 번호는 ``relativePeriods`` 목록의 순서다.
_PLACEHOLDER = re.compile(r"aida_relative_period_(\d+)", re.IGNORECASE)
# 템플릿 글자 안의 그 자리 전체(호출 괄호 포함). 새로고침은 이 글자만 바꾼다.
_PLACEHOLDER_CALL = re.compile(r"aida_relative_period_(\d+)\s*\(\s*\)", re.IGNORECASE)
# 이어진 길이의 상한: 기간 하나가 이보다 길면 질의의 실수로 본다.
_MAX_LENGTH = {"days": 36_600, "hours": 878_400, "months": 1_200}
_OFFSET = re.compile(r"^([+-])(\d{2}):(\d{2})$")
# 고정 값 하나와의 비교(``<=2021-12-31``). ``!=``는 ``<>``로 읽는다.
_COMPARISON = re.compile(r"^(<=|>=|<>|!=|<|>|=)\s*(.+)$")


@dataclass(frozen=True)
class Period:
    """사용자 현지 시각의 [start, end). 시간대 없는 값이다. 비교로 만든 열린 범위는 한쪽이 None이다.
    ``exclude``면 [start, end)를 뺀 양쪽(``<>`` 단위), ``moment``면 시점 ``start``와의 비교 연산자(=, <>, <=, >)다.
    ``timed``는 비교 값을 시각(시·분)까지 적었는지다: 경계가 0시여도 시각을 적은 비교는 날짜만 담는 필드에 쓸 수 없다."""

    start: datetime.datetime | None
    end: datetime.datetime | None
    exclude: bool = False
    moment: str | None = None
    timed: bool = False


@dataclass(frozen=True)
class PeriodField:
    """기간을 거는 필드: 보이는 이름(``table.field``), 타입, 값을 읽는 방식(DECLARED, LOCAL, UTC, offset, 또는 "")."""

    label: str
    data_type: str
    reading: str


# 질문이 상대 기간을 말하는 지원 표현(프롬프트가 약속한 상대 기간 토큰과 같은 목록, 한국어·영어). 계획이 그 기간을 고정 날짜로
# 바꿔 쓰지 않았는지 대조하는 데만 쓴다(sql_planning._check_relative_intent). 길이 없는 "최근"이나 "이번 달 말쯤"처럼 토큰으로
# 쓸 수 없는 표현은 여기 없다.
_STATED = [
    (re.compile(r"오늘|\btoday\b", re.IGNORECASE), "today"),
    (re.compile(r"어제|\byesterday\b", re.IGNORECASE), "yesterday"),
    (re.compile(r"이번\s?주(?!말)|금주|\bthis week\b", re.IGNORECASE), "this_week"),
    (re.compile(r"(?:지난|저번)\s?주(?!말)|\blast week\b", re.IGNORECASE), "last_week"),
    (re.compile(r"이번\s?달|이달|금월|\bthis month\b", re.IGNORECASE), "this_month"),
    (re.compile(r"(?:지난|저번)\s?달|전월|\blast month\b", re.IGNORECASE), "last_month"),
    (re.compile(r"올해|금년|\bthis year\b", re.IGNORECASE), "this_year"),
    (re.compile(r"작년|지난\s?해|전년|\blast year\b", re.IGNORECASE), "last_year"),
]
_STATED_LENGTH = re.compile(r"(?:최근|지난)\s?(\d{1,4})\s?(일|시간|개월|달)|\b(?:last|past) (\d{1,4}) (days|hours|months)\b", re.IGNORECASE)
_LENGTH_UNITS = {"일": "days", "시간": "hours", "개월": "months", "달": "months", "days": "days", "hours": "hours", "months": "months"}


def stated_relative_periods(text: str) -> list[tuple[str, str]]:
    """질문이 말하는 지원 상대 기간: ``[(질문의 표현, 토큰)]``(``("이번 달", "this_month")``, ``("최근 7일", "last_7_days")``)."""
    found: list[tuple[str, str]] = []
    for pattern, token in _STATED:
        match = pattern.search(text)
        if match:
            found.append((match.group(0), token))
    for match in _STATED_LENGTH.finditer(text):
        number, unit = (match.group(1), match.group(2)) if match.group(1) else (match.group(3), match.group(4))
        found.append((match.group(0), f"last_{int(number)}_{_LENGTH_UNITS[unit.lower()]}"))
    return found


def is_relative(span: str) -> bool:
    """기간 글이 상대 기간 토큰인지(``this_month``, ``last_7_days`` 등)."""
    return bool(_RELATIVE.match(span.strip()))


def relative_period(token: str, now: datetime.datetime, date_only: bool = False) -> Period:
    """상대 기간 토큰을 기준 시각 ``now``(사용자 현지 시각, 시간대 없음)의 [start, end)로 바꾼다."""
    text = token.strip()
    match = _RELATIVE.match(text)
    if not match:
        raise AnalysisError(f"'{text}' is not a relative period; use today, yesterday, this_week, last_week, this_month, last_month, "
                            "this_year, last_year, last_N_days, last_N_hours or last_N_months.")
    now = now.replace(tzinfo=None)
    today = datetime.datetime(now.year, now.month, now.day)
    day = datetime.timedelta(days=1)
    monday = today - datetime.timedelta(days=today.weekday())
    month = datetime.datetime(now.year, now.month, 1)
    calendar = {
        "today": (today, today + day),
        "yesterday": (today - day, today),
        "this_week": (monday, monday + 7 * day),
        "last_week": (monday - 7 * day, monday),
        "this_month": (month, _add_months(month, 1)),
        "last_month": (_add_months(month, -1), month),
        "this_year": (datetime.datetime(now.year, 1, 1), datetime.datetime(now.year + 1, 1, 1)),
        "last_year": (datetime.datetime(now.year - 1, 1, 1), datetime.datetime(now.year, 1, 1)),
    }
    if text in calendar:
        return Period(*calendar[text])
    length, unit = int(match.group(1)), match.group(2)
    if not 1 <= length <= _MAX_LENGTH[unit]:
        raise AnalysisError(f"'{text}' is not a usable length; give 1 to {_MAX_LENGTH[unit]} {unit}.")
    if unit == "hours":
        if date_only:
            raise AnalysisError(f"'{text}' is a period in hours, and the field holds dates only.")
        return Period(now - datetime.timedelta(hours=length), now)
    if date_only:
        # 날짜 필드는 시각을 모른다: 오늘을 포함한 N일(N개월)이다.
        end = today + day
        start = end - datetime.timedelta(days=length) if unit == "days" else _add_months(today, -length) + day
        return Period(start, end)
    return Period(now - datetime.timedelta(days=length) if unit == "days" else _add_months(now, -length), now)


def _add_months(moment: datetime.datetime, months: int) -> datetime.datetime:
    """``moment``에서 달을 더하거나 뺀다. 그 달에 없는 날(3월 31일 − 1개월)은 그 달의 마지막 날이다."""
    index = moment.year * 12 + moment.month - 1 + months
    year, month = divmod(index, 12)
    month += 1
    last = (datetime.datetime(year + (month == 12), month % 12 + 1, 1) - datetime.timedelta(days=1)).day
    return moment.replace(year=year, month=month, day=min(moment.day, last))


def period_of(span: str) -> Period:
    """``2026-10``이나 ``2026-08..2026-10`` 같은 기간 글을 현지 시각 [start, end)로 바꾼다."""
    text = span.strip()
    first, separator, last = text.partition("..")
    start, start_end, _ = _token(first)
    if separator:
        last_start, last_end, instant = _token(last)
        end = last_start if instant else last_end
    else:
        _, end, instant = _token(first)
        if instant:
            raise AnalysisError(f"Period '{text}' is a single moment; give a unit (2026-10, 2026-10-05) or a range A..B.")
        end = start_end
    if end <= start:
        raise AnalysisError(f"Period '{text}' ends before it starts.")
    return Period(start, end)


def comparison_of(span: str) -> tuple[Period, str, str] | None:
    """비교 기간 글(``<=2021-12-31``)이면 (기간, 연산자, 값), 아니면 None. 값은 고정 단위나 시점 하나여야 한다."""
    match = _COMPARISON.match(span.strip())
    if not match:
        return None
    operator = "<>" if match.group(1) == "!=" else match.group(1)
    value = match.group(2).strip()
    if ".." in value or is_relative(value):
        raise AnalysisError(f"Period '{span.strip()}' compares with '{value}'; compare with one fixed date or time (YYYY, YYYY-MM, YYYY-MM-DD, "
                            "YYYY-MM-DDTHH or YYYY-MM-DDTHH:MM).")
    start, end, instant = _token(value)
    # 입력의 정밀도: 시(T09)나 분(T09:30)을 적었는가. 계산한 경계가 0시인지로 판단하지 않는다.
    timed = period_is_timed(value)
    if instant:
        # 시점: 반열린 범위로 쓸 수 있는 것(<, >=)은 범위로, 나머지는 그 시각과의 비교로.
        if operator == "<":
            return Period(None, start, timed=timed), operator, value
        if operator == ">=":
            return Period(start, None, timed=timed), operator, value
        return Period(start, start, moment=operator, timed=timed), operator, value
    by_operator = {"<": Period(None, start, timed=timed), "<=": Period(None, end, timed=timed), ">": Period(end, None, timed=timed),
                   ">=": Period(start, None, timed=timed), "=": Period(start, end, timed=timed), "<>": Period(start, end, exclude=True, timed=timed)}
    return by_operator[operator], operator, value


def previous_period(span: str) -> str | None:
    """고정 기간 글의 바로 앞, 같은 길이의 기간(지표 카드의 이전 기간 비교). 연·월·일 하나와 그 범위(``2026-07..2026-09``,
    ``2026-10-01..2026-10-07``)만이다: 2026 -> 2025, 2026-10 -> 2026-09, 2026-07..2026-09 -> 2026-04..2026-06(앞 분기),
    2026-10-05 -> 2026-10-04. 상대 기간, 비교, 시각이 있는 기간, 단위가 다른 범위는 None이다(앞 기간을 정할 수 없다)."""
    text = span.strip()
    if _COMPARISON.match(text) or _RELATIVE.match(text):
        return None
    first, separator, last = text.partition("..")
    parts = [first.strip(), last.strip()] if separator else [first.strip()]
    matches = [_TOKEN.match(part) for part in parts]
    if not all(matches) or any(match.group(4) is not None for match in matches):
        return None
    depth = {(match.group(2) is None, match.group(3) is None) for match in matches}
    if len(depth) != 1:
        return None
    no_month, no_day = depth.pop()
    if no_month:
        years = [int(match.group(1)) for match in matches]
        length = years[-1] - years[0] + 1
        if length < 1:
            return None
        return "..".join(str(year - length) for year in years)
    if no_day:
        if any(not 1 <= int(match.group(2)) <= 12 for match in matches):
            return None
        months = [int(match.group(1)) * 12 + int(match.group(2)) - 1 for match in matches]
        length = months[-1] - months[0] + 1
        if length < 1:
            return None
        return "..".join(f"{(index - length) // 12:04d}-{(index - length) % 12 + 1:02d}" for index in months)
    try:
        days = [datetime.date(int(match.group(1)), int(match.group(2)), int(match.group(3))) for match in matches]
    except ValueError:
        return None
    length = (days[-1] - days[0]).days + 1
    if length < 1:
        return None
    return "..".join((day - datetime.timedelta(days=length)).isoformat() for day in days)


def period_is_timed(span: str) -> bool:
    """기간 글이 시각 단위인지(범위 검사의 앞부분 판정, sql_planning). 시각(``T09``, ``T09:30``)을 적은 고정 기간과, 지금에서 잰
    상대 기간(``last_N_days``, ``last_N_hours``, ``last_N_months``)은 시각 단위다. 날짜·달·해와 달력 상대 기간(오늘, 이번 달 등)은
    날짜 단위다. 시작이 자정인지로 추정하지 않는다: 00시부터의 시각 범위도 시각 단위다. 읽을 수 없는 글은 날짜 단위로 본다."""
    text = span.strip()
    compared = _COMPARISON.match(text)
    if compared:
        text = compared.group(2).strip()
    relative = _RELATIVE.match(text)
    if relative:
        return relative.group(1) is not None
    matches = [_TOKEN.match(part.strip()) for part in text.split("..")]
    return any(match is not None and match.group(4) is not None for match in matches)


def _token(text: str) -> tuple[datetime.datetime, datetime.datetime, bool]:
    """기간 글 하나의 (시작, 다음 단위의 시작, 분까지 적은 시각인지)."""
    match = _TOKEN.match(text.strip())
    if not match:
        raise AnalysisError(f"'{text.strip()}' is not a period; write YYYY, YYYY-MM, YYYY-MM-DD, YYYY-MM-DDTHH or YYYY-MM-DDTHH:MM.")
    year, month, day, hour, minute, second = (int(part) if part else None for part in match.groups())
    try:
        start = datetime.datetime(year, month or 1, day or 1, hour or 0, minute or 0, second or 0)
    except ValueError as error:
        raise AnalysisError(f"'{text.strip()}' is not a calendar date.") from error
    if minute is not None:
        return start, start, True
    if hour is not None:
        return start, start + datetime.timedelta(hours=1), False
    if day is not None:
        return start, start + datetime.timedelta(days=1), False
    if month is not None:
        return start, (datetime.datetime(year + 1, 1, 1) if month == 12 else datetime.datetime(year, month + 1, 1)), False
    return start, datetime.datetime(year + 1, 1, 1), False


def expand_periods(statement: str, dialect: str, user_offset: datetime.timedelta,
                   field_of: Callable[[Any, Any], PeriodField], now: datetime.datetime | None = None) -> tuple[str, list[dict[str, str]]]:
    """질의의 각 ``{{period:<field>:<기간>}}``을 경계 조건으로 바꾼다. ``field_of(표시 노드, 컬럼)``은
    그 질의 수준에서 컬럼이 가리키는 필드를 찾는다(못 찾으면 AnalysisError). 상대 기간은 기준 시각 ``now``(사용자
    현지 시각)에서 계산한다. 적용한 기간 기록 ``[{field, start, end, relative?}]``(현지 시각, 끝 제외)도 돌려준다."""
    expanded, applied, _ = _expand(statement, dialect, user_offset, field_of, now, placeholders=False)
    return expanded, applied


def expand_periods_with_template(statement: str, dialect: str, user_offset: datetime.timedelta,
                                 field_of: Callable[[Any, Any], PeriodField], now: datetime.datetime | None = None,
                                 fragments: list[str] | None = None,
                                 ) -> tuple[str, list[dict[str, str]], str | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """``expand_periods``와 같고, 상대 기간이 있으면 그 조건 자리만 ``aida_relative_period_<번호>()``로 남긴 템플릿,
    그 자리의 기록 ``[{column, field, dataType, reading, relative, position}]``, 그리고 고정된 절대 기간의 기록
    ``[{field, start, end, position}]``도 돌려준다(상대 기간이 없으면 None과 빈 목록 둘). ``position``은 질의 안의 기간 순서다:
    새로고침은 상대 기간만 다시 계산하고 절대 기간 기록은 그대로 둔 채 이 순서로 합친다.
    템플릿의 다른 부분(절대 기간, 이후 단계가 넣는 지표·조건)은 실행한 질의와 같다.
    ``fragments``를 주면 기간 자리마다 넣은 조건 글자를 적용 기록과 같은 순서로 담는다(결과 검사가 그 조건을 알아보는 데 쓴다)."""
    expanded, applied, _ = _expand(statement, dialect, user_offset, field_of, now, placeholders=False, fragments=fragments)
    if not any("relative" in item for item in applied):
        return expanded, applied, None, [], []
    template, _, relative = _expand(statement, dialect, user_offset, field_of, now, placeholders=True)
    # 두 번의 치환은 같은 질의를 같은 순서로 읽는다: k번째 상대 기간 자리가 기록의 k번째 상대 기간이다.
    relative_positions = [index for index, item in enumerate(applied) if "relative" in item]
    relative = [{**spec, "position": position} for spec, position in zip(relative, relative_positions)]
    fixed = [{**item, "position": index} for index, item in enumerate(applied) if "relative" not in item]
    return expanded, applied, template, relative, fixed


def resolve_relative_periods(template: str, relative: Any, dialect: str, now: datetime.datetime,
                             fixed: Any = None) -> tuple[str, list[dict[str, str]]]:
    """템플릿의 상대 기간 자리를 기준 시각 ``now``(시간대가 있는 시각)로 다시 계산한 조건으로 채운다. 저장된 계획에서
    오는 값이므로 형태를 검사한다. 적용한 기간 기록도 돌려준다."""
    import sqlglot
    from sqlglot import exp

    if not isinstance(template, str) or not isinstance(relative, list) or not relative:
        raise AnalysisError("A saved query template needs its relative periods.")
    specs = []
    for item in relative:
        if not isinstance(item, dict) or not all(isinstance(item.get(key), str) for key in ("column", "field", "dataType", "reading", "relative")):
            raise AnalysisError("A saved relative period is malformed.")
        specs.append(item)
    aware = now if now.tzinfo is not None else now.astimezone(user_zone())
    user_offset = aware.utcoffset() or datetime.timedelta(0)
    local = aware.replace(tzinfo=None)
    try:
        sqlglot.parse_one(template, read=dialect)
    except Exception as error:  # noqa: BLE001 - 저장된 템플릿이 깨졌으면 새로고침을 실패로 알린다
        raise AnalysisError("The saved query template is not valid SQL.") from error
    applied: list[tuple[int, dict[str, str]]] = []
    used: list[int] = []

    def fill(found: re.Match) -> str:
        # 템플릿은 다시 쓰지 않고 상대 기간 자리 글자만 다시 계산한 조건으로 바꾼다.
        index = int(found.group(1))
        if index >= len(specs):
            raise AnalysisError("The saved query template names a relative period it does not record.")
        spec = specs[index]
        column = sqlglot.parse_one(spec["column"], read=dialect)
        # 저장할 때 판정한 필드: 컬럼이거나, 그 컬럼을 현지 시각으로 옮긴 식(``field_of``가 받아들인 것).
        if not _field_node(column):
            raise AnalysisError("A saved relative period does not name a field.")
        field = PeriodField(spec["field"], spec["dataType"], spec["reading"])
        period = relative_period(spec["relative"], local, _date_only(field.data_type))
        applied.append((_position(spec.get("position"), len(specs) + index), _applied(field, period, spec["relative"])))
        used.append(index)
        return _condition(column, field, period, user_offset, dialect).sql(dialect=dialect)

    statement = _PLACEHOLDER_CALL.sub(fill, template)
    if sorted(used) != list(range(len(specs))):
        raise AnalysisError("The saved query template lost a relative period.")
    # 고정된 절대 기간은 질의 안에 그대로 있으므로 기록도 그대로다. 질의 안의 순서로 합친다.
    for item in fixed or []:
        # 비교로 만든 기간은 열린 쪽(start나 end)이 없고 ``comparison``을 가진다.
        if not _fixed_record(item):
            raise AnalysisError("A saved fixed period is malformed.")
        kept = {key: item[key] for key in ("field", "start", "end", "comparison") if key in item}
        applied.append((_position(item.get("position"), len(applied)), kept))
    return statement, [record for _, record in sorted(applied, key=lambda pair: pair[0])]


def _fixed_record(item: Any) -> bool:
    """저장된 고정 기간 기록의 모양: 필드와, 시작이나 끝 중 하나 이상(있으면 글자). 비교로 쓴 기간은 ``comparison``({operator, value})이
    있으면 경계가 없어도 된다(<>, 시점 비교)."""
    if not isinstance(item, dict) or not isinstance(item.get("field"), str):
        return False
    if not all(isinstance(item[key], str) for key in ("start", "end") if key in item):
        return False
    comparison = item.get("comparison")
    if comparison is not None:
        return isinstance(comparison, dict) and all(isinstance(comparison.get(key), str) for key in ("operator", "value"))
    return isinstance(item.get("start"), str) and isinstance(item.get("end"), str)


def _field_node(node: Any) -> bool:
    """기간 자리에 올 수 있는 식의 모양: 컬럼, 괄호, 날짜·시각 CAST, COALESCE, 시각 이동(``+ INTERVAL``, ``DATE_ADD``).
    모양만 본다. 무슨 시각인지와 이동량이 맞는지는 ``field_of``가 판정한다."""
    from sqlglot import exp

    return isinstance(node, (exp.Column, exp.Paren, exp.Cast, exp.TryCast, exp.Coalesce, exp.Add, exp.Sub, exp.DateAdd, exp.DateSub))


def _position(value: Any, default: int) -> int:
    """저장된 기간 순서. 없거나 정수가 아니면 ``default``다."""
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _expand(statement: str, dialect: str, user_offset: datetime.timedelta, field_of: Callable[[Any, Any], PeriodField],
            now: datetime.datetime | None, placeholders: bool, fragments: list[str] | None = None,
            ) -> tuple[str, list[dict[str, str]], list[dict[str, str]]]:
    """기간 참조를 조건으로 바꾼다. ``placeholders``면 상대 기간은 조건 대신 자리 표시로 남기고 그 기록을 모은다."""
    import sqlglot
    from sqlglot import exp

    if not PERIOD.search(statement):
        return statement, [], []
    references: list[str] = []

    def mark(match: re.Match) -> str:
        references.append(match.group(1).strip())
        return f"aida_period_{len(references) - 1}()"

    try:
        tree = sqlglot.parse_one(_OTHER.sub("aida_kept()", PERIOD.sub(mark, statement)), read=dialect)
    except Exception as error:  # noqa: BLE001 - 해석되지 않는 질의는 이유와 함께 모델에 돌아간다
        raise AnalysisError("The query with its period references is not valid SQL.") from error
    local_now = now.astimezone(user_zone()).replace(tzinfo=None) if now is not None and now.tzinfo is not None else now
    applied: list[dict[str, str]] = []
    relative: list[dict[str, str]] = []
    # 기간 자리마다 넣을 글자. 트리는 컬럼이 가리키는 필드를 찾는 데만 쓰고, 결과 질의는 원문의 그 자리만 바꿔 만든다.
    texts: dict[int, str] = {}
    markers = sorted(((int(found.group(1)), marker) for marker in tree.find_all(exp.Anonymous)
                      if (found := _MARKER.fullmatch(str(marker.name)))), key=lambda pair: pair[0])
    if [index for index, _ in markers] != list(range(len(references))):
        raise AnalysisError("Write each {{period:...}} as a condition of the query, not inside a string or comment.")
    for number, marker in markers:
        reference = references[number]
        name, separator, span = reference.partition(":")
        if not separator or not name.strip():
            raise AnalysisError(f"'{{{{period:{reference}}}}}' needs a field and a period: {{{{period:<field>:<period>}}}}.")
        try:
            column = sqlglot.parse_one(name.strip(), read=dialect)
        except Exception as error:  # noqa: BLE001 - 어떤 parse 실패든 필드가 아니다
            raise AnalysisError(f"'{name.strip()}' in a period is not a field.") from error
        # 컬럼, 또는 시각 의미를 바꾸지 않거나 현지 시각으로 옮기는 식(괄호, CAST, COALESCE, + INTERVAL 등). 어떤 시각을
        # 담는지는 ``field_of``가 판정하고, 판정할 수 없으면 이유와 함께 거부한다(CTE 안에서 쓴 같은 식과 같은 검사).
        if not _field_node(column):
            raise AnalysisError(f"'{name.strip()}' in a period is not a field.")
        field = field_of(marker, column)
        token = span.strip()
        if is_relative(token):
            if local_now is None:
                raise AnalysisError(f"'{token}' is a relative period, and this request has no reference time.")
            period = relative_period(token, local_now, _date_only(field.data_type))
            if placeholders:
                texts[number] = f"aida_relative_period_{len(relative)}()"
                relative.append({"column": column.sql(dialect=dialect), "field": field.label, "dataType": field.data_type,
                                 "reading": field.reading, "relative": token})
                continue
            texts[number] = _condition(column, field, period, user_offset, dialect).sql(dialect=dialect)
            applied.append(_applied(field, period, token))
            continue
        compared = comparison_of(token)
        if compared is not None:
            period, operator, value = compared
            texts[number] = _condition(column, field, period, user_offset, dialect).sql(dialect=dialect)
            # 단위와의 같음(=2021-12-31)은 그 단위 기간과 같다: 보통 기간으로 기록한다.
            plain = operator == "=" and period.moment is None
            applied.append(_applied(field, period) if plain else _applied(field, period, comparison=(operator, value)))
            continue
        period = period_of(token)
        texts[number] = _condition(column, field, period, user_offset, dialect).sql(dialect=dialect)
        applied.append(_applied(field, period))
    if fragments is not None and not placeholders:
        # 적용 기록마다 그 자리에 넣은 조건 글자(기록과 같은 순서).
        fragments[:] = [texts[number] for number, _ in markers]
    counter = iter(range(len(references)))
    return PERIOD.sub(lambda _: texts[next(counter)], statement), applied, relative


def _applied(field: PeriodField, period: Period, relative: str | None = None, comparison: tuple[str, str] | None = None) -> dict[str, Any]:
    """적용한 기간 기록 하나: 기준 필드, 현지 시각 [start, end), 상대 기간이면 그 토큰. 비교로 만든 기간이면 ``comparison``
    ({operator, value})이 있다. 열린 범위는 있는 쪽 경계만(start나 end) 남기고, ``<>``와 시점 비교(=, <>, <=, >)는 경계를 남기지 않는다:
    start와 end가 둘 다 있는 기록은 그 구간이 적용 기간이라는 뜻이라(화면·범위 검사), 뺀 구간이나 시점을 그렇게 적으면 뜻이 뒤집힌다."""
    record: dict[str, Any] = {"field": field.label}
    interval = not period.exclude and period.moment is None
    if period.start is not None and interval:
        record["start"] = period.start.isoformat(timespec="minutes")
    if period.end is not None and interval:
        record["end"] = period.end.isoformat(timespec="minutes")
    if relative is not None:
        record["relative"] = relative
    if comparison is not None:
        record["comparison"] = {"operator": comparison[0], "value": comparison[1]}
    return record


def _date_only(data_type: str) -> bool:
    """날짜만 담는 타입(``date``)인지."""
    return data_type.lower().split("(")[0].strip() == "date"


def _condition(column: Any, field: PeriodField, period: Period, user_offset: datetime.timedelta, dialect: str) -> Any:
    """``(column >= 시작 AND column < 끝)``: 필드가 값을 읽는 방식으로 옮긴 경계 literal."""
    from sqlglot import exp

    kind = field.data_type.lower()
    base = kind.split("(")[0].strip()
    if not any(word in kind for word in ("date", "time")) or base in {"time", "time without time zone", "time with time zone"}:
        raise AnalysisError(f"{field.label} is {field.data_type or 'of unknown type'}, not a date or time; compare it in the query yourself.")
    date_only = base == "date"
    moments = [moment for moment in (period.start, period.end) if moment is not None]
    if date_only and (period.timed or any(moment.time() != datetime.time(0) for moment in moments)):
        raise AnalysisError(f"{field.label} holds dates only, so it cannot tell a period in hours or minutes.")
    offset_type = dialect == "tsql" and "datetimeoffset" in kind
    if dialect == "sqlite" and not date_only and period.moment is not None:
        # SQLite의 시각은 글자라 datetime()으로 맞추면 소수 초가 잘린다(15:00:00.5 → 15:00:00). 정수 초 경계와의 반열린 비교(>=, <)와
        # 단위 기간은 잘라도 결과가 같지만, 한 시점과의 =, <>, <=, >는 달라진다. 잘라서 조용히 비교하지 않고 거부한다.
        raise AnalysisError(f"{field.label} is stored as text in SQLite, so AIDA cannot compare it exactly with one moment ({period.moment}); "
                            "use a range instead (<, >= or a period such as 2026-10-05T15).")
    if dialect == "sqlite":
        # SQLite에는 시각 타입이 없다: CAST(... AS TIMESTAMP)는 정수(연도)가 되어 모든 비교가 어긋난다. 저장된 텍스트를
        # datetime()/date()로 같은 형식('YYYY-MM-DD HH:MM:SS', 'T' 구분자도 읽음)으로 맞추고 같은 형식의 문자열과 비교한다.
        target = exp.Anonymous(this="date" if date_only else "datetime", expressions=[column.copy()])

        def bound(moment: datetime.datetime) -> Any:
            return exp.Literal.string(moment.date().isoformat() if date_only else
                                      (moment - user_offset + stored_offset(field.reading, user_offset)).isoformat(sep=" ", timespec="seconds"))
    else:
        # 식(현지로 옮긴 시각 등)은 괄호로 묶어 비교한다.
        target = column if isinstance(column, (exp.Column, exp.Paren)) else exp.Paren(this=column)

        def bound(moment: datetime.datetime) -> Any:
            if date_only:
                return exp.Cast(this=exp.Literal.string(moment.date().isoformat()), to=exp.DataType.build("DATE"))
            if offset_type:
                # SQL Server datetimeoffset은 세션 시간대가 없어 자기 offset을 유지한다: 경계에 사용자 offset을 붙인다.
                text = moment.isoformat(sep=" ", timespec="seconds") + _offset_text(user_offset)
                return exp.Cast(this=exp.Literal.string(text), to=exp.DataType.build("DATETIMEOFFSET", dialect="tsql"))
            stored = moment - user_offset + stored_offset(field.reading, user_offset)
            literal = exp.Literal.string(stored.isoformat(sep=" ", timespec="seconds"))
            if dialect == "bigquery":
                # BigQuery는 DATETIME(벽시계)과 TIMESTAMP(절대 시각)를 서로 비교하지 않는다: 경계를 컬럼과 같은 타입으로 쓴다.
                # TIMESTAMP 경계 글자는 질의의 기본 시간대(사용자 시간대, bigquery_source)로 읽힌다.
                return exp.Cast(this=literal, to=exp.DataType.build("TIMESTAMP" if base == "timestamp" else "DATETIME", dialect="bigquery"))
            return exp.Cast(this=literal, to=exp.DataType.build("TIMESTAMP"))
    if period.moment is not None and period.start is not None:
        # 시점과의 비교: 그 시각과 그대로(=, <>, <=, >).
        compare = {"=": exp.EQ, "<>": exp.NEQ, "<=": exp.LTE, ">": exp.GT}[period.moment]
        return exp.Paren(this=compare(this=target.copy(), expression=bound(period.start)))
    if period.exclude and period.start is not None and period.end is not None:
        # 그 단위를 뺀 양쪽. 값이 없는(NULL) 행은 어느 쪽에도 들지 않는다(SQL의 <>와 같다).
        return exp.Paren(this=exp.or_(exp.LT(this=target.copy(), expression=bound(period.start)),
                                      exp.GTE(this=target.copy(), expression=bound(period.end))))
    parts = []
    if period.start is not None:
        parts.append(exp.GTE(this=target.copy(), expression=bound(period.start)))
    if period.end is not None:
        parts.append(exp.LT(this=target.copy(), expression=bound(period.end)))
    if not parts:
        raise AnalysisError("A period needs at least one boundary.")
    return exp.Paren(this=exp.and_(*parts))


def stored_offset(reading: str, user_offset: datetime.timedelta) -> datetime.timedelta:
    """값이 저장된 시각의 UTC offset. 시간대가 있는 타입·현지·모름은 세션이 현지로 읽으므로 사용자 offset이다."""
    if reading == "UTC":
        return datetime.timedelta(0)
    match = _OFFSET.match(reading or "")
    if match:
        sign = -1 if match.group(1) == "-" else 1
        return sign * datetime.timedelta(hours=int(match.group(2)), minutes=int(match.group(3)))
    return user_offset


def _offset_text(offset: datetime.timedelta) -> str:
    minutes = int(offset.total_seconds() // 60)
    return f"{'-' if minutes < 0 else '+'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"
