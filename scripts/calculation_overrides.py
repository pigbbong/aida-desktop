"""이번 계산 변경(overrides): 질문이 확인된 정의와 다른 기준을 명시할 때 이번 계산에만 적용하는 변경.

변경 하나는 정의 전체가 아니라 지정한 구성 요소 하나만 바꾼다:
- 소스 조건(CONDITION): 확인된 조건 하나 전체(WHOLE)를 빼거나(DROP) 다른 조건으로 바꾼다(REPLACE).
- 지표(METRIC): 확인된 지표 하나의 기간 기준 컬럼(TIME_COLUMN), 부분 하나의 대상 행(PART_ROWS) 또는 집계 단위(UNIT).
  바뀐 지표의 식은 구조에서 다시 만든다(note_definitions). 지정하지 않은 구성 요소는 그대로 남는다.
코드가 보장하는 것: 대상이 그 소스에 실제로 있고 확인된 상태인지, 새 값이 정의를 저장할 때와 같은 검사를 통과하는지,
근거 표현(quote)이 질문에 실제로 있는지, 같은 구성 요소를 두 번 바꾸지 않는지. 어긋나면 ValueError(모델에게 보내는 이유)다.
그 표현이 정말 그 변경을 뜻하는지는 모델의 판단이므로 결과에 원래 정의·바뀐 부분·근거 표현을 항상 남긴다.
저장된 정의는 바꾸지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from note_definitions import CONFIRMED, _checked_part, _compiled, _usable

MAX_OVERRIDES = 6
_COMPONENTS = {"CONDITION": ("WHOLE",), "METRIC": ("TIME_COLUMN", "PART_ROWS", "UNIT")}
_ACTIONS = ("DROP", "REPLACE")


@dataclass(frozen=True)
class Override:
    """검사를 통과한 변경 하나. ``value``는 조건 식, 컬럼 이름, 집계 단위 컬럼 목록(tuple) 또는 None(DROP)."""

    source_id: str
    kind: str
    target: str
    component: str
    part: str | None
    action: str
    value: Any
    quote: str


def with_source_ids(raw: Any, tables: Mapping[str, str]) -> Any:
    """모델이 쓴 변경의 대상 테이블(``sqlTable``, 모델이 문서에서 본 유일한 식별자)을 요청 카탈로그의 sourceId로 바꾼다.
    ``tables``는 sourceId -> sqlTable. 응답을 읽는 경계에서 한 번만 바꾸고 이후 검사·실행·저장은 sourceId로 한다.
    이름은 카탈로그 이름과 정확히 같아야 한다(schema 포함, 대소문자·따옴표 무시). 없거나 다른 이름은 추측해 잇지 않고 거부한다."""
    from sql_guard import table_key

    if not isinstance(raw, list):
        return raw
    by_key: dict[tuple[str, str], list[str]] = {}
    for source_id, table in tables.items():
        by_key.setdefault(table_key(table), []).append(source_id)
    converted = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            converted.append(entry)
            continue
        name = entry.get("sqlTable")
        matches = by_key.get(table_key(name), []) if isinstance(name, str) and name.strip() else []
        if len(matches) != 1:
            known = ", ".join(sorted(tables.values()))
            raise ValueError(f"Override sqlTable {name!r} is not one table of this request; give the definition's table by its sqlTable name exactly ({known}).")
        converted.append({**{key: value for key, value in entry.items() if key != "sqlTable"}, "sourceId": matches[0]})
    return converted


def checked_overrides(raw: Any, request_text: str, definitions: Mapping[str, Mapping[str, Any] | None],
                      columns: Mapping[str, Sequence[str]], tables: Mapping[str, str] | None = None) -> tuple[Override, ...]:
    """모델의 ``overrides``(``with_source_ids``를 거친 것)를 검사한다. ``definitions``와 ``columns``는 이 요청의 소스별 현재 정의와
    컬럼 이름, ``tables``는 sourceId -> sqlTable이다. 모델에게 돌려보내는 이유는 모델이 본 테이블 이름으로 쓴다."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("overrides must be a list.")
    if len(raw) > MAX_OVERRIDES:
        raise ValueError(f"Give at most {MAX_OVERRIDES} overrides.")
    checked: list[Override] = []
    seen: set[tuple[str, str, str, str, str]] = set()
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise ValueError("Each override must be an object.")
        override = _checked(entry, request_text, definitions, columns, tables or {})
        key = (override.source_id, override.kind, override.target.lower(), override.component, (override.part or "").lower())
        if key in seen:
            raise ValueError(f"Two overrides change the same part of '{override.target}'; give one.")
        seen.add(key)
        checked.append(override)
    return tuple(checked)


