"""메모 정의(확인된 소스 조건, 지표)를 MongoDB 집계 식으로 옮긴다.

정의는 모든 엔진에서 같은 뜻인 공통 SQL 문법으로 저장된다(``note_definitions.portable_problem``). 필드 경로는 점으로 쓴다
(``customer.region``, 따옴표 안의 ``"items.price"``도 같다). 그 문법을 같은 뜻의 MongoDB 식으로 바꾼다:
- 조건(``condition_match``): SQL의 세 값 논리(참·거짓·모름)를 지킨다. 결과 식은 SQL에서 참인 문서에서만 참이다. 비교는 양쪽 값이
  있을 때만 참·거짓이고, NOT은 "거짓"을 뜻한다(값이 없어 모름인 문서는 NOT으로도 남지 않는다). MongoDB는 타입이 다른 값도
  BSON 타입 순서로 견주지만 SQL 정의는 같은 타입끼리만 견주므로, 타입이 다르면 모름이다(숫자 타입끼리는 같은 타입).
  날짜 필드와 견주는 글자 날짜(``'2025-01-01'``)는 사용자 시간대의 그 시각으로 읽는다(SQL 엔진이 날짜로 바꿔 읽는 것과 같다).
- 지표(``metric_stages``): 부분마다 ``$group`` 누산기 하나, 부분을 잇는 식(formula)은 묶은 바로 뒤의 ``$addFields`` 하나.
  대상 행(rows)은 그 부분만 세는 조건, 한 건의 기준(unit)은 중복 없이 센다. 배열 안 필드는 펼친 행에서든 펼치지 않은 문서에서든
  원소마다 한 번 읽고, 문서를 세는 부분은 펼친 행에서도 문서마다 한 번 센다(``_part``). 나눗셈은 분모가 0이거나 없으면 없음이다(SQL 정의와 같다).
옮길 수 없는 식은 ValueError(모델에게 보내는 이유)다. 이 모듈은 데이터를 읽지 않는다.
"""

from __future__ import annotations

import copy
import datetime
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Collection, Mapping, Sequence

from mongo_elements import arrays_of, per_element
from mongo_expressions import field_paths, is_field_path, within
from mongo_outputs import DocumentTrace

_COMPARISONS = {"EQ": "$eq", "NEQ": "$ne", "GT": "$gt", "GTE": "$gte", "LT": "$lt", "LTE": "$lte"}
_OPPOSITE = {"$eq": "$ne", "$ne": "$eq", "$gt": "$lte", "$gte": "$lt", "$lt": "$gte", "$lte": "$gt"}


def condition_match(conditions: Sequence[str]) -> dict[str, Any]:
    """조건들(모두 참이어야 남는다)의 ``$match`` 단계."""
    expressions = [_truth(_tree(text), False) for text in conditions]
    return {"$match": {"$expr": expressions[0] if len(expressions) == 1 else {"$and": expressions}}}


def condition_paths(text: str) -> set[str]:
    """조건이 읽는 필드 경로들(점 표기). 읽을 수 없는 조건이면 빈 집합이다(넣을 때 ``condition_match``가 이유를 밝혀 거부한다)."""
    from sqlglot import exp

    try:
        tree = _tree(text)
    except ValueError:
        return set()
    return {".".join(part.name for part in column.parts) for column in tree.find_all(exp.Column)}


def metric_stages(metric: Mapping[str, Any], output: str, prefix: str, at: "Rows | None" = None) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """지표 하나를 ``$group``의 출력 ``output``으로 계산하는 (누산기들, 묶은 뒤 ``output``의 식, 지울 보조 필드 이름).
    ``prefix``는 이 지표의 보조 필드 이름 앞부분이다(같은 집계의 다른 지표와 겹치지 않게). ``at``은 그 ``$group``이 읽는 행이다."""
    parts = metric.get("parts")
    if not isinstance(parts, list) or not parts:
        raise ValueError(f"Metric '{metric.get('name')}' is stored only as a formula; compute it in the pipeline from the note's words.")
    accumulators: dict[str, Any] = {}
    references: dict[str, Any] = {}
    for index, part in enumerate(parts):
        name = f"{prefix}_{index}"
        written, reference = _part(part, name, at or Rows())
        accumulators.update(written)
        references[str(part["name"]).lower()] = reference
    return accumulators, _formula(str(metric.get("formula") or ""), parts, references), list(accumulators)


