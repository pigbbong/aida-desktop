"""MongoDB 식을 읽는 공통 규칙: 무엇이 필드이고 변수이고 상수인지, 식의 값이 무엇으로 이루어지는지.

집계를 읽는 모듈(``mongo_facts``, ``mongo_outputs``, ``mongo_definitions``)은 모두 이 규칙을 쓴다. ``$literal`` 안은 글자일 뿐이라
필드도 변수도 아니다.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Iterator, Mapping, Sequence

# MongoDB의 필드 이름은 점과 널 문자를 뺀 모든 글자를 쓸 수 있고(한글, 공백, 하이픈), ``$``로 시작하면 연산자·변수다.
_NAME = r"[^.$\x00][^.\x00]*"
_PATH = rf"{_NAME}(?:\.{_NAME})*"
_FIELD_PATH = re.compile(rf"^\$({_PATH})\Z")
_VARIABLE = re.compile(rf"^\$\$({_NAME})(?:\.{_PATH})?\Z")

# 0/1만 내는 식: 무엇을 고를지 정할 뿐 더해지는 값이 아니다.
_TESTS = frozenset({"$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$and", "$or", "$not", "$in", "$cmp"})
# 필드 경로 없이 값을 읽거나 만드는 식(글자로 준 필드 이름, 난수, 문서 바깥의 값).
_BEYOND_PATHS = frozenset({"$getField", "$rand", "$meta", "$function"})
# 한 값의 타입이나 적는 방식만 바꾸는 식.
_CONVERSIONS = frozenset({"$toString", "$toObjectId", "$toInt", "$toLong", "$toDouble", "$toDecimal", "$toDate", "$toLower", "$toUpper"})


def is_field_path(text: str) -> bool:
    """``$`` 없이 적은 필드 경로인지."""
    return re.fullmatch(_PATH, text) is not None


def field_path(expression: Any) -> str | None:
    """필드 하나를 그대로 가리키는 식(``"$a.b"``)이면 그 경로."""
    match = _FIELD_PATH.match(expression) if isinstance(expression, str) else None
    return match.group(1) if match else None


def unwind_path(body: Any) -> str | None:
    """``$unwind``가 펼치는 경로(집계에 쓴 그대로)."""
    return unwind_parts(body)[0]


def unwind_parts(body: Any) -> tuple[str | None, bool]:
    if isinstance(body, Mapping):
        return field_path(body.get("path")), bool(body.get("preserveNullAndEmptyArrays"))
    return field_path(body), False


def variable(expression: Any) -> str | None:
    """변수 하나를 그대로 가리키는 식(``"$$x"``, ``"$$x.b"``)이면 그 이름."""
    match = _VARIABLE.match(expression) if isinstance(expression, str) else None
    return match.group(1) if match else None


def field_paths(expression: Any) -> list[str]:
    """식 어디에서든 읽는 필드 경로, 나온 순서."""
    return [path for text in _references(expression) if (path := field_path(text)) is not None]


def only_field_paths(expression: Any) -> list[str] | None:
    """식의 값이 필드로만 정해지면 그 경로들. 그 밖의 것(``$$`` 변수, ``_BEYOND_PATHS``)도 읽으면 None."""
    references = list(_references(expression))
    return None if any(text.startswith("$$") for text in references) or _reads_beyond(expression) else field_paths(expression)


def _reads_beyond(expression: Any) -> bool:
    if isinstance(expression, Mapping):
        return not _BEYOND_PATHS.isdisjoint(expression) or any(_reads_beyond(inner) for inner in expression.values())
    return isinstance(expression, list) and any(_reads_beyond(inner) for inner in expression)


def converted(expression: Any) -> Any:
    """타입만 바꾼 식(``{"$toString": "$_id"}``)이면 그 안의 값, 아니면 그 식."""
    while isinstance(expression, Mapping) and len(expression) == 1:
        name, body = next(iter(expression.items()))
        if name not in _CONVERSIONS:
            break
        expression = body[0] if isinstance(body, list) and len(body) == 1 else body
    return expression


def _references(expression: Any) -> Iterator[str]:
    if isinstance(expression, str):
        yield expression
    elif isinstance(expression, Mapping):
        for name, inner in expression.items():
            if name != "$literal":
                yield from _references(inner)
    elif isinstance(expression, list):
        for inner in expression:
            yield from _references(inner)


class ValueParts:
    """식의 값이 어떤 필드로 이루어지는지. 조건에만 쓰인 필드와 상수는 값이 아니다.

    식을 한 번만 읽어 마디로 적어 둔다. 앞 단계에서 이름을 붙인 식은 그 마디를 가리키므로, 여러 번 쓰여도 다시 읽거나 베끼지 않는다.
    마디는 필드(``FIELD``), 각각 따로 답에 들어가는 것들(``EACH``: 덧셈의 항, 조건문의 갈래), 함께 한 값을 만드는 것들
    (``TOGETHER``: 곱, ``$ifNull``의 원래 값과 대신 쓸 값)이다."""

    FIELD, EACH, TOGETHER = "FIELD", "EACH", "TOGETHER"

    def __init__(self) -> None:
        self._nodes: list[tuple[str, tuple[Any, ...]]] = []
        self._named: dict[str, int | None] = {}
        # 배열 → 마디마다 그 배열 밖의 값만으로 이루어진 부분의 경로들(본 마디까지).
        self._outside: dict[str, list[frozenset[str]]] = {}

    def name(self, path: str, node: int | None) -> None:
        """이 단계부터 ``path``가 ``node``의 값이다."""
        self._named[path] = node

    def forget_names(self) -> None:
        self._named = {}

    def read(self, expression: Any, origin: Callable[[str], Sequence[str]], variables: Mapping[str, int | None] | None = None) -> int | None:
        """식의 마디, 필드의 값이 들어 있지 않으면 None. ``origin(경로)``는 그 경로가 가리키는 원본 경로들이다."""
        bound = variables or {}

        def one(value: Any) -> int | None:
            return self.read(value, origin, bound)

        if isinstance(expression, str):
            path, name = field_path(expression), variable(expression)
            if path is None:
                return bound.get(name) if name is not None else None
            return self._named[path] if path in self._named else self._node(self.FIELD, tuple(origin(path)))
        if isinstance(expression, list):
            return self._join(self.TOGETHER, [one(item) for item in expression])
        if not isinstance(expression, Mapping):
            return None
        name, body = next(iter(expression.items())) if len(expression) == 1 else ("", None)
        if name == "$literal" or name in _TESTS:
            return None
        if name in {"$add", "$subtract"} or (name == "$sum" and isinstance(body, list)):
            return self._join(self.EACH, [one(item) for item in (body if isinstance(body, list) else [body])])
        if name == "$cond":
            branches = [body.get("then"), body.get("else")] if isinstance(body, Mapping) else body[1:] if isinstance(body, list) else []
            return self._join(self.EACH, [one(branch) for branch in branches])
        if name == "$switch" and isinstance(body, Mapping):
            thens = [branch.get("then") for branch in body.get("branches") or [] if isinstance(branch, Mapping)]
            return self._join(self.EACH, [one(branch) for branch in (*thens, body.get("default"))])
        if name == "$let" and isinstance(body, Mapping):
            given = body.get("vars") if isinstance(body.get("vars"), Mapping) else {}
            return self.read(body.get("in"), origin, {**bound, **{key: one(value) for key, value in given.items()}})
        return self._join(self.TOGETHER, [one(inner) for inner in expression.values()])

    def outside(self, node: int | None, array: str) -> tuple[str, ...]:
        """펼친 배열 ``array`` 밖의 값만으로 이루어진 부분의 경로들. 그 부분은 원소마다 같은 값이 되풀이된다.
        마디는 자기보다 앞의 마디만 가리키므로 앞에서부터 보고, 본 마디는 다시 보지 않는다."""
        if node is None:
            return ()
        found = self._outside.setdefault(array, [])
        for kind, items in self._nodes[len(found):node + 1]:
            if kind == self.FIELD:
                found.append(frozenset() if any(within(path, array) for path in items) else frozenset(items))
            elif kind == self.TOGETHER and any(not found[item] for item in items):
                found.append(frozenset())
            else:
                found.append(frozenset().union(*(found[item] for item in items)))
        return tuple(sorted(found[node]))

    def _join(self, kind: str, nodes: Sequence[int | None]) -> int | None:
        valued = tuple(dict.fromkeys(node for node in nodes if node is not None))
        return self._node(kind, valued) if len(valued) > 1 else valued[0] if valued else None

    def _node(self, kind: str, items: tuple[Any, ...]) -> int:
        self._nodes.append((kind, items))
        return len(self._nodes) - 1


def within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent + ".")
