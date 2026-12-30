"""적용 기간과 데이터 범위의 대조. SQL과 MongoDB의 결과 검사와 이전 기간 비교가 같은 규칙을 쓴다.

데이터 범위는 필드의 가장 이른 값과 가장 늦은 값(현지 시각)이다. 필터 뒤의 범위나 범위 안의 빈 날은 알 수 없다."""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import result_checks

# 적용 기간 끝이 데이터 범위를 이만큼 넘어야 지적한다: 하루와 기간 길이의 이 비율 중 큰 쪽(실시간 데이터의 마지막 기록이
# 지금보다 조금 앞인 것은 정상이다).
COVERAGE_MIN_GAP = datetime.timedelta(days=1)
COVERAGE_GAP_SHARE = 0.1
# 적용 기간 앞에서 기록 없는 날을 받는 폭: 이것과 기간 길이의 COVERAGE_GAP_SHARE 중 작은 쪽. 기간 첫날이 휴일·주말이라
# 기록이 없는 것은 데이터가 빠진 것이 아니다. 기간 길이에 비례해 늘리지 않는다(1년 중 앞 한 달 누락은 알린다).
COVERAGE_FRONT_GAP = datetime.timedelta(days=3)


@dataclass(frozen=True)
class DataRange:
    """필드의 가장 이른 값과 늦은 값(현지, 날짜만 담는 필드면 date)과 그것이 덮는 구간의 시작·끝."""

    first: datetime.date
    last: datetime.date
    starts_at: datetime.datetime
    ends_at: datetime.datetime

    @classmethod
    def of(cls, first: datetime.date, last: datetime.date) -> "DataRange":
        # 날짜만 담는 필드의 마지막 날은 그날 끝까지 덮는다.
        midnight = datetime.time(0)
        return cls(first, last, first if isinstance(first, datetime.datetime) else datetime.datetime.combine(first, midnight),
                   last if isinstance(last, datetime.datetime) else datetime.datetime.combine(last, midnight) + datetime.timedelta(days=1))


def period_base(label: str) -> str:
    """적용 기간 기록의 필드가 가리키는 저장 필드(현지 시각으로 옮긴 값이면 그 원본)."""
    match = re.search(r"\(shifted to local time from (.+)\)$", label)
    return match.group(1) if match else label


def front_missing(start: datetime.datetime, end: datetime.datetime, first_at: datetime.datetime, timed: bool) -> bool:
    """적용 기간의 앞부분이 데이터에 없는지, 요청의 시간 단위로 본다. 단위는 기간을 해석할 때 정한다(``period_is_timed``).
    앞의 빈 구간이 받는 폭(``COVERAGE_FRONT_GAP``와 기간 길이의 ``COVERAGE_GAP_SHARE`` 중 작은 쪽)보다 길어야 빠졌다:
    기간 첫날이 휴일이라 기록이 없는 것과 데이터가 없는 것은 MIN만으로 구분할 수 없으므로 며칠은 받는다. 짧은 기간(하루·일주일)은
    폭이 하루보다 작아 그대로 엄격하다.
    - 날짜 단위(일·월·연과 그 범위, 달력 상대 기간): 첫 데이터의 현지 날짜와 시작 날짜의 차이(같은 날 오전의 첫 거래는 빠진 것이 아니다).
    - 시각 단위(시각까지 정한 범위(00시부터도), 지금에서 잰 "최근 N일·N시간·N개월"): 첫 데이터가 시작보다 한 시간 이상, 그리고
      받는 폭보다 뒤면 빠졌다.
    한계: 받는 폭보다 긴 휴무(긴 연휴)로 시작하는 기간은 알린다. 기간 기록은 분 단위라 한 시간 안의 누락과 그 시간에 기록이 없던 것을
    구분하지 못한다."""
    allowed = min(COVERAGE_FRONT_GAP, max(end - start, datetime.timedelta(0)) * COVERAGE_GAP_SHARE)
    if timed:
        gap = first_at - start
        return gap >= datetime.timedelta(hours=1) and gap > allowed
    return datetime.timedelta(days=(first_at.date() - start.date()).days) > allowed

