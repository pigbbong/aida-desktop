"""검사를 통과한 MongoDB 집계에서 결과 검사·계산 근거가 쓰는 사실(읽은 컬렉션, 펼친 배열, 거른 조건, 묶음과 집계)을 읽는다.

모델의 설명이 아니라 실행한 집계를 읽은 것이다. 집계가 안전한지는 여기서 판단하지 않는다(``mongo_guard.check_pipeline``).
결과 컬럼마다의 출처·의미·역할은 ``mongo_outputs``가 읽는다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Sequence

from mongo_expressions import ValueParts, converted, field_path, field_paths, unwind_parts, variable, within
from mongo_outputs import JoinedFields, lookup_fields


@dataclass(frozen=True)
class Condition:
    """``$match``의 비교 하나: 필드 경로, 연산(EQ NE GT GTE LT LTE IN NIN REGEX EXISTS), 값들."""

    field: str
    operator: str
    values: tuple[Any, ...]


@dataclass(frozen=True)
class Aggregate:
    """``$group``의 집계 하나: 출력 이름, 함수(SUM AVG COUNT MIN MAX FIRST LAST PUSH ADD_TO_SET 등), 대상 필드 경로들, 식 글.
    ``constant``: 필드 대신 숫자 상수를 더한 것이다. 1을 더한 것만 건수(COUNT)이고, 다른 수는 그 수의 합(SUM)이다.
    ``paths``에는 조건에만 쓰인 필드도 있다."""

    output: str
    function: str
    paths: tuple[str, ...]
    expression: str
    constant: bool = False


@dataclass(frozen=True)
class Unwind:
    path: str
    preserve_empty: bool
    stage: int


@dataclass
class PipelineFacts:
    collections: set[str] = field(default_factory=set)
    unwinds: list[Unwind] = field(default_factory=list)
    conditions: list[Condition] = field(default_factory=list)
    other_conditions: int = 0
    groups: list[str] = field(default_factory=list)
    group_paths: list[str] = field(default_factory=list)
    aggregates: list[Aggregate] = field(default_factory=list)
    other_aggregates: int = 0
    # 첫 ``$group`` 뒤에서 다시 묶으며 계산한 집계. 앞에서 하나를 고른 값(``$first``)은 원본 경로로 읽는다.
    later_aggregates: list[Aggregate] = field(default_factory=list)
    sort: list[tuple[str, str]] = field(default_factory=list)
    limit: int | None = None
    steps: int = 1
    # ``$unwind`` 뒤 같은 묶음 안에서 펼친 배열 밖(문서 단위) 값을 더한 집계: (집계, 펼친 배열 경로).
    unwound_sums: list[tuple[Aggregate, str]] = field(default_factory=list)
    unwound_counts: list[tuple[Aggregate, str]] = field(default_factory=list)
    self_divisions: list[str] = field(default_factory=list)
    # 집계 자체의 ``$lookup``이 이은 두 필드. 안쪽 pipeline으로만 이은 것은 없다.
    lookups: list[JoinedFields] = field(default_factory=list)


def pipeline_facts(collection: str, pipeline: Sequence[Mapping[str, Any]]) -> PipelineFacts:
    """검사를 통과한 집계에서 계산 근거와 결과 검사가 쓰는 사실. 첫 ``$group`` 앞의 ``$match``만 원본 문서의 조건으로 본다.
    읽은 컬렉션은 어느 깊이에서 읽었든 모두 넣는다(``read_collections``). 나머지 사실은 집계 자체의 단계에서 읽는다."""
    facts = PipelineFacts(collections=read_collections(collection, pipeline), lookups=lookup_fields(collection, pipeline))
    aliases: dict[str, tuple[str, ...]] = {}
    values = ValueParts()
    grouped = False
    active_unwinds: list[Unwind] = []
    # ``$lookup``이 붙인 필드 → 붙일 때 쓴 경로들(그 경로도 붙인 것이면 그것을 붙일 때 쓴 것까지).
    joined: dict[str, tuple[str, ...]] = {}
    for index, stage in enumerate(pipeline):
        name, body = next(iter(stage.items()))
        if name in {"$lookup", "$graphLookup"} and isinstance(body, Mapping):
            if isinstance(body.get("from"), str):
                facts.collections.add(body["from"])
                if name == "$lookup":
                    if isinstance(body.get("as"), str):
                        sources = [ref for path in field_paths(_join_keys(body)) for ref in _resolved(path, aliases)]
                        joined[body["as"]] = tuple(dict.fromkeys(found for path in sources for found in _lineage(path, joined)))
            facts.steps += 1 if body.get("pipeline") else 0
        elif name == "$unionWith":
            target = body if isinstance(body, str) else body.get("coll") if isinstance(body, Mapping) else None
            if isinstance(target, str):
                facts.collections.add(target)
            facts.steps += 1
        elif name == "$facet":
            facts.steps += len(body) if isinstance(body, Mapping) else 0
        elif name == "$match" and not grouped:
            conditions, other = _conditions(body)
            facts.conditions.extend(item for item in conditions if item not in facts.conditions)
            facts.other_conditions += other
        elif name == "$unwind":
            path, preserve = unwind_parts(body)
            if path:
                unwind = Unwind(_resolved(path, aliases)[0], preserve, index)
                facts.unwinds.append(unwind)
                active_unwinds.append(unwind)
        elif name in {"$addFields", "$set", "$project"} and isinstance(body, Mapping):
            # 한 단계의 식은 모두 그 단계 앞의 문서를 읽는다: 다 읽은 뒤에 이름을 붙인다.
            before = dict(aliases)
            parts = {str(key): values.read(expression, lambda path: _resolved(path, before)) for key, expression in body.items()}
            for key, expression in body.items():
                refs = tuple(_resolved(path, before) for path in field_paths(expression))
                if refs and not isinstance(expression, (bool, int)):
                    aliases[str(key)] = tuple(dict.fromkeys(ref for group in refs for ref in group))
                    values.name(str(key), parts[str(key)])
            facts.self_divisions.extend(_self_divisions(body))
        elif name in {"$group", "$bucket", "$bucketAuto", "$sortByCount", "$count"}:
            picked: dict[str, tuple[str, ...]] = {}
            if name == "$group" and isinstance(body, Mapping):
                groups, group_paths = _group_keys(body.get("_id"), aliases)
                if not grouped:
                    facts.groups.extend(groups)
                    facts.group_paths.extend(group_paths)
                for output, expression in body.items():
                    if output == "_id":
                        continue
                    aggregate = _aggregate(str(output), expression, aliases)
                    if aggregate is None:
                        facts.other_aggregates += 1
                        continue
                    (facts.later_aggregates if grouped else facts.aggregates).append(aggregate)
                    if aggregate.function in {"FIRST", "LAST"}:
                        picked[aggregate.output] = aggregate.paths
                    value = values.read(next(iter(expression.values())), lambda path: _resolved(path, aliases))
                    for unwind in active_unwinds:
                        if _counts(aggregate, value):
                            if _counts_elements(aggregate, unwind.path, group_paths, joined):
                                facts.unwound_counts.append((aggregate, unwind.path))
                        elif repeated := _repeated_values(aggregate, values, value, unwind.path, group_paths):
                            facts.unwound_sums.append((replace(aggregate, paths=repeated), unwind.path))
                facts.self_divisions.extend(_self_divisions(body))
            elif name == "$count":
                for unwind in active_unwinds:
                    facts.unwound_counts.append((Aggregate(str(body), "COUNT", (), "$count", True), unwind.path))
            if grouped:
                facts.steps += 1
            grouped = True
            # 묶은 뒤의 문서는 펼친 원소가 아니다.
            active_unwinds = []
            aliases, joined = picked, {}
            values.forget_names()
        elif name == "$sort" and isinstance(body, Mapping):
            facts.sort = [(str(key), "DESC" if value == -1 else "ASC") for key, value in body.items() if value in (1, -1)]
        elif name == "$replaceWith" and facts.sort:
            # 이름을 붙이는 끝 단계(카드 집계: 내부 이름 → 결과 이름)를 지난 정렬은 결과 이름으로 읽는다. 결과에 없는 보조 필드는 뺀다.
            renamed = _renamed_fields(body)
            if renamed is not None:
                facts.sort = [(renamed[field], direction) for field, direction in facts.sort if field in renamed]
        elif name == "$limit" and isinstance(body, int) and not isinstance(body, bool):
            facts.limit = body
    return facts


@dataclass(frozen=True)
class InnerPipeline:
    """집계 안의 안쪽 집계 하나와 그것이 실행되는 문맥."""

    # 문서를 읽기 시작하는 컬렉션, 그 문서가 안쪽 단계에 닿기 전에 지나는 바깥 단계(``$facet``만 있다), 안쪽 단계.
    collection: str
    before: tuple[Mapping[str, Any], ...]
    stages: tuple[Mapping[str, Any], ...]
    # 바깥 문서마다 다른 문서를 읽는지(``let``이나 키가 있는 ``$lookup``과 그 안).
    per_document: bool

    @property
    def whole(self) -> list[Mapping[str, Any]]:
        """컬렉션에서 읽기 시작해 안쪽 집계가 끝날 때까지의 단계."""
        return [*self.before, *self.stages]


def inner_pipelines(collection: str, pipeline: Sequence[Mapping[str, Any]], before: Sequence[Mapping[str, Any]] = (),
                    per_document: bool = False) -> list[InnerPipeline]:
    """집계 안의 모든 안쪽 집계(어느 깊이든). ``$lookup``·``$unionWith``의 것은 그 컬렉션을 새로 읽고, ``$facet``의 것은 바깥 문서에서 이어진다.
    ``before``·``per_document``는 ``pipeline`` 자신의 문맥이다."""
    found: list[InnerPipeline] = []
    for index, stage in enumerate(pipeline):
        name, body = next(iter(stage.items()))
        if not isinstance(body, Mapping):
            continue
        inner: list[tuple[str, Sequence[Mapping[str, Any]], Any, bool]] = []
        if name in {"$lookup", "$unionWith"}:
            inner = [(str(body.get("from" if name == "$lookup" else "coll")), (), body.get("pipeline"), per_document or "let" in body or "localField" in body)]
        elif name == "$facet":
            inner = [(collection, (*before, *pipeline[:index]), value, per_document) for value in body.values()]
        for source, earlier, stages, tied in inner:
            if isinstance(stages, list) and stages:
                found.extend([InnerPipeline(source, tuple(earlier), tuple(stages), tied), *inner_pipelines(source, stages, earlier, tied)])
    return found


def read_collections(collection: str, pipeline: Any) -> set[str]:
    """집계가 읽는 모든 컬렉션: 시작 컬렉션과, 어느 깊이에서든 ``$lookup``·``$graphLookup``·``$unionWith``가 읽는 컬렉션
    (``$facet``·``$lookup``·``$unionWith``의 안쪽 집계 포함). 정의 적용·사용한 소스·실행 범위가 같은 목록을 쓴다."""
    found = {collection}
    _collect_reads(pipeline, found)
    return found


def _collect_reads(pipeline: Any, found: set[str]) -> None:
    if not isinstance(pipeline, list):
        return
    for stage in pipeline:
        if not isinstance(stage, Mapping) or len(stage) != 1:
            continue
        name, body = next(iter(stage.items()))
        if name in {"$lookup", "$graphLookup"} and isinstance(body, Mapping):
            if isinstance(body.get("from"), str):
                found.add(body["from"])
            _collect_reads(body.get("pipeline"), found)
        elif name == "$unionWith":
            target = body if isinstance(body, str) else body.get("coll") if isinstance(body, Mapping) else None
            if isinstance(target, str):
                found.add(target)
            if isinstance(body, Mapping):
                _collect_reads(body.get("pipeline"), found)
        elif name == "$facet" and isinstance(body, Mapping):
            for inner in body.values():
                _collect_reads(inner, found)


def _renamed_fields(body: Any) -> dict[str, str] | None:
    """``{"$arrayToObject": [[{"k": 이름, "v": "$필드"}, ...]]}``(값은 ``{"$ifNull": ["$필드", null]}``이어도 된다)의 필드 → 이름.
    그 꼴이 아니면 None."""
    pairs = body.get("$arrayToObject") if isinstance(body, Mapping) and len(body) == 1 else None
    if not (isinstance(pairs, list) and len(pairs) == 1 and isinstance(pairs[0], list)):
        return None
    renamed: dict[str, str] = {}
    for pair in pairs[0]:
        if not (isinstance(pair, Mapping) and isinstance(pair.get("k"), str)):
            return None
        value = pair.get("v")
        if isinstance(value, Mapping) and isinstance(value.get("$ifNull"), list) and value["$ifNull"][1:] == [None]:
            value = value["$ifNull"][0]
        if field_path(value) is None:
            return None
        renamed[value[1:]] = pair["k"]
    return renamed


def row_limit(pipeline: Sequence[Mapping[str, Any]]) -> int | None:
    """맨 바깥 마지막 ``$limit``(요청한 행 수), 없으면 None."""
    for stage in reversed(pipeline):
        name, body = next(iter(stage.items()))
        if name == "$limit" and isinstance(body, int) and not isinstance(body, bool):
            return body
        if name in {"$group", "$unwind", "$lookup", "$unionWith", "$facet"}:
            return None
    return None


# ---- 보조 함수 ------------------------------------------------------------------------------------


_OPERATORS = {"$eq": "EQ", "$ne": "NE", "$gt": "GT", "$gte": "GTE", "$lt": "LT", "$lte": "LTE", "$in": "IN", "$nin": "NIN",
              "$regex": "REGEX", "$exists": "EXISTS"}


def _conditions(body: Any) -> tuple[list[Condition], int]:
    """``$match`` 본문의 필드 비교(``$and``로 이은 것까지). 풀지 못한 조건(``$expr``, ``$or`` 등)은 개수로만."""
    found: list[Condition] = []
    other = 0
    if not isinstance(body, Mapping):
        return found, 1
    for key, value in body.items():
        if key == "$and" and isinstance(value, list):
            for item in value:
                inner, more = _conditions(item)
                found.extend(inner)
                other += more
            continue
        if key.startswith("$"):
            other += 1
            continue
        if isinstance(value, Mapping) and value and all(str(name).startswith("$") for name in value):
            for operator, operand in value.items():
                code = _OPERATORS.get(operator)
                if code is None:
                    other += 1
                    continue
                values = tuple(operand) if isinstance(operand, list) else (operand,)
                found.append(Condition(str(key), code, values))
        else:
            found.append(Condition(str(key), "EQ", (value,)))
    return found, other


def _resolved(path: str, aliases: Mapping[str, tuple[str, ...]]) -> tuple[str, ...]:
    """앞 단계가 만든 이름이면 그 이름이 가리키는 원본 경로들, 아니면 그 경로."""
    head = path.split(".", 1)[0]
    if path in aliases:
        return aliases[path]
    if head in aliases and len(aliases[head]) == 1:
        rest = path[len(head):]
        return (aliases[head][0] + rest,)
    return (path,)


def _group_keys(key: Any, aliases: Mapping[str, tuple[str, ...]]) -> tuple[list[str], list[str]]:
    """묶음 키의 이름들(보이는 쪽)과 원본 경로들."""
    if key is None or isinstance(key, (int, float, bool)):
        return [], []
    if isinstance(key, str):
        paths = [ref for path in field_paths(key) for ref in _resolved(path, aliases)]
        return [paths[0]] if paths else [], paths
    if isinstance(key, Mapping):
        names = [str(name) for name in key]
        paths = [ref for expression in key.values() for path in field_paths(expression) for ref in _resolved(path, aliases)]
        return names, paths
    return [], []


_FUNCTIONS = {"$sum": "SUM", "$avg": "AVG", "$min": "MIN", "$max": "MAX", "$count": "COUNT", "$first": "FIRST", "$last": "LAST",
              "$push": "PUSH", "$addToSet": "ADD_TO_SET", "$median": "MEDIAN", "$percentile": "PERCENTILE", "$stdDevPop": "STDDEV",
              "$stdDevSamp": "STDDEV", "$top": "TOP", "$bottom": "BOTTOM", "$topN": "TOP", "$bottomN": "BOTTOM"}


def _aggregate(output: str, expression: Any, aliases: Mapping[str, tuple[str, ...]]) -> Aggregate | None:
    if not isinstance(expression, Mapping) or len(expression) != 1:
        return None
    operator, argument = next(iter(expression.items()))
    function = _FUNCTIONS.get(operator)
    if function is None:
        return None
    paths = tuple(dict.fromkeys(ref for path in field_paths(argument) for ref in _resolved(path, aliases)))
    constant = function == "SUM" and isinstance(argument, (int, float)) and not isinstance(argument, bool)
    if constant and argument == 1:
        function = "COUNT"
    text = json.dumps(argument, ensure_ascii=False, default=str)
    return Aggregate(output, function, paths, text[:200], constant)


def _counts(aggregate: Aggregate, value: int | None) -> bool:
    """필드의 값이 아니라 행을 세는 집계인지: 건수, 상수의 합, 조건에 맞으면 상수를 더하는 합. ``value``는 집계하는 식의 마디다."""
    return aggregate.function == "COUNT" or aggregate.constant or (aggregate.function == "SUM" and bool(aggregate.paths) and value is None)


def _counts_elements(aggregate: Aggregate, unwound: str, group_paths: Sequence[str], joined: Mapping[str, tuple[str, ...]]) -> bool:
    """펼친 배열 때문에 문서 대신 원소를 센 집계인지. 세는 조건이 원소를 가리키거나, 묶음 키가 ``_id``거나 펼친 원소에서 나왔으면
    (원소의 필드, 원소로 붙인 컬렉션의 필드) 원소를 세는 것이 맞다(상품별 주문 줄 수)."""
    if any(within(path, unwound) for path in aggregate.paths):
        return False
    return "_id" not in group_paths and not any(within(found, unwound) for path in group_paths for found in _lineage(path, joined))


def _repeated_values(aggregate: Aggregate, values: ValueParts, value: int | None, unwound: str, group_paths: Sequence[str]) -> tuple[str, ...]:
    """펼친 배열 때문에 원소 수만큼 되풀이해 들어간 문서 단위 값의 경로들(없으면 빈 튜플).

    - 합(SUM): 더하는 항이나 갈래 중 펼친 배열 밖의 값이 되풀이된다. 원래 문서의 ``_id``로 다시 묶어도 한 묶음 안에 같은 값이 원소
      수만큼 있으므로 마찬가지다(하나를 고르는 ``$first``라야 사라진다).
    - 평균(AVG): 문서 단위 값이면 원소가 많은 문서가 더 무겁다. ``_id``로 묶으면 같은 값의 평균이라 그대로다. 조건으로 0·1을
      평균한 비율도 그 조건이 문서 단위면 같다."""
    if aggregate.function not in {"SUM", "AVG"} or (aggregate.function == "AVG" and "_id" in group_paths):
        return ()
    if value is None:
        return () if any(within(path, unwound) for path in aggregate.paths) else aggregate.paths
    return values.outside(value, unwound)


def _join_keys(lookup: Mapping[str, Any]) -> list[Any]:
    """``$lookup``이 상대 문서를 고르는 데 실제로 쓴 바깥 값들: ``localField``와, 안쪽 ``$match``의 ``$expr``에서 상대 필드와 같다고 견준
    (``$eq``, ``$in``) ``let`` 변수의 식. ``let``에 적기만 하고 견주지 않은 값은 잇는 값이 아니다."""
    keys: list[Any] = [f"${lookup['localField']}"] if isinstance(lookup.get("localField"), str) else []
    given = lookup.get("let")
    if not isinstance(given, Mapping):
        return keys
    tests = [stage["$match"].get("$expr") for stage in lookup.get("pipeline") or []
             if isinstance(stage, Mapping) and isinstance(stage.get("$match"), Mapping)]
    while tests:
        test = tests.pop()
        name, body = next(iter(test.items())) if isinstance(test, Mapping) and len(test) == 1 else ("", None)
        if name == "$and" and isinstance(body, list):
            tests.extend(body)
        elif name in {"$eq", "$in"} and isinstance(body, list) and len(body) == 2:
            for outer, inner in (body, body[::-1]):
                name = variable(converted(outer))
                if name in given and field_path(converted(inner)) is not None:
                    keys.append(given[name])
    return keys


def _lineage(path: str, joined: Mapping[str, tuple[str, ...]]) -> tuple[str, ...]:
    """경로와, 그 경로가 ``$lookup``이 붙인 것이면 붙일 때 쓴 경로들."""
    return (path, *(source for name, sources in joined.items() if within(path, name) for source in sources))


def _self_divisions(body: Any) -> list[str]:
    """같은 식을 같은 식으로 나눈 곳(``{"$divide": [X, X]}``): 언제나 1이다."""
    found: list[str] = []
    if isinstance(body, Mapping):
        for key, inner in body.items():
            if key == "$divide" and isinstance(inner, list) and len(inner) == 2 and _same(inner[0], inner[1]):
                found.append(json.dumps(inner[0], ensure_ascii=False, default=str)[:120])
            found.extend(_self_divisions(inner))
    elif isinstance(body, list):
        for inner in body:
            found.extend(_self_divisions(inner))
    return found


def _same(first: Any, second: Any) -> bool:
    return json.dumps(first, sort_keys=True, default=str) == json.dumps(second, sort_keys=True, default=str) and not isinstance(first, (int, float))
