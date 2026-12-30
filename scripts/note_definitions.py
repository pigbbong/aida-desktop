"""소스 메모와 컬럼 규칙에서 AIDA가 이해한 것. 메모를 저장할 때 한 번 만든다.

데이터를 아는 사람이 양식을 채우는 대신 평범한 문장 몇 개를 쓴다("순매출은 결제 금액에서 환불을 뺀다",
"테스트 매장은 빼고 본다"). GPT 호출 한 번이 이를 AIDA가 정확히 적용할 수 있는 정의로 바꾼다:
- metrics: 이름, 사람들이 부르는 말, 그리고 구조로 적은 계산. 계산은 부분(part) 몇 개와 그 부분을
  잇는 식(formula)이다. 부분마다 대상 행(rows, 이 지표만 세는 행), 집계 함수, 컬럼, 한 건의 기준
  (unit, 중복 없이 셀 컬럼 조합)을 따로 적는다. 기간 기준 컬럼(timeColumn)도 지표에 둔다. 실행하는
  SQL 식(expression)은 AIDA가 이 구조에서 만든다. 그래서 사람이 확인하는 내용과 실행하는 식이 같은
  구조에서 나온다.
- conditions: 그 소스의 모든 분석에 적용하는 행 조건(뺄 행)
- summary: 이해한 내용을 짧게 몇 문장, 메모 아래에 보인다
- 지표와 조건마다 status: DRAFT(AI가 만듦) 또는 CONFIRMED(사용자가 확인함). 메모를 다시 이해해도
  이름과 구조가 같은 지표, 같은 조건은 확인 상태를 이어받는다. 확인했던 것이 바뀌거나 사라지면
  changes에 남긴다. 확인 단계를 없앤 뒤(2026-11-25)로 분석은 status와 상관없이 모두 적용한다(``current_definitions``).
모든 식은 parse해서 검사한다(소스 컬럼만, 다른 곳을 읽는 subquery나 함수 없음). 구조로 적을 수 없거나
검사에 실패한 지표는 비슷한 식으로 바꾸지 않고 unsupported에 이유와 함께 남긴다. planner는 항상
메모 원문도 보므로, 정의로 바뀌지 않은 문장도 계획에 반영된다. 분석은 이것을 호출하지 않는다.
예전에 저장된 지표(expression만 있음)도 그대로 읽어 적용한다.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping, Sequence

from analysis_contracts import analysis_source_metadata_from_payload
from analysis_models import AnalysisError
from llm_provider import JsonRequest, llm_provider_from_payload
from prompt_files import load_prompt

MAX_METRICS = 12
MAX_CONDITIONS = 8
MAX_SUMMARY = 6
MAX_PARTS = 4
# 한 건의 기준으로 받는 컬럼 수. 더 많으면 자르지 않고 지원하지 않는 지표로 남긴다.
MAX_UNIT_FIELDS = 4
FUNCTIONS = ("COUNT", "SUM", "AVG", "MIN", "MAX")
DRAFT, CONFIRMED = "DRAFT", "CONFIRMED"
# 부분 이름: 글자로 시작하는 짧은 이름(한국어 등 어느 글자든). 단어 사이 공백 하나는 허용한다(모델이 지표의 표시 이름
# "결제 금액"을 그대로 부분 이름으로 쓴다). formula 안에서 이 이름으로 부분을 가리키며, 해석 전에 내부 이름으로 바꾼다(_compiled).
_PART_NAME = re.compile(r"^(?=.{1,31}$)[^\W\d]\w*(?: \w+)*$")
_INSTRUCTIONS = load_prompt("note_definitions")
_PART_SCHEMA: Mapping[str, Any] = {"type": "object", "properties": {
    "name": {"type": "string"}, "rows": {"type": ["string", "null"]}, "function": {"type": "string", "enum": list(FUNCTIONS)},
    "column": {"type": ["string", "null"]}, "unit": {"type": "array", "items": {"type": "string"}}}}
_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "properties": {
        "metrics": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "aliases": {"type": "array", "items": {"type": "string"}},
            "parts": {"type": "array", "items": _PART_SCHEMA}, "formula": {"type": ["string", "null"]},
            "timeColumn": {"type": ["string", "null"]}, "unsupportedReason": {"type": ["string", "null"]},
            "description": {"type": "string"}}}},
        "conditions": {"type": "array", "items": {"type": "object", "properties": {
            "condition": {"type": "string"}, "description": {"type": "string"}}}},
        "summary": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["metrics", "conditions", "summary"],
}
_FORBIDDEN_FUNCTIONS = ("read_", "glob", "getenv", "pg_", "lo_", "dblink", "load_", "openrowset", "xp_", "sp_", "set_config", "current_setting")


def note_hash(note: str, rules: Sequence[tuple[str, str]]) -> str:
    """정의 묶음을 만든 메모와 규칙을 식별한다."""
    text = json.dumps([note.strip(), sorted((field, rule.strip()) for field, rule in rules if rule.strip())], ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def current_definitions(metadata: Any) -> Mapping[str, Any] | None:
    """소스의 메모와 컬럼 규칙에 아직 맞는 동안의 이해된 정의, 아니면 None
    (메모를 이해한 뒤 규칙이 바뀐 경우). 그때 planner는 메모 원문만 읽는다.

    확인 단계는 없다(2026-11-25 "답 먼저" 계획 D2): 이해한 지표와 조건은 모두 적용하고, 답의 계산 근거에 쓴 정의를 적는다.
    그래서 분석이 읽는 정의는 모두 적용 상태(CONFIRMED)다. 저장된 status(예전 확인 기록)는 바꾸지 않는다."""
    definitions = getattr(metadata, "note_definitions", None)
    if not isinstance(definitions, Mapping):
        return None
    rules = [(item.field_name, item.rule) for item in metadata.column_metadata if item.rule.strip()]
    if definitions.get("noteHash") != note_hash(metadata.source_note, rules):
        return None
    applied = dict(definitions)
    for key in ("metrics", "conditions"):
        applied[key] = [{**item, "status": CONFIRMED} if isinstance(item, Mapping) else item for item in definitions.get(key) or []]
    return applied


def planner_definitions(definitions: Mapping[str, Any]) -> Mapping[str, Any]:
    """계획 모델에게 넘기는 정의. 지표와 조건마다 상태(CONFIRMED / DRAFT, 상태가 없는 예전 정의는 DRAFT)를 붙이고,
    조건에는 AIDA가 자동으로 적용하는지(``appliedByAida``)를 붙인다: 확인됐고 모든 엔진에서 같은 뜻으로 쓸 수 있는 조건만
    (``portable_problem``). 확인됐지만 그렇게 쓸 수 없는 예전 조건은 모델이 질의에 직접 쓴다. 정의로 담지 못한 지표(``unsupported``)는
    이름과 "메모로 계산"만 넘긴다. 저장된 정의는 바꾸지 않는다."""
    view = dict(definitions)
    view["metrics"] = [{**item, "status": CONFIRMED if item.get("status") == CONFIRMED else DRAFT}
                       for item in definitions.get("metrics") or [] if isinstance(item, Mapping)]
    view["conditions"] = [{**item, "status": CONFIRMED if item.get("status") == CONFIRMED else DRAFT,
                           "appliedByAida": item.get("status") == CONFIRMED and portable_problem(str(item.get("condition") or ""), metric=False) is None}
                          for item in definitions.get("conditions") or [] if isinstance(item, Mapping)]
    # 정의 형식(부분 집계와 식)에 담지 못한 지표는 이름만 넘긴다. 그 이유("parts로 표현할 수 없다")는 AIDA 형식의 한계이지
    # 데이터의 한계가 아니어서, 모델이 "계산할 수 없음"으로 읽지 않도록 보내지 않는다(계획 W5). 모델은 메모 원문대로 계산한다.
    view["unsupported"] = [{"name": str(item.get("name")), "computeFrom": "NOTE"}
                           for item in definitions.get("unsupported") or [] if isinstance(item, Mapping) and item.get("name")]
    return view


def understand_notes_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """소스 하나의 메모와 컬럼 규칙에 대한 ``{definitions, noteHash}``(``understand-notes`` 명령).
    ``previousDefinitions``(메모를 바꾸기 전의 정의)가 오면 사용자가 확인한 것을 잇는다."""
    metadata = analysis_source_metadata_from_payload(payload.get("source") if isinstance(payload.get("source"), Mapping) else {})
    rules = [(item.field_name, item.rule) for item in metadata.column_metadata if item.rule.strip()]
    if not metadata.source_note.strip() and not rules:
        return {"definitions": None, "noteHash": note_hash("", [])}
    provider = llm_provider_from_payload(payload.get("llm"))
    if provider is None:
        raise AnalysisError("A GPT connection is needed to understand the note.")
    fields = [{"name": field.name, "type": field.data_type} for field in metadata.fields]
    document = {"note": metadata.source_note, "rules": [{"field": field, "rule": rule} for field, rule in rules], "fields": fields}
    answer = provider.complete_json(JsonRequest(name="note_definitions", instructions=_INSTRUCTIONS,
                                                input_text=json.dumps(document, ensure_ascii=False), schema=_SCHEMA))
    definitions = checked_definitions(answer, [field.name for field in metadata.fields])
    previous = payload.get("previousDefinitions")
    definitions = carried_confirmations(definitions, previous if isinstance(previous, Mapping) else None)
    return {"definitions": definitions, "noteHash": note_hash(metadata.source_note, rules)}


def checked_definitions(answer: Mapping[str, Any], columns: Sequence[str]) -> Mapping[str, Any]:
    """구조가 검사를 통과한 metrics(실행할 식은 AIDA가 만든다)와 ``columns``만 쓰는 conditions만 남긴다.
    통과하지 못한 지표는 이름과 이유를 ``unsupported``에 남긴다."""
    known = {column.lower() for column in columns}
    metrics: list[dict[str, Any]] = []
    unsupported: list[dict[str, str]] = []
    conditions: list[dict[str, Any]] = []
    dropped = 0
    for item in (answer.get("metrics") or [])[:MAX_METRICS * 2]:
        name = str(item.get("name") or "").strip()[:40] if isinstance(item, Mapping) else ""
        if not name:
            dropped += 1
            continue
        try:
            metric = _structured_metric(item, known)
        except ValueError as error:
            dropped += 1
            unsupported.append({"name": name, "reason": str(error)[:200]})
            continue
        if len(metrics) >= MAX_METRICS:
            dropped += 1
            continue
        aliases = [str(alias).strip()[:40] for alias in (item.get("aliases") or []) if str(alias).strip()][:6]
        metrics.append({"name": name, "aliases": aliases, **metric, "description": str(item.get("description") or "")[:200], "status": DRAFT})
    for item in (answer.get("conditions") or [])[:MAX_CONDITIONS * 2]:
        condition = str(item.get("condition") or "").strip() if isinstance(item, Mapping) else ""
        if _usable(condition, known, aggregate=False) and len(conditions) < MAX_CONDITIONS:
            conditions.append({"condition": condition, "description": str(item.get("description") or "")[:200], "status": DRAFT})
        else:
            dropped += 1
    summary = [str(line).strip()[:200] for line in (answer.get("summary") or []) if str(line).strip()][:MAX_SUMMARY]
    return {"metrics": metrics, "conditions": conditions, "summary": summary, "dropped": dropped, "unsupported": unsupported[:MAX_METRICS]}


def _structured_metric(item: Mapping[str, Any], known: set[str]) -> dict[str, Any]:
    """모델이 적은 지표 구조를 검사하고, 그 구조에서 실행할 집계식(expression)을 만든다.
    구조로 적을 수 없으면(모델이 이유를 줬거나 검사 실패) ValueError로 이유를 알린다."""
    reason = item.get("unsupportedReason")
    if isinstance(reason, str) and reason.strip():
        raise ValueError(reason.strip())
    raw_parts = item.get("parts")
    if not isinstance(raw_parts, list) or not raw_parts:
        raise ValueError("no parts")
    if len(raw_parts) > MAX_PARTS:
        raise ValueError(f"more than {MAX_PARTS} parts")
    parts: list[dict[str, Any]] = []
    for raw in raw_parts:
        if not isinstance(raw, Mapping):
            raise ValueError("a part is not an object")
        parts.append(_checked_part(raw, known))
    names = [part["name"] for part in parts]
    if len({name.lower() for name in names}) != len(names):
        raise ValueError("two parts share a name")
    formula = str(item.get("formula") or "").strip() or (names[0] if len(parts) == 1 else "")
    expression = _compiled(parts, formula)
    time_column = item.get("timeColumn")
    time_column = time_column.strip() if isinstance(time_column, str) and time_column.strip() else None
    if time_column is not None and time_column.lower() not in known:
        raise ValueError(f"time column {time_column} is not a field of the source")
    return {"parts": parts, "formula": formula, "timeColumn": time_column, "expression": expression}


def _checked_part(raw: Mapping[str, Any], known: set[str]) -> dict[str, Any]:
    """부분 하나: 이름, 대상 행 조건, 집계 함수, 컬럼, 한 건의 기준. 소스 컬럼만 쓴다."""
    name = str(raw.get("name") or "").strip()
    if not _PART_NAME.match(name):
        # 거부한 값을 이유에 남긴다: 정의 확인 화면의 툴팁에 보이고, 어떤 형식이 거부되는지 확인할 수 있다.
        raise ValueError(f"a part name must be a short name (a letter, then letters, digits, _ or single spaces; up to 31), got {name[:40]!r}")
    function = str(raw.get("function") or "").strip().upper()
    if function not in FUNCTIONS:
        raise ValueError(f"part {name}: function must be one of {', '.join(FUNCTIONS)}")
    rows = raw.get("rows")
    rows = rows.strip() if isinstance(rows, str) and rows.strip() else None
    if rows is not None and not _usable(rows, known, aggregate=False):
        raise ValueError(f"part {name}: rows is not a condition over the source fields")
    column = raw.get("column")
    column = column.strip() if isinstance(column, str) and column.strip() else None
    if column is not None and column.lower() not in known:
        raise ValueError(f"part {name}: {column} is not a field of the source")
    unit = [str(field).strip() for field in (raw.get("unit") or []) if str(field).strip()]
    if len(unit) > MAX_UNIT_FIELDS:
        # 앞의 몇 개로 자르면 나머지 컬럼만 다른 대상이 하나로 합쳐진다. 자르지 않고 거부한다.
        raise ValueError(f"part {name}: a unit of more than {MAX_UNIT_FIELDS} fields is not supported")
    if len({field.lower() for field in unit}) != len(unit):
        raise ValueError(f"part {name}: a unit field is repeated")
    if any(field.lower() not in known for field in unit):
        raise ValueError(f"part {name}: a unit field is not a field of the source")
    if function != "COUNT" and column is None:
        raise ValueError(f"part {name}: {function} needs a column")
    if function != "COUNT" and unit:
        # 한 건마다 한 번만 더하는 합계·평균은 집계식 하나로 정확히 쓸 수 없다. 비슷한 식으로 바꾸지 않는다.
        raise ValueError(f"part {name}: {function} once per unit is not supported")
    if function == "COUNT" and unit and column is not None:
        raise ValueError(f"part {name}: COUNT takes either a column or a unit")
    return {"name": name, "rows": rows, "function": function, "column": column, "unit": unit}


def _compiled(parts: Sequence[Mapping[str, Any]], formula: str) -> str:
    """부분들과 formula에서 어느 데이터베이스에서나 도는 집계식 하나. 나눗셈은 실수로 나누고
    분모가 0이면 NULL이다. formula는 부분 이름, 숫자, + - * / 와 괄호만 쓴다."""
    import sqlglot
    from sqlglot import exp

    if not formula or len(formula) > 300:
        raise ValueError("formula is missing")
    # 부분 이름은 어느 글자로든 쓸 수 있으므로, 해석 전에 내부 이름(aida_part_N)으로 바꾼다. 긴 이름부터 바꾼다.
    internal = {f"aida_part_{index}": part for index, part in enumerate(parts)}
    text = formula
    for key, part in sorted(internal.items(), key=lambda item: -len(str(item[1]["name"]))):
        text = re.sub(rf"(?<!\w){re.escape(str(part['name']))}(?!\w)", key, text)
    try:
        tree = sqlglot.parse_one(text)
    except Exception as error:  # noqa: BLE001 - 어떤 parse 실패든 지원하지 않는 식이다
        raise ValueError("formula does not parse") from error
    allowed = (exp.Column, exp.Identifier, exp.Literal, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Paren, exp.Neg)
    if any(not isinstance(node, allowed) for node in tree.walk()):
        raise ValueError("formula may use only part names, numbers, + - * / and parentheses")
    by_name = internal
    used = set()
    for column in tree.find_all(exp.Column):
        key = column.name.lower()
        if column.table or key not in by_name:
            raise ValueError(f"formula uses {column.sql()}, which is not a part")
        used.add(key)
    if used != set(by_name):
        raise ValueError("every part must appear in the formula")

    def part(node: Any) -> Any:
        if isinstance(node, exp.Column):
            return exp.Paren(this=sqlglot.parse_one(_part_sql(by_name[node.name.lower()])))
        return node

    def division(node: Any) -> Any:
        if isinstance(node, exp.Div):
            numerator = exp.Cast(this=node.this, to=exp.DataType.build("DOUBLE"))
            return exp.Div(this=numerator, expression=exp.Nullif(this=node.expression, expression=exp.Literal.number(0)))
        return node

    # transform을 쓰면 식의 맨 위 노드(부분 하나, 나눗셈 하나)도 바뀐다. 부분을 먼저 넣고 나눗셈을 고친다.
    return tree.transform(part).transform(division).sql()


def _part_sql(part: Mapping[str, Any]) -> str:
    """부분 하나의 집계: 대상 행만 CASE로 남기고, 한 건의 기준이 있으면 그 조합을 중복 없이 센다."""
    rows, function, column, unit = part["rows"], part["function"], part["column"], part["unit"]
    if unit:
        value = unit[0] if len(unit) == 1 else " || '|' || ".join(_key_component(field) for field in unit)
    elif function == "COUNT" and column is None:
        if rows is None:
            return "COUNT(*)"
        value = "1"
    else:
        value = column
    if rows is not None:
        value = f"CASE WHEN {rows} THEN {value} END"
    aggregate = f"{function}({'DISTINCT ' if unit else ''}{value})"
    # 대상 행이 하나도 없을 때 합계는 0이다(차이 식이 NULL이 되지 않게).
    return f"COALESCE({aggregate}, 0)" if function == "SUM" else aggregate


def _key_component(field: str) -> str:
    """여러 컬럼 기준의 한 칸을 되돌릴 수 있는 글로 쓴다. 값 안의 ``~``는 ``~~``, 구분자 ``|``는 ``~p``가
    되고 NULL은 ``~n``이다. 그래서 칸을 ``|``로 이어도 서로 다른 조합(``("a|b", "c")``와 ``("a", "b|c")``,
    NULL과 빈 글)이 같은 글이 되지 않는다. 같다고 보는 기준은 그 데이터베이스의 문자열 비교(collation)다."""
    text = f"REPLACE(REPLACE(CAST({field} AS TEXT), '~', '~~'), '|', '~p')"
    return f"(CASE WHEN {field} IS NULL THEN '~n' ELSE {text} END)"


def for_engine(formula: Any, dialect: str) -> Any:
    """정의 식(공통 SQL tree)을 엔진에 맞춘다. SQL Server의 ``CAST(... AS TEXT)``는 ``VARCHAR(MAX)``가 되어
    한국어처럼 그 코드 페이지에 없는 글자를 ``?``로 바꾸므로(서로 다른 값이 같아진다) ``NVARCHAR(MAX)``로 쓴다."""
    from sqlglot import exp

    if dialect != "tsql":
        return formula
    for cast in formula.find_all(exp.Cast):
        if cast.to.is_type(exp.DataType.Type.TEXT):
            cast.set("to", exp.DataType.build("NVARCHAR(MAX)", dialect="tsql"))
    return formula


def carried_confirmations(definitions: Mapping[str, Any], previous: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """새로 이해한 정의에, 예전 정의에서 사용자가 확인한 것을 잇는다. 이름과 계산 구조가 같은 지표, 글이
    같은 조건만 CONFIRMED가 된다. 확인했던 것이 바뀌었거나 사라졌으면 ``changes``에 적어 다시 보게 한다."""
    if not previous:
        return definitions
    confirmed_metrics = {str(item.get("name", "")).lower(): item for item in previous.get("metrics") or []
                         if isinstance(item, Mapping) and item.get("status") == CONFIRMED}
    confirmed_conditions = {str(item.get("condition", "")) for item in previous.get("conditions") or []
                            if isinstance(item, Mapping) and item.get("status") == CONFIRMED}
    metrics: list[Mapping[str, Any]] = []
    changes: list[dict[str, str]] = []
    seen = set()
    for metric in definitions.get("metrics") or []:
        key = str(metric.get("name", "")).lower()
        seen.add(key)
        before = confirmed_metrics.get(key)
        if before is not None and _shape(before) == _shape(metric):
            metric = {**metric, "status": CONFIRMED}
        elif before is not None:
            changes.append({"kind": "METRIC", "name": str(metric.get("name")), "change": "CHANGED"})
        metrics.append(metric)
    changes.extend({"kind": "METRIC", "name": str(item.get("name")), "change": "REMOVED"}
                   for key, item in confirmed_metrics.items() if key not in seen)
    conditions: list[Mapping[str, Any]] = []
    kept = set()
    for condition in definitions.get("conditions") or []:
        if condition.get("condition") in confirmed_conditions:
            condition = {**condition, "status": CONFIRMED}
            kept.add(condition["condition"])
        conditions.append(condition)
    changes.extend({"kind": "CONDITION", "name": text, "change": "REMOVED"} for text in sorted(confirmed_conditions - kept))
    result: dict[str, Any] = {**definitions, "metrics": metrics, "conditions": conditions}
    if changes:
        result["changes"] = changes
    return result


def _shape(metric: Mapping[str, Any]) -> str:
    """확인 상태를 이어받을지 정하는 지표의 계산 구조(설명·별칭 제외)."""
    keys = ("parts", "formula", "timeColumn", "expression")
    return json.dumps({key: metric.get(key) for key in keys}, sort_keys=True, ensure_ascii=False)


def _usable(expression: str, columns: set[str], aggregate: bool) -> bool:
    """``columns``만 쓰는 식: metric이면 집계, 아니면 행 조건."""
    import sqlglot
    from sqlglot import exp

    if not expression or len(expression) > 1000:
        return False
    try:
        tree = sqlglot.parse_one(expression)
    except Exception:  # noqa: BLE001 - any parse failure drops the definition
        return False
    if any(True for _ in tree.find_all(exp.Select, exp.Subquery, exp.Table)):
        return False
    if any(_function_name(node).lower().startswith(_FORBIDDEN_FUNCTIONS) for node in tree.find_all(exp.Func)):
        return False
    # 문서형 컬렉션의 필드는 점으로 이은 경로다(customer.region): 컬럼 이름이나 이은 경로 중 하나가 소스 필드면 된다.
    if any(column.name.lower() not in columns and ".".join(part.name for part in column.parts).lower() not in columns
           for column in tree.find_all(exp.Column)):
        return False
    has_aggregate = any(True for _ in tree.find_all(exp.AggFunc))
    if aggregate != has_aggregate:
        return False
    return portable_problem(expression, metric=aggregate) is None


def portable_problem(expression: str, metric: bool) -> str | None:
    """정의 식이 AIDA가 모든 엔진에서 같은 뜻으로 쓸 수 있는 문법만 쓰면 None, 아니면 처음 걸린 것의 이름.

    조건(행 조건, 소스 조건)은 컬럼, literal(문자·숫자·참거짓·NULL), 비교, AND/OR/NOT, IN, BETWEEN, IS NULL, LIKE,
    사칙연산, LOWER·UPPER·COALESCE만 쓴다. 지표 식은 AIDA가 구조에서 만든 것이므로 거기에 집계(COUNT·SUM·AVG·MIN·MAX,
    DISTINCT), CASE, NULLIF, 실수·글로의 CAST, REPLACE, 글 잇기(||)가 더해진다. 엔진마다 다르게 쓰이는 것(참거짓, 실수 타입,
    글 잇기)은 sqlglot이 엔진 문법으로 쓰고, 그 결과는 엔진별 테스트가 고정한다. 그 밖의 함수는 엔진마다 뜻이 다를 수
    있으므로(예: MySQL ``LENGTH``는 바이트 수) 정의로 쓰지 않는다."""
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(expression)
    except Exception:  # noqa: BLE001 - 읽을 수 없는 식은 쓸 수 없다
        return "unreadable expression"
    allowed: tuple[type, ...] = (exp.Column, exp.Identifier, exp.Literal, exp.Boolean, exp.Null, exp.Paren, exp.Neg, exp.Not, exp.And,
                                 exp.Or, exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Is, exp.In, exp.Between, exp.Like,
                                 exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Lower, exp.Upper, exp.Coalesce)
    if metric:
        allowed += (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Distinct, exp.Case, exp.If, exp.Nullif, exp.Cast, exp.DataType,
                    exp.DPipe, exp.Star)
    for node in tree.walk():
        if isinstance(node, exp.Anonymous) and metric and str(node.name).upper() == "REPLACE":
            continue
        if isinstance(node, exp.Cast) and not (node.to.is_type(exp.DataType.Type.DOUBLE) or node.to.is_type(exp.DataType.Type.TEXT)):
            return f"CAST AS {node.to.sql()}"
        if not isinstance(node, allowed):
            return _function_name(node) if isinstance(node, exp.Func) else type(node).__name__
    return None


def _function_name(node: Any) -> str:
    from sqlglot import exp

    return str(node.name if isinstance(node, exp.Anonymous) else node.sql_name())
