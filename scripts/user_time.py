"""사용자 기준 시간대.

"오늘", "이번 달" 같은 기간과 현지 시각 읽기는 사용자 시간대를 기준으로 한다. 데스크톱 설정의
"기준 시간대"가 있으면 데스크톱이 sidecar를 띄울 때 환경 변수 ``AIDA_USER_UTC_OFFSET``("+09:00" 형식)으로
넘기고, 없으면 PC의 시간대를 따른다. 고정 offset이므로 서머타임은 따라가지 않는다.
"""
from __future__ import annotations

import datetime
import os
import re

USER_UTC_OFFSET_ENV = "AIDA_USER_UTC_OFFSET"
_OFFSET = re.compile(r"^([+-])(\d{2}):(\d{2})$")


def user_zone() -> datetime.tzinfo | None:
    """설정된 기준 시간대. 설정이 없거나 형식이 틀리면 None이며, ``astimezone(None)``은 PC 시간대로 읽는다."""
    match = _OFFSET.match(os.environ.get(USER_UTC_OFFSET_ENV, "").strip())
    if match is None:
        return None
    hours, minutes = int(match.group(2)), int(match.group(3))
    if hours > 14 or minutes > 59 or (hours == 14 and minutes > 0):
        return None
    offset = datetime.timedelta(hours=hours, minutes=minutes)
    return datetime.timezone(-offset if match.group(1) == "-" else offset)


def local_time(moment: datetime.datetime) -> datetime.datetime:
    """시간대가 있는 데이터 값을 사용자 현지 시각(시간대 유지)으로 바꾼다. 데이터의 날짜는 모두 이 함수로 바꾼다.
    현지 시각이 Python의 날짜 범위를 넘으면(9999-12-31 끝) 받은 값 그대로 돌려준다."""
    try:
        try:
            return moment.astimezone(user_zone())
        except OSError:
            return moment.astimezone(_far_year_zone(moment))
    except OverflowError:
        return moment


def with_zone(moment: datetime.datetime, zone: datetime.tzinfo | None) -> datetime.datetime:
    """시간대 없는 현지 시각에 시간대를 붙인다. ``zone``이 None이면 그 시각의 PC 시간대(서머타임 포함)다."""
    if zone is not None:
        return moment.replace(tzinfo=zone)
    try:
        return moment.astimezone()
    except (OSError, OverflowError, ValueError):
        return moment.replace(tzinfo=_far_year_zone(moment))


def _far_year_zone(moment: datetime.datetime) -> datetime.tzinfo:
    """PC가 현지 시각을 계산하지 못하는 해의 시차(Windows는 1970년 이전과 3001년 이후를 OSError로 거부한다).
    같은 월·일의 2000년 시차로 읽으며, 옛 시차 변경은 따라가지 않는다."""
    return datetime.timezone(moment.replace(year=2000).astimezone().utcoffset() or datetime.timedelta(0))


def user_now() -> datetime.datetime:
    """기준 시간대로 읽은 지금."""
    return datetime.datetime.now().astimezone(user_zone())
