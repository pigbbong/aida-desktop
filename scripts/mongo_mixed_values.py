"""숫자와 글자가 함께 저장된 필드를 숫자처럼 읽는 자리(``mongo_result_checks``가 모델에게 알린다).

MongoDB는 그런 자리에서 오류를 내지 않는다: ``$sum``·``$avg``는 글자를 건너뛰고, 집계 식의 비교와 ``$max``·내림차순 정렬은 모든 글자를
모든 숫자보다 크다고 본다(``{"$gt": ["$fee", 4]}``는 "free"에도 참이다). ``$match``의 필드 조건은 같은 타입끼리만 견주므로 해당하지 않는다.
타입을 바꾸거나 숫자인지 먼저 확인한 자리는 뺀다. 묶은 뒤의 값은 따라가지 않는다.
"""

from __future__ import annotations

from typing import Any, Collection, Mapping, Sequence

from mongo_expressions import field_path, field_paths, variable

SKIPPED, ABOVE = "SKIPPED", "ABOVE"
_ACCUMULATORS = {"$sum": SKIPPED, "$avg": SKIPPED, "$max": ABOVE, "$maxN": ABOVE}
# 결과가 이 필드의 글자·숫자 구분에 달려 있지 않은 식.
_TYPED = frozenset({"$literal", "$convert", "$toInt", "$toLong", "$toDouble", "$toDecimal", "$toString", "$toDate", "$type", "$isNumber"})


def mixed_uses(pipeline: Sequence[Mapping[str, Any]], mixed: Collection[str]) -> list[tuple[str, str, str]]:
    """``mixed``(두 타입이 섞인 저장 경로) 필드를 바꾸지 않고 쓴 자리마다 (경로, ``SKIPPED``/``ABOVE``, 연산자). 같은 것은 한 번."""
    reader = _Reader(mixed)
    for index, stage in enumerate(pipeline):
        name, body = next(iter(stage.items()))
        if name == "$match" and isinstance(body, Mapping):
            reader.match(body)
        elif name in {"$set", "$addFields", "$project"} and isinstance(body, Mapping):
            for value in body.values():
                reader.read(value, None, "")
            reader.rename({str(key): value for key, value in body.items()})
        elif name == "$sort" and isinstance(body, Mapping) and index + 1 < len(pipeline) and "$limit" in pipeline[index + 1]:
            first, direction = next(iter(body.items()), ("", 1))
            if direction == -1:
                reader.read(f"${first}", ABOVE, "$sort")
        elif name in {"$group", "$bucket", "$bucketAuto", "$sortByCount", "$count", "$facet", "$replaceRoot", "$replaceWith", "$unionWith"}:
            if name == "$group" and isinstance(body, Mapping):
                for value in body.values():
                    reader.read(value, None, "")
            break
    return list(dict.fromkeys(reader.found))


class _Reader:
    def __init__(self, mixed: Collection[str]) -> None:
        self._mixed = set(mixed)
        # 앞 단계가 붙인 이름 → 저장 경로(식으로 만든 값이면 None).
        self._names: dict[str, str | None] = {}
        self._numbers: set[str] = set()
        self.found: list[tuple[str, str, str]] = []

    def match(self, body: Mapping[str, Any]) -> None:
        for key, value in body.items():
            if key == "$expr":
                self.read(value, None, "")
                self._numbers |= self._checked(value, {})
            elif key == "$and" and isinstance(value, list):
                for item in value:
                    self.match(item)
            elif not key.startswith("$") and (_is_number(value) or isinstance(value, Mapping) and (
                    "$type" in value or any(_is_number(value.get(name)) for name in ("$gt", "$gte", "$lt", "$lte", "$eq")))):
                self._numbers.add(self._stored(key) or key)

    def rename(self, body: Mapping[str, Any]) -> None:
        self._names.update({key: self._stored(path) if (path := field_path(value)) is not None else None
                            for key, value in body.items() if value not in (0, 1)})

    def _stored(self, path: str) -> str | None:
        for name, source in self._names.items():
            if path == name or path.startswith(name + "."):
                return source + path[len(name):] if source is not None else None
        return path

    def _path(self, text: Any, bound: Mapping[str, str | None]) -> str | None:
        if (path := field_path(text)) is not None:
            return self._stored(path)
        name = variable(text)
        return bound[name] + str(text)[2 + len(name):] if name is not None and bound.get(name) is not None else None

    def _checked(self, test: Any, bound: Mapping[str, str | None]) -> set[str]:
        """``test``가 참이면 숫자인 경로들."""
        if not isinstance(test, Mapping) or len(test) != 1:
            return set()
        name, body = next(iter(test.items()))
        if name == "$and" and isinstance(body, list):
            return {path for item in body for path in self._checked(item, bound)}
        if name in {"$eq", "$in"} and isinstance(body, list):
            body = next((item["$type"] for item in body if isinstance(item, Mapping) and "$type" in item), None)
        elif name != "$isNumber":
            return set()
        path = self._path(body[0] if isinstance(body, list) and body else body, bound)
        return {path} if path is not None else set()

    def read(self, value: Any, use: str | None, operator: str, bound: Mapping[str, str | None] | None = None, numbers: Collection[str] = ()) -> None:
        """식을 읽으며, 값이 ``use``로 쓰이는 섞인 필드를 적는다."""
        bound = bound or {}
        if isinstance(value, str):
            path = self._path(value, bound)
            if use is not None and path in self._mixed and path not in self._numbers and path not in numbers:
                self.found.append((path, use, operator))
        elif isinstance(value, list):
            for item in value:
                self.read(item, use, operator, bound, numbers)
        elif isinstance(value, Mapping):
            if len(value) != 1:
                for item in value.values():
                    self.read(item, use, operator, bound, numbers)
                return
            name, body = next(iter(value.items()))
            if name in _TYPED:
                return
            if name in _ACCUMULATORS:
                self.read(body, _ACCUMULATORS[name], name, bound, numbers)
            elif name in {"$gt", "$gte", "$lt", "$lte"} and isinstance(body, list) and len(body) == 2:
                larger, other = body if name in {"$gt", "$gte"} else body[::-1]
                text = isinstance(other, Mapping) and isinstance(other.get("$literal"), str) or isinstance(other, str) and not other.startswith("$")
                self.read(larger, None if text else ABOVE, name, bound, numbers)
                self.read(other, None, "", bound, numbers)
            elif name == "$and" and isinstance(body, list):
                self.read(body, None, "", bound, {*numbers, *self._checked(value, bound)})
            elif name == "$cond":
                test, *branches = [body.get("if"), body.get("then"), body.get("else")] if isinstance(body, Mapping) else body
                self.read(test, None, "", bound, numbers)
                self.read(branches[:1], use, operator, bound, {*numbers, *self._checked(test, bound)})
                self.read(branches[1:], use, operator, bound, numbers)
            elif name in {"$map", "$filter"} and isinstance(body, Mapping):
                self.read(body.get("input"), use if name == "$filter" else None, operator, bound, numbers)
                sources = {self._stored(path) for path in field_paths(body.get("input"))}
                inner = {**bound, str(body.get("as", "this")): sources.pop() if len(sources) == 1 else None}
                self.read(body.get("in", body.get("cond")), use if name == "$map" else None, operator, inner, numbers)
            else:
                tests = name in {"$eq", "$ne", "$or", "$not", "$in", "$cmp", "$size", "$isArray", "$anyElementTrue", "$allElementsTrue"}
                self.read(body, None if tests else use, operator, bound, numbers)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