# ---- 조건 ---------------------------------------------------------------------------------------


def _tree(text: str) -> Any:
    import sqlglot

    try:
        return sqlglot.parse_one(text)
    except Exception as error:  # noqa: BLE001 - 어떤 parse 실패든 옮길 수 없는 식이다
        raise ValueError(f"The definition {text[:80]!r} does not parse.") from error


def _truth(node: Any, negated: bool) -> Any:
    """``node``가 SQL에서 참인(``negated``면 거짓인) 문서에서만 참인 식."""
    from sqlglot import exp

    if isinstance(node, exp.Paren):
        return _truth(node.this, negated)
    if isinstance(node, exp.Not):
        return _truth(node.this, not negated)
    if isinstance(node, (exp.And, exp.Or)):
        joined = "$and" if isinstance(node, exp.And) != negated else "$or"
        return {joined: [_truth(node.this, negated), _truth(node.expression, negated)]}
    name = type(node).__name__.upper()
    if name in _COMPARISONS:
        operator = _COMPARISONS[name]
        left, right = _value(node.this), _value(node.expression)
        same, left, right = _aligned(left, right)
        return _known([left, right], {(_OPPOSITE[operator] if negated else operator): [left, right]}, same)
    if isinstance(node, exp.Is):
        value = _value(node.this)
        if isinstance(node.expression, exp.Null):
            return {("$ne" if negated else "$eq"): [{"$ifNull": [value, None]}, None]}
        if isinstance(node.expression, exp.Boolean):
            # IS TRUE / IS FALSE는 모름이 없다.
            return {("$ne" if negated else "$eq"): [value, node.expression.this]}
        raise ValueError(f"IS {node.expression.sql()} cannot be written as a MongoDB condition.")
    if isinstance(node, exp.In):
        if node.args.get("query") is not None or node.args.get("unnest") is not None:
            raise ValueError("IN takes a list of values in a definition.")
        value = _value(node.this)
        items = [_value(item) for item in node.expressions]
        if any(item is None for item in items):
            # 목록에 NULL이 있으면 NOT IN은 언제나 모름이다.
            if negated:
                return False
            items = [item for item in items if item is not None]
        found = {"$in": [value, items]}
        return _known([value], {"$not": [found]} if negated else found)
    if isinstance(node, exp.Between):
        value, low, high = _value(node.this), _value(node.args["low"]), _value(node.args["high"])
        same_low, low_value, low = _aligned(value, low)
        same_high, high_value, high = _aligned(value, high)
        inside = {"$and": [{"$gte": [low_value, low]}, {"$lte": [high_value, high]}]}
        outside = {"$or": [{"$lt": [low_value, low]}, {"$gt": [high_value, high]}]}
        return _known([value, low, high], outside if negated else inside, [*same_low, *same_high])
    if isinstance(node, exp.Like):
        pattern = node.expression
        if not (isinstance(pattern, exp.Literal) and pattern.is_string) or node.args.get("escape") is not None:
            raise ValueError("LIKE takes a text pattern in a definition.")
        value = _value(node.this)
        matched = {"$regexMatch": {"input": value, "regex": _like_regex(pattern.this), "options": "s"}}
        # 글자가 아닌 값에 $regexMatch는 오류다: 글자일 때만 맞춰 본다(그 밖은 모름).
        return {"$cond": [{"$eq": [{"$type": value}, "string"]}, {"$not": [matched]} if negated else matched, False]}
    if isinstance(node, exp.Boolean):
        return node.this != negated
    if isinstance(node, exp.Null):
        return False
    if isinstance(node, exp.Column):
        return {"$eq": [_value(node), not negated]}
    raise ValueError(f"{type(node).__name__} cannot be written as a MongoDB condition.")


def _field(path: str) -> str:
    """필드 이름 그대로의 참조. 이름은 식이 아니므로 SQL로 읽지 않는다(``unit-price``는 뺄셈이 아니다)."""
    if not is_field_path(path):
        raise ValueError(f"'{path}' is not a field path AIDA can read.")
    return f"${path}"


