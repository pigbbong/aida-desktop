"""차트 모양 옵션 목록과 정정에서 배운 프로젝트 차트 모양의 경계.

모양 옵션(``LOOK_OPTIONS``)은 데이터를 바꾸지 않는 표시 옵션이며 차트 종류마다 쓸 수 있는 것이 정해져 있다(막대 두께는 막대 계열,
선 굵기·표식·곡선은 선 계열 등). 이번 질문의 차트 요청, 정정에서 배운 기본값, 차트 종류 팝업에서 저장한 기본값이 모두 이 목록을 쓴다.
목록은 ``tests/fixtures/contracts/chart-look-options.json``과 같아야 한다(Rust 저장 검사·TS 팝업이 같은 파일을 읽는다).

사용자가 차트 모양을 고치며 앞으로도 그렇게 그리길 원하면(follow_up CORRECTION의 ``chartStyle``) 데스크톱이 프로젝트 단위로
옵션 하나씩 저장하고(``chart_style_defaults``), 요청마다 ``chartDefaults``({차트 종류 또는 "*": {옵션: 값}})로 보낸다.
차트 빌더는 이번 질문에서 지정하지 않은 옵션에만 이 기본값을 쓴다(이번 질문의 지정이 우선). 계산과 데이터에는 쓰지 않는다:
차트 모양은 모델에게 주는 글이 아니라 정해진 옵션 값이고, 코드가 결정적으로 적용한다.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

SIZES = ("thin", "normal", "thick")
POINT_SIZES = ("small", "normal", "large")
BOOL = "bool"
COLORS = "colors"
# 막대·선이 있는 종류와 축이 있는 종류. 모양 옵션의 적용 범위를 정한다.
_BAR_KINDS = frozenset({"bar", "combo", "pareto", "waterfall"})
_LINE_KINDS = frozenset({"line", "area", "combo"})
_AXIS_KINDS = frozenset({"bar", "line", "area", "scatter", "histogram", "boxplot", "combo", "pareto", "waterfall"})
# 표·지표 카드 밖의 그려지는 종류(값 라벨·범례·색은 모두 받는다; 화면이 그 종류에서 뜻이 있는 곳에 쓴다).
DRAWN_KINDS = frozenset({
    "bar", "line", "area", "pie", "scatter", "heatmap", "treemap", "sunburst", "tree", "sankey", "funnel", "radar", "gauge",
    "histogram", "boxplot", "combo", "pareto", "waterfall",
})
# 범례를 그리지 않는 종류(색 막대·계층·흐름·게이지는 이름을 그림 안에 쓴다).
_NO_LEGEND_KINDS = frozenset({"heatmap", "funnel", "treemap", "sunburst", "tree", "sankey", "gauge"})
# 기억하고 요청할 수 있는 모양 옵션: 키 -> (값 모양, 쓸 수 있는 차트 종류, 한국어 이름, 영어 이름).
# 값 모양은 BOOL, COLORS 또는 허용 글자 목록이다. 축·정렬·누적·보조 축처럼 결과를 다르게 읽게 하는 옵션은 여기에 없다(기억하지 않음).
LOOK_OPTIONS: dict[str, tuple[Any, frozenset[str], str, str]] = {
    "barWidth": (SIZES, _BAR_KINDS, "막대 두께", "bar width"),
    "lineWidth": (SIZES, _LINE_KINDS | {"radar"}, "선 굵기", "line width"),
    "markers": (BOOL, _LINE_KINDS | {"radar"}, "점 표식", "point markers"),
    "smooth": (BOOL, _LINE_KINDS, "곡선", "smooth lines"),
    "step": (BOOL, frozenset({"line", "area"}), "계단형 선", "stepped lines"),
    "pointSize": (POINT_SIZES, frozenset({"scatter"}), "점 크기", "point size"),
    "connectPoints": (BOOL, frozenset({"scatter"}), "점 잇기", "connected points"),
    "fill": (BOOL, frozenset({"radar"}), "채우기", "filled shapes"),
    # 그림이 실제로 쓰는 종류만: 상자 그림·게이지는 값 라벨을, 범례가 없는 그림은 범례를 쓰지 않는다.
    "valueLabels": (BOOL, DRAWN_KINDS - {"boxplot", "gauge"}, "값 라벨", "value labels"),
    "legend": (BOOL, DRAWN_KINDS - _NO_LEGEND_KINDS, "범례", "legend"),
    "gridlines": (BOOL, _AXIS_KINDS, "격자선", "gridlines"),
    "colors": (COLORS, DRAWN_KINDS, "색", "colors"),
}
STYLE_KEYS = tuple(LOOK_OPTIONS)
BAR_WIDTHS = frozenset(SIZES)
ANY_KIND = "*"
MAX_COLORS = 12
MAX_KINDS = 30
_KIND = re.compile(r"^[a-z_]{1,20}$")
_HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
COLOR_NAMES = frozenset({
    "black", "white", "gray", "grey", "red", "orange", "yellow", "green", "teal", "blue", "navy", "purple", "pink", "brown",
})


def look_schema() -> dict[str, Any]:
    """모델 답의 JSON schema에 쓰는 모양 옵션 속성(차트 요청·정정의 chartStyle 공통). 목록 하나에서 만들어 서로 어긋나지 않는다."""
    properties: dict[str, Any] = {}
    for key, (shape, _kinds, _korean, _english) in LOOK_OPTIONS.items():
        if shape == BOOL:
            properties[key] = {"type": "boolean"}
        elif shape == COLORS:
            properties[key] = {"type": "array", "items": {"type": "string"}}
        else:
            properties[key] = {"type": "string", "enum": list(shape)}
    return properties


def look_value(key: str, value: Any) -> Any:
    """모양 옵션 값 하나를 검증한다: 맞으면 정리한 값, 아니면 None(모르는 키 포함)."""
    entry = LOOK_OPTIONS.get(key)
    if entry is None:
        return None
    shape = entry[0]
    if shape == BOOL:
        return value if isinstance(value, bool) else None
    if shape == COLORS:
        if not isinstance(value, list):
            return None
        valid = [color for color in (valid_color(item) for item in value) if color]
        return valid[:MAX_COLORS] or None
    return value if isinstance(value, str) and value in shape else None


def look_applies(key: str, kind: str) -> bool:
    """그 차트 종류에서 쓸 수 있는 모양 옵션인지."""
    entry = LOOK_OPTIONS.get(key)
    return entry is not None and kind in entry[1]


def look_name(key: str, korean: bool) -> str:
    """사용자에게 보이는 모양 옵션 이름."""
    entry = LOOK_OPTIONS.get(key)
    if entry is None:
        return key
    return entry[2] if korean else entry[3]


def valid_color(value: Any) -> str | None:
    """색 이름(정해진 목록) 또는 #hex. 아니면 None."""
    if not isinstance(value, str):
        return None
    color = value.strip().lower()
    return color if _HEX_COLOR.match(color) or color in COLOR_NAMES else None


