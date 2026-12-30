"""``$unwind``로 펼친 배열 때문에 같은 값이 한 묶음에 여러 번 들어가는지 세는 집계를 만든다(``mongo_result_checks``가 실행한다).

배열에 원소가 여럿인지만 보면, 펼친 뒤 ``$match``로 하나만 남긴 것이나 원소마다 다른 묶음에 넣은 것도 되풀이로 보인다. 그래서 모델의 집계를
``$group`` 앞까지 그대로 지나며, 문서와 펼친 자리에 표시를 달아 실제로 들어간 횟수를 센다. 이 모듈은 데이터를 읽지 않는다.
"""

from __future__ import annotations

from typing import Any, Collection, Mapping, Sequence

from mongo_expressions import within

ROW = "aida_row"
ENTERED = "entered"

_GROUPING = frozenset({"$group", "$bucket", "$bucketAuto", "$sortByCount", "$count"})
# 문서를 바꿔 끼우지 않아 앞에서 단 표시가 남는 단계(``$project``와 ``$unwind``는 따로 다룬다).
_KEEPING = frozenset({"$match", "$addFields", "$set", "$unset", "$lookup", "$graphLookup", "$sort", "$limit", "$skip", "$setWindowFields"})


def group_after(pipeline: Sequence[Mapping[str, Any]], stage: int) -> int | None:
    """``stage`` 뒤에서 문서를 처음 묶는 ``$group``의 번호. 다른 방법으로 먼저 묶거나 묶지 않으면 None."""
    grouping = next((index for index in range(stage + 1, len(pipeline)) if next(iter(pipeline[index])) in _GROUPING), None)
    return grouping if grouping is not None and "$group" in pipeline[grouping] else None


def entered_pipeline(pipeline: Sequence[Mapping[str, Any]], unwound: Mapping[int, str], target: int, output: str,
                     paths: Collection[str]) -> list[dict[str, Any]] | None:
    """``target`` 단계의 ``$unwind`` 때문에 ``output`` 합계·평균의 값 하나가 한 묶음에 들어간 최대 횟수(``ENTERED``)를 내는 집계.

    ``unwound``는 ``$unwind``의 단계 번호 → 원본 배열 경로, ``paths``는 되풀이될 수 있는 값의 원본 경로들이다. 값이 다른 펼친 배열 안에
    있으면 그 원소마다 값 하나다. 문서를 구별할 수 없거나 표시를 이어 갈 수 없으면 None."""
    end = group_after(pipeline, target)
    if end is None:
        return None
    begin = max((index + 1 for index in range(target) if next(iter(pipeline[index])) in _GROUPING), default=0)
    opened = [index for index in unwound if begin <= index < end]
    before = _identified(pipeline[:min(opened)])
    if before is None:
        return None
    marks = {index: f"aida_at_{index}" for index in opened}
    stages: list[dict[str, Any]] = [*before, {"$set": {ROW: "$_id"}}]
    for index in range(min(opened), end):
        marked = _marked(pipeline[index], marks.get(index), [ROW, *(marks[earlier] for earlier in opened if earlier < index)])
        if marked is None:
            return None
        stages.extend(marked)
    group = pipeline[end]["$group"]
    operator, value = next(iter(group[output].items()))
    # 값이 없거나, 합계에 0을 더한 것은 되풀이돼도 결과를 바꾸지 않는다.
    adds = {"$not": [{"$in": [{"$ifNull": [value, None]}, [None, 0] if operator == "$sum" else [None]]}]}
    own = [f"${marks[index]}" for index in opened if index != target and any(within(path, unwound[index]) for path in paths)]
    return [*stages, {"$match": {"$expr": adds}},
            {"$group": {"_id": {"row": f"${ROW}", "own": own, "group": group.get("_id")}, "places": {"$addToSet": f"${marks[target]}"}}},
            {"$group": {"_id": None, ENTERED: {"$max": {"$size": "$places"}}}}]


def _identified(stages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]] | None:
    """지난 문서마다 ``_id``가 하나씩 남게 한 앞 단계들(결과에서 ``_id``를 빼는 ``$project``는 빼지 않게 한다). 그럴 수 없으면 None."""
    kept: list[dict[str, Any]] = []
    unique = True
    for stage in stages:
        name, body = next(iter(stage.items()))
        if name in _GROUPING:
            unique = name != "$count"
        elif name == "$project":
            if body.get("_id", 1) not in (0, 1):
                unique = False
            elif not body.get("_id", 1):
                body = {key: value for key, value in body.items() if key != "_id"}
                if not body:
                    continue
        elif name not in _KEEPING and name != "$unwind" or _writes_id(name, body):
            unique = False
        kept.append({name: body})
    return kept if unique else None


def _writes_id(name: str, body: Any) -> bool:
    if name in {"$set", "$addFields"}:
        return any(str(key).split(".", 1)[0] == "_id" for key in body)
    return name == "$unset" and "_id" in ([body] if isinstance(body, str) else body)


def _marked(stage: Mapping[str, Any], mark: str | None, earlier: Sequence[str]) -> list[dict[str, Any]] | None:
    """표시를 잃지 않게 한 단계(``$unwind``면 펼친 자리를 ``mark``에 적는다). 문서를 바꿔 끼우는 단계면 None."""
    name, body = next(iter(stage.items()))
    if name == "$unwind":
        body = dict(body) if isinstance(body, Mapping) else {"path": body}
        if mark is None:
            return None
        if "includeArrayIndex" in body:
            return [{name: body}, {"$set": {mark: f"${body['includeArrayIndex']}"}}]
        return [{name: {**body, "includeArrayIndex": mark}}]
    if name == "$project":
        chosen = any(value not in (0, False) for key, value in body.items() if key != "_id") or list(body) == ["_id"] and body["_id"] not in (0, False)
        return [{name: {**body, **{key: 1 for key in earlier}}} if chosen else dict(stage)]
    return [dict(stage)] if name in _KEEPING else None