def _checked(entry: Mapping[str, Any], request_text: str, definitions: Mapping[str, Mapping[str, Any] | None],
             columns: Mapping[str, Sequence[str]], tables: Mapping[str, str]) -> Override:
    source_id = str(entry.get("sourceId") or "")
    if source_id not in definitions:
        raise ValueError(f"Override sourceId '{source_id}' is not a source of this request.")
    table = tables.get(source_id, source_id)
    kind, component, action = (str(entry.get(key) or "").strip().upper() for key in ("kind", "component", "action"))
    if kind not in _COMPONENTS or component not in _COMPONENTS[kind] or action not in _ACTIONS:
        raise ValueError("Override kind must be CONDITION (component WHOLE) or METRIC (component TIME_COLUMN, PART_ROWS or UNIT), "
                         "with action DROP or REPLACE.")
    quote = entry.get("quote")
    if not is_quoted(quote, request_text):
        raise ValueError(f"Override quote {quote!r} is not words of the question: give an override only for a change the question states, "
                         "with its words copied exactly.")
    known = {name.lower() for name in columns.get(source_id, ())}
    stated = definitions[source_id] or {}
    target = entry.get("target")
    part = entry.get("part") if isinstance(entry.get("part"), str) and entry["part"].strip() else None
    value = entry.get("value")
    if kind == "CONDITION":
        condition = next((item for item in stated.get("conditions") or [] if isinstance(item, Mapping)
                          and item.get("status") == CONFIRMED and item.get("condition") == target), None)
        if condition is None:
            raise ValueError(f"Override target {target!r} is not a confirmed condition of {table}; copy a confirmed condition's text exactly.")
        override = Override(source_id, kind, str(target), component, None, action, _condition_value(action, value, known), quote.strip())
        return override
    metric = next((item for item in stated.get("metrics") or [] if isinstance(item, Mapping) and item.get("status") == CONFIRMED
                   and str(item.get("name", "")).lower() == str(target or "").strip().lower()), None)
    if metric is None:
        raise ValueError(f"Override target {target!r} is not a confirmed metric of {table}.")
    if not metric.get("parts"):
        raise ValueError(f"Metric '{metric['name']}' has only a stored formula, so a part of it cannot be changed.")
    if component == "TIME_COLUMN":
        if action == "REPLACE" and (not isinstance(value, str) or value.strip().lower() not in known):
            raise ValueError(f"A TIME_COLUMN override needs a column of {table} as its value.")
        override = Override(source_id, kind, str(metric["name"]), component, None, action, value.strip() if action == "REPLACE" else None, quote.strip())
    else:
        names = {str(item.get("name", "")).lower(): str(item.get("name")) for item in metric["parts"]}
        if part is None or part.strip().lower() not in names:
            raise ValueError(f"A {component} override names one part of '{metric['name']}': {', '.join(names.values())}.")
        if component == "PART_ROWS":
            changed = _condition_value(action, value, known)
        elif action == "DROP":
            changed = ()
        else:
            items = [value] if isinstance(value, str) else value
            if not isinstance(items, list) or not items or not all(isinstance(item, str) and item.strip() for item in items):
                raise ValueError("A UNIT override needs the unit columns as its value.")
            changed = tuple(item.strip() for item in items)
        override = Override(source_id, kind, str(metric["name"]), component, names[part.strip().lower()], action, changed, quote.strip())
    try:
        overridden_metric(metric, [override], known)
    except ValueError as error:
        raise ValueError(f"The override of '{metric['name']}' gives a metric AIDA cannot compute: {error}.") from error
    return override


