"""답이 어떤 기준으로 계산됐는지 질의에서 읽어낸 사실(``planning.criteria``).

화면이 "조건·집계·묶음·정렬"을 항목으로 보이게 하는 근거다. 모델의 설명이 아니라 실행한 SQL을 sqlglot으로 읽은 것이므로
질의와 다르게 말할 수 없다. 읽을 수 있는 단순한 형태만 항목으로 만들고(컬럼과 값의 비교, IN, LIKE, NULL, BETWEEN),
함수·부분 질의가 낀 조건은 항목으로 풀지 않고 ``otherFilters`` 개수로만 남긴다: 풀지 못한 것을 풀었다고 말하지 않는다.
집계는 대상이 컬럼 하나가 아니어도(``SUM(quantity * unit_price - discount)``) 질의에 적힌 식 그대로 ``expression``에 싣는다.
컬럼과 식은 질의에 적힌 대로 옮긴다(``o.status``, 따옴표 안의 값 포함): 줄이거나 고쳐 쓰면 다른 계산이 같은 기준으로 보인다.
이름을 모르는 집계 함수, 너무 긴 식, 개수 상한을 넘는 집계는 ``otherAggregates`` 개수로 남긴다: 빠진 집계가 없는 것처럼 보이지 않는다.
계산 단계가 둘 이상(CTE·부분 질의)이면 ``steps``에 그 수를 적어 화면이 "집계 쿼리에서 확인"을 안내하게 한다.
읽지 못하면(구문 오류 등) None이며, 그때 화면은 이 항목들을 보이지 않는다.
"""
from __future__ import annotations

from typing import Any, TypedDict

from analysis_limits import MAX_ANSWER_ROWS

MAX_FILTERS = 6
MAX_AGGREGATES = 4
MAX_GROUPS = 4
MAX_VALUE_CHARACTERS = 40
MAX_EXPRESSION_CHARACTERS = 200
_DIALECTS = {"duckdb": "duckdb", "sqlite": "sqlite", "postgresql": "postgres", "mysql": "mysql", "mariadb": "mysql", "sqlserver": "tsql", "bigquery": "bigquery"}
_AGGREGATES = {"Sum": "SUM", "Avg": "AVG", "Count": "COUNT", "Min": "MIN", "Max": "MAX"}


class FilterCriterion(TypedDict):
    field: str
    operator: str  # EQ NE GT GTE LT LTE IN LIKE IS_NULL NOT_NULL BETWEEN
    value: str | None


class _AggregateCriterion(TypedDict):
    function: str  # SUM AVG COUNT MIN MAX
    field: str | None  # COUNT(*)와 식 위의 집계는 None
    distinct: bool


class AggregateCriterion(_AggregateCriterion, total=False):
    expression: str  # 대상이 컬럼 하나가 아닐 때 질의에 적힌 식 그대로


class OrderCriterion(TypedDict):
    field: str
    direction: str  # ASC DESC


class QueryCriteria(TypedDict):
    filters: list[FilterCriterion]
    otherFilters: int
    aggregates: list[AggregateCriterion]
    otherAggregates: int
    groupBy: list[str]
    orderBy: list[OrderCriterion]
    limit: int | None
    steps: int


