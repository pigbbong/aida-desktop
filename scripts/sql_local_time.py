"""다른 시간대로 저장된 시각 컬럼을 현지 시각으로 읽게 하는 조각(SQL 계획 조립용).

시간대 정보가 없는 타입(PostgreSQL timestamp, DATETIME)에 사용자가 UTC·고정 offset을 지정한 컬럼은, 저장값 그대로 묶거나
보이면 현지 날짜와 어긋난다. 그런 컬럼을 기간 조건(``{{period:...}}``, AIDA가 원본에 맞춰 경계를 옮긴다) 밖에서 쓰는 질의는
AIDA가 그 테이블 읽기 자리에서 현지 시각으로 바꾼다. 기간 조건에만 쓰면 바꾸지 않는다: 변환한 식의 조건은 인덱스를 못 탄다.
날짜만 담는 타입은 옮길 시각이 없어 대상이 아니다.
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Mapping, Sequence

from llm_planning import _time_zone
from sql_periods import stored_offset


# AIDA가 삽입한 컬럼 목록의 앞뒤 표시(SQL 주석). 모델은 이 표시를 보지 않으므로 직접 쓴 식에는 없다.
_MARK = "/*aida:local-time*/"
_INSERTED = re.compile(re.escape(_MARK) + ".*?" + re.escape(_MARK), re.DOTALL)


def shifted_columns(source: Any, user_offset: datetime.timedelta) -> dict[str, int]:
    """``{컬럼 이름(소문자): 현지 시각까지 더할 분}``. 저장 시간대가 현지와 같거나 시간대를 담는 타입이면 없다."""
    found: dict[str, int] = {}
    for field in getattr(source, "fields", ()) or ():
        kind = (field.data_type or "").lower()
        if "timestamp" not in kind and "datetime" not in kind:
            continue
        reading = _time_zone(field, source.system)
        if reading in (None, "DECLARED", "LOCAL"):
            continue
        minutes = int((user_offset - stored_offset(reading, user_offset)).total_seconds() // 60)
        if minutes:
            found[field.name.lower()] = minutes
    return found


def local_select_list(columns: Sequence[str], shifts: Mapping[str, int], dialect: str) -> str:
    """테이블의 모든 컬럼을 같은 이름·순서로 고르되, ``shifts``의 컬럼은 현지 시각으로 옮긴다. AIDA가 삽입한 구간임을
    알 수 있게 앞뒤에 ``_MARK``를 둔다(``without_local_reads``)."""
    from sqlglot import exp

    parts = []
    for column in columns:
        name = exp.to_identifier(column, quoted=True).sql(dialect=dialect)
        minutes = shifts.get(column.lower())
        if minutes is None:
            parts.append(name)
        elif dialect == "tsql":
            parts.append(f"DATEADD(MINUTE, {minutes}, {name}) AS {name}")
        elif dialect == "sqlite":
            # datetime()은 소수 초를 버려 같은 초의 행 순서가 사라진다: 저장값의 소수 부분을 그대로 이어 붙인다.
            parts.append(f"datetime({name}, '{minutes:+d} minutes') || CASE WHEN substr({name}, 20, 1) = '.' THEN substr({name}, 20) "
                         f"ELSE '' END AS {name}")
        elif dialect == "mysql":
            parts.append(f"{name} + INTERVAL {minutes} MINUTE AS {name}")
        else:
            parts.append(f"{name} + INTERVAL '{minutes} minutes' AS {name}")
    return f"{_MARK} {', '.join(parts)} {_MARK}"


def without_local_reads(sql: str) -> str:
    """AIDA가 삽입한 변환 컬럼 목록만 ``*``로 되돌린다. 모델에게 질의를 보여 줄 때(수정 요청, 예시) 쓴다: 변환이 보이면
    모델이 베껴 쓰고 AIDA가 한 번 더 옮긴다. 모델이 직접 쓴 식은 모양이 같아도 건드리지 않고, 저장·실행하는 질의는
    바꾸지 않는다."""
    return _INSERTED.sub("*", sql)
