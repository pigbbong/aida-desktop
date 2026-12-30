"""분석 결과와 사용자가 차트에 요구한 것으로 만드는 결정적 ChartSpec(LLM 없음).

planner는 계획 호출에서 차트 요청을 뽑는다(사용자가 말한 것만: 종류,
필드, 디자인 옵션). 이 모듈은 그것을 그대로 따른다. 그릴 수 있는 차트는 요청대로 그리고,
그릴 수 없는 것(결과에 없는 필드, 결과에 없는 형태, 아직 지원하지 않는 종류)은 한 줄 사유와 함께
표가 되며, 다른 종류로 바꾸지 않는다. 지정하지 않은 항목은 결과의 의미로 고른다:
시간 -> line, 범주 -> bar(길거나 많으면 가로), 범주 x 계열 ->
grouped bar 또는 heatmap, 숫자 둘 -> scatter, 값 하나 -> metric card, 그 밖에는 차트 없음(표).

아래 종류는 요청할 때만, 결과 자신의 값으로만 그린다:
- tree: ``hierarchy`` 단계와 ``y_fields``의 숫자 하나.
- funnel: ``x_field``에 단계, ``y_fields``에 값. 행은 결과 순서를 유지한다.
- histogram: ``x_field``에 구간, ``y_fields``에 개수. 행은 결과 순서를 유지한다.
- sankey: ``x_field``에 출발, ``series_field``에 도착, ``y_fields``에 값. 흐름은 순환할 수 없다.
- gauge: 한 행. ``y_fields``는 값이고, 사용자가 목표를 말했으면 그 목표도.
- radar: wide 형태는 ``y_fields`` 항목마다 축 하나, ``x_field`` 값마다 모양 하나. long 형태는
  ``series_field`` 값마다 축 하나, 값은 ``y_fields``(``x_field``는 선택).
- boxplot: ``y_fields``는 최솟값, 1사분위수, 중앙값, 3사분위수, 최댓값 순서이며
  ``x_field`` 값마다 한 행(그룹이 없으면 한 행). 값은 데이터베이스가 계산한다.
- combo: ``x_field``에 범주 또는 시간, ``y_fields``에 숫자 2개 이상. ``line_fields``(기본: 첫 측정값 밖 전부)는 선, 나머지는 막대.
  보조 축(``secondaryAxis``)은 사용자가 요청할 때, 또는 값이 둘이고 크기가 크게 달라 한 축에서 한쪽을 읽을 수 없을 때만 쓴다
  (``_with_second_axis``, 막대·선·영역도 같다. 축 둘은 읽기 어려워 그 밖에는 쓰지 않는다).
- pareto: ``x_field``에 범주, ``y_fields``에 음수 없는 값 하나. 행은 값이 큰 순서이고 화면이 누적 비율 선을 더한다.
- waterfall: ``x_field``에 단계, ``y_fields``에 단계별 증감 하나(음수 가능). 행은 결과 순서이고 화면이 누적과 합계를 그린다.
지역 지도·주식형은 이름과 필요한 모양만 정해 둔 나중 단계 종류다(요청하면 그릴 수 없다고 알린다).
값이 반복되거나 순환하거나 그 순서를 깨면 알리고, 여기서 합치거나 다시 정렬하지 않는다.
"""

from __future__ import annotations

import dataclasses
import datetime
import re
from typing import Any, Mapping, Sequence

from analysis_models import AnalysisPlan, AnalysisResult
from answer_text import _measure_column, is_korean
from chart_styles import LOOK_OPTIONS, defaults_for, look_applies, look_name, look_value
from result_meanings import CODE, CYCLE, _query, field_meanings, is_timed, scale_of, time_axis
from mongo_outputs import output_roles as pipeline_roles, query_pipeline
from sql_guard import output_roles
from visualization_agent import MAX_CHART_ROWS, ChartSpec

SUPPORTED_KINDS = (
    "bar", "line", "area", "pie", "scatter", "heatmap", "treemap", "sunburst", "metric", "table",
    "tree", "sankey", "funnel", "radar", "gauge", "histogram", "boxplot", "combo", "pareto", "waterfall",
)
# 나중 단계의 종류: 이것을 요청하면 "아직 그릴 수 없음"이며 다른 것으로 대신하지 않는다.
# (한국어 이름, 영어 이름, 그릴 때 필요한 결과 모양). 모양은 그리기를 붙일 때의 계약이다:
# 지역 지도는 지역 이름(또는 코드) 컬럼 1개와 숫자 1개, 주식형은 시간 컬럼 1개와 시가·고가·저가·종가 숫자 4개(이 순서).
LATER_KINDS = {
    "map": ("지도", "map", "one region column and one number"),
    "stock": ("주식형", "stock", "one time column with open, high, low and close numbers in that order"),
}
# 종류가 아니라 차트를 통틀어 부르는 말. 종류 이름 뒤에 붙을 수 있고("막대그래프", "bar chart"), 혼자 쓰이면 종류를 말하지 않은 것이다.
_CHART_WORDS = ("차트", "그래프", "도표", "다이어그램", "시각화", "chart", "charts", "graph", "graphs", "plot", "plots", "diagram", "visualization")
# 지원하는 종류나 변형에 요청이 쓸 수 있는 이름(통칭을 뗀 것): 종류, 추가 옵션.
_ALIASES = {
    "column": ("bar", {}), "horizontal_bar": ("bar", {"orientation": "horizontal"}), "stacked_bar": ("bar", {"stack": True}),
    "donut": ("pie", {"donut": True}), "doughnut": ("pie", {"donut": True}), "bubble": ("scatter", {}),
    "kpi": ("metric", {}), "card": ("metric", {}), "metric_card": ("metric", {}), "kpi_card": ("metric", {}), "number_card": ("metric", {}),
    "지표_카드": ("metric", {}), "숫자_카드": ("metric", {}), "box": ("boxplot", {}), "box_plot": ("boxplot", {}),
    "box_and_whisker": ("boxplot", {}), "상자_그림": ("boxplot", {}), "박스_플롯": ("boxplot", {}), "히스토그램": ("histogram", {}),
    "생키": ("sankey", {}), "깔때기": ("funnel", {}),
    "spider": ("radar", {}), "레이더": ("radar", {}), "게이지": ("gauge", {}), "트리": ("tree", {}),
    "방사형": ("radar", {}), "filled_radar": ("radar", {"fill": True}), "채운_방사형": ("radar", {"fill": True}),
    "막대": ("bar", {}), "세로_막대": ("bar", {}), "가로_막대": ("bar", {"orientation": "horizontal"}),
    "누적_막대": ("bar", {"stack": True}), "선": ("line", {}), "꺾은선": ("line", {}),
    "영역": ("area", {}), "stacked_area": ("area", {"stack": True}), "누적_영역": ("area", {"stack": True}),
    "원형": ("pie", {}), "원": ("pie", {}), "파이": ("pie", {}), "도넛": ("pie", {"donut": True}),
    "분산형": ("scatter", {}), "산점도": ("scatter", {}), "거품형": ("scatter", {}), "버블": ("scatter", {}),
    "100%_stacked_bar": ("bar", {"stack": True, "percent": True}), "100_stacked_bar": ("bar", {"stack": True, "percent": True}),
    "percent_stacked_bar": ("bar", {"stack": True, "percent": True}), "100%_누적_막대": ("bar", {"stack": True, "percent": True}),
    "100%_stacked_area": ("area", {"stack": True, "percent": True}), "100_stacked_area": ("area", {"stack": True, "percent": True}),
    "percent_stacked_area": ("area", {"stack": True, "percent": True}), "100%_누적_영역": ("area", {"stack": True, "percent": True}),
    "step_line": ("line", {"step": True}), "계단형_선": ("line", {"step": True}), "smooth_line": ("line", {"smooth": True}), "곡선": ("line", {"smooth": True}),
    "connected_scatter": ("scatter", {"connectPoints": True}), "점을_잇는_분산형": ("scatter", {"connectPoints": True}),
    "연결_산점도": ("scatter", {"connectPoints": True}),
    "bar_line": ("combo", {}), "콤보": ("combo", {}), "혼합": ("combo", {}),
    "막대_선": ("combo", {}), "dual_axis": ("combo", {"secondaryAxis": True}), "이중_축": ("combo", {"secondaryAxis": True}),
    "파레토": ("pareto", {}),
    "bridge": ("waterfall", {}), "폭포": ("waterfall", {}), "워터폴": ("waterfall", {}),
    "지도": ("map", {}), "지역_지도": ("map", {}), "geo": ("map", {}), "choropleth": ("map", {}),
    "candlestick": ("stock", {}), "ohlc": ("stock", {}), "주식형": ("stock", {}), "주식": ("stock", {}), "캔들": ("stock", {}), "캔들스틱": ("stock", {}),
}
# 모델이 알린 "목록에 없는 모양"(사용자의 말)을 몇 개, 몇 글자까지 받는지.
MAX_UNSUPPORTED_LOOKS = 3
MAX_LOOK_CHARACTERS = 40
MAX_LINES = 4
MAX_GROUPED_SERIES = 8
MIN_RADAR_AXES = 3
MAX_RADAR_AXES = 12
BOXPLOT_MEASURES = 5
MANY_BARS = 12
# 모델이 고른 파이가 읽히는 조각 수의 상한(넘으면 결과 모양 규칙으로 그린다).
MAX_PIE_SLICES = 8
# 범주 하나하나를 나눠 보이는 종류: 항목이 하나뿐이면 나눌 것이 없다.
CATEGORY_KINDS = frozenset({"bar", "pie", "line", "area", "funnel", "pareto", "waterfall", "treemap", "radar", "combo"})
LONG_LABEL = 12
# 요청한 정렬(sort)로 값 순위를 정하는 범주 차트(깔때기는 예전대로 요청한 정렬을 따른다). 그 밖의 종류(선·영역·히트맵,
# 표·지표·게이지·상자 그림·히스토그램·레이더·생키)는 축 순서를 지킨다: 시간 축이면 시간 순, 아니면 결과(질의의 ORDER BY) 순서.
_RANKED_KINDS = frozenset({"bar", "pie", "treemap", "sunburst", "tree", "scatter", "funnel"})
# 기간 값으로 보는 글: 연, 연-월, 연-월-일과 그 뒤의 시각.
_PERIOD_TEXT = re.compile(r"^\d{4}(?:-\d{2}(?:-\d{2}(?:[ T]\d{2}(?::\d{2}(?::\d{2}(?:\.\d+)?)?)?)?)?)?$")


