"""집계 결과의 답 문장과 결과 컬럼 표시 이름.

planner는 placeholder만 있는 답 템플릿을 쓴다(결과를 보지 못했으므로).
이 모듈이 실제 결과 행으로 placeholder를 채우고 숫자, 단위, 시간 라벨을 서식화하므로
답의 모든 숫자는 결과에서 온다. 템플릿이 없거나, placeholder 밖에 숫자가 있거나, 결과 형태가 허용하지 않는
placeholder가 있거나, 템플릿이 결과에 맞지 않거나, 목록 문장이 목록 값을 하나도 말하지 않으면
여기서 쓴 요약(``kind`` "SUMMARY")으로 대체하고, 화면에는 표도 함께 보인다. 질문의 조건(기간, 기준값)은 답 문장이 아니라
집계 방법 문장과 적용 기간 줄이 보인다: 답 문장은 결과 서술만 하고 그 숫자는 모두 placeholder에서 온다.

결과 형태별 허용 placeholder:
- 단일 값: ``{값}``
- 순위나 목록: ``{N위.<column>}``(rank 연산이 행을 정렬한 경우만), ``{항목 수}``,
  ``{목록}``(앞 행들과 값, 그리고 나머지 개수)
- 시계열: ``{처음.<column>}``, ``{마지막.<column>}``, ``{최고.<column>}``, ``{최저.<column>}``
- 모든 형태: ``{합계.<column>}``, ``{행 수}``

``<column>``은 결과 컬럼 이름이나 표시 이름이다. 최고, 최저, 합계는 여기서 계산한다.
잘린 결과에서는 그것들(그리고 "마지막", 행 수)이 일부만 설명하므로, 그것을 쓰는 템플릿은 요약으로 대체한다.
N행을 돌려준 "상위 N"은 완전한 결과다.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Mapping, Sequence

from analysis_models import AnalysisOperationType, AnalysisPlan, AnalysisResult, AnalysisSource
from mongo_outputs import query_pipeline
from query_safety import aggregate_specs
from result_checks import REPEATED_TOTALS, repeated_by
from result_meanings import CODE, PERCENT_UNITS, TIME, code_meaning, code_text, declared_column_units, declared_time_column, field_meanings, is_timed, scale_of, time_text, written_number_text

MAX_TEMPLATE_CHARACTERS = 400
MAX_LABEL_CHARACTERS = 60
# 이보다 긴 메타데이터 설명은 컬럼 이름이 아니라 문장이다.
MAX_DESCRIPTION_LABEL_CHARACTERS = 40
# 이보다 긴 값의 뜻은 값의 이름이 아니라 설명이다: 화면에는 저장된 값을 그대로 둔다.
MAX_VALUE_NAME_CHARACTERS = 40
# 원본 값을 바꾸지 않고 그대로 하나 고르는 집계(결과가 저장된 값 중 하나다).
_PICKING_FUNCTIONS = {"MIN", "MAX", "FIRST", "LAST"}
# 목록은 앞 5개와 나머지 개수를 쓴다. 하나만 남으면 그것까지 쓴다("외 1개"로 하나를 숨기지 않는다).
LISTED_ROWS = 5
# 답 목록(answerParts.list)에 나열하는 행: 한 줄에 하나라 문장보다 길게 둔다("상위 7곳"이 다 보이게, 2026-11-30 화면 확인).
LIST_PART_ROWS = 10
# 답 표(answerParts.table)에 보이는 시계열 구간: 한 해의 열두 달이 잘리지 않게.
TIME_PART_PERIODS = 12
# 계열이 여럿인 시계열 표의 행 상한. 구간의 계열을 나누지 않고 이 안에 들어가는 구간까지만 보인다.
TIME_PART_ROWS = 60
# 목록 한 줄에 읽히는 값의 수. 이보다 많으면 열 이름이 있는 표로 보인다.
LISTED_VALUES = 3

VALUE = "VALUE"
LIST = "LIST"
TIMESERIES = "TIMESERIES"

_PLACEHOLDER = re.compile(r"\{([^{}]{1,80})\}")
_RANKED = re.compile(r"^(\d{1,3})위$")
_HANGUL = re.compile(r"[가-힣]")
_DIGIT = re.compile(r"\d")
# 표시 이름 끝의 짧은 괄호 단위("평균 다운타임(분)", "반려 비율(%)").
_UNIT_SUFFIX = re.compile(r"\s*\(([^()\d\s]{1,4})\)$")
_ROW_KEYS = {"처음", "마지막", "최고", "최저"}
_NEEDS_WHOLE_RESULT = {"마지막", "최고", "최저", "합계"}
# 질의 결과의 컬럼마다 확인한 원본(``_sql_sources``), 질의가 아닌 계획은 None. 결과마다 한 번 읽어 넘긴다.
_Traced = dict[str, tuple[str, str, str | None]] | None


class _DoesNotFit(Exception):
    """템플릿이 이 결과에 맞지 않아 요약을 대신 쓴다."""


def is_korean(text: str) -> bool:
    return bool(_HANGUL.search(text or ""))


def _query(plan: AnalysisPlan) -> Mapping[str, Any] | None:
    """모델이 쓴 질의(``sql`` 연산 또는 MongoDB ``pipeline`` 연산)의 parameters. 결과 형태를 선언한다."""
    if len(plan.operations) == 1 and plan.operations[0].operation in {AnalysisOperationType.SQL, AnalysisOperationType.PIPELINE}:
        return plan.operations[0].parameters
    return None


def result_shape(plan: AnalysisPlan) -> str:
    """계획의 마지막 축약 연산에서 정한 최종 결과 형태(ratio는 컬럼만 더한다)."""
    query = _query(plan)
    if query is not None:
        return {"value": VALUE, "timeseries": TIMESERIES}.get(str(query.get("shape")), LIST)
    for operation in reversed(plan.operations):
        kind = operation.operation
        if kind in {AnalysisOperationType.FILTER, AnalysisOperationType.PROJECT, AnalysisOperationType.RATIO}:
            continue
        if kind in {AnalysisOperationType.AGGREGATE, AnalysisOperationType.CORRELATION}:
            return VALUE
        if kind == AnalysisOperationType.TIMESERIES:
            return TIMESERIES
        if kind in {AnalysisOperationType.GROUP_BY, AnalysisOperationType.COMPARE} and operation.parameters.get("bucket") is not None:
            return TIMESERIES
        return LIST
    return LIST


def column_labels(
    plan: AnalysisPlan,
    result: AnalysisResult,
    sources: Mapping[str, AnalysisSource],
    model_labels: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """결과 컬럼별 표시 이름: planner 라벨, 없으면 짧은 메타데이터 설명, 없으면 이름."""
    labels: dict[str, str] = {}
    traced = _sql_sources(plan, result.columns, sources)
    for column in result.columns:
        label = _clean_label((model_labels or {}).get(column), MAX_LABEL_CHARACTERS)
        if label is None:
            label = _clean_label(_described(column, plan, traced, sources), MAX_DESCRIPTION_LABEL_CHARACTERS)
        labels[column] = label or column
    return labels


def column_display(plan: AnalysisPlan, result: AnalysisResult, sources: Mapping[str, AnalysisSource]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """결과 컬럼별 ``(의미, 단위)``. 답 문장, 차트·표(``ChartSpec``), 대시보드 새로고침이 모두 이것을 쓴다.
    원본 메타데이터의 단위가 %가 아닌데 계획이 비율 척도를 선언했으면 메타데이터를 따른다: 척도를 버려 100을 곱하지 않는다."""
    return _column_display(plan, result, sources, _sql_sources(plan, result.columns, sources))


def _column_display(plan: AnalysisPlan, result: AnalysisResult, sources: Mapping[str, AnalysisSource],
                    traced: _Traced) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    meanings = field_meanings(plan, result)
    units = _units(plan, result, sources, meanings, traced)
    shown: dict[str, dict[str, Any]] = {column: meaning for column, meaning in meanings.items()
                                        if "scale" not in meaning or units.get(column) in PERCENT_UNITS}
    for column, names in _value_names(plan, result, sources, traced).items():
        shown.setdefault(column, {"kind": CODE, "values": names})
    return shown, units


def _value_names(plan: AnalysisPlan, result: AnalysisResult, sources: Mapping[str, AnalysisSource], traced: _Traced) -> dict[str, dict[str, str]]:
    """결과 컬럼별 ``{저장된 값: 뜻}``: 원본 컬럼의 값을 그대로 담은 결과 컬럼과, 사용자가 쓰거나 확인한 뜻만이다(AI 초안의 뜻은
    추측이므로 화면에 사실처럼 쓰지 않는다). 뜻이 같은 값이 둘 이상이거나 다른 저장 값과 같은 글이면 구별이 사라지므로 그 값들은
    저장된 그대로 둔다. 숫자 컬럼은 나온 값 모두에 뜻이 있을 때만 코드로 본다(측정값의 특별한 값 하나에 뜻을 적었을 수 있다)."""
    computed = {_alias(spec) for spec in _aggregates(plan)} | {
        operation.parameters.get("as") for operation in plan.operations if operation.operation == AnalysisOperationType.RATIO}
    found: dict[str, dict[str, str]] = {}
    for column in result.columns:
        if traced is None:
            item = None if column in computed else _field_metadata(column, plan, sources)
        else:
            source_id, field, function = traced.get(column, ("", "", "NONE"))
            item = _source_field(source_id, field, sources) if function is None or function in _PICKING_FUNCTIONS else None
        if item is None or item.origin != "USER":
            continue
        values = [row.get(column) for row in result.rows if row.get(column) is not None]
        numeric = any(_is_number(value) for value in values)
        written = _written_meanings(item, values)
        stored = set(written) | {code_text(value) for value in values}
        times = Counter(meaning.casefold() for meaning in written.values())
        names = {value: meaning for value, meaning in written.items()
                 if meaning and meaning != value and len(meaning) <= MAX_VALUE_NAME_CHARACTERS and "\n" not in meaning
                 and times[meaning.casefold()] == 1 and meaning not in stored}
        if names and not (numeric and any(code_text(value) not in names for value in values)):
            found[column] = names
    return found


def _written_meanings(item: Any, values: Sequence[Any]) -> dict[str, str]:
    """사용자가 적은 ``{저장된 값: 뜻}``을 결과 값의 글(``code_text``)로 찾을 수 있게 한 것. 적은 글이 나온 값과 그대로 같으면 그 값의 뜻이고
    (한 필드에 숫자 1과 글 "01"이 함께 있어도 따로다), 그대로 적은 뜻이 없는 숫자만 다르게 쓴 숫자(1.50, 1e-5)에서 찾는다. 다르게 쓴
    것이 여럿이고 뜻이 다르면 어느 뜻인지 알 수 없으므로 쓰지 않는다."""
    written = {entry.value.strip(" "): entry.meaning.strip() for entry in item.value_meanings}
    present = {code_text(value) for value in values}
    for number in {code_text(value) for value in values if _is_number(value)}:
        spellings = [text for text in written if text not in present and written_number_text(text) == number]
        found = {written[text] for text in spellings} | ({written[number]} if number in written else set())
        if len(found) == 1:
            for text in spellings:
                del written[text]
            written[number] = found.pop()
    return written


def with_unit(text: str, unit: str) -> str:
    """숫자 글 뒤에 단위를 붙인다. 원·개 같은 단위 단어와 %·%p는 바로 붙이고, KRW·kg 같은 코드는 띄운다(frontend formatMeasure와 같다)."""
    return f"{text}{unit}" if not unit.isascii() or unit in PERCENT_UNITS else f"{text} {unit}"


def compose_answer(
    template: str | None,
    plan: AnalysisPlan,
    result: AnalysisResult,
    sources: Mapping[str, AnalysisSource],
    labels: Mapping[str, str],
    request_text: str,
) -> dict[str, str]:
    """``{"text", "kind"}``: 채운 템플릿("TEMPLATE") 또는 코드가 쓴 요약("SUMMARY")."""
    context = _Context(plan, result, sources, labels, korean=is_korean(request_text))
    if isinstance(template, str) and template.strip() and len(template) <= MAX_TEMPLATE_CHARACTERS and result.rows:
        try:
            return {"text": context.fill(template.strip()), "kind": "TEMPLATE"}
        except _DoesNotFit:
            pass
    return {"text": context.summary(), "kind": "SUMMARY"}



def answer_parts(
    answer: Mapping[str, Any],
    plan: AnalysisPlan,
    result: AnalysisResult,
    sources: Mapping[str, AnalysisSource],
    labels: Mapping[str, str],
    request_text: str,
    notes: Sequence[str] = (),
    prefix: str = "",
    listable: bool = True,
    template: str | None = None,
    charted: bool = False,
) -> dict[str, Any]:
    """화면이 읽기 쉽게 그릴 답의 조각(결과의 ``answerParts``): ``lead``(답 문장), ``list``(목록형 결과의 항목), ``notes``(참고·확인 필요
    안내, 한 줄씩). ``answer``는 ``compose_answer``의 답이다. 값은 답 문장과 같은 서식으로 이 모듈이 결과에서 채운다.
    - 목록형 결과(2행 이상)는 ``list``를 둔다. 코드가 쓴 요약("SUMMARY")은 그 목록과 같은 말이므로 ``lead``로 두지 않고, 모델이 쓴
      문장("TEMPLATE")은 ``lead``로 목록 위에 남긴다(사용자 결정 2026-11-30: 문장 아래 목록). 단 모델 템플릿(``template``)이 목록 전체
      placeholder ``{목록}``을 썼으면 그 문장이 곧 목록이라(앞 5개와 "외 N개") 목록이 대신한다: 목록이 더 많이 보여 "외 N개"와 어긋나지 않게.
    - ``prefix``(요청한 변경을 하지 않았다는 첫머리)는 ``lead`` 앞에 둔다. ``listable``이 False면(확인할 수 없는 기간의 답) 목록을 두지 않는다.
    - 한 줄에 읽히지 않는 결과(값이 넷 이상, 이름 열이 둘 이상)는 ``list`` 대신 열 이름이 있는 ``table``이다. 시계열은 차트를 그리지
      않았을 때(``charted``가 False) ``lead`` 아래 ``table``을 둔다: 문장은 구간마다의 값을 다 말하지 못한다.
    - ``fixed``: 모든 행에서 값이 같은 분류("진료과: 신경과"). 열마다 되풀이하지 않고 한 번 적는다.
    기존 ``answer.text``는 이 조각을 이어 붙인 것과 같은 정보를 그대로 담는다(예전 화면·이전 차례 입력이 읽는다)."""
    context = _Context(plan, result, sources, labels, korean=is_korean(request_text))
    table = context.answer_table(charted) if listable else None
    listed = context.answer_list() if listable and table is None else None
    fixed = context.fixed_values() if listable else []
    text = str(answer.get("text") or "").strip()
    restates_list = isinstance(template, str) and any(name.strip() == "목록" for name in _PLACEHOLDER.findall(template))
    itemized = listed is not None or (table is not None and context.shape == LIST)
    lead = text if (not itemized or (answer.get("kind") == "TEMPLATE" and not restates_list)) else ""
    if prefix:
        lead = f"{prefix} {lead}".strip()
    parts: dict[str, Any] = {}
    if lead:
        parts["lead"] = lead
    if fixed:
        parts["fixed"] = fixed
    if listed is not None:
        parts["list"] = listed
    if table is not None:
        parts["table"] = table
    shown_notes = ([context._truncation_note().strip()] if itemized and context.partial else []) + [note for note in notes if note]
    if shown_notes:
        parts["notes"] = shown_notes
    return parts


class _Context:
    def __init__(self, plan: AnalysisPlan, result: AnalysisResult, sources: Mapping[str, AnalysisSource], labels: Mapping[str, str], korean: bool) -> None:
        self.shape = result_shape(plan)
        self.result = result
        self.rows: Sequence[Mapping[str, Any]] = result.rows
        self.labels = labels
        self.korean = korean
        # 항목 이름과 값 컬럼을 가르는 근거: 질의 결과면 구조로 확인한 원본 컬럼, 블록 계획이면 집계·비율이 만든 컬럼.
        self.traced = _sql_sources(plan, result.columns, sources)
        self.meanings, self.units = _column_display(plan, result, sources, self.traced)
        self.group_keys = _group_keys(plan, result)
        self.partial = result.truncated and not _complete_ranking(plan, result)
        self.ranked = _last_reduction(plan) == AnalysisOperationType.RANK
        self.measure = _measure_column(plan, result)
        self.time_column = declared_time_column(plan, result.columns) if self.shape == TIMESERIES else None
        # 다른 필드로 나눈 시계열(월 x 상태)은 기간마다 여러 행을 가진다.
        self.periods = len({row.get(self.time_column) for row in self.rows}) if self.time_column else 0
        self.series = self.time_column is not None and self.periods < len(self.rows)
        self.keys = _key_columns(plan, sources, self.traced)
        self.places = self._column_places()
        self.computed = {_alias(spec) for spec in _aggregates(plan)} | {
            operation.parameters.get("as") for operation in plan.operations if operation.operation == AnalysisOperationType.RATIO}

    # --- 템플릿 ---------------------------------------------------------
    def fill(self, template: str) -> str:
        placeholders = _PLACEHOLDER.findall(template)
        outside = _PLACEHOLDER.sub("", template)
        # placeholder 밖의 숫자는 결과에서 오지 않았다(예: "20% 증가"). 질문에 있던 숫자라도 받지 않는다: 같은 숫자로 결과에 대한 주장
        # ("평균 지연은 30분 초과입니다")을 쓸 수 있어서, 출처만으로는 조건을 다시 쓴 것인지 가를 수 없다.
        # 조건은 집계 방법 문장과 적용 기간 줄이 보인다.
        if not placeholders or "{" in outside or "}" in outside or _DIGIT.search(outside):
            raise _DoesNotFit()
        # 표를 끄면 문장이 사용자가 보는 전부다. 목록은 개수만이 아니라 값을 보여야 한다.
        if not self._names_values(placeholders):
            raise _DoesNotFit()
        parts: list[str] = []
        position = 0
        for match in _PLACEHOLDER.finditer(template):
            value = self._value_for(match.group(1).strip())
            parts.append(template[position:match.start()] + value)
            position = match.end()
            # 값에 이미 붙인 단위를 템플릿이 바로 뒤에 다시 쓰면("{값}%", "{값}명") 하나만 남긴다.
            position += self._repeated_unit(value, template[position:])
            # 모델은 값을 보기 전에 조사를 썼으므로 값의 마지막 소리에 맞춘다.
            particle = _particle_after(template, position, value)
            if particle is not None:
                written, fitted = particle
                parts.append(fitted)
                position += len(written)
        parts.append(template[position:])
        return "".join(parts)

    def _names_values(self, placeholders: Sequence[str]) -> bool:
        """목록이나 시계열 문장이 행 수나 기간만이 아니라 값을 보여 주는지."""
        names = [placeholder.strip() for placeholder in placeholders]
        if self.shape == TIMESERIES and self.time_column is not None:
            columns = [name.partition(".")[2].strip() for name in names if "." in name]
            return any(self._label_column(column) != self.time_column for column in columns)
        if self.shape != LIST or self.ranked:
            return True
        return "목록" in names or (len(self.rows) == 1 and any(name.startswith("합계.") for name in names))

    def _repeated_unit(self, value: str, rest: str) -> int:
        """값 끝의 단위를 템플릿이 바로 뒤에 다시 썼으면 건너뛸 글자 수, 아니면 0."""
        for unit in sorted({unit for unit in self.units.values() if unit}, key=len, reverse=True):
            if not value.endswith(unit):
                continue
            for written in (unit, f" {unit}"):
                if rest.startswith(written):
                    return len(written)
        return 0

    def _label_column(self, text: str) -> str | None:
        try:
            return self._column(text)
        except _DoesNotFit:
            return None

    def _value_for(self, placeholder: str) -> str:
        if placeholder == "값":
            return self._single_value()
        if placeholder == "목록":
            if self.shape != LIST or self.partial:
                raise _DoesNotFit()
            return self._listing()
        if placeholder in {"행 수", "항목 수"}:
            if placeholder == "항목 수" and self.shape != LIST:
                raise _DoesNotFit()
            if self.partial:
                raise _DoesNotFit()
            return _number(len(self.rows))
        key, separator, column_text = placeholder.partition(".")
        if not separator:
            raise _DoesNotFit()
        column = self._column(column_text.strip())
        key = key.strip()
        if key in _NEEDS_WHOLE_RESULT and self.partial:
            raise _DoesNotFit()
        if key == "합계":
            return self._total(column)
        ranked = _RANKED.match(key)
        if ranked:
            # rank 연산이 없으면 행은 그룹 순서라서 "1위"가 엉뚱한 행을 가리킨다.
            if self.shape != LIST or not self.ranked:
                raise _DoesNotFit()
            position = int(ranked.group(1))
            if not 1 <= position <= len(self.rows):
                raise _DoesNotFit()
            return self._cell(self.rows[position - 1], column)
        if key in _ROW_KEYS:
            if self.shape != TIMESERIES:
                raise _DoesNotFit()
            # 계열이 여럿이면 "가장 높은 달"이나 "마지막 값"이 계열을 섞는다. 첫 행이나 마지막 행의 기간만 말한다.
            if self.series and (key in {"최고", "최저"} or column != self.time_column):
                raise _DoesNotFit()
            return self._cell(self._row_for(key), column)
        raise _DoesNotFit()

    def _single_value(self) -> str:
        if self.shape != VALUE or len(self.rows) != 1:
            raise _DoesNotFit()
        columns = list(self.result.columns)
        if self.measure in columns and len(columns) != 1:
            # 값이 여럿이면(예: 건수, 합계, 그 비율) 계획의 측정값이 답이다.
            columns = [self.measure]
        if len(columns) != 1:
            numeric = [column for column in columns if _is_number(self.rows[0].get(column))]
            if len(numeric) != 1:
                raise _DoesNotFit()
            columns = numeric
        return self._cell(self.rows[0], columns[0])

    def _total(self, column: str) -> str:
        values = [row.get(column) for row in self.rows]
        if not values or any(not _is_number(value) for value in values) or self.meanings.get(column, {}).get("kind") == CODE:
            raise _DoesNotFit()
        return self._format(sum(values), column)

    def _row_for(self, key: str) -> Mapping[str, Any]:
        if key == "처음":
            return self.rows[0]
        if key == "마지막":
            return self.rows[-1]
        if self.measure is None or any(not _is_number(row.get(self.measure)) for row in self.rows):
            raise _DoesNotFit()
        pick = max if key == "최고" else min
        # 동점이면 첫 행이 이기므로 매번 같은 답이 나온다.
        return pick(self.rows, key=lambda row: row[self.measure])

    def _column(self, text: str) -> str:
        if text in self.result.columns:
            return text
        matches = [column for column, label in self.labels.items() if label.strip().casefold() == text.casefold()]
        if len(matches) != 1 or matches[0] not in self.result.columns:
            raise _DoesNotFit()
        return matches[0]

    def _cell(self, row: Mapping[str, Any], column: str) -> str:
        value = row.get(column)
        if value is None:
            raise _DoesNotFit()
        return self._format(value, column)

    # --- 서식 ---------------------------------------------------------
    def _format(self, value: Any, column: str) -> str:
        named = code_meaning(self.meanings, column, value)
        if named is not None:
            return named
        if isinstance(value, bool):
            return str(value).lower()
        if _is_number(value):
            # 0~1 비율은 보여 줄 때만 100을 곱해 %로 읽는다(값은 결과 그대로).
            unit = self.units.get(column)
            if column in self.group_keys and not unit and float(value).is_integer() and abs(value) < 1e15:
                return str(int(value))  # 묶음 기준 값(연도·번호)은 개수가 아니라 이름이므로 천 단위 구분자를 붙이지 않는다.
            text = _number(self._scaled(value, column), self.places.get(column))
            return with_unit(text, unit) if unit else text
        meaning = self.meanings.get(column, {})
        if meaning.get("kind") == TIME:
            return time_text(value, meaning.get("grain"), self.korean)
        return str(value)

    def _scaled(self, value: float | int, column: str) -> float | int:
        return value * 100 if scale_of(self.meanings, column) == "FRACTION" else value

    def _column_places(self) -> dict[str, int]:
        """한 열의 숫자를 같은 소수 자릿수로 쓰기 위한 열별 자릿수(그 열에서 필요한 최대, 둘째 자리까지).
        모두 정수인 열과 유효숫자로 쓰는 아주 작은 값이 있는 열은 값마다 쓰는 지금 규칙 그대로(없음)."""
        places: dict[str, int] = {}
        for column in self.result.columns:
            values = [self._scaled(row.get(column), column) for row in self.rows if _is_number(row.get(column))]
            if not values or all(float(value).is_integer() for value in values):
                continue
            if any(value != 0 and abs(value) < 0.005 for value in values):
                continue
            places[column] = max(len(f"{abs(value):.2f}".rstrip("0").partition(".")[2]) for value in values)
        return places

    # --- 요약 ------------------------------------------------------------
    def summary(self) -> str:
        if not self.rows:
            return "조건에 맞는 결과가 없습니다." if self.korean else "No rows matched the request."
        if self.shape == VALUE and len(self.rows) == 1:
            return ", ".join(f"{self._named_value(self.rows[0], column, ': ')}" for column in self.result.columns) + ("" if self.korean else ".")
        if self.shape == TIMESERIES and self.time_column is not None:
            return self._timeseries_summary()
        return self._list_summary()

    def _timeseries_summary(self) -> str:
        first = self._display(self.rows[0], self.time_column)
        last = self._display(self.rows[-1], self.time_column)
        count = _number(self.periods)
        if self.korean:
            text = f"{first}부터 {last}까지 {count}개 구간입니다."
        else:
            text = f"{count} periods from {first} to {last}."
        if self.series:
            # 모든 계열 중 가장 높은 행은 가장 높은 기간으로 읽힌다.
            # 모든 기간의 행 수가 같을 때만 기간당 개수를 말한다.
            counts = set(Counter(row.get(self.time_column) for row in self.rows).values())
            if len(counts) == 1:
                per_period = _number(counts.pop())
                text += f" 구간마다 {per_period}개 값이 있습니다." if self.korean else f" {per_period} values per period."
            return text + (self._truncation_note() if self.partial else "")
        if self.partial or self.measure is None or any(not _is_number(row.get(self.measure)) for row in self.rows):
            return text + self._truncation_note()
        high = max(self.rows, key=lambda row: row[self.measure])
        low = min(self.rows, key=lambda row: row[self.measure])
        label = self._value_label(self.measure)
        if self.korean:
            return text + (
                f" {label}{_subject_particle(label)} 가장 높은 구간은 {self._display(high, self.time_column)}({self._value_text(high, self.measure)}),"
                f" 가장 낮은 구간은 {self._display(low, self.time_column)}({self._value_text(low, self.measure)})입니다."
            )
        return text + (
            f" Highest {label}: {self._display(high, self.time_column)} ({self._value_text(high, self.measure)});"
            f" lowest: {self._display(low, self.time_column)} ({self._value_text(low, self.measure)})."
        )

    def _value_columns(self) -> list[str]:
        """항목의 값(측정값) 컬럼, 측정값 먼저. 그 밖의 컬럼은 항목 이름이다. 질의 결과는 원본 필드를 그대로 꺼낸 컬럼과 묶은 기준(시각,
        금액 구간처럼 계산한 숫자도)이 아닌 숫자 컬럼(집계·계산한 값), 블록 계획은 집계·비율 연산이 만든 컬럼. 시간 컬럼은 이름이다."""
        traced = self.traced
        if traced is not None:
            raw = {column for column, (_, _, function) in traced.items() if function is None}
            values = [column for column in self.result.columns
                      if column not in raw and column not in self.group_keys and self.meanings.get(column, {}).get("kind") != TIME
                      and all(row.get(column) is None or _is_number(row.get(column)) for row in self.rows)
                      and any(_is_number(row.get(column)) for row in self.rows)]
        else:
            values = [column for column in self.result.columns if column in self.computed]
        if self.measure is not None:
            values = [self.measure] + [column for column in values if column != self.measure]
        return values

    def _value_label(self, column: str) -> str:
        """값 앞에 쓰는 측정값 이름. 끝의 괄호 단위("반려 비율(%)")는 값이 단위를 달고 나오면 뺀다."""
        label, _ = self._label_and_unit(column)
        return label

    def _label_and_unit(self, column: str) -> tuple[str, str]:
        """(측정값 이름, 값 뒤에 붙일 단위). 이름 끝의 짧은 괄호 단위("평균 다운타임(분)")는 값에 단위가 없으면 값 뒤로 옮기고
        ("평균 다운타임 305.35분"), 값이 이미 단위를 달면 뺀다."""
        label = self.labels.get(column, column)
        unit = _UNIT_SUFFIX.search(label)
        if unit is None:
            return label, ""
        bare = label[:unit.start()].rstrip() or label
        return bare, ("" if self.units.get(column) else unit.group(1))

    def _value_text(self, row: Mapping[str, Any], column: str) -> str:
        """값과, 이름에서 옮겨 온 단위("305.35분")."""
        _, unit = self._label_and_unit(column)
        value = self._display(row, column)
        if unit and _is_number(row.get(column)):
            value = with_unit(value, unit)
        return value

    def _named_value(self, row: Mapping[str, Any], column: str, separator: str = " ") -> str:
        return f"{self._value_label(column)}{separator}{self._value_text(row, column)}"

    def _item_name(self, row: Mapping[str, Any], values: Sequence[str]) -> str:
        columns = [column for column in self.result.columns if column not in values]
        # 이름 컬럼 옆의 선언된 키("3 · 남부FC")는 내부 id이므로 다른 컬럼으로 항목을 이름 붙인다.
        named = [column for column in columns if column not in self.keys]
        if named:
            return " · ".join(self._display(row, column) for column in named)
        # 키뿐이면 표시 이름이 있을 때 그것과 함께 쓴다("세그먼트 3"). 값만으로는 무엇인지 알 수 없다.
        parts = []
        for column in columns:
            label = self.labels.get(column)
            shown = self._display(row, column)
            parts.append(f"{label} {shown}" if label and label != column else shown)
        return " · ".join(parts)

    def _items(self, rows: Sequence[Mapping[str, Any]], spaced: bool = False) -> str:
        """항목마다 이름과 값. 값이 하나면 "이름(값)"(요약은 ``spaced``로 "이름 값", 측정값 이름은 앞에 한 번),
        값이 여럿이면 "이름(측정값 이름 값, …)"."""
        values = self._value_columns()
        items = []
        for row in rows:
            name = self._item_name(row, values)
            if len(values) > 1:
                shown = ", ".join(self._named_value(row, column) for column in values)
            elif values:
                shown = self._value_text(row, values[0])
            else:
                items.append(name)
                continue
            if not name:
                items.append(shown)
            else:
                items.append(f"{name} {shown}" if spaced and len(values) == 1 else f"{name}({shown})")
        return ", ".join(item for item in items if item)

    def _listed_rows(self, limit: int = LISTED_ROWS) -> tuple[Sequence[Mapping[str, Any]], int]:
        """나열할 행(앞 ``limit``개)과 나머지 개수. 하나만 남으면 그것까지 나열한다."""
        if len(self.rows) <= limit + 1:
            return self.rows, 0
        return self.rows[:limit], len(self.rows) - limit

    def _more(self, listed: str, more: int) -> str:
        if more <= 0:
            return listed
        return f"{listed} 외 {_number(more)}개" if self.korean else f"{listed} and {_number(more)} more"

    def _listing(self) -> str:
        rows, more = self._listed_rows()
        return self._more(self._items(rows), more)

    def _list_summary(self) -> str:
        rows, more = self._listed_rows()
        values = self._value_columns()
        single = len(values) == 1
        listed = self._items(rows, spaced=single)
        if self.partial:
            return self._truncation_note().strip() + (f" {listed}" if listed else "")
        listed = self._more(listed, more)
        # 값이 하나면 무엇의 값인지 앞에 한 번 쓴다("출근 비율: 남부FC 96.72%, 동부FC 96.41%").
        return f"{self._value_label(values[0])}: {listed}" if single and listed else listed

    def answer_list(self) -> dict[str, Any] | None:
        """목록형 결과(2행 이상)의 항목: 나열하는 행(앞 LIST_PART_ROWS개, 하나만 남으면 그것까지)마다 이름과 값 글, 값 이름들, 순위 여부, 나머지 개수.
        잘린 결과는 나머지 개수를 알 수 없어 0이다(안내는 ``answer_parts``가 붙인다)."""
        if self.shape != LIST or len(self.rows) < 2:
            return None
        rows, more = self._listed_rows(LIST_PART_ROWS)
        values = self._value_columns()
        fixed = self._fixed_columns()
        items = [{"name": self._item_name(row, [*values, *fixed]), "values": [self._value_text(row, column) for column in values]} for row in rows]
        return {"valueLabels": [self._value_label(column) for column in values], "ranked": self.ranked,
                "more": 0 if self.partial else more, "items": items}

    def answer_table(self, charted: bool) -> dict[str, Any] | None:
        """한 줄 목록으로 읽히지 않는 결과(2행 이상)의 표: 열(이름, 값 여부), 앞 행들의 글, 순위 여부, 나머지 개수. 목록이 맞으면 None.
        열은 이름 먼저, 값 나중이다. 모든 행이 같은 분류(``fixed_values``)와 이름 옆의 내부 키는 뺀다. 값 글은 목록·답 문장과 같다."""
        if len(self.rows) < 2 or self.shape not in {LIST, TIMESERIES}:
            return None
        values, names = self._value_columns(), self._name_columns()
        if self.shape == TIMESERIES:
            if charted or self.time_column is None:
                return None
            names = [self.time_column] + [column for column in names if column != self.time_column]
        elif len(names) < 2 and len(values) <= LISTED_VALUES:
            return None
        rows, more = self._period_rows() if self.shape == TIMESERIES else self._listed_rows(LIST_PART_ROWS)
        if not rows:
            return None
        columns = [{"label": self.labels.get(column, column), "value": False} for column in names]
        columns += [{"label": self._value_label(column), "value": True} for column in values]
        return {"columns": columns, "ranked": self.ranked, "more": 0 if self.partial else more,
                "rows": [[self._display(row, column) for column in names] + [self._value_text(row, column) for column in values] for row in rows]}

    def _period_rows(self) -> tuple[Sequence[Mapping[str, Any]], int]:
        """시계열 표에 보일 앞 구간들의 행과 나머지 행 수. 구간마다 모든 계열을 담는다(구간 하나만 남으면 그것까지).
        첫 구간의 계열만으로 행 상한을 넘으면 빈 목록이다."""
        counts = Counter(row.get(self.time_column) for row in self.rows)
        limit = len(counts) if len(counts) <= TIME_PART_PERIODS + 1 else TIME_PART_PERIODS
        shown, total = set(), 0
        for period, count in list(counts.items())[:limit]:
            if total + count > TIME_PART_ROWS:
                break
            shown.add(period)
            total += count
        rows = [row for row in self.rows if row.get(self.time_column) in shown]
        return rows, len(self.rows) - len(rows)

    def fixed_values(self) -> list[dict[str, str]]:
        """모든 행에서 값이 같은 분류의 이름과 값. 그것 말고 행을 가르는 이름이 있을 때만이다. 잘린 결과는 나머지 행을 모르므로 없다."""
        return [{"label": self.labels.get(column, column), "value": self._display(self.rows[0], column)} for column in self._fixed_columns()]

    def _fixed_columns(self) -> list[str]:
        if len(self.rows) < 2 or self.partial or self.shape not in {LIST, TIMESERIES}:
            return []
        names = self._distinct_names()
        same = [column for column in names if column != self.time_column and self.rows[0].get(column) is not None
                and all(row.get(column) == self.rows[0].get(column) for row in self.rows)]
        return same if len(same) < len(names) else []

    def _name_columns(self) -> list[str]:
        """행을 가르는 이름 컬럼(모든 행이 같은 분류는 뺀다)."""
        fixed = self._fixed_columns()
        return [column for column in self._distinct_names() if column not in fixed]

    def _distinct_names(self) -> list[str]:
        """값이 아닌 컬럼. 선언된 내부 키는 다른 이름이 있으면 뺀다."""
        values = self._value_columns()
        columns = [column for column in self.result.columns if column not in values]
        return [column for column in columns if column not in self.keys] or columns

    def _truncation_note(self) -> str:
        count = _number(len(self.rows))
        return f" 결과가 많아 처음 {count}개 행만 담았습니다." if self.korean else f" Only the first {count} rows are included."

    def _display(self, row: Mapping[str, Any], column: str) -> str:
        value = row.get(column)
        if value is None:
            return "없음" if self.korean else "none"
        return self._format(value, column)


def _last_reduction(plan: AnalysisPlan) -> AnalysisOperationType | None:
    """필터, projection, ratio가 아닌 계획의 마지막 연산."""
    query = _query(plan)
    if query is not None:
        return AnalysisOperationType.RANK if query.get("shape") == "ranking" else None
    for operation in reversed(plan.operations):
        if operation.operation not in {AnalysisOperationType.FILTER, AnalysisOperationType.PROJECT, AnalysisOperationType.RATIO}:
            return operation.operation
    return None


def _complete_ranking(plan: AnalysisPlan, result: AnalysisResult) -> bool:
    """N행이 모두 들어간 "상위 N"은 행 한도에 닿았어도 요청한 결과 전체다."""
    for operation in reversed(plan.operations):
        if operation.operation in {AnalysisOperationType.FILTER, AnalysisOperationType.PROJECT, AnalysisOperationType.RATIO}:
            continue
        top = operation.parameters.get("top")
        return (
            operation.operation == AnalysisOperationType.RANK
            and isinstance(top, int) and not isinstance(top, bool)
            and len(result.rows) == top <= result.row_limit
        )
    return False


# 한국어 조사 쌍: (받침 뒤, 모음 뒤). "으로"/"로"는 ㄹ 뒤에도 "로"를 쓴다.
_PARTICLES = (("으로", "로"), ("이", "가"), ("은", "는"), ("을", "를"), ("과", "와"))
# 한자어로 읽은 각 숫자(영 일 이 삼 사 오 육 칠 팔 구)의 받침: None = 모음, "ㄹ", 그 밖.
_DIGIT_ENDINGS = {"0": "o", "1": "ㄹ", "2": None, "3": "o", "4": None, "5": None, "6": "o", "7": "ㄹ", "8": "ㄹ", "9": None}


def _final_sound(text: str) -> str | None | bool:
    """모음으로 끝나면 None, "ㄹ"이면 "ㄹ", 다른 받침이면 "o", 알 수 없으면 False(예: 로마자)."""
    if not text:
        return False
    last = text[-1]
    if "가" <= last <= "힣":
        final = (ord(last) - 0xAC00) % 28
        return None if final == 0 else ("ㄹ" if final == 8 else "o")
    if last in _DIGIT_ENDINGS:
        return _DIGIT_ENDINGS[last]
    return False


def _particle_after(template: str, position: int, value: str) -> tuple[str, str] | None:
    """placeholder 뒤에 아는 조사가 오고 값의 끝소리를 알 때 (쓴 조사, 맞춘 조사)."""
    rest = template[position:]
    for consonant, vowel in _PARTICLES:
        for written in (consonant, vowel):
            if not rest.startswith(written):
                continue
            following = rest[len(written):len(written) + 1]
            # "이"나 "가"는 단어의 시작일 수 있다("이고", "가장"). 조사만 공백, 문장부호, 끝에서 끝난다.
            if following and _HANGUL.match(following) and written in {"이", "가"}:
                continue
            ending = _final_sound(value)
            if ending is False:
                return None
            if consonant == "으로":
                return written, vowel if ending in {None, "ㄹ"} else consonant
            return written, vowel if ending is None else consonant
    return None


def _subject_particle(word: str) -> str:
    """주격 조사 "이"/"가"를 말의 끝소리에 맞춘다. 끝소리를 모르면(로마자 등) "이(가)"."""
    ending = _final_sound(word)
    if ending is False:
        return "이(가)"
    return "가" if ending is None else "이"


def _aggregates(plan: AnalysisPlan) -> list[Mapping[str, Any]]:
    """계획의 모든 집계 spec, 실행 순서대로(소스 단계 먼저)."""
    found: list[Mapping[str, Any]] = []
    operations = [operation for stage in plan.source_operations.values() for operation in stage] + list(plan.operations)
    for operation in operations:
        if operation.operation in {AnalysisOperationType.AGGREGATE, AnalysisOperationType.GROUP_BY,
                                   AnalysisOperationType.TIMESERIES, AnalysisOperationType.COMPARE}:
            found.extend(aggregate_specs(operation.operation, operation.parameters))
    return found


def _alias(spec: Mapping[str, Any]) -> str | None:
    field = spec.get("field")
    function = str(spec.get("function", "")).lower()
    alias = spec.get("as", f"{function}_{field}")
    return alias if isinstance(alias, str) and alias else None


def _measure_column(plan: AnalysisPlan, result: AnalysisResult) -> str | None:
    """결과의 값 컬럼: 마지막 ratio, 없으면 계획의 마지막 집계, 없으면 단독 "count"나 "correlation"."""
    query = _query(plan)
    if query is not None:
        return query.get("valueColumn") if query.get("valueColumn") in result.columns else None
    for operation in reversed(plan.operations):
        if operation.operation == AnalysisOperationType.RATIO and operation.parameters.get("as") in result.columns:
            return operation.parameters["as"]
    for spec in reversed(_aggregates(plan)):
        alias = _alias(spec)
        if alias in result.columns:
            return alias
    for column in ("count", "correlation"):
        if column in result.columns:
            return column
    return None


def _field_metadata(column: str, plan: AnalysisPlan, sources: Mapping[str, AnalysisSource]) -> Any:
    """소스 필드 컬럼("field" 또는 join된 "<source>.<field>")의 컬럼 메타데이터."""
    candidates = [(source_id, column) for source_id in plan.source_ids]
    source_part, separator, field_part = column.partition(".")
    if separator:
        candidates.insert(0, (source_part, field_part))
    for source_id, field in candidates:
        source = sources.get(source_id)
        if source is None:
            continue
        for item in source.metadata.column_metadata:
            if item.field_name == field:
                return item
    return None


def _group_keys(plan: AnalysisPlan, result: AnalysisResult) -> frozenset[str]:
    """질의가 GROUP BY로 묶은 결과 컬럼(연도 2011, 코드 같은 이름 값). 질의가 아니거나 읽을 수 없으면 없다."""
    from query_criteria import group_outputs
    from result_meanings import _query

    query = _query(plan)
    pipeline = query_pipeline(query)
    if pipeline is not None:
        from mongo_outputs import GROUPED, output_roles

        return frozenset(name for name, role in output_roles(pipeline, result.columns).items() if role == GROUPED)
    statement, engine = (query.get("statement"), query.get("engine")) if query is not None else (None, None)
    if not isinstance(statement, str) or not isinstance(engine, str):
        return frozenset()
    return frozenset(name for name in group_outputs(statement, engine) if name in result.columns)


def _sql_sources(plan: AnalysisPlan, columns: Sequence[str], sources: Mapping[str, AnalysisSource]) -> _Traced:
    """모델이 쓴 질의의 결과 컬럼마다 구조로 확인한 원본 ``(source_id, 필드, 집계 함수 또는 None)``. 질의가 아닌 계획은 None.
    결과 컬럼 이름이 원본 필드 이름과 같다는 것은 근거가 아니다(``COUNT(*) AS amount``): 값을 그대로 꺼냈거나 그 필드 하나를
    바로 집계한 컬럼만 원본 필드의 단위·설명·키를 쓴다(``sql_guard.output_sources``)."""
    from result_meanings import _query
    from sql_guard import output_sources, table_key
    from sql_runner import table_names

    query = _query(plan)
    if query is None:
        return None
    pipeline = query_pipeline(query)
    if pipeline is not None:
        # 집계는 시작 컬렉션의 경로를 읽고, ``$lookup``이 붙인 이름 아래의 경로는 붙인 컬렉션의 필드다.
        from mongo_outputs import output_sources as pipeline_sources
        from mongo_runner import collection_names

        start = plan.source_ids[0] if plan.source_ids and plan.source_ids[0] in sources else None
        if start is None:
            return {}
        scoped = {source_id: sources[source_id] for source_id in plan.source_ids if source_id in sources}
        paths_of = {source_id: {field.name for field in source.metadata.fields} for source_id, source in scoped.items()}
        id_of = {None: start, **{name: source_id for source_id, name in collection_names(scoped).items()}}
        found = {column: (id_of[collection], path, function)
                 for column, (collection, path, function) in pipeline_sources(pipeline, columns).items() if collection in id_of}
        return {column: item for column, item in found.items() if item[1] in paths_of[item[0]]}
    statement, engine = query.get("statement"), query.get("engine")
    scoped = {source_id: sources[source_id] for source_id in plan.source_ids if source_id in sources}
    if not isinstance(statement, str) or not isinstance(engine, str) or not scoped:
        return {}
    by_key = {table_key(name): source_id for source_id, name in table_names(scoped).items()}
    columns_of = {key: [field.name for field in scoped[source_id].metadata.fields] for key, source_id in by_key.items()}
    return {column: (by_key[found.table], found.column, found.function)
            for column, found in output_sources(statement, engine, columns_of).items() if found.table in by_key}


def _column_metadata(column: str, plan: AnalysisPlan, traced: _Traced, sources: Mapping[str, AnalysisSource]) -> Any:
    """결과 컬럼이 그대로 담은 원본 필드의 메타데이터. 블록 계획은 결과 컬럼 이름이 그 필드다(실행기가 그렇게 만든다).
    질의 결과는 구조로 확인한, 값을 그대로 꺼낸 컬럼만이다."""
    if traced is None:
        return _field_metadata(column, plan, sources)
    found = traced.get(column)
    if found is None or found[2] is not None:
        return None
    return _source_field(found[0], found[1], sources)


def _source_field(source_id: str, field: str, sources: Mapping[str, AnalysisSource]) -> Any:
    """소스 하나의 필드 메타데이터(이름은 대소문자를 가리지 않는다: 질의는 따옴표 없는 이름을 쓸 수 있다)."""
    source = sources.get(source_id)
    for item in source.metadata.column_metadata if source is not None else ():
        if item.field_name.lower() == field.lower():
            return item
    return None


def key_columns(plan: AnalysisPlan, result: AnalysisResult, sources: Mapping[str, AnalysisSource]) -> frozenset[str]:
    """계획의 소스가 primary key나 foreign key로 선언한 컬럼(데이터베이스 메타데이터). 블록 계획은 이름 기준이고, 질의 결과는
    그 키 필드를 그대로 꺼낸 결과 컬럼만이다."""
    return _key_columns(plan, sources, _sql_sources(plan, result.columns, sources))


def _key_columns(plan: AnalysisPlan, sources: Mapping[str, AnalysisSource], traced: _Traced) -> frozenset[str]:
    keys: dict[str, set[str]] = {}
    for source_id in plan.source_ids:
        source = sources.get(source_id)
        relational = source.metadata.relational_metadata if source is not None else None
        if relational is None:
            continue
        names = keys.setdefault(source_id, set())
        names.update(relational.primary_key)
        for foreign_key in relational.foreign_keys:
            names.update(foreign_key.columns)
    if traced is None:
        return frozenset(name for names in keys.values() for name in names)
    return frozenset(column for column, (source_id, field, function) in traced.items() if function is None and field in keys.get(source_id, ()))


def _described(column: str, plan: AnalysisPlan, traced: _Traced, sources: Mapping[str, AnalysisSource]) -> str | None:
    item = _column_metadata(column, plan, traced, sources)
    return item.description if item is not None else None


def _units(plan: AnalysisPlan, result: AnalysisResult, sources: Mapping[str, AnalysisSource],
           meanings: Mapping[str, Mapping[str, str]], traced: _Traced) -> dict[str, str]:
    """결과 컬럼별 단위: 필드 자체의 단위. sum/avg/min/max는 집계한 필드의 단위를 유지한다(count는 없음).
    질의 결과는 구조로 확인한 컬럼만(값을 그대로 꺼냈거나 필드 하나를 바로 sum/avg/min/max한 것) 단위를 갖는다.
    이렇게 정해지지 않은 컬럼만 계획의 선언(``columnUnits``)을 쓴다: 계산한 비율(%)·비율 차이(%p)·시간·건수처럼 원본 필드가
    아니라 메타데이터 단위가 없는 컬럼이다. 선언도 없으면 단위가 없다. 시간·주기 컬럼은 측정값이 아니라 선언을 쓰지 않는다."""
    units: dict[str, str] = {}
    for column in result.columns:
        item = _column_metadata(column, plan, traced, sources)
        if item is not None and item.unit:
            units[column] = item.unit
    for column, (source_id, field, function) in (traced or {}).items():
        item = _source_field(source_id, field, sources) if function in {"SUM", "AVG", "MIN", "MAX"} else None
        if column in result.columns and item is not None and item.unit:
            units[column] = item.unit
    for spec in _aggregates(plan):
        alias = _alias(spec)
        if alias not in result.columns:
            continue
        if str(spec.get("function", "")).lower() == "count":
            # count가 필드 이름을 alias로 다시 쓸 수 있지만 그래도 단위는 없다.
            units.pop(alias, None)
            continue
        field = spec.get("field")
        item = _field_metadata(field, plan, sources) if isinstance(field, str) else None
        if item is not None and item.unit:
            units[alias] = item.unit
        else:
            units.pop(alias, None)
    for column, (unit, _) in declared_column_units(_query(plan)).items():
        if column in result.columns and not is_timed(meanings, column):
            units.setdefault(column, unit)
    return units


def _clean_label(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > limit or "\n" in text:
        return None
    return text


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def requested_change_text(change: str | None, request_text: str) -> str:
    """요청이 데이터 변경을 요구했을 때 답 첫머리에 두는 문장, 요청 언어로. 계획 단계가 조회로 바꿨다는 표시
    (``requestedChange``)에서만 쓴다. 요청 문구는 요청 글에 그대로 있을 때만 인용한다(모델이 바꿔 쓴 말을 사용자 말처럼 보이지 않게)."""
    if not isinstance(change, str) or not change.strip():
        return ""
    quoted = change.strip() if change.strip() in request_text else None
    if is_korean(request_text):
        asked = f"요청하신 변경('{quoted}')은" if quoted else "요청하신 변경은"
        return f"{asked} 하지 않았습니다. AIDA는 원본 데이터를 변경하지 않습니다. 대신 조건에 맞는 데이터를 조회했습니다."
    asked = f"the requested change ('{quoted}')" if quoted else "the requested change"
    return f"AIDA did not make {asked}; it never changes the source data. Instead it read the matching data."


def requested_row_count(plan: AnalysisPlan) -> int | None:
    """질의가 스스로 정한 결과 개수("상위 5개"의 5). SQL은 최상위 행 한도(``sql_guard.row_limit``), 블록 계획은 마지막 순위 연산의 ``top``.
    계획 행 한도(``result_limit``)보다 크면 사용자가 요청한 개수가 아니라 넉넉히 잡은 한도로 보고 None이다."""
    query = _query(plan)
    pipeline = query_pipeline(query)
    if pipeline is not None:
        from mongo_facts import row_limit as pipeline_row_limit

        count = pipeline_row_limit(pipeline)
    elif query is not None:
        from sql_guard import row_limit

        statement, engine = query.get("statement"), query.get("engine")
        count = row_limit(statement, engine) if isinstance(statement, str) and isinstance(engine, str) else None
    else:
        count = None
        for operation in reversed(plan.operations):
            if operation.operation in {AnalysisOperationType.FILTER, AnalysisOperationType.PROJECT, AnalysisOperationType.RATIO}:
                continue
            top = operation.parameters.get("top")
            if operation.operation == AnalysisOperationType.RANK and isinstance(top, int) and not isinstance(top, bool) and top > 0:
                count = top
            break
    return count if count is not None and count <= plan.result_limit else None


def fewer_rows_text(plan: AnalysisPlan, result: AnalysisResult, request_text: str) -> str:
    """결과가 질의가 정한 개수 N보다 적을 때 답 뒤에 붙이는 문장. 계산에서 확인한 사실(질의는 최대 N개를 찾았고 조건에 맞는 것은 k개)만
    쓰고, 사용자가 N개를 요청했다고 말하지 않는다: 질문의 숫자가 개수인지 조건값("5건 이상")인지 글만으로는 가를 수 없다.
    알림은 질문 글에 숫자 N이 따로(다른 숫자의 일부가 아니게) 있을 때만 보인다. 이것은 문장의 근거가 아니라, 모델이 스스로 둔 한도
    ("지역별 매출"에 상위 5개)마다 알림이 붙지 않게 하는 표시 조건이다. 행이 없으면 답 문장이 이미 말하고, 잘린 결과는 개수를 알 수
    없으므로 말하지 않는다."""
    limit = requested_row_count(plan)
    found = len(result.rows)
    if limit is None or result.truncated or not 0 < found < limit:
        return ""
    if not re.search(rf"(?<![\d.,]){limit}(?![\d.,]?\d)", request_text or ""):
        return ""
    if is_korean(request_text):
        return f"참고: 최대 {_number(limit)}개까지 조회했고, 조건에 맞는 항목은 {_number(found)}개입니다."
    return f"Note: the query looked for up to {_number(limit)} items and {_number(found)} matched."


def same_as_previous_text(previous: Mapping[str, Any] | None, current: Mapping[str, Any], request_text: str) -> str:
    """직전 답에 기대 다시 계산한 결과(``current``, 저장 형식 ``result_payload``)가 직전 답의 결과와 같을 때 붙이는 문장.
    두 결과 모두 저장된 행이 전부이고(행 수 = 저장 행 수) 셀이 온전할 때만 컬럼과 행을 그대로 비교한다. 저장 결과는 긴 텍스트 셀을
    MAX_RESULT_CELL_CHARACTERS자로 자르므로(앞부분이 같으면 다른 값도 같아 보인다), 그 길이에 닿은 텍스트 셀이 어느 쪽에든 있으면
    잘렸는지 알 수 없어 말하지 않는다. 잘림 표시가 없는 예전 저장 결과에도 같은 규칙이 성립한다."""
    if not isinstance(previous, Mapping):
        return ""
    rows, previous_rows = current.get("rows"), previous.get("rows")
    if not isinstance(rows, list) or not isinstance(previous_rows, list) or not rows:
        return ""
    if current.get("rowCount") != len(rows) or previous.get("rowCount") != len(previous_rows):
        return ""
    if _may_be_cut(rows) or _may_be_cut(previous_rows):
        return ""
    if list(current.get("columns") or []) != list(previous.get("columns") or []) or rows != previous_rows:
        return ""
    if is_korean(request_text):
        return "참고: 결과가 직전 답과 같습니다."
    return "Note: the result is the same as the previous answer."


def _may_be_cut(rows: Sequence[Any]) -> bool:
    """저장 한도 길이에 닿은 텍스트 셀이 있는지: 그런 셀은 잘린 값일 수 있다(``analysis_engine.bounded_text``)."""
    from analysis_limits import MAX_RESULT_CELL_CHARACTERS

    return any(isinstance(value, str) and len(value) >= MAX_RESULT_CELL_CHARACTERS
               for row in rows if isinstance(row, Mapping) for value in row.values())


def result_warning_text(warnings: Sequence[Mapping[str, Any]], labels: Mapping[str, str], request_text: str) -> str:
    """``result_warning_parts``를 한 문단으로 이어 붙인 것(답 문장 ``answer.text`` 뒤에 붙는다)."""
    return " ".join(result_warning_parts(warnings, labels, request_text))


def result_warning_parts(warnings: Sequence[Mapping[str, Any]], labels: Mapping[str, str], request_text: str) -> list[str]:
    """보여 주는 결과의 경고(sql_planning note_result, result_checks)를 답 뒤에 덧붙이는 문장, 요청 언어로.
    경고는 질의를 다시 쓰지 않은 신호다: 값이 0이거나 비었음, 비율이 모두 같음, 늘어나는 깔때기, 데이터에 없는 조건 값,
    쓰지 않은 미확인 지표, 그리고 유지한 결과의 데이터 범위(적용 기간 일부가 기간 필드의 데이터 밖, 데이터에서 확인한 사실).
    원인(요약 테이블 지연 등)은 추정하지 않는다. 행이 없음은 답 문장이 이미 말한다."""
    korean = is_korean(request_text)
    parts: list[str] = []
    # 조건에 맞는 값이 데이터에 없다는 알림이 있으면 값이 0이라는 일반 알림은 그 알림이 대신한다(같은 말을 두 번 하지 않는다).
    explained = any(item.get("code") == "CONDITION_UNMATCHED" for item in warnings)
    for item in warnings:
        column = item.get("column")
        label = labels.get(column, column) if isinstance(column, str) else ""
        value = item.get("value")
        shown = _number(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else value
        code = item.get("code")
        if item.get("unresolved"):
            # 자동 수정 뒤에도 남은 결과 검사 지적: 답은 보이고 확인할 점을 함께 말한다(frontend checkFindings와 같은 뜻).
            parts.append(_unresolved_text(code, item, label, shown, korean))
            continue
        if code == "ZERO_VALUE" and explained:
            continue
        if code == "ZERO_VALUE":
            parts.append("참고: 적용한 기간·조건에서 값이 0입니다." if korean else "Note: the value is 0 for the applied period and conditions.")
        elif code == "EMPTY_VALUE":
            parts.append(f"참고: 적용한 기간·조건에서 {label} 값이 비어 있습니다." if korean else
                         f"Note: {label} is empty for the applied period and conditions.")
        elif code == "RATE_SAME":
            parts.append(f"확인 필요: {label} 값이 모든 항목에서 {shown}(으)로 같습니다. 계산 기준이 맞는지 확인해 주세요." if korean else
                         f"Check: {label} is {shown} for every row; the way it is computed may be wrong.")
        elif code == "GROWING_FUNNEL":
            parts.append("확인 필요: 단계가 갈수록 값이 늘어납니다. 단계마다 같은 대상을 세는지 확인해 주세요." if korean else
                         "Check: the funnel grows from one stage to the next; each stage may count a different thing.")
        elif code == "VALUE_NOT_FOUND":
            parts.append(f"확인 필요: 조건 값 '{shown}'이(가) 데이터에 없습니다." if korean else f"Check: the condition value '{shown}' does not occur in the data.")
        elif code == "CONDITION_UNMATCHED":
            # 조건 하나만으로도 그 표에 맞는 행이 없다는 사실과 그 컬럼의 실제 범위: 0건이 아니라 데이터에 없는 것이다.
            held = (f" 현재 연결된 {item.get('field')} 데이터에는 {item.get('first')}부터 {item.get('last')}까지의 값이 있습니다."
                    if item.get("first") is not None and item.get("last") is not None else "")
            held_en = (f" The connected {item.get('field')} data holds values from {item.get('first')} to {item.get('last')}."
                       if item.get("first") is not None and item.get("last") is not None else "")
            parts.append(f"참고: 조건({item.get('condition')})에 맞는 값이 데이터에 없습니다.{held}" if korean else
                         f"Note: no data matches the condition ({item.get('condition')}).{held_en}")
        elif code == "REPEATED_COUNT":
            parts.append(f"참고: {item.get('valued')}의 기록 수가 아니라 {repeated_by(item)}(으)로 이어진 항목마다 한 번씩 센 건수입니다." if korean else
                         f"Note: this counts once per item linked by {repeated_by(item)}, not once per {item.get('valued')} record.")
        elif code == "REPEATS_UNCHECKED":
            parts.append(f"확인 필요: 같은 {item.get('valued')} 기록이 {repeated_by(item)} 때문에 여러 번 계산됐는지 확인하지 못했습니다." if korean else
                         f"Check: AIDA could not check whether the same {item.get('valued')} record was counted more than once because of {repeated_by(item)}.")
        elif code == "UNUSED_METRIC":
            parts.append(f"참고: 미확인 정의 '{item.get('metric')}'을(를) 쓰지 않고 계산했습니다." if korean else
                         f"Note: the unconfirmed definition '{item.get('metric')}' was not used.")
        elif code == "PERIOD_COVERAGE":
            # 범위는 MIN/MAX에서 온 사실이다: 범위 밖이 계산에 없다는 것만 말하고, 그 기간에 실제로 없었다고 단정하지 않는다.
            parts.append(f"참고: 현재 연결된 {item.get('field')} 데이터는 {item.get('first')}부터 {item.get('last')}까지라, 요청 기간 중 그 밖의 기간은 "
                         f"계산에 들어가지 않았습니다." if korean else
                         f"Note: the connected {item.get('field')} data runs from {item.get('first')} to {item.get('last')}; the rest of the "
                         f"requested period is not in the result.")
    # 집계 둘이 같은 까닭으로 걸리면 같은 말을 한 번만 한다.
    return list(dict.fromkeys(parts))


def _unresolved_text(code: Any, item: Mapping[str, Any], label: str, shown: Any, korean: bool) -> str:
    """자동 수정 뒤에도 남은 결과 검사 지적의 "확인 필요" 문장. 답을 가리지 않고 답 뒤에 둔다."""
    texts_ko = {
        "RATE_RANGE": f"{label or '비율'} 값이 비율의 범위(0~1 또는 0~100%)를 넘습니다. 부분과 전체의 비율이 아니라 배수일 수 있습니다",
        "SELF_DIVISION": "비율의 분자와 분모가 같습니다",
        "VALUE_ROWS": f"값 하나를 묻는 질문인데 결과가 {item.get('rows')}행입니다",
        "ROW_LIMIT": f"결과가 행 수 상한({item.get('rows')}행)에 닿아 일부만 담았습니다",
        **{repeated: (f"질문의 '{item['quote']}'에 따라 같은 값을 {repeated_by(item)}마다 되풀이해 계산했습니다" if item.get("quote") else
                      f"{repeated_by(item)}이(가) 반복되어 합계가 커졌을 수 있습니다") for repeated in REPEATED_TOTALS},
        "PERIOD_COLUMN": f"지표 '{item.get('metric')}'의 기간 기준({item.get('expected')})이 아닌 컬럼에 기간을 걸었습니다",
        "UNUSED_CONDITION": f"질문이 말한 조건({item.get('stated') or item.get('column')})을 쓰지 않았습니다",
        "UNUSED_METRIC": f"정의된 지표 '{item.get('metric')}'을(를) 쓰지 않았습니다",
    }
    texts_en = {
        "RATE_RANGE": f"{label or 'the rate'} goes beyond a share's range (0 to 1 or 0 to 100%); it may be a multiple rather than a part of a whole",
        "SELF_DIVISION": "a ratio divides a count by itself",
        "VALUE_ROWS": f"the question asks for one value but the result has {item.get('rows')} rows",
        "ROW_LIMIT": f"the result reached the {item.get('rows')}-row limit and holds only part",
        **{repeated: (f"the same value is counted again for each {repeated_by(item)}, following '{item['quote']}' in the question" if item.get("quote") else
                      f"{repeated_by(item)} repeats, so totals may be too large") for repeated in REPEATED_TOTALS},
        "PERIOD_COLUMN": f"the period is not on the period column of '{item.get('metric')}' ({item.get('expected')})",
        "UNUSED_CONDITION": f"the condition the question states ({item.get('stated') or item.get('column')}) was not used",
        "UNUSED_METRIC": f"the defined measure '{item.get('metric')}' was not used",
    }
    if korean:
        return f"확인 필요: {texts_ko.get(str(code), '결과 검사에서 계산 문제를 찾았습니다')}."
    return f"Check: {texts_en.get(str(code), 'the result check found a calculation problem')}."


_NO_VALUE_CODES = frozenset({"NO_ROWS", "ZERO_VALUE", "EMPTY_VALUE"})


def single_measure(result: AnalysisResult) -> bool:
    """답 전체가 측정값 하나인지: 행이 없거나, 행이 하나이고 숫자(또는 빈 값) 컬럼이 하나뿐이다. 여러 측정값을 비교하는
    답(later=0, earlier=7)은 한 컬럼이 0이어도 답 전체가 빈 것이 아니다."""
    rows = result.rows or ()
    if not rows:
        return True
    if len(rows) > 1:
        return False
    measures = [value for value in rows[0].values() if value is None or (isinstance(value, (int, float)) and not isinstance(value, bool))]
    return len(measures) <= 1


def unconfirmed_period(warnings: Sequence[Mapping[str, Any]], request_text: str, single: bool) -> tuple[str, list[Mapping[str, Any]]] | None:
    """요청 기간 전체가 연결된 데이터 범위 밖이라(모든 범위 경고가 ``coverage`` NONE) 답 값이 없거나 0·빈 경우의 답 문장과
    남길 경고. 그 0건 경고와 범위 경고는 이 문장이 대신한다("0건입니다"와 "데이터 밖"이 함께 나오지 않게).
    답이 측정값 하나이거나 빈 결과일 때만(``single``, ``single_measure``) 바꾼다. 범위 경고가 없거나 하나라도 일부만
    덮거나(PARTIAL) 값이 있거나 여러 측정값을 담은 답이면 None(지금 답과 범위 알림 그대로). 여러 행 결과는 바꾸지 않는다."""
    if not single:
        return None
    ranges = [item for item in warnings if item.get("code") == "PERIOD_COVERAGE"]
    if not ranges or any(item.get("coverage") != "NONE" for item in ranges):
        return None
    if not any(item.get("code") in _NO_VALUE_CODES for item in warnings):
        return None
    korean = is_korean(request_text)
    parts = []
    for item in ranges:
        if korean:
            parts.append(f"현재 연결된 데이터에서 {item.get('start')}부터 {item.get('end')}까지에 해당하는 데이터를 확인할 수 없습니다"
                         f"(연결된 {item.get('field')} 데이터는 {item.get('first')}부터 {item.get('last')}까지).")
        else:
            parts.append(f"The connected data does not cover {item.get('start')} to {item.get('end')}, so this cannot be confirmed "
                         f"(the connected {item.get('field')} data runs from {item.get('first')} to {item.get('last')}).")
    kept = [item for item in warnings if item.get("code") not in _NO_VALUE_CODES and item.get("code") != "PERIOD_COVERAGE"]
    return " ".join(dict.fromkeys(parts)), kept


def _number(value: float | int, places: int | None = None) -> str:
    """천 단위 구분자. 정수는 소수점 없이, 그 밖은 최대 소수 둘째 자리까지. 소수 둘째 자리로 보이지 않을 만큼
    작은 값(비율 0.00063)은 0으로 읽히지 않도록 유효숫자 세 자리를 남긴다. ``places``를 주면(같은 열의 자릿수) 그 자릿수로 쓴다."""
    if places is not None:
        return f"{value:,.{places}f}"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        value = int(value)
    if isinstance(value, int):
        return f"{value:,}"
    if value != 0 and abs(value) < 0.005:
        places = SMALL_NUMBER_DIGITS - 1 - math.floor(math.log10(abs(value)))
        return f"{value:.{places}f}".rstrip("0").rstrip(".")
    return f"{value:,.2f}".rstrip("0").rstrip(".")


# 소수 둘째 자리로 보이지 않을 만큼 작은 값에 남기는 유효숫자 수.
SMALL_NUMBER_DIGITS = 3