def _value(node: Any) -> Any:
    """값 식. 필드는 ``$경로``, 글자는 ``$literal``(``$``로 시작하는 글자가 경로로 읽히지 않게)."""
    from sqlglot import exp

    if isinstance(node, exp.Paren):
        return _value(node.this)
    if isinstance(node, exp.Column):
        return _field(".".join(part.name for part in node.parts))
    if isinstance(node, exp.Literal):
        if node.is_string:
            return {"$literal": node.this}
        number = Decimal(node.this)
        return int(number) if number == number.to_integral_value() else float(number)
    if isinstance(node, exp.Boolean):
        return node.this
    if isinstance(node, exp.Null):
        return None
    if isinstance(node, exp.Neg):
        return {"$subtract": [0, _value(node.this)]}
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul)):
        operator = {exp.Add: "$add", exp.Sub: "$subtract", exp.Mul: "$multiply"}[type(node)]
        return {operator: [_value(node.this), _value(node.expression)]}
    if isinstance(node, exp.Div):
        return _divided(_value(node.this), _value(node.expression))
    if isinstance(node, (exp.Lower, exp.Upper)):
        inner = _value(node.this)
        # $toLower는 없는 값을 빈 글자로 만든다. SQL처럼 없음으로 둔다.
        return {"$cond": [_missing(inner), None, {"$toLower" if isinstance(node, exp.Lower) else "$toUpper": inner}]}
    if isinstance(node, exp.Coalesce):
        values = [_value(node.this), *(_value(item) for item in node.expressions)]
        return values[0] if len(values) == 1 else {"$ifNull": values}
    raise ValueError(f"{type(node).__name__} cannot be written as a MongoDB value.")


def _constant(value: Any) -> bool:
    return not (isinstance(value, str) or (isinstance(value, dict) and "$literal" not in value))


def _kind(value: Any) -> Any:
    """비교에서 같은 타입으로 보는 묶음(숫자 타입은 하나)."""
    return {"$cond": [{"$isNumber": value}, "number", {"$type": value}]}


def _aligned(left: Any, right: Any) -> tuple[list[Any], Any, Any]:
    """두 값을 SQL처럼 같은 타입끼리 견주게 하는 (조건들, 왼쪽, 오른쪽). 조건이 거짓이면 그 비교는 모름이다.
    글자 상수는 날짜 필드와 견줄 때 날짜로 읽는다(읽을 수 있는 ISO 날짜일 때)."""
    if _constant(left) and _constant(right):
        return [], left, right
    if _constant(left):
        same, right, left = _aligned(right, left)
        return same, left, right
    if not _constant(right):
        return [{"$eq": [_kind(left), _kind(right)]}], left, right
    if isinstance(right, bool):
        return [{"$eq": [{"$type": left}, "bool"]}], left, right
    if isinstance(right, (int, float)):
        return [{"$isNumber": left}], left, right
    if isinstance(right, dict) and isinstance(right.get("$literal"), str):
        moment = _local_moment(right["$literal"])
        if moment is None:
            return [{"$eq": [{"$type": left}, "string"]}], left, right
        as_date = {"$dateFromString": {"dateString": moment}}
        return ([{"$in": [{"$type": left}, ["string", "date"]]}], left,
                {"$cond": [{"$eq": [{"$type": left}, "date"]}, as_date, right]})
    return [], left, right


def _local_moment(text: str) -> str | None:
    """ISO 날짜·시각 글자를 사용자 시간대의 시각(오프셋을 붙인 ISO 글자)으로. 날짜가 아니면 None."""
    from user_time import user_zone, with_zone

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)?(?:Z|[+-]\d{2}:\d{2})?", text.strip()):
        return None
    try:
        moment = datetime.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        # 설정이 없으면 PC 시간대다(``mongo_periods``의 기간과 같은 달력).
        moment = with_zone(moment, user_zone())
    return moment.isoformat(timespec="milliseconds")


def _missing(value: Any) -> dict[str, Any]:
    return {"$eq": [{"$ifNull": [value, None]}, None]}