def build_chart(
    result: AnalysisResult,
    plan: AnalysisPlan | None,
    request: Mapping[str, Any] | None,
    labels: Mapping[str, str],
    units: Mapping[str, str],
    request_text: str,
    keys: frozenset[str] = frozenset(),
    choice: Mapping[str, Any] | None = None,
    meanings: Mapping[str, Mapping[str, str]] | None = None,
) -> ChartSpec:
    """그릴 수 있으면 요청한 차트, 없으면 그 사유, 요청이 없으면 자동 선택. ``keys``는 소스가 primary·foreign key로 선언한
    필드를 그대로 꺼낸 결과 컬럼(answer_text.key_columns): 숫자여도 측정값이 아니라 항목을 가리키는 이름표다.

    ``choice``: 사용자가 종류를 말하지 않았을 때 계획 모델이 고른 차트(종류와 축). 우선순위는 사용자가 말한 종류 > 모델의 선택
    > 결과 모양 규칙이다. 모델의 선택은 실제 결과로 그릴 수 있고 결과에 맞을 때만 쓰고(``_Builder.chosen``), 아니면 알림 없이
    규칙으로 그린다(사용자가 고른 것이 아니다). 사용자가 종류 없이 축·모양만 말했으면 그것이 선택의 같은 칸보다 우선한다.

    ``meanings``: ``units``와 함께 정한 결과 컬럼의 의미(answer_text.column_display). 없으면 계획과 값만으로 정한다."""
    if request and _kind_name(request.get("type")) == "":
        request = {key: value for key, value in request.items() if key != "type"}
    meanings = field_meanings(plan, result) if meanings is None else meanings
    columns = _Columns(result, plan, meanings, keys)
    builder = _Builder(result, columns, labels, units, is_korean(request_text), meanings)
    if request and request.get("type"):
        return builder.requested(request)
    if choice and choice.get("type"):
        chosen = builder.chosen({**choice, **(request or {})})
        if chosen is not None:
            return chosen
    if request:
        return builder.requested(request)
    return builder.automatic()


def _kind_name(value: Any) -> str | None:
    """요청이 말한 종류의 이름. 통칭은 뗀다: "막대 그래프"는 "막대", "그래프"는 "" (종류를 말하지 않음). 글이 없으면 None.
    통칭까지 한 이름인 종류(boxplot)는 그대로 둔다."""
    if not isinstance(value, str) or not value.strip():
        return None
    name = "_".join(value.strip().lower().replace("-", " ").split())
    while name not in _ALIASES and name not in SUPPORTED_KINDS:
        word = next((word for word in _CHART_WORDS if name.endswith(word)), None)
        if word is None:
            break
        name = name[:-len(word)].rstrip("_")
    return name


class _Columns:
    """역할별 결과 컬럼: 숫자, 시간 축(result_meanings.time_axis), 범주.

    ``categories``는 숫자·시간 축이 아닌 컬럼 전부다(키 컬럼은 숫자여도 여기다: 측정값이 아니다). 질의가 행을 묶은 숫자
    컬럼(``sql_guard.output_roles``: 선언이 없는 ID, 점수, 구간)도 다른 숫자 값이 있으면 여기다.
    ``dimensions``는 AIDA가 축·계열을 고를 때 쓰는 서로 다른 묶음이다: 행마다 다른 범주 하나와 1:1로 짝지어지는 범주(코드와
    이름, 요일 번호와 요일 이름, 캠프 ID와 캠프 이름)는 같은 항목을 달리 부른 것이라 따로 축이나 계열이 되지 않는다(계열로
    쓰면 막대마다 색이 갈린다). 짝 중에서는 키가 아닌 것, 그다음 결과 순서가 앞선 것을 남긴다. 생키의 출발·도착처럼
    두 범주가 각각 역할인 종류는 ``categories``를 쓴다(1:1인 흐름도 흐름이다)."""

    def __init__(self, result: AnalysisResult, plan: AnalysisPlan | None, meanings: Mapping[str, Mapping[str, str]],
                 keys: frozenset[str] = frozenset()) -> None:
        rows = result.rows
        self.rows = rows
        self.all = tuple(result.columns)
        self.keys = frozenset(column for column in keys if column in self.all)
        # 값이 숫자인 컬럼: 사용자가 이름 댄 필드가 숫자로 그려지려면 이래야 한다.
        self.values = tuple(column for column in self.all if _numeric(rows, column))
        self.time = time_axis(plan, self.all, meanings)
        # AIDA가 직접 고르는 역할에서는 주기 번호(질의가 EXTRACT 등으로 만든 시·요일·월)와, 계획의 측정값 옆에서
        # 몇 가지 값을 반복하는 정수 컬럼(시 0-23, 월 1-12, 요일 1-7)이 행을 묶으므로, 그릴 숫자가 아니라 범주 축이다.
        measure = _measure_column(plan, result) if plan is not None else None
        # 계획이 주 숫자로 선언한 결과 컬럼(없으면 None): 한 행에 숫자가 여럿일 때 값 카드가 보일 숫자.
        self.measure = measure
        query = _query(plan)
        statement, engine = (query.get("statement"), query.get("engine")) if query is not None else (None, None)
        pipeline = query_pipeline(query)
        if pipeline is not None:
            roles = pipeline_roles(pipeline, self.all)
        else:
            roles = output_roles(statement, engine) if isinstance(statement, str) and isinstance(engine, str) else {}
        # 질의가 집계로 만든 값은 몇 가지 정수를 반복해도 묶음이 아니다(날마다 비슷한 응답 건수).
        # 뜻이 적힌 숫자 코드(0·1)도 이름이다.
        ordinal = tuple(column for column in self.values if meanings.get(column, {}).get("kind") in {CYCLE, CODE}
                        or (measure in self.values and column != measure and roles.get(column) != "VALUE" and _ordinal(rows, column)))
        numbers = tuple(column for column in self.values if column not in ordinal and column not in self.keys)
        # 묶은 값을 빼면 그릴 숫자가 없는 결과(값 목록)는 그대로 둔다. 계획이 주 숫자로 선언한 컬럼은 빼지 않는다.
        self.grouped = tuple(column for column in numbers if roles.get(column) == "GROUPED" and column != measure)
        if len(self.grouped) == len(numbers):
            self.grouped = ()
        self.numeric = tuple(column for column in numbers if column not in self.grouped)
        # 1:1 짝에서는 키가 아닌 것, 묶은 숫자가 아닌 것(이름)을 먼저 남긴다.
        candidates = sorted((column for column in self.all if column not in self.numeric and column != self.time),
                            key=lambda column: (column in self.keys, column in self.grouped))
        self.categories = tuple(column for column in self.all if column in candidates)
        kept: list[str] = []
        for column in candidates:
            if not any(self.same(column, other) for other in (*kept, *((self.time,) if self.time else ()))):
                kept.append(column)
        self.dimensions = tuple(column for column in self.all if column in kept)

    def distinct(self, column: str) -> int:
        return len({repr(row.get(column)) for row in self.rows})

    def repeats(self, column: str) -> bool:
        """한 값이 여러 행에 나오는지(계열로 나눌 것이 있는지)."""
        return self.distinct(column) < len(self.rows)

    def same(self, left: str, right: str) -> bool:
        """두 컬럼이 행마다 1:1로 짝지어지는지(한쪽 값이 다른 쪽 값을 정하고 그 반대도). 행이 하나뿐이면 늘 1:1이다: 가를 근거가
        없고 나눌 것도 없으니 같은 항목의 다른 이름으로 보고(키가 아닌 이름을 축으로) 계열로 쓰지 않는다."""
        if left == right:
            return True
        if len(self.rows) < 2:
            return True
        forward: dict[str, str] = {}
        backward: dict[str, str] = {}
        for row in self.rows:
            a, b = repr(row.get(left)), repr(row.get(right))
            if forward.setdefault(a, b) != b or backward.setdefault(b, a) != a:
                return False
        return True


