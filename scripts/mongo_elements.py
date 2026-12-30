"""배열을 펼치지 않은 문서 한 행에서 배열 원소를 읽는 MongoDB 식(지표 적용이 쓴다, ``mongo_definitions``).

``$group``의 누산기는 배열을 원소로 나눠 읽지 않는다(``{"$sum": "$legs.load"}``는 배열이면 0이다). 그래서 원소마다의 값을 문서 안에서
목록으로 만든 뒤 모은다. 원소로 보는 것은 ``$unwind``와 같다: 배열이 아닌 값 하나는 원소 하나, 없거나 null이거나 빈 배열은 원소가 없다.
"""

from __future__ import annotations

from typing import Any, Collection, Mapping, Sequence

from mongo_expressions import field_path, within

# 바깥에서 안쪽으로 연 (배열 경로, 그 원소의 변수).
Scopes = Sequence[tuple[str, str]]


def arrays_of(paths: Collection[str], arrays: Collection[str]) -> tuple[str, ...]:
    """``paths``를 읽으려면 원소로 나눠야 하는 배열들(바깥부터). 서로 감싸지 않는 두 배열이면 ValueError."""
    found = sorted({array for path in paths for array in arrays if within(path, array)}, key=len)
    for outer, inner in zip(found, found[1:]):
        if not within(inner, outer):
            raise ValueError(f"it reads two separate arrays, '{outer}' and '{inner}', whose elements do not belong together")
    return tuple(found)


def in_elements(expression: Any, scopes: Scopes) -> Any:
    """문서의 필드로 쓴 식에서, 연 배열 안의 필드를 그 원소의 필드로 바꾼 식(가장 안쪽 배열의 원소로 읽는다)."""
    if isinstance(expression, str):
        path = field_path(expression)
        for array, name in reversed(scopes) if path is not None else ():
            if within(path, array):
                return f"$${name}{path[len(array):]}"
        return expression
    if isinstance(expression, Mapping):
        return {key: inner if key == "$literal" else in_elements(inner, scopes) for key, inner in expression.items()}
    if isinstance(expression, list):
        return [in_elements(inner, scopes) for inner in expression]
    return expression


def per_element(arrays: Sequence[str], expression: Any, scopes: Scopes = ()) -> Any:
    """``arrays``(바깥부터 서로 감싸는 배열들)의 가장 안쪽 원소마다 ``expression``의 값을 담은 목록."""
    array, *deeper = arrays
    # 이름은 배열의 깊이로 정한다: 서로 감싸는 배열끼리 겹치지 않아, 만든 식을 바깥 배열의 원소 안에 다시 넣을 수 있다.
    opened = [*scopes, (array, f"aida_e{array.count('.')}")]
    inner = per_element(deeper, expression, opened) if deeper else in_elements(expression, opened)
    listed = {"$map": {"input": _elements(in_elements(f"${array}", scopes)), "as": opened[-1][1], "in": inner}}
    return {"$reduce": {"input": listed, "initialValue": [], "in": {"$concatArrays": ["$$value", "$$this"]}}} if deeper else listed


def _elements(value: str) -> dict[str, Any]:
    return {"$cond": [{"$isArray": [value]}, value, {"$cond": [{"$eq": [{"$ifNull": [value, None]}, None]}, [], [value]]}]}