def _known(values: Sequence[Any], expression: Any, same: Sequence[Any] = ()) -> Any:
    """값이 모두 있고 ``same``(같은 타입 조건)이 참일 때만 ``expression``(SQL 비교는 없는 값과 견주면 모름이다). 상수는 확인하지 않는다."""
    checks = [*({"$ne": [{"$ifNull": [value, None]}, None]} for value in values if not _constant(value)), *same]
    return {"$and": [*checks, expression]} if checks else expression


def _divided(numerator: Any, denominator: Any) -> dict[str, Any]:
    return {"$cond": [{"$in": [{"$ifNull": [denominator, 0]}, [0]]}, None, {"$divide": [numerator, denominator]}]}


def _like_regex(pattern: str) -> str:
    translated = "".join(".*" if char == "%" else "." if char == "_" else re.escape(char) for char in pattern)
    return f"^{translated}$"


# ---- 지표 ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rows:
    """``$group``이 읽는 행: 그 컬렉션의 배열 경로들(``arrays``), 앞에서 제자리에 펼쳐 행마다 원소 하나가 된 배열들(``opened``), 그중 원소로
    고르거나 묶지 않아 펼칠 까닭이 없던 것(``idle``: 원소가 없는 문서만 빠진다)."""

    arrays: Collection[str] = ()
    opened: Collection[str] = ()
    idle: Collection[str] = ()


def _part(part: Mapping[str, Any], name: str, at: Rows) -> tuple[dict[str, Any], Any]:
    """부분 하나의 (누산기들, 묶은 뒤 그 값을 읽는 식).

    값 하나의 단위는 값 필드가 든 가장 안쪽 배열의 원소이고(배열 밖이면 문서), 값 필드가 없는 COUNT는 대상 행 조건의 단위다.
    펼치지 않은 배열은 문서 안에서 원소마다 읽는다. 그 단위보다 안쪽 배열에 건 조건은 맞는 원소가 하나라도 있는지다."""
    rows = part.get("rows")
    selected = _truth(_tree(rows), False) if isinstance(rows, str) and rows.strip() else None
    function, column, unit = str(part.get("function")), part.get("column"), list(part.get("unit") or [])
    value = _field(column) if isinstance(column, str) and column else None
    distinct = function == "COUNT" and bool(unit)
    if value is None and function != "COUNT":
        raise ValueError(f"Part {part.get('name')} needs a field.")
    try:
        chosen_in = arrays_of(condition_paths(rows) if selected is not None else (), at.arrays)
        counted_in = arrays_of(unit if distinct else [column] if value is not None else field_paths(selected), at.arrays)
        arrays_of([*chosen_in, *counted_in], at.arrays)
    except ValueError as error:
        raise ValueError(f"Part {part.get('name')} cannot be computed: {error}.") from error
    skipped = next((outer for array in at.opened for outer in at.arrays if within(array, outer) and outer not in at.opened), None)
    if skipped is not None:
        raise ValueError(f"an earlier $unwind opened an array inside '{skipped}' without unwinding '{skipped}' first: $unwind '{skipped}' before it.")
    closed = [array for array in counted_in if array not in at.opened]
    inner = [array for array in chosen_in if array not in at.opened and array not in counted_in]
    if selected is not None and inner:
        selected = {"$anyElementTrue": [per_element(inner, selected)]}
    if function == "COUNT" and not counted_in and at.idle:
        raise ValueError(f"Part {part.get('name')} counts documents, but the $unwind of '{at.idle[0]}' drops those without elements: leave "
                         f"'{at.idle[0]}' as stored; AIDA reads its elements by itself.")
    if distinct:
        if closed:
            raise ValueError(f"Part {part.get('name')} counts distinct {', '.join(unit)} inside the array '{closed[0]}': $unwind '{closed[0]}' before "
                             "this $group, so each row is one element.")
        return _distinct([_field(field) for field in unit], selected, name)
    include = [*([selected] if selected is not None else []), *([_known([value], True)] if value is not None else [])]
    repeated = [array for array in at.opened if array not in counted_in]
    if function == "COUNT" and repeated:
        if counted_in:
            raise ValueError(f"Part {part.get('name')} counts elements of '{counted_in[-1]}', which the $unwind of '{repeated[-1]}' repeats: "
                             f"do not unwind '{repeated[-1]}' before this $group.")
        # 원소마다 한 행이 된 문서는 한 번만 센다.
        return _distinct(["$_id"], {"$and": include} if include else None, name)
    if function == "COUNT":
        counted: Any = {"$cond": [{"$and": include}, 1, 0]} if include else 1
        return {name: {"$sum": {"$sum": per_element(closed, counted)} if closed else counted}}, f"${name}"
    operator = {"SUM": "$sum", "AVG": "$avg", "MIN": "$min", "MAX": "$max"}.get(function)
    if operator is None:
        raise ValueError(f"Part {part.get('name')}: {function} cannot be written as a MongoDB accumulator.")
    # 대상 행이 아닌 행은 합계에 0, 평균·최솟값·최댓값에는 없음(그 누산기가 건너뛴다).
    taken: Any = value if selected is None else {"$cond": [selected, value, 0 if function == "SUM" else None]}
    if not closed:
        return {name: {operator: taken}}, f"${name}"
    listed = per_element(closed, taken)
    if function != "AVG":
        return {name: {operator: {operator: listed}}}, f"${name}"
    # 문서마다의 평균을 다시 평균하면 원소가 적은 문서가 무거워진다: 합과 개수를 따로 모은다.
    numbers = {"$filter": {"input": listed, "as": "aida_v", "cond": {"$isNumber": "$$aida_v"}}}
    return {name: {"$sum": {"$sum": listed}}, f"{name}_n": {"$sum": {"$size": numbers}}}, _divided(f"${name}", f"${name}_n")