MAX_TITLE_MEASURES = 3
# 한 축에 함께 그릴 때 답인 숫자보다 이 배수 넘게 큰 값은 답을 바닥에 깔아 읽을 수 없게 한다(축 높이의 5% 미만).
SHARED_AXIS_RATIO = 20


def _measures_title(names: Sequence[str], korean: bool) -> str:
    """측정값 이름 여럿을 제목 하나로. 뒤쪽 단어가 같으면 한 번만 쓴다("9월 출고 건수"·"10월 출고 건수" → "9월·10월 출고 건수").
    MAX_TITLE_MEASURES개를 넘으면 앞의 것과 나머지 개수만."""
    names = list(dict.fromkeys(name.strip() for name in names if name.strip()))
    if len(names) <= 1:
        return names[0] if names else ""
    shown, rest = names[:MAX_TITLE_MEASURES], len(names) - MAX_TITLE_MEASURES
    words = [name.split() for name in shown]
    common = 0
    while common < min(len(item) for item in words) - 1 and len({tuple(item[len(item) - common - 1:]) for item in words}) == 1:
        common += 1
    if common:
        heads = [" ".join(item[:len(item) - common]) for item in words]
        text = ("·" if korean else " and ").join(heads) + " " + " ".join(words[0][len(words[0]) - common:])
    else:
        text = ("·" if korean else " and ").join(shown)
    if rest > 0:
        text += f" 외 {rest}개" if korean else f" and {rest} more"
    return text


class _Unavailable(Exception):
    def __init__(self, korean: str, english: str) -> None:
        super().__init__(english)
        self.korean = korean
        self.english = english