def query_criteria(statement: str, engine: str) -> QueryCriteria | None:
    """``statement``(실행한 SELECT)의 기준 항목. 읽을 수 없으면 None."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import ParseError, TokenError

    dialect = _DIALECTS.get(engine, engine)
    try:
        trees = [tree for tree in sqlglot.parse(statement, read=dialect) if tree is not None]
    except (ParseError, TokenError, ValueError):
        return None
    if len(trees) != 1:
        return None
    tree = trees[0]
    selects = list(tree.find_all(exp.Select))
    if not selects:
        return None
    filters: list[FilterCriterion] = []
    other = 0
    aggregates: list[AggregateCriterion] = []
    other_aggregates = 0
    groups: list[str] = []
    for select in selects:
        where = select.args.get("where")
        for condition in (_conjuncts(where.this) if where is not None else ()):
            item = _filter(condition)
            if item is None:
                other += 1
            elif item not in filters:
                filters.append(item)
        for node in select.expressions:
            # 이 SELECT의 집계만, 가장 바깥 것만 센다: 부분 질의의 집계는 그 SELECT 차례에 세고, 집계 안의 집계는 바깥 식에 이미 적힌다.
            for func in node.find_all(exp.AggFunc):
                if func.find_ancestor(exp.Select) is not select or func.find_ancestor(exp.AggFunc) is not None:
                    continue
                aggregate = _aggregate(func, dialect)
                if aggregate is None:
                    other_aggregates += 1
                elif aggregate not in aggregates:
                    aggregates.append(aggregate)
        group = select.args.get("group")
        for item in (group.expressions if group is not None else ()):
            name = _output_name(item, select)
            if name is not None and name not in groups:
                groups.append(name)
    # 순서와 개수는 바깥(결과를 내는) SELECT의 것이다.
    outer = tree if isinstance(tree, exp.Select) else next(iter(tree.find_all(exp.Select)), None)
    order: list[OrderCriterion] = []
    ordered = outer.args.get("order") if outer is not None else None
    for item in (ordered.expressions if ordered is not None else ()):
        name = _output_name(item.this, outer)
        if name is not None:
            order.append({"field": name, "direction": "DESC" if item.args.get("desc") else "ASC"})
    limit_node = outer.args.get("limit") if outer is not None else None
    limit = None
    if limit_node is not None and isinstance(limit_node.expression, exp.Literal) and limit_node.expression.is_int:
        limit = int(limit_node.expression.this)
        if limit >= MAX_ANSWER_ROWS:
            limit = None  # 시스템 상한 이상의 개수 제한은 사용자가 정한 기준이 아니라 안전 한도다: 보이지 않는다.
    return {"filters": filters[:MAX_FILTERS], "otherFilters": other + max(0, len(filters) - MAX_FILTERS),
            "aggregates": aggregates[:MAX_AGGREGATES], "otherAggregates": other_aggregates + max(0, len(aggregates) - MAX_AGGREGATES),
            "groupBy": groups[:MAX_GROUPS], "orderBy": order[:2], "limit": limit, "steps": len(selects)}


def group_outputs(statement: str, engine: str) -> list[str]:
    """바깥 SELECT의 출력 컬럼 중 GROUP BY로 묶은 것(묶음 기준 값: 연도·번호·이름)의 출력 이름. 묶음 컬럼을 별칭으로 내거나
    번호(``GROUP BY 1``)·별칭으로 묶어도 출력 이름으로 찾는다. 읽을 수 없으면 빈 목록."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import ParseError, TokenError

    try:
        tree = sqlglot.parse_one(statement, read=_DIALECTS.get(engine, engine))
    except (ParseError, TokenError, ValueError):
        return []
    outer = tree if isinstance(tree, exp.Select) else next(iter(tree.find_all(exp.Select)), None)
    group = outer.args.get("group") if outer is not None else None
    if group is None:
        return []
    outputs = list(outer.expressions)
    keys: set[str] = set()
    for item in group.expressions:
        if isinstance(item, exp.Literal) and item.is_int and 1 <= int(item.this) <= len(outputs):
            keys.add(_label(outputs[int(item.this) - 1]) or "")
        else:
            keys.add(item.sql().lower())
    found = []
    for output in outputs:
        inner = output.this if isinstance(output, exp.Alias) else output
        name = _label(output)
        if name and (name in keys or inner.sql().lower() in keys or name.lower() in keys):
            found.append(name)
    return found


def _output_name(node: Any, select: Any) -> str | None:
    """GROUP BY·ORDER BY 항목이 가리키는 이름. 컬럼은 그 이름, 번호(``ORDER BY 2``)는 그 번호 자리의 출력 이름,
    집계 같은 식은 같은 식을 내는 출력의 이름(없으면 식 글). 항목을 조용히 빼지 않는다: 빼면 정렬·묶음 기준이 실제보다 적게 보인다."""
    from sqlglot import exp

    if isinstance(node, exp.Column):
        return _column(node)
    outputs = list(select.expressions) if select is not None else []
    if isinstance(node, exp.Literal) and node.is_int:
        position = int(node.this)
        return _label(outputs[position - 1]) if 1 <= position <= len(outputs) else None
    for output in outputs:
        if (output.this if isinstance(output, exp.Alias) else output) == node:
            return _label(output)
    return node.sql()[:MAX_VALUE_CHARACTERS] if isinstance(node, exp.Func) else None


