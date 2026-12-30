"""집계 문법 안의 기간 참조: 모델은 기간과 기준 필드를 고르고, 경계는 AIDA가 달력과 시간대로 계산한다(``sql_periods``와 같은 약속).

모델은 ``$match`` 안에서 필드의 값 자리에 ``{"$aidaPeriod": "<기간>"}``을 쓴다(``{"$match": {"orderedAt": {"$aidaPeriod": "2026-11"}}}``).
AIDA는 그 자리만 비교 연산(``{"$gte": 시작, "$lt": 끝}``)으로 바꾸고 집계의 나머지는 그대로 둔다. 기간 글의 문법(단위, 구간
``A..B``, 상대 기간, 비교)은 ``sql_periods``의 것을 그대로 쓰므로 채팅 답과 대시보드가 SQL 소스와 같은 기간을 같은 경계로 읽는다.

MongoDB 날짜(BSON date)는 UTC 시각이다. 현지 달력의 경계를 사용자 시간대(필드에 시간대를 적었으면 그 시간대)의 시각으로 만들어
비교한다. 기간은 날짜 타입 필드(또는 앞 단계가 만든 날짜 필드)에만 건다: 글자나 숫자로 저장한 시각은 모델이 앞 단계에서
``$dateFromString``·``$toDate``로 바꾼 필드에 걸어야 한다(이유를 밝힌 AnalysisError).

상대 기간을 쓴 집계는 자리를 남긴 원문(``pipelineTemplate``)을 함께 저장해, 대시보드 갱신이 갱신 시각으로 다시 펼친다.
"""

from __future__ import annotations

import copy
import datetime
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Sequence

from analysis_models import AnalysisError
from sql_periods import Period, comparison_of, is_relative, period_is_timed, period_of, relative_period
from user_time import with_zone

PLACEHOLDER = "$aidaPeriod"
# 길이 없는 "최근"(``recent``)이 뜻하는 날 수(SQL 소스와 같다).
RECENT_DAYS = 30


@dataclass
class PeriodExpansion:
    """펼친 집계, 적용한 기간 기록(``sql_periods``와 같은 모양), 상대 기간이 있었는지, 기간마다 시각 단위인지."""

    pipeline: list[dict[str, Any]]
    applied: list[dict[str, Any]] = field(default_factory=list)
    relative: bool = False
    timed: list[bool] = field(default_factory=list)


def has_placeholder(value: Any) -> bool:
    if isinstance(value, Mapping):
        return PLACEHOLDER in value or any(has_placeholder(inner) for inner in value.values())
    if isinstance(value, list):
        return any(has_placeholder(inner) for inner in value)
    return False


def expand(pipeline: Sequence[Mapping[str, Any]], collection: str, now: datetime.datetime,
           field_kind: Callable[[str, str], str], zone_of: Callable[[str], datetime.tzinfo]) -> PeriodExpansion:
    """``$aidaPeriod`` 자리를 경계 비교로 바꾼다. ``now``는 요청의 기준 시각(시간대 포함)이다.
    ``collection``은 집계를 시작하는 컬렉션이고, ``$unionWith``·``$lookup``의 안쪽 집계는 그것이 읽는 컬렉션의 기간이다.
    ``field_kind(collection, path)``는 카탈로그의 그 필드 타입 종류(date, text, number, other, unknown: 앞 단계가 만든 필드),
    ``zone_of(path)``는 그 필드의 현지 달력을 읽는 시간대다."""
    result = PeriodExpansion(pipeline=[])
    local_now = now.astimezone(zone_of("")).replace(tzinfo=None) if now.tzinfo is not None else now
    context = _Context(collection, local_now, field_kind, zone_of, result)
    result.pipeline = [context.stage(stage) for stage in copy.deepcopy(list(pipeline))]
    if has_placeholder(result.pipeline):
        raise AnalysisError(f"{PLACEHOLDER} may appear only as a field's value inside $match.")
    return result