class _Builder:
    def __init__(self, result: AnalysisResult, columns: _Columns, labels: Mapping[str, str], units: Mapping[str, str], korean: bool,
                 meanings: Mapping[str, Mapping[str, str]] | None = None) -> None:
        self.result = result
        # 결과 컬럼의 의미: 차트 행 순서(chart_rows)가 시간 순으로 지킬 컬럼과, 화면이 쓰는 fieldMeanings.
        self.meanings = dict(meanings or {})
        self.columns = columns
        self.labels = {column: labels.get(column, column) for column in result.columns}
        self.units = {column: unit for column, unit in units.items() if column in result.columns and unit}
        self.korean = korean

    # --- 요청된 것 ---------------------------------------------------------------
    def requested(self, request: Mapping[str, Any]) -> ChartSpec:
        try:
            spec = self._requested(request)
        except _Unavailable as reason:
            return self._spec("table", self._title_for("table", None, (), None, request), unavailable=reason.korean if self.korean else reason.english)
        looks = _unsupported_looks(request, spec.kind, self.korean)
        return dataclasses.replace(spec, unsupported_looks=looks) if looks else spec

    def chosen(self, choice: Mapping[str, Any]) -> ChartSpec | None:
        """모델이 고른 차트를 그릴 수 있고 결과에 맞으면 그 ChartSpec, 아니면 None(결과 모양 규칙으로)."""
        try:
            spec = self._requested(choice)
        except _Unavailable:
            return None
        if spec.kind == "table" or self._fits(spec):
            looks = _unsupported_looks(choice, spec.kind, self.korean)
            return dataclasses.replace(spec, unsupported_looks=looks) if looks else spec
        return None

    def _fits(self, spec: ChartSpec) -> bool:
        """모델의 선택이 실제 결과에 맞는지: 결과를 보기 전에 고른 것이라 행 수·값을 여기서 대조한다.
        항목 하나뿐인 범주 차트는 나눌 것이 없고(값 카드가 맞다), 파이는 음수 없이 조각이 적어야 하며, 선·영역은 시간이나 순서 있는
        축(시간, 주기, 숫자)이어야 한다. 그 밖의 종류별 조건(필드·모양)은 ``_requested``가 이미 확인한다."""
        x = spec.x_field
        if spec.kind in CATEGORY_KINDS and x and self.columns.distinct(x) <= 1:
            return False
        if spec.kind == "pie":
            values = [row.get(field) for row in self.result.rows for field in spec.y_fields]
            if (x and self.columns.distinct(x) > MAX_PIE_SLICES) or any(_is_number(value) and value < 0 for value in values):
                return False
        if spec.kind in {"line", "area"} and x and x != self.columns.time and self.meanings.get(x, {}).get("kind") != CYCLE and x not in self.columns.values:
            return False
        return True

    def _requested(self, request: Mapping[str, Any]) -> ChartSpec:
        kind, alias_options, name = self._kind(request.get("type"))
        x = self._field(request.get("x"))
        y = tuple(self._field(item) for item in request.get("y", ()) if isinstance(item, str) and item.strip()) if isinstance(request.get("y"), list) else ()
        series = self._field(request.get("series"))
        size = self._field(request.get("size"))
        hierarchy = tuple(self._field(item) for item in request.get("hierarchy", ()) if isinstance(item, str)) if isinstance(request.get("hierarchy"), list) else ()
        if kind is None:
            # 디자인이나 필드만 요청했다: 자동 종류에 사용자가 말한 것을 더한다.
            kind = self.automatic().kind
            if kind == "table" and (x or y):
                kind = "bar"
        options = _options({**alias_options, **request}, kind)
        if kind != "table" and not self.result.rows:
            raise _Unavailable("결과에 행이 없어 차트를 그릴 수 없습니다.", "The result has no rows to chart.")
        if kind == "table":
            return self._spec("table", self._title_for("table", None, (), None, request), options=options)
        if kind in {"bar", "line", "area"}:
            x = x or self.columns.time or (self.columns.dimensions[0] if self.columns.dimensions else None)
            if x is None:
                raise self._shape(kind)
            series = series or self._second_category(x, exclude=set(y))
            y = y or self._numbers(exclude={x}, limit=1 if series else MAX_LINES, shared=True)
            if not y:
                raise self._shape(kind)
            self._require_numbers(y, kind)
            if options.get("percent") and any(_is_number(row.get(field)) and row[field] < 0 for row in self.result.rows for field in y):
                # 음수의 몫(%)은 정해진 표시 규칙이 없다: 부호를 지우지 않고 그리지 않는다. 일반 누적은 그대로.
                raise _Unavailable("음수 값이 있어 100% 누적 차트로 그릴 수 없습니다.", "The values include negatives, so they cannot be drawn as a 100% stacked chart.")
            return self._spec(kind, self._title_for(kind, x, y, series, request), x=x, y=y, series=series,
                              options=self._with_second_axis(y, series, options))
        if kind == "combo":
            return self._combo(x, y, request, options)
        if kind == "pareto":
            return self._pareto(x, y, request, options)
        if kind == "waterfall":
            return self._waterfall(x, y, request, options)
        if kind == "pie":
            x = x or (self.columns.categories[0] if len(self.columns.categories) == 1 else None)
            y = y[:1] or self._numbers(exclude={x}, limit=1)
            if x is None or not y or x in self.columns.numeric:
                raise self._shape(kind)
            self._require_numbers(y, kind)
            return self._spec(kind, self._title_for(kind, x, y, None, request), x=x, y=y, options=options)
        if kind == "scatter":
            numbers = [column for column in self.columns.numeric]
            if len(numbers) < 2:
                # 값이 하나면 묶은 숫자(가격별 판매량의 가격)가 가로축이다.
                numbers = [*self.columns.grouped, *numbers]
            x = x or (numbers[0] if numbers else None)
            y = y[:1] or tuple(sorted((column for column in numbers if column != x), key=lambda column: column != self.columns.measure))[:1]
            if name == "bubble" and size is None:
                size = next((column for column in numbers if column not in {x, *y}), None)
                if size is None:
                    raise self._shape("bubble")
            if x is None or not y:
                raise self._shape(kind)
            self._require_numbers((x, *y, *((size,) if size else ())), kind)
            series = series or next((column for column in self.columns.categories if column not in {x, *y, size}), None)
            return self._spec(kind, self._title_for(kind, x, y, None, request), x=x, y=y, series=series, size=size, options=options)
        if kind == "heatmap":
            # 축 둘과 값 하나를 역할로 읽는다. heatmap의 두 번째 축은 흔히 "y"로 부르므로(대부분의 차트
            # 라이브러리처럼), 숫자가 아닌 이름 댄 필드는 어디에 놓였든 축이다.
            named = list(dict.fromkeys(field for field in (x, series, *y) if field))
            value = next((field for field in (*y, *named) if field in self.columns.numeric), None)
            axes = [field for field in named if field != value]
            categories = [column for column in (*self.columns.categories, *((self.columns.time,) if self.columns.time else ()))
                          if column not in axes and column != value]
            axes += categories[: max(0, 2 - len(axes))]
            value = value or next(iter(self._numbers(exclude=set(axes), limit=1)), None)
            if len(axes) != 2 or value is None:
                raise self._shape(kind)
            x, series, y = axes[0], axes[1], (value,)
            self._require_numbers(y, kind)
            return self._spec(kind, self._title_for(kind, x, y, series, request), x=x, y=y, series=series, options=options)
        if kind in {"treemap", "sunburst", "tree"}:
            # 트리맵은 범주 1단계로도 뜻이 있다(항목 크기를 면적으로). 선버스트·트리는 계층이 있어야 한다(1단계면 도넛·가지 없는 별).
            hierarchy = hierarchy or self.columns.categories
            y = y[:1] or self._numbers(exclude=set(hierarchy), limit=1)
            if len(hierarchy) < (1 if kind == "treemap" else 2) or not y or any(level in self.columns.numeric for level in hierarchy):
                raise self._shape(kind)
            # 트리맵·선버스트는 값을 면적·각도로 그린다: 음수나 빈 값은 그릴 수 없다(깔때기·파레토와 같음). 트리는 값을 크기로 쓰지 않는다.
            if kind == "tree":
                self._require_numbers(y, kind)
            else:
                self._require_amounts(y, kind)
            title = self._title_for(kind, hierarchy[0], y, hierarchy[1] if len(hierarchy) > 1 else None, request)
            return self._spec(kind, title, y=y, hierarchy=hierarchy, options=options)
        if kind == "funnel":
            x = x or (self.columns.categories[0] if len(self.columns.categories) == 1 else None)
            y = y[:1] or self._numbers(exclude={x}, limit=1)
            if x is None or not y or x in self.columns.numeric:
                raise self._shape(kind)
            self._require_amounts(y, kind)
            self._require_unique((x,), kind)
            return self._spec(kind, self._title_for(kind, x, y, None, request), x=x, y=y, options=options)
        if kind == "histogram":
            return self._histogram(x, y, request, options)
        if kind == "sankey":
            return self._sankey(x, series, y, request, options)
        if kind == "gauge":
            return self._gauge(y, request, options)
        if kind == "radar":
            return self._radar(x, series, y, request, options)
        if kind == "boxplot":
            return self._boxplot(x, y, request, options)
        # metric
        y = y[:1] or self._numbers(exclude=set(), limit=1)
        if len(self.result.rows) != 1 or not y:
            raise self._shape("metric")
        self._require_numbers(y, kind)
        return self._spec("metric", self._title_for("metric", None, y, None, request), y=y, options=options)

    def _combo(self, x: str | None, y: Sequence[str], request: Mapping[str, Any], options: dict[str, Any]) -> ChartSpec:
        x = x or self.columns.time or (self.columns.dimensions[0] if self.columns.dimensions else None)
        y = tuple(y[:MAX_LINES]) or self._numbers(exclude={x}, limit=MAX_LINES)
        if x is None or len(y) < 2:
            raise self._shape("combo")
        self._require_numbers(y, "combo")
        # 범주(시간)당 한 행: 같은 범주의 두 번째 행을 버리거나 임의로 더하지 않는다.
        self._require_unique((x,), "combo")
        named = request.get("lines")
        lines = tuple(field for field in named if isinstance(field, str) and field in y) if isinstance(named, list) else ()
        # 선으로 그릴 측정값: 요청한 것(측정값 안에서), 없으면 첫 측정값 밖 전부. 막대가 하나는 남아야 콤보다.
        if not lines or len(set(lines)) >= len(y):
            lines = tuple(y[1:])
        return self._spec("combo", self._title_for("combo", x, y, None, request), x=x, y=y, lines=tuple(dict.fromkeys(lines)),
                          options=self._with_second_axis(y, None, options))

    def _pareto(self, x: str | None, y: Sequence[str], request: Mapping[str, Any], options: dict[str, Any]) -> ChartSpec:
        x = x or (self.columns.categories[0] if len(self.columns.categories) == 1 else None)
        y = y[:1] or self._numbers(exclude={x}, limit=1)
        if x is None or not y or x in self.columns.numeric:
            raise self._shape("pareto")
        self._require_amounts(y, "pareto")
        self._require_unique((x,), "pareto")
        return self._spec("pareto", self._title_for("pareto", x, y, None, request), x=x, y=y, options=options)

    def _waterfall(self, x: str | None, y: Sequence[str], request: Mapping[str, Any], options: dict[str, Any]) -> ChartSpec:
        x = x or (self.columns.categories[0] if len(self.columns.categories) == 1 else self.columns.time)
        y = y[:1] or self._numbers(exclude={x}, limit=1)
        if x is None or not y:
            raise self._shape("waterfall")
        self._require_numbers(y, "waterfall")
        if any(not _is_number(row.get(y[0])) for row in self.result.rows):
            name = self.labels.get(y[0], y[0])
            raise _Unavailable(f"'{name}'에 비어 있는 값이 있어 폭포 차트의 누적을 계산할 수 없습니다.",
                               f"'{name}' has empty values, so a waterfall chart cannot add them up.")
        self._require_unique((x,), "waterfall")
        return self._spec("waterfall", self._title_for("waterfall", x, y, None, request), x=x, y=y, options=options)

    def _histogram(self, x: str | None, y: Sequence[str], request: Mapping[str, Any], options: dict[str, Any]) -> ChartSpec:
        categories = self.columns.categories
        x = x or self.columns.time or (categories[0] if len(categories) == 1 else None)
        if x is None and not categories and self.columns.numeric:
            x = self.columns.numeric[0]  # 각 구간의 시작 같은 숫자 구간 컬럼.
        counts = self._numbers(exclude={x}, limit=2)
        if not y and len(counts) != 1:
            raise self._shape("histogram")  # 어느 숫자가 개수인지는 이 모듈이 추측할 일이 아니다.
        y = y[:1] or counts
        if x is None or not y:
            raise self._shape("histogram")
        self._require_amounts(y, "histogram")
        self._require_unique((x,), "histogram")
        return self._spec("histogram", self._title_for("histogram", x, y, None, request), x=x, y=y, options=options)

    def _sankey(self, x: str | None, target: str | None, y: Sequence[str], request: Mapping[str, Any], options: dict[str, Any]) -> ChartSpec:
        categories = self.columns.categories
        x = x or (categories[0] if categories else None)
        target = target or next((column for column in categories if column != x), None)
        y = y[:1] or self._numbers(exclude={x, target}, limit=1)
        if x is None or target is None or not y:
            raise self._shape("sankey")
        self._require_amounts(y, "sankey")
        self._require_unique((x, target), "sankey")
        edges = [(row.get(x), row.get(target)) for row in self.result.rows]
        if any(start is None or end is None for start, end in edges):
            raise self._shape("sankey")
        if _loops([(str(start), str(end)) for start, end in edges]):
            raise _Unavailable("흐름이 다시 앞 단계로 돌아가는 경로가 있어 생키 차트로 그릴 수 없습니다.",
                               "The flows loop back to an earlier step, so they cannot be drawn as a Sankey chart.")
        return self._spec("sankey", self._title_for("sankey", x, y, target, request), x=x, y=y, series=target, options=options)

    def _gauge(self, y: Sequence[str], request: Mapping[str, Any], options: dict[str, Any]) -> ChartSpec:
        # 목표는 사용자에게서만 온다. 결과의 다른 숫자는 목표가 아니다.
        y = y[:2] or self._numbers(exclude=set(), limit=1)
        if len(self.result.rows) != 1 or not y:
            raise self._shape("gauge")
        self._require_amounts(y, "gauge")
        # 게이지의 끝은 사용자가 말한 목표나 비율의 100%다. 그 밖의 값(시간, 금액, 건수)에는 정해진 끝이 없어서
        # 임의로 고른 끝은 값이 얼마나 찼는지를 지어낸다(19.41시간이 0~20 중 97%로 보였다).
        if len(y) < 2 and not (scale_of(self.meanings, y[0]) or self.units.get(y[0]) == "%"):
            name = self.labels.get(y[0], y[0])
            raise _Unavailable(f"'{name}'에는 게이지의 끝이 될 목표나 비율 척도가 없어 게이지로 그릴 수 없습니다. 목표 값을 함께 말하면 그 목표까지로 그립니다.",
                               f"'{name}' has no target or percentage scale to end a gauge at, so it cannot be drawn as a gauge. "
                               "Name a target to draw it up to that target.")
        return self._spec("gauge", self._title_for("gauge", None, y, None, request), y=y, options=options)

    def _radar(self, x: str | None, metric: str | None, y: Sequence[str], request: Mapping[str, Any], options: dict[str, Any]) -> ChartSpec:
        categories = self.columns.categories
        numbers = y or self._numbers(exclude={x, metric}, limit=MAX_RADAR_AXES + 1)
        if metric is None and len(numbers) >= MIN_RADAR_AXES:
            x = x or (categories[0] if categories else None)
            if len(numbers) > MAX_RADAR_AXES or len(self.result.rows) > (MAX_GROUPED_SERIES if x else 1):
                raise self._shape("radar")
            self._require_numbers(numbers, "radar")
            if x:
                self._require_unique((x,), "radar")
            return self._spec("radar", self._title_for("radar", x, numbers, None, request), x=x, y=numbers, options=options)
        others = [column for column in categories if column not in {x, metric}]
        if metric is None and others:
            metric, others = others[-1], others[:-1]
        elif metric is None:
            metric, x = x, None  # 주어진 범주 하나는 모양이 아니라 축이다.
        x = x or (others[0] if others else None)
        value = numbers[:1]
        if metric is None or not value or not MIN_RADAR_AXES <= self.columns.distinct(metric) <= MAX_RADAR_AXES:
            raise self._shape("radar")
        if x and self.columns.distinct(x) > MAX_GROUPED_SERIES:
            raise self._shape("radar")
        self._require_numbers(value, "radar")
        self._require_unique((x, metric) if x else (metric,), "radar")
        return self._spec("radar", self._title_for("radar", x, value, metric, request), x=x, y=value, series=metric, options=options)

    def _boxplot(self, x: str | None, y: Sequence[str], request: Mapping[str, Any], options: dict[str, Any]) -> ChartSpec:
        x = x or self.columns.time or (self.columns.categories[0] if self.columns.categories else None)
        y = y or self._numbers(exclude={x}, limit=BOXPLOT_MEASURES + 1)
        if len(y) != BOXPLOT_MEASURES:
            raise self._shape("boxplot")
        self._require_numbers(y, "boxplot")
        if x:
            self._require_unique((x,), "boxplot")
        elif len(self.result.rows) != 1:
            raise self._shape("boxplot")
        for row in self.result.rows:
            values = [row.get(column) for column in y]
            if not all(_is_number(value) for value in values) or values != sorted(values):
                raise _Unavailable("최솟값, 1사분위수, 중앙값, 3사분위수, 최댓값이 이 순서로 커지지 않는 행이 있어 상자 그림을 그릴 수 없습니다.",
                                   "A row's minimum, quartiles, median and maximum do not rise in that order, so no box plot can be drawn.")
        return self._spec("boxplot", self._title_for("boxplot", x, y, None, request), x=x, y=y, options=options)

    def _kind(self, value: Any) -> tuple[str | None, dict[str, Any], str | None]:
        """(종류, 이름이 뜻하는 옵션, 요청한 이름)."""
        requested = _kind_name(value)
        if not requested:
            return None, {}, None
        name, options = _ALIASES.get(requested, (requested, {}))
        if name in LATER_KINDS:
            korean, english, _ = LATER_KINDS[name]
            raise _Unavailable(f"{korean} 차트는 아직 지원하지 않습니다.", f"{english} charts are not supported yet.")
        if name not in SUPPORTED_KINDS:
            raise _Unavailable(f"'{value.strip()[:40]}' 차트는 지원하지 않습니다.", f"'{value.strip()[:40]}' charts are not supported.")
        return name, dict(options), requested

    def _field(self, value: Any) -> str | None:
        # 구조화된 답은 사용자가 지정하지 않은 항목에 ""를 줄 수 있다.
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if not isinstance(value, str) or value not in self.result.columns:
            name = str(value)[:40]
            raise _Unavailable(f"요청한 항목 '{name}'이(가) 결과에 없습니다.", f"The requested field '{name}' is not in the result.")
        return value

    def _require_numbers(self, fields: Sequence[str], kind: str) -> None:
        # 값 자체로 본다. 자동 역할에서 범주로 읽힌 필드도 이름을 대면 여전히 숫자다.
        for column in fields:
            if column not in self.columns.values:
                name = self.labels.get(column, column)
                raise _Unavailable(f"'{name}'은(는) 숫자가 아니어서 {_kind_word(kind, True)}에 쓸 수 없습니다.",
                                   f"'{name}' is not a number, so it cannot be used in a {_kind_word(kind, False)}.")

    def _require_amounts(self, fields: Sequence[str], kind: str) -> None:
        """크기를 뜻하는 숫자: 모든 행에 있고 음수가 없다."""
        self._require_numbers(fields, kind)
        for column in fields:
            if any(not _is_number(row.get(column)) or row[column] < 0 for row in self.result.rows):
                name = self.labels.get(column, column)
                raise _Unavailable(f"'{name}'에 비어 있거나 음수인 값이 있어 {_kind_word(kind, True)}에 쓸 수 없습니다.",
                                   f"'{name}' has empty or negative values, so it cannot be used in a {_kind_word(kind, False)}.")

    def _require_unique(self, fields: Sequence[str], kind: str) -> None:
        """키당 한 행: 이 모듈은 행을 더하지 않으며, 뒤 행이 앞 행을 가리면 안 된다."""
        keys = [tuple(repr(row.get(column)) for column in fields) for row in self.result.rows]
        if len(set(keys)) != len(keys):
            names = "·".join(self.labels.get(column, column) for column in fields)
            raise _Unavailable(f"{_kind_word(kind, True)}에는 '{names}'별로 한 행씩 필요한데 같은 값의 행이 여러 개입니다.",
                               f"A {_kind_word(kind, False)} needs one row per '{names}', but some values repeat.")

    def _shape(self, kind: str) -> _Unavailable:
        needs = {
            "bar": ("범주 또는 시간 1개와 숫자", "a category or time field and a number"),
            "line": ("범주 또는 시간 1개와 숫자", "a category or time field and a number"),
            "area": ("범주 또는 시간 1개와 숫자", "a category or time field and a number"),
            "pie": ("범주 1개와 숫자 1개", "one category and one number"),
            "scatter": ("숫자 2개", "two numbers"),
            "bubble": ("숫자 3개", "three numbers"),
            "heatmap": ("범주 2개와 숫자 1개", "two categories and one number"),
            "treemap": ("범주 1개 이상과 숫자 1개", "one or more category levels and one number"),
            "sunburst": ("2단계 이상의 범주와 숫자 1개", "two or more category levels and one number"),
            "tree": ("2단계 이상의 범주와 숫자 1개", "two or more category levels and one number"),
            "funnel": ("단계 범주 1개와 숫자 1개", "one stage category and one number"),
            "histogram": ("구간과 개수", "a bin and its count"),
            "sankey": ("출발 범주, 도착 범주와 숫자 1개", "a source category, a target category and one number"),
            "gauge": ("값이 하나인 결과", "a result with a single value"),
            "radar": (f"축이 될 지표 {MIN_RADAR_AXES}~{MAX_RADAR_AXES}개와 비교 대상 {MAX_GROUPED_SERIES}개 이하",
                      f"{MIN_RADAR_AXES} to {MAX_RADAR_AXES} measures as axes and at most {MAX_GROUPED_SERIES} compared items"),
            "boxplot": ("최솟값·1사분위수·중앙값·3사분위수·최댓값 숫자 5개", "five numbers: minimum, first quartile, median, third quartile and maximum"),
            "metric": ("값이 하나인 결과", "a result with a single value"),
            "combo": ("범주 또는 시간 1개와 숫자 2개 이상", "a category or time field and two or more numbers"),
            "pareto": ("범주 1개와 숫자 1개", "one category and one number"),
            "waterfall": ("단계 범주 1개와 증감 숫자 1개", "one step category and one change number"),
        }[kind]
        return _Unavailable(f"{_kind_word(kind, True)}에는 {needs[0]}가 필요한데 결과에 없습니다.",
                            f"A {_kind_word(kind, False)} needs {needs[1]}, which the result does not have.")

    # --- 자동 ------------------------------------------------------------------
    def automatic(self) -> ChartSpec:
        columns = self.columns
        rows = self.result.rows
        if not rows or not columns.all:
            return self._spec("table", self._title_for("table", None, (), None, {}))
        if len(rows) == 1 and len(columns.numeric) == 1 and not columns.dimensions:
            return self._spec("metric", self._title_for("metric", None, columns.numeric, None, {}), y=columns.numeric)
        if len(rows) == 1 and len(columns.numeric) > 1 and not columns.dimensions and columns.time is None:
            # 한 행에 숫자가 여럿(반품률과 그 분자·분모 등): 점 하나의 산점도는 읽을 것이 없다. 계획의 주 숫자를 값 카드로.
            y = (columns.measure,) if columns.measure in columns.numeric else columns.numeric[:1]
            return self._spec("metric", self._title_for("metric", None, y, None, {}), y=y)
        if len(rows) == 1 and len(columns.numeric) == 1 and columns.time is None:
            # 항목 하나의 값(앞에서 찾은 캠프 하나의 출고 건수 등): 막대 하나는 나눌 것이 없어 값 카드로, 제목에 그 항목 이름을 붙인다.
            names = " ".join(str(rows[0].get(column)) for column in columns.dimensions if rows[0].get(column) not in (None, ""))
            title = self._title_for("metric", None, columns.numeric, None, {})
            return self._spec("metric", f"{names} {title}".strip() if names else title, y=columns.numeric)
        if columns.time and columns.numeric:
            # 값이 하나뿐인 범주는 나눌 것이 없어 계열이 아니다(한 행 결과의 이름표).
            series = columns.dimensions[0] if len(columns.dimensions) == 1 and 1 < columns.distinct(columns.dimensions[0]) <= MAX_GROUPED_SERIES else None
            if len(columns.dimensions) <= (1 if series else 0) or (len(columns.dimensions) == 1 and columns.distinct(columns.dimensions[0]) <= 1):
                y = self._numbers(exclude=set(), limit=1 if series else MAX_LINES, shared=True)
                return self._spec("line", self._title_for("line", columns.time, y, series, {}), x=columns.time, y=y, series=series)
        if not columns.dimensions and len(columns.numeric) >= 2 and columns.time is None:
            pair = self._numbers(exclude=set(), limit=2)
            x, y = pair[0], pair[1:]
            return self._spec("scatter", self._title_for("scatter", x, y, None, {}), x=x, y=y)
        if len(columns.dimensions) == 1 and columns.numeric and columns.time is None:
            x = columns.dimensions[0]
            y = self._numbers(exclude=set(), limit=MAX_LINES, shared=True)
            options = {"orientation": "horizontal"} if self._long_or_many(x) else {}
            return self._spec("bar", self._title_for("bar", x, y, None, {}), x=x, y=y, options=options)
        if len(columns.dimensions) == 2 and columns.numeric and columns.time is None:
            x, other = columns.dimensions
            y = self._numbers(exclude=set(), limit=1)
            if columns.distinct(other) <= 1:
                # 둘째 범주의 값이 하나뿐이면(한 행 결과의 캠프 ID 등) 계열로 나눌 것이 없다: x만의 막대.
                values = self._numbers(exclude=set(), limit=MAX_LINES, shared=True)
                return self._spec("bar", self._title_for("bar", x, values, None, {}), x=x, y=values)
            if columns.distinct(other) <= MAX_GROUPED_SERIES:
                return self._spec("bar", self._title_for("bar", x, y, other, {}), x=x, y=y, series=other)
            return self._spec("heatmap", self._title_for("heatmap", x, y, other, {}), x=x, y=y, series=other)
        return self._spec("table", self._title_for("table", None, (), None, {}))

    def _second_category(self, x: str, exclude: Sequence[str] | set[str] = ()) -> str | None:
        """사용자가 이름 대지 않은 계열: x와 1:1인 범주(같은 항목의 다른 이름)와 값이 하나뿐인 범주(나눌 것이 없다: 한 행 결과의
        캠프 ID 등)를 뺀 나머지 범주가 하나일 때만."""
        others = [column for column in self.columns.dimensions
                  if not self.columns.same(column, x) and column not in exclude and self.columns.distinct(column) > 1]
        return others[0] if len(others) == 1 else None

    def _with_second_axis(self, y: Sequence[str], series: str | None, options: dict[str, Any]) -> dict[str, Any]:
        """값이 둘이고 크기가 ``SHARED_AXIS_RATIO``배 넘게 다르면 둘째 값을 오른쪽 축에 그린다(광고비 옆의 클릭 수가 바닥에 붙지 않게).
        사용자가 이름 댄 값은 ``_readable``처럼 뺄 수 없으므로 축을 나눈다. 사용자가 보조 축을 정했거나, 계열로 나눴거나, 누적·가로
        막대이거나(값 축을 함께 써야 한다), 값이 셋 이상이면(어느 값을 어느 축에 둘지 정할 근거가 없다) 그대로 둔다."""
        if len(y) != 2 or series or "secondaryAxis" in options or options.get("stack") or options.get("orientation") == "horizontal":
            return options
        tops = [max((abs(row[column]) for row in self.result.rows if _is_number(row.get(column))), default=0) for column in y]
        if min(tops) <= 0 or max(tops) <= min(tops) * SHARED_AXIS_RATIO:
            return options
        return {**options, "secondaryAxis": True}

    def _readable(self, fields: Sequence[str]) -> tuple[str, ...]:
        """AIDA가 고른 축 값에서, 계획이 답으로 선언한 숫자를 읽을 수 없게 만드는 큰 값(평균 점수 옆의 응답 건수)을 뺀다.
        뺀 값은 표에 남는다. 사용자가 이름 댄 값에는 쓰지 않는다."""
        measure = self.columns.measure
        if measure not in fields:
            return tuple(fields)

        def top(column: str) -> float:
            return max((abs(row[column]) for row in self.result.rows if _is_number(row.get(column))), default=0)

        limit = top(measure) * SHARED_AXIS_RATIO
        return tuple(column for column in fields if column == measure or not limit or top(column) <= limit)

    def _numbers(self, exclude: set[Any], limit: int, shared: bool = False) -> tuple[str, ...]:
        """AIDA가 고르는 숫자 값(결과 순서, 최대 ``limit``개). 계획의 주 숫자는 결과 순서가 뒤여도 자리를 먼저 받는다.
        ``shared``(한 축에 함께 그림)면 개수를 자르기 전에 ``_readable``을 적용해, 빠질 값이 자리를 차지하지 않게 한다."""
        found: Sequence[str] = [column for column in self.columns.numeric if column not in exclude]
        if shared:
            found = self._readable(found)
        kept = sorted(found, key=lambda column: column != self.columns.measure)[:limit]
        return tuple(column for column in found if column in kept)

    def _long_or_many(self, column: str) -> bool:
        values = [str(row.get(column, "")) for row in self.result.rows]
        return len(values) > MANY_BARS or any(len(value) > LONG_LABEL for value in values)

    # --- 조립 -------------------------------------------------------------------
    def _title_for(self, kind: str, x: str | None, y: Sequence[str], series: str | None, request: Mapping[str, Any]) -> str:
        title = request.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()[:120]
        label = self.labels.get
        measure = label(y[0], y[0]) if y else None
        if kind == "table":
            return self._table_title()
        if measure is None:
            return "분석 결과" if self.korean else "Analysis result"
        if kind in {"metric", "gauge"}:
            return measure
        if kind == "boxplot":
            if x:
                return f"{label(x, x)}별 분포" if self.korean else f"Distribution by {label(x, x)}"
            return "분포" if self.korean else "Distribution"
        if kind == "radar" and len(y) > 1:
            if x:
                return f"{label(x, x)}별 지표 비교" if self.korean else f"Measures by {label(x, x)}"
            return "지표 비교" if self.korean else "Measures"
        if kind == "scatter" and x:
            return f"{label(x, x)} 대비 {measure}" if self.korean else f"{measure} vs {label(x, x)}"
        # 측정값이 여럿이면(9월·10월 비교, 매출과 이익) 제목이 그 모두를 말한다: 첫 측정값만 쓰면 다른 계열이 안 보인다.
        measure = _measures_title([label(item, item) for item in y], self.korean)
        if x is None:
            return measure
        by = f"{label(x, x)}·{label(series, series)}" if series else label(x, x)
        return f"{by}별 {measure}" if self.korean else f"{measure} by {by.replace('·', ' and ')}"

    def _table_title(self) -> str:
        """표의 제목: 묶음 컬럼 1~2개와 숫자가 있으면 다른 차트와 같은 "x별 y". 그렇지 않은 표(상세 목록, 값만 있는 표)는 일반
        문구이고, 대시보드는 그 문구면 질문 문장을 제목으로 쓴다(tests/fixtures/contracts/table-card-title.json)."""
        # 묶음 컬럼은 하나도 빼지 않는다. 우연한 1:1이나 key 선언만으로는 같은 대상인지 알 수 없어, 빼면 집계 기준이 제목에서
        # 사라진다(키와 이름이 함께 있으면 둘 다 적는다). 축 선택용 dimensions는 그래서 쓰지 않는다.
        groups = [column for column in self.result.columns if column in self.columns.categories or column == self.columns.time]
        if not 1 <= len(groups) <= 2 or not self.columns.numeric:
            return "분석 결과" if self.korean else "Analysis result"
        by = "·".join(self.labels.get(column, column) for column in groups)
        measure = _measures_title([self.labels.get(column, column) for column in self.columns.numeric], self.korean)
        return f"{by}별 {measure}" if self.korean else f"{measure} by {by.replace('·', ' and ')}"

    def _spec(
        self,
        kind: str,
        title: str,
        *,
        x: str | None = None,
        y: Sequence[str] = (),
        series: str | None = None,
        size: str | None = None,
        hierarchy: Sequence[str] = (),
        lines: Sequence[str] = (),
        options: Mapping[str, Any] | None = None,
        unavailable: str | None = None,
    ) -> ChartSpec:
        rows = chart_rows(self.result.rows[:MAX_CHART_ROWS], kind, x, y, series, options, self.meanings)
        return ChartSpec(
            kind=kind,
            title=title,
            columns=tuple(self.result.columns),
            rows=rows,
            x_field=x,
            y_fields=tuple(y),
            reason=unavailable or "",
            series_field=series,
            size_field=size,
            hierarchy=tuple(hierarchy),
            line_fields=tuple(lines),
            options=dict(options or {}),
            field_labels=dict(self.labels),
            units=dict(self.units),
            truncated=self.result.truncated or len(self.result.rows) > MAX_CHART_ROWS,
            unavailable_reason=unavailable,
            field_meanings={column: dict(meaning) for column, meaning in self.meanings.items()},
        )


