"""AnalysisResult에서 ChartSpec으로 가는 시각화 경계.

시각화 agent는 제한된 결정적 AnalysisResult만 받는다. DataSource 객체, 위치, provider,
credential, 결과 밖의 원본 행은 받지 않는다. 차트 선택은 결과의 의미와 연산 어휘로 정하므로
같은 결과 형태는 소스 형식과 상관없이 일관되게 그려진다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, TypedDict

from analysis_engine import AnalysisResult, AnalysisOperationType, AnalysisError

try:  # 패키징된 sidecar가 설치되기 전에도 소스 수준 테스트를 쓸 수 있게 한다.
    from langgraph.graph import END, StateGraph

    LANGGRAPH_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only before dependencies are installed.
    END = "__end__"
    StateGraph = None  # type: ignore[assignment,misc]
    LANGGRAPH_AVAILABLE = False


# 차트가 담는 행 수: 모델이 쓴 질의의 차트는 결과 전체(최대 MAX_ANSWER_ROWS)로 만들고,
# 이를 넘는 점은 그리지 않는다(차트가 ``truncated``로 알린다).
MAX_CHART_ROWS = 5_000
# 차트 종류. 변형은 옵션이다:
# 가로, 그룹(계열) 또는 누적 막대, donut 파이, bubble scatter(크기).
CHART_KINDS = frozenset({
    "table", "bar", "line", "area", "pie", "scatter", "heatmap", "treemap", "sunburst", "metric",
    "tree", "sankey", "funnel", "radar", "gauge", "histogram", "boxplot", "combo", "pareto", "waterfall",
})


@dataclass(frozen=True)
class ChartSpec:
    """프론트엔드를 위한 제한된, 소스 독립 렌더링 계약."""

    kind: str
    title: str
    columns: tuple[str, ...]
    rows: tuple[Mapping[str, Any], ...]
    x_field: str | None = None
    y_fields: tuple[str, ...] = ()
    reason: str = ""
    # x/y 밖의 선택적 역할: 색 계열, bubble 크기, 계층 단계(바깥 먼저).
    series_field: str | None = None
    size_field: str | None = None
    hierarchy: tuple[str, ...] = ()
    # 콤보 차트에서 선으로 그리는 측정값(y_fields의 일부, 나머지는 막대).
    line_fields: tuple[str, ...] = ()
    # 라이브러리 중립 표시 옵션: 배치(orientation, stack, percent, donut, sort, secondaryAxis)와 모양(chart_styles.LOOK_OPTIONS).
    options: Mapping[str, Any] = field(default_factory=dict)
    field_labels: Mapping[str, str] = field(default_factory=dict)
    units: Mapping[str, str] = field(default_factory=dict)
    truncated: bool = False
    # 사용자가 이 결과로 그릴 수 없는 차트를 요청했을 때 설정한다(그때 kind는 "table").
    unavailable_reason: str | None = None
    # 결과 컬럼의 의미(시간 단위, 주기, 비율 척도, 코드 값의 뜻). result_meanings가 정하고 화면은 추측하지 않고 이것을 쓴다.
    # 빈 목록({})은 "의미를 정했고 해당 컬럼이 없다"이고, None은 의미를 정하지 않은 결과다(화면이 예전 추측 규칙을 쓴다).
    field_meanings: Mapping[str, Mapping[str, Any]] | None = None
    # 사용자가 요청했지만 이 차트에 쓸 수 없어 기본 모양으로 그린 모양의 이름(사용자 언어). 화면이 한 줄로 알린다.
    unsupported_looks: tuple[str, ...] = ()
    # 지표 카드의 이전 기간 값: {"value": 숫자, "periods": [적용한 이전 기간 기록]}. 같은 질의를 바로 앞 같은 길이 기간으로
    # 다시 계산한 것이다(sql_planning._previous_period_query). 없으면 비교하지 않는다.
    comparison: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.kind not in CHART_KINDS:
            raise AnalysisError(f"Unsupported ChartSpec kind: {self.kind}.")
        if not self.title.strip():
            raise AnalysisError("ChartSpec title must not be empty.")
        if len(self.rows) > MAX_CHART_ROWS:
            raise AnalysisError(f"ChartSpec cannot contain more than {MAX_CHART_ROWS} rows.")
        if len(set(self.columns)) != len(self.columns) or any(not column.strip() for column in self.columns):
            raise AnalysisError("ChartSpec columns must be unique, non-empty strings.")
        if self.x_field is not None and self.x_field not in self.columns:
            raise AnalysisError("ChartSpec x_field must reference a result column.")
        if any(field not in self.columns for field in self.y_fields):
            raise AnalysisError("ChartSpec y_fields must reference result columns.")
        if any(not isinstance(row, Mapping) for row in self.rows):
            raise AnalysisError("ChartSpec rows must be objects.")
        roles = [item for item in (self.series_field, self.size_field) if item is not None] + list(self.hierarchy)
        if any(role not in self.columns for role in roles):
            raise AnalysisError("ChartSpec roles must reference result columns.")
        if any(field not in self.y_fields for field in self.line_fields):
            raise AnalysisError("ChartSpec line_fields must be among y_fields.")
        if self.unavailable_reason is not None and (self.kind != "table" or not self.unavailable_reason.strip()):
            raise AnalysisError("An unavailable chart is a table with a reason.")
        if any(column not in self.columns or not _valid_meaning(meaning) for column, meaning in (self.field_meanings or {}).items()):
            raise AnalysisError("ChartSpec field meanings must describe result columns with known kinds.")
        if self.comparison is not None and (self.kind != "metric" or not _valid_comparison(self.comparison)):
            raise AnalysisError("A ChartSpec comparison is a metric card's previous value with its period.")


def _valid_comparison(comparison: Mapping[str, Any]) -> bool:
    value = comparison.get("value")
    periods = comparison.get("periods")
    return (isinstance(value, (int, float)) and not isinstance(value, bool) and isinstance(periods, (list, tuple)) and len(periods) == 1
            and all(isinstance(item, Mapping) and isinstance(item.get("field"), str) for item in periods))


def _valid_meaning(meaning: Mapping[str, Any]) -> bool:
    """의미 하나의 모양(result_meanings): 종류와 그 종류의 값만."""
    from result_meanings import CODE, CYCLE, CYCLES, GRAINS, MEASURE, SCALES, TIME

    if meaning.get("kind") == CODE:
        values = meaning.get("values")
        return (set(meaning) == {"kind", "values"} and isinstance(values, Mapping) and bool(values)
                and all(isinstance(value, str) and isinstance(text, str) and text for value, text in values.items()))
    allowed = {TIME: ("grain", GRAINS), CYCLE: ("cycle", CYCLES), MEASURE: ("scale", SCALES)}.get(meaning.get("kind"))
    if allowed is None:
        return False
    key, values = allowed
    extra = set(meaning) - {"kind", key}
    return not extra and (meaning.get(key) in values or (key == "grain" and key not in meaning))


class VisualizationState(TypedDict, total=False):
    result: AnalysisResult
    chart_spec: ChartSpec


class VisualizationAgent:
    """제한된 AnalysisResult를 ChartSpec으로 바꾸는 LangGraph 노드."""

    def __init__(self) -> None:
        self._graph = self._build_graph()

    def run(self, result: AnalysisResult) -> ChartSpec:
        if not isinstance(result, AnalysisResult):
            raise AnalysisError("Visualization requires an AnalysisResult.")
        state: VisualizationState = {"result": result}
        if self._graph is not None:
            completed_state: VisualizationState = self._graph.invoke(state)  # type: ignore[assignment]
        else:
            completed_state = {**state, **self._visualize_node(state)}
        return completed_state["chart_spec"]

    def _build_graph(self) -> Any | None:
        if not LANGGRAPH_AVAILABLE:
            return None
        assert StateGraph is not None
        graph = StateGraph(VisualizationState)
        graph.add_node("visualize", self._visualize_node)
        graph.set_entry_point("visualize")
        graph.add_edge("visualize", END)
        return graph.compile()

    def _visualize_node(self, state: VisualizationState) -> VisualizationState:
        return {"chart_spec": chart_spec_from_result(state["result"])}


def chart_spec_from_result(result: AnalysisResult) -> ChartSpec:
    """결과의 의미만으로 결정적인 표현을 고른다."""

    columns = tuple(result.columns)
    rows = tuple(result.rows[:MAX_CHART_ROWS])
    numeric = tuple(column for column in columns if _has_numeric_value(rows, column))
    categorical = tuple(column for column in columns if column not in numeric)
    operations = {operation.value if isinstance(operation, AnalysisOperationType) else str(operation) for operation in result.applied_operations}

    if not rows or not columns:
        return ChartSpec("table", "Analysis result", columns, rows, reason="No bounded values are available for a chart.")

    if AnalysisOperationType.TIMESERIES.value in operations and numeric:
        x_field = _first_time_like(categorical) or (columns[0] if columns else None)
        y_fields = tuple(field for field in numeric if field != x_field)
        if x_field and y_fields:
            return ChartSpec("line", f"{y_fields[0]} over time", columns, rows, x_field, y_fields[:4], "Time-series result semantics.")

    if AnalysisOperationType.CORRELATION.value in operations and len(numeric) >= 2:
        return ChartSpec("scatter", f"{numeric[1]} vs {numeric[0]}", columns, rows, numeric[0], (numeric[1],), "Correlation result semantics.")

    if AnalysisOperationType.GROUP_BY.value in operations and categorical and numeric:
        return ChartSpec("bar", f"{numeric[0]} by {categorical[0]}", columns, rows, categorical[0], (numeric[0],), "Grouped aggregate result semantics.")

    if operations.intersection({AnalysisOperationType.RANK.value, AnalysisOperationType.COMPARE.value}) and categorical and numeric:
        return ChartSpec("bar", f"{numeric[0]} by {categorical[0]}", columns, rows, categorical[0], (numeric[0],), "Comparison result semantics.")

    if AnalysisOperationType.AGGREGATE.value in operations and len(rows) == 1 and len(numeric) == 1:
        return ChartSpec("metric", numeric[0], columns, rows, y_fields=(numeric[0],), reason="Single aggregate metric result.")

    return ChartSpec("table", "Analysis result", columns, rows, reason="The result does not have a safe chart mapping; table is the fallback.")


def _has_numeric_value(rows: tuple[Mapping[str, Any], ...], column: str) -> bool:
    return any(isinstance(row.get(column), (int, float)) and not isinstance(row.get(column), bool) for row in rows)


def _first_time_like(columns: tuple[str, ...]) -> str | None:
    for column in columns:
        lowered = column.lower()
        if any(token in lowered for token in ("time", "date", "timestamp", "_at")):
            return column
    return None
