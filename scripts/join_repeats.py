"""합계·평균·건수가 join 때문에 같은 행을 여러 번 더하는지: 어느 집계를 확인할지 고르고, 확인할 질의를 만든다(``sql_planning``이 실행한다).

키 하나가 표에서 되풀이되는지만 보면 조건이 붙은 join(``AND i.category = 'toy'``), 키가 둘인 join, CTE로 거른 표를 판단할 수 없다.
그래서 질의가 읽는 바로 그 행(FROM·JOIN·WHERE)에서, 값을 내는 표의 행 하나가 한 묶음 안에 몇 번 들어가는지 센다.
값이 join 결과를 그대로 넘기는 CTE·파생 표를 거쳐 왔으면 그 안의 표까지 따라가, 거기서 붙인 행 번호를 집계까지 들고 나온다.
모든 질의에 그 확인을 하면 시간이 두 배가 되므로, 이어진 표의 키가 고유하면(``unique``) 되풀이될 수 없는 것으로 보고 건너뛴다.
이 모듈은 데이터를 읽지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Collection, Mapping, Sequence

ROW = "aida_row"
# 집계하는 SELECT에서 값을 내는 표까지 지나는 별칭들(바깥부터).
Path = tuple[str, ...]


@dataclass(frozen=True)
class RepeatedTotal:
    """확인할 집계 하나. ``probe``는 같은 행이 한 묶음에 들어간 최대 횟수를 내는 질의다."""

    # ``probe``가 None이면 값이 온 길을 따라갈 수 없어 확인할 수 없는 것이다.
    # 값을 내는 표와, 그 행을 되풀이할 수 있는 표와 그 join 키(키 없이 붙였으면 None). 화면과 모델에게 쓰는 이름이다.
    valued: tuple[str, ...]
    by: str
    column: str | None
    counts: bool
    probe: str | None


def repeated_totals(tree: Any, dialect: str, base_table: Callable[[Any], str | None], columns: Mapping[str, Collection[str]],
                    unique: Callable[[str, str], bool]) -> list[RepeatedTotal]:
    """``base_table(표 마디)``는 카탈로그 표의 이름(CTE면 None), ``columns``는 그 이름 → 컬럼들(소문자), ``unique(표, 컬럼)``은 값이 있는
    행에서 그 컬럼이 고유한지."""
    from sqlglot import exp

    found: dict[str, RepeatedTotal] = {}
    for select in tree.find_all(exp.Select):
        scope = _Scope(select, base_table, columns)
        for total in select.find_all(exp.Sum, exp.Avg, exp.Count):
            if total.find_ancestor(exp.Select) is not select or total.find(exp.Distinct) or total.this is None or isinstance(total.this, exp.Star):
                continue
            if total.this.find(exp.AggFunc) is not None:
                continue
            source = _source(scope, [total.this], unique)
            if source is None or source.repeated is None:
                continue
            probe = _probe(tree, select, total, source.paths, dialect) if source.traced else None
            counts, key = isinstance(total, exp.Count), probe or repr(source.repeated)
            # 확인 질의가 같은 집계는 한 번만 확인한다. 건수는 알리기만 하므로, 합계·평균이 함께 있으면 그쪽으로 남긴다.
            if key not in found or found[key].counts and not counts:
                by, column, valued = source.repeated
                found[key] = RepeatedTotal(valued, by, column, counts, probe)
    return sorted(found.values(), key=lambda item: item.counts)


@dataclass(frozen=True)
class _Source:
    """더하는 값이 온 행들. ``repeated``는 그 행을 되풀이할 수 있는 표와 그 키, 값을 내는 표들(되풀이될 수 없으면 None),
    ``traced``는 그 행까지 따라갈 수 있었는지."""

    paths: frozenset[Path]
    repeated: tuple[str, str | None, tuple[str, ...]] | None
    traced: bool = True


def _source(scope: "_Scope", values: Collection[Any], unique: Callable[[str, str], bool], above: tuple[int, ...] = ()) -> _Source | None:
    """``scope``에서 읽은 식들의 값이 온 행. 값이 되는 컬럼이 없거나 그 컬럼이 어느 표의 것인지 모르면 None."""
    named = [(scope.owner(column), column) for value in values for column in _valued_columns(value)]
    if not named or any(owner is None for owner, _ in named):
        return None
    owners = frozenset(owner for owner, _ in named)
    reached = scope.repeating(owners, unique)
    repeated = (scope.label(reached[0]), reached[1], tuple(sorted(scope.label(owner) for owner in owners))) if reached is not None else None
    paths: set[Path] = set()
    traced = True
    for owner in sorted(owners):
        inside = _inside(scope, owner, [column for alias, column in named if alias == owner], unique, above)
        if inside is None or inside.repeated is None:
            paths.add((owner,))
            continue
        paths.update((owner, *path) for path in inside.paths)
        repeated, traced = repeated or inside.repeated, traced and inside.traced
    return _Source(frozenset(paths), repeated, traced)


def _inside(scope: "_Scope", alias: str, columns: Collection[Any], unique: Callable[[str, str], bool], above: tuple[int, ...]) -> _Source | None:
    """``alias``가 읽은 행을 그대로 넘기는 CTE·파생 표면, 그 안에서 ``columns``의 값이 온 행. 표이거나 묶어서 새 행을 만든 것이면 None."""
    from sqlglot import exp

    query, names = _derived(scope.relations[alias]) if scope.is_derived(alias) else (None, [])
    if query is None or id(query) in above:
        return None
    above = (*above, id(query))
    if isinstance(query, exp.SetOperation):
        if query.args.get("distinct"):
            return None
        # 이어 붙인 갈래마다의 행에는 번호를 함께 붙일 수 없다: 한 갈래라도 되풀이될 수 있으면 확인하지 못한 것이다.
        branches = [branch for branch in _branches(query) if isinstance(branch, exp.Select)]
        order = names or [_name(item.alias_or_name) for item in (branches[0].expressions if branches else [])]
        places = [order.index(_name(column.name)) if _name(column.name) in order else None for column in columns]
        for branch in branches:
            source = _passed(scope.of(branch), [_output(branch, [], place) if place is not None else None for place in places], unique, above)
            if source is not None and source.repeated is not None:
                return _Source(frozenset(), source.repeated, False)
        return None
    return _passed(scope.of(query), [_output(query, names, _name(column.name)) for column in columns], unique, above)


def _passed(scope: "_Scope", values: Sequence[Any], unique: Callable[[str, str], bool], above: tuple[int, ...]) -> _Source | None:
    """행을 그대로 넘기는 SELECT의 출력 식들(모르는 것은 None)이 온 행. 어느 식인지 모르는데 되풀이될 수 있는 join이 있으면 따라가지 못한 것이다."""
    from sqlglot import exp

    query = scope.select
    distinct = query.args.get("distinct")
    if query.args.get("group") is not None or (distinct is not None and distinct.args.get("on") is not None) \
            or any(item.find(exp.AggFunc) is not None and item.find(exp.Window) is None for item in query.expressions):
        return None
    if all(value is not None for value in values):
        if any(value.find(exp.Window) is not None for value in values) or not any(_valued_columns(value) for value in values):
            return None
        source = _source(scope, values, unique, above)
        if source is not None:
            return source
    for alias in scope.relations if len(scope.relations) > 1 else ():
        reached = scope.repeating(frozenset({alias}), unique)
        if reached is not None:
            return _Source(frozenset(), (scope.label(reached[0]), reached[1], (scope.label(alias),)), False)
    return None


def _derived(node: Any) -> tuple[Any, list[str]]:
    """파생 표나 CTE의 질의와, 그것이 따로 이름 붙인 컬럼들. 표나 표 함수면 (None, [])."""
    from sqlglot import exp

    renamed = [_name(name) for name in node.alias_column_names]
    if isinstance(node, exp.Subquery):
        query = node.unnest()
        return (query if isinstance(query, exp.Query) else None), renamed
    if isinstance(node, exp.Table):
        for cte in node.root().find_all(exp.CTE):
            if _name(cte.alias) == _name(node.name):
                query = cte.this.unnest() if isinstance(cte.this, exp.Subquery) else cte.this
                return (query if isinstance(query, exp.Query) else None), renamed or [_name(name) for name in cte.alias_column_names]
    return None, []


def _branches(query: Any) -> list[Any]:
    from sqlglot import exp

    query = query.unnest() if isinstance(query, exp.Subquery) else query
    return [*_branches(query.left), *_branches(query.right)] if isinstance(query, exp.SetOperation) else [query]


def _output(query: Any, names: Sequence[str], wanted: str | int) -> Any:
    """SELECT가 ``wanted``(이름이나 자리)로 내보내는 식. ``*``로 내보냈으면 그 이름의 컬럼. 알 수 없으면 None."""
    from sqlglot import exp

    stars = [item for item in query.expressions if item.is_star]
    if names or isinstance(wanted, int):
        place = wanted if isinstance(wanted, int) else names.index(wanted) if wanted in names else -1
        return query.expressions[place].unalias() if not stars and 0 <= place < len(query.expressions) else None
    found = [item.unalias() for item in query.expressions if not item.is_star and _name(item.alias_or_name) == wanted]
    if found or not stars:
        return found[0] if len(found) == 1 else None
    if len(stars) > 1 or any(stars[0].find(exp.Star).args.get(key) for key in ("except", "except_", "replace", "rename")):
        return None
    return exp.column(wanted, table=stars[0].table or None if isinstance(stars[0], exp.Column) else None)


def _name(value: Any) -> str:
    return str(value or "").lower()


def _valued_columns(value: Any) -> list[Any]:
    """값이 되는 컬럼들. ``CASE``·``IF``의 조건에만 쓰인 컬럼은 무엇을 더할지 고를 뿐 더해지는 값이 아니다."""
    from sqlglot import exp

    if isinstance(value, exp.Column):
        return [value]
    if isinstance(value, exp.Case):
        branches = [branch.args.get("true") for branch in value.args.get("ifs") or []] + [value.args.get("default")]
        return [column for branch in branches if branch is not None for column in _valued_columns(branch)]
    if isinstance(value, exp.If):
        return [column for key in ("true", "false") if value.args.get(key) is not None for column in _valued_columns(value.args[key])]
    return [column for child in value.iter_expressions() for column in _valued_columns(child)]


def _conjuncts(condition: Any) -> list[Any]:
    from sqlglot import exp

    if condition is None:
        return []
    condition = condition.unnest()
    return [*_conjuncts(condition.left), *_conjuncts(condition.right)] if isinstance(condition, exp.And) else [condition]


class _Scope:
    """SELECT 하나가 읽는 표들과, 그 표들을 잇는 같음 조건."""

    def __init__(self, select: Any, base_table: Callable[[Any], str | None], columns: Mapping[str, Collection[str]]) -> None:
        from sqlglot import exp

        self.select = select
        self.of = lambda query: _Scope(query, base_table, columns)
        source = select.args.get("from")
        joins = select.args.get("joins") or []
        self.relations: dict[str, Any] = {_name(node.alias_or_name): node for node in [*([source.this] if source is not None else []), *(join.this for join in joins)]}
        self._base = {alias: base_table(node) if isinstance(node, exp.Table) else None for alias, node in self.relations.items()}
        self._columns = {alias: columns.get(base) if base is not None else set(_derived(node)[1]) or _projected(self._query(node)) for (alias, node), base
                         in zip(self.relations.items(), self._base.values())}
        where = select.args.get("where")
        self._conditions = _conjuncts(where.this if where is not None else None)
        # (한쪽 표, 컬럼, 다른 쪽 표)를 두 방향으로.
        self._equal: list[tuple[str, str, str]] = []
        before = [_name(source.this.alias_or_name)] if source is not None else []
        for join in joins:
            alias = _name(join.this.alias_or_name)
            self._conditions.extend(_conjuncts(join.args.get("on")))
            for shared in join.args.get("using") or []:
                holders = [other for other in before if self._columns.get(other) is None or _name(shared.name) in self._columns[other]]
                for other in holders[:1]:
                    self._equal.extend([(alias, shared.name, other), (other, shared.name, alias)])
            before.append(alias)
        for condition in self._conditions:
            if isinstance(condition, exp.EQ) and isinstance(condition.this, exp.Column) and isinstance(condition.expression, exp.Column):
                left, right = self.owner(condition.this), self.owner(condition.expression)
                if left and right and left != right:
                    self._equal.extend([(left, condition.this.name, right), (right, condition.expression.name, left)])

    def owner(self, column: Any) -> str | None:
        """그 컬럼이 속한 표의 별칭. 한정하지 않은 이름은 그것을 가진 표가 하나뿐일 때만 안다."""
        if column.table:
            return _name(column.table) if _name(column.table) in self.relations else None
        if len(self.relations) == 1:
            return next(iter(self.relations))
        holders = [alias for alias, names in self._columns.items() if names is None or _name(column.name) in names]
        return holders[0] if len(holders) == 1 else None

    def is_derived(self, alias: str) -> bool:
        return self._base[alias] is None

    def label(self, alias: str) -> str:
        return self._base[alias] or self.relations[alias].name or alias

    def repeating(self, valued: frozenset[str], unique: Callable[[str, str], bool]) -> tuple[str, str | None] | None:
        """``valued``에서 같음 조건을 따라가며 만나는 표 중 행을 되풀이할 수 있는 첫 표와 그 키. 모두 키가 고유하면 None."""
        reached = set(valued)
        while len(reached) < len(self.relations):
            keys: dict[str, list[str]] = {}
            for alias, column, other in self._equal:
                if alias not in reached and other in reached:
                    keys.setdefault(alias, []).append(column)
            if not keys:
                return next(alias for alias in self.relations if alias not in reached), None
            for alias, names in keys.items():
                base = self._base[alias]
                if not (any(unique(base, name) for name in names) if base is not None else _reduced(self._query(self.relations[alias]), names)):
                    return alias, names[0]
                reached.add(alias)
        return None

    @staticmethod
    def _query(node: Any) -> Any:
        """파생 표의 SELECT(CTE면 그 정의). 표 함수 같은 그 밖의 것은 None."""
        from sqlglot import exp

        if isinstance(node, exp.Subquery):
            return node.this if isinstance(node.this, exp.Select) else None
        if isinstance(node, exp.Table):
            for cte in node.root().find_all(exp.CTE):
                if _name(cte.alias) == _name(node.name):
                    return cte.this if isinstance(cte.this, exp.Select) else None
        return None


def _projected(query: Any) -> set[str] | None:
    if query is None or query.is_star:
        return None
    return {_name(item.alias_or_name) for item in query.expressions}


def _reduced(query: Any, names: Collection[str]) -> bool:
    """파생 표가 ``names``마다 한 행으로 줄인 것인지(그 컬럼들로만 묶었거나, 그 컬럼들만 DISTINCT로 골랐거나, 한 행뿐이다)."""
    from sqlglot import exp

    if query is None or query.is_star:
        return False
    wanted = {_name(name) for name in names}
    group = query.args.get("group")
    if group is not None:
        if any(group.args.get(key) for key in ("rollup", "cube", "grouping_sets")):
            return False
        keys = [_output_of(query, item) for item in group.expressions]
        return None not in keys and set(keys) <= wanted
    if query.args.get("distinct") is not None:
        return {_name(item.alias_or_name) for item in query.expressions} <= wanted
    return all(item.find(exp.AggFunc) is not None and item.find(exp.Window) is None for item in query.expressions)


def _output_of(query: Any, key: Any) -> str | None:
    """묶는 식이 나가는 출력 이름(출력에 없으면 None)."""
    grouped = _group_expression(query, key)
    return next((_name(item.alias_or_name) for item in query.expressions if item.unalias() == grouped), None)


def _group_expression(select: Any, key: Any) -> Any:
    """``GROUP BY 1``과 출력 별칭을 그 식으로."""
    from sqlglot import exp

    if isinstance(key, exp.Literal) and not key.is_string:
        position = int(key.this) - 1
        return select.expressions[position].unalias() if 0 <= position < len(select.expressions) else key
    if isinstance(key, exp.Column) and not key.table:
        return next((item.this for item in select.expressions if isinstance(item, exp.Alias) and _name(item.alias) == _name(key.name)), key)
    return key


def _probe(tree: Any, select: Any, total: Any, paths: Collection[Path], dialect: str) -> str:
    """값을 내는 표마다 행 번호를 붙이고, 질의의 FROM·JOIN·WHERE를 그대로 읽어 (행, 묶음)마다 값이 몇 번 더해지는지의 최댓값."""
    from sqlglot import exp

    outer = total.parent
    counted = [exp.Not(this=exp.Is(this=exp.Paren(this=total.this.copy()), expression=exp.Null()))]
    if isinstance(total, exp.Sum):
        counted.append(exp.NEQ(this=exp.Paren(this=total.this.copy()), expression=exp.Literal.number(0)))
    if isinstance(outer, exp.Filter):
        counted.append(exp.Paren(this=outer.expression.this.copy()))
        outer = outer.parent
    if isinstance(outer, exp.Window):
        groups = [item.copy() for item in outer.args.get("partition_by") or []]
    else:
        group = select.args.get("group")
        groups = [_group_expression(select, item).copy() for item in (group.expressions if group is not None else [])]
    groups = [item for item in groups if not isinstance(item, exp.Literal)]
    inner = exp.Select(**{key: value.copy() if isinstance(value, exp.Expression) else [item.copy() for item in value]
                          for key, value in select.args.items() if key in {"from", "joins", "where", "laterals"} and value})
    rows = _numbered(inner, select, paths, dialect, 0)
    inner = inner.where(*counted).group_by(*rows, *groups)
    inner.set("expressions", [exp.alias_(exp.Count(this=exp.Star()), "aida_n")])
    probe = exp.Select(expressions=[exp.Max(this=exp.column("aida_n"))]).from_(exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier("aida_rows"))))
    if tree.args.get("with") is not None:
        probe.set("with", tree.args["with"].copy())
    return probe.sql(dialect=dialect)


def _numbered(copied: Any, written: Any, paths: Collection[Path], dialect: str, depth: int) -> list[Any]:
    """``copied``(``written``의 사본)가 읽는 표 중 값을 내는 표의 행에 번호를 붙이고, 그 번호를 읽는 컬럼들을 돌려준다.
    번호를 안쪽에서 붙였으면 지나온 파생 표마다 출력에 더해 들고 나온다(``DISTINCT``면 번호까지 달라야 다른 행이 되지만, 행마다의 횟수는 같다)."""
    from sqlglot import exp

    rows: list[Any] = []
    for relation, original in zip(_relations(copied), _relations(written)):
        inner = [path[1:] for path in paths if path[0] == _name(original.alias_or_name)]
        if not inner:
            continue
        name = (relation.args["alias"].this if relation.args.get("alias") is not None else relation.this).copy()
        numbers = [f"{ROW}_{depth}_{len(rows)}"]
        if inner == [()]:
            order = exp.Order(expressions=[exp.Ordered(this=exp.Subquery(this=exp.Select(expressions=[exp.Null()])))]) if dialect == "tsql" else None
            read = exp.Select(expressions=[exp.Column(this=exp.Star(), table=name.copy()), exp.alias_(exp.Window(this=exp.RowNumber(), order=order), numbers[0])])
            read = read.from_(relation.copy())
        else:
            query, names = _derived(original)
            read = query.copy()
            carried = _numbered(read, query, sorted(inner), dialect, depth + 1)
            numbers = [f"{ROW}_{depth}_{len(rows) + index}" for index in range(len(carried))]
            shown = [exp.alias_(item.unalias(), new) for item, new in zip(read.expressions, names)] if names else read.expressions
            read.set("expressions", [*shown, *(exp.alias_(column, number) for column, number in zip(carried, numbers))])
        relation.replace(exp.Subquery(this=read, alias=exp.TableAlias(this=name.copy())))
        rows.extend(exp.Column(this=exp.to_identifier(number), table=name.copy()) for number in numbers)
    return rows


def _relations(select: Any) -> list[Any]:
    return [select.args["from"].this, *(join.this for join in select.args.get("joins") or [])]