def _options(request: Mapping[str, Any], kind: str) -> dict[str, Any]:
    """허용된 옵션만 검증해서 받는다. 그 밖(스타일, 코드)은 무시한다.
    배치 옵션(가로, 누적, 100% 누적, 도넛, 정렬, 보조 축)은 그 종류에만, 모양 옵션은 ``chart_styles.LOOK_OPTIONS``가 정한 종류에만."""
    options: dict[str, Any] = {}
    # 각 옵션은 값보다 타입을 먼저 확인하므로, 형식이 잘못된 요청은 오류가 아니라 무시된다.
    orientation, sort = request.get("orientation"), request.get("sort")
    if kind == "bar" and isinstance(orientation, str) and orientation in {"vertical", "horizontal"}:
        options["orientation"] = orientation
    if kind in {"bar", "area", "line"} and isinstance(request.get("stack"), bool):
        options["stack"] = request["stack"]
    # 100% 누적은 누적의 한 모양이다(범주마다 합을 100%로). 막대·영역에만.
    if kind in {"bar", "area"} and request.get("percent") is True:
        options["percent"] = True
        options["stack"] = True
    if kind == "pie" and isinstance(request.get("donut"), bool):
        options["donut"] = request["donut"]
    if kind == "combo" and isinstance(request.get("secondaryAxis"), bool):
        options["secondaryAxis"] = request["secondaryAxis"]
    if isinstance(sort, str) and sort in {"asc", "desc"}:
        options["sort"] = sort
    for key in LOOK_OPTIONS:
        if not look_applies(key, kind):
            continue
        value = look_value(key, request.get(key))
        if value is not None:
            options[key] = value
    return options


