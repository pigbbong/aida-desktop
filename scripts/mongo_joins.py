"""인덱스 없이 붙이는 ``$lookup``을 한 번씩만 읽는 묶기로 바꾼다(결과는 같고 실행 방법만 다르다).

``$lookup``은 붙일 필드에 인덱스가 없으면 앞 문서마다 상대 컬렉션을 처음부터 다시 훑는다. 관계형 데이터베이스는 이럴 때 스스로 해시 조인을
고르지만 MongoDB에는 큰 컬렉션을 위한 그런 선택이 없어서, 실행 직전에 AIDA가 대신한다: 두 컬렉션을 ``$unionWith``로 이어 키로 한 번 묶고,
``$lookup``이 만들었을 문서(원래 문서 + 붙인 배열)로 되돌린다. 그래서 뒤 단계는 고치지 않는다.

모델이 쓴 집계와 화면·근거에 남는 집계는 바꾸지 않는다. 바꾸는 것은 결과가 같다고 볼 수 있는 모양뿐이다:
- ``{from, localField, foreignField, as}`` 네 개만 쓴 ``$lookup``. 안쪽 집계가 있는 ``$lookup``·``$unionWith``는 그대로 두고 그 안의 조인만 본다.
- 붙인 뒤 행 순서를 새로 정하는 단계(``$group``, ``$sort`` 등)가 개수를 자르는 단계보다 먼저 온다. 묶으면 문서 순서가 달라지기 때문이다.
  앞에서 순서를 정해 두었고(``$sort`` 등) 뒤의 묶기가 그 순서로 값을 고르면(``$first``, ``$push`` 등) 바꾸지 않는다. 다만 고르는 값이
  한 묶음 안에서 모두 같으면 순서가 결과를 바꿀 수 없다: 묶음 키에 앞 묶음의 ``_id``가 들어 있고 그 묶음에서 온 값일 때다(``_Origin``).
- 앞 문서가 몇 건뿐이면 ``$lookup``이 더 가볍다(상대 컬렉션을 그 수만큼만 훑는다). 묶기는 상대 컬렉션 전체를 담으므로 바꾸지 않는다.
  앞 문서마다 다시 도는 안쪽 집계(``let``이나 키가 있는 ``$lookup``)는 바깥 문서가 몇 건뿐일 때만 그 안의 조인을 바꾼다.
- 키가 배열인 문서가 있으면 ``$lookup``은 원소마다 맞춰 보므로 묶기와 뜻이 다르다. 실행 중에 그런 문서를 만나면 일부러 오류를 내고,
  호출한 쪽(``mongo_source``)이 원래 집계를 실행한다. 한 묶음이 문서 크기 한도를 넘을 때도 같다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from mongo_expressions import field_path, only_field_paths, unwind_path

_LOOKUP_KEYS = {"from", "localField", "foreignField", "as"}
# 앞 단계의 행 순서가 결과에 남지 않는 단계: 새로 묶거나, 정렬하거나, 센다.
_REORDERING = frozenset({"$group", "$sort", "$bucket", "$bucketAuto", "$sortByCount", "$count"})
# 들어온 순서로 값을 고르거나 늘어놓는 누적식. 순서를 정하지 않은 입력에서는 MongoDB도 결과를 약속하지 않는다.
_BY_ARRIVAL = frozenset({"$first", "$last", "$firstN", "$lastN", "$push", "$mergeObjects"})
# 문서를 하나씩 바꾸기만 해서 순서와 상관없는 단계. 이 밖의 단계($limit, $skip, $facet 등)가 먼저 오면 바꾸지 않는다.
_ROW_WISE = frozenset({"$match", "$project", "$addFields", "$set", "$unset", "$unwind", "$lookup", "$graphLookup", "$replaceRoot", "$replaceWith"})
# 문서 수를 줄이지 않는 단계: 앞에서 많다고 본 문서는 이 단계들을 지나도 많다고 본다(다시 세지 않는다).
_KEEPS_ROWS = frozenset({"$project", "$addFields", "$set", "$unset", "$lookup", "$graphLookup", "$replaceRoot", "$replaceWith"})
_KEY, _DOCUMENT, _JOINED = "k", "d", "f"

# (컬렉션, 앞 단계들) → 그 단계들을 지난 문서가 몇 건뿐인지.
Few = Callable[[str, Sequence[Mapping[str, Any]]], bool]


def single_pass_joins(collection: str, pipeline: Sequence[Mapping[str, Any]], scans: Callable[[str, str], bool],
                      few: Few | None) -> list[Mapping[str, Any]] | None:
    """바꾼 집계, 바꿀 조인이 없으면 None. ``scans(컬렉션, 필드)``는 그 필드로 붙일 때 상대 컬렉션을 매번 훑어야 하는지(인덱스가 없고 큰지).
    ``few``가 None이면 앞 문서 수를 셀 수 없는 집계다(바깥 문서의 값을 쓰는 안쪽 집계)."""
    changed = many = ordered = False
    stages: list[Mapping[str, Any]] = []
    for index, stage in enumerate(pipeline):
        body = stage.get("$lookup")
        if _plain(body) and _order_free(pipeline, index + 1, ordered) and scans(body["from"], body["foreignField"]):
            many = many or few is None or not few(collection, stages)
            if many:
                stages.extend(_grouped_join(body))
                changed = True
                continue
        name = next(iter(stage), "")
        many = many and name in _KEEPS_ROWS
        if name in {"$group", "$count"}:
            ordered = False
        elif name not in _ROW_WISE and name not in {"$limit", "$skip", "$unionWith"}:
            ordered = True
        inner = _inner_joins(collection, stage, stages, scans, few)
        changed = changed or inner is not None
        stages.append(stage if inner is None else inner)
    return stages if changed else None


def _inner_joins(collection: str, stage: Mapping[str, Any], before: Sequence[Mapping[str, Any]], scans: Callable[[str, str], bool],
                 few: Few | None) -> Mapping[str, Any] | None:
    """안쪽 집계를 가진 단계에서 그 안의 조인만 바꾼 단계, 바꿀 것이 없으면 None."""
    for name in ("$lookup", "$unionWith"):
        body = stage.get(name)
        if isinstance(body, Mapping) and isinstance(body.get("pipeline"), list):
            source = body.get("from") if name == "$lookup" else body.get("coll")
            repeated = "let" in body or "localField" in body
            if not isinstance(source, str) or few is None:
                return None
            inner = single_pass_joins(source, body["pipeline"], scans, None if repeated else few)
            if inner is not None and repeated and not few(collection, before):
                return None
            return None if inner is None else {name: {**body, "pipeline": inner}}
    return None


def _plain(body: Any) -> bool:
    return (isinstance(body, Mapping) and set(body) == _LOOKUP_KEYS and all(isinstance(value, str) and value for value in body.values())
            and "." not in body["as"] and not any(value.startswith("$") for value in body.values()))


def _order_free(pipeline: Sequence[Mapping[str, Any]], start: int, ordered: bool) -> bool:
    """``start``부터의 단계에서 붙인 뒤의 행 순서가 결과에 남지 않는지. ``ordered``는 앞 단계가 순서를 정해 두었는지다."""
    for index, stage in enumerate(pipeline[start:], start):
        name = next(iter(stage), "")
        if name in _REORDERING:
            return not ordered or all(_same_in_group(pipeline[:index], stage[name], value) for value in _arrival_picks(name, stage[name]))
        if name not in _ROW_WISE:
            return False
    return False


def _arrival_picks(name: str, body: Any) -> list[Any]:
    """묶는 단계에서 들어온 순서로 값을 고르거나 늘어놓는 누적식들."""
    outputs = body.get("output") if name in {"$bucket", "$bucketAuto"} and isinstance(body, Mapping) else body if name == "$group" else None
    return [value for key, value in outputs.items() if key != "_id" and isinstance(value, Mapping) and not _BY_ARRIVAL.isdisjoint(value)] \
        if isinstance(outputs, Mapping) else []


def _same_in_group(before: Sequence[Mapping[str, Any]], body: Mapping[str, Any], accumulator: Any) -> bool:
    """누적식이 읽는 값이 한 묶음 안에서 모두 같은지."""
    origin = _Origin()
    for stage in before:
        origin.pass_stage(stage)
    key = body.get("_id")
    parts = key.values() if isinstance(key, Mapping) and not any(str(name).startswith("$") for name in key) else [key]
    return any(field_path(part) in origin.keys for part in parts) and origin.decides(accumulator)


@dataclass
class _Origin:
    """행이 앞의 어느 묶음에서 나왔는지와, 그 묶음이 정하는 필드. 묶은 결과는 ``_id``마다 하나뿐이므로 온전한 ``_id``가 그 묶음의 모든 값을
    정한다. 컬렉션에서 바로 읽은 문서는 그렇다고 보지 않는다(뷰와 시계열 컬렉션은 ``_id``가 겹칠 수 있다).

    확실히 아는 것만 남긴다. ``keys``는 그 ``_id``를 온전히 담은 필드이고, 그 필드나 하위 필드를 쓰거나 빼면 지운다. ``added``는 배열을
    펼치거나 다른 컬렉션을 붙이는 등 행마다 다를 수 있는 값이 한 번이라도 들어간 필드이고, 필드 전체를 새 식으로 바꿀 때만 지운다."""

    keys: set[str] = field(default_factory=set)
    added: set[str] = field(default_factory=set)

    def decides(self, expression: Any) -> bool:
        """식의 값을 그 묶음이 정하는지. 변수(``$$NOW`` 등)와 난수는 정하지 않는 것으로 본다."""
        paths = only_field_paths(expression)
        return paths is not None and not any(_head(path) in self.added for path in paths)

    def pass_stage(self, stage: Mapping[str, Any]) -> None:
        name, body = next(iter(stage.items()), ("", None))
        if name in {"$match", "$sort", "$limit", "$skip"}:
            return
        if name in {"$group", "$bucket", "$bucketAuto", "$sortByCount"}:
            self.keys, self.added = {"_id"}, set()
        elif name == "$unwind":
            index = body.get("includeArrayIndex") if isinstance(body, Mapping) else None
            self._add_rows([unwind_path(body) or "", *([index] if isinstance(index, str) else [])])
        elif name in {"$lookup", "$graphLookup"}:
            self._add_rows([str(body.get("as"))])
        elif name in {"$addFields", "$set", "$project"} and isinstance(body, Mapping):
            self._write(body, name == "$project")
        elif name == "$unset":
            self._touch(body if isinstance(body, list) else [body])
        else:
            # 문서를 통째로 바꾸거나 섞는 단계($replaceRoot, $unionWith, $facet 등) 뒤에서는 알 수 없다.
            self.keys = set()

    def _add_rows(self, paths: Iterable[str]) -> None:
        self._touch(paths)
        self.added |= {_head(path) for path in paths}

    def _touch(self, paths: Iterable[str]) -> None:
        self.keys -= {_head(path) for path in paths}

    def _write(self, body: Mapping[str, Any], project: bool) -> None:
        """필드를 쓰는 단계. 한 단계의 식은 모두 그 단계 앞의 문서를 읽는다."""
        copied = {key for key, value in body.items() if "." not in key and field_path(value) in self.keys}
        decided = {key: self.decides(value) for key, value in body.items()}
        kept = {key for key in self.keys if project and _is_number(body.get(key)) and body[key]}
        if project and not _only_removes(body):
            # 고른 필드만 남는다(``_id``는 따로 쓰지 않으면 남는다).
            self.keys &= {"_id"}
        self._touch(body)
        self.keys |= kept | copied
        for key, value in body.items():
            if not decided[key]:
                self.added.add(_head(key))
            elif "." not in key and _is_expression(value):
                self.added.discard(key)


def _head(path: str) -> str:
    return path.split(".", 1)[0]


def _is_number(value: Any) -> bool:
    return isinstance(value, (bool, int, float))


def _only_removes(value: Any) -> bool:
    """필드를 빼기만 하는 ``$project``인지(하위 문서로 적은 것 포함)."""
    return all(_only_removes(inner) for inner in value.values()) if isinstance(value, Mapping) else _is_number(value) and not value


def _is_expression(value: Any) -> bool:
    """필드 전체를 새 값으로 바꾸는 식인지. 하위 문서로 적은 것은 있던 필드에 합쳐지고, 숫자는 필드를 고르는 표시일 수 있다."""
    return isinstance(value, str) or isinstance(value, Mapping) and any(str(name).startswith("$") for name in value)


def _grouped_join(body: Mapping[str, str]) -> list[Mapping[str, Any]]:
    return [
        {"$project": {"_id": 0, _KEY: _key(body["localField"]), _DOCUMENT: "$$ROOT"}},
        {"$unionWith": {"coll": body["from"], "pipeline": [{"$project": {"_id": 0, _KEY: _key(body["foreignField"]), _JOINED: "$$ROOT"}}]}},
        # 없는 필드는 $push에 들어가지 않으므로 한쪽에만 있는 문서는 그쪽 배열에만 담긴다.
        {"$group": {"_id": f"${_KEY}", _DOCUMENT: {"$push": f"${_DOCUMENT}"}, _JOINED: {"$push": f"${_JOINED}"}}},
        # 원래 문서가 없는 묶음(상대 컬렉션에만 있는 키)은 여기서 빠진다.
        {"$unwind": f"${_DOCUMENT}"},
        {"$replaceRoot": {"newRoot": {"$mergeObjects": [f"${_DOCUMENT}", {body["as"]: f"${_JOINED}"}]}}},
    ]


def _key(path: str) -> dict[str, Any]:
    """묶을 키. 없는 필드와 null은 ``$lookup``처럼 같은 키로 본다. 배열이면 변환 오류를 내어 원래 집계로 돌아가게 한다
    (필드 값에서 만든 글자라 서버가 실행 전에 미리 계산하지 않는다)."""
    value = f"${path}"
    return {"$cond": [{"$isArray": [value]}, {"$toInt": {"$concat": ["key is ", {"$type": value}]}}, {"$ifNull": [value, None]}]}