def clean_style(value: Any) -> dict[str, Any]:
    """모양 옵션을 검증해 받는다: 알려진 키와 맞는 값만. 그 밖은 버린다(모양은 답을 막지 않는다)."""
    style: dict[str, Any] = {}
    if not isinstance(value, Mapping):
        return style
    for key in STYLE_KEYS:
        cleaned = look_value(key, value.get(key))
        if cleaned is not None:
            style[key] = cleaned
    return style


def clean_kind(value: Any) -> str | None:
    """모양이 다루는 차트 종류: 소문자 이름이면 그 종류, null·빈 값이면 모든 차트("*"), 그 밖은 None(쓰지 않음)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return ANY_KIND
    if isinstance(value, str) and (value.strip() == ANY_KIND or _KIND.match(value.strip().lower())):
        return value.strip().lower()
    return None


def style_from_follow_up(value: Any) -> tuple[str, dict[str, Any]] | None:
    """follow_up 답의 ``chartStyle``({kind, options}): 종류와 검증한 옵션. 쓸 옵션이 없으면 None."""
    if not isinstance(value, Mapping):
        return None
    kind = clean_kind(value.get("kind"))
    options = clean_style(value.get("options"))
    return (kind, options) if kind and options else None


def defaults_from_payload(value: Any) -> dict[str, dict[str, Any]]:
    """요청의 ``chartDefaults``를 검증해 읽는다: {차트 종류 또는 "*": 옵션}. 형식이 맞지 않는 항목은 건너뛴다."""
    defaults: dict[str, dict[str, Any]] = {}
    if not isinstance(value, Mapping):
        return defaults
    for kind, options in list(value.items())[:MAX_KINDS]:
        name = clean_kind(kind) if isinstance(kind, str) else None
        style = clean_style(options)
        if name and style:
            defaults[name] = style
    return defaults


def learned_layer(learned: tuple[str, Mapping[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """이번 정정이 가르친 모양만의 기본값 층({종류 또는 "*": 옵션}). 저장된 기본값과 섞지 않는다: 정정 답에서는 이 층을 저장된
    기본값보다 먼저 적용해, 모든 차트("*")로 배운 값이 저장된 종류별 값에 밀리지 않게 한다."""
    if not learned:
        return {}
    kind, options = learned
    return {kind: dict(options)}


def defaults_for(kind: str, defaults: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """그 차트 종류에 쓸 기본값: 종류별 값이 모든 차트("*") 값보다 우선한다."""
    options = dict(defaults.get(ANY_KIND, {}))
    options.update(defaults.get(kind, {}))
    return options