def _unsupported_looks(request: Mapping[str, Any], kind: str, korean: bool) -> tuple[str, ...]:
    """사용자가 요청했지만 이 차트에 쓸 수 없는 모양(화면이 "기본 모양으로 그렸다"고 알린다).
    목록에 있는 모양이 이 종류에 맞지 않는 것(예: 선 차트의 막대 두께)과, 모델이 ``unsupportedLooks``로 알린 목록 밖 모양(사용자의 말)."""
    looks = [look_name(key, korean) for key in LOOK_OPTIONS
             if look_value(key, request.get(key)) is not None and not look_applies(key, kind)]
    named = request.get("unsupportedLooks")
    if isinstance(named, list):
        looks += [item.strip()[:MAX_LOOK_CHARACTERS] for item in named if isinstance(item, str) and item.strip()][:MAX_UNSUPPORTED_LOOKS]
    return tuple(dict.fromkeys(looks))


# 막대 값이 서로 이만큼(가장 큰 값 대비 비율) 안에 모여 있으면 길이로는 차이가 안 보여 값 라벨을 켠다.
CLOSE_VALUES = 0.1


def with_close_value_labels(spec: ChartSpec) -> ChartSpec:
    """값이 거의 같은 막대(캠프별 평균 소요 시간 19.2~19.7 등)에 값 라벨을 켠다. 이번 요청·정정·저장된 모양 기본값이 값 라벨을
    정했으면 그대로 둔다(모양 층을 적용한 뒤에 부른다). 막대가 많으면(MANY_BARS 초과) 라벨이 겹쳐 켜지 않는다."""
    if spec.kind != "bar" or spec.unavailable_reason or "valueLabels" in spec.options or len(spec.y_fields) != 1 or spec.series_field:
        return spec
    values = [row.get(spec.y_fields[0]) for row in spec.rows]
    if not 2 <= len(values) <= MANY_BARS or not all(_is_number(value) for value in values):
        return spec
    low, high = min(values), max(values)
    if low <= 0 or (high - low) / high >= CLOSE_VALUES:
        return spec
    return dataclasses.replace(spec, options={**spec.options, "valueLabels": True})


