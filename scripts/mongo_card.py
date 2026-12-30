"""대시보드 카드 편집기의 MongoDB 판: 사용자가 채운 정의(``metric_builder.MetricDefinition``)로 코드가 집계를 쓴다.

정의의 빈칸은 SQL 카드와 같다(시작 컬렉션, 날짜 조건, 조건, 값, 나눌 기준, 남길 개수, 차트). 컬렉션 사이 잇기는 아직 없다.
문서 구조 때문에 하나가 더 있다: 배열 안의 필드(``items.price``)를 쓰면 그 배열을 어떻게 읽을지(``arrays``) 사용자가 고른다.
- ``UNWIND``(펼치기): 원소 하나가 한 행이다. 원소 필드로 묶고 더할 수 있다. 합계·평균은 한 행의 단위(가장 안쪽으로 펼친 배열의
  원소)의 값만 받는다. 그보다 바깥의 값(문서 단위 값, 안쪽 배열도 펼쳤을 때 바깥 원소의 값)은 안쪽 원소 수만큼 반복되므로 거부한다
  (건수는 행 수다).
- ``SIZE``(개수): 배열을 원소 개수 하나로 읽는다. 배열 경로 자체가 숫자 필드가 되고, 그 안의 필드는 쓰지 않는다.
  값 목록(``tags: ["a", "b"]``처럼 원소가 값인 배열)은 배열 경로 자체를 아래 세 방법으로도 읽는다(원소가 그 경로의 값이다).
- ``ANY``(포함 여부): 조건만 쓴다. 원소 하나라도 조건에 맞으면 그 문서가 남는다(MongoDB의 기본 비교). 값·기준으로는 쓰지 않는다.
- ``FIRST``(첫 값): 원소 필드를 첫 원소의 값으로 읽는다(첫 원소를 정한 뒤 그 안의 경로를 읽는다).
배열 안의 배열(``items.parts.name``)은 담은 배열마다 읽는 법을 고른다. 바깥 배열은 펼치기만 된다(펼친 원소 안의 배열을 다시 고른다).
서로 담지 않는 두 배열을 함께 펼치면 원소끼리 모든 짝이 생겨 값이 짝 수만큼 반복되므로 거부한다.
그 뒤는 ``MongoPlanningModel.plan_written_pipeline``이 채팅 답과 같은 단계(기간 경계, 읽기 전용 검사)로 계획한다.
결과 컬럼 이름은 SQL 카드와 같다(``metric_builder.result_columns``). 그 이름은 점을 담을 수 있는데(``items.category``),
MongoDB는 단계 안의 점 이름을 하위 문서 경로로 읽는다. 그래서 묶은 뒤의 정렬·순위는 점 없는 내부 이름(``g0``·``v0``)으로 하고,
맨 끝 단계만 ``$replaceWith``와 ``$arrayToObject``로 결과 이름을 붙인다.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

from analysis_models import AnalysisError, AnalysisSource
from metric_builder import (
    ArrayHandling, BuilderChart, Expression, ExpressionOperator, FieldRef, FilterOperator, Measure, MeasureKind, MetricDefinition, RankDirection,
    TimeGrain, _exact_number, result_columns,
)
from user_time import user_zone

_NUMBER_TYPES = {"int", "long", "double", "decimal"}


@dataclass(frozen=True)
class _Field:
    """정의가 쓰는 필드 하나를 집계 안에서 읽는 방법: 경로(``$`` 없이), 읽는 단계(문서 단위면 펼치기 전), 타입 분류."""

    path: str
    element: bool
    kind: str


def document_kind(data_type: str) -> str:
    """``NUMBER``, ``TIME``, ``ARRAY``, ``OTHER``: 컬렉션 필드 타입(``mongo_structure``의 이름)의 분류."""
    lowered = (data_type or "").lower()
    if lowered == "date":
        return "TIME"
    if lowered in _NUMBER_TYPES:
        return "NUMBER"
    if lowered.startswith("array"):
        return "ARRAY"
    return "OTHER"


def _element_type(data_type: str) -> str | None:
    """``array<원소 타입>``의 원소 타입. 원소가 문서(``object``)·배열이거나 섞였거나 모르면 None(값 목록이 아니다)."""
    lowered = (data_type or "").lower()
    if not (lowered.startswith("array<") and lowered.endswith(">")):
        return None
    inner = lowered[len("array<"):-1]
    if inner in ("object", "unknown", "null") or inner.startswith(("array", "mixed(")):
        return None
    return inner


def arrays_of(source: AnalysisSource) -> dict[str, str]:
    """경로 → 그 경로를 담은 가장 안쪽 배열(표본 구조, 없으면 부모 필드의 배열 타입)."""
    from mongo_observation import _arrays

    return _arrays(source)


class _Writer:
    """정의 하나의 집계를 쓴다. 만들 때 정의가 컬렉션과 배열 선택에 맞는지 확인한다(맞지 않으면 이유를 밝힌 AnalysisError)."""

    def __init__(self, definition: MetricDefinition, source: AnalysisSource) -> None:
        if definition.joins:
            raise AnalysisError("Collections cannot be joined in a card yet.")
        self.definition = definition
        self.handling: dict[str, ArrayHandling] = dict(definition.arrays)
        self.types = {field.name: document_kind(field.data_type) for field in source.metadata.fields}
        # 표본 구조의 저장 타입 이름(소문자): 조건값을 그 타입의 값으로 바꾼다(_condition).
        self.data_types = {field.name: (field.data_type or "").lower() for field in source.metadata.fields}
        # 원소가 값인 배열(``array<string>`` 등)의 원소 분류. 원소가 문서이거나 섞였으면 없다.
        self.element_kinds = {field.name: document_kind(inner) for field in source.metadata.fields
                              if (inner := _element_type(field.data_type)) is not None}
        self.arrays = arrays_of(source)
        self.group_names, self.value_names = result_columns(definition)
        unknown = [path for path in self.handling if self.types.get(path) != "ARRAY"]
        if unknown:
            raise AnalysisError(f"'{unknown[0]}' is not an array of this collection.")
        self.added: dict[str, Any] = {}

    # ---- 필드 읽기 ---------------------------------------------------------------------------

    def enclosing(self, path: str) -> list[str]:
        """``path``를 담은 배열들(바깥부터). 배열 경로 자체는 넣지 않는다."""
        chain: list[str] = []
        current = self.arrays.get(path)
        while current and current not in chain and len(chain) < 8:
            chain.insert(0, current)
            current = self.arrays.get(current)
        return chain

    def _outer_unwound(self, path: str) -> bool:
        """``path``를 담은 배열 중 가장 안쪽을 뺀 바깥 배열은 모두 펼쳐야 한다(고르지 않았거나 다른 방법이면 이유를 밝혀 거부).
        바깥 배열이 있으면 True: 그 필드는 펼친 원소마다 읽는다."""
        chain = self.enclosing(path)
        inner = chain[-1] if chain and self.types.get(path) != "ARRAY" else None
        outers = [outer for outer in chain if outer != inner]
        for outer in outers:
            handling = self.handling.get(outer)
            if handling is None:
                raise AnalysisError(f"'{path}' is inside the array '{outer}': choose how to read '{outer}'.")
            if handling != ArrayHandling.UNWIND:
                raise AnalysisError(f"'{path}' is inside an array inside '{outer}': unwind '{outer}' to read the array inside it.")
        return bool(outers)

    def field(self, ref: FieldRef, role: str, filtering: bool = False) -> _Field:
        """정의의 필드를 읽는 방법. ``role``은 오류 문장의 역할 이름, ``filtering``이면 조건(포함 여부를 받는다)."""
        if ref.source_id != self.definition.source_id or ref.name not in self.types:
            raise AnalysisError(f"The {role} field is not in this collection.")
        read = self._read(ref, role, filtering)
        # 펼친 바깥 배열의 원소 안에서 읽는 값(첫 값·개수·포함 여부 포함)은 원소마다의 값이고, 펼친 뒤에 읽는다.
        return _Field(read.path, True, read.kind) if self._outer_unwound(ref.name) else read

    def _stored(self, ref: FieldRef, field: _Field) -> str:
        """조건값을 바꿀 저장 타입 이름: 숫자로 읽는 값(개수 포함)은 숫자, 값 목록 배열(``array<bool>`` 등)은 원소 타입."""
        if field.kind == "NUMBER":
            return "number"
        data_type = self.data_types.get(ref.name, "")
        return _element_type(data_type) or data_type

    def _read(self, ref: FieldRef, role: str, filtering: bool) -> _Field:
        kind = self.types[ref.name]
        if kind == "ARRAY":
            return self.array_itself(ref.name, role, filtering)
        array = self.arrays.get(ref.name)
        if array is None:
            return _Field(ref.name, False, kind)
        handling = self.handling.get(array)
        if handling is None:
            raise AnalysisError(f"'{ref.name}' is inside the array '{array}': choose how to read '{array}'.")
        if handling == ArrayHandling.UNWIND:
            return _Field(ref.name, True, kind)
        if handling == ArrayHandling.FIRST:
            name = "aida_first_" + ref.name.replace(".", "_")
            # 첫 원소를 먼저 정하고 그 안을 한 단계씩 읽는다("$items.parts.name"의 첫 값은 첫 원소에 그 경로가 없으면 뒤 원소의 값이다).
            value: Any = {"$arrayElemAt": [f"${array}", 0]}
            for part in ref.name[len(array) + 1:].split("."):
                value = {"$getField": {"field": {"$literal": part} if part.startswith("$") else part, "input": value}}
            self.added[name] = value
            return _Field(name, False, kind)
        if handling == ArrayHandling.ANY and filtering:
            return _Field(ref.name, False, kind)
        raise AnalysisError(f"'{ref.name}' is inside the array '{array}', which is read as "
                            f"{'its size' if handling == ArrayHandling.SIZE else 'whether it contains a value'}: "
                            f"{'use the array itself' if handling == ArrayHandling.SIZE else 'use it only in a condition'}.")

    def array_itself(self, path: str, role: str, filtering: bool) -> _Field:
        """배열 경로 자체를 읽는 방법. 개수(``SIZE``)는 어떤 배열이든 숫자 하나다. 값 목록(``array<string>`` 같은 원소가 값인 배열)은
        펼치기(원소 하나가 한 행), 첫 값, 포함 여부(조건만)로도 읽는다. 원소가 문서인 배열은 그 안의 필드를 쓴다."""
        handling = self.handling.get(path)
        if handling == ArrayHandling.SIZE:
            name = "aida_size_" + path.replace(".", "_")
            self.added[name] = {"$size": {"$ifNull": [f"${path}", []]}}
            return _Field(name, False, "NUMBER")
        element = self.element_kinds.get(path)
        if element is None:
            raise AnalysisError(f"Choose \"count of elements\" for the array '{path}' to use it as a {role}, "
                                f"or use a field inside it.")
        if handling is None:
            raise AnalysisError(f"Choose how to read the array '{path}'.")
        if handling == ArrayHandling.UNWIND:
            return _Field(path, True, element)
        if handling == ArrayHandling.FIRST:
            name = "aida_first_" + path.replace(".", "_")
            self.added[name] = {"$arrayElemAt": [f"${path}", 0]}
            return _Field(name, False, element)
        if filtering:
            return _Field(path, False, element)
        raise AnalysisError(f"The array '{path}' is read as whether it contains a value: use it only in a condition.")

    # ---- 단계 --------------------------------------------------------------------------------

    def pipeline(self) -> list[dict[str, Any]]:
        definition = self.definition
        before: list[dict[str, Any]] = []
        after: list[dict[str, Any]] = []
        if definition.period is not None:
            period = self.field(definition.period.field, "period", filtering=True)
            if period.kind != "TIME":
                raise AnalysisError("The period field must be a date field.")
            span = definition.period.relative or f"{definition.period.start}..{definition.period.end}"
            (after if period.element or period.path in self.added else before).append({"$match": {period.path: {"$aidaPeriod": span}}})
        for item in definition.filters:
            field = self.field(item.field, "condition", filtering=True)
            if field.kind == "TIME" and item.operator not in (FilterOperator.IS_NULL, FilterOperator.NOT_NULL):
                raise AnalysisError("Limit a date field with the period, not a condition.")
            if item.operator in (FilterOperator.GT, FilterOperator.GTE, FilterOperator.LT, FilterOperator.LTE) and field.kind != "NUMBER":
                raise AnalysisError("Greater or less than conditions need a number field.")
            condition = _condition(item.operator, item.values, field.kind, self._stored(item.field, field))
            (after if field.element or field.path in self.added else before).append({"$match": {field.path: condition}})
        unwound = self._unwound()
        group = self.group()
        stages = [*before]
        stages.extend({"$unwind": f"${array}"} for array in unwound)
        # 첫 값·개수는 펼친 뒤에 읽는다: 펼친 바깥 배열의 원소 안에 있는 배열이면 펼친 뒤에야 그 원소의 배열이다.
        if self.added:
            stages.append({"$addFields": dict(self.added)})
        stages.extend(after)
        stages.extend(group)
        return stages

    def _unwound(self) -> list[str]:
        """펼칠 배열(바깥부터). 서로 감싸지 않는 두 배열은 같이 펼치지 않는다(원소끼리 모든 짝이 생겨 값이 짝마다 되풀이된다).
        그래서 펼친 배열은 늘 한 사슬이고, 맨 끝이 한 행의 단위다."""
        unwound = sorted({array for array, handling in self.handling.items() if handling == ArrayHandling.UNWIND and self._used(array)},
                         key=lambda path: len(self.enclosing(path)))
        for index, first in enumerate(unwound):
            for second in unwound[index + 1:]:
                if first not in self.enclosing(second):
                    raise AnalysisError(f"Unwinding both '{first}' and '{second}' pairs every element of one with every element of the other, "
                                        f"so each value would repeat once per pair: unwind one of them and read the other another way.")
        return unwound

    def _used(self, array: str) -> bool:
        refs = [*(item.field for item in self.definition.filters), *(group.field for group in self.definition.groups)]
        if self.definition.period is not None:
            refs.append(self.definition.period.field)
        for measure in self.definition.measures:
            refs.extend(_measure_fields(measure))
        return any(ref.name == array or array in self.enclosing(ref.name) for ref in refs)

    def group(self) -> list[dict[str, Any]]:
        definition = self.definition
        accumulators: dict[str, Any] = {}
        # 내부 이름(점 없음) → 그 값. 기준은 g0.., 값은 v0..; 결과 이름은 맨 끝에서만 붙인다.
        internal: dict[str, Any] = {}
        for index, measure in enumerate(definition.measures):
            value = self.measure(measure, f"m{index}", accumulators)
            # $project의 숫자는 "포함"으로 읽히므로 상수 값은 literal로 둔다.
            internal[f"v{index}"] = {"$literal": value} if isinstance(value, (int, float)) else value
        key: dict[str, Any] = {}
        for index, group in enumerate(definition.groups):
            field = self.field(group.field, "group")
            if group.grain is not None:
                if field.kind != "TIME":
                    raise AnalysisError("Only a date field can be grouped by day, week, month, quarter or year.")
                trunc: dict[str, Any] = {"date": f"${field.path}", "unit": group.grain.value.lower(), "timezone": _offset()}
                if group.grain == TimeGrain.WEEK:
                    trunc["startOfWeek"] = "monday"
                key[f"g{index}"] = {"$dateTrunc": trunc}
            else:
                if field.kind == "TIME":
                    raise AnalysisError("Choose day, week, month, quarter or year to group a date field.")
                key[f"g{index}"] = f"${field.path}"
            internal[f"g{index}"] = f"$_id.g{index}"
        groups = [f"g{index}" for index in range(len(definition.groups))]
        stages: list[dict[str, Any]] = [{"$group": {"_id": key or None, **accumulators}},
                                        {"$project": {"_id": 0, **internal}}]
        stages.extend(self.ranking(groups))
        # 결과 이름을 붙인 결과 문서(점이 든 이름도 한 컬럼). 기준 먼저, 값 다음. 빈 값도 컬럼으로 남긴다.
        pairs = [*zip(self.group_names, groups), *((name, f"v{index}") for index, name in enumerate(self.value_names))]
        stages.append({"$replaceWith": {"$arrayToObject": [[{"k": name, "v": {"$ifNull": [f"${inner}", None]}} for name, inner in pairs]]}})
        return stages

    def ranking(self, groups: Sequence[str]) -> list[dict[str, Any]]:
        """묶은 결과의 정렬과 남길 개수(내부 이름 ``g*``·``v*``로). 묶지 않았으면 없다."""
        definition = self.definition
        if not definition.groups:
            return []
        stages: list[dict[str, Any]] = []
        rank = definition.rank
        by = f"v{rank.by if rank else 0}"
        direction = 1 if rank is not None and rank.direction == RankDirection.BOTTOM else -1
        # 빈 값은 맨 뒤(SQL 카드와 같다), 같은 값은 기준 순.
        ranked = [{"$addFields": {"aida_empty": {"$cond": [{"$eq": [{"$ifNull": [f"${by}", None]}, None]}, 1, 0]}}},
                  {"$sort": {"aida_empty": 1, by: direction, **{name: 1 for name in groups}}}]
        shown = {name: 1 for name in groups} if definition.groups[0].grain is not None else None
        if rank is None:
            stages.extend(ranked if shown is None else [{"$sort": shown}])
        elif rank.count is not None:
            stages.extend([*ranked, {"$limit": rank.count}])
            if shown is not None:
                stages.append({"$sort": shown})
        else:
            percent = float(rank.percent)  # type: ignore[arg-type]
            # 순번은 정렬과 같은 키(같은 값은 기준 순)로 센다. $documentNumber는 정렬 키를 하나만 받으므로 앞에서부터의 개수로 센다.
            stages.extend([*ranked,
                           {"$setWindowFields": {"sortBy": ranked[1]["$sort"], "output": {
                               "aida_position": {"$sum": 1, "window": {"documents": ["unbounded", "current"]}},
                               "aida_total": {"$count": {}, "window": {"documents": ["unbounded", "unbounded"]}}}}},
                           {"$match": {"$expr": {"$lt": [{"$multiply": [{"$subtract": ["$aida_position", 1]}, 100]},
                                                         {"$multiply": ["$aida_total", percent]}]}}},
                           {"$unset": ["aida_position", "aida_total"]}])
            if shown is not None:
                stages.append({"$sort": shown})
        return stages

    def measure(self, measure: Measure, key: str, accumulators: dict[str, Any]) -> Any:
        if measure.kind == MeasureKind.EXPRESSION:
            counter = [0]
            return self.expression(measure.expression, key, accumulators, counter)  # type: ignore[arg-type]
        return self.aggregate(measure.kind, measure.field, key, accumulators, False)

    def aggregate(self, kind: MeasureKind, ref: FieldRef | None, key: str, accumulators: dict[str, Any], inside: bool) -> Any:
        if kind == MeasureKind.COUNT and ref is None:
            accumulators[key] = {"$sum": 1}
            return f"${key}"
        field = self.field(ref, "value")  # type: ignore[arg-type]
        unwound = self._unwound()
        if kind in (MeasureKind.SUM, MeasureKind.AVG) and field.kind != "NUMBER":
            raise AnalysisError("A total or an average needs a number field.")
        if kind in (MeasureKind.MIN, MeasureKind.MAX) and (field.kind == "OTHER" or (inside and field.kind != "NUMBER")):
            raise AnalysisError("A minimum or a maximum needs a number field" + (" in a calculation." if inside else " or a date field."))
        if unwound and kind in (MeasureKind.SUM, MeasureKind.AVG) and not self._per_row(ref.name, unwound[-1]):  # type: ignore[union-attr]
            outer = next((array for array in reversed(self.enclosing(ref.name)) if array in unwound), None)  # type: ignore[union-attr]
            if outer is None:
                raise AnalysisError(f"'{ref.name}' is a value of the whole document, and the card unwinds an array: its total would count it once "  # type: ignore[union-attr]
                                    f"per element. Total a field inside the array, or read the array another way.")
            raise AnalysisError(f"'{ref.name}' is a value of each element of '{outer}', and the card also unwinds '{unwound[-1]}' inside it: "  # type: ignore[union-attr]
                                f"its total would count it once per element of '{unwound[-1]}'. Total a field inside '{unwound[-1]}', "
                                f"or read '{unwound[-1]}' another way.")
        path = f"${field.path}"
        if kind == MeasureKind.COUNT:
            accumulators[key] = {"$sum": {"$cond": [{"$eq": [{"$ifNull": [path, None]}, None]}, 0, 1]}}
            return f"${key}"
        if kind == MeasureKind.COUNT_DISTINCT:
            accumulators[key] = {"$addToSet": path}
            return {"$size": f"${key}"}
        accumulators[key] = {{MeasureKind.SUM: "$sum", MeasureKind.AVG: "$avg", MeasureKind.MIN: "$min", MeasureKind.MAX: "$max"}[kind]: path}
        return f"${key}"

    def _per_row(self, path: str, deepest: str) -> bool:
        """``path``의 값이 한 행(가장 안쪽으로 펼친 ``deepest``의 원소)마다 하나인지: 그 배열 자체(값 목록)이거나 그 원소 안의 필드."""
        return path == deepest or deepest in self.enclosing(path)

    def expression(self, node: Expression, key: str, accumulators: dict[str, Any], counter: list[int]) -> Any:
        if node.aggregate is not None:
            counter[0] += 1
            return self.aggregate(node.aggregate, node.field, f"{key}_{counter[0]}", accumulators, True)
        if node.number is not None:
            return _plain(node.number)
        left = self.expression(node.left, key, accumulators, counter)  # type: ignore[arg-type]
        right = self.expression(node.right, key, accumulators, counter)  # type: ignore[arg-type]
        if node.operator == ExpressionOperator.DIV:
            return {"$cond": [{"$in": [{"$ifNull": [right, 0]}, [0]]}, None, {"$divide": [left, right]}]}
        operator = {ExpressionOperator.ADD: "$add", ExpressionOperator.SUB: "$subtract", ExpressionOperator.MUL: "$multiply"}[node.operator]  # type: ignore[index]
        return {operator: [left, right]}


def written_pipeline(definition: MetricDefinition, source: AnalysisSource) -> list[dict[str, Any]]:
    """카드 정의의 집계(기간은 ``$aidaPeriod`` 자리 그대로). 정의가 맞지 않으면 이유를 밝힌 AnalysisError."""
    if definition.chart == BuilderChart.METRIC and definition.groups:
        raise AnalysisError("A number card shows one value; remove the grouping or choose another chart.")
    if definition.rank is not None and (not definition.groups or definition.rank.by >= len(definition.measures)):
        raise AnalysisError("Keeping the top or bottom rows needs a grouping and one of the card's values.")
    return _Writer(definition, source).pipeline()


def step_count_pipeline(definition: MetricDefinition, source: AnalysisSource) -> list[dict[str, Any]]:
    """단계마다 남는 수를 한 번에 세는 집계: 시작 컬렉션의 문서 수(``rows``), 조건 뒤의 행 수(``keptRows``, 펼쳤으면 원소 수),
    묶음 수(``groups``). 값은 보이지 않는다."""
    full = written_pipeline(definition, source)
    first_group = next(index for index, stage in enumerate(full) if "$group" in stage)
    facets: dict[str, list[dict[str, Any]]] = {"rows": [{"$count": "n"}]}
    if definition.filters or definition.period is not None:
        facets["keptRows"] = [*full[:first_group], {"$count": "n"}]
    if definition.groups:
        facets["groups"] = [*full[:first_group + 1], {"$count": "n"}]
    return [{"$facet": facets}, {"$replaceWith": {"$arrayToObject": [[{"k": name, "v": {"$ifNull": [{"$first": f"${name}.n"}, 0]}}
                                                                     for name in facets]]}}]


def _measure_fields(measure: Measure) -> list[FieldRef]:
    if measure.field is not None:
        return [measure.field]
    found: list[FieldRef] = []

    def walk(node: Expression | None) -> None:
        if node is None:
            return
        if node.field is not None:
            found.append(node.field)
        walk(node.left)
        walk(node.right)
    walk(measure.expression)
    return found


def _condition(operator: FilterOperator, values: Sequence[Any], kind: str, stored: str = "") -> Any:
    """조건 하나의 ``$match`` 값. 조건값(글자로 온다)은 필드의 저장 타입 값으로 바꾼다: 숫자, 참/거짓. 글자로 비교하면
    BSON의 숫자·boolean과 맞지 않아 0건이 된다. ObjectId는 카드 정의(JSON)에 값으로 담을 수 없어 값이 있는지만 본다."""
    if operator == FilterOperator.IS_NULL:
        return None
    if operator == FilterOperator.NOT_NULL:
        return {"$ne": None}
    if stored == "objectid":
        raise AnalysisError("An ID (ObjectId) field can only be checked for having a value in a card condition.")
    if kind == "NUMBER":
        converted: list[Any] = [_number(value) for value in values]
    elif stored == "bool":
        converted = [_boolean(value) for value in values]
    else:
        converted = [str(value) for value in values]
    mongo = {FilterOperator.EQ: "$eq", FilterOperator.NE: "$ne", FilterOperator.GT: "$gt", FilterOperator.GTE: "$gte",
             FilterOperator.LT: "$lt", FilterOperator.LTE: "$lte", FilterOperator.IN: "$in", FilterOperator.NOT_IN: "$nin"}[operator]
    return {mongo: converted if operator in (FilterOperator.IN, FilterOperator.NOT_IN) else converted[0]}


def _boolean(value: Any) -> bool:
    text = str(value).strip().lower()
    if text not in ("true", "false"):
        raise AnalysisError("A true/false field is compared with true or false.")
    return text == "true"


def _number(value: Any) -> int | float:
    exact = _exact_number(value) if isinstance(value, (str, int, float)) else None
    if exact is None:
        raise AnalysisError("A number field is compared with numbers.")
    return _plain(exact)


def _plain(number: Decimal) -> int | float:
    return int(number) if number == number.to_integral_value() else float(number)


def _offset() -> str:
    """사용자 시간대의 UTC offset 글("+09:00"): 묶는 날짜 경계가 현지 달력이 되게 한다."""
    # 기준 시간대 설정이 없으면 user_zone()은 None이고 now(None)은 시간대가 없다: astimezone으로 PC 시간대를 붙여 읽는다.
    offset = datetime.datetime.now().astimezone(user_zone()).utcoffset() or datetime.timedelta(0)
    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    return f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def step_counts(definition: MetricDefinition, sources: Mapping[str, AnalysisSource], now: datetime.datetime) -> dict[str, int] | None:
    """카드 편집기 미리 보기의 단계별 수(``metric_builder._step_counts``의 MongoDB 판). 세지 못하면 None."""
    from mongo_guard import check_pipeline
    from mongo_periods import expand
    from mongo_runner import connection_of
    from mongo_source import aggregate

    source = sources.get(definition.source_id)
    connection = connection_of(sources)
    if source is None or connection is None:
        return None
    try:
        written = step_count_pipeline(definition, source)
        pipeline = expand(written, str(source.table), now, lambda _collection, _path: "unknown", lambda _path: user_zone()).pipeline
        check_pipeline(pipeline, {str(source.table)})
        documents, _ = aggregate(*connection, str(source.table), pipeline, 1)
    except (AnalysisError, StopIteration):
        return None
    if len(documents) != 1:
        return None
    counts: dict[str, int] = {}
    for name, value in documents[0].items():
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        counts[str(name)] = value
    return counts