def _distinct(keys: Sequence[str], selected: Any, name: str) -> tuple[dict[str, Any], Any]:
    # 한 칸 기준은 값이 없는 행을 세지 않는다(COUNT DISTINCT). 여러 칸 기준은 없음도 한 값이다(note_definitions._key_component).
    include = [*([selected] if selected is not None else []), *([_known(keys, True)] if len(keys) == 1 else [])]
    key = keys[0] if len(keys) == 1 else list(keys)
    return {name: {"$addToSet": {"$cond": [{"$and": include}, key, "$$REMOVE"]} if include else key}}, {"$size": f"${name}"}


def _formula(formula: str, parts: Sequence[Mapping[str, Any]], references: Mapping[str, Any]) -> Any:
    """부분 이름·숫자·사칙연산의 식(``note_definitions._compiled``와 같은 문법)을 묶은 뒤의 식으로."""
    import sqlglot
    from sqlglot import exp

    if not formula:
        if len(parts) != 1:
            raise ValueError("The metric has no formula.")
        return references[str(parts[0]["name"]).lower()]
    internal = {f"aida_part_{index}": str(part["name"]).lower() for index, part in enumerate(parts)}
    text = formula
    for key, name in sorted(internal.items(), key=lambda item: -len(item[1])):
        text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", key, text, flags=re.IGNORECASE)
    try:
        tree = sqlglot.parse_one(text)
    except Exception as error:  # noqa: BLE001
        raise ValueError("The metric's formula does not parse.") from error

    def walk(node: Any) -> Any:
        if isinstance(node, exp.Paren):
            return walk(node.this)
        if isinstance(node, exp.Column) and not node.table and node.name.lower() in internal:
            return references[internal[node.name.lower()]]
        if isinstance(node, exp.Literal) and not node.is_string:
            return _value(node)
        if isinstance(node, exp.Neg):
            return {"$subtract": [0, walk(node.this)]}
        if isinstance(node, (exp.Add, exp.Sub, exp.Mul)):
            operator = {exp.Add: "$add", exp.Sub: "$subtract", exp.Mul: "$multiply"}[type(node)]
            return {operator: [walk(node.this), walk(node.expression)]}
        if isinstance(node, exp.Div):
            return _divided(walk(node.this), walk(node.expression))
        raise ValueError("A metric's formula may use only its part names, numbers, + - * / and parentheses.")
    return walk(tree)


# ---- 집계에 넣기 ----------------------------------------------------------------------------------

METRIC_PLACEHOLDER = "$aidaMetric"