def apply_style_layers(spec: ChartSpec, *layers: Mapping[str, Mapping[str, Any]]) -> tuple[ChartSpec, dict[str, Any]]:
    """기본값 층을 앞의 것부터 적용한다: 앞 층이 채운 옵션은 뒤 층이 바꾸지 않는다(이번 차트가 정한 옵션은 어느 층도 바꾸지 않는다).
    정정 답은 (이번 정정 값, 저장된 기본값) 순서로 준다. (새 spec, 층들이 채운 옵션)."""
    applied: dict[str, Any] = {}
    for layer in layers:
        spec, filled = apply_style_defaults(spec, layer)
        applied.update(filled)
    return spec, applied


def apply_style_defaults(spec: ChartSpec, defaults: Mapping[str, Mapping[str, Any]]) -> tuple[ChartSpec, dict[str, Any]]:
    """프로젝트 차트 모양 기본값(chart_styles)을 이번 차트가 정하지 않은 옵션에만 채운다. 그 종류에 맞는 옵션만 받는다(``_options``와
    같은 검사: 막대 두께는 막대에만). 표·그릴 수 없는 차트에는 쓰지 않는다. (새 spec, 실제로 채운 옵션)."""
    if spec.kind == "table" or spec.unavailable_reason:
        return spec, {}
    current = dict(spec.options)
    fillable = {key: value for key, value in defaults_for(spec.kind, defaults).items() if key not in current}
    applied = _options(fillable, spec.kind)
    if not applied:
        return spec, {}
    return dataclasses.replace(spec, options={**current, **applied}), applied