def requested(periods: Sequence[Mapping[str, Any]], timed: Sequence[bool]) -> list[dict[str, Any]]:
    """범위를 볼 기간(``timed``: 시각 단위인지)을 붙인 것. 비교로 쓴 기간은 보지 않는다: 열린 쪽은 누락이 아니고, <>·시점 비교의 기록 구간은
    요청 범위가 아니다. 기록과 수가 다르면(일어나지 않아야 한다) 앞부분 누락을 더 잡는 시각 단위로 본다."""
    units = timed if len(timed) == len(periods) else [True] * len(periods)
    return [{**period, "timed": unit} for period, unit in zip(periods, units)
            if period.get("start") and period.get("end") and not period.get("comparison")]


def coverage_item(field: str, periods: Sequence[Mapping[str, Any]], data: DataRange, now: datetime.datetime, record: str) -> dict[str, Any] | None:
    """적용 기간이 그 필드의 데이터 범위 밖으로 나가는지. 기간 밖의 기록은 0건이 아니라 없는 것이다: 답 뒤에 알린다(경고, 다시 쓰지 않는다).
    끝의 작은 차이(``COVERAGE_MIN_GAP``, 기간 길이의 ``COVERAGE_GAP_SHARE``)는 지적하지 않는다.
    앞은 기간 길이에 비례해 늘리지 않는다: 요청 단위에서 빠진 구간이 있는지 보되 기록 없는 며칠은 받는다(``front_missing``).
    ``periods``는 이 필드에 적용한 기간(``timed``: 시각 단위인지), ``now``는 요청 기준 현지 시각, ``record``는 기록 하나의 이름(row, document)이다."""
    spans = []
    for period in periods:
        try:
            start = datetime.datetime.fromisoformat(str(period["start"]))
            # 아직 오지 않은 시각에는 데이터가 있을 수 없다: 기간 끝은 요청 기준 시각에서 자른다("이번 달"의 남은 날).
            end = min(datetime.datetime.fromisoformat(str(period["end"])), now)
        except ValueError:
            continue
        if end > start:
            spans.append((period, start, end))
    # 이 필드에 적용한 기간 중 하나라도 데이터 범위와 겹치면 이 필드로 확인한 값이 있다(비교 질문의 다른 기간).
    # 기간 끝은 제외 경계다. 데이터 끝은 timestamp면 실제로 있는 마지막 값(포함: 그 시각에 시작하는 기간은 그 행을
    # 포함한다), DATE면 마지막 날의 다음 날 0시(제외)다.
    last_included = isinstance(data.last, datetime.datetime)
    overlaps = any(end > data.starts_at and (start <= data.ends_at if last_included else start < data.ends_at) for _, start, end in spans)
    for period, start, end in spans:
        # 끝: 하루와 기간 길이의 비율 중 큰 쪽까지 받는다(데이터가 늦게 따라오는 것).
        allowed = max(COVERAGE_MIN_GAP, (end - start) * COVERAGE_GAP_SHARE)
        timed = bool(period.get("timed"))
        if end - data.ends_at <= allowed and not front_missing(start, end, data.starts_at, timed):
            continue
        shown_first, shown_last = (_shown(moment) for moment in (data.first, data.last))
        # 화면 값은 요청 단위로 보인다: 시각 단위 기간은 분까지, 날짜 단위 기간은 날짜만("2026-10-05부터 2026-10-05까지"가 되지 않게).
        cut = 16 if timed else 10
        # 기간 끝은 다음 단위의 시작(포함하지 않음)이다: 날짜 단위는 마지막 날로, 시각 단위는 끝 시각으로 보인다.
        period_end = datetime.datetime.fromisoformat(str(period["end"]))
        return result_checks.item(
            "PERIOD_COVERAGE",
            f"The period on {field} runs from {period['start']} to {period['end']} (local time), but {field} holds data only from "
            f"{shown_first} to {shown_last}: {record}s outside that range are missing, not zero.",
            field=field, first=shown_first[:cut], last=shown_last[:cut], start=_shown(datetime.datetime.fromisoformat(str(period["start"])))[:cut],
            end=_shown(period_end) if timed else (period_end - datetime.timedelta(minutes=1)).date().isoformat(),
            # 이 필드의 요청 기간(지금 이후는 뺌)이 모두 데이터 범위와 전혀 겹치지 않으면 이 데이터로는 확인할 수 없다(NONE).
            # 하나라도 겹치면 PARTIAL. 범위는 MIN/MAX라 범위 안의 빠진 날이나 수집의 완전성은 알 수 없다.
            coverage="PARTIAL" if overlaps else "NONE")
    return None


