"""MongoDB 집계에서 읽은 계산 기준(``planning.criteria``). 모양은 SQL의 ``query_criteria.QueryCriteria``와 같고
``unwound``(펼친 배열 경로)가 더해진다: 화면이 "상품 목록(items)을 펼쳐 상품 하나씩 계산"을 보이는 근거다.

모델의 설명이 아니라 실행한 집계를 ``mongo_facts.pipeline_facts``로 읽은 것이다. 읽을 수 있는 단순한 비교(필드와 값,
``$in``, 정규식, ``$exists``, null)만 항목으로 만들고 나머지(``$expr``, ``$or``, ``$nin`` 등)는 ``otherFilters`` 개수로 남긴다.
"""

from __future__ import annotations

import datetime
import json
from typing import Any, Mapping, Sequence

from analysis_limits import MAX_ANSWER_ROWS
from mongo_facts import Condition, inner_pipelines, pipeline_facts
from query_criteria import MAX_AGGREGATES, MAX_EXPRESSION_CHARACTERS, MAX_FILTERS, MAX_GROUPS, MAX_VALUE_CHARACTERS

_DIRECT = {"EQ", "NE", "GT", "GTE", "LT", "LTE"}
_FUNCTIONS = {"SUM", "AVG", "COUNT", "MIN", "MAX"}


def pipeline_criteria(collection: str, pipeline: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """``pipeline``(실행한 집계, BSON 값)의 기준 항목. 읽을 수 없으면 None."""
    try:
        facts = pipeline_facts(collection, pipeline)
        # 다른 컬렉션을 읽는 안쪽 집계의 조건·집계·묶음도 이 답의 기준이다(SQL이 부분 질의의 것을 모두 모으는 것과 같다).
        read = [facts, *(pipeline_facts(inner.collection, inner.stages) for inner in inner_pipelines(collection, pipeline))]
    except (TypeError, ValueError, StopIteration, AttributeError):
        return None
    filters: list[dict[str, Any]] = []
    other = sum(part.other_conditions for part in read)
    for condition in [condition for part in read for condition in part.conditions]:
        item = _filter(condition)
        if item is None:
            other += 1
        elif item not in filters:
            filters.append(item)
    aggregates: list[dict[str, Any]] = []
    other_aggregates = sum(part.other_aggregates for part in read)
    groups = list(dict.fromkeys(name for part in read for name in part.group_paths or part.groups))
    for aggregate in [*(item for part in read for item in part.aggregates), *(item for part in read for item in part.later_aggregates)]:
        if aggregate.function not in _FUNCTIONS:
            other_aggregates += 1
            continue
        if aggregate.function == "COUNT":
            entry: dict[str, Any] = {"function": "COUNT", "field": None, "distinct": False}
        elif len(aggregate.paths) == 1 and aggregate.expression.startswith('"$') and aggregate.expression.count("$") == 1:
            entry = {"function": aggregate.function, "field": aggregate.paths[0], "distinct": False}
        elif aggregate.expression and len(aggregate.expression) <= MAX_EXPRESSION_CHARACTERS:
            entry = {"function": aggregate.function, "field": None, "distinct": False, "expression": _readable(aggregate.expression)}
        else:
            other_aggregates += 1
            continue
        if entry not in aggregates:
            aggregates.append(entry)
    limit = facts.limit if facts.limit is not None and facts.limit < MAX_ANSWER_ROWS else None
    return {
        "filters": filters[:MAX_FILTERS], "otherFilters": other + max(0, len(filters) - MAX_FILTERS),
        "aggregates": aggregates[:MAX_AGGREGATES], "otherAggregates": other_aggregates + max(0, len(aggregates) - MAX_AGGREGATES),
        "groupBy": groups[:MAX_GROUPS], "orderBy": [{"field": field, "direction": direction} for field, direction in facts.sort[:2]],
        "limit": limit, "steps": facts.steps,
        "unwound": list(dict.fromkeys(unwind.path for part in read for unwind in part.unwinds)),
    }


_ARITHMETIC = {"$multiply": " × ", "$add": " + ", "$subtract": " − ", "$divide": " ÷ "}


def _readable(expression: str) -> str:
    """사칙연산만 쓴 식(필드 경로·숫자와 ``$multiply``·``$add``·``$subtract``·``$divide``)은 "items.price × items.qty"처럼
    읽히게 쓴다. 그 밖의 식은 집계에 쓴 그대로(JSON) 둔다."""
    try:
        shown = _infix(json.loads(expression), top=True)
    except (ValueError, TypeError):
        return expression
    return shown if shown is not None else expression


def _infix(value: Any, top: bool = False) -> str | None:
    if isinstance(value, str):
        return value[1:] if value.startswith("$") and not value.startswith("$$") and len(value) > 1 else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, Mapping) and len(value) == 1:
        operator, operands = next(iter(value.items()))
        if operator in _ARITHMETIC and isinstance(operands, list) and len(operands) >= 2:
            parts = [_infix(operand) for operand in operands]
            if any(part is None for part in parts):
                return None
            joined = _ARITHMETIC[operator].join(parts)  # type: ignore[arg-type]
            return joined if top else f"({joined})"
    return None


def _filter(condition: Condition) -> dict[str, Any] | None:
    values = condition.values
    if condition.operator == "EXISTS" and len(values) == 1 and isinstance(values[0], bool):
        return {"field": condition.field, "operator": "NOT_NULL" if values[0] else "IS_NULL", "value": None}
    if condition.operator in {"EQ", "NE"} and len(values) == 1 and values[0] is None:
        return {"field": condition.field, "operator": "IS_NULL" if condition.operator == "EQ" else "NOT_NULL", "value": None}
    if condition.operator in _DIRECT and len(values) == 1:
        text = _text(values[0])
        return {"field": condition.field, "operator": condition.operator, "value": text} if text is not None else None
    if condition.operator == "IN" and values:
        texts = [_text(value) for value in values]
        if all(text is not None for text in texts):
            return {"field": condition.field, "operator": "IN", "value": ", ".join(str(text) for text in texts[:5])[:MAX_VALUE_CHARACTERS]}
    if condition.operator == "REGEX" and len(values) == 1 and isinstance(values[0], str):
        return {"field": condition.field, "operator": "LIKE", "value": values[0][:MAX_VALUE_CHARACTERS]}
    return None


def _text(value: Any) -> str | None:
    """비교 값의 표시 글자. 날짜는 사용자 현지 시각(분까지), 문서·배열은 읽지 않는다."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime.datetime):
        from user_time import local_time

        moment = value if value.tzinfo is not None else value.replace(tzinfo=datetime.timezone.utc)
        return local_time(moment).replace(tzinfo=None).isoformat(sep=" ", timespec="minutes")[:MAX_VALUE_CHARACTERS]
    if isinstance(value, (int, float, str)):
        return str(value)[:MAX_VALUE_CHARACTERS]
    if isinstance(value, (Mapping, list)):
        return None
    text = str(value)
    return text[:MAX_VALUE_CHARACTERS] if text and len(json.dumps(text)) < 200 else None
