"""실행한 MongoDB 집계의 결과 검사: 집계와 결과를 읽어 지적과 계산 기준을 만든다.

planner(``mongo_planning``)와 독립이다. 필요한 입력은 ``ResultChecks``의 필드로 받고 planner의 상태를 읽거나 바꾸지 않는다. 지적을 보고
다시 쓸지, 모델에게 물을지, 답의 상태를 무엇으로 할지는 planner가 정한다. 데이터는 ``mongo_runner``의 제한된 읽기로만 확인한다.

결과 검사는 SQL과 같은 지적에 문서 구조의 지적을 더한다.
- 다시 쓰기: ``$unwind`` 뒤에 펼친 배열 밖(문서 단위) 값을 합하거나 평균한 것(UNWOUND_SUM: 주문 합계가 상품 수만큼 더해진다. 값 하나가
  한 묶음에 두 번 이상 들어간 것을 데이터로 확인했을 때만이다, ``mongo_repeats``),
  자기 자신으로 나눈 비율, 선언과 어긋난 결과 형태(VALUE_ROWS, ROW_LIMIT, RATE_RANGE).
- 경고: 행 없음, 0이거나 빈 답, 같은 비율, 늘어나는 깔때기, 데이터에 없는 비교 값, 조건에 맞는 문서 없음, 기간의 데이터 범위,
  ``$unwind`` 뒤에 센 건수(UNWOUND_COUNT: 원소 수인지 문서 수인지 모델에게 한 번 묻는다), 글자가 섞인 숫자 경로의 합계(MIXED_SUM)와
  크기 비교·최댓값(MIXED_ORDER, ``mongo_mixed_values``).
- 정의: 질문이 부른 정의된 지표를 쓰지 않은 것(UNUSED_METRIC)과 지표의 기간 기준 필드가 아닌 곳에 건 기간(PERIOD_COLUMN)은 다시 쓰게 한다.
"""

from __future__ import annotations

import datetime
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Collection, Mapping, Sequence

from analysis_limits import MAX_ANSWER_ROWS
from analysis_models import AnalysisError, AnalysisResult, AnalysisSource
import period_coverage
import result_checks
from mongo_expressions import unwind_path
from mongo_facts import Aggregate, Condition, PipelineFacts, Unwind, inner_pipelines, pipeline_facts
from mongo_guard import parse_pipeline
from mongo_mixed_values import SKIPPED, mixed_uses
from mongo_repeats import ENTERED, entered_pipeline, group_after
from mongo_runner import longest_array, matching_documents, probe_number, value_bounds, value_occurs
from planner_answers import definitions_of, status_of
from result_checks import MAX_CHECKED_CONDITIONS, MAX_CONDITION_CHARACTERS, MAX_PARALLEL_CHECKS
from user_time import local_time, user_zone

# 저장 타입 가운데 숫자.
NUMBER_TYPES = frozenset({"int", "long", "double", "decimal", "number"})
# 결과 검사가 조건을 다시 물을 때 쓰는 MongoDB 연산(mongo_facts.Condition의 연산 이름 → 연산자).
_OPERATORS = {"EQ": "$eq", "NE": "$ne", "GT": "$gt", "GTE": "$gte", "LT": "$lt", "LTE": "$lte", "IN": "$in", "NIN": "$nin"}


# 문서를 하나씩 다루는 단계: 앞에서 문서를 덜 걸러도 원래 있던 문서의 배열은 그대로 남는다.
_PER_ROW = frozenset({"$match", "$project", "$addFields", "$set", "$unset", "$unwind", "$lookup"})


@dataclass(frozen=True)
class _Execution:
    """검사할 집계 하나: 읽기 시작하는 컬렉션, 거기서부터의 모든 단계, 그 사실, 바깥 문서마다 따로 도는지."""

    collection: str
    pipeline: Sequence[Mapping[str, Any]]
    facts: PipelineFacts
    per_document: bool