@dataclass
class _Context:
    collection: str
    now: datetime.datetime
    field_kind: Callable[[str, str], str]
    zone_of: Callable[[str], datetime.tzinfo]
    result: PeriodExpansion

    def stage(self, stage: dict[str, Any]) -> dict[str, Any]:
        name, body = next(iter(stage.items()))
        if name == "$match":
            return {name: self.match(body)}
        if name in {"$lookup", "$unionWith"} and isinstance(body, Mapping) and isinstance(body.get("pipeline"), list):
            inside = replace(self, collection=str(body.get("from" if name == "$lookup" else "coll")))
            return {name: {**body, "pipeline": [inside.stage(inner) for inner in body["pipeline"]]}}
        if name == "$facet" and isinstance(body, Mapping):
            return {name: {key: [self.stage(inner) for inner in value] if isinstance(value, list) else value for key, value in body.items()}}
        return stage

    def match(self, body: Any) -> Any:
        if not isinstance(body, Mapping):
            return body
        replaced: dict[str, Any] = {}
        for key, value in body.items():
            if key in {"$and", "$or", "$nor"} and isinstance(value, list):
                replaced[key] = [self.match(item) for item in value]
            elif isinstance(value, Mapping) and PLACEHOLDER in value:
                if len(value) != 1 or key.startswith("$"):
                    raise AnalysisError(f'Write a period as {{"<field>": {{"{PLACEHOLDER}": "<period>"}}}} with nothing else in that object.')
                replaced[key] = self.condition(str(key), value[PLACEHOLDER])
            else:
                replaced[key] = value
        return replaced

    def condition(self, path: str, span: Any) -> dict[str, Any]:
        if not isinstance(span, str) or not span.strip():
            raise AnalysisError(f"{PLACEHOLDER} needs a period such as 2026-11, last_7_days or >=2026-01.")
        kind = self.field_kind(self.collection, path)
        if kind in {"text", "number", "other"}:
            raise AnalysisError(
                f"'{path}' is not stored as a date ({kind}), so a period cannot be cut on it directly. Convert it first in an $addFields "
                f'stage ($dateFromString with its format and "timezone", or $toDate for epoch milliseconds) and put the period on that field.')
        text = span.strip()
        zone = self.zone_of(path)
        label = f"{self.collection}.{path}"
        record: dict[str, Any] = {"field": label}
        comparison = comparison_of(text) if not is_relative(text) and text != "recent" else None
        if text == "recent":
            period = relative_period(f"last_{RECENT_DAYS}_days", self.now)
            record["relative"] = "recent"
            self.result.relative = True
        elif is_relative(text):
            period = relative_period(text, self.now)
            record["relative"] = text
            self.result.relative = True
        elif comparison is not None:
            period, operator, value = comparison
            record["comparison"] = {"operator": operator, "value": value}
        else:
            period = period_of(text)
        interval = not period.exclude and period.moment is None
        if period.start is not None and interval:
            record["start"] = period.start.isoformat(timespec="minutes")
        if period.end is not None and interval:
            record["end"] = period.end.isoformat(timespec="minutes")
        self.result.applied.append(record)
        self.result.timed.append(text == "recent" or period_is_timed(text))
        return _operators(period, zone)


def _aware(moment: datetime.datetime, zone: datetime.tzinfo | None) -> datetime.datetime:
    """현지 경계 시각에 시간대를 붙인다. 기준 시간대 설정이 없으면(``user_zone()``이 None) 그 시각의 PC 시간대(서머타임 포함)로 읽는다:
    시간대 없는 시각은 MongoDB가 UTC로 읽어 현지 하루를 어긋나게 자른다."""
    return with_zone(moment, zone)


def _operators(period: Period, zone: datetime.tzinfo | None) -> dict[str, Any]:
    """현지 경계의 비교 연산. ``<>`` 단위는 그 구간 밖의 날짜만(빈 값·다른 타입은 넣지 않는다: SQL의 NULL과 같다)."""
    start = _aware(period.start, zone) if period.start is not None else None
    end = _aware(period.end, zone) if period.end is not None else None
    if period.moment is not None:
        operator = {"=": "$eq", "<>": "$ne", "<=": "$lte", ">": "$gt"}[period.moment]
        condition: dict[str, Any] = {operator: start}
        if operator == "$ne":
            condition["$type"] = "date"
        return condition
    if period.exclude:
        return {"$type": "date", "$not": {"$gte": start, "$lt": end}}
    condition = {}
    if start is not None:
        condition["$gte"] = start
    if end is not None:
        condition["$lt"] = end
    return condition