def with_conditions(pipeline: Sequence[Mapping[str, Any]], start: str, wanted: Mapping[str, Sequence[str]]) -> list[dict[str, Any]]:
    """컬렉션을 읽는 모든 자리에 그 컬렉션의 자동 적용 조건(``wanted``: 컬렉션 → 조건들)을 넣은 집계.
    시작 컬렉션은 맨 앞, ``$lookup``·``$unionWith``로 읽는 컬렉션은 그 안쪽 pipeline의 맨 앞이다(안쪽의 안쪽도 같다).
    ``$graphLookup``은 그 자리에 식 조건을 넣을 수 없으므로, 조건이 있는 컬렉션을 그렇게 읽으면 이유를 밝힌 ValueError다."""
    stages = _reads(pipeline, wanted)
    return [condition_match(wanted[start]), *stages] if wanted.get(start) else stages


def _reads(pipeline: Sequence[Mapping[str, Any]], wanted: Mapping[str, Sequence[str]]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for stage in pipeline:
        name, body = next(iter(stage.items()))
        if name in {"$lookup", "$unionWith"} and isinstance(body, (Mapping, str)):
            copied = {"coll": body} if isinstance(body, str) else dict(body)
            target = copied.get("from" if name == "$lookup" else "coll")
            inner = _reads(copied.get("pipeline") or [], wanted)
            if isinstance(target, str) and wanted.get(target):
                inner = [condition_match(wanted[target]), *inner]
            if inner != list(copied.get("pipeline") or []):
                copied["pipeline"] = inner
                stage = {name: copied}
        elif name == "$facet" and isinstance(body, Mapping):
            stage = {name: {key: _reads(inner, wanted) if isinstance(inner, list) else inner for key, inner in body.items()}}
        elif name == "$graphLookup" and isinstance(body, Mapping) and isinstance(body.get("from"), str) and wanted.get(body["from"]):
            raise ValueError(f"AIDA applies the confirmed conditions of '{body['from']}' where it is read, which $graphLookup cannot take; "
                             f"read '{body['from']}' with $lookup or $unionWith.")
        found.append(dict(stage))
    return found


def with_metrics(pipeline: Sequence[Mapping[str, Any]], start: str, metric_for: Callable[[str, str], Mapping[str, Any]],
                 arrays_in: Callable[[str], Collection[str]] = lambda _: ()) -> tuple[list[dict[str, Any]], list[tuple[str, Mapping[str, Any]]]]:
    """``$group`` 출력의 ``{"$aidaMetric": "<이름>"}``을 그 지표의 누산기와 묶은 뒤의 식으로 바꾼 집계와, 쓴 지표들(컬렉션, 지표).
    지표의 필드는 그 지표를 정의한 컬렉션의 문서에 있다. 그래서 단계마다 어느 컬렉션의 문서를 읽는지 따라간다: 집계 자체는 시작
    컬렉션, ``$unionWith``·``$lookup``의 안쪽 집계는 그것이 읽는 컬렉션이다(SQL에서 지표가 같은 질의 수준의 자기 테이블에 묶이는 것과 같다).
    행이 아직 그 컬렉션의 문서이고 지표가 읽는 필드가 저장된 그대로일 때만 쓴다(``mongo_outputs.DocumentTrace``).
    ``metric_for(컬렉션, 이름)``은 그 컬렉션의 지표 정의(없으면 ValueError), ``arrays_in(컬렉션)``은 그 컬렉션의 배열 경로들이다. 다른 자리의 지표 자리는 이유를 밝힌 ValueError다."""
    used: list[tuple[str, Mapping[str, Any]]] = []
    return _with_metrics(pipeline, start, metric_for, arrays_in, used), used


def _with_metrics(pipeline: Sequence[Mapping[str, Any]], collection: str, metric_for: Callable[[str, str], Mapping[str, Any]],
                  arrays_in: Callable[[str], Collection[str]], used: list[tuple[str, Mapping[str, Any]]], trace: DocumentTrace | None = None) -> list[dict[str, Any]]:
    """``trace``는 이미 지나온 단계의 문서다(``$facet``의 안쪽은 바깥 문서에서 이어진다)."""
    trace = copy.copy(trace) if trace is not None else DocumentTrace(collection)
    expanded: list[dict[str, Any]] = []
    for stage in pipeline:
        name, body = next(iter(stage.items()))
        if name == "$group" and isinstance(body, Mapping) and any(_is_metric(value) for value in body.values()):
            group: dict[str, Any] = {}
            finish: dict[str, Any] = {}
            helpers: list[str] = []
            for output, value in body.items():
                if output == "_id" or not _is_metric(value):
                    if _mentions_metric(value):
                        raise ValueError(_PLACEMENT)
                    group[output] = value
                    continue
                if trace.left_at is not None:
                    raise ValueError(f"After {trace.left_at} the documents are no longer those of {collection}, so its metric cannot be computed there: "
                                     f"compute it in a pipeline over {collection} before that stage.")
                metric = metric_for(collection, value[METRIC_PLACEHOLDER])
                chosen = [body.get("_id"), *(item["$match"] for item in expanded if "$match" in item)]
                rows = Rows(arrays_in(collection), trace.opened, [array for array in trace.opened if not _mentions_path(chosen, array)])
                try:
                    accumulators, expression, names = metric_stages(metric, output, f"aida_metric_{len(used)}", rows)
                except ValueError as error:
                    raise ValueError(f"Metric '{metric.get('name')}' of {collection}: {error}") from error
                changed = next((path for path in field_paths(accumulators) if not trace.holds(path)), None)
                if changed is not None:
                    raise ValueError(f"Metric '{metric['name']}' reads '{changed}' of the {collection} documents, but an earlier stage computed, replaced "
                                     f"or dropped that field: keep it as stored and write other values to another name.")
                copied = next((array for array in trace.opened_elsewhere if any(within(path, array) for path in field_paths(accumulators))), None)
                if copied is not None:
                    raise ValueError(f"Metric '{metric['name']}' reads the array '{copied}' of the {collection} documents, but an earlier $unwind repeats each "
                                     f"document once per element of a copy of it: $unwind '${copied}' itself, or leave it as stored.")
                used.append((collection, metric))
                group.update(accumulators)
                finish[output] = expression
                helpers.extend(names)
            expanded.extend([{"$group": group}, {"$addFields": finish}, {"$unset": helpers}])
            trace.pass_stage(stage)
            continue
        if name in {"$lookup", "$unionWith"} and isinstance(body, Mapping) and isinstance(body.get("pipeline"), list):
            source = str(body.get("from" if name == "$lookup" else "coll"))
            stage = {name: {**body, "pipeline": _with_metrics(body["pipeline"], source, metric_for, arrays_in, used)}}
        elif name == "$facet" and isinstance(body, Mapping):
            stage = {name: {key: _with_metrics(inner, collection, metric_for, arrays_in, used, trace) for key, inner in body.items()}}
        elif _mentions_metric(body):
            raise ValueError(_PLACEMENT)
        trace.pass_stage(stage)
        expanded.append(dict(stage))
    return expanded


_PLACEMENT = ('Write a defined metric only as one output of a $group in a pipeline over the collection that defines it: '
              '{"$group": {"_id": "$region", "net": {"$aidaMetric": "<name>"}}}.')


def _is_metric(value: Any) -> bool:
    return isinstance(value, Mapping) and len(value) == 1 and isinstance(value.get(METRIC_PLACEHOLDER), str)


def _mentions_path(value: Any, array: str) -> bool:
    """단계의 어디에서든(``$match``의 필드 이름이나 식의 ``$경로``) 그 배열의 원소를 읽는지."""
    if isinstance(value, Mapping):
        return any(within(str(key), array) or _mentions_path(inner, array) for key, inner in value.items())
    if isinstance(value, list):
        return any(_mentions_path(inner, array) for inner in value)
    return isinstance(value, str) and within(value.removeprefix("$"), array)


def _mentions_metric(value: Any) -> bool:
    if isinstance(value, Mapping):
        return METRIC_PLACEHOLDER in value or any(_mentions_metric(inner) for inner in value.values())
    if isinstance(value, list):
        return any(_mentions_metric(inner) for inner in value)
    return False