def _label(output: Any) -> str | None:
    """출력 항목의 이름: 별칭·컬럼 이름, 둘 다 아닌 식은 식 글."""
    from sqlglot import exp

    if isinstance(output, (exp.Alias, exp.Column)):
        return output.alias_or_name or None
    return output.sql()[:MAX_VALUE_CHARACTERS]


def _column(node: Any) -> str:
    """컬럼을 질의에 적힌 대로(``o.status``). 테이블 이름·별칭을 떼지 않는다: 떼면 조인 양쪽의 같은 이름 컬럼이 하나로 보인다."""
    return ".".join(part.name for part in node.parts)


def _conjuncts(node: Any) -> list[Any]:
    """AND로 이어진 조건들(괄호는 벗긴다)."""
    from sqlglot import exp

    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _conjuncts(node.this) + _conjuncts(node.expression)
    return [node]


def _text(node: Any) -> str | None:
    from sqlglot import exp

    if isinstance(node, exp.Literal):
        return str(node.this)[:MAX_VALUE_CHARACTERS]
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        return ("-" + str(node.this.this))[:MAX_VALUE_CHARACTERS]
    return None


def _filter(node: Any) -> FilterCriterion | None:
    from sqlglot import exp

    comparisons = {exp.EQ: "EQ", exp.NEQ: "NE", exp.GT: "GT", exp.GTE: "GTE", exp.LT: "LT", exp.LTE: "LTE", exp.Like: "LIKE"}
    flipped = {"GT": "LT", "GTE": "LTE", "LT": "GT", "LTE": "GTE"}
    if isinstance(node, exp.Not):
        inner = node.this
        if isinstance(inner, exp.Is) and isinstance(inner.this, exp.Column) and isinstance(inner.expression, exp.Null):
            return {"field": _column(inner.this), "operator": "NOT_NULL", "value": None}
        return None
    for kind, operator in comparisons.items():
        if isinstance(node, kind):
            left, right = node.this, node.expression
            if isinstance(left, exp.Column) and _text(right) is not None:
                return {"field": _column(left), "operator": operator, "value": _text(right)}
            if isinstance(right, exp.Column) and _text(left) is not None and operator != "LIKE":
                return {"field": _column(right), "operator": flipped.get(operator, operator), "value": _text(left)}
            return None
    if isinstance(node, exp.Is) and isinstance(node.this, exp.Column) and isinstance(node.expression, exp.Null):
        return {"field": _column(node.this), "operator": "IS_NULL", "value": None}
    if isinstance(node, exp.In) and isinstance(node.this, exp.Column) and node.expressions:
        values = [_text(item) for item in node.expressions]
        if all(value is not None for value in values):
            return {"field": _column(node.this), "operator": "IN", "value": ", ".join(str(value) for value in values[:5])[:MAX_VALUE_CHARACTERS]}
    if isinstance(node, exp.Between) and isinstance(node.this, exp.Column):
        low, high = _text(node.args.get("low")), _text(node.args.get("high"))
        if low is not None and high is not None:
            return {"field": _column(node.this), "operator": "BETWEEN", "value": f"{low} ~ {high}"[:MAX_VALUE_CHARACTERS]}
    return None


def _aggregate(node: Any, dialect: str) -> AggregateCriterion | None:
    """집계 하나의 항목. 이름을 모르는 집계 함수이거나 식이 너무 길면 None이며, 부르는 쪽이 개수로 남긴다."""
    from sqlglot import exp

    name = _AGGREGATES.get(type(node).__name__)
    if name is None:
        return None
    target = node.this
    distinct = isinstance(target, exp.Distinct)
    if distinct:
        target = target.expressions[0] if target.expressions else None
    if isinstance(target, exp.Star) or target is None:
        return {"function": name, "field": None, "distinct": distinct}
    if isinstance(target, exp.Column):
        return {"function": name, "field": _column(target), "distinct": distinct}
    # 식 위의 집계: 질의에 적힌 식 그대로다. 줄이거나 고쳐 쓰지 않는다.
    text = target.sql(dialect=dialect)
    if not text or len(text) > MAX_EXPRESSION_CHARACTERS:
        return None
    return {"function": name, "field": None, "distinct": distinct, "expression": text}
