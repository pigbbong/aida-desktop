"""대시보드 카드 편집기: 사용자가 빈칸을 채운 정의로 질의를 코드가 쓰고, 채팅 답과 같은 결정적 단계로 계획·실행한다.

정의(``MetricDefinition``)는 한 문장의 빈칸들이다: 시작 테이블, 이을 테이블(같은 DB 안에서 사용자가 고른 키로), 날짜 조건(상대 기간
또는 날짜 범위, 하나), 그 밖의 조건, 값 여러 개(건수·고유 개수·합계·평균·최솟값·최댓값 또는 이것들을 사칙연산으로 묶은 계산 값),
나눌 기준 여러 개(시간 컬럼은 일·주·월·분기·연 단위), 남길 개수(큰 쪽·작은 쪽에서 N개 또는 N%, 없으면 전부), 차트 종류.
모델은 부르지 않는다. AIDA는 테이블 사이 관계를 지어내지 않는다: 잇는 키는 사용자가 고른 것만 쓴다.

질의는 소스 엔진의 문법으로 sqlglot이 만들고(식별자는 따옴표로 감쌈, 값은 리터럴, 계산 값은 검사한 식 나무를 다시 쓴 것),
기간은 채팅 답과 같은 ``{{period:<field>:<기간>}}`` 자리로 쓴다. 그 뒤는 ``SqlPlanningModel.plan_written_query``가 모델 답과
같은 단계(기간 경계 계산과 상대 기간 템플릿, 확인된 조건, 현지 시각 읽기, 읽기 전용 검사)를 거쳐 계획으로 만든다. 그래서 같은
조건이면 채팅 결과와 숫자가 같고, 카드의 "갱신"은 다른 카드처럼 저장된 계획을 다시 실행한다(상대 기간은 갱신 시각으로).

wire 계약(camelCase, enum 대문자)은 ``tests/fixtures/contracts/metric-definition.json``이며 Rust ``contracts.rs``,
TS ``src/types``와 손으로 맞춘다. 2026-12-19 첫 모양(값 하나·``groupBy``·``limit``)은 Rust가 읽을 때 이 모양으로 옮긴다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Mapping, Sequence

from analysis_models import AnalysisError, AnalysisSource

MAX_JOINS = 3
MAX_JOIN_KEYS = 4
MAX_FILTERS = 20
MAX_FILTER_VALUES = 50
MAX_VALUE_CHARACTERS = 200
MAX_MEASURES = 8
MAX_GROUPS = 3
MAX_ARRAYS = 8
# 계산 값 식 나무의 마디 수·깊이(사칙연산 몇 단계와 집계 몇 개면 충분하다).
MAX_EXPRESSION_NODES = 40
MAX_EXPRESSION_DEPTH = 12
MAX_EXPRESSION_NAME = 60
# 남길 개수의 위쪽 끝(SQL LIMIT에 넣을 수 있는 정수). 결과 행 수 자체는 실행 경계가 정한다.
MAX_RANK_COUNT = 2_147_483_647
MAX_PERCENT_DECIMALS = 4
# 조건 수 값의 정수부·소수부 최대 자릿수(DECIMAL(38)의 자리 수). 지수 표기를 펼친 글자의 길이도 이것으로 묶인다.
MAX_NUMBER_DIGITS = 38
# 질의가 만드는 결과 컬럼 이름(별칭)의 최대 길이(UTF-8 바이트). PostgreSQL은 63바이트를 넘는 식별자를 잘라 다른 이름과
# 겹칠 수 있으므로, 지원 엔진 가운데 가장 짧은 이 길이에 맞춘다(SQL Server 128자, MySQL 256자, DuckDB·SQLite 제한 없음).
MAX_ALIAS_BYTES = 63
# 기간 자리를 만들 때 잠시 쓰는 함수 이름. 렌더링한 질의에서 ``{{period:...}}``로 바꾼다.
_PERIOD_SLOT = "aida_builder_period_slot"
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RELATIVE = re.compile(
    r"^(?:today|yesterday|this_week|last_week|this_month|last_month|this_year|last_year|last_(\d{1,4})_(hours|days|months))$")
_NUMERIC_TYPES = ("int", "numeric", "decimal", "double", "float", "real", "number", "money", "hugeint")
_TIME_TYPES = ("date", "time")


class MeasureKind(str, Enum):
    COUNT = "COUNT"
    COUNT_DISTINCT = "COUNT_DISTINCT"
    SUM = "SUM"
    AVG = "AVG"
    MIN = "MIN"
    MAX = "MAX"
    EXPRESSION = "EXPRESSION"


class TimeGrain(str, Enum):
    DAY = "DAY"
    WEEK = "WEEK"
    MONTH = "MONTH"
    QUARTER = "QUARTER"
    YEAR = "YEAR"


class FilterOperator(str, Enum):
    EQ = "EQ"
    NE = "NE"
    IN = "IN"
    NOT_IN = "NOT_IN"
    GT = "GT"
    GTE = "GTE"
    LT = "LT"
    LTE = "LTE"
    IS_NULL = "IS_NULL"
    NOT_NULL = "NOT_NULL"


class ExpressionOperator(str, Enum):
    ADD = "ADD"
    SUB = "SUB"
    MUL = "MUL"
    DIV = "DIV"


class ArrayHandling(str, Enum):
    """MongoDB 카드가 배열을 읽는 방법(mongo_card): 펼치기, 원소 개수, 포함 여부(조건만), 첫 값."""

    UNWIND = "UNWIND"
    SIZE = "SIZE"
    ANY = "ANY"
    FIRST = "FIRST"


class RankDirection(str, Enum):
    TOP = "TOP"
    BOTTOM = "BOTTOM"


class BuilderChart(str, Enum):
    """고를 수 있는 차트(채팅 답의 차트 종류 가운데 집계 결과로 그리는 것). 그릴 수 없는 결과면 차트 단계가 표와 사유를 준다."""

    TABLE = "TABLE"
    METRIC = "METRIC"
    BAR = "BAR"
    LINE = "LINE"
    AREA = "AREA"
    PIE = "PIE"
    COMBO = "COMBO"
    SCATTER = "SCATTER"
    HEATMAP = "HEATMAP"
    TREEMAP = "TREEMAP"
    SUNBURST = "SUNBURST"
    FUNNEL = "FUNNEL"
    PARETO = "PARETO"
    WATERFALL = "WATERFALL"
    RADAR = "RADAR"
    SANKEY = "SANKEY"


# 기준 여러 개를 단계(바깥 먼저)로 읽는 차트. 그 밖은 첫 기준이 가로축, 둘째 기준이 계열이다.
_HIERARCHY_CHARTS = frozenset({BuilderChart.TREEMAP, BuilderChart.SUNBURST})


@dataclass(frozen=True)
class FieldRef:
    """어느 테이블(소스 id)의 어느 컬럼인지. 이은 테이블에 같은 이름이 있어도 갈린다."""

    source_id: str
    name: str


@dataclass(frozen=True)
class Expression:
    """계산 값 식 나무의 마디: 사칙연산(``operator``, 두 자식), 집계(``aggregate``, 필드는 개수만 없어도 됨), 또는 수(``number``)."""

    operator: ExpressionOperator | None = None
    left: "Expression | None" = None
    right: "Expression | None" = None
    aggregate: MeasureKind | None = None
    field: FieldRef | None = None
    number: Decimal | None = None


@dataclass(frozen=True)
class Measure:
    kind: MeasureKind
    field: FieldRef | None = None
    expression: Expression | None = None
    name: str | None = None


@dataclass(frozen=True)
class Group:
    field: FieldRef
    grain: TimeGrain | None


@dataclass(frozen=True)
class JoinKey:
    left: FieldRef
    right: FieldRef


@dataclass(frozen=True)
class Join:
    """이을 테이블. ``keep_unmatched``면 짝이 없는 앞 테이블 행도 남긴다(LEFT JOIN), 아니면 짝이 있는 행만(INNER JOIN)."""

    source_id: str
    keys: tuple[JoinKey, ...]
    keep_unmatched: bool


@dataclass(frozen=True)
class Period:
    """날짜 조건 하나: ``relative``와 ``start``·``end``는 함께 쓰지 않는다."""

    field: FieldRef
    relative: str | None
    start: str | None
    end: str | None


@dataclass(frozen=True)
class Rank:
    """남길 개수: ``by``번째 값의 큰 쪽(TOP)·작은 쪽(BOTTOM)에서 ``count``개 또는 ``percent``%(올림, 최소 하나)."""

    direction: RankDirection
    count: int | None
    percent: Decimal | None
    by: int


@dataclass(frozen=True)
class MetricFilter:
    field: FieldRef
    operator: FilterOperator
    values: tuple[str | int | float, ...]


@dataclass(frozen=True)
class MetricDefinition:
    """사용자가 채운 카드 하나."""

    source_id: str
    joins: tuple[Join, ...]
    period: Period | None
    filters: tuple[MetricFilter, ...]
    measures: tuple[Measure, ...]
    groups: tuple[Group, ...]
    rank: Rank | None
    chart: BuilderChart
    # 문서형 컬렉션의 배열마다 읽는 방법(경로, 방법). SQL 카드는 비어 있다(2026-12-25 추가, 없으면 빈 것).
    arrays: tuple[tuple[str, ArrayHandling], ...] = ()

    def source_ids(self) -> tuple[str, ...]:
        """읽는 테이블(시작 테이블, 이은 순서)."""
        return (self.source_id, *(join.source_id for join in self.joins))


# ---- wire 읽기·쓰기 --------------------------------------------------------------------------


def _text(payload: Mapping[str, Any], key: str, required: bool = False, limit: int = 256) -> str | None:
    value = payload.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise AnalysisError(f"Metric definition {key} must be a non-empty name.")
    return value.strip()


def _choice(enum: type[Enum], value: Any, name: str) -> Any:
    try:
        return enum(value)
    except ValueError as error:
        raise AnalysisError(f"Metric definition {name} is not supported.") from error


def _list(payload: Mapping[str, Any], key: str, limit: int) -> list[Any]:
    value = payload.get(key, [])
    if not isinstance(value, list) or len(value) > limit:
        raise AnalysisError(f"Metric definition {key} must be a list of at most {limit}.")
    return value


def _field_ref(value: Any, role: str) -> FieldRef:
    if not isinstance(value, Mapping):
        raise AnalysisError(f"Metric definition {role} must name a table and a field.")
    return FieldRef(str(_text(value, "sourceId", required=True)), str(_text(value, "field", required=True)))


def metric_definition_from_payload(payload: Any) -> MetricDefinition:
    """wire 정의의 모양을 검사한다(필드가 소스에 있는지는 ``checked_definition``이 소스를 보고 확인한다)."""
    if not isinstance(payload, Mapping):
        raise AnalysisError("Metric definition must be an object.")
    period = payload.get("period")
    if period is not None and not isinstance(period, Mapping):
        raise AnalysisError("Metric definition period must be an object or null.")
    measures = _list(payload, "measures", MAX_MEASURES)
    if not measures:
        raise AnalysisError("Metric definition needs at least one value.")
    groups = _list(payload, "groups", MAX_GROUPS)
    rank = payload.get("rank")
    if rank is not None and not isinstance(rank, Mapping):
        raise AnalysisError("Metric definition rank must be an object or null.")
    return MetricDefinition(
        source_id=str(_text(payload, "sourceId", required=True)),
        joins=tuple(_join_from_payload(item) for item in _list(payload, "joins", MAX_JOINS)),
        period=_period_from_payload(period) if period is not None else None,
        filters=tuple(_filter_from_payload(item) for item in _list(payload, "filters", MAX_FILTERS)),
        measures=tuple(_measure_from_payload(item) for item in measures),
        groups=tuple(_group_from_payload(item) for item in groups),
        rank=_rank_from_payload(rank) if rank is not None else None,
        chart=_choice(BuilderChart, payload.get("chart"), "chart"),
        arrays=_arrays_from_payload(payload.get("arrays")),
    )


def _arrays_from_payload(value: Any) -> tuple[tuple[str, ArrayHandling], ...]:
    """wire ``arrays``(``[{path, handling}]``, 없으면 빈 것). 경로가 컬렉션의 배열인지는 mongo_card가 소스를 보고 확인한다."""
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_ARRAYS:
        raise AnalysisError(f"Metric definition arrays must be a list of at most {MAX_ARRAYS}.")
    found: dict[str, ArrayHandling] = {}
    for item in value:
        if not isinstance(item, Mapping):
            raise AnalysisError("An array choice must be an object.")
        path = str(_text(item, "path", required=True))
        if path in found:
            raise AnalysisError(f"The array '{path}' has more than one reading.")
        found[path] = _choice(ArrayHandling, item.get("handling"), "array handling")
    return tuple(found.items())


def _join_from_payload(item: Any) -> Join:
    if not isinstance(item, Mapping):
        raise AnalysisError("Metric definition join must be an object.")
    keys = _list(item, "on", MAX_JOIN_KEYS)
    if not keys:
        raise AnalysisError("A joined table needs at least one pair of matching fields.")
    pairs = []
    for key in keys:
        if not isinstance(key, Mapping):
            raise AnalysisError("A join key must be an object.")
        pairs.append(JoinKey(_field_ref(key.get("left"), "join key"), _field_ref(key.get("right"), "join key")))
    keep = item.get("keepUnmatched", True)
    if not isinstance(keep, bool):
        raise AnalysisError("Metric definition join keepUnmatched must be true or false.")
    return Join(str(_text(item, "sourceId", required=True)), tuple(pairs), keep)


def _period_from_payload(period: Mapping[str, Any]) -> Period:
    relative = _text(period, "relative")
    start = _text(period, "start")
    end = _text(period, "end")
    if (relative is None) == (start is None and end is None):
        raise AnalysisError("Metric definition period needs either a relative period or a start and end date.")
    if relative is not None and not _RELATIVE.match(relative):
        raise AnalysisError("Metric definition relative period is not supported.")
    if relative is None and not (start and end and _DATE.match(start) and _DATE.match(end) and start <= end):
        raise AnalysisError("Metric definition period needs a start and end date (YYYY-MM-DD) in order.")
    return Period(_field_ref(period.get("field"), "period field"), relative, start, end)


def _filter_from_payload(item: Any) -> MetricFilter:
    if not isinstance(item, Mapping):
        raise AnalysisError("Metric definition filter must be an object.")
    operator = _choice(FilterOperator, item.get("operator"), "filter operator")
    values = item.get("values", [])
    if not isinstance(values, list) or len(values) > MAX_FILTER_VALUES:
        raise AnalysisError(f"Metric definition filter values must be a list of at most {MAX_FILTER_VALUES}.")
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)) or (isinstance(value, str) and len(value) > MAX_VALUE_CHARACTERS):
            raise AnalysisError("Metric definition filter values must be short text or numbers.")
    wanted = {FilterOperator.IS_NULL: 0, FilterOperator.NOT_NULL: 0, FilterOperator.IN: None, FilterOperator.NOT_IN: None}.get(operator, 1)
    if (wanted is None and not values) or (wanted is not None and len(values) != wanted):
        raise AnalysisError("Metric definition filter has the wrong number of values for its operator.")
    return MetricFilter(_field_ref(item.get("field"), "condition field"), operator, tuple(values))


def _measure_from_payload(item: Any) -> Measure:
    if not isinstance(item, Mapping):
        raise AnalysisError("Metric definition value must be an object.")
    kind = _choice(MeasureKind, item.get("kind"), "value")
    if kind == MeasureKind.EXPRESSION:
        name = _text(item, "name", required=True, limit=MAX_EXPRESSION_NAME)
        counter = [0]
        expression = _expression_from_payload(item.get("expression"), counter, 1)
        if not _has_aggregate(expression):
            raise AnalysisError("A calculated value needs at least one total, count, average, minimum or maximum.")
        return Measure(kind, None, expression, name)
    field = item.get("field")
    return Measure(kind, _field_ref(field, "value field") if field is not None else None)


def _expression_from_payload(value: Any, counter: list[int], depth: int) -> Expression:
    counter[0] += 1
    if counter[0] > MAX_EXPRESSION_NODES or depth > MAX_EXPRESSION_DEPTH:
        raise AnalysisError("The calculated value is too long.")
    if not isinstance(value, Mapping):
        raise AnalysisError("A calculated value part must be an object.")
    if "operator" in value:
        operator = _choice(ExpressionOperator, value.get("operator"), "calculation")
        return Expression(operator=operator, left=_expression_from_payload(value.get("left"), counter, depth + 1),
                          right=_expression_from_payload(value.get("right"), counter, depth + 1))
    if "aggregate" in value:
        aggregate = _choice(MeasureKind, value.get("aggregate"), "calculation")
        if aggregate == MeasureKind.EXPRESSION:
            raise AnalysisError("A calculated value cannot hold another calculated value.")
        field = value.get("field")
        return Expression(aggregate=aggregate, field=_field_ref(field, "calculation field") if field is not None else None)
    if "number" in value:
        raw = value.get("number")
        number = _exact_number(raw) if isinstance(raw, (str, int, float)) else None
        if number is None:
            raise AnalysisError("A number in a calculated value must be a plain number.")
        return Expression(number=number)
    raise AnalysisError("A calculated value part must be a calculation, an aggregate or a number.")


def _has_aggregate(expression: Expression) -> bool:
    if expression.aggregate is not None:
        return True
    return any(part is not None and _has_aggregate(part) for part in (expression.left, expression.right))


def _group_from_payload(item: Any) -> Group:
    if not isinstance(item, Mapping):
        raise AnalysisError("Metric definition group must be an object.")
    grain = item.get("grain")
    return Group(_field_ref(item.get("field"), "group field"), _choice(TimeGrain, grain, "grain") if grain is not None else None)


def _rank_from_payload(rank: Mapping[str, Any]) -> Rank:
    direction = _choice(RankDirection, rank.get("direction"), "rank direction")
    by = rank.get("by", 0)
    if not isinstance(by, int) or isinstance(by, bool) or by < 0:
        raise AnalysisError("Metric definition rank must name one of the values.")
    count, percent = rank.get("count"), rank.get("percent")
    if (count is None) == (percent is None):
        raise AnalysisError("Keep either a number of rows or a percentage.")
    if count is not None:
        if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= MAX_RANK_COUNT:
            raise AnalysisError("The number of rows to keep must be a whole number of at least 1.")
        return Rank(direction, count, None, by)
    exact = _exact_number(percent) if isinstance(percent, (int, float)) and not isinstance(percent, bool) else None
    if exact is None or not Decimal(0) < exact <= Decimal(100) or -exact.as_tuple().exponent > MAX_PERCENT_DECIMALS:  # type: ignore[operator]
        raise AnalysisError("The percentage to keep must be more than 0 and at most 100.")
    return Rank(direction, None, exact, by)


def _ref_payload(ref: FieldRef) -> dict[str, str]:
    return {"sourceId": ref.source_id, "field": ref.name}


def _number_payload(number: Decimal) -> int | float:
    return int(number) if number == number.to_integral_value() else float(number)


def _expression_payload(expression: Expression) -> dict[str, Any]:
    if expression.operator is not None:
        return {"operator": expression.operator.value, "left": _expression_payload(expression.left),  # type: ignore[arg-type]
                "right": _expression_payload(expression.right)}  # type: ignore[arg-type]
    if expression.aggregate is not None:
        return {"aggregate": expression.aggregate.value, "field": _ref_payload(expression.field) if expression.field else None}
    return {"number": format(expression.number, "f")}


def definition_payload(definition: MetricDefinition) -> dict[str, Any]:
    """정의의 wire 모양(카드에 저장해 "카드 편집"으로 다시 연다)."""
    period: dict[str, Any] | None = None
    if definition.period is not None:
        period = {"field": _ref_payload(definition.period.field)}
        if definition.period.relative is not None:
            period["relative"] = definition.period.relative
        else:
            period.update({"start": definition.period.start, "end": definition.period.end})
    measures: list[dict[str, Any]] = []
    for measure in definition.measures:
        if measure.kind == MeasureKind.EXPRESSION:
            measures.append({"kind": measure.kind.value, "name": measure.name, "expression": _expression_payload(measure.expression)})  # type: ignore[arg-type]
        else:
            measures.append({"kind": measure.kind.value, "field": _ref_payload(measure.field) if measure.field else None})
    rank: dict[str, Any] | None = None
    if definition.rank is not None:
        rank = {"direction": definition.rank.direction.value, "by": definition.rank.by}
        if definition.rank.count is not None:
            rank["count"] = definition.rank.count
        else:
            rank["percent"] = _number_payload(definition.rank.percent)  # type: ignore[arg-type]
    return {
        "sourceId": definition.source_id,
        "joins": [{"sourceId": join.source_id, "on": [{"left": _ref_payload(key.left), "right": _ref_payload(key.right)} for key in join.keys],
                   "keepUnmatched": join.keep_unmatched} for join in definition.joins],
        "period": period,
        "filters": [{"field": _ref_payload(item.field), "operator": item.operator.value, "values": list(item.values)} for item in definition.filters],
        "measures": measures,
        "groups": [{"field": _ref_payload(group.field), "grain": group.grain.value if group.grain else None} for group in definition.groups],
        "rank": rank,
        "chart": definition.chart.value,
        # 배열 선택은 있을 때만 쓴다: SQL 카드의 저장 모양은 그대로다.
        **({"arrays": [{"path": path, "handling": handling.value} for path, handling in definition.arrays]} if definition.arrays else {}),
    }


# ---- 소스에 맞춘 검사 ------------------------------------------------------------------------


def _kind_of(data_type: str) -> str:
    """``NUMBER``, ``TIME``, ``OTHER``: 고를 수 있는 값과 기준을 정하는 타입 분류."""
    lowered = (data_type or "").lower()
    if any(word in lowered for word in _TIME_TYPES) and "interval" not in lowered:
        return "TIME"
    if any(word in lowered for word in _NUMERIC_TYPES):
        return "NUMBER"
    return "OTHER"


Kinds = Mapping[FieldRef, str]


def checked_definition(definition: MetricDefinition, sources: Mapping[str, AnalysisSource]) -> dict[FieldRef, str]:
    """정의가 소스의 필드와 맞는지 확인하고 ``{필드: 타입 분류}``를 돌려준다. 맞지 않으면 이유를 밝힌 AnalysisError."""
    from sql_runner import engine_for

    ids = definition.source_ids()
    if len(set(ids)) != len(ids):
        raise AnalysisError("A table can be joined only once.")
    if definition.arrays:
        raise AnalysisError("Array choices apply to document collections only.")
    missing = [source_id for source_id in ids if source_id not in sources]
    if missing:
        raise AnalysisError("A table in this card is not in the project.")
    if set(sources) != set(ids):
        raise AnalysisError("A card reads exactly the tables it names.")
    if engine_for({source_id: sources[source_id] for source_id in ids}) is None:
        raise AnalysisError("These tables cannot be read together; join tables of the same database or files only.")
    kinds = {FieldRef(source_id, field.name): _kind_of(field.data_type) for source_id in ids for field in sources[source_id].metadata.fields}

    def known(ref: FieldRef | None, role: str) -> str:
        if ref is None or ref not in kinds:
            raise AnalysisError(f"The {role} field is not in this data.")
        return kinds[ref]

    seen = {definition.source_id}
    for join in definition.joins:
        for key in join.keys:
            if key.left.source_id not in seen or key.right.source_id != join.source_id:
                raise AnalysisError("Join a table on a field of a table already in the card and a field of the joined table.")
            known(key.left, "join")
            known(key.right, "join")
        seen.add(join.source_id)

    if definition.period is not None and known(definition.period.field, "period") != "TIME":
        raise AnalysisError("The period field must be a date or time field.")
    for item in definition.filters:
        kind = known(item.field, "condition")
        if kind == "TIME" and item.operator not in (FilterOperator.IS_NULL, FilterOperator.NOT_NULL):
            raise AnalysisError("Limit a date or time field with the period, not a condition.")
        if item.operator in (FilterOperator.GT, FilterOperator.GTE, FilterOperator.LT, FilterOperator.LTE) and kind != "NUMBER":
            raise AnalysisError("Greater or less than conditions need a number field.")
        if kind == "NUMBER" and not all(_is_number(value) for value in item.values):
            raise AnalysisError("A number field is compared with numbers.")

    def aggregate(kind: MeasureKind, field: FieldRef | None, inside: bool) -> None:
        if kind == MeasureKind.COUNT:
            if field is not None:
                known(field, "value")
            return
        field_kind = known(field, "value")
        if kind in (MeasureKind.SUM, MeasureKind.AVG) and field_kind != "NUMBER":
            raise AnalysisError("A total or an average needs a number field.")
        if kind in (MeasureKind.MIN, MeasureKind.MAX):
            # 계산 값 안에서는 수끼리만 셈한다(날짜의 최솟값은 더하거나 나눌 수 없다).
            if field_kind == "OTHER" or (inside and field_kind != "NUMBER"):
                raise AnalysisError("A minimum or a maximum needs a number field" + (" in a calculation." if inside else " or a time field."))

    def walk(expression: Expression) -> None:
        if expression.aggregate is not None:
            aggregate(expression.aggregate, expression.field, True)
        for part in (expression.left, expression.right):
            if part is not None:
                walk(part)

    for measure in definition.measures:
        if measure.kind == MeasureKind.EXPRESSION:
            walk(measure.expression)  # type: ignore[arg-type]
        else:
            aggregate(measure.kind, measure.field, False)
    names = [measure.name.casefold() for measure in definition.measures if measure.name]
    if len(set(names)) != len(names):
        raise AnalysisError("Give each calculated value its own name.")

    grouped: set[tuple[FieldRef, TimeGrain | None]] = set()
    for group in definition.groups:
        kind = known(group.field, "group")
        if group.grain is not None and kind != "TIME":
            raise AnalysisError("Only a time field can be grouped by day, week, month, quarter or year.")
        if kind == "TIME" and group.grain is None:
            raise AnalysisError("Choose day, week, month, quarter or year to group a time field.")
        if (group.field, group.grain) in grouped:
            raise AnalysisError("Each grouping must be different.")
        grouped.add((group.field, group.grain))
    if definition.rank is not None:
        if not definition.groups:
            raise AnalysisError("Keeping the top or bottom rows needs a grouping.")
        if definition.rank.by >= len(definition.measures):
            raise AnalysisError("Keep rows by one of the card's values.")
    if definition.chart == BuilderChart.METRIC and definition.groups:
        raise AnalysisError("A number card shows one value; remove the grouping or choose another chart.")
    return kinds


def _exact_number(value: str | int | float) -> Decimal | None:
    """값을 정확한 수로 읽는다(쓸 수 없으면 None). 정수·10진 글자는 자리를 잃지 않게 ``Decimal``로 읽고,
    float(JSON의 소수)는 그 float이 뜻하는 가장 짧은 10진 글자로 읽는다. 글자 "nan"·"inf"는 수가 아니다.
    지수 표기("1e999999999")는 펼치면 끝없이 길어지므로, 끝자리 0을 뺀 뒤 정수부·소수부가 각각 ``MAX_NUMBER_DIGITS``
    자리 안인 수만 받는다(펼치기 전에 자릿수로만 검사한다). 반환값은 끝자리 0을 뺀 같은 값이다."""
    if isinstance(value, bool):
        return None
    try:
        number = Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    sign, digits, exponent = number.as_tuple()
    assert isinstance(exponent, int)
    if not any(digits):
        return Decimal(0)
    kept = list(digits)
    while exponent < 0 and kept[-1] == 0:
        kept.pop()
        exponent += 1
    whole_digits = len(kept) + exponent
    fraction_digits = -exponent if exponent < 0 else 0
    if whole_digits > MAX_NUMBER_DIGITS or fraction_digits > MAX_NUMBER_DIGITS:
        return None
    return Decimal((sign, tuple(kept), exponent))


def _is_number(value: str | int | float) -> bool:
    """유한한 수인지(질의에 이름처럼 들어갈 글자는 받지 않는다)."""
    return _exact_number(value) is not None


def _number_text(value: str | int | float | Decimal) -> str:
    """검사한 수를 SQL 수 리터럴 글자로: 지수 없이 정확한 10진 표기(원문 "1_000"·" 5 "·"1e3"을 그대로 넣지 않는다)."""
    number = value if isinstance(value, Decimal) else _exact_number(value)
    if number is None:
        raise AnalysisError("A number field is compared with numbers.")
    # 자릿수를 검사한 값이라 펼친 글자는 길어야 정수부·소수부 각 MAX_NUMBER_DIGITS자리다.
    text = format(number, "f")
    return "0" if text in ("-0", "") else text


# ---- 결과 컬럼 이름 --------------------------------------------------------------------------


def _fitted(name: str) -> str:
    """결과 컬럼 이름을 ``MAX_ALIAS_BYTES`` 안으로: 넘치면 글자 경계에서 자르고 원래 이름의 짧은 hash를 붙인다
    (엔진이 잘라 내는 대신 우리가 정한 이름이 그대로 돌아오고, 앞부분이 같은 긴 이름끼리도 갈린다)."""
    import hashlib

    if len(name.encode("utf-8")) <= MAX_ALIAS_BYTES:
        return name
    tag = "_" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    head = name
    while len((head + tag).encode("utf-8")) > MAX_ALIAS_BYTES:
        head = head[:-1]
    return head + tag


def _unique(base: str, taken: set[str], suffix: str) -> str:
    """길이를 맞춘 뒤 이미 쓴 이름(소문자 비교: 엔진이 별칭의 대소문자를 가리지 않을 수 있다)과 겹치지 않는 이름."""
    name, number = _fitted(base), 1
    while name.lower() in taken:
        name = _fitted(f"{base}{suffix}" if number == 1 else f"{base}{suffix}_{number}")
        number += 1
    taken.add(name.lower())
    return name


def result_columns(definition: MetricDefinition) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """결과 컬럼 이름: (기준 컬럼들, 값 컬럼들). 모두 ``MAX_ALIAS_BYTES`` 안이고 서로 다르다. 기준은 필드 이름(시간 단위로
    묶으면 단위를 붙임), 값은 ``row_count``·``<집계>_<필드>``·계산 값의 이름이며, 겹치면 기준은 번호를, 값은 ``_value``를 붙인다.
    질의의 별칭·valueColumn·차트 축·이름표가 모두 이 이름을 쓴다."""
    taken: set[str] = set()
    groups = tuple(_unique(group.field.name if group.grain is None else f"{group.field.name}_{group.grain.value.lower()}", taken, "_")
                   for group in definition.groups)
    values = []
    for measure in definition.measures:
        if measure.kind == MeasureKind.EXPRESSION:
            base = str(measure.name)
        elif measure.kind == MeasureKind.COUNT:
            base = "row_count" if measure.field is None else f"count_{measure.field.name}"
        else:
            base = f"{measure.kind.value.lower()}_{measure.field.name if measure.field else ''}"
        values.append(_unique(base, taken, "_value"))
    return groups, tuple(values)


# ---- 질의 쓰기 -----------------------------------------------------------------------------


def _grain_sql(column: str, grain: TimeGrain, engine: str) -> str:
    """현지 달력의 일·주(월요일)·월·분기·연 시작으로 묶는 식(엔진마다 다른 함수). ``column``은 이미 따옴표를 붙인 컬럼 글자다."""
    if engine in ("duckdb", "postgresql"):
        return f"CAST(DATE_TRUNC('{grain.value.lower()}', {column}) AS DATE)"
    if engine == "sqlite":
        return {
            TimeGrain.DAY: f"DATE({column})",
            TimeGrain.WEEK: f"DATE({column}, 'weekday 0', '-6 days')",
            TimeGrain.MONTH: f"STRFTIME('%Y-%m-01', {column})",
            TimeGrain.QUARTER: (f"PRINTF('%04d-%02d-01', CAST(STRFTIME('%Y', {column}) AS INTEGER), "
                                f"((CAST(STRFTIME('%m', {column}) AS INTEGER) - 1) / 3) * 3 + 1)"),
            TimeGrain.YEAR: f"STRFTIME('%Y-01-01', {column})",
        }[grain]
    if engine in ("mysql", "mariadb"):
        return {
            TimeGrain.DAY: f"DATE({column})",
            TimeGrain.WEEK: f"DATE_SUB(DATE({column}), INTERVAL WEEKDAY({column}) DAY)",
            TimeGrain.MONTH: f"CAST(DATE_FORMAT({column}, '%Y-%m-01') AS DATE)",
            TimeGrain.QUARTER: f"CAST(CONCAT(YEAR({column}), '-', LPAD((QUARTER({column}) - 1) * 3 + 1, 2, '0'), '-01') AS DATE)",
            TimeGrain.YEAR: f"CAST(DATE_FORMAT({column}, '%Y-01-01') AS DATE)",
        }[grain]
    if engine == "bigquery":
        # DATE(TIMESTAMP)는 질의의 기본 시간대(사용자 시간대, bigquery_source)의 날짜다.
        if grain == TimeGrain.DAY:
            return f"DATE({column})"
        unit = "WEEK(MONDAY)" if grain == TimeGrain.WEEK else grain.value.upper()
        return f"DATE_TRUNC(DATE({column}), {unit})"
    if engine == "sqlserver":
        return {
            TimeGrain.DAY: f"CAST({column} AS DATE)",
            # 1900-01-01은 월요일이다: 그날부터 지난 날 수를 7로 나눈 나머지만큼 앞으로 가면 그 주의 월요일.
            TimeGrain.WEEK: f"DATEADD(DAY, -(DATEDIFF(DAY, '19000101', CAST({column} AS DATE)) % 7), CAST({column} AS DATE))",
            TimeGrain.MONTH: f"DATEFROMPARTS(YEAR({column}), MONTH({column}), 1)",
            TimeGrain.QUARTER: f"DATEFROMPARTS(YEAR({column}), (DATEPART(QUARTER, {column}) - 1) * 3 + 1, 1)",
            TimeGrain.YEAR: f"DATEFROMPARTS(YEAR({column}), 1, 1)",
        }[grain]
    raise AnalysisError("This data cannot be grouped by time here.")


def table_parts(source: AnalysisSource, runner_name: str) -> tuple[str, ...]:
    """질의의 FROM에 쓸 테이블 이름 조각(schema, table). ``sql_runner.table_names``와 같은 규칙이지만 조각을 나눠 둔다:
    파일은 AIDA가 만든 view 이름 하나, 데이터베이스는 연결 메타데이터의 schema(직접 연결·ODBC)와 테이블 이름.
    조각마다 따옴표를 붙여 쓰므로 대소문자만 다른 테이블·공백·예약어 이름도 그 테이블을 가리킨다."""
    from analysis_models import ExecutionKind
    from sql_runner import _FILE_KINDS

    if source.execution_kind in _FILE_KINDS:
        return (runner_name,)
    relational = source.metadata.relational_metadata
    schema = relational.schema if relational and source.execution_kind in {ExecutionKind.DIRECT_DATABASE, ExecutionKind.ODBC} else ""
    table = source.table or (relational.table if relational else "")
    if not table:
        raise AnalysisError("The metric's table has no name.")
    return tuple(part for part in (schema, table) if part)


class _Writer:
    """정의 하나를 한 엔진의 SQL 조각으로 쓴다. 시작 테이블의 별칭은 ``t``, 이은 테이블은 ``j1``, ``j2``…"""

    def __init__(self, definition: MetricDefinition, tables: Mapping[str, tuple[str, ...]], engine: str, kinds: Kinds) -> None:
        from sqlglot import exp

        from sql_guard import _DIALECTS

        self.definition = definition
        self.engine = engine
        self.dialect = _DIALECTS.get(engine, engine)
        self.kinds = kinds
        self.exp = exp
        self.aliases = {definition.source_id: "t", **{join.source_id: f"j{index}" for index, join in enumerate(definition.joins, 1)}}
        for source_id in definition.source_ids():
            parts = tables.get(source_id, ())
            if not parts or len(parts) > 3 or not all(parts):
                raise AnalysisError("The metric's table has no name.")
        self.tables = tables
        self.group_names, self.value_names = result_columns(definition)

    def column(self, ref: FieldRef) -> str:
        exp = self.exp
        return exp.column(exp.to_identifier(ref.name, quoted=True), table=self.aliases[ref.source_id]).sql(dialect=self.dialect)

    def alias(self, name: str) -> str:
        return self.exp.to_identifier(name, quoted=True).sql(dialect=self.dialect)

    def table(self, source_id: str) -> str:
        return ".".join(self.alias(part) for part in self.tables[source_id]) + f" AS {self.aliases[source_id]}"

    def literal(self, value: str | int | float, ref: FieldRef) -> str:
        exp = self.exp
        if self.kinds.get(ref) == "NUMBER":
            # 큰 정수·긴 소수도 자리를 잃지 않는다(float을 거치지 않음).
            return exp.Literal.number(_number_text(value)).sql(dialect=self.dialect)
        return exp.Literal.string(str(value)).sql(dialect=self.dialect)

    def source(self) -> str:
        """FROM 절(시작 테이블과 이은 테이블)."""
        text = self.table(self.definition.source_id)
        for join in self.definition.joins:
            keys = " AND ".join(f"{self.column(key.left)} = {self.column(key.right)}" for key in join.keys)
            text += f" {'LEFT JOIN' if join.keep_unmatched else 'INNER JOIN'} {self.table(join.source_id)} ON {keys}"
        return text

    def conditions(self) -> list[str]:
        conditions: list[str] = []
        if self.definition.period is not None:
            conditions.append(f"{_PERIOD_SLOT}()")
        for item in self.definition.filters:
            column = self.column(item.field)
            values = [self.literal(value, item.field) for value in item.values]
            conditions.append({
                FilterOperator.EQ: lambda: f"{column} = {values[0]}",
                FilterOperator.NE: lambda: f"{column} <> {values[0]}",
                FilterOperator.IN: lambda: f"{column} IN ({', '.join(values)})",
                FilterOperator.NOT_IN: lambda: f"{column} NOT IN ({', '.join(values)})",
                FilterOperator.GT: lambda: f"{column} > {values[0]}",
                FilterOperator.GTE: lambda: f"{column} >= {values[0]}",
                FilterOperator.LT: lambda: f"{column} < {values[0]}",
                FilterOperator.LTE: lambda: f"{column} <= {values[0]}",
                FilterOperator.IS_NULL: lambda: f"{column} IS NULL",
                FilterOperator.NOT_NULL: lambda: f"{column} IS NOT NULL",
            }[item.operator]())
        return conditions

    def where(self) -> str:
        conditions = self.conditions()
        return f" WHERE {' AND '.join(f'({condition})' for condition in conditions)}" if conditions else ""

    def aggregate(self, kind: MeasureKind, field: FieldRef | None) -> str:
        if kind == MeasureKind.COUNT:
            return "COUNT(*)" if field is None else f"COUNT({self.column(field)})"
        column = self.column(field)  # type: ignore[arg-type]
        return {
            MeasureKind.COUNT_DISTINCT: f"COUNT(DISTINCT {column})",
            MeasureKind.SUM: f"SUM({column})",
            MeasureKind.AVG: f"AVG({column})",
            MeasureKind.MIN: f"MIN({column})",
            MeasureKind.MAX: f"MAX({column})",
        }[kind]

    def expression(self, node: Expression) -> str:
        if node.aggregate is not None:
            return self.aggregate(node.aggregate, node.field)
        if node.number is not None:
            return self.exp.Literal.number(_number_text(node.number)).sql(dialect=self.dialect)
        left, right = self.expression(node.left), self.expression(node.right)  # type: ignore[arg-type]
        if node.operator == ExpressionOperator.DIV:
            # 정수끼리 나눠도 소수가 나오게(PostgreSQL·SQL Server는 정수 나눗셈이 몫만 준다) 1.0을 곱하고, 0으로 나누면 빈 값.
            return f"({left}) * 1.0 / NULLIF(({right}), 0)"
        symbol = {ExpressionOperator.ADD: "+", ExpressionOperator.SUB: "-", ExpressionOperator.MUL: "*"}[node.operator]  # type: ignore[index]
        return f"({left}) {symbol} ({right})"

    def measure(self, measure: Measure) -> str:
        if measure.kind == MeasureKind.EXPRESSION:
            return self.expression(measure.expression)  # type: ignore[arg-type]
        return self.aggregate(measure.kind, measure.field)

    def grouped(self) -> tuple[str, list[str]]:
        """집계 질의(정렬·개수 전)와 GROUP BY 식들."""
        keys = []
        selected = []
        for group, name in zip(self.definition.groups, self.group_names):
            expression = self.column(group.field)
            if group.grain is not None:
                expression = _grain_sql(expression, group.grain, self.engine)
            keys.append(expression)
            selected.append(f"{expression} AS {self.alias(name)}")
        selected += [f"{self.measure(measure)} AS {self.alias(name)}" for measure, name in zip(self.definition.measures, self.value_names)]
        text = f"SELECT {', '.join(selected)} FROM {self.source()}{self.where()}"
        if keys:
            text += f" GROUP BY {', '.join(keys)}"
        return text, keys

    def ranked_order(self, qualifier: str) -> str:
        """남길 개수를 고르는 순서: 고른 값의 큰 쪽(작은 쪽)부터, 빈 값은 맨 뒤."""
        rank = self.definition.rank
        by = self.value_names[rank.by if rank else 0]
        column = f"{qualifier}.{self.alias(by)}"
        direction = "ASC" if rank is not None and rank.direction == RankDirection.BOTTOM else "DESC"
        return f"CASE WHEN {column} IS NULL THEN 1 ELSE 0 END, {column} {direction}"

    def shown_order(self, qualifier: str) -> str:
        """보이는 순서: 첫 기준이 시간이면 시간 순, 아니면 남긴 순서와 같은 값 순서."""
        if self.definition.groups[0].grain is not None:
            return ", ".join(f"{qualifier}.{self.alias(name)}" for name in self.group_names)
        return self.ranked_order(qualifier)

    def query(self) -> str:
        grouped, _ = self.grouped()
        if not self.definition.groups:
            return grouped
        rank = self.definition.rank
        if rank is None:
            return f"SELECT * FROM ({grouped}) AS g ORDER BY {self.shown_order('g')}"
        if rank.count is not None:
            inner = f"SELECT * FROM ({grouped}) AS g ORDER BY {self.ranked_order('g')} LIMIT {rank.count}"
            return f"SELECT * FROM ({inner}) AS r ORDER BY {self.shown_order('r')}"
        # 비율: 순서 번호(1부터)가 전체 수 × 비율 / 100의 올림 이하인 행. 올림 함수가 없는 엔진도 있어
        # (번호 − 1) × 100 < 전체 × 비율로 쓴다(비율이 0보다 크면 첫 행은 늘 남는다).
        taken = {name.lower() for name in (*self.group_names, *self.value_names)}
        position, total = _unique("aida_position", taken, "_"), _unique("aida_total", taken, "_")
        columns = ", ".join(f"r.{self.alias(name)}" for name in (*self.group_names, *self.value_names))
        numbered = (f"SELECT g.*, ROW_NUMBER() OVER (ORDER BY {self.ranked_order('g')}) AS {self.alias(position)}, "
                    f"COUNT(*) OVER () AS {self.alias(total)} FROM ({grouped}) AS g")
        percent = _number_text(rank.percent)  # type: ignore[arg-type]
        return (f"SELECT {columns} FROM ({numbered}) AS r WHERE (r.{self.alias(position)} - 1) * 100 < r.{self.alias(total)} * {percent} "
                f"ORDER BY {self.shown_order('r')}")

    def step_counts(self) -> tuple[str, tuple[str, ...]]:
        """단계마다 남는 행 수를 한 번에 세는 질의와 그 컬럼들: 시작 테이블, 이은 뒤, 조건 뒤, 묶음 수(기준이 있을 때, 남길 개수와 상관없이).
        원본 행은 보이지 않고 수만 센다(원본 미리 보기를 화면에 두지 않는다)."""
        parts: list[tuple[str, str]] = [("rows", f"SELECT COUNT(*) FROM {self.table(self.definition.source_id)}")]
        if self.definition.joins:
            parts.append(("joinedRows", f"SELECT COUNT(*) FROM {self.source()}"))
        if self.conditions():
            parts.append(("keptRows", f"SELECT COUNT(*) FROM {self.source()}{self.where()}"))
        if self.definition.groups:
            grouped, _ = self.grouped()
            parts.append(("groups", f"SELECT COUNT(*) FROM ({grouped}) AS g"))
        return "SELECT " + ", ".join(f"({text}) AS {self.alias(name)}" for name, text in parts), tuple(name for name, _ in parts)

    def rendered(self, written: str) -> str:
        """엔진 문법으로 다시 쓴다(SQL Server의 TOP 등. 따옴표를 붙인 이름과 리터럴은 그대로다). 기간 자리는 ``{{period:...}}``로."""
        import sqlglot

        rendered = sqlglot.parse_one(written, read=self.dialect).sql(dialect=self.dialect)
        period = self.definition.period
        if period is None:
            return rendered
        span = period.relative or f"{period.start}..{period.end}"
        slot = re.compile(re.escape(_PERIOD_SLOT) + r"\s*\(\s*\)", re.IGNORECASE)
        if len(slot.findall(rendered)) != written.count(_PERIOD_SLOT):
            raise AnalysisError("The period could not be placed in the query.")
        # 기간 자리의 필드도 따옴표를 붙인 식별자다(대문자·공백 이름이 다른 컬럼을 가리키지 않게). 자리 문법의 글자는 받지 않는다.
        if any(mark in period.field.name for mark in "{}:"):
            raise AnalysisError("The period field name cannot be used in a period.")
        field = self.column(period.field)
        return slot.sub(lambda _: "{{period:" + field + ":" + span + "}}", rendered)


def written_query(definition: MetricDefinition, tables: Mapping[str, tuple[str, ...]], engine: str, kinds: Kinds) -> str:
    """정의를 소스 엔진의 SELECT 하나로 쓴다. ``tables``는 소스마다 ``table_parts``의 조각이다(각각 따옴표).
    기간은 ``{{period:t.<field>:<기간>}}`` 자리로 남긴다(계획 단계가 경계를 채운다)."""
    writer = _Writer(definition, tables, engine, kinds)
    return writer.rendered(writer.query())


def step_count_query(definition: MetricDefinition, tables: Mapping[str, tuple[str, ...]], engine: str, kinds: Kinds) -> tuple[str, tuple[str, ...]]:
    """단계별 행 수를 세는 SELECT 하나와 그 결과 컬럼들(``_Writer.step_counts``)."""
    writer = _Writer(definition, tables, engine, kinds)
    written, names = writer.step_counts()
    return writer.rendered(written), names


# ---- 이름표 ---------------------------------------------------------------------------------


_MEASURE_WORDS = {
    "ko": {MeasureKind.COUNT: "건수", MeasureKind.COUNT_DISTINCT: "고유 개수", MeasureKind.SUM: "합계", MeasureKind.AVG: "평균",
           MeasureKind.MIN: "최솟값", MeasureKind.MAX: "최댓값"},
    "en": {MeasureKind.COUNT: "Count", MeasureKind.COUNT_DISTINCT: "Distinct count", MeasureKind.SUM: "Total", MeasureKind.AVG: "Average",
           MeasureKind.MIN: "Minimum", MeasureKind.MAX: "Maximum"},
}
_GRAIN_WORDS = {
    "ko": {TimeGrain.DAY: "일", TimeGrain.WEEK: "주", TimeGrain.MONTH: "월", TimeGrain.QUARTER: "분기", TimeGrain.YEAR: "연"},
    "en": {TimeGrain.DAY: "day", TimeGrain.WEEK: "week", TimeGrain.MONTH: "month", TimeGrain.QUARTER: "quarter", TimeGrain.YEAR: "year"},
}


def _field_label(sources: Mapping[str, AnalysisSource], ref: FieldRef) -> str:
    """필드의 보이는 이름: 사용자가 적은 짧은 설명이 있으면 그것, 없으면 이름."""
    source = sources.get(ref.source_id)
    for item in source.metadata.column_metadata if source else ():
        if item.field_name == ref.name and item.description.strip() and len(item.description.strip()) <= 40:
            return item.description.strip()
    return ref.name


def _field_unit(sources: Mapping[str, AnalysisSource], ref: FieldRef) -> str:
    source = sources.get(ref.source_id)
    for item in source.metadata.column_metadata if source else ():
        if item.field_name == ref.name:
            return item.unit.strip()
    return ""


def _measure_label(measure: Measure, sources: Mapping[str, AnalysisSource], locale: str) -> str:
    if measure.kind == MeasureKind.EXPRESSION:
        return str(measure.name)
    word = _MEASURE_WORDS[locale][measure.kind]
    if measure.field is None:
        return word
    field = _field_label(sources, measure.field)
    if locale == "ko":
        return f"{field} {'개수' if measure.kind == MeasureKind.COUNT else word}"
    return f"{word} of {field}"


def labels_for(definition: MetricDefinition, sources: Mapping[str, AnalysisSource], locale: str) -> tuple[dict[str, str], str]:
    """결과 컬럼의 보이는 이름과 카드 제목(한국어: "지역·주문일(월)별 배송비 합계 · 반품률", 영어: "Total of fee · Return rate by
    region and ordered at (month)")."""
    locale = "ko" if locale == "ko" else "en"
    group_names, value_names = result_columns(definition)
    labels: dict[str, str] = {}
    values = [_measure_label(measure, sources, locale) for measure in definition.measures]
    labels.update(zip(value_names, values))
    groups = []
    for group, name in zip(definition.groups, group_names):
        label = _field_label(sources, group.field)
        if group.grain is not None:
            word = _GRAIN_WORDS[locale][group.grain]
            label = f"{label}({word})" if locale == "ko" else f"{label} ({word})"
        labels[name] = label
        groups.append(label)
    value_text = " · ".join(values)
    if not groups:
        return labels, value_text
    if locale == "ko":
        return labels, f"{'·'.join(groups)}별 {value_text}"
    return labels, f"{value_text} by {' and '.join(groups)}"


def _units(definition: MetricDefinition, sources: Mapping[str, AnalysisSource]) -> list[dict[str, Any]]:
    """값 컬럼의 단위 선언: 합계·평균·최솟값·최댓값은 원본 필드의 단위(%는 척도를 모르므로 두지 않는다). 개수·계산 값은 없다."""
    _, value_names = result_columns(definition)
    declared = []
    for measure, name in zip(definition.measures, value_names):
        if measure.kind in (MeasureKind.SUM, MeasureKind.AVG, MeasureKind.MIN, MeasureKind.MAX) and measure.field is not None:
            unit = _field_unit(sources, measure.field)
            if unit and unit not in ("%", "%p"):
                declared.append({"column": name, "unit": unit})
    return declared


# ---- 미리 보기 -----------------------------------------------------------------------------


class _NoModel:
    """빌더는 모델을 부르지 않는다. 부르면 버그다."""

    def complete_json(self, *_: Any, **__: Any) -> Any:
        raise AnalysisError("The metric builder does not call a model.")


def _chart_request(definition: MetricDefinition, group_names: Sequence[str], value_names: Sequence[str]) -> dict[str, Any]:
    """차트 단계에 넘길 요청: 첫 기준이 가로축, 둘째 기준이 계열(단계 차트는 기준 모두가 단계), 값들이 세로축."""
    request: dict[str, Any] = {"type": definition.chart.value.lower()}
    if definition.chart == BuilderChart.TABLE:
        return request
    request["y"] = list(value_names)
    if group_names:
        if definition.chart in _HIERARCHY_CHARTS:
            request["hierarchy"] = list(group_names)
        else:
            request["x"] = group_names[0]
            if len(group_names) > 1:
                request["series"] = group_names[1]
    return request


def _step_counts(definition: MetricDefinition, sources: Mapping[str, AnalysisSource], tables: Mapping[str, tuple[str, ...]],
                 kinds: Kinds, now: Any) -> dict[str, int] | None:
    """단계별 남는 행 수(미리 보기의 빈칸 아래 숫자). 세지 못하면 None이다(미리 보기 자체는 그대로 보인다)."""
    from analysis_agent import PlannerCatalog, planner_source_from_metadata
    from analysis_engine import AnalysisEngine
    from llm_provider import LlmError
    from sql_planning import SqlPlanningModel

    try:
        planner = SqlPlanningModel(_NoModel(), sources, clock=lambda: now)  # type: ignore[arg-type]
        statement, names = step_count_query(definition, tables, planner.engine, kinds)
        catalog = PlannerCatalog(tuple(planner_source_from_metadata(sources[source_id].metadata) for source_id in definition.source_ids()))
        plan, _ = planner.plan_written_query(catalog, {"sql": statement, "shape": "value"})
        rows = AnalysisEngine().execute_page(plan, sources, 0, include_row_count=False).rows
    except (AnalysisError, LlmError, ValueError):
        return None
    if len(rows) != 1:
        return None
    counts = {}
    for name in names:
        value = rows[0].get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
            return None
        counts[name] = int(value)
    return counts


def _document_step_counts(definition: MetricDefinition, sources: Mapping[str, AnalysisSource], now: Any) -> dict[str, int] | None:
    from mongo_card import step_counts

    return step_counts(definition, sources, now)


@dataclass(frozen=True)
class _Planned:
    """요청 하나에서 코드가 쓴 질의를 계획까지 마친 것(미리 보기와 비용 추정이 같은 질의를 본다)."""

    definition: MetricDefinition
    locale: str
    sources: Mapping[str, AnalysisSource]
    kinds: Kinds
    now: Any
    engine: str
    tables: Mapping[str, tuple[str, ...]]
    plan: Any
    definitions: Mapping[str, Any]
    group_names: tuple[str, ...]
    value_names: tuple[str, ...]


def _planned(payload: Any) -> _Planned:
    """``{definition, sources:[{metadata, execution}], locale?, requestedAt?}``를 읽어 질의를 쓰고 계획한다(실행 없음)."""
    from analysis_agent import PlannerCatalog, planner_source_from_metadata
    from llm_provider import LlmError
    from sidecar_protocol import analysis_sources_from_payload, requested_at_from_payload
    from query_cost import billed_per_query
    from sql_planning import SqlPlanningModel
    from sql_runner import table_names
    from user_time import user_now

    if not isinstance(payload, Mapping):
        raise AnalysisError("Metric preview request must be an object.")
    definition = metric_definition_from_payload(payload.get("definition"))
    locale = "ko" if payload.get("locale") == "ko" else "en"
    sources = analysis_sources_from_payload(payload)
    # 기준 시각은 요청당 한 번(상대 기간 계산). 데스크톱은 보내지 않고 테스트·재현이 정한다.
    now = requested_at_from_payload(payload) or user_now()
    from mongo_planning import MongoPlanningModel, is_document_project

    document = is_document_project(sources)
    if document:
        # MongoDB 컬렉션: 코드가 집계를 쓰고(mongo_card) 채팅 답과 같은 단계로 계획한다. 정의 검사는 집계를 쓰며 한다.
        from mongo_card import written_pipeline

        if set(sources) != {definition.source_id}:
            raise AnalysisError("A card reads exactly the collection it names.")
        kinds: Kinds = {}
        tables: dict[str, tuple[str, ...]] = {}
        mongo_planner = MongoPlanningModel(_NoModel(), sources, clock=lambda: now)  # type: ignore[arg-type]
        engine = "mongodb"
        body: dict[str, Any] = {"collection": str(sources[definition.source_id].table),
                                "pipeline": written_pipeline(definition, sources[definition.source_id])}
    else:
        kinds = checked_definition(definition, sources)
        planner = SqlPlanningModel(_NoModel(), sources, clock=lambda: now)  # type: ignore[arg-type]
        engine = planner.engine
        names = table_names(sources)
        tables = {source_id: table_parts(sources[source_id], names[source_id]) for source_id in definition.source_ids()}
        body = {"sql": written_query(definition, tables, planner.engine, kinds)}
    group_names, value_names = result_columns(definition)
    first_time = bool(definition.groups) and definition.groups[0].grain is not None
    answer: dict[str, Any] = {
        **body,
        "shape": "value" if not definition.groups else ("timeseries" if first_time else "ranking"),
        "valueColumn": value_names[0],
        "columnUnits": _units(definition, sources),
    }
    times = [{"column": name, "kind": "TIME", "unit": group.grain.value}
             for group, name in zip(definition.groups, group_names) if group.grain is not None]
    if times:
        answer["columnTimes"] = times
    if first_time:
        answer["timeColumn"] = group_names[0]
    catalog = PlannerCatalog(tuple(planner_source_from_metadata(sources[source_id].metadata) for source_id in definition.source_ids()))
    try:
        if document:
            plan, definitions = mongo_planner.plan_written_pipeline(catalog, answer)
        else:
            # 클라우드는 넣을 때 값 질의 하나만 청구된다: 계획 중 데이터 범위 읽기와 저장되는 이전 기간 비교 질의를 만들지 않는다.
            plan, definitions = planner.plan_written_query(catalog, answer, compare_previous=not billed_per_query(planner.engine))
    except LlmError as error:
        raise AnalysisError(error.reason or "The metric could not be planned.") from error
    return _Planned(definition, locale, sources, kinds, now, engine, tables, plan, definitions,
                    tuple(group_names), tuple(value_names))


def metric_preview_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """``metric-preview`` sidecar 명령: ``{definition, sources:[{metadata, execution}], locale?, requestedAt?}`` → 계획·결과·차트·단계 수.

    결과 문서는 채팅 답의 결과와 같은 모양이다(``chartSpec``, ``planning.sqlChecks.definitions``의 적용 기간). 데스크톱은
    이것으로 미리 보기를 보이고, 카드로 넣을 때 같은 계획과 결과를 저장한다. 갱신은 저장된 계획을 다시 실행한다.
    ``steps``는 단계마다 남는 행 수(``rows``, 이었으면 ``joinedRows``, 조건이 있으면 ``keptRows``, 기준이 있으면 ``groups``)이고
    세지 못하면 null이다. 질의마다 요금이 붙는 엔진(클라우드)은 세지 않는다(질의 하나가 더 청구된다. 편집기도 보이지 않는다)."""
    from analysis_engine import AnalysisEngine
    from answer_text import column_display, key_columns
    from chart_builder import build_chart
    from query_cost import billed_per_query
    from sidecar import previous_value
    from sidecar_protocol import chart_spec_payload, plan_payload, result_payload

    planned = _planned(payload)
    definition, sources, plan = planned.definition, planned.sources, planned.plan
    group_names, value_names, definitions = planned.group_names, planned.value_names, planned.definitions
    result = AnalysisEngine().execute_page(plan, sources, 0, include_row_count=False)
    whole = result.whole()
    labels, title = labels_for(definition, sources, planned.locale)
    meanings, units = column_display(plan, whole, sources)
    request = _chart_request(definition, group_names, value_names)
    spec = build_chart(whole, plan, request, labels, units, title, key_columns(plan, whole, sources), meanings=meanings)
    spec = replace(spec, title=title)
    if spec.kind == "metric":
        previous = previous_value(value_names[0], plan, sources)
        if previous is not None:
            spec = replace(spec, comparison=previous)
    document = result_payload(result)
    document["chartSpec"] = chart_spec_payload(spec)
    document["planning"] = {"sqlChecks": {"definitions": dict(definitions)}, "builder": definition_payload(definition)}
    return {
        "definition": definition_payload(definition),
        "plan": plan_payload(plan),
        "result": document,
        "title": title,
        "steps": None if billed_per_query(planned.engine)
        else _document_step_counts(definition, sources, planned.now) if planned.engine == "mongodb"
        else _step_counts(definition, sources, planned.tables, planned.kinds, planned.now),
    }


def metric_estimate_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """``metric-estimate`` sidecar 명령(``metric-preview``와 같은 요청) → ``{"estimate": 비용 추정 | null}``.

    카드로 넣을 때 실행할 값 질의를 실행하지 않고 비용만 추정한다(``query_cost``). 클라우드에서는 넣을 때 단계별 행 수를
    세지 않으므로 청구되는 질의는 이것 하나다. 질의마다 요금이 붙지 않는 엔진이면 null이다."""
    from query_cost import estimate

    planned = _planned(payload)
    statement = str(planned.plan.operations[0].parameters.get("statement", ""))
    scoped = {source_id: planned.sources[source_id] for source_id in planned.plan.source_ids if source_id in planned.sources}
    return {"estimate": estimate(planned.engine, scoped, [statement])}
