"""MongoDB 집계의 결과 컬럼이 원본의 어느 필드에서 왔고 구조에서 어떤 의미와 역할을 맡는지
(SQL의 ``sql_guard.output_sources``·``output_meanings``·``output_roles``에 해당).

표시를 위한 것이다(안전 검사는 ``mongo_guard.check_pipeline``). 컬럼 이름으로 짐작하지 않고 집계에 적힌 식만 읽는다.
단계를 차례로 적용한 문서의 모양(``_Value``) 하나에서 세 가지를 함께 읽는다: 필드를 덮어쓰거나 빼거나 옮기거나 배열을 펼치면
출처·의미·역할이 같이 바뀌고, 결과 컬럼이 가리키는 값도 한 규칙(``_column_value``)으로 정한다.
- 출처: 값을 그대로 옮겼거나 필드 하나를 바로 집계한 것만이다.
- 의미: ``$dateTrunc``(단위), ``$dateToString``(형식 글), ``$year``는 시간 단위(TIME)이고 ``$month``·``$hour``·``$dayOfWeek``와
  시·월·요일만 내는 형식은 주기(CYCLE)다. 값을 그대로 옮기는 ``"$x"``는 의미를 따라간다. 그것을 포함하기만 한 식은 의미가 없다.
- 단계 중간의 문서(``DocumentTrace``): 지표 적용과 관계 검사가 같은 모양에서 컬렉션과 필드를 읽는다.
- 역할: ``$group``의 묶음 키는 ``GROUPED``, 집계 값과 window 값은 ``VALUE``다. 묶기 전 문서의 값은 역할이 없다.
결과 컬럼 이름은 ``mongo_values.rows_from_documents``와 같이 ``_id.x``가 겹치지 않으면 ``x``로 보인다.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Sequence

from mongo_expressions import field_path, field_paths, unwind_parts, within

GROUPED = "GROUPED"
VALUE = "VALUE"

_TRUNC_UNITS = {"year": "YEAR", "quarter": "QUARTER", "month": "MONTH", "week": "WEEK", "day": "DAY", "hour": "HOUR", "minute": "MINUTE"}
_PARTS = {"$year": ("TIME", "YEAR"), "$isoWeekYear": ("TIME", "YEAR"), "$month": ("CYCLE", "MONTH_OF_YEAR"),
          "$hour": ("CYCLE", "HOUR_OF_DAY"), "$dayOfWeek": ("CYCLE", "DAY_OF_WEEK"), "$isoDayOfWeek": ("CYCLE", "DAY_OF_WEEK")}


def output_sources(pipeline: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> dict[str, _Origin]:
    """결과 컬럼(``columns``)마다 그 값이 바로 온 ``(컬렉션, 필드 경로, 집계 함수)``. 컬렉션은 ``$lookup``이 붙인 것이고 시작 컬렉션이면
    None이며, 함수는 값을 그대로 꺼냈으면 None이다. 단위·설명·키·값의 뜻을 결과 컬럼에 이어 주는 근거다(``{"$sum": 1}``로 센
    ``amount``는 amount 필드가 아니다). 식이나 여러 필드에서 온 컬럼은 넣지 않는다(원본 필드와 같은 이름으로 다시 써도 같다). 배열에서
    원소 하나를 꺼내는 것(``_passed_path``)은 값을 바꾸지 않으므로 그대로 꺼낸 것으로 본다. 경로는 집계에 적힌 것이라 그 컬렉션에
    있는 필드인지는 부르는 쪽이 메타데이터로 확인한다."""
    return {column: value.base for column, value in _output_values(pipeline, columns).items()
            if value.base is not None and not value.fields and value.base[1] and value.base[2] != "COMPUTED"
            and not (column == "_id" and value.base == (None, "_id", None))}


def output_meanings(pipeline: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> dict[str, tuple[str, str]]:
    """결과 컬럼 중 식이 시간 의미를 말하는 것: ``{"month": ("TIME", "MONTH"), "hour": ("CYCLE", "HOUR_OF_DAY")}``."""
    return {column: value.meaning for column, value in _output_values(pipeline, columns).items() if value.meaning is not None}


def output_roles(pipeline: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> dict[str, str]:
    """결과 컬럼의 역할: 묶음 키 ``GROUPED``, 집계·window 값 ``VALUE``. 묶기 전 문서의 값은 역할이 없다."""
    return {column: value.role for column, value in _output_values(pipeline, columns).items() if value.role is not None}


class DocumentTrace:
    """단계를 차례로 지나며, 지금의 행이 읽기 시작한 컬렉션의 문서인지와 필드마다 어느 컬렉션의 어느 필드인지 답한다. 지표를 넣을 수 있는지와
    ``$lookup``이 어느 필드로 이었는지가 모두 이 답을 쓴다. 증명할 수 없으면 모르는 것이다."""

    def __init__(self, collection: str) -> None:
        self.collection = collection
        # 행이 더는 그 컬렉션의 문서가 아니게 한 단계 이름. None이면 아직 행마다 그 컬렉션의 문서 하나다(펼치거나 붙여 되풀이될 수는 있다).
        self.left_at: str | None = None
        self._document = _Value((None, "", None))
        # 자기 문서에서 펼친 배열과, 그 뒤에 다시 묶어 원소 하나만 남았을 수 있는 배열(저장된 경로).
        self._unwound: set[str] = set()
        self._collapsed: set[str] = set()
        # 지금 행이 그 원소 하나씩인 자기 문서의 배열: 제자리에서 펼친 것(그 경로가 이제 원소다)과, 다른 이름으로 옮겨 펼친 것(그 경로는 아직 배열이다).
        self.opened: tuple[str, ...] = ()
        self.opened_elsewhere: tuple[str, ...] = ()

    def field(self, path: str) -> tuple[str, str] | None:
        """그 경로의 값이 온 (컬렉션, 필드): 나온 값이 모두 그 필드에 저장된 값이다(일부를 고르거나 배열로 모았을 수 있다).
        식이 만들었거나 다른 값이 섞였거나 없는 필드면 None."""
        value = _at(self._document, path.split("."))
        while value is not None and value.element is not None:
            value = value.element if not value.filled else None
        if value is None or value.base is None or not value.base[1] or value.base[2] not in {None, *_PICKED} or value.filled or value.fields:
            return None
        return value.base[0] or self.collection, value.base[1]

    def holds(self, path: str) -> bool:
        """그 경로가 읽기 시작한 문서 자신의 같은 필드이고 값과 모양이 저장된 그대로인지(펼친 배열은 원소마다 한 행이다). 같은 컬렉션을
        다시 붙인 문서의 필드, 모은 배열, 일부만 고른 값은 아니다."""
        return self._is_own(path, path)

    def _is_own(self, path: str, stored: str) -> bool:
        """``path``의 값이 자기 문서의 ``stored`` 필드에 저장된 그대로인지."""
        value = _at(self._document, path.split("."))
        return (value is not None and value.element is None and value.base is not None and value.base[:2] == (None, stored)
                and value.base[2] in {None, *_PICKED} and not (value.filled or value.partial or value.fields)
                and not any(within(stored, array) or within(array, stored) for array in self._collapsed))

    def pass_stage(self, stage: Mapping[str, Any]) -> None:
        name, body = next(iter(stage.items()))
        if name not in _KEEPS_DOCUMENTS and self.left_at is None and not self._same_documents(name, body):
            self.left_at = name
        if name == "$unwind":
            path = unwind_parts(body)[0]
            array = _at(self._document, path.split(".")) if path else None
            if array is not None and array.base is not None and array.base[0] is None:
                self._unwound = self._unwound | {array.base[1]}
                if path == array.base[1]:
                    self.opened = tuple(dict.fromkeys((*self.opened, path)))
                elif array.base[1]:
                    self.opened_elsewhere = (*self.opened_elsewhere, array.base[1])
        elif name == "$group":
            self._collapsed = self._collapsed | self._unwound
            self.opened = self.opened_elsewhere = ()
        if not (name in {"$replaceRoot", "$replaceWith"} and _new_root(name, body) == "$$ROOT"):
            self._document = _after_stage(self._document, name, body)

    def _same_documents(self, name: str, body: Any) -> bool:
        """문서를 새로 만드는 단계 뒤에도 행마다 같은 문서인지: 그대로 바꿔 넣었거나, 문서의 ``_id`` 하나로 다시 묶었을 때다."""
        if name in {"$replaceRoot", "$replaceWith"}:
            return _new_root(name, body) == "$$ROOT"
        key = body.get("_id") if name == "$group" and isinstance(body, Mapping) else None
        if _is_document(key) and len(key) == 1:
            key = next(iter(key.values()))
        path = field_path(key)
        return path is not None and self._is_own(path, "_id")


# 행마다 같은 문서로 남는 단계: 고르거나, 늘어놓거나, 필드를 더하고 뺀다.
_KEEPS_DOCUMENTS = frozenset({"$match", "$project", "$addFields", "$set", "$unset", "$unwind", "$sort", "$limit", "$skip", "$lookup",
                              "$graphLookup", "$setWindowFields"})


def _new_root(name: str, body: Any) -> Any:
    return body.get("newRoot") if name == "$replaceRoot" and isinstance(body, Mapping) else body


@dataclass(frozen=True)
class JoinedFields:
    """``$lookup`` 하나가 이은 두 필드. ``source``가 None이면 ``field``(쓴 이름)는 집계가 계산한 값이거나 출처를 모르는 값이다."""

    source: str | None
    field: str
    target: str
    foreign: str


def lookup_fields(collection: str, pipeline: Sequence[Mapping[str, Any]]) -> list[JoinedFields]:
    """``localField``·``foreignField``로 이은 ``$lookup``마다 이은 필드들. 앞 단계가 이름을 바꾸거나 묶으며 모으거나(``$push``) 다른
    ``$lookup``이 붙인 값은 원래 컬렉션의 필드로 읽는다."""
    found: list[JoinedFields] = []
    trace = DocumentTrace(collection)
    for stage in pipeline:
        name, body = next(iter(stage.items()))
        if name == "$lookup" and isinstance(body, Mapping) and all(isinstance(body.get(key), str) for key in ("from", "localField", "foreignField")):
            source, path = trace.field(body["localField"]) or (None, body["localField"])
            found.append(JoinedFields(source, path, body["from"], body["foreignField"]))
        trace.pass_stage(stage)
    return found


# 값 하나의 출처: (붙인 컬렉션 또는 시작 컬렉션이면 None, 그 컬렉션의 경로, 집계 함수). 문서 전체의 경로는 빈 글이다.
_Origin = tuple[str | None, str, str | None]
_COMPUTED: _Origin = (None, "", "COMPUTED")


@dataclass(frozen=True)
class _Value:
    """집계 도중의 값 하나(문서도 값이다). ``fields``는 따로 쓴 하위 필드이고 None이면 뺀 필드다. 거기에 없는 하위 필드는 ``base``의
    같은 경로에서 온 것이고, ``base``가 없으면(이름을 붙여 만든 문서, 상수) 존재하지 않는다. ``element``는 집계가 모은 배열
    (``$push``·``$addToSet``)의 원소 하나이고 ``$unwind``로 펼쳐야 드러난다. 배열 자체는 계산한 값이다. ``meaning``은 그 값을 만든
    식이 말하는 시간 의미, ``role``은 집계에서 맡은 역할이며 하위 필드도 그 역할이다. ``always``는 값이 없어도(null) 결과에 이름이 남는
    집계 값과, 펼쳐서 꺼낸 원소다. 값을 새로 쓰면 모두 출처와 함께 바뀐다."""

    base: _Origin | None = None
    fields: Mapping[str, "_Value | None"] = field(default_factory=dict)
    element: "_Value | None" = None
    meaning: tuple[str, str] | None = None
    role: str | None = None
    always: bool = False
    # 아래 둘은 이름표에는 쓰지 않고 ``DocumentTrace``만 읽는다. 하위 필드도 같다.
    # ``filled``: ``base``의 필드에 저장되지 않은 값이 섞였을 수 있다. ``partial``: 그 필드의 값이지만 일부이거나 놓인 모양이 다르다.
    filled: bool = False
    partial: bool = False


_MADE = _Value(_COMPUTED)


def _output_values(pipeline: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> dict[str, _Value]:
    """단계를 차례로 적용한 문서의 모양에서, 실제로 나온 결과 컬럼이 가리키는 값."""
    document = _Value((None, "", None))
    for stage in pipeline:
        name, body = next(iter(stage.items()))
        document = _after_stage(document, name, body)
    return {column: value for column in columns if (value := _column_value(document, column, columns)) is not None}


def _column_value(document: _Value, column: str, columns: Sequence[str]) -> _Value | None:
    """결과 표의 이름(``mongo_values.rows_from_documents``)이 가리키는 값. 하위 문서는 ``부모.자식`` 컬럼이고, 묶음 키 ``_id.region``은 다른
    컬럼과 겹치지 않으면 ``region``이다. 펼치는 일은 행마다 따로라, 키가 비었거나 값 하나인 행이 섞이면 ``_id``와 ``region``이 함께 나온다.
    ``columns``는 실제로 나온 컬럼이므로 바깥에 그런 값이 없으면 묶음 키의 것이다(키가 ``"$location"``처럼 하위 문서 필드 하나여도 같다).
    둘 다 있을 수 있는데 하나만 보이면, 바깥 값이라고 말할 근거가 있을 때만 바깥 값이고 그 밖에는 모르는 것으로 둔다."""
    direct = _at(document, column.split("."))
    if column == "_id" or "." in column or f"_id.{column}" in columns:
        return direct
    under_key = _at(document, ["_id", column])
    if direct is None or under_key is None:
        return under_key if direct is None else direct
    # 결과에 늘 있는 값이면 키의 같은 이름은 ``_id.region``으로 남았을 것이다. 다만 바깥 값이 문서면 ``부모.자식``으로 펼쳐지므로
    # ``부모``는 키의 것일 수 있다.
    kept = direct.always and not any(name.startswith(f"{column}.") for name in columns)
    written = _written(document, ["_id", column])
    # 키가 펼쳐진 행이 있으면 바깥에 없는 이름이 나온다. 그런 이름 없이 ``_id``가 보이면 키는 값 하나다. 다만 집계가 키에 그 이름을
    # 직접 적었으면 키는 문서고 ``_id``는 비어 있는 행(``{}``)의 것이다.
    spread = any(name.startswith("_id.") or "." not in name and _at(document, [name]) is None for name in columns)
    if "_id" in columns and not spread and (kept or not written):
        return direct
    if written:
        return None
    key = _at(document, ["_id"])
    if key is not None and key.base == (None, "_id", None):
        return direct  # 묶지 않은 문서의 ``_id``다.
    # 식이 만든 값은 이어 줄 출처가 없다.
    return direct if kept or direct.base in (None, _COMPUTED) and not direct.fields else None


def _written(document: _Value, path: Sequence[str]) -> bool:
    """그 이름을 집계가 직접 썼는지(원본 문서에 있을 수도 있는 이름이 아니라)."""
    value: _Value | None = document
    for name in path:
        if value is None or name not in value.fields:
            return False
        value = value.fields[name]
    return value is not None


def _after_stage(document: _Value, name: str, body: Any) -> _Value:
    """단계 하나를 지난 문서. 한 단계의 식은 모두 그 단계 앞의 문서를 읽는다. 문서를 고르거나 순서만 바꾸는 단계는 그대로다."""
    if name in {"$addFields", "$set"} and isinstance(body, Mapping):
        after = document
        for path, expression in _leaves(body):
            after = _put(after, path, _written_at(path, _evaluated(expression, document)))
        return after
    if name == "$project" and isinstance(body, Mapping):
        leaves = list(_leaves(body))
        chosen = [expression for path, expression in leaves if path != ["_id"]] or [expression for _, expression in leaves]
        inclusive = any(not _is_flag(expression) or expression for expression in chosen)
        after = _Value() if inclusive else document
        if inclusive and all(path[0] != "_id" for path, _ in leaves):
            after = _put(after, ["_id"], _at(document, ["_id"]))
        for path, expression in leaves:
            if not _is_flag(expression):
                # 배열 안에 쓰는 식은 원소마다 들어가므로, 그 자리의 모양을 먼저 옮긴다.
                after = _put(_with_chosen(after, document, path) if inclusive else after, path, _written_at(path, _evaluated(expression, document)))
            elif inclusive and expression:
                after = _with_chosen(after, document, path)
            elif not expression:
                after = _put(after, path, None)
        return after
    if name == "$unset":
        for removed in [body] if isinstance(body, str) else body if isinstance(body, list) else []:
            document = _put(document, str(removed).split("."), None)
        return document
    if name == "$group" and isinstance(body, Mapping):
        key = _evaluated(body.get("_id"), document)
        return _Value(None, {"_id": _with_role(key, GROUPED) if key is not None and body.get("_id") is not None else key,
                             **{str(output): replace(_with_role(_accumulated(expression, document), VALUE), always=True) for output, expression in body.items() if output != "_id"}})
    if name == "$sortByCount":
        return _after_stage(document, "$group", {"_id": body, "count": {"$sum": 1}})
    if name == "$count":
        return _Value(None, {str(body): replace(_MADE, role=VALUE)})
    if name in {"$lookup", "$graphLookup"} and isinstance(body, Mapping) and isinstance(body.get("as"), str):
        # 붙이면서 모양을 바꾸면 어느 필드인지 알 수 없다.
        kept = name == "$lookup" and isinstance(body.get("from"), str) and all(_keeps_fields(step) for step in body.get("pipeline") or [])
        return _put(document, body["as"].split("."), _Value((body["from"], "", None)) if kept else _MADE)
    if name == "$setWindowFields" and isinstance(body, Mapping) and isinstance(body.get("output"), Mapping):
        for output in body["output"]:
            document = _put(document, str(output).split("."), replace(_MADE, role=VALUE))
        return document
    if name == "$unwind":
        target, keeps_empty = unwind_parts(body)
        path = target.split(".") if target else []
        parent = _at(document, path[:-1]) if path else None
        # 아직 펼치지 않은 배열 안의 배열은 펼쳐지지 않는다.
        array = _at(parent, path[-1:]) if parent is not None and parent.element is None else None
        if array is not None and array.element is not None:
            document = _put(document, path, replace(_marked(array.element, filled=array.filled, partial=array.partial), always=not keeps_empty))
        if isinstance(body, Mapping) and isinstance(body.get("includeArrayIndex"), str):
            document = _put(document, body["includeArrayIndex"].split("."), _MADE)
        return document
    if name in {"$fill", "$densify"} and isinstance(body, Mapping):
        # 이름표는 그대로지만 저장되지 않은 값이 섞인다.
        for changed in body.get("output") or {} if name == "$fill" else [body.get("field")]:
            path = str(changed).split(".")
            value = _at(document, path)
            document = _put(document, path, _marked(value, filled=True) if value is not None else _MADE)
        return document
    return document if name in {"$match", "$sort", "$limit", "$skip"} else _MADE


def _evaluated(expression: Any, document: _Value) -> _Value | None:
    """식 하나의 값: 옮긴 필드는 그 출처 그대로, 이름을 붙인 문서는 이름마다, 상수는 아래에 아무것도 없는 값, 나머지는 식이 만든 값."""
    path = _passed_path(expression)
    if path is not None:
        value = _at(document, path.split("."))
        # 배열에서 꺼낸 원소는 없을 수 있다.
        return value if value is None or isinstance(expression, str) else replace(_marked(value, partial=True), always=False)
    if expression == "$$REMOVE":
        return None
    if expression == "$$ROOT":
        return document
    if _is_document(expression):
        return _Value(None, {str(name): _evaluated(inner, document) for name, inner in expression.items()})
    if not isinstance(expression, (Mapping, list)) and not (isinstance(expression, str) and expression.startswith("$")):
        return _Value()
    read = [_at(document, path.split(".")) for path in field_paths(expression)]
    # 집계 값만으로 계산한 값(합계의 비율 같은 파생 값)도 집계 값이다.
    derived = bool(read) and all(value is not None and value.role == VALUE for value in read)
    return _Value(_COMPUTED, meaning=_time_meaning(expression), role=VALUE if derived else None)


def _marked(value: _Value, filled: bool = False, partial: bool = False) -> _Value:
    """``filled``·``partial``을 더한 값. 하위 필드는 꺼낼 때(``_at``) 물려받는다."""
    if value.filled >= filled and value.partial >= partial:
        return value
    return replace(value, filled=value.filled or filled, partial=value.partial or partial)


def _written_at(path: Sequence[str], value: _Value | None) -> _Value | None:
    """하위 필드로 쓴 값. 위가 배열이면 원소마다 같은 값이 들어가므로 저장된 모양이 아니다."""
    return _marked(value, partial=True) if value is not None and len(path) > 1 else value


def _with_role(value: _Value, role: str) -> _Value:
    return _throughout(value, lambda each, fields: replace(each, role=role, fields=fields))


def _throughout(value: _Value, change: Callable[[_Value, dict[str, _Value | None]], _Value]) -> _Value:
    """값과 모든 하위 필드를 바꾼 값. 한 값을 여러 이름이 함께 가리킬 수 있으므로(``{"x": "$a", "y": "$a"}``) 같은 값은 한 번만 바꾼다:
    이름마다 다시 바꾸면 단계가 늘 때마다 일이 두 배가 된다."""
    changed: dict[int, _Value] = {}

    def visit(each: _Value) -> _Value:
        if id(each) not in changed:
            changed[id(each)] = change(each, {name: visit(inner) if inner is not None else None for name, inner in each.fields.items()})
        return changed[id(each)]

    return visit(value)


def _accumulated(expression: Any, document: _Value) -> _Value:
    """``$group`` 집계 값. 묶음에서 문서 하나를 고른 것(``{"$first": "$person"}``)은 그 하위 필드도 고른 값이다.
    값을 모은 배열은 원소의 모양을 가진다."""
    function, argument = next(iter(expression.items())) if isinstance(expression, Mapping) and len(expression) == 1 else (None, None)
    if function in {"$push", "$addToSet"}:
        return _Value(_COMPUTED, element=_evaluated(argument, document))
    if function not in _VALUE_FUNCTIONS or field_path(argument) is None:
        return _MADE
    value = _at(document, argument[1:].split("."))
    # 없는 필드를 모은 값도 결과에 이름이 남는다(null이나 0).
    return _aggregated(value, _VALUE_FUNCTIONS[function]) if value is not None else _MADE


def _aggregated(value: _Value, function: str) -> _Value:
    if value.fields and function not in _PICKED:
        return _MADE

    def picked(each: _Value, fields: dict[str, _Value | None]) -> _Value:
        base = each.base
        return _Value(base if base is None else (base[0], base[1], function) if base[2] is None else _COMPUTED, fields,
                      filled=each.filled, partial=each.partial)

    return _throughout(value, picked)


def _at(value: _Value | None, path: Sequence[str]) -> _Value | None:
    """그 경로의 값(없으면 None). 집계 값의 아래는, 값 하나를 고르는 함수가 아니면 알 수 없는 값이다. 모은 배열의 아래는 원소마다
    그 경로를 읽은 배열이다."""
    for name in path:
        if value is None:
            return None
        if value.element is not None:
            value = _Value(value.base, element=_at(value.element, [name]), role=value.role, filled=value.filled, partial=value.partial)
        elif name in value.fields:
            inner = value.fields[name]
            value = _marked(inner, value.filled, value.partial) if inner is not None else None
        elif value.base is None:
            return None
        else:
            collection, base, function = value.base
            passed = function is None or function in _PICKED
            value = _Value((collection, f"{base}.{name}" if base else name, function) if passed else _COMPUTED, role=value.role,
                           filled=value.filled, partial=value.partial)
    return value


def _put(document: _Value, path: Sequence[str], new: _Value | None) -> _Value:
    """그 경로를 새 값으로 바꾼(None이면 뺀) 문서. 옆의 필드는 그대로다. 모은 배열은 원소마다 바꾼다."""
    if document.element is not None:
        return _Value(document.base, element=_put(document.element, path, new), role=document.role, filled=document.filled, partial=document.partial)
    name, rest = path[0], path[1:]
    if rest:
        inner = _at(document, [name])
        if inner is None and new is None:
            return document
        new = _put(inner if inner is not None else _Value(), rest, new)
    return _Value(document.base, {**document.fields, name: new}, role=document.role, filled=document.filled, partial=document.partial)


def _with_chosen(chosen: _Value, document: _Value, path: Sequence[str]) -> _Value:
    """``$project``가 고른 경로 하나를 원래 문서의 모양대로 더한 문서(배열은 배열로 남고 원소마다 고른다)."""
    name, rest = path[0], path[1:]
    value = _at(document, [name])
    if rest and value is None and name in chosen.fields:
        return chosen  # 원래 문서에 없던 하위 문서를 이 단계가 만드는 중이다: 먼저 쓴 필드를 지우지 않는다.
    if rest and value is not None:
        so_far = chosen.fields.get(name) or _Value()
        if value.element is not None:
            value = _Value(value.base, element=_with_chosen(so_far.element or _Value(), value.element, rest), role=value.role,
                           filled=value.filled, partial=value.partial)
        else:
            value = _with_chosen(so_far, value, rest)
    return _Value(chosen.base, {**chosen.fields, name: value})


def _leaves(body: Mapping[str, Any], prefix: tuple[str, ...] = ()) -> Iterable[tuple[list[str], Any]]:
    """``$project``·``$addFields``가 쓰는 경로와 식. ``{"a": {"b": 식}}``과 ``{"a.b": 식}``은 같다."""
    for key, expression in body.items():
        path = (*prefix, *str(key).split("."))
        if _is_document(expression):
            yield from _leaves(expression, path)
        else:
            yield list(path), expression


def _is_flag(expression: Any) -> bool:
    return isinstance(expression, (bool, int, float))


def _is_document(key: Any) -> bool:
    """이름을 붙인 하위 문서인지(``{"$dateTrunc": …}`` 같은 식이 아니라)."""
    return isinstance(key, Mapping) and bool(key) and not any(str(name).startswith("$") for name in key)


def _keeps_fields(stage: Mapping[str, Any]) -> bool:
    """문서의 필드를 만들거나 바꾸지 않는 단계인지(고르기·정렬·자르기, 필드를 남기거나 빼기만 하는 ``$project``)."""
    name, body = next(iter(stage.items()))
    if name == "$project" and isinstance(body, Mapping):
        return all(isinstance(value, (bool, int)) for value in body.values())
    return name in {"$match", "$sort", "$limit", "$skip"}


def _passed_path(expression: Any) -> str | None:
    """값을 그대로 옮기는 식이 가리키는 경로: ``"$a.b"``와, 배열에서 원소 하나를 꺼내는 ``$first``·``$last``·``$arrayElemAt``."""
    if isinstance(expression, Mapping) and len(expression) == 1:
        operator, argument = next(iter(expression.items()))
        if operator in {"$first", "$last"}:
            expression = argument[0] if isinstance(argument, list) and len(argument) == 1 else argument
        elif operator == "$arrayElemAt" and isinstance(argument, list) and len(argument) == 2 and isinstance(argument[1], int):
            expression = argument[0]
    return field_path(expression)


_VALUE_FUNCTIONS = {"$sum": "SUM", "$avg": "AVG", "$min": "MIN", "$max": "MAX", "$first": "FIRST", "$last": "LAST"}
# 묶음의 값 가운데 하나를 고르는 함수: 결과도 그 필드의 값이다.
_PICKED = {"MIN", "MAX", "FIRST", "LAST"}


def _time_meaning(expression: Any) -> tuple[str, str] | None:
    """식이 만드는 값의 시간 의미. 식 전체가 그것일 때만이다."""
    if not isinstance(expression, Mapping) or len(expression) != 1:
        return None
    operator, argument = next(iter(expression.items()))
    if operator == "$dateTrunc" and isinstance(argument, Mapping):
        unit = _TRUNC_UNITS.get(str(argument.get("unit", "")).lower())
        size = argument.get("binSize", 1)
        return ("TIME", unit) if unit is not None and size in (1, None) else None
    if operator == "$dateToString" and isinstance(argument, Mapping) and isinstance(argument.get("format"), str):
        return _format_meaning(argument["format"])
    return _PARTS.get(operator)


def _format_meaning(text: str) -> tuple[str, str] | None:
    """``$dateToString`` 형식 글의 의미. 연이 있으면 가장 작은 단위가 시간 단위, 연이 없고 시·월·요일 하나만 있으면 주기다."""
    has = {code for code in ("%Y", "%G", "%V", "%m", "%d", "%H", "%M", "%u", "%w", "%j") if code in text}
    if "%Y" in has or "%G" in has:
        if "%M" in has and "%H" in has:
            return ("TIME", "MINUTE")
        if "%H" in has:
            return ("TIME", "HOUR")
        if "%d" in has or "%j" in has:
            return ("TIME", "DAY")
        if "%V" in has:
            return ("TIME", "WEEK")
        if "%m" in has:
            return ("TIME", "MONTH")
        return ("TIME", "YEAR")
    if has == {"%H"}:
        return ("CYCLE", "HOUR_OF_DAY")
    if has == {"%m"}:
        return ("CYCLE", "MONTH_OF_YEAR")
    if has in ({"%u"}, {"%w"}):
        return ("CYCLE", "DAY_OF_WEEK")
    return None


def query_pipeline(query: Mapping[str, Any] | None) -> list[dict[str, Any]] | None:
    """계획 parameters가 MongoDB 집계면 실행한 집계(BSON 값), 아니면 None. 읽을 수 없는 집계도 None이다(표시용)."""
    from mongo_connection import ENGINE

    if query is None or query.get("engine") != ENGINE:
        return None
    from analysis_models import AnalysisError
    from mongo_guard import parse_pipeline

    try:
        return parse_pipeline(query.get("pipeline"))
    except AnalysisError:
        return None
