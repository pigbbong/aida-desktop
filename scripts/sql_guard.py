"""모델이 쓴 SQL의 읽기 전용 검사와, AIDA가 그것에 대해 확인하는 사실.

모델이 쓴 질의는 카탈로그 테이블에 대한 읽기 전용 SELECT 하나일 때만 실행한다(``WITH ... SELECT``와
집합 연산 포함): 쓰기, 설정, 파일·데이터베이스 접근, 다른 문장은 없다.
허용하는 table function은 값을 생성하는 것뿐이다(``generate_series``, ``range``, ``unnest``). 예를 들어
행이 없는 월을 나열할 때 쓴다. 연결도 읽기 전용으로 연다(``sql_runner``). 이 검사는
첫 번째 층이다. 질의는 그 dialect로 parse하므로(sqlglot) 검사는 텍스트가 아니라 구문 트리를 읽는다.

``query_facts``는 결과 검사가 필요로 하는 것을 같은 트리에서 읽는다: 질의가 읽는 테이블,
텍스트 값에 대한 같음 조건, join 키.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from analysis_models import AnalysisError
from join_repeats import RepeatedTotal, repeated_totals

_READ_ONLY = "The query must be one read-only SELECT over the catalog's tables."
# 파일, 다른 데이터베이스, 환경을 읽거나 세션 설정을 바꾸는 함수: 질의에서 절대 허용하지 않는다.
_FORBIDDEN_FUNCTION = re.compile(
    r"^(?:read_\w+|glob|sniff_csv|parquet_\w+|getenv|current_setting|set_config|pg_read_\w+|pg_ls_\w+|pg_stat_file|pg_file_\w+|pg_logdir_ls|"
    # 문자열로 받은 질의·테이블을 서버가 읽는 함수: FROM의 테이블 검사를 거치지 않는다.
    r"(?:query|table|cursor|schema|database)_to_xml\w*|ts_stat|lo_\w+|dblink\w*|"
    r"load_extension|readfile|writefile|openrowset|opendatasource|openquery|xp_\w+|sp_\w+|sys_exec|sys_eval|load_file)$",
    re.IGNORECASE,
)
# 인자 구성에 따라 문자열 질의를 실행하는 overload가 있는 함수: 그 인자 수일 때만 막는다.
# ts_rewrite(tsquery, text)는 문자열 질의를 실행하고, ts_rewrite(tsquery, tsquery, tsquery)는 검색식만 바꾼다.
_QUERY_TEXT_OVERLOADS: dict[str, frozenset[int]] = {"ts_rewrite": frozenset({2})}
# 값을 생성하기만 하는 table function.
_VALUE_TABLE_FUNCTIONS = re.compile(r"^(?:exploding_)?(?:generate_series|generate_date_array|range|unnest|generate_subscripts)$", re.IGNORECASE)
_DIALECTS = {"duckdb": "duckdb", "sqlite": "sqlite", "postgresql": "postgres", "mysql": "mysql", "mariadb": "mysql", "sqlserver": "tsql", "bigquery": "bigquery"}


@dataclass(frozen=True)
class Comparison:
    """텍스트 값과의 비교. ``operator``는 =, <>, IN, NOT IN 중 하나다(NOT으로 감싼 비교는 반대 연산자)."""
    table: str
    column: str
    values: tuple[str, ...]
    operator: str = "="


@dataclass(frozen=True)
class Condition:
    """WHERE 절에서 테이블 컬럼 하나만 상수와 비교하는 조건(타입·연산자 무관: =, IN, BETWEEN, 부등호, LIKE).
    ``sql``은 컬럼을 한정 없이 쓴 그 조건이라 그 테이블 하나에 그대로 다시 물을 수 있다. NOT·OR 아래의 조건과
    subquery가 든 조건은 담지 않는다(그 조건 하나가 맞지 않는다고 결과가 비지 않는다)."""
    table: str
    column: str
    sql: str
    # 컬럼과 글자 상수의 같음·IN(``status = 'paid'``, ``code IN ('A', 'B')``): 값이 데이터에 있는지는 값 검사가 따로 본다.
    text_equality: bool = False


@dataclass(frozen=True)
class JoinKey:
    """``joined_table``은 JOIN 뒤의 테이블이다. 그 키가 반복되면 반대쪽 각 행도 반복된다."""

    joined_table: str
    joined_column: str
    other_table: str
    other_column: str


@dataclass(frozen=True)
class QueryFacts:
    tables: frozenset[str]
    comparisons: tuple[Comparison, ...] = ()
    joins: tuple[JoinKey, ...] = ()
    aggregates: bool = False
    conditions: tuple[Condition, ...] = ()


def check_read_only(statement: str, engine: str, tables: Iterable[str]) -> None:
    """``statement``가 ``tables``(카탈로그가 주는 이름)에 대한 읽기 전용 SELECT 하나가 아니면 예외를 낸다.

    테이블은 전체 이름으로 비교한다: 데이터베이스 테이블은 등록된 그대로의 ``schema.table``로만
    (한정하지 않은 이름은 다른 schema의 같은 이름 테이블로 풀릴 수 있다), 파일 view나
    SQLite 테이블은 한정 없이만(또는 ``main.``). 데이터베이스 부분이 있는 참조는 거부한다.
    BigQuery의 dataset·table 이름은 대소문자를 구분하므로 그 엔진에서는 대소문자까지 같아야 한다."""
    from sqlglot import exp

    if not isinstance(statement, str) or not statement.strip() or len(statement) > 20_000:
        raise AnalysisError(_READ_ONLY)
    keep_case = engine == "bigquery"
    allowed = {table_key(name, keep_case) for name in tables}
    tree = _parse(statement, engine)
    forbidden = tuple(getattr(exp, name) for name in (
        "Insert", "Update", "Delete", "Create", "Drop", "Alter", "AlterTable", "Command", "Merge", "Into", "Pragma",
        "Set", "Use", "Copy", "LoadData", "Transaction", "Commit", "Rollback", "Attach", "Detach", "Install", "Grant",
    ) if hasattr(exp, name))
    for node in tree.walk():
        if isinstance(node, forbidden):
            raise AnalysisError(_READ_ONLY)
        if isinstance(node, exp.Func):
            name = _function_name(node)
            if _FORBIDDEN_FUNCTION.match(name) or len(node.expressions) in _QUERY_TEXT_OVERLOADS.get(name.lower(), ()):
                raise AnalysisError(_READ_ONLY)
        if isinstance(node, exp.Table):
            if not isinstance(node.this, exp.Identifier):
                function = node.this
                if not (isinstance(function, exp.Func) and _VALUE_TABLE_FUNCTIONS.match(_function_name(function))):
                    raise AnalysisError(_READ_ONLY)  # 읽는 table function(read_csv(...), 원격 scan, ...)
                continue
            if not is_cte_reference(node) and _reference_key(node, keep_case) not in allowed:
                raise AnalysisError(f"The query reads '{node.sql()}', which is not a catalog table; use its sqlTable name exactly.")


def query_facts(statement: str, engine: str, tables: Iterable[str]) -> QueryFacts:
    """검사한 질의의 테이블, 텍스트 같음 조건, join 키."""
    from sqlglot import exp

    allowed = {table_key(name): name for name in tables}
    tree = _parse(statement, engine)
    aliases: dict[str, str] = {}
    for table in tree.find_all(exp.Table):
        key = _reference_key(table) if isinstance(table.this, exp.Identifier) and not is_cte_reference(table) else None
        if key in allowed:
            aliases[_bare(table.alias_or_name)] = _join_key(key)
            aliases[_bare(table.name)] = _join_key(key)

    def owner(column: Any) -> str | None:
        if column.table:
            return aliases.get(_bare(column.table))
        select = column.find_ancestor(exp.Select)
        scope = {aliases[_bare(t.alias_or_name)] for t in select.find_all(exp.Table) if _bare(t.alias_or_name) in aliases} if select else set()
        return next(iter(scope)) if len(scope) == 1 else None

    comparisons: list[Comparison] = []
    for node in tree.find_all(exp.EQ, exp.NEQ, exp.In):
        column = node.this if isinstance(node.this, exp.Column) else (node.expression if isinstance(node.args.get("expression"), exp.Column) else None)
        if column is None:
            continue
        if isinstance(node, exp.In):
            literals = [item for item in node.expressions if isinstance(item, exp.Literal) and item.is_string]
        else:
            other = node.expression if column is node.this else node.this
            literals = [other] if isinstance(other, exp.Literal) and other.is_string else []
        table = owner(column)
        if literals and table:
            positive = not isinstance(node, exp.NEQ)
            if isinstance(node.parent, exp.Not) or (isinstance(node.parent, exp.Paren) and isinstance(node.parent.parent, exp.Not)):
                positive = not positive
            operator = ("IN" if positive else "NOT IN") if isinstance(node, exp.In) else ("=" if positive else "<>")
            comparisons.append(Comparison(table, column.name, tuple(str(item.this) for item in literals), operator))
    joins: list[JoinKey] = []
    for join in tree.find_all(exp.Join):
        joined = join.this
        condition = join.args.get("on")
        joined_key = (_reference_key(joined) if isinstance(joined, exp.Table) and isinstance(joined.this, exp.Identifier)
                      and not is_cte_reference(joined) else None)
        if joined_key not in allowed or condition is None:
            continue  # join한 subquery(예: SELECT DISTINCT ...)는 질의 자신의 축약이다
        joined_name = _join_key(joined_key)
        for equal in condition.find_all(exp.EQ):
            left, right = equal.this, equal.expression
            if isinstance(left, exp.Column) and isinstance(right, exp.Column):
                left_table, right_table = owner(left), owner(right)
                if left_table == joined_name and right_table and right_table != joined_name:
                    joins.append(JoinKey(joined_name, left.name, right_table, right.name))
                elif right_table == joined_name and left_table and left_table != joined_name:
                    joins.append(JoinKey(joined_name, right.name, left_table, left.name))
    aggregates = any(True for _ in tree.find_all(exp.Sum, exp.Count, exp.Avg))
    return QueryFacts(frozenset(aliases.values()), tuple(comparisons), tuple(joins), aggregates,
                      _conditions(tree, owner, engine))


def repeated_total_probes(statement: str, engine: str, tables: Mapping[str, str], fields: Mapping[str, Iterable[Any]],
                          unique: Callable[[str, str], bool]) -> list[RepeatedTotal]:
    """join으로 같은 행을 여러 번 더할 수 있는 집계들(``join_repeats``). ``tables``는 비교용 이름 → 카탈로그 이름, ``fields``는 카탈로그 이름 → 필드들."""
    from sqlglot import exp

    def base(node: Any) -> str | None:
        key = _reference_key(node) if isinstance(node.this, exp.Identifier) and not is_cte_reference(node) else None
        return tables.get(_join_key(key)) if key is not None else None

    return repeated_totals(_parse(statement, engine), _DIALECTS.get(engine, engine), base,
                           {name: {field.name.lower() for field in items} for name, items in fields.items()}, unique)


def _conditions(tree: Any, owner: Any, engine: str) -> tuple[Condition, ...]:
    """WHERE 절의 조건 중 테이블 컬럼 하나만 상수와 비교하는 것(``Condition``). 같은 조건은 한 번(순서는 구문 트리를 걷는 순서)."""
    from sqlglot import exp

    found: dict[tuple[str, str, str], Condition] = {}
    for where in tree.find_all(exp.Where):
        for node, column, text in _single_column_conditions(where, engine):
            table = owner(column)
            if not table:
                continue
            if isinstance(node, exp.In):
                values = list(node.expressions)
            else:
                values = [node.expression if node.this is column else node.this] if isinstance(node, exp.EQ) else []
            text_equality = bool(values) and all(isinstance(value, exp.Literal) and value.is_string for value in values) \
                and (node.this is column or (isinstance(node, exp.EQ) and node.expression is column))
            found.setdefault((table, column.name, text), Condition(table, column.name, text, text_equality))
    return tuple(found.values())


def _single_column_conditions(where: Any, engine: str) -> list[tuple[Any, Any, str]]:
    """WHERE 아래에서 AND로만 이어지고 컬럼 하나만 상수와 비교하는 조건마다 (노드, 그 컬럼, 한정 없이 쓴 조건 글자)."""
    from sqlglot import exp

    kinds = tuple(getattr(exp, name) for name in ("EQ", "In", "Between", "GT", "GTE", "LT", "LTE", "Like", "ILike") if hasattr(exp, name))
    found: list[tuple[Any, Any, str]] = []
    for node in where.find_all(*kinds):
        # 이 WHERE의 AND로만 이어진 조건이어야 한다: NOT·OR·CASE·함수 안의 비교는 그것 하나로 행을 거르지 않는다.
        parent, direct = node.parent, True
        while parent is not None and parent is not where:
            if not isinstance(parent, (exp.And, exp.Paren)):
                direct = False
                break
            parent = parent.parent
        if not direct or node.find(exp.Select) is not None:
            continue
        columns = list(node.find_all(exp.Column))
        if len({(_bare(column.table), _bare(column.name)) for column in columns}) != 1:
            continue
        bare = node.copy()
        for column in bare.find_all(exp.Column):
            column.set("table", None)
            column.set("db", None)
            column.set("catalog", None)
        found.append((node, columns[0], bare.sql(dialect=_DIALECTS.get(engine, engine))))
    return found


def condition_texts(fragment: str, engine: str) -> frozenset[str]:
    """조건 글자 하나(예: 기간 자리에 넣은 ``(f >= a AND f < b)``)에 든 조건식들을 ``Condition.sql``과 같은 표기로.
    질의의 조건 가운데 바로 그 조건식을 알아보는 데 쓴다. 해석하지 못하면 빈 집합."""
    from sqlglot import exp

    try:
        tree = _parse(f"SELECT 1 WHERE {fragment}", engine)
    except AnalysisError:
        return frozenset()
    where = tree.find(exp.Where)
    return frozenset(text for _, _, text in _single_column_conditions(where, engine)) if where is not None else frozenset()


def self_divisions(statement: str, engine: str) -> tuple[str, ...]:
    """cast, 괄호, NULLIF나 COALESCE 보호와 0이 아닌 숫자 상수 배율(``100.0 * E``, ``E * -1.0``, 단항 ``-E``)을
    걷어 내면 분자와 분모가 같은 식인 나눗셈(``COUNT(*) FILTER (...)::numeric / NULLIF(COUNT(*) FILTER (...), 0)``):
    그런 비율은 NULL이 아닌 모든 행에서 같은 상수이며, 분자가 조건을 잃었을 수 있다는 신호다.
    비교용으로만 걷어 내고 SQL은 바꾸지 않는다. 상수로 나누는 식(``E / 100``, ``100 / E``)은 정수 나눗셈·역수라
    같은 계산으로 보지 않는다."""
    from sqlglot import exp

    def number(node: Any) -> bool:
        # 음수 상수는 sqlglot이 Neg(Literal)로 읽는다.
        while isinstance(node, (exp.Paren, exp.Cast, exp.Neg)):
            node = node.this
        if not (isinstance(node, exp.Literal) and node.is_number):
            return False
        try:
            return float(node.this) != 0
        except ValueError:
            return False

    def bare(node: Any) -> Any:
        while True:
            # 단항 마이너스는 배율 -1이다.
            if isinstance(node, (exp.Paren, exp.Cast, exp.Neg)):
                node = node.this
            elif isinstance(node, (exp.Nullif, exp.Coalesce)):
                node = node.this
            elif isinstance(node, exp.Mul) and number(node.this):
                node = node.expression
            elif isinstance(node, exp.Mul) and number(node.expression):
                node = node.this
            else:
                return node

    found: list[str] = []
    for division in _parse(statement, engine).find_all(exp.Div):
        left, right = bare(division.this), bare(division.expression)
        if left is None or right is None or isinstance(left, exp.Literal):
            continue
        text = left.sql()
        if text == right.sql() and text not in found:
            found.append(text)
    return tuple(found)


# 출력식이 말하는 시간 의미(result_meanings가 쓴다): ("TIME", 단위) 또는 ("CYCLE", 주기).
_TRUNC_GRAINS = {"year": "YEAR", "quarter": "QUARTER", "month": "MONTH", "week": "WEEK", "day": "DAY", "hour": "HOUR", "minute": "MINUTE"}
# 형식 함수(TO_CHAR, STRFTIME, DATE_FORMAT, FORMAT)는 sqlglot이 Python 형식으로 바꿔 준다.
_FORMAT_MEANINGS = {
    "%Y": ("TIME", "YEAR"), "%Y-%m": ("TIME", "MONTH"), "%Y-%m-%d": ("TIME", "DAY"), "%Y-%m-%d %H": ("TIME", "HOUR"),
    "%Y-%m-%d %H:%M": ("TIME", "MINUTE"), "%H": ("CYCLE", "HOUR_OF_DAY"), "%w": ("CYCLE", "DAY_OF_WEEK"), "%u": ("CYCLE", "DAY_OF_WEEK"),
    "%m": ("CYCLE", "MONTH_OF_YEAR"),
}
_PART_CYCLES = {"hour": "HOUR_OF_DAY", "dow": "DAY_OF_WEEK", "isodow": "DAY_OF_WEEK", "dayofweek": "DAY_OF_WEEK", "weekday": "DAY_OF_WEEK",
                "dw": "DAY_OF_WEEK", "month": "MONTH_OF_YEAR", "quarter": "QUARTER_OF_YEAR"}
_GRAIN_ORDER = ("YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE")
_MAX_TRACE_DEPTH = 8


def output_meanings(statement: str, engine: str) -> dict[str, tuple[str, str]]:
    """최종 출력 컬럼 중 식이 시간 의미를 말하는 것: ``{"m": ("TIME", "MONTH"), "h": ("CYCLE", "HOUR_OF_DAY")}``.
    날짜 모양만으로는 월과 그 첫날을 구분할 수 없으므로, 기간이라는 근거는 식에서만 얻는다.
    - 자르기(``DATE_TRUNC``, SQL Server ``DATETRUNC``), 형식 글(``TO_CHAR``·``STRFTIME``·``DATE_FORMAT``·``FORMAT``),
      간격이 1인 ``GENERATE_SERIES``, 날짜 cast·``DATE()``는 시간 단위다.
    - ``EXTRACT``·``DATE_PART``·``HOUR()``·``DAYOFWEEK()``와 시·요일·월만 내는 형식은 주기(시각, 요일, 월)다.
    - 출력이 CTE·subquery의 컬럼이면 그 식을 따라간다(값이 그대로 지나가는 컬럼 참조만). UNION은 모든 갈래가 같아야 한다.
    - 그것을 포함하기만 한 식(COALESCE, CASE, 산술, 글 cast)은 무엇을 담는지 모르므로 의미를 주지 않는다.
    읽을 수 없는 질의는 빈 결과다(이 함수는 표시를 위한 것이고 안전 검사는 ``check_read_only``가 한다)."""
    try:
        tree = _parse(statement, engine)
    except AnalysisError:
        return {}
    parts = branches(tree)
    if not parts:
        return {}
    found: dict[str, tuple[str, str]] = {}
    for position, output in enumerate(parts[0].expressions):
        meanings = {_expression_meaning(part, projection_at(part, position), tree, 0) for part in parts}
        meaning = meanings.pop() if len(meanings) == 1 else None
        if meaning is not None and output.alias_or_name:
            found[output.alias_or_name] = meaning
    return found


@dataclass(frozen=True)
class OutputSource:
    """결과 컬럼이 카탈로그 테이블의 어느 컬럼에서 왔는지(구조로 확인한 것만). ``function``이 None이면 값이 그대로
    지나간 컬럼이고, SUM/AVG/MIN/MAX/COUNT면 그 컬럼 하나를 바로 집계한 것이다."""
    table: tuple[str, str]
    column: str
    function: str | None = None


_TRACED_AGGREGATES = {"Sum": "SUM", "Avg": "AVG", "Min": "MIN", "Max": "MAX", "Count": "COUNT"}


def output_sources(statement: str, engine: str, columns_of: Mapping[tuple[str, str], Iterable[str]]) -> dict[str, OutputSource]:
    """최종 출력 컬럼 중 카탈로그 컬럼을 그대로 내보내거나 그 컬럼 하나를 바로 집계한 것. 결과 컬럼의 단위·설명·키를 이름이
    같다는 이유만으로 원본 필드에서 가져오지 않기 위한 근거다(``COUNT(*) AS amount``는 amount 필드가 아니다).
    CTE·subquery는 그대로 지나가는 컬럼 참조만 따라간다. 계산식(산술, CASE, 함수)은 무엇을 담는지 모르므로 없다.
    ``columns_of``는 카탈로그 테이블(``table_key``)마다 컬럼 이름이다: 한정하지 않은 컬럼이 어느 테이블 것인지 정한다."""
    try:
        tree = _parse(statement, engine)
    except AnalysisError:
        return {}
    known = {key: {str(name).lower() for name in names} for key, names in columns_of.items()}
    parts = branches(tree)
    if not parts:
        return {}
    found: dict[str, OutputSource] = {}
    for position, output in enumerate(parts[0].expressions):
        traced = {_traced_source(part, projection_at(part, position), tree, known, 0) for part in parts}
        source = traced.pop() if len(traced) == 1 else None
        if source is not None and output.alias_or_name:
            found[output.alias_or_name] = source
    return found


def _traced_source(select: Any, node: Any, root: Any, known: Mapping[tuple[str, str], set[str]], depth: int) -> OutputSource | None:
    from sqlglot import exp

    if node is None or depth > _MAX_TRACE_DEPTH:
        return None
    while isinstance(node, (exp.Paren, exp.Alias)):
        node = node.this
    name = type(node).__name__
    if name in _TRACED_AGGREGATES:
        argument = node.this
        if isinstance(argument, exp.Distinct) and len(argument.expressions) == 1:
            argument = argument.expressions[0]
        inner = _traced_source(select, argument, root, known, depth + 1) if isinstance(argument, exp.Column) else None
        if inner is None or inner.function is not None:
            return None
        return OutputSource(inner.table, inner.column, _TRACED_AGGREGATES[name])
    if not isinstance(node, exp.Column) or isinstance(node.this, exp.Star):
        return None
    candidates: list[OutputSource] = []
    for item in _read_by(select, node):
        if isinstance(item, exp.Table) and isinstance(item.this, exp.Identifier) and not is_cte_reference(item):
            key = _reference_key(item)
            if key in known and (node.table or node.name.lower() in known[key]):
                candidates.append(OutputSource(key, node.name))
            continue
        outputs = derived_outputs(item, root, node.name)
        if outputs is not None:
            traced = {_traced_source(part, expression, root, known, depth + 1) for part, expression in outputs}
            candidates.append(traced.pop() if len(traced) == 1 else None)  # type: ignore[arg-type]
    return candidates[0] if len(candidates) == 1 else None


def _read_by(select: Any, column: Any) -> list[Any]:
    """``select``의 FROM·JOIN 항목 중 ``column``이 가리킬 수 있는 것(한정한 컬럼은 그 이름의 항목만)."""
    here = [item.this for item in ([select.args.get("from")] + list(select.args.get("joins") or [])) if item is not None]
    return [item for item in here if item.alias_or_name.lower() == column.table.lower()] if column.table else here


def output_roles(statement: str, engine: str) -> dict[str, str]:
    """최종 출력 컬럼이 질의 구조에서 맡는 역할. 컬럼 이름은 보지 않는다. CTE·subquery는 지나온 식을 따라가고, UNION은 모든
    갈래가 같아야 한다. 역할을 말할 수 없는 컬럼(묶지 않은 원본 값)은 없다. 읽을 수 없는 질의는 빈 결과다(표시용).
    - ``GROUPED``: 행을 묶은 값. ``GROUP BY``가 있는 SELECT의 집계 아닌 출력(선언이 없는 ID, 점수, 구간). 안쪽에서 집계한 값도
      그것 하나로 다시 묶으면 묶음이다("주문 횟수별 고객 수").
    - ``VALUE``: 집계·window 함수의 값과 그것을 지나온 값. 다른 묶음 곁에 ``GROUP BY``로 실어 나른 합계도 값이다."""
    try:
        tree = _parse(statement, engine)
    except AnalysisError:
        return {}
    parts = branches(tree)
    if not parts:
        return {}
    found: dict[str, str] = {}
    for position, output in enumerate(parts[0].expressions):
        roles = {_role(part, projection_at(part, position), tree, 0) for part in parts}
        role = roles.pop() if len(roles) == 1 else None
        if role is not None and output.alias_or_name:
            found[output.alias_or_name] = role
    return found


def _inner_of(select: Any, column: Any, root: Any) -> list[tuple[Any, Any]] | None:
    """컬럼이 CTE·subquery 하나에서 왔으면 그 안의 ``(SELECT, 식)``들, 아니면 None."""
    found = [outputs for outputs in (derived_outputs(item, root, column.name) for item in _read_by(select, column)) if outputs is not None]
    return found[0] if len(found) == 1 else None


def _role(select: Any, node: Any, root: Any, depth: int) -> str | None:
    from sqlglot import exp

    while isinstance(node, (exp.Paren, exp.Alias)):
        node = node.this
    if node is None or depth > _MAX_TRACE_DEPTH:
        return None
    if node.find(exp.AggFunc, exp.Window) is not None:
        return "VALUE"
    inner = [{_role(part, expression, root, depth + 1) for part, expression in _inner_of(select, column, root) or ()}
             for column in node.find_all(exp.Column) if not isinstance(column.this, exp.Star)]
    carried = any("VALUE" in roles for roles in inner)
    group = select.args.get("group")
    if group is not None:
        return "VALUE" if carried and len(group.expressions) != 1 else "GROUPED"
    if carried:
        return "VALUE"
    return "GROUPED" if isinstance(node, exp.Column) and inner == [{"GROUPED"}] else None


def derived_outputs(item: Any, root: Any, name: str) -> list[tuple[Any, Any]] | None:
    """FROM·JOIN 항목 하나가 CTE·subquery이고 바깥 이름 ``name``을 내보내면, 갈래(UNION)마다 ``(SELECT, 그 이름의 식)``.
    컬럼 이름 목록이 붙은 경우(``WITH x(n, amount) AS (...)``, ``(...) AS s(n, amount)``)에는 바깥 이름이 안쪽 SELECT의 이름이
    아니라 목록의 위치로 정해진다: 그 위치의 식을 준다. 목록에 없거나 두 번 있는 이름, CTE·subquery가 아닌 항목은 None이다."""
    from sqlglot import exp

    if isinstance(item, (exp.Subquery, exp.Lateral)):
        inner, alias = item.this, item.args.get("alias")
    elif isinstance(item, exp.Table) and isinstance(item.this, exp.Identifier) and not item.db and not item.catalog:
        cte = next((node for node in root.find_all(exp.CTE) if node.alias_or_name.lower() == item.name.lower()), None)
        inner, alias = (cte.this, cte.args.get("alias")) if cte is not None else (None, None)
    else:
        return None
    parts = branches(inner) if inner is not None else []
    if not parts:
        return None
    listed = [column.name.lower() for column in alias.columns] if isinstance(alias, exp.TableAlias) and alias.columns else None
    if listed is not None:
        if listed.count(name.lower()) != 1:
            return None
        position = listed.index(name.lower())
        return [(part, projection_at(part, position)) for part in parts]
    if projection(parts[0], name) is None:
        return None
    position = projection_position(parts[0], name)
    return [(part, projection(part, name) if position is None else projection_at(part, position)) for part in parts]


def _expression_meaning(select: Any, node: Any, root: Any, depth: int) -> tuple[str, str] | None:
    from sqlglot import exp

    if node is None or depth > _MAX_TRACE_DEPTH:
        return None
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Cast):
        inner = _expression_meaning(select, node.this, root, depth)
        if node.to.is_type("date"):
            # 날짜 cast는 일보다 잘게 쓰지 않는다는 것만 말한다. 안쪽 값의 단위를 알 때만 의미가 있다: 더 큰 단위로 자른 값
            # (DATE_TRUNC('month', d)::DATE)은 그 단위를 지키고, 시각 단위 값(시·분)은 일로 잘린다. 안쪽을 모르면
            # (원본 컬럼, 월 간격 generate_series의 컬럼) 단위의 근거가 아니다: 모델 선언과 값이 정한다.
            if inner is None or inner[0] != "TIME":
                return None
            coarser = _GRAIN_ORDER.index(inner[1]) < _GRAIN_ORDER.index("DAY") if inner[1] in _GRAIN_ORDER else False
            return inner if coarser else ("TIME", "DAY")
        if node.to.is_type("datetime", "timestamp", "timestamptz"):
            return inner if inner is not None and inner[0] == "TIME" else None
        if node.to.is_type(*exp.DataType.INTEGER_TYPES):
            return inner if inner is not None and inner[0] == "CYCLE" else None
        return None
    if isinstance(node, (exp.DateTrunc, exp.TimestampTrunc)):
        unit = node.args.get("unit")
        grain = _TRUNC_GRAINS.get(unit.name.lower()) if unit is not None else None
        return ("TIME", grain) if grain else None
    if isinstance(node, exp.TimeToStr):
        return _FORMAT_MEANINGS.get(node.text("format"))
    if isinstance(node, exp.Extract):
        cycle = _PART_CYCLES.get(node.this.name.lower()) if node.this is not None else None
        return ("CYCLE", cycle) if cycle else None
    if isinstance(node, exp.DayOfWeek) or (hasattr(exp, "DayOfWeekIso") and isinstance(node, exp.DayOfWeekIso)):
        return ("CYCLE", "DAY_OF_WEEK")
    if isinstance(node, exp.Month):
        return ("CYCLE", "MONTH_OF_YEAR")
    if isinstance(node, (exp.Date, exp.TsOrDsToDate)) and not any(value not in (None, []) and key != "this" for key, value in node.args.items()):
        # 인자가 날짜 하나뿐인 DATE(d)는 날짜 cast와 같다(위). SQLite의 조정 인자(``date(d, 'start of month')``)는 단위를
        # 바꾸므로 무엇이 되는지 읽지 않고 의미를 주지 않는다.
        inner = _expression_meaning(select, node.this, root, depth)
        if inner is None or inner[0] != "TIME":
            return None
        return inner if inner[1] in _GRAIN_ORDER and _GRAIN_ORDER.index(inner[1]) < _GRAIN_ORDER.index("DAY") else ("TIME", "DAY")
    if isinstance(node, (exp.Unnest, exp.Explode)):
        # DuckDB는 목록을 돌려주는 GENERATE_SERIES를 UNNEST로 펼친다: 펼친 값의 의미는 그 목록의 의미다.
        inner = node.expressions[0] if isinstance(node, exp.Unnest) and len(node.expressions) == 1 else node.this if isinstance(node, exp.Explode) else None
        return _expression_meaning(select, inner, root, depth + 1)
    series = tuple(getattr(exp, name) for name in ("GenerateSeries", "ExplodingGenerateSeries") if hasattr(exp, name))
    if isinstance(node, series):
        step = node.args.get("step")
        unit = step.args.get("unit") if isinstance(step, exp.Interval) else None
        grain = _TRUNC_GRAINS.get(unit.name.lower()) if unit is not None else None
        return ("TIME", grain) if grain and step.this is not None and step.this.name.strip() == "1" else None
    if isinstance(node, exp.Anonymous):
        return _function_meaning(node)
    if isinstance(node, exp.Column) and not isinstance(node.this, exp.Star):
        return _column_meaning(select, node, root, depth)
    return None


def _function_meaning(node: Any) -> tuple[str, str] | None:
    """sqlglot이 이름 그대로 두는 함수: ``HOUR(d)``, ``DATE_PART('hour', d)``, ``DATEPART(hour, d)``, ``DATETRUNC(month, d)``."""
    name = str(node.name).lower()
    arguments = list(node.expressions)
    if name in {"hour", "dayofweek", "weekday", "quarter"} and len(arguments) == 1:
        return ("CYCLE", _PART_CYCLES[name])
    part = arguments[0].name.lower() if len(arguments) == 2 and arguments[0] is not None else ""
    if name in {"date_part", "datepart"} and part in _PART_CYCLES:
        return ("CYCLE", _PART_CYCLES[part])
    if name == "datetrunc" and part in _TRUNC_GRAINS:
        return ("TIME", _TRUNC_GRAINS[part])
    return None


def _column_meaning(select: Any, column: Any, root: Any, depth: int) -> tuple[str, str] | None:
    """FROM·JOIN의 CTE나 subquery가 내보내는 컬럼이면 그 식의 의미. 카탈로그 테이블의 컬럼은 식이 아니라 값이므로 없다."""
    from sqlglot import exp

    here = [item.this for item in ([select.args.get("from")] + list(select.args.get("joins") or [])) if item is not None]
    if column.table:
        here = [item for item in here if item.alias_or_name.lower() == column.table.lower()]
    derived = []
    for item in here:
        if isinstance(item, exp.Table) and not is_cte_reference(item):
            continue
        outputs = derived_outputs(item, root, column.name)
        if outputs is not None:
            derived.append(outputs)
    if len(derived) != 1:
        return None
    meanings = {_expression_meaning(part, expression, root, depth + 1) for part, expression in derived[0]}
    return meanings.pop() if len(meanings) == 1 else None


def cte_query(root: Any, name: str) -> Any:
    """``name``이라는 CTE의 질의, 없으면 None."""
    from sqlglot import exp

    for cte in root.find_all(exp.CTE):
        if cte.alias_or_name.lower() == name.lower():
            return cte.this
    return None


def branches(query: Any) -> list[Any]:
    """질의의 SELECT들: SELECT 하나면 그것, UNION이면 각 갈래(왼쪽부터). 그 밖에는 빈 목록."""
    from sqlglot import exp

    if isinstance(query, exp.Select):
        return [query]
    if isinstance(query, exp.Union):
        return branches(query.this) + branches(query.expression) if branches(query.this) and branches(query.expression) else []
    if isinstance(query, exp.Subquery):
        return branches(query.this)
    return []


def projection_position(select: Any, name: str) -> int | None:
    """SELECT 목록에서 ``name``으로 나가는 식의 위치(``*``는 위치를 알 수 없어 None)."""
    for index, item in enumerate(select.expressions):
        if item.alias_or_name.lower() == name.lower():
            return index
    return None


def projection_at(select: Any, position: int) -> Any:
    from sqlglot import exp

    if position >= len(select.expressions):
        return None
    item = select.expressions[position]
    return item.this if isinstance(item, exp.Alias) else item


def projection(select: Any, name: str) -> Any:
    """SELECT 목록에서 ``name``으로 나가는 식(별칭은 벗긴다). ``*``만 있으면 같은 이름의 컬럼으로 본다."""
    from sqlglot import exp

    for item in select.expressions:
        if item.alias_or_name.lower() == name.lower():
            return item.this if isinstance(item, exp.Alias) else item
    if any(isinstance(item, exp.Star) or (isinstance(item, exp.Column) and isinstance(item.this, exp.Star)) for item in select.expressions):
        return exp.column(name)
    return None


@dataclass(frozen=True)
class TableSpan:
    """FROM·JOIN 뒤에 쓴 테이블 이름 하나의 원문 위치(``statement[start:end]``)와 그 뒤 별칭 유무."""
    key: tuple[str, str]
    start: int
    end: int
    last_part: str
    has_alias: bool


# 테이블 이름 뒤에 와도 별칭이 아닌 것: 다음 절이나 join의 시작.
_NAME_TOKENS = ("VAR", "IDENTIFIER")


def table_spans(statement: str, engine: str) -> list[TableSpan]:
    """FROM이나 JOIN 바로 뒤(쉼표로 이은 FROM 목록 포함)에 쓴 테이블 이름의 원문 위치. 질의를 다시 쓰지 않고 그 자리만
    바꾸기 위한 것이다(sqlglot tokenizer의 글자 위치만 쓴다). 함수 호출(``FROM unnest(...)``)과 subquery는 빼고,
    쉼표 뒤 이름은 FROM 목록 안에서만 센다. 확실하지 않은 경우는 부르는 쪽이 parse한 트리의 참조 수와 맞춰 본다."""
    from sqlglot.dialects.dialect import Dialect

    try:
        tokens = Dialect.get_or_raise(_DIALECTS.get(engine, engine)).tokenize(statement)
    except Exception as error:  # noqa: BLE001 - 읽을 수 없는 질의는 이유와 함께 모델에 돌아간다
        raise AnalysisError(f"The query could not be read: {str(error).splitlines()[0][:200]}") from error
    spans: list[TableSpan] = []
    depth = 0
    # FROM 목록이 열린 괄호 깊이들: 그 깊이에서 쉼표 뒤 이름은 테이블이다(JOIN의 ON·USING 뒤 쉼표도 FROM 목록이다).
    # WHERE·GROUP BY 같은 다음 절이 오면 닫힌다.
    listing: set[int] = set()
    index = 0
    while index < len(tokens):
        kind = tokens[index].token_type.name
        if kind == "L_PAREN":
            depth += 1
        elif kind == "R_PAREN":
            listing.discard(depth)
            depth -= 1
        elif kind in {"WHERE", "GROUP_BY", "HAVING", "ORDER_BY", "LIMIT", "UNION", "EXCEPT", "INTERSECT", "WINDOW",
                      "QUALIFY", "SELECT", "FETCH", "OFFSET"}:
            listing.discard(depth)
        starts_name = kind in {"FROM", "JOIN"} or (kind == "COMMA" and depth in listing)
        if kind == "FROM":
            listing.add(depth)
        if starts_name and index + 1 < len(tokens):
            run = [index + 1]
            while (run[-1] + 2 < len(tokens) and tokens[run[-1] + 1].token_type.name == "DOT"
                   and tokens[run[-1] + 2].token_type.name in _NAME_TOKENS):
                run.append(run[-1] + 2)
            following = tokens[run[-1] + 1].token_type.name if run[-1] + 1 < len(tokens) else ""
            if all(tokens[item].token_type.name in _NAME_TOKENS for item in run) and following not in {"L_PAREN", "DOT"}:
                parts = [tokens[item].text for item in run]
                name = ".".join(parts)
                key = ("", _bare(parts[-1])) if len(parts) == 1 else (_bare(parts[-2]), _bare(parts[-1]))
                if len(parts) == 2 and key[0] == "main":
                    key = ("", key[1])
                if len(parts) <= 2 and name:
                    last = tokens[run[-1]]
                    spans.append(TableSpan(key, tokens[run[0]].start, last.end + 1, statement[last.start:last.end + 1],
                                           following in {"ALIAS", *_NAME_TOKENS}))
                index = run[-1]
        index += 1
    return spans


def row_limit(statement: str, engine: str) -> int | None:
    """질의 결과의 행 한도: 최상위(바깥 SELECT나 집합 연산)의 ``LIMIT n``·``TOP n``·``FETCH FIRST n``의 정수 리터럴.
    하위 질의 안의 한도, 리터럴이 아닌 한도, 읽을 수 없는 질의는 None이다(요청 개수를 추측하지 않는다)."""
    from sqlglot import exp

    try:
        tree = _parse(statement, engine)
    except AnalysisError:
        return None
    limit = tree.args.get("limit")
    count = limit.args.get("count") if isinstance(limit, exp.Fetch) else limit.args.get("expression") if isinstance(limit, exp.Limit) else None
    if not isinstance(count, exp.Literal) or count.is_string:
        return None
    try:
        value = int(str(count.this))
    except ValueError:
        return None
    return value if value > 0 else None


def _parse(statement: str, engine: str) -> Any:
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import ParseError, TokenError

    try:
        trees = [tree for tree in sqlglot.parse(statement, read=_DIALECTS.get(engine, engine)) if tree is not None]
    except (ParseError, TokenError, ValueError) as error:
        raise AnalysisError(f"The query could not be read: {str(error).splitlines()[0][:200]}") from error
    if len(trees) != 1:
        raise AnalysisError(_READ_ONLY)
    roots = tuple(getattr(exp, name) for name in ("Select", "Union", "Intersect", "Except", "SetOperation", "Subquery") if hasattr(exp, name))
    if not isinstance(trees[0], roots):
        raise AnalysisError(_READ_ONLY)
    return trees[0]


def _function_name(node: Any) -> str:
    from sqlglot import exp

    return str(node.name if isinstance(node, exp.Anonymous) else node.sql_name())


def table_key(name: str, keep_case: bool = False) -> tuple[str, str]:
    """카탈로그 이름의 ``(schema, table)``(``"public.orders"`` -> ``("public", "orders")``), 따옴표 없음.
    ``keep_case``가 아니면 소문자다."""
    parts = [_bare(part, keep_case) for part in re.split(r"\.(?=(?:[^\"`\[\]]|\"[^\"]*\"|`[^`]*`|\[[^\]]*\])*$)", str(name or "").strip())]
    return ("", parts[-1]) if len(parts) == 1 else (parts[-2], parts[-1])


def is_cte_reference(table: Any) -> bool:
    """한정하지 않은 테이블 이름이 자기 범위의 CTE를 가리키는지: 참조를 감싸는 질의의 WITH에 정의된 것
    (뒤의 CTE, 주 질의, 그 subquery, 또는 재귀 CTE 자신).
    중첩 질의 안에서만 정의된 CTE는 그 밖의 같은 이름 실제 테이블을 가리지 않는다."""
    from sqlglot import exp

    if table.db or table.catalog:
        return False
    name = _bare(table.name)
    node, inside_cte = table.parent, None
    while node is not None:
        if isinstance(node, exp.CTE):
            inside_cte = node
        with_clause = node.args.get("with") if hasattr(node, "args") else None
        if with_clause is not None:
            ctes = list(with_clause.expressions)
            if inside_cte in ctes:
                # CTE 본문 안에서는 그 앞에 정의된 CTE만 보이고, 자기 자신은 재귀일 때만 보인다.
                position = ctes.index(inside_cte)
                visible = ctes[:position] + ([inside_cte] if with_clause.args.get("recursive") else [])
            else:
                visible = ctes
            if any(_bare(cte.alias_or_name) == name for cte in visible):
                return True
            inside_cte = None
        node = node.parent
    return False


def _reference_key(node: Any, keep_case: bool = False) -> tuple[str, str] | None:
    """질의가 대는 ``(schema, table)``. 데이터베이스 부분이 있는 이름은 None. ``main.``은 기본 schema다."""
    if node.catalog:
        return None
    schema = _bare(node.db, keep_case)
    return ("", _bare(node.name, keep_case)) if schema.lower() == "main" else (schema, _bare(node.name, keep_case))


def _join_key(key: tuple[str, str]) -> str:
    return ".".join(part for part in key if part)


def _bare(name: Any, keep_case: bool = False) -> str:
    """따옴표, schema 없는 테이블이나 컬럼 이름: ``"public"."Orders"`` -> ``orders``(``keep_case``면 ``Orders``)."""
    text = str(name or "").strip()
    last = re.split(r"\.(?=(?:[^\"`\[\]]|\"[^\"]*\"|`[^`]*`|\[[^\]]*\])*$)", text)[-1].strip('"`[] ')
    return last if keep_case else last.lower()