def _condition_value(action: str, value: Any, known: set[str]) -> str | None:
    if action == "DROP":
        return None
    if not isinstance(value, str) or not _usable(value.strip(), known, aggregate=False):
        raise ValueError("A REPLACE override needs a row condition over the source's columns as its value.")
    return value.strip()


def overridden_conditions(conditions: Sequence[Mapping[str, Any]], overrides: Sequence[Override]) -> list[Mapping[str, Any]]:
    """확인된 조건들에 그 소스의 조건 변경을 적용한다: 뺀 조건은 빠지고, 바꾼 조건은 새 식이 된다."""
    by_target = {override.target: override for override in overrides if override.kind == "CONDITION"}
    applied: list[Mapping[str, Any]] = []
    for condition in conditions:
        override = by_target.get(str(condition.get("condition")))
        if override is None:
            applied.append(condition)
        elif override.action == "REPLACE":
            applied.append({**condition, "condition": override.value, "overridden": True})
    return applied


def overridden_metric(metric: Mapping[str, Any], overrides: Sequence[Override], known: set[str]) -> Mapping[str, Any]:
    """그 지표의 변경을 적용한 지표. 식은 바뀐 구조에서 다시 만들고(부분 검사 포함, ``known``은 소스 컬럼 이름 소문자),
    기간 기준 컬럼 변경은 식을 바꾸지 않는다."""
    mine = [override for override in overrides if override.kind == "METRIC" and override.target.lower() == str(metric.get("name", "")).lower()]
    if not mine:
        return metric
    changed = {**metric, "parts": [dict(part) for part in metric["parts"]]}
    for override in mine:
        if override.component == "TIME_COLUMN":
            changed["timeColumn"] = override.value
            continue
        part = next(item for item in changed["parts"] if str(item["name"]).lower() == str(override.part).lower())
        part["rows" if override.component == "PART_ROWS" else "unit"] = override.value if override.component == "PART_ROWS" else list(override.value)
    if any(override.component != "TIME_COLUMN" for override in mine):
        changed["parts"] = [_checked_part(part, known) for part in changed["parts"]]
        changed["expression"] = _compiled(changed["parts"], str(changed.get("formula") or ""))
    return changed


def override_record(override: Override, table: str, definitions: Mapping[str, Any] | None) -> dict[str, Any]:
    """결과에 남기는 변경: 무엇을 어떻게 바꿨는지, 원래 값, 질문의 근거 표현."""
    record: dict[str, Any] = {"sourceId": override.source_id, "table": table, "kind": override.kind, "target": override.target,
                              "component": override.component, "action": override.action, "quote": override.quote}
    if override.part is not None:
        record["part"] = override.part
    if override.value is not None:
        record["value"] = list(override.value) if isinstance(override.value, tuple) else override.value
    stated = definitions or {}
    if override.kind == "CONDITION":
        record["original"] = override.target
    else:
        metric = next(item for item in stated.get("metrics") or [] if str(item.get("name", "")).lower() == override.target.lower())
        if override.component == "TIME_COLUMN":
            record["original"] = metric.get("timeColumn")
        else:
            part = next(item for item in metric["parts"] if str(item["name"]).lower() == str(override.part).lower())
            record["original"] = part.get("rows") if override.component == "PART_ROWS" else list(part.get("unit") or [])
    return record


def is_quoted(quote: Any, request_text: str) -> bool:
    """모델이 근거로 든 말이 요청에 실제로 있는지(공백·대소문자만 맞춘다). 한 글자는 어디에나 있어 근거가 되지 않는다."""
    return isinstance(quote, str) and len(quote.strip()) >= 2 and _normal(quote) in _normal(request_text)


def _normal(text: str) -> str:
    return " ".join(str(text).lower().split())