def comparable(current: Mapping[str, Any], previous: Mapping[str, Any], data: DataRange | None, now: datetime.datetime) -> bool:
    """현재 기간과 이전 기간의 값을 견줄 수 있는지: 현재 기간이 끝났고, 데이터가 이전 기간의 시작부터 현재 기간의 끝까지
    있다(끝은 ``COVERAGE_MIN_GAP``까지 늦어도 되지만 기간 길이의 ``COVERAGE_GAP_SHARE``를 넘지 않는다: 하루짜리 기간은 그날
    데이터가 있어야 한다). 한쪽이 덜 찬 기간의 증감률은 변화가 아니라 빠진 데이터다. 범위를
    읽을 수 없거나 기간의 한쪽이 열려 있으면 견주지 않는다."""
    if data is None or not all(period.get(bound) for period in (current, previous) for bound in ("start", "end")):
        return False
    start, end = (datetime.datetime.fromisoformat(str(current[bound])) for bound in ("start", "end"))
    allowed = min(COVERAGE_MIN_GAP, (end - start) * COVERAGE_GAP_SHARE)
    if end > now or end - data.ends_at > allowed:
        return False
    previous_start, previous_end = (datetime.datetime.fromisoformat(str(previous[bound])) for bound in ("start", "end"))
    return not front_missing(previous_start, previous_end, data.starts_at, False)


def _shown(moment: datetime.date) -> str:
    return moment.isoformat(sep=" ", timespec="minutes") if isinstance(moment, datetime.datetime) else moment.isoformat()


def period_column_items(definitions: Mapping[str, Any]) -> list[dict[str, Any]]:
    """지표를 쓰는 질의가 그 지표의 테이블에 기간을 걸었는데 지표의 기간 기준 컬럼이 아닌 컬럼에 걸었다(다시 쓰기).
    이번 계산 변경이 기간 기준 컬럼을 바꿨으면 바뀐 컬럼과 대조한다(정의 기록의 timeColumn이 이미 바뀐 것)."""
    periods = [period_base(str(period.get("field", ""))) for period in definitions.get("periods") or []]
    found: list[dict[str, Any]] = []
    for record in definitions.get("used") or []:
        if record.get("kind") != "METRIC" or not record.get("timeColumn"):
            continue
        prefix = f"{record['table']}.".lower()
        on_table = list(dict.fromkeys(field for field in periods if field.lower().startswith(prefix)))
        expected = f"{record['table']}.{record['timeColumn']}"
        if on_table and expected.lower() not in {field.lower() for field in on_table}:
            found.append(result_checks.item(
                "PERIOD_COLUMN", f"Metric '{record['name']}' counts its period by {expected}, but the query cuts the period on "
                                 f"{', '.join(on_table)}: write the period on {record['timeColumn']}.",
                metric=record["name"], table=record["table"], expected=record["timeColumn"], used=on_table))
    return found