def _loops(edges: Sequence[tuple[str, str]]) -> bool:
    """방향 있는 간선에 순환이 있는지: 들어오는 간선이 없는 노드를 없어질 때까지 뺀다."""
    remaining = list(edges)
    while remaining:
        targets = {end for _, end in remaining}
        following = [edge for edge in remaining if edge[0] in targets]
        if len(following) == len(remaining):
            return True
        remaining = following
    return False


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# 정수 컬럼을 순서 있는 범주로 읽는 최대 고유값 수(한 해의 주: 53).
MAX_ORDINAL_VALUES = 60


def _ordinal(rows: Sequence[Mapping[str, Any]], column: str) -> bool:
    """고유값이 적고 각각 여러 행에 반복되는 정수(행을 묶는 키)."""
    values = [row.get(column) for row in rows if row.get(column) is not None]
    whole = all((isinstance(value, int) and not isinstance(value, bool)) or (isinstance(value, float) and value.is_integer()) for value in values)
    distinct = len(set(values))
    return bool(values) and whole and distinct <= MAX_ORDINAL_VALUES and distinct < len(values)


def _numeric(rows: Sequence[Mapping[str, Any]], column: str) -> bool:
    values = [row.get(column) for row in rows if row.get(column) is not None]
    return bool(values) and all(_is_number(value) for value in values)


def chart_rows(rows: Sequence[Mapping[str, Any]], kind: str, x: str | None, y: Sequence[str], series: str | None,
               options: Mapping[str, Any] | None, meanings: Mapping[str, Mapping[str, str]] | None = None) -> tuple[Mapping[str, Any], ...]:
    """차트가 그리는 행의 순서(답의 차트와 대시보드 새로고침이 같이 쓴다).
    x나 series가 시간 축이면 모델이 보낸 정렬은 쓰지 않고 축 값의 타입에 맞는 시간 순서로 둔다:
    날짜·시각이나 ISO 기간 글은 시간 순, 시간·주기 의미(``meanings``, result_meanings)의 숫자(월 1~12, 시 0~23)면 숫자 순,
    시간 의미라도 해석할 수 없는 표시 글("1분기")은 다시 정렬하지 않고 결과(질의의 ORDER BY) 순서다.
    범주 순위 차트(``_RANKED_KINDS``)만 요청한 ``sort``로 첫 측정값 순위를 정한다(숫자가 없는 행은 원래 순서대로 맨 뒤).
    그 밖에는 결과 순서를 그대로 둔다."""
    ordered = tuple(rows)
    if kind == "pareto" and y:
        # 파레토는 정의상 값이 큰 순서다(누적 비율 선이 그 순서로 쌓인다). 숫자가 없는 행은 원래 순서대로 맨 뒤.
        numbered = [row for row in ordered if _is_number(row.get(y[0]))]
        return tuple(sorted(numbered, key=lambda row: row[y[0]], reverse=True)) + tuple(row for row in ordered if not _is_number(row.get(y[0])))
    sortable: list[str] = []
    timed = False
    for field in (x, series):
        if not field:
            continue
        declared = is_timed(meanings, field)
        if _time_values(ordered, field) or (declared and _number_values(ordered, field)):
            sortable.append(field)
            timed = True
        elif declared:
            timed = True
    if sortable:
        return tuple(sorted(ordered, key=lambda row: tuple(_time_key(row.get(field)) for field in sortable)))
    if timed:
        return ordered
    sort = (options or {}).get("sort")
    if sort in {"asc", "desc"} and y and kind in _RANKED_KINDS:
        numbered = [row for row in ordered if _is_number(row.get(y[0]))]
        others = [row for row in ordered if not _is_number(row.get(y[0]))]
        return tuple(sorted(numbered, key=lambda row: row[y[0]], reverse=sort == "desc")) + tuple(others)
    return ordered


def _time_values(rows: Sequence[Mapping[str, Any]], field: str) -> bool:
    """축의 값이 모두(빈 값 제외) 날짜·시각이거나 기간 글인지."""
    values = [row.get(field) for row in rows if row.get(field) is not None]
    return bool(values) and all(isinstance(value, (datetime.date, datetime.datetime))
                                or (isinstance(value, str) and _PERIOD_TEXT.match(value.strip())) for value in values)


def _number_values(rows: Sequence[Mapping[str, Any]], field: str) -> bool:
    """축의 값이 모두(빈 값 제외) 숫자인지(계획의 기간 컬럼일 때만 시간 축으로 쓴다)."""
    values = [row.get(field) for row in rows if row.get(field) is not None]
    return bool(values) and all(_is_number(value) for value in values)


def _time_key(value: Any) -> tuple[bool, float, str]:
    """시간 순서의 정렬 키. 한 축의 값은 모두 숫자이거나 모두 날짜·ISO 글이다(``chart_rows``가 확인한다).
    숫자는 숫자로, ISO 글과 날짜는 글 순서(곧 시간 순서)로 비교한다. 빈 값은 맨 뒤."""
    if value is None:
        return (True, 0.0, "")
    if _is_number(value):
        return (False, float(value), "")
    return (False, 0.0, value.isoformat() if isinstance(value, (datetime.date, datetime.datetime)) else str(value).strip())


def _kind_word(kind: str, korean: bool) -> str:
    words = {
        "bar": ("막대 차트", "bar chart"), "line": ("선 차트", "line chart"), "area": ("영역 차트", "area chart"),
        "pie": ("원형 차트", "pie chart"), "scatter": ("산점도", "scatter plot"), "bubble": ("버블 차트", "bubble chart"),
        "heatmap": ("히트맵", "heatmap"), "treemap": ("트리맵", "treemap"), "sunburst": ("선버스트 차트", "sunburst chart"),
        "metric": ("지표 카드", "metric card"), "table": ("표", "table"), "tree": ("트리 차트", "tree chart"),
        "funnel": ("깔때기 차트", "funnel chart"), "histogram": ("히스토그램", "histogram"), "sankey": ("생키 차트", "Sankey chart"),
        "gauge": ("게이지", "gauge"), "radar": ("레이더 차트", "radar chart"), "boxplot": ("상자 그림", "box plot"),
        "combo": ("콤보 차트", "combo chart"), "pareto": ("파레토 차트", "Pareto chart"), "waterfall": ("폭포 차트", "waterfall chart"),
    }
    korean_word, english_word = words.get(kind, (kind, kind))
    return korean_word if korean else english_word