def _standalone(before: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]] | None:
    """바깥 문서마다 도는 안쪽 집계의 앞 단계를 따로 실행할 수 있게 한 것: 바깥 값(``$$변수``)을 쓰는 ``$match``를 뺀다. 문서가 더 많아질
    뿐이라 여기서 되풀이가 없으면 원래도 없다. 고르거나 묶는 단계가 있으면 다른 문서를 고를 수 있으므로 확인할 수 없다(None)."""
    if any(next(iter(stage)) not in _PER_ROW for stage in before):
        return None
    return [stage for stage in before if not ("$match" in stage and "$$" in json.dumps(stage, default=str))]


@dataclass(frozen=True)
class ResultChecks:
    """실행 한 번의 검사에 필요한 입력."""

    sources: Mapping[str, AnalysisSource]
    # 컬렉션 이름 → 소스 ID, 소스 ID → 카탈로그 항목(필드 타입, 관찰한 값).
    collections: Mapping[str, str]
    catalog: Mapping[str, Any]
    clock: Callable[[], datetime.datetime]
    request_text: str
    # 모델이 선언한 계산(rowsAre, measureKind, rateScale)과 적용한 정의·기간의 기록.
    statement: Mapping[str, Any]
    definitions: Mapping[str, Any]
    # ``definitions["periods"]``의 기간마다 시각까지 쓴 것인지.
    period_timed: Sequence[bool]
    chart_type: str | None
    # 두 컬렉션 사이에 사용자가 지정한 참조.
    reference_pairs: Callable[[str, str], list[dict[str, str]]]

    def basis(self, collection: str, facts: PipelineFacts) -> dict[str, Any]:
        """집계의 계산 기준: 읽는 컬렉션, 적용 기간, 비교 조건, 펼친 배열(첫 집계와 대조해 달라진 것을 보인다)."""
        periods = [dict(period) for period in self.definitions.get("periods") or []]
        period_fields = _fields_of(collection, periods)
        return {
            "tables": sorted(facts.collections),
            "periods": periods,
            "filters": sorted(({"field": f"{collection}.{condition.field}", "operator": condition.operator,
                                "values": [_value_text(value) for value in condition.values]}
                               for condition in facts.conditions if condition.field not in period_fields),
                              key=lambda entry: (entry["field"], entry["operator"], entry["values"])),
        }

    def findings(self, parameters: Mapping[str, Any], result: AnalysisResult, facts: PipelineFacts) -> list[dict[str, Any]]:
        collection = str(parameters.get("collection", ""))
        source_id = self.collections.get(collection)
        found: list[dict[str, Any]] = [*self._definition_items(facts.collections)]
        for execution in self._executions(collection, parameters, facts):
            found.extend(entry for entry in self._calculation_items(execution) if entry not in found)
        if self.chart_type == "funnel":
            found.extend(result_checks.growing_funnel_items(result, parameters.get("valueColumn")))
        # 결과가 선언과 어긋나는 것(값 하나인데 여러 행, 행 상한, rate 범위·같은 값)은 SQL과 같은 검사다(선언만 읽는다).
        found.extend(result_checks.declaration_items(self.statement, parameters, result, MAX_ANSWER_ROWS))
        found.extend(result_checks.value_items(result, parameters.get("valueColumn"), "pipeline"))
        if source_id is None:
            return found
        checks: list[Callable[[], dict[str, Any] | None]] = []
        periods = list(self.definitions.get("periods") or [])
        period_fields = _fields_of(collection, periods)
        for condition in facts.conditions:
            if condition.operator in {"EQ", "IN", "NE", "NIN"} and self._is_text(source_id, condition.field):
                stored = self._stored(source_id, condition.field)
                for value in [value for value in condition.values if isinstance(value, str)][:5]:
                    if stored is None or value not in stored:
                        checks.append(self._absent_value_check(collection, condition.field, value, stored, condition.operator in {"EQ", "IN"}))
        if any(entry["code"] in {"NO_ROWS", "ZERO_VALUE", "EMPTY_VALUE"} for entry in found):
            conditions = [condition for condition in facts.conditions if condition.field not in period_fields
                          and not (condition.operator in {"EQ", "IN"} and self._is_text(source_id, condition.field))]
            for condition in conditions[:MAX_CHECKED_CONDITIONS]:
                checks.append(self._unmatched_condition_check(collection, condition))
        by_field: dict[str, list[Mapping[str, Any]]] = {}
        for period in period_coverage.requested(periods, self.period_timed):
            by_field.setdefault(str(period.get("field", "")), []).append(period)
        checks.extend(self._coverage_check(label, items) for label, items in by_field.items())
        if checks:
            with ThreadPoolExecutor(max_workers=min(len(checks), MAX_PARALLEL_CHECKS)) as pool:
                found.extend(entry for entry in pool.map(lambda check: check(), checks) if entry)
        return found

    def _definition_items(self, reads: Collection[str]) -> list[dict[str, Any]]:
        """정의의 지적(SQL planner와 같은 규칙): 질문이 집계가 읽는 컬렉션의 정의된 지표를 그 이름이나 별칭으로 불렀는데 집계가 지표 자리로
        쓰지 않았다(UNUSED_METRIC, 확인된 지표면 다시 쓰기), 지표를 쓴 집계가 지표의 기간 기준 필드가 아닌 곳에 기간을 걸었다(PERIOD_COLUMN)."""
        definitions = self.definitions
        applied = set(definitions.get("metrics") or [])
        metrics = {f"{collection}:{metric.get('name')}": (collection, metric) for collection in sorted(reads) if collection in self.collections
                   for metric in ((definitions_of(self.sources[self.collections[collection]]) or {}).get("metrics") or []) if isinstance(metric, Mapping)}
        called = result_checks.mentioned_names(self.request_text, {
            key: [str(metric.get("name", "")), *(str(alias) for alias in metric.get("aliases") or [])] for key, (_, metric) in metrics.items()})
        found: list[dict[str, Any]] = []
        for key in dict.fromkeys(next(iter(keys)) for keys in called.values() if len(keys) == 1):
            if key not in applied:
                collection, metric = metrics[key]
                found.append(result_checks.item(
                    "UNUSED_METRIC", f"The request asks for '{metric['name']}', which the note of {collection} defines; write "
                                     f'{{"$aidaMetric": "{metric["name"]}"}} as the $group output that computes it.',
                    metric=str(metric["name"]), table=collection, status=status_of(metric)))
        found.extend(period_coverage.period_column_items(definitions))
        return found

    def _executions(self, collection: str, parameters: Mapping[str, Any], facts: PipelineFacts) -> list[_Execution]:
        """집계 자체와 그 안의 안쪽 집계들. 계산이 맞는지는 어느 깊이에서 계산했든 같은 규칙으로 본다."""
        try:
            pipeline = parse_pipeline(parameters.get("pipeline"))
        except AnalysisError:
            return [_Execution(collection, [], facts, False)]
        return [_Execution(collection, pipeline, facts, False),
                *(_Execution(inner.collection, inner.whole, pipeline_facts(inner.collection, inner.whole), inner.per_document)
                  for inner in inner_pipelines(collection, pipeline))]

    def _calculation_items(self, execution: _Execution) -> list[dict[str, Any]]:
        """집계 하나의 계산에 대한 지적: 자기 나눗셈, 펼친 배열의 되풀이, 글자가 섞인 합계, 정한 관계와 다른 조인."""
        facts = execution.facts
        found = [result_checks.item(
            "SELF_DIVISION", f"The pipeline divides {expression} by itself, so that ratio is the same constant in every row: check whether "
                             "this is the intended ratio or the numerator lost its own condition.")
            for expression in dict.fromkeys(facts.self_divisions)]
        repeated, unchecked = self._repeating_arrays(execution)
        for (aggregate, array), entered in self._entered_sums(execution, [item for item in facts.unwound_sums if item[1] in repeated | unchecked], unchecked):
            if entered is None:
                found.append(result_checks.item(
                    "REPEATS_UNCHECKED", f"'{aggregate.output}' applies {aggregate.function} to {', '.join(aggregate.paths)}, a document-level value, after "
                                         f"$unwind of '{array}', and AIDA could not check whether the same value enters a group more than once: if it can, total "
                                         "the value before unwinding.", array=array, valued=", ".join(aggregate.paths), ask=True))
            elif entered > 1:
                found.append(result_checks.item(
                    "UNWOUND_SUM", f"'{aggregate.output}' applies {aggregate.function} to {', '.join(aggregate.paths)}, a document-level value, after "
                                   f"$unwind of '{array}': each document's value is repeated once per element of '{array}'. Total it before unwinding, "
                                   f"or group the unwound documents back by _id first and take the value with $first." + result_checks.REPEAT_QUOTE_REQUEST,
                    column=aggregate.output, array=array))
        for aggregate, array in facts.unwound_counts:
            if array not in repeated | unchecked:
                continue
            found.append(result_checks.item(
                "UNWOUND_COUNT", f"'{aggregate.output}' counts after $unwind of '{array}', so it counts elements of '{array}', not documents: if the "
                                 f"question counts documents, count before unwinding or count distinct _id.", column=aggregate.output, array=array,
                ask=True))
        found.extend(self._mixed_values(self.collections.get(execution.collection), execution.pipeline))
        found.extend(self._reference_items(execution.collection, facts))
        return found

    def _entered_sums(self, execution: _Execution, sums: Sequence[tuple[Aggregate, str]], unchecked: Collection[str]
                      ) -> list[tuple[tuple[Aggregate, str], int | None]]:
        """합계·평균마다 ``_entered``. 집계 하나에 확인 하나라 수를 제한하고, 넘친 것은 확인하지 못한 것이다."""
        checked = [item for item in sums if item[1] not in unchecked][:result_checks.MAX_REPEAT_PROBES]
        if not checked:
            return [(item, None) for item in sums]
        with ThreadPoolExecutor(max_workers=min(len(checked), MAX_PARALLEL_CHECKS)) as pool:
            measured = dict(zip(((aggregate.output, array) for aggregate, array in checked), pool.map(lambda item: self._entered(execution, *item), checked)))
        return [((aggregate, array), measured.get((aggregate.output, array))) for aggregate, array in sums]

    def _entered(self, execution: _Execution, aggregate: Aggregate, array: str) -> int | None:
        """``aggregate``의 값 하나가 ``array``를 펼친 것 때문에 한 묶음에 들어간 최대 횟수(펼친 뒤의 조건과 묶음 키를 지난 것). 확인하지 못했으면 None.
        바깥 문서마다 도는 안쪽 집계는 바깥 값이 거르는 것을 재현할 수 없으므로, 원소가 여럿이라는 것만으로 되풀이라고 단정하지 않는다."""
        if execution.per_document:
            return None
        unwound = {unwind.stage: unwind.path for unwind in execution.facts.unwinds}
        most = 0
        for stage in [stage for stage, path in unwound.items() if path == array]:
            group = group_after(execution.pipeline, stage)
            if group is None or aggregate.output not in execution.pipeline[group]["$group"]:
                continue
            pipeline = entered_pipeline(execution.pipeline, unwound, stage, aggregate.output, aggregate.paths)
            entered = probe_number(self.sources, execution.collection, pipeline, ENTERED) if pipeline is not None else None
            if entered is None:
                return None
            most = max(most, entered)
        return most

    def _repeating_arrays(self, execution: _Execution) -> tuple[set[str], set[str]]:
        """지적할 집계가 걸린 펼친 배열 가운데, 이 집계의 데이터에서 원소가 둘 이상인 문서가 실제로 있는 것. 고유한 키로 붙인 컬렉션처럼
        늘 하나뿐인 배열은 펼쳐도 문서 값이 되풀이되지 않는다. 합계가 실제로 되풀이됐는지는 여기 든 배열만 ``_entered``로 더 확인한다.
        (되풀이가 확인된 배열, 확인하지 못한 배열)이다."""
        facts = execution.facts
        arrays = {array for _, array in (*facts.unwound_sums, *facts.unwound_counts)}
        if not arrays:
            return set(), set()
        unwinds = [unwind for unwind in facts.unwinds if unwind.path in arrays]

        def longest(unwind: Unwind) -> int | None:
            before = _standalone(execution.pipeline[:unwind.stage]) if execution.per_document else execution.pipeline[:unwind.stage]
            path = unwind_path(execution.pipeline[unwind.stage]["$unwind"])
            return longest_array(self.sources, execution.collection, before, str(path)) if before is not None else None

        with ThreadPoolExecutor(max_workers=min(len(unwinds), MAX_PARALLEL_CHECKS)) as pool:
            sizes = [(unwind.path, size) for unwind, size in zip(unwinds, pool.map(longest, unwinds))]
        repeated = {path for path, size in sizes if size is not None and size > 1}
        return repeated, {path for path, size in sizes if size is None} - repeated

    def _reference_items(self, collection: str, facts: PipelineFacts) -> list[dict[str, Any]]:
        """사용자가 참조를 지정한 두 컬렉션을 다른 필드로 이은 ``$lookup``. 질문이 그 키를 뜻할 수 있으므로 모델에게 한 번 알린다.
        안쪽 pipeline으로만 잇는 ``$lookup``은 어느 필드로 이었는지 읽지 못하므로 보지 않는다."""
        found: list[dict[str, Any]] = []
        for joined in facts.lookups:
            pairs = self.reference_pairs(joined.source or collection, joined.target)
            if not pairs or joined.source is not None and any((joined.field, joined.foreign) == (pair["local"], pair["foreign"]) for pair in pairs):
                continue
            local = f"{joined.source}.{joined.field}" if joined.source is not None else f"'{joined.field}', a value computed in the pipeline,"
            set_by_user = "; ".join(f"{pair['collection']}.{pair['field']} -> {pair['toCollection']}.{pair['toField']}" for pair in pairs)
            found.append(result_checks.item(
                "OTHER_REFERENCE", f"The user set the reference between {joined.source or collection} and {joined.target} as {set_by_user}, but the $lookup "
                                   f"joins {local} with {joined.target}.{joined.foreign}: join on the set reference unless the question asks for that other key.",
                table=joined.target, ask=True))
        return found

    def _mixed_values(self, source_id: str | None, pipeline: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """표본에서 숫자와 글자를 함께 담은 경로를 변환 없이 더하거나(글자를 조용히 건너뛴다) 크기로 견준 것(모든 글자가 모든 숫자보다 크다).
        모델에게 한 번 알린다(의도일 수 있다)."""
        structure = getattr(self.sources[source_id].metadata, "document_structure", None) if source_id is not None else None
        if structure is None:
            return []
        types = {item.path: dict(item.types) for item in structure.fields}
        mixed = {path for path, shares in types.items() if shares.get("string", 0.0) > 0 and any(name in NUMBER_TYPES for name in shares)}
        found: list[dict[str, Any]] = []
        for path, use, operator in mixed_uses(pipeline, mixed):
            held = f"'{path}' holds text in about {types[path]['string']:.0%} of the sampled values, "
            if use == SKIPPED:
                found.append(result_checks.item(
                    "MIXED_SUM", f"{held}which {operator} skips: convert it with $convert (onError null) if those values are numbers written as text.",
                    field=path, ask=True))
            else:
                found.append(result_checks.item(
                    "MIXED_ORDER", f"{held}and {operator} puts every text above every number: convert it with $convert (onError null) first, or keep "
                                   "only the numbers with $isNumber.", field=path, ask=True))
        return found

    def _absent_value_check(self, collection: str, path: str, value: str, stored: set[str] | None, ask: bool) -> Callable[[], dict[str, Any] | None]:
        def check() -> dict[str, Any] | None:
            if value_occurs(self.sources, collection, path, value) is not False:
                return None
            hint = f" Stored values include: {', '.join(sorted(stored)[:12])}." if stored else ""
            return result_checks.item("VALUE_NOT_FOUND", f"'{value}' does not occur in {collection}.{path}.{hint}",
                                      field=f"{collection}.{path}", column=path, value=value, ask=True if ask else None)
        return check

    def _unmatched_condition_check(self, collection: str, condition: Condition) -> Callable[[], dict[str, Any] | None]:
        def check() -> dict[str, Any] | None:
            match = _condition_match(condition)
            if match is None or matching_documents(self.sources, collection, match) is not False:
                return None
            shown = json.dumps(match, ensure_ascii=False, default=str)[:MAX_CONDITION_CHARACTERS]
            return result_checks.item("CONDITION_UNMATCHED", f"No document of {collection} satisfies {shown}.",
                                      field=f"{collection}.{condition.field}", column=condition.field, condition=shown, ask=True)
        return check

    def _coverage_check(self, label: str, periods: Sequence[Mapping[str, Any]]) -> Callable[[], dict[str, Any] | None]:
        """적용 기간이 그 필드의 데이터 범위 밖으로 나가는지(``period_coverage.coverage_item``). 범위는 컬렉션 전체의 날짜 값 최솟값·최댓값이다."""
        def check() -> dict[str, Any] | None:
            data = data_range(self.sources, self.collections, label)
            now = self.clock().astimezone(user_zone()).replace(tzinfo=None)
            return period_coverage.coverage_item(label, periods, data, now, "document") if data is not None else None
        return check

    def _stored(self, source_id: str, path: str) -> set[str] | None:
        observed = (getattr(self.catalog.get(source_id), "observed_values", None) or {}).get(path)
        return {str(value) for value in observed} if observed else None

    def _is_text(self, source_id: str, path: str) -> bool:
        for item in getattr(self.catalog.get(source_id), "fields", ()) or ():
            if item.name == path:
                return (item.data_type or "").lower() in {"string", "array<string>"}
        return False


def data_range(sources: Mapping[str, AnalysisSource], collections: Mapping[str, str], label: str) -> period_coverage.DataRange | None:
    """기간 필드(``컬렉션.경로``)의 데이터 범위(현지 시각). 날짜 값만 본다. 읽지 못하면 None."""
    collection, _, path = label.partition(".")
    if collection not in collections or not path:
        return None
    bounds = value_bounds(sources, collection, path)
    if bounds is None or not all(isinstance(value, datetime.datetime) for value in bounds):
        return None
    return period_coverage.DataRange.of(*(
        local_time(value if value.tzinfo is not None else value.replace(tzinfo=datetime.timezone.utc)).replace(tzinfo=None)
        for value in bounds))


def _fields_of(collection: str, periods: Sequence[Mapping[str, Any]]) -> set[str]:
    """기간 가운데 이 컬렉션의 필드에 건 것의 경로(``컬렉션.경로``에서)."""
    labels = [str(period.get("field", "")) for period in periods]
    return {label[len(collection) + 1:] for label in labels if label.startswith(f"{collection}.")}


def _condition_match(condition: Condition) -> dict[str, Any] | None:
    """결과 검사가 다시 묻는 ``$match`` 본문 하나(필드 하나와 상수). 만들 수 없으면 None."""
    if condition.operator in {"IN", "NIN"}:
        return {condition.field: {_OPERATORS[condition.operator]: list(condition.values)}}
    if condition.operator in _OPERATORS and len(condition.values) == 1:
        return {condition.field: {_OPERATORS[condition.operator]: condition.values[0]}}
    if condition.operator == "EXISTS" and len(condition.values) == 1:
        return {condition.field: {"$exists": bool(condition.values[0])}}
    return None


def _value_text(value: Any) -> str:
    if isinstance(value, datetime.datetime):
        return value.isoformat(timespec="minutes")
    return str(value)[:MAX_CONDITION_CHARACTERS]
