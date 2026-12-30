import type {
  BarSeriesOption,
  BoxplotSeriesOption,
  FunnelSeriesOption,
  GaugeSeriesOption,
  HeatmapSeriesOption,
  LineSeriesOption,
  PieSeriesOption,
  RadarSeriesOption,
  SankeySeriesOption,
  ScatterSeriesOption,
  SunburstSeriesOption,
  TreemapSeriesOption,
  TreeSeriesOption,
} from "echarts/charts";
import type { GridComponentOption, LegendComponentOption, RadarComponentOption, TooltipComponentOption, VisualMapComponentOption } from "echarts/components";
import type { ComposeOption } from "echarts/core";
import type { AppLocale, ChartBarWidth, ChartPointSize, ChartSpec, RateScale, TimeGrain } from "../types/domain";
import { displayValue, NULL_DISPLAY } from "./format";
import { codeText, columnDisplay, formatMeasure, shownMeasure, timeCellText, unitSuffix, type TimePrecision } from "./resultDisplay";
import { ownValue } from "./ownValue";

/**
 * ChartSpec이 Apache ECharts option이 되는 유일한 곳.
 * 값과 문자열 설정만 쓴다: formatter나 다른 함수가 없으므로 option은 순수 데이터다. 값 축 눈금의 단위도 문자열 템플릿이다.
 * 유일한 예외는 그리기 직전에 붙이는 tooltip 값 서식(`withValueFormatters`)이며, 그 근거(계열별 단위)도 데이터로 둔다.
 * 표시는 dataviz 규칙을 따른다: 고정 순서의 범주 색(반복하지 않음), 2px 선,
 * 8px 마커, 데이터 끝 쪽의 둥근 막대 끝, 채움 사이 2px 표면 간격, 눈에 띄지 않는 격자,
 * 계열이 둘 이상일 때 범례, 모든 표시에 hover tooltip. 측정값이 하나인 차트(funnel,
 * sankey, tree, box plot, gauge)는 색 하나를 쓴다: 그 부분은 라벨로 구분한다.
 */
export type ChartOption = ComposeOption<
  | BarSeriesOption | LineSeriesOption | PieSeriesOption | ScatterSeriesOption | HeatmapSeriesOption | TreemapSeriesOption | SunburstSeriesOption
  | TreeSeriesOption | SankeySeriesOption | FunnelSeriesOption | RadarSeriesOption | GaugeSeriesOption | BoxplotSeriesOption
  | GridComponentOption | LegendComponentOption | RadarComponentOption | TooltipComponentOption | VisualMapComponentOption
>;

/** 현재 theme의 디자인 token에서 읽은 색과 글꼴(ui-foundation §2.6, §9.2). */
export type ChartTheme = {
  palette: string[];
  text: string;
  textMuted: string;
  grid: string;
  axis: string;
  surface: string;
  fontFamily: string;
  fontSize: number;
};

export type BuiltChart = {
  option: ChartOption;
  /** 팔레트를 넘는 계열은 그리지 않는다(색을 재사용하지 않음): 몇 개를 뺐는지. */
  omittedSeries: number;
  /** 축에 값이 없어서 뺀 radar 모양: ECharts는 그 축을 낮은 점수처럼 중심에 그릴 것이다. */
  incompleteShapes?: number;
  /**
   * tooltip이 값을 보일 계열(series 순서)과 그 단위. 있으면 그리기 직전에 그 계열의 tooltip 값을 표·답과 같은 서식
   * (`formatMeasure`: 반올림, 천 단위 묶음, 단위)으로 보인다. 축 하나에 단위가 다른 값이 함께 있어도 값마다 자기 단위다.
   * undefined인 항목은 단위 없이 서식만 맞춘다. 배열이 없으면 ECharts 기본 tooltip(자기 tooltip을 가진 차트들).
   */
  valueUnits?: (string | undefined)[];
};

const BAR_RADIUS = 4;
const BAR_MAX_WIDTH = 24;
/**
 * 사용자가 정한 막대 두께(barWidth). 기본("normal"·지정 없음)은 dataviz 기준대로 24px 상한에 범주 간격은 ECharts 기본.
 * 사용자가 명시적으로 두께를 요청한 경우에만 상한을 벗어난다: 굵게는 상한을 올리고 범주 간격을 줄여
 * 범주가 많아 칸이 좁을 때도 두꺼워지고, 얇게는 상한을 낮추고 간격을 넓힌다.
 */
const BAR_WIDTHS: Record<ChartBarWidth, { barMaxWidth: number; barCategoryGap?: string }> = {
  thin: { barMaxWidth: 12, barCategoryGap: "50%" },
  normal: { barMaxWidth: BAR_MAX_WIDTH },
  thick: { barMaxWidth: 48, barCategoryGap: "8%" },
};
const LINE_WIDTH = 2;
/** 사용자가 정한 선 굵기(lineWidth). 기본은 dataviz 기준 2px. */
const LINE_WIDTHS: Record<ChartBarWidth, number> = { thin: 1, normal: LINE_WIDTH, thick: 4 };
/** 사용자가 정한 분산형 점 크기(pointSize). 기본은 8px 표식. */
const POINT_SIZES: Record<ChartPointSize, number> = { small: 5, normal: 8, large: 14 };
/** 채운 방사형(fill)의 면 불투명도. 지정이 없으면 옅게(0.12), false면 채우지 않는다. */
const RADAR_FILL = 0.4;
const RADAR_TINT = 0.12;
const MARKER_SIZE = 8;
const GAP = 2;
const BUBBLE_SIZES: [number, number] = [8, 40];
/** 가로 막대 차트에서 줄이기 전 가장 넓은 범주 라벨의 픽셀 폭. */
const CATEGORY_LABEL_WIDTH = 180;
/** tree나 sankey 옆에 가장 바깥 노드 라벨을 위해 두는 픽셀 공간. */
const NODE_LABEL_ROOM = 120;
const NODE_WIDTH = 12;
const GAUGE_WIDTH = 12;
const BOX_WIDTHS: [number, number] = [8, 24];
/** 축 이름과 눈금 라벨 사이 간격(ECharts가 이름을 눈금 라벨 밖으로 옮긴 뒤). */
const AXIS_NAME_GAP = 8;
/** 그림 영역의 바깥 여백. 축 라벨과 이름은 ECharts가 차트 안에 들어오도록 영역을 줄인다(outerBounds). */
const EDGE = 12;
/** 범례가 있을 때 그 아래에서 그림 영역이 시작하는 높이. */
const LEGEND_ROOM = 32;
/** 히트맵 아래 색 척도가 차지하는 높이. */
const HEATMAP_SCALE_ROOM = 32;
/** 트리맵 상위 단계 노드의 이름 띠 높이. */
const TREEMAP_BAND = 18;

/**
 * 그릴 수 있는 spec의 ECharts option. ECharts 없이 그리는 종류(metric, table)는 null.
 * 날짜 라벨과 비율은 결과 의미(`spec.fieldMeanings`)로 쓴다(`columnDisplay`). 의미가 없는 예전 결과만 `timeField`(계획이
 * 시간으로 묶은 결과 컬럼)와 연-월-일 컬럼을 날짜로 읽는다. 0~1 비율은 그리는 값에 100을 곱해 축·라벨·tooltip이 같은 %다.
 * 범주는 저장된 값으로 구분한다.
 */
export function chartOption(given: ChartSpec, theme: ChartTheme, locale: AppLocale, timeField: string | null = null): BuiltChart | null {
  const display = columnDisplay(given, timeField);
  const spec = shownSpec(given, display.scales);
  const colors = spec.options?.colors?.length ? spec.options.colors : theme.palette;
  const base = baseOption(theme, colors);
  const text: Labels = { locale, precisions: display.times, grains: display.grains, codes: display.codes };
  switch (spec.kind) {
    case "bar":
    case "line":
    case "area":
      return cartesian(spec, theme, colors, base, text);
    case "pie":
      return {
        option: { ...base, tooltip: { trigger: "item" }, legend: legend(spec, theme, true), series: [pie(spec, theme, text)] },
        omittedSeries: 0, valueUnits: [spec.units?.[spec.yFields[0] ?? ""]],
      };
    case "scatter":
      return scatter(spec, theme, colors, base, text);
    case "heatmap":
      return { option: heatmap(spec, theme, colors, base, text), omittedSeries: 0 };
    case "treemap":
    case "sunburst":
      return {
        option: { ...base, tooltip: { trigger: "item" }, series: [hierarchy(spec, theme, text)] }, omittedSeries: 0,
        valueUnits: [spec.units?.[spec.yFields[0] ?? ""]],
      };
    case "tree":
      return { option: { ...base, tooltip: { trigger: "item" }, series: [tree(spec, theme, colors, text)] }, omittedSeries: 0 };
    case "funnel":
      return funnelChart(spec, theme, colors, base, text);
    case "histogram":
      return histogram(spec, theme, colors, base, text);
    case "sankey":
      return sankey(spec, theme, colors, base, text);
    case "gauge":
      return gauge(spec, theme, colors, base, text);
    case "radar":
      return radar(spec, theme, colors, base, text);
    case "boxplot":
      return boxplot(spec, theme, colors, base, text);
    case "combo":
      return combo(spec, theme, colors, base, text);
    case "pareto":
      return pareto(spec, theme, colors, base, text);
    case "waterfall":
      return waterfall(spec, theme, colors, base, text);
    default:
      return null;
  }
}

/** 라벨 서식: locale과, 날짜로 보일 컬럼별 라벨 단위, 코드 컬럼별 값의 뜻. */
type Labels = {
  locale: AppLocale; precisions: Map<string, TimePrecision>; grains: Map<string, TimeGrain>; codes: Map<string, Record<string, string>>;
};

/** 그리는 값: 0~1 비율 컬럼은 100을 곱한 값(단위는 이미 %). 그 밖은 그대로다. */
function shownSpec(spec: ChartSpec, scales: Map<string, RateScale>): ChartSpec {
  const fractions = [...scales].filter(([, scale]) => scale === "FRACTION").map(([column]) => column);
  if (fractions.length === 0) return spec;
  const rows = spec.rows.map((row) => {
    const shown = { ...row };
    for (const column of fractions) {
      const value = row[column];
      if (typeof value === "number" && Number.isFinite(value)) shown[column] = shownMeasure(value, "FRACTION");
    }
    return shown;
  });
  return { ...spec, rows };
}


function baseOption(theme: ChartTheme, colors: string[]): ChartOption {
  return {
    animation: false,
    color: colors,
    backgroundColor: "transparent",
    textStyle: { color: theme.text, fontFamily: theme.fontFamily, fontSize: theme.fontSize },
  };
}

/** 색으로 구분할 수 있는 계열 수(색이 없으면 모든 계열, 빼는 것 없음). */
function seriesLimit(colors: string[]): number {
  return colors.length || Number.POSITIVE_INFINITY;
}

function label(spec: ChartSpec, column: string): string {
  return ownValue(spec.fieldLabels, column) || column;
}

/** 범주의 정체: 저장된 값과 타입. 그래서 "2026"과 2026은 따로 남고 표시 때문에 합쳐지지 않는다. */
function categoryKey(value: unknown): string {
  return `${typeof value}:${displayValue(value)}`;
}

/** 보이는 항목 이름: 뜻이 적힌 코드는 그 뜻으로, 다른 값은 저장된 그대로. */
function nameText(value: unknown, column: string, text: Pick<Labels, "codes">): string {
  return codeText(value, text.codes.get(column)) ?? displayValue(value);
}

/** 보이는 범주 텍스트: 시간 컬럼은 컬럼 단위의 locale 날짜로, 다른 값은 `nameText`로. */
function categoryText(value: unknown, column: string, text: Labels): string {
  const precision = text.precisions.get(column);
  return (precision ? timeCellText(value, text.locale, precision, text.grains.get(column)) : null) ?? nameText(value, column, text);
}

/**
 * 컬럼 고유값의 순서: 정체 키와 각각 보이는 텍스트.
 * 순서는 행 순서(질의의 ORDER BY와 sidecar `chart_rows`가 정한 것)에서 온다. 값의 타입으로 다시 정렬하지 않는다.
 * `partner`는 같은 차트의 다른 범주 축이다. 있으면 상대 값마다(예: 요일마다) 나온 순서를 모두 지키는 하나의 순서로 합친다.
 * 그래서 한 묶음에 빠진 값(일요일에 없는 3시)이 있어도 뒤로 밀리지 않는다. 없으면 처음 나온 순서다.
 */
function categories(spec: ChartSpec, column: string, text: Labels, partner?: string): { keys: string[]; labels: string[] } {
  const seen: string[] = [];
  const labels = new Map<string, string>();
  const groups = new Map<string, string[]>();
  for (const row of spec.rows) {
    const key = categoryKey(row[column]);
    if (!labels.has(key)) {
      seen.push(key);
      labels.set(key, categoryText(row[column], column, text));
    }
    const group = partner ? categoryKey(row[partner]) : "";
    const sequence = groups.get(group) ?? [];
    groups.set(group, sequence);
    if (!sequence.includes(key)) sequence.push(key);
  }
  const keys = mergedOrder(seen, [...groups.values()]);
  return { keys, labels: keys.map((key) => labels.get(key) ?? "") };
}

/**
 * 여러 순서를 모두 지키는 하나의 순서(위상 정렬). 같은 단계에서는 처음 나온 순서를 따른다.
 * 순서끼리 충돌하면(묶음마다 값으로 정렬된 행처럼) 지킬 순서가 없으므로 처음 나온 순서를 그대로 쓴다.
 */
function mergedOrder(seen: string[], sequences: string[][]): string[] {
  const rank = new Map(seen.map((key, index) => [key, index]));
  const following = new Map<string, Set<string>>();
  const waiting = new Map(seen.map((key) => [key, 0]));
  for (const sequence of sequences) {
    for (let index = 1; index < sequence.length; index += 1) {
      const [before, after] = [sequence[index - 1], sequence[index]];
      const next = following.get(before) ?? new Set<string>();
      following.set(before, next);
      if (next.has(after)) continue;
      next.add(after);
      waiting.set(after, (waiting.get(after) ?? 0) + 1);
    }
  }
  const byRank = (left: string, right: string) => (rank.get(left) ?? 0) - (rank.get(right) ?? 0);
  const ready = seen.filter((key) => waiting.get(key) === 0);
  const order: string[] = [];
  while (ready.length > 0) {
    ready.sort(byRank);
    const key = ready.shift()!;
    order.push(key);
    for (const after of following.get(key) ?? []) {
      const left = (waiting.get(after) ?? 0) - 1;
      waiting.set(after, left);
      if (left === 0) ready.push(after);
    }
  }
  return order.length === seen.length ? order : seen;
}

/** 값 라벨의 고정 텍스트(천 단위 묶음과 단위). ECharts formatter 문자열로 안전하다. */
function valueText(value: number, unit: string | undefined, locale: AppLocale): string {
  return escapeTemplate(formatMeasure(value, unit, locale));
}

/**
 * 점·칸·모양 하나의 tooltip: 제목(없으면 생략)과 "이름: 값" 줄. 값은 표·답과 같은 `formatMeasure` 서식(단위 포함)이고,
 * 문자열 formatter라 option은 데이터로 남는다(축 tooltip의 `withValueFormatters`가 닿지 않는 item tooltip 차트용).
 */
function itemTooltip(title: string, lines: [string, number | null, string | undefined][], locale: AppLocale): { formatter: string } {
  const rows = lines.map(([name, value, unit]) => `${escapeHtmlTemplate(name)}: ${escapeHtmlTemplate(value === null ? NULL_DISPLAY : formatMeasure(value, unit, locale))}`);
  return { formatter: [...(title ? [escapeHtmlTemplate(title)] : []), ...rows].join("<br/>") };
}

function numberOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/**
 * 값 라벨을 위한 데이터 점: 각각 이미 서식화된 자기 라벨 텍스트(천 단위 묶음과 단위)를 담는다.
 * 라벨 formatter 함수는 허용되지 않고 "{c}" 템플릿은 원래 숫자를 보여 주기 때문이다.
 */
function labelledValues(values: (number | null)[], unit: string | undefined, locale: AppLocale) {
  return values.map((value) => value === null ? null : { value, label: { formatter: valueText(value, unit, locale) } });
}

/** ECharts는 formatter 문자열의 "{...}"를 템플릿으로 읽는다. 텍스트는 텍스트로 남긴다. */
function escapeTemplate(text: string): string {
  return text.replace(/[{}]/g, "");
}

/** tooltip의 문자열 formatter는 HTML이 되므로 그 안의 데이터 값은 escape한다. */
function escapeHtml(text: string): string {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

/**
 * HTML로 그려지는 tooltip 글의 데이터 값: HTML escape에 더해 중괄호를 문자 참조로 바꾼다. 템플릿 해석기는 "{"를 보지 못해
 * `{a}`·`{b}` 같은 글을 치환하지 않고, 화면에는 원문의 중괄호가 그대로 보인다(`escapeTemplate`처럼 지우지 않는다).
 */
function escapeHtmlTemplate(text: string): string {
  return escapeHtml(text).replace(/{/g, "&#123;").replace(/}/g, "&#125;");
}

function unique(values: string[]): string[] {
  return [...new Set(values)];
}

function legend(spec: ChartSpec, theme: ChartTheme, multiple: boolean): LegendComponentOption {
  // A legend for two or more series (none for one) unless the user said otherwise.
  const show = spec.options?.legend ?? multiple;
  return { show, top: 0, left: 0, textStyle: { color: theme.textMuted }, icon: "roundRect", itemWidth: 12, itemHeight: 8 };
}

/**
 * 축 이름은 축 가운데에 축을 따라 둔다(세로축은 90도 회전). 축 끝(왼쪽 위)에 두면 범례와 겹친다.
 * ECharts가 이름을 눈금 라벨 밖으로 옮긴다(nameMoveOverlap).
 */
function axisName(name: string, vertical: boolean) {
  return { name, nameLocation: "middle" as const, nameGap: AXIS_NAME_GAP, nameRotate: vertical ? 90 : 0, nameMoveOverlap: true };
}

/**
 * 축이 있는 차트의 그림 영역: 범례가 있으면 그 아래에서 시작한다. 축 라벨과 이름이 바깥 경계(차트에서 범례 줄과
 * 아래 예약 공간을 뺀 영역)를 넘으면 ECharts가 그림 영역을 줄인다. 그래서 긴 라벨·이름도 잘리거나 범례와 겹치지 않는다.
 */
function plotArea(withLegend: boolean, bottomReserved = 0): GridComponentOption {
  return {
    left: EDGE,
    right: EDGE * 2,
    top: withLegend ? LEGEND_ROOM : EDGE,
    bottom: EDGE + bottomReserved,
    outerBoundsMode: "auto",
    outerBounds: { left: 0, right: 0, top: withLegend ? LEGEND_ROOM - EDGE : 0, bottom: bottomReserved },
    outerBoundsContain: "all",
  };
}

/**
 * 값 축 눈금의 단위: 그 축에 그린 값의 단위가 모두 같을 때만 그 단위(템플릿 "{value}원", "{value}%"). 값 하나라도 단위가 없거나
 * 단위가 섞이면 붙이지 않는다(그때도 tooltip은 값마다 단위를 보인다). ECharts가 `{value}`에 천 단위로 묶은 눈금 숫자를 넣는다.
 */
function unitAxisLabel(units: (string | undefined)[], axisLabel: Record<string, unknown>) {
  const shared = units[0];
  if (!shared || units.some((unit) => unit !== shared)) return {};
  return { axisLabel: { ...axisLabel, formatter: `{value}${escapeTemplate(unitSuffix(shared))}` } };
}

function axisStyle(theme: ChartTheme, gridlines: boolean) {
  return {
    axisLine: { lineStyle: { color: theme.axis } },
    axisTick: { show: false },
    axisLabel: { color: theme.textMuted, hideOverlap: true },
    splitLine: { show: gridlines, lineStyle: { color: theme.grid } },
    nameTextStyle: { color: theme.textMuted },
  };
}

function cartesian(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  const x = spec.xField;
  if (!x || spec.yFields.length === 0) return null;
  const locale = text.locale;
  const seriesField = spec.encoding?.series;
  const axis = categories(spec, x, text, seriesField);
  let seriesData: { name: string; measure: string; values: (number | null)[] }[];
  let omittedSeries = 0;
  if (seriesField) {
    // 계열 컬럼의 값마다 시리즈 하나(x 값마다의 순서를 합친 순서), 범주마다 값 하나.
    const measure = spec.yFields[0];
    const groups = categories(spec, seriesField, text, x);
    omittedSeries = Math.max(0, groups.keys.length - seriesLimit(colors));
    seriesData = groups.keys.slice(0, seriesLimit(colors)).map((group, index) => ({
      name: groups.labels[index],
      measure,
      values: axis.keys.map((key) => {
        const row = spec.rows.find((item) => categoryKey(item[x]) === key && categoryKey(item[seriesField]) === group);
        return row ? numberOrNull(row[measure]) : null;
      }),
    }));
  } else {
    // One value per category (the first row with that stored value), so the series matches the axis.
    seriesData = spec.yFields.slice(0, seriesLimit(colors)).map((field) => ({
      name: label(spec, field),
      measure: field,
      values: axis.keys.map((key) => numberOrNull(spec.rows.find((row) => categoryKey(row[x]) === key)?.[field])),
    }));
    omittedSeries = Math.max(0, spec.yFields.length - seriesLimit(colors));
  }
  const horizontal = spec.kind === "bar" && spec.options?.orientation === "horizontal";
  const stack = spec.options?.stack ? "total" : undefined;
  const gridlines = spec.options?.gridlines ?? true;
  const valueLabels = spec.options?.valueLabels ?? false;
  const barWidth = sized(BAR_WIDTHS, spec.options?.barWidth, "normal");
  // 100% 누적: 범주마다 계열 값의 합을 100으로 나눈 몫(%)으로 그린다. 값 라벨·축도 %다.
  const percent = spec.kind !== "line" && spec.options?.percent === true && Boolean(stack);
  if (percent) seriesData = percentShares(seriesData);
  const look = lineLook(spec, axis.keys.length);
  const multiple = seriesData.length > 1;
  // 크기가 크게 다른 두 값(sidecar가 정함, `secondaryAxis`): 둘째 값을 오른쪽 축에 그린다. 값 축을 함께 써야 하는 모양에는 쓰지 않는다.
  const secondary = spec.options?.secondaryAxis === true && !seriesField && seriesData.length === 2 && !stack && !horizontal;
  const style = axisStyle(theme, false);
  const categoryAxis = {
    type: "category" as const,
    data: axis.labels,
    // Horizontal bars carry long names on the left: no axis name beside them (it would crowd the labels),
    // and a label wider than the limit is shortened (the tooltip shows it whole).
    ...axisName(horizontal ? "" : label(spec, x), false),
    boundaryGap: spec.kind === "bar",
    ...style,
    axisLabel: horizontal ? { ...style.axisLabel, width: CATEGORY_LABEL_WIDTH, overflow: "truncate" as const } : style.axisLabel,
  };
  const measureName = seriesField || secondary ? label(spec, spec.yFields[0]) : spec.yFields.length === 1 ? label(spec, spec.yFields[0]) : "";
  // 계열마다의 단위(100% 누적은 모두 %). 보조 축이면 둘째 값만 오른쪽 축이다.
  const units = seriesData.map((item) => percent ? "%" : spec.units?.[item.measure]);
  const valueAxis = {
    type: "value" as const, ...axisName(measureName, !horizontal), ...axisStyle(theme, gridlines),
    ...(percent ? { max: 100 } : {}),
    ...unitAxisLabel(secondary ? units.slice(0, 1) : units, axisStyle(theme, gridlines).axisLabel),
  };
  const rightAxis = {
    type: "value" as const, position: "right" as const, ...axisName(secondary ? seriesData[1].name : "", true), ...axisStyle(theme, false),
    ...unitAxisLabel(units.slice(1, 2), axisStyle(theme, false).axisLabel),
  };
  const series = seriesData.map((item, index) => {
    const unit = units[index];
    const data = valueLabels ? labelledValues(item.values, unit, locale) : item.values;
    const yAxisIndex = secondary && index === 1 ? 1 : 0;
    if (spec.kind === "bar") {
      const bar: BarSeriesOption = {
        type: "bar",
        name: item.name,
        data,
        stack,
        yAxisIndex,
        ...barWidth,
        // Rounded data end, square at the baseline; a 2px surface gap between adjacent fills.
        itemStyle: { borderRadius: horizontal ? [0, BAR_RADIUS, BAR_RADIUS, 0] : [BAR_RADIUS, BAR_RADIUS, 0, 0], borderColor: theme.surface, borderWidth: stack ? GAP : 0 },
        label: { show: valueLabels, position: horizontal ? "right" : "top", color: theme.textMuted },
        labelLayout: { hideOverlap: true },
        emphasis: { focus: "series" },
      };
      return bar;
    }
    const line: LineSeriesOption = {
      type: "line",
      name: item.name,
      data,
      stack,
      yAxisIndex,
      lineStyle: { width: look.width },
      symbolSize: MARKER_SIZE,
      showSymbol: look.showSymbol,
      smooth: look.smooth,
      step: look.step,
      connectNulls: false,
      areaStyle: spec.kind === "area" ? { opacity: 0.24 } : undefined,
      label: { show: valueLabels, position: "top", color: theme.textMuted },
      labelLayout: { hideOverlap: true },
      emphasis: { focus: "series" },
    };
    return line;
  });
  // 가로 막대의 값 라벨은 막대 끝 바깥(오른쪽)에 쓰는데, ECharts의 바깥 경계 계산은 축 라벨·이름만 담는다. 가장 긴 값이
  // 들어갈 만큼 오른쪽을 비운다(비우지 않으면 큰 금액이 그림 가장자리에서 잘린다).
  const valueRoom = horizontal && valueLabels
    ? Math.ceil(Math.max(0, ...seriesData.flatMap((item) => item.values.map((value) =>
      value === null ? 0 : labelWidth(valueText(value, percent ? "%" : spec.units?.[item.measure], locale), CATEGORY_LABEL_FONT)))))
    : 0;
  const area = plotArea(Boolean(legend(spec, theme, multiple).show));
  return {
    option: {
      ...base,
      grid: valueRoom ? { ...area, right: EDGE * 2 + valueRoom } : area,
      tooltip: { trigger: "axis", axisPointer: { type: spec.kind === "bar" ? "shadow" : "line" } },
      legend: legend(spec, theme, multiple),
      xAxis: horizontal ? valueAxis : categoryAxis,
      yAxis: horizontal ? { ...categoryAxis, inverse: true } : secondary ? [valueAxis, rightAxis] : valueAxis,
      series,
    },
    omittedSeries,
    valueUnits: units,
  };
}

function pie(spec: ChartSpec, theme: ChartTheme, text: Labels): PieSeriesOption {
  const x = spec.xField ?? "";
  const y = spec.yFields[0] ?? "";
  const locale = text.locale;
  // 몫(%)은 0보다 큰 값의 합에 대한 것(원 조각의 크기와 같다). 합이 없으면 이름만 쓴다.
  const total = spec.rows.reduce((sum, row) => sum + Math.max(0, numberOrNull(row[y]) ?? 0), 0);
  return {
    type: "pie",
    name: label(spec, y),
    radius: spec.options?.donut ? ["48%", "72%"] : "72%",
    center: ["50%", "56%"],
    data: spec.rows.map((row) => {
      const name = categoryText(row[x], x, text);
      const value = numberOrNull(row[y]) ?? 0;
      // 조각 이름은 항상 쓴다. 값 라벨을 켜면 표와 같은 서식의 값을, 아니면 조각의 몫(%)을 이름 뒤에 쓴다.
      if (spec.options?.valueLabels) return { name, value, label: { formatter: `${escapeTemplate(name)}: ${valueText(value, spec.units?.[y], locale)}` } };
      return total > 0 && value > 0
        ? { name, value, label: { formatter: `${escapeTemplate(name)} ${valueText(Math.round((value / total) * 1000) / 10, "%", locale)}` } }
        : { name, value };
    }),
    itemStyle: { borderColor: theme.surface, borderWidth: GAP, borderRadius: BAR_RADIUS },
    label: { show: true, color: theme.textMuted, formatter: "{b}" },
  };
}

/** 산점도 점 하나의 tooltip: 범주 이름(있으면)과 x·y·크기 값을 각자의 단위로. */
function pointTooltip(spec: ChartSpec, row: Record<string, unknown>, title: string, text: Labels): { formatter: string } {
  const fields = [spec.xField ?? "", spec.yFields[0] ?? "", ...(spec.encoding?.size ? [spec.encoding.size] : [])];
  return itemTooltip(title, fields.map((field) => [label(spec, field), numberOrNull(row[field]), spec.units?.[field]]), text.locale);
}

function scatter(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  const x = spec.xField;
  const y = spec.yFields[0];
  if (!x || !y) return null;
  const valueLabels = spec.options?.valueLabels ?? false;
  const size = spec.encoding?.size;
  const seriesField = spec.encoding?.series;
  const groups = seriesField ? categories(spec, seriesField, text) : { keys: [""], labels: [label(spec, y)] };
  // 색보다 범주가 많으면 범주별 시리즈 대신 모든 점을 한 시리즈로 그린다(팔레트 크기가 그릴 점 수를 정하지 않는다).
  // 점마다 범주 이름을 툴팁에 두고, 범주마다 점이 하나뿐이면 점 옆에 이름도 쓴다.
  if (seriesField && groups.keys.length > seriesLimit(colors)) return scatterOfNamedPoints(spec, theme, base, seriesField, groups.keys.length, text);
  const multiple = groups.keys.length > 1;
  const point = (row: Record<string, unknown>) => {
    const values = [numberOrNull(row[x]), numberOrNull(row[y])];
    if (size) values.push(numberOrNull(row[size]));
    const measured = numberOrNull(row[y]);
    const tooltip = pointTooltip(spec, row, seriesField ? categoryText(row[seriesField], seriesField, text) : "", text);
    // A value label names the point's y value (the measure), formatted like the table.
    return valueLabels && measured !== null
      ? { value: values, tooltip, label: { formatter: valueText(measured, spec.units?.[y], text.locale) } }
      : { value: values, tooltip };
  };
  const pointSize = sized(POINT_SIZES, spec.options?.pointSize, "normal");
  const series: (ScatterSeriesOption | LineSeriesOption)[] = groups.keys.map((group, index) => ({
    type: "scatter" as const,
    name: groups.labels[index],
    symbolSize: pointSize,
    data: spec.rows.filter((row) => !seriesField || categoryKey(row[seriesField]) === group).map(point),
    // A 2px surface ring keeps overlapping marks apart. 색은 계열 순서로 고정한다(잇는 선이 같은 색을 쓰도록).
    itemStyle: { color: colors[index % colors.length], borderColor: theme.surface, borderWidth: GAP },
    label: { show: valueLabels, position: "top", color: theme.textMuted },
    labelLayout: { hideOverlap: true },
  }));
  if (spec.options?.connectPoints) {
    // 점을 잇는 분산형: 계열마다 결과 순서대로 점을 잇는 선(점 아래, 툴팁 없음). 같은 이름이라 범례로 함께 켜고 끈다.
    groups.keys.forEach((group, index) => {
      const points = spec.rows.filter((row) => !seriesField || categoryKey(row[seriesField]) === group).map((row) => [numberOrNull(row[x]), numberOrNull(row[y])]);
      series.push({
        type: "line", name: groups.labels[index], data: points, showSymbol: false, silent: true, z: 1, tooltip: { show: false },
        lineStyle: { width: LINE_WIDTH, color: colors[index % colors.length] }, itemStyle: { color: colors[index % colors.length] },
      });
    });
  }
  const sizes = size ? spec.rows.map((row) => numberOrNull(row[size])).filter((value): value is number => value !== null) : [];
  const visualMap: VisualMapComponentOption[] | undefined = size && sizes.length
    ? [{ show: false, dimension: 2, min: Math.min(...sizes), max: Math.max(...sizes), inRange: { symbolSize: BUBBLE_SIZES } }]
    : undefined;
  return {
    option: {
      ...base,
      grid: plotArea(Boolean(legend(spec, theme, multiple).show)),
      tooltip: { trigger: "item" },
      legend: legend(spec, theme, multiple),
      xAxis: {
        type: "value", ...axisName(label(spec, x), false), scale: true, ...axisStyle(theme, spec.options?.gridlines ?? true),
        ...unitAxisLabel([spec.units?.[x]], axisStyle(theme, spec.options?.gridlines ?? true).axisLabel),
      },
      yAxis: {
        type: "value", ...axisName(label(spec, y), true), scale: true, ...axisStyle(theme, spec.options?.gridlines ?? true),
        ...unitAxisLabel([spec.units?.[y]], axisStyle(theme, spec.options?.gridlines ?? true).axisLabel),
      },
      visualMap,
      series,
    },
    omittedSeries: 0,
  };
}

/**
 * 범주가 색보다 많은 산점도: 모든 점을 한 시리즈로 그리고 점마다 범주 이름을 단다(툴팁, 범주당 점 하나면 라벨도).
 * 점이 몰린 곳에서 겹치는 이름은 숨기고(hideOverlap), 숨긴 이름은 툴팁과 hover로 보인다.
 */
function scatterOfNamedPoints(spec: ChartSpec, theme: ChartTheme, base: ChartOption, seriesField: string, groupCount: number, text: Labels): BuiltChart {
  const x = spec.xField ?? "";
  const y = spec.yFields[0] ?? "";
  const size = spec.encoding?.size;
  const named = groupCount === spec.rows.length;
  const data = spec.rows.map((row) => {
    const value = [numberOrNull(row[x]), numberOrNull(row[y])];
    if (size) value.push(numberOrNull(row[size]));
    const name = categoryText(row[seriesField], seriesField, text);
    return { name, value, tooltip: pointTooltip(spec, row, name, text) };
  });
  const sizes = size ? spec.rows.map((row) => numberOrNull(row[size])).filter((value): value is number => value !== null) : [];
  const visualMap: VisualMapComponentOption[] | undefined = size && sizes.length
    ? [{ show: false, dimension: 2, min: Math.min(...sizes), max: Math.max(...sizes), inRange: { symbolSize: BUBBLE_SIZES } }]
    : undefined;
  const series: ScatterSeriesOption = {
    type: "scatter",
    name: label(spec, seriesField),
    symbolSize: MARKER_SIZE,
    data,
    itemStyle: { borderColor: theme.surface, borderWidth: GAP },
    label: { show: named, position: "top", color: theme.textMuted, formatter: "{b}" },
    labelLayout: { hideOverlap: true },
    emphasis: { label: { show: true } },
  };
  return {
    option: {
      ...base,
      grid: plotArea(false),
      tooltip: { trigger: "item" },
      xAxis: {
        type: "value", ...axisName(label(spec, x), false), scale: true, ...axisStyle(theme, spec.options?.gridlines ?? true),
        ...unitAxisLabel([spec.units?.[x]], axisStyle(theme, spec.options?.gridlines ?? true).axisLabel),
      },
      yAxis: {
        type: "value", ...axisName(label(spec, y), true), scale: true, ...axisStyle(theme, spec.options?.gridlines ?? true),
        ...unitAxisLabel([spec.units?.[y]], axisStyle(theme, spec.options?.gridlines ?? true).axisLabel),
      },
      visualMap,
      series: [series],
    },
    omittedSeries: 0,
  };
}

function heatmap(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): ChartOption {
  const x = spec.xField ?? "";
  const yCategory = spec.encoding?.series ?? "";
  const measure = spec.yFields[0] ?? "";
  const valueLabels = spec.options?.valueLabels ?? false;
  const columns = categories(spec, x, text, yCategory);
  const rows = categories(spec, yCategory, text, x);
  const values = spec.rows.map((row) => numberOrNull(row[measure])).filter((value): value is number => value !== null);
  return {
    ...base,
    grid: plotArea(false, HEATMAP_SCALE_ROOM),
    tooltip: { trigger: "item" },
    xAxis: { type: "category", data: columns.labels, ...axisName(label(spec, x), false), ...axisStyle(theme, false) },
    yAxis: { type: "category", data: rows.labels, ...axisName(label(spec, yCategory), true), ...axisStyle(theme, false) },
    // Magnitude is sequential: one hue from the surface to the first palette color.
    visualMap: [{
      min: values.length ? Math.min(...values) : 0,
      max: values.length ? Math.max(...values) : 1,
      calculable: false,
      orient: "horizontal",
      left: "center",
      bottom: 0,
      itemHeight: 120,
      textStyle: { color: theme.textMuted },
      inRange: { color: [theme.surface, colors[0]] },
    }],
    series: [{
      type: "heatmap",
      name: label(spec, measure),
      data: spec.rows.map((row) => {
        const cell = [columns.keys.indexOf(categoryKey(row[x])), rows.keys.indexOf(categoryKey(row[yCategory])), numberOrNull(row[measure])];
        const value = cell[2];
        const place = `${categoryText(row[x], x, text)} · ${categoryText(row[yCategory], yCategory, text)}`;
        const tooltip = itemTooltip(place, [[label(spec, measure), value, spec.units?.[measure]]], text.locale);
        return valueLabels && value !== null
          ? { value: cell, tooltip, label: { formatter: valueText(value, spec.units?.[measure], text.locale) } }
          : { value: cell, tooltip };
      }),
      itemStyle: { borderColor: theme.surface, borderWidth: GAP },
      label: { show: valueLabels, color: theme.text },
      labelLayout: { hideOverlap: true },
    }],
  };
}

type TreeNode = { name: string; value?: number; children?: TreeNode[]; label?: { formatter: string }; tooltip?: { formatter: string } };

/**
 * Flat rows to a tree along the hierarchy levels (outer first); values sit on the leaves.
 * With value labels, each leaf names itself and its value (grouping and unit) as fixed text.
 */
export function treeFromRows(spec: ChartSpec, locale: AppLocale = "en"): TreeNode[] {
  const levels = spec.encoding?.hierarchy ?? [];
  const measure = spec.yFields[0] ?? "";
  const shown = columnDisplay(spec, null);
  const roots: TreeNode[] = [];
  // 노드는 저장된 값으로 찾는다: 서로 다른 값이 같은 이름으로 보여도 합치지 않는다.
  const stored = new Map<TreeNode, string>();
  for (const row of spec.rows) {
    let siblings = roots;
    levels.forEach((level, index) => {
      const name = nameText(row[level], level, shown);
      const key = displayValue(row[level]);
      let node = siblings.find((item) => stored.get(item) === key);
      if (!node) {
        node = { name };
        stored.set(node, key);
        siblings.push(node);
      }
      if (index === levels.length - 1) {
        node.value = (node.value ?? 0) + (numberOrNull(row[measure]) ?? 0);
        if (spec.options?.valueLabels) node.label = { formatter: `${escapeTemplate(name)}\n${valueText(node.value, spec.units?.[measure], locale)}` };
      } else {
        node.children ??= [];
        siblings = node.children;
      }
    });
  }
  return roots;
}

function hierarchy(spec: ChartSpec, theme: ChartTheme, text: Labels): TreemapSeriesOption | SunburstSeriesOption {
  const data = treeFromRows(spec, text.locale);
  if (spec.kind === "sunburst") {
    return {
      type: "sunburst",
      name: label(spec, spec.yFields[0] ?? ""),
      data,
      radius: ["12%", "90%"],
      itemStyle: { borderColor: theme.surface, borderWidth: GAP },
      label: { color: theme.text, rotate: "radial" },
    };
  }
  // 차트 영역 전체를 쓴다(ECharts 기본값은 사방 10% 여백). ECharts는 부모 노드의 배경을 테두리 색으로 칠하므로
  // 표면색 테두리면 상위 단계 이름이 흰 바탕에 흰 글자가 된다: 상위 단계 노드의 테두리를 자기 색(채도 조정)으로 칠해
  // 그 띠에 이름을 보이고, 그 아래 단계는 같은 색 계열의 칸으로 묶는다. 칸에 다 들어가지 않는 이름은 툴팁에 있다.
  return {
    type: "treemap",
    name: label(spec, spec.yFields[0] ?? ""),
    data,
    left: 0,
    right: 0,
    top: 0,
    bottom: 0,
    roam: false,
    nodeClick: false,
    breadcrumb: { show: false },
    itemStyle: { borderColor: theme.surface, borderWidth: 0, gapWidth: GAP },
    label: { color: theme.surface, overflow: "truncate" },
    upperLabel: { show: true, height: TREEMAP_BAND, color: theme.surface, overflow: "truncate" },
    levels: [
      { itemStyle: { borderWidth: 0, gapWidth: GAP } },
      { itemStyle: { borderWidth: GAP, borderColorSaturation: 0.5, gapWidth: 1 } },
      { colorSaturation: [0.35, 0.6], itemStyle: { borderWidth: GAP, borderColorSaturation: 0.6, gapWidth: 1 } },
    ],
  };
}

/** 트리의 위 여백(px): 노드 위에 쓰는 이름 한 줄(글자 12 + 간격 6)과 여유. */
const TREE_TOP_ROOM = 24;

/** The tree's default tooltip shows the node's path in ECharts' own notation: each node names itself instead. */
function withTooltip(node: TreeNode, unit: string | undefined, locale: AppLocale): TreeNode {
  const value = node.value === undefined ? "" : `: ${escapeHtmlTemplate(formatMeasure(node.value, unit, locale))}`;
  return {
    ...node,
    tooltip: { formatter: `${escapeHtmlTemplate(node.name)}${value}` },
    children: node.children?.map((child) => withTooltip(child, unit, locale)),
  };
}

/** A single root for the tree series; several top-level values hang under the measure's name. */
function tree(spec: ChartSpec, theme: ChartTheme, colors: string[], text: Labels): TreeSeriesOption {
  const measure = label(spec, spec.yFields[0] ?? "");
  const unit = spec.units?.[spec.yFields[0] ?? ""];
  const roots = treeFromRows(spec, text.locale).map((node) => withTooltip(node, unit, text.locale));
  const leafNames = (nodes: TreeNode[]): string[] => nodes.flatMap((node) => node.children?.length ? leafNames(node.children) : [node.name]);
  const room = sideLabelRoom(leafNames(roots));
  return {
    type: "tree",
    name: measure,
    data: roots.length === 1 ? roots : [withTooltip({ name: measure }, undefined, text.locale)].map((root) => ({ ...root, children: roots })),
    orient: "LR",
    left: NODE_LABEL_ROOM,
    right: room,
    // 이름을 노드 위에 쓰므로 맨 위 노드의 이름이 들어갈 자리를 둔다(없으면 첫 이름이 그림 위에서 잘린다).
    top: TREE_TOP_ROOM,
    bottom: 8,
    symbolSize: MARKER_SIZE,
    initialTreeDepth: -1,
    expandAndCollapse: false,
    roam: false,
    itemStyle: { color: colors[0], borderColor: theme.surface, borderWidth: GAP },
    lineStyle: { color: theme.axis, width: 1 },
    // Above the node, so the lines coming in do not cross the name.
    label: { position: "top", align: "center", distance: 6, color: theme.textMuted },
    leaves: { label: { position: "right", align: "left", verticalAlign: "middle", color: theme.textMuted, width: room - SIDE_LABEL_GAP, overflow: "truncate" } },
    labelLayout: { hideOverlap: true },
  };
}

/** 그림 오른쪽에 쓰는 이름의 자리 상한(px)과, 그림과 이름 사이(지시선 포함) 여백. */
const MAX_SIDE_LABEL_ROOM = 260;
const SIDE_LABEL_GAP = 36;

/**
 * 그림 오른쪽에 쓰는 이름(깔때기 단계, 생키의 끝 노드, 트리의 잎)이 그림 밖으로 나가지 않게 비울 자리: 가장 긴 이름이 들어갈 만큼,
 * 기본(NODE_LABEL_ROOM)보다 좁지 않고 상한보다 넓지 않게. 상한을 넘는 이름은 줄이고 툴팁에 전체가 보인다.
 */
function sideLabelRoom(texts: string[]): number {
  const longest = Math.max(0, ...texts.map((item) => labelWidth(item, CATEGORY_LABEL_FONT)));
  return Math.min(MAX_SIDE_LABEL_ROOM, Math.max(NODE_LABEL_ROOM, Math.ceil(longest) + SIDE_LABEL_GAP));
}

/** Stages stay in the result's order, and the widest bar is the largest value (ECharts assumes 0 to 100). */
function funnelChart(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  const x = spec.xField;
  const y = spec.yFields[0];
  if (!x || !y) return null;
  const values = spec.rows.map((row) => numberOrNull(row[y]) ?? 0);
  // 값은 기본으로 쓴다: 단계 차이가 크면 아래 단계가 가늘어져 폭으로는 크기를 읽을 수 없다. 사용자가 끄면 끈다.
  const valueLabels = spec.options?.valueLabels ?? true;
  const texts = spec.rows.map((row, index) => {
    const name = categoryText(row[x], x, text);
    return valueLabels ? `${escapeTemplate(name)}: ${valueText(values[index], spec.units?.[y], text.locale)}` : name;
  });
  const room = sideLabelRoom(texts);
  const series: FunnelSeriesOption = {
    type: "funnel",
    name: label(spec, y),
    sort: "none",
    min: 0,
    max: Math.max(...values, 1),
    minSize: "2%",
    left: 16,
    right: room,
    top: 8,
    bottom: 8,
    gap: GAP,
    data: spec.rows.map((row, index) => {
      const name = categoryText(row[x], x, text);
      return valueLabels ? { name, value: values[index], label: { formatter: texts[index] } } : { name, value: values[index] };
    }),
    itemStyle: { color: colors[0], borderColor: theme.surface, borderWidth: 0 },
    label: { show: true, position: "right", color: theme.textMuted, formatter: "{b}", width: room - SIDE_LABEL_GAP, overflow: "truncate" },
    labelLine: { lineStyle: { color: theme.axis } },
    labelLayout: { hideOverlap: true },
  };
  return { option: { ...base, tooltip: { trigger: "item" }, series: [series] }, omittedSeries: 0, valueUnits: [spec.units?.[y]] };
}

/** Touching bars in the result's bin order: the bars of a distribution read as one shape. */
function histogram(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  const x = spec.xField;
  const y = spec.yFields[0];
  if (!x || !y) return null;
  const axis = categories(spec, x, text);
  const values = axis.keys.map((key) => numberOrNull(spec.rows.find((row) => categoryKey(row[x]) === key)?.[y]));
  const valueLabels = spec.options?.valueLabels ?? false;
  const series: BarSeriesOption = {
    type: "bar",
    name: label(spec, y),
    data: valueLabels ? labelledValues(values, spec.units?.[y], text.locale) : values,
    barCategoryGap: GAP,
    itemStyle: { color: colors[0], borderRadius: [BAR_RADIUS, BAR_RADIUS, 0, 0] },
    label: { show: valueLabels, position: "top", color: theme.textMuted },
    labelLayout: { hideOverlap: true },
  };
  return {
    option: {
      ...base,
      grid: plotArea(Boolean(legend(spec, theme, false).show)),
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
      legend: legend(spec, theme, false),
      xAxis: { type: "category", data: axis.labels, ...axisName(label(spec, x), false), ...axisStyle(theme, false) },
      yAxis: {
        type: "value", ...axisName(label(spec, y), true), ...axisStyle(theme, spec.options?.gridlines ?? true),
        ...unitAxisLabel([spec.units?.[y]], axisStyle(theme, spec.options?.gridlines ?? true).axisLabel),
      },
      series: [series],
    },
    omittedSeries: 0,
    valueUnits: [spec.units?.[y]],
  };
}

function sankey(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  const start = spec.xField;
  const end = spec.encoding?.series;
  const y = spec.yFields[0];
  if (!start || !end || !y) return null;
  const valueLabels = spec.options?.valueLabels ?? false;
  // 노드와 연결은 저장된 값으로 정하고(두 열의 같은 값은 한 노드), 이름은 보이기만 한다.
  const names = new Map<string, string>();
  const nodeOf = (row: Record<string, unknown>, column: string) => {
    const key = displayValue(row[column]);
    if ((names.get(key) ?? key) === key) names.set(key, nameText(row[column], column, text));
    return key;
  };
  const nameOf = (key: string) => names.get(key) ?? key;
  const ends = spec.rows.map((row) => ({ source: nodeOf(row, start), target: nodeOf(row, end), value: numberOrNull(row[y]) ?? 0 }));
  const links = ends.map(({ value, ...end }) => {
    const named = nameOf(end.source) !== end.source || nameOf(end.target) !== end.target;
    const title = `${nameOf(end.source)} → ${nameOf(end.target)}`;
    const link = { ...end, value, ...(named ? { tooltip: itemTooltip(title, [[label(spec, y), value, spec.units?.[y]]], text.locale) } : {}) };
    return valueLabels ? { ...link, edgeLabel: { show: true, formatter: valueText(value, spec.units?.[y], text.locale) } } : link;
  });
  // 이름은 노드 오른쪽에 쓴다: 맨 오른쪽 열(나가는 흐름이 없는 노드)의 이름이 들어갈 자리를 비운다.
  const sources = new Set(links.map((link) => link.source));
  const room = sideLabelRoom(unique(links.map((link) => link.target)).filter((key) => !sources.has(key)).map(nameOf));
  const series: SankeySeriesOption = {
    type: "sankey",
    name: label(spec, y),
    data: unique(links.flatMap((link) => [link.source, link.target])).map((key) => ({ name: nameOf(key), ...(nameOf(key) === key ? {} : { id: key }) })),
    links,
    left: 16,
    right: room,
    top: 8,
    bottom: 8,
    nodeWidth: NODE_WIDTH,
    nodeGap: 8,
    draggable: false,
    itemStyle: { color: colors[0], borderWidth: 0 },
    // A 2px surface edge keeps flows of the one color apart.
    lineStyle: { color: "source", opacity: 0.32, curveness: 0.5, borderColor: theme.surface, borderWidth: GAP } as SankeySeriesOption["lineStyle"],
    // 서식을 적지 않으면 ECharts는 이름이 아니라 노드의 id(저장된 값)를 쓴다.
    label: { color: theme.text, formatter: "{b}", width: room - SIDE_LABEL_GAP, overflow: "truncate" },
    edgeLabel: { color: theme.text },
    emphasis: { focus: "adjacency" },
  };
  return { option: { ...base, tooltip: { trigger: "item" }, series: [series] }, omittedSeries: 0, valueUnits: [spec.units?.[y]] };
}

/** The round number at or above a value (1, 2 or 5 times a power of ten): a scale's end. */
export function roundedUp(value: number): number {
  if (value <= 0) return 1;
  const power = 10 ** Math.floor(Math.log10(value));
  const step = [1, 2, 5, 10].find((item) => item * power >= value) ?? 10;
  return step * power;
}

/** A gauge runs from 0 to the target the user named, a percentage to 100, anything else to a round number. */
function gauge(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  const measure = spec.yFields[0];
  const row = spec.rows[0];
  const value = measure && row ? numberOrNull(row[measure]) : null;
  if (value === null) return null;
  const unit = spec.units?.[measure];
  const targetField = spec.yFields[1];
  const target = targetField ? numberOrNull(row[targetField]) : null;
  const end = target !== null && target > 0 ? Math.max(target, value) : unit === "%" && value <= 100 ? 100 : roundedUp(value);
  const scale = target !== null
    ? `${label(spec, targetField)} ${valueText(target, spec.units?.[targetField], text.locale)}`
    : `0 ~ ${valueText(end, unit, text.locale)}`;
  const series: GaugeSeriesOption = {
    type: "gauge",
    name: label(spec, measure),
    min: 0,
    max: end,
    startAngle: 200,
    endAngle: -20,
    radius: "90%",
    center: ["50%", "60%"],
    pointer: { show: false },
    progress: { show: true, width: GAUGE_WIDTH, itemStyle: { color: colors[0] } },
    axisLine: { lineStyle: { width: GAUGE_WIDTH, color: [[1, theme.grid]] } },
    axisTick: { show: false },
    splitLine: { show: false },
    axisLabel: { show: false },
    title: { offsetCenter: [0, "32%"], color: theme.textMuted, fontSize: theme.fontSize },
    detail: { offsetCenter: [0, "0%"], color: theme.text, fontSize: theme.fontSize * 2, fontWeight: 600, formatter: valueText(value, unit, text.locale) },
    data: [{ value, name: scale }],
    tooltip: itemTooltip("", [[label(spec, measure), value, unit]], text.locale),
  };
  return { option: { ...base, tooltip: { trigger: "item" }, series: [series] }, omittedSeries: 0 };
}

/**
 * Axes and shapes of a radar. Wide: one axis per measure, one shape per row. Long: one axis per
 * value of the series column, one shape per value of xField (or a single shape).
 */
function radarShapes(spec: ChartSpec, text: Labels): { axes: string[]; units: (string | undefined)[]; shapes: { name: string; values: (number | null)[] }[] } | null {
  const x = spec.xField;
  const measure = spec.yFields[0];
  if (!measure) return null;
  const axisField = spec.encoding?.series;
  if (!axisField) {
    const axes = spec.yFields.map((field) => label(spec, field));
    return { axes, units: spec.yFields.map((field) => spec.units?.[field]), shapes: spec.rows.map((row) => ({ name: x ? categoryText(row[x], x, text) : label(spec, measure), values: spec.yFields.map((field) => numberOrNull(row[field])) })) };
  }
  const axis = categories(spec, axisField, text, x ?? undefined);
  const owners = x ? categories(spec, x, text, axisField) : { keys: [""], labels: [label(spec, measure)] };
  const shapes = owners.keys.map((owner, index) => ({
    name: owners.labels[index],
    values: axis.keys.map((key) => numberOrNull(spec.rows.find((row) => categoryKey(row[axisField]) === key && (!x || categoryKey(row[x]) === owner))?.[measure])),
  }));
  return { axes: axis.labels, units: axis.labels.map(() => spec.units?.[measure]), shapes };
}

function radar(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  const shaped = radarShapes(spec, text);
  if (!shaped) return null;
  const { axes, units } = shaped;
  const shapes = shaped.shapes.filter((shape) => shape.values.every((value) => value !== null));
  if (shapes.length === 0) return null;
  const shown = shapes.slice(0, seriesLimit(colors));
  // Each axis has its own scale, so measures of different size stay readable; every shape shares them.
  const indicator = axes.map((name, index) => {
    const values = shapes.map((shape) => shape.values[index]).filter((value): value is number => value !== null);
    const lowest = Math.min(0, ...values);
    return { name, min: lowest, max: roundedUp(Math.max(...values, lowest + 1)) };
  });
  const fill = spec.options?.fill;
  const series: RadarSeriesOption = {
    type: "radar",
    symbol: spec.options?.markers === false ? "none" : "circle",
    symbolSize: MARKER_SIZE,
    lineStyle: { width: sized(LINE_WIDTHS, spec.options?.lineWidth, "normal") },
    areaStyle: fill === false ? undefined : { opacity: fill ? RADAR_FILL : RADAR_TINT },
    label: { show: spec.options?.valueLabels ?? false, color: theme.textMuted },
    data: shown.map((shape) => ({
      name: shape.name,
      value: shape.values.filter((value) => value !== null),
      tooltip: itemTooltip(shape.name, axes.map((axis, index) => [axis, shape.values[index] ?? null, units[index]]), text.locale),
    })),
  };
  const multiple = shown.length > 1;
  return {
    option: {
      ...base,
      tooltip: { trigger: "item" },
      legend: legend(spec, theme, multiple),
      radar: {
        indicator,
        center: ["50%", multiple ? "56%" : "52%"],
        radius: multiple ? "66%" : "72%",
        axisName: { color: theme.textMuted },
        axisLine: { lineStyle: { color: theme.axis } },
        splitLine: { lineStyle: { color: theme.grid } },
        splitArea: { show: false },
      },
      series: [series],
    },
    omittedSeries: Math.max(0, shapes.length - seriesLimit(colors)),
    incompleteShapes: shaped.shapes.length - shapes.length,
  };
}

/** The five numbers come from the query, in order: nothing is computed from rows here. */
function boxplot(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  if (spec.yFields.length !== 5) return null;
  const x = spec.xField;
  const axisLabels = x ? spec.rows.map((row) => categoryText(row[x], x, text)) : [""];
  // The default tooltip would show ECharts' own names for the five values.
  const details = (row: Record<string, unknown>, name: string) => [
    ...(name ? [escapeHtmlTemplate(name)] : []),
    ...spec.yFields.map((field) => `${escapeHtmlTemplate(label(spec, field))}: ${escapeHtmlTemplate(formatMeasure(numberOrNull(row[field]) ?? 0, spec.units?.[field], text.locale))}`),
  ].join("<br/>");
  const series: BoxplotSeriesOption = {
    type: "boxplot",
    name: spec.title,
    boxWidth: BOX_WIDTHS,
    data: spec.rows.map((row, index) => ({
      value: spec.yFields.map((field) => numberOrNull(row[field]) ?? 0),
      tooltip: { formatter: details(row, axisLabels[index] ?? "") },
    })),
    itemStyle: { color: theme.surface, borderColor: colors[0], borderWidth: LINE_WIDTH },
  };
  return {
    option: {
      ...base,
      grid: plotArea(Boolean(legend(spec, theme, false).show)),
      tooltip: { trigger: "item" },
      legend: legend(spec, theme, false),
      xAxis: { type: "category", data: axisLabels, ...axisName(x ? label(spec, x) : "", false), ...axisStyle(theme, false) },
      yAxis: {
        type: "value", scale: true, ...axisStyle(theme, spec.options?.gridlines ?? true),
        ...unitAxisLabel(spec.yFields.map((field) => spec.units?.[field]), axisStyle(theme, spec.options?.gridlines ?? true).axisLabel),
      },
      series: [series],
    },
    omittedSeries: 0,
  };
}

/** 계약 밖 값(예전·손상된 결과, prototype 키 포함)은 기본값으로: 표에 자기 키로 있는 값만 쓴다. */
function sized<K extends string, V>(table: Record<K, V>, value: unknown, fallback: K): V {
  return typeof value === "string" && Object.prototype.hasOwnProperty.call(table, value) ? table[value as K] : table[fallback];
}

/** 선의 모양(선·영역·콤보): 굵기, 곡선, 계단(곡선과 함께 오면 계단이 우선), 점 표식(지정이 없으면 점이 24개 이하일 때만). */
function lineLook(spec: ChartSpec, points: number): { width: number; smooth: boolean; step: "middle" | false; showSymbol: boolean } {
  const step = spec.options?.step === true;
  return {
    width: sized(LINE_WIDTHS, spec.options?.lineWidth, "normal"),
    smooth: !step && spec.options?.smooth === true,
    step: step ? "middle" : false,
    showSymbol: spec.options?.markers ?? points <= 24,
  };
}

/**
 * 100% 누적: 범주(같은 위치의 값)마다 계열 값을 그 합에 대한 %로. 음수가 있는 결과는 sidecar가 거절한다;
 * 예전·손상된 spec에서 음수가 오면 그 범주는 비운다(부호를 지우지 않는다). 합이 0이어도 비운다.
 */
function percentShares<T extends { values: (number | null)[] }>(series: T[]): T[] {
  const length = Math.max(0, ...series.map((item) => item.values.length));
  const negative = Array.from({ length }, (_, index) => series.some((item) => (item.values[index] ?? 0) < 0));
  const totals = Array.from({ length }, (_, index) => series.reduce((sum, item) => sum + (item.values[index] ?? 0), 0));
  return series.map((item) => ({
    ...item,
    values: item.values.map((value, index) => value === null || negative[index] || totals[index] === 0 ? null : Math.round((value / totals[index]) * 1000) / 10),
  }));
}

/** 범주 축에서 결과 순서대로의 값(행이 없으면 null). */
function columnValues(spec: ChartSpec, x: string, keys: string[], measure: string): (number | null)[] {
  return keys.map((key) => numberOrNull(spec.rows.find((row) => categoryKey(row[x]) === key)?.[measure]));
}

/** 범주 축(막대가 칸을 차지한다). */
function categoryAxis(spec: ChartSpec, theme: ChartTheme, labels: string[], x: string) {
  return { type: "category" as const, data: labels, ...axisName(label(spec, x), false), boundaryGap: true, ...axisStyle(theme, false) };
}

/** 콤보: 막대 측정값과 선 측정값을 한 범주 축에. 보조 축은 spec이 정했을 때만(사용자 요청, 또는 크기가 크게 다른 두 값. 선이 오른쪽 축). */
function combo(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  const x = spec.xField;
  if (!x || spec.yFields.length < 2) return null;
  const axis = categories(spec, x, text);
  const lines = new Set(spec.encoding?.lines?.length ? spec.encoding.lines : spec.yFields.slice(1));
  const measures = spec.yFields.slice(0, seriesLimit(colors));
  const barMeasures = measures.filter((measure) => !lines.has(measure));
  const lineMeasures = measures.filter((measure) => lines.has(measure));
  const secondary = spec.options?.secondaryAxis === true && barMeasures.length > 0 && lineMeasures.length > 0;
  const valueLabels = spec.options?.valueLabels ?? false;
  const gridlines = spec.options?.gridlines ?? true;
  const barWidth = sized(BAR_WIDTHS, spec.options?.barWidth, "normal");
  const look = lineLook(spec, axis.keys.length);
  const series = measures.map((measure): BarSeriesOption | LineSeriesOption => {
    const values = columnValues(spec, x, axis.keys, measure);
    const data = valueLabels ? labelledValues(values, spec.units?.[measure], text.locale) : values;
    const shared = { name: label(spec, measure), data, labelLayout: { hideOverlap: true }, emphasis: { focus: "series" as const } };
    if (lines.has(measure)) {
      return {
        ...shared, type: "line", yAxisIndex: secondary ? 1 : 0, lineStyle: { width: look.width }, symbolSize: MARKER_SIZE,
        showSymbol: look.showSymbol, smooth: look.smooth, step: look.step, label: { show: valueLabels, position: "top", color: theme.textMuted },
      };
    }
    return {
      ...shared, type: "bar", yAxisIndex: 0, ...barWidth, itemStyle: { borderRadius: [BAR_RADIUS, BAR_RADIUS, 0, 0] },
      label: { show: valueLabels, position: "top", color: theme.textMuted },
    };
  });
  const names = (fields: string[]) => fields.length === 1 ? label(spec, fields[0]) : "";
  const unitsOf = (fields: string[]) => fields.map((field) => spec.units?.[field]);
  const left = {
    type: "value" as const, ...axisName(secondary ? names(barMeasures) : names(measures), true), ...axisStyle(theme, gridlines),
    ...unitAxisLabel(unitsOf(secondary ? barMeasures : measures), axisStyle(theme, gridlines).axisLabel),
  };
  const right = {
    type: "value" as const, position: "right" as const, ...axisName(names(lineMeasures), true), ...axisStyle(theme, false),
    ...unitAxisLabel(unitsOf(lineMeasures), axisStyle(theme, false).axisLabel),
  };
  const shown = legend(spec, theme, true);
  return {
    option: {
      ...base,
      grid: plotArea(Boolean(shown.show)),
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
      legend: shown,
      xAxis: categoryAxis(spec, theme, axis.labels, x),
      yAxis: secondary ? [left, right] : left,
      series,
    },
    omittedSeries: spec.yFields.length - measures.length,
    valueUnits: unitsOf(measures),
  };
}

/** 파레토: 값이 큰 순서의 막대(sidecar가 정렬)와 누적 비율 선(오른쪽 0~100% 축, 파레토의 정의). */
function pareto(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  const x = spec.xField;
  const y = spec.yFields[0];
  if (!x || !y) return null;
  const axis = categories(spec, x, text);
  const values = columnValues(spec, x, axis.keys, y);
  const total = values.reduce<number>((sum, value) => sum + (value ?? 0), 0);
  if (total <= 0) return null;
  let running = 0;
  const shares = values.map((value) => {
    running += value ?? 0;
    return Math.round((running / total) * 1000) / 10;
  });
  const valueLabels = spec.options?.valueLabels ?? false;
  const shareName = text.locale === "ko" ? "누적 비율" : "Cumulative share";
  const shown = legend(spec, theme, true);
  const bars: BarSeriesOption = {
    type: "bar", name: label(spec, y), ...sized(BAR_WIDTHS, spec.options?.barWidth, "normal"),
    data: valueLabels ? labelledValues(values, spec.units?.[y], text.locale) : values,
    itemStyle: { color: colors[0], borderRadius: [BAR_RADIUS, BAR_RADIUS, 0, 0] },
    label: { show: valueLabels, position: "top", color: theme.textMuted }, labelLayout: { hideOverlap: true },
  };
  const line: LineSeriesOption = {
    type: "line", name: shareName, yAxisIndex: 1, data: valueLabels ? labelledValues(shares, "%", text.locale) : shares,
    lineStyle: { width: LINE_WIDTH }, itemStyle: { color: colors[1] ?? colors[0] }, symbolSize: MARKER_SIZE,
    showSymbol: shares.length <= 24, label: { show: valueLabels, position: "top", color: theme.textMuted }, labelLayout: { hideOverlap: true },
  };
  const gridlines = spec.options?.gridlines ?? true;
  return {
    option: {
      ...base,
      grid: plotArea(Boolean(shown.show)),
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
      legend: shown,
      xAxis: categoryAxis(spec, theme, axis.labels, x),
      yAxis: [
        { type: "value", ...axisName(label(spec, y), true), ...axisStyle(theme, gridlines), ...unitAxisLabel([spec.units?.[y]], axisStyle(theme, gridlines).axisLabel) },
        { type: "value", position: "right", min: 0, max: 100, ...axisStyle(theme, false), ...unitAxisLabel(["%"], axisStyle(theme, false).axisLabel) },
      ],
      series: [bars, line],
    },
    omittedSeries: 0,
    valueUnits: [spec.units?.[y], "%"],
  };
}

/**
 * 폭포: 단계별 증감을 앞 단계의 누적 위에 떠 있는 막대로, 끝에 합계 막대. 누적이 0을 지나도 맞게 그리도록
 * 투명한 받침(누적의 낮은 쪽)과 보이는 막대(낮은 쪽에서 높은 쪽)를 부호와 관계없이 쌓는다(stackStrategy "all").
 * 증가·감소·합계는 색과 범례 이름으로 구분하고, 라벨·툴팁은 부호 있는 증감을 보인다.
 */
function waterfall(spec: ChartSpec, theme: ChartTheme, colors: string[], base: ChartOption, text: Labels): BuiltChart | null {
  const x = spec.xField;
  const y = spec.yFields[0];
  if (!x || !y) return null;
  const axis = categories(spec, x, text);
  const values = columnValues(spec, x, axis.keys, y);
  if (values.length === 0 || values.some((value) => value === null)) return null;
  const korean = text.locale === "ko";
  const names = { increase: korean ? "증가" : "Increase", decrease: korean ? "감소" : "Decrease", total: korean ? "합계" : "Total" };
  const unit = spec.units?.[y];
  const valueLabels = spec.options?.valueLabels ?? false;
  const point = (size: number, shown: number, name: string) => ({
    value: size,
    label: { formatter: valueText(shown, unit, text.locale) },
    tooltip: { formatter: `${escapeHtmlTemplate(name)}: ${escapeHtmlTemplate(formatMeasure(shown, unit, text.locale))}` },
  });
  // 쌓기에서 빈 칸(null)은 그 위에 쌓인 계열을 끊는다(위 계열이 그려지지 않음). 빈 칸은 라벨 없는 높이 0으로 둔다.
  type Step = ReturnType<typeof point> | { value: 0; label: { show: false } };
  const empty = (): Step => ({ value: 0, label: { show: false } });
  const supports: number[] = [];
  const increases: Step[] = [];
  const decreases: Step[] = [];
  const totals: Step[] = [];
  let running = 0;
  values.forEach((value, index) => {
    const change = value as number;
    const next = running + change;
    supports.push(Math.min(running, next));
    (change >= 0 ? increases : decreases).push(point(Math.abs(change), change, axis.labels[index]));
    (change >= 0 ? decreases : increases).push(empty());
    totals.push(empty());
    running = next;
  });
  supports.push(Math.min(0, running));
  increases.push(empty());
  decreases.push(empty());
  totals.push(point(Math.abs(running), running, names.total));
  const barWidth = sized(BAR_WIDTHS, spec.options?.barWidth, "normal");
  const step = (name: string, data: Step[], color: string): BarSeriesOption => ({
    type: "bar", name, data, stack: "waterfall", stackStrategy: "all", ...barWidth,
    itemStyle: { color, borderRadius: BAR_RADIUS }, label: { show: valueLabels, position: "top", color: theme.textMuted }, labelLayout: { hideOverlap: true },
  });
  const support: BarSeriesOption = {
    type: "bar", name: "", data: supports, stack: "waterfall", stackStrategy: "all", ...barWidth, silent: true, tooltip: { show: false },
    itemStyle: { color: "transparent", borderColor: "transparent" }, emphasis: { disabled: true },
  };
  const shown = { ...legend(spec, theme, true), data: [names.increase, names.decrease, names.total] };
  return {
    option: {
      ...base,
      grid: plotArea(Boolean(shown.show)),
      tooltip: { trigger: "item" },
      legend: shown,
      xAxis: categoryAxis(spec, theme, [...axis.labels, names.total], x),
      yAxis: {
        type: "value", ...axisName(label(spec, y), true), ...axisStyle(theme, spec.options?.gridlines ?? true),
        ...unitAxisLabel([unit], axisStyle(theme, spec.options?.gridlines ?? true).axisLabel),
      },
      series: [support, step(names.increase, increases, colors[0]), step(names.decrease, decreases, colors[1] ?? colors[0]), step(names.total, totals, theme.textMuted)],
    },
    omittedSeries: 0,
  };
}

/** 범주 이름 한 칸의 최소 너비(px): 이보다 좁으면 다 보이기를 포기하고 겹치는 이름을 숨긴다(툴팁에는 보인다). */
const MIN_CATEGORY_LABEL_WIDTH = 24;
/** 줄바꿈으로 보일 만큼 넓은 칸(px). 이보다 좁은데 한 줄에 안 들어가면 이름을 비스듬히 눕힌다. */
const WRAP_CATEGORY_LABEL_WIDTH = 56;
const CATEGORY_LABEL_FONT = 12;
const SMALL_CATEGORY_LABEL_FONT = 11;
/** 눕힌 이름의 각도와 최대 길이(px). */
const ROTATED_LABEL_DEGREES = 30;
const ROTATED_LABEL_WIDTH = CATEGORY_LABEL_WIDTH;
/** 세로 막대 등 가로 범주 축의 왼쪽 값 눈금·축 이름과 오른쪽 여백(px, 넉넉히 잡은 값). */
const CATEGORY_AXIS_MARGIN = 96;
/** 한글·한자·전각 등 글씨 크기만큼 넓은 글자. */
const WIDE_CHARACTER = /[\u1100-\u11ff\u2e80-\ua4cf\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]/;

/** 이름 하나를 한 줄로 쓸 때의 대략 너비(px): 넓은 글자는 글씨 크기만큼, 나머지는 그 0.6배. */
function labelWidth(text: string, fontSize: number): number {
  let width = 0;
  for (const character of text) width += WIDE_CHARACTER.test(character) ? fontSize : fontSize * 0.6;
  return width;
}

/**
 * 가로 범주 축의 이름을 건너뛰지 않게 그림 너비에 맞춘다(겹치는 이름을 숨기면 "CHANGED_MIND, SIZE_OR_FIT"처럼 하나 걸러
 * 빠지고, 말줄임하면 "경기…"처럼 이름을 알 수 없다). 범주 하나에 돌아가는 너비에 가장 긴 이름이 한 줄로 들어가면 그대로,
 * 한 단계 작은 글씨로 들어가면 작게, 띄어 쓴 이름은 넓은 칸에서 줄바꿈, 그래도 안 되면 비스듬히 눕힌다. 막대 차트와 히트맵에만 쓴다. 범주가 너무 많아 한 칸이
 * MIN_CATEGORY_LABEL_WIDTH보다 좁으면 원래대로 둔다. 너비를 모르면(0) 그대로. 원래 option은 바꾸지 않는다.
 */
export function fittedCategoryLabels(option: ChartOption, width: number): ChartOption {
  type Part = Record<string, unknown>;
  if (!(width > 0) || option.xAxis === undefined) return option;
  // 막대와 히트맵만(칸마다 이름이 있어야 읽는다): 선·영역의 범주 축(날짜 31개 등)은 눈금 이름을 건너뛰는 것이 보통이고, 모두 쓰면 오히려 읽기 어렵다.
  const series = (Array.isArray(option.series) ? option.series : [option.series]) as (Part | undefined)[];
  if (series.length === 0 || !series.every((item) => item?.type === "bar" || item?.type === "heatmap")) return option;
  const fit = (part: Part): Part => {
    const data = part.data;
    if (part.type !== "category" || !Array.isArray(data) || data.length === 0) return part;
    const slot = Math.floor((width - CATEGORY_AXIS_MARGIN) / data.length);
    if (slot < MIN_CATEGORY_LABEL_WIDTH) return part;
    const names = data.map((item) => String(item ?? ""));
    const longest = Math.max(...names.map((name) => labelWidth(name, CATEGORY_LABEL_FONT)));
    // 줄바꿈은 띄어 쓴 이름에서만: 한 단어("CHANGED_MIND")를 가운데서 자르면 읽기 어렵다.
    const spaced = names.some((name) => /\s/.test(name.trim()));
    const shown = { ...(part.axisLabel as Part | undefined), interval: 0, hideOverlap: false };
    let axisLabel: Part;
    if (longest <= slot) axisLabel = shown;
    else if (longest * (SMALL_CATEGORY_LABEL_FONT / CATEGORY_LABEL_FONT) <= slot) axisLabel = { ...shown, fontSize: SMALL_CATEGORY_LABEL_FONT };
    else if (slot >= WRAP_CATEGORY_LABEL_WIDTH && spaced) axisLabel = { ...shown, width: slot - 2, overflow: "break" };
    else axisLabel = { ...shown, rotate: ROTATED_LABEL_DEGREES, width: ROTATED_LABEL_WIDTH, overflow: "truncate" };
    return { ...part, axisLabel };
  };
  const parts = (Array.isArray(option.xAxis) ? option.xAxis : [option.xAxis]) as Part[];
  const fitted = parts.map(fit);
  if (fitted.every((part, index) => part === parts[index])) return option;
  return { ...option, xAxis: Array.isArray(option.xAxis) ? fitted : fitted[0] } as ChartOption;
}

/** 옆 이름(sideLabelRoom)이 그림에서 차지할 수 있는 너비 비율: 좁은 그림에서 이름이 도형 자리를 다 쓰지 않게 한다. */
const MAX_SIDE_LABEL_SHARE = 0.4;

/**
 * 깔때기·생키·트리 오른쪽의 이름 자리를 그림 너비에 맞춘다: 비율 상한보다 넓게 잡은 자리만 줄이고(NODE_LABEL_ROOM보다 좁히지 않는다)
 * 넘는 이름은 말줄임한다(툴팁에 전체가 보인다). 너비를 모르면(0) 그대로. 원래 option은 바꾸지 않는다.
 */
export function fittedSideLabels(option: ChartOption, width: number): ChartOption {
  type Part = Record<string, unknown>;
  if (!(width > 0)) return option;
  const room = Math.max(NODE_LABEL_ROOM, Math.floor(width * MAX_SIDE_LABEL_SHARE));
  const fit = (part: Part): Part => {
    if (!["funnel", "sankey", "tree"].includes(String(part.type)) || typeof part.right !== "number" || part.right <= room) return part;
    const narrowed = (label: unknown) => ({ ...(label as Part | undefined), width: room - SIDE_LABEL_GAP });
    const leaves = part.leaves as Part | undefined;
    return part.type === "tree"
      ? { ...part, right: room, leaves: { ...leaves, label: narrowed(leaves?.label) } }
      : { ...part, right: room, label: narrowed(part.label) };
  };
  const series = (Array.isArray(option.series) ? option.series : [option.series]) as (Part | undefined)[];
  const fitted = series.map((part) => part && fit(part));
  if (fitted.every((part, index) => part === series[index])) return option;
  return { ...option, series: Array.isArray(option.series) ? fitted : fitted[0] } as ChartOption;
}

/** 범례 항목 하나에서 이름 밖의 너비(px): 표식 12, 표식과 이름 사이 5, 항목 사이 10. */
const LEGEND_ITEM_EXTRA = 27;
/** 범례의 좌우 안쪽 여백 합과, 두 줄째부터 한 줄이 더 쓰는 높이(px). */
const LEGEND_PADDING = 10;
const LEGEND_ROW = 24;
/** 범례가 차지할 수 있는 그림 높이의 비율. 넘으면 이름을 줄여 줄 수를 줄인다. */
const MAX_LEGEND_SHARE = 1 / 3;
/** 줄인 범례 이름의 최소 너비(px). */
const MIN_LEGEND_NAME_WIDTH = 40;

/**
 * 범례는 한 줄 자리(LEGEND_ROOM)만 비워 두므로, 한 줄을 넘으면 줄 수만큼 그림을 내려 도형·라벨과 겹치지 않게 한다. 항목은 언제나 모두
 * 보인다(넘겨 보는 범례의 단추는 키보드로 누를 수 없다). 범례가 그림의 MAX_LEGEND_SHARE보다 높아지면 한 줄에 둘, 셋씩 들어가게 긴 이름을
 * 말줄임한다(툴팁에 전체가 보인다). 크기를 모르면(0) 그대로. 원래 option은 바꾸지 않는다.
 */
export function fittedLegend(option: ChartOption, width: number, height: number): ChartOption {
  type Part = Record<string, unknown>;
  const shown = option.legend as Part | undefined;
  if (!(width > 0) || !(height > 0) || !shown || Array.isArray(shown) || shown.show === false) return option;
  const series = (Array.isArray(option.series) ? option.series : [option.series]) as (Part | undefined)[];
  const named = (part: Part | undefined) => (part?.type === "pie" || part?.type === "radar") && Array.isArray(part.data) ? part.data.map((item: Part) => item.name) : [part?.name];
  const names = unique((Array.isArray(shown.data) ? shown.data : series.flatMap(named)).map((name) => String(name ?? "")));
  const widths = names.map((name) => Math.ceil(labelWidth(name, CATEGORY_LABEL_FONT)));
  const across = width - LEGEND_PADDING;
  const rowsAt = (limit: number) => {
    let rows = 1;
    let used = 0;
    for (const name of widths) {
      const item = Math.min(name, limit) + LEGEND_ITEM_EXTRA;
      if (used > 0 && used + item > across) { rows += 1; used = 0; }
      used += item;
    }
    return rows;
  };
  const limitFor = (perRow: number) => Math.floor(across / perRow) - LEGEND_ITEM_EXTRA;
  let perRow = 1;
  while (rowsAt(limitFor(perRow)) * LEGEND_ROW > Math.max(LEGEND_ROOM, height * MAX_LEGEND_SHARE) && limitFor(perRow + 1) >= MIN_LEGEND_NAME_WIDTH) perRow += 1;
  const limit = Math.max(MIN_LEGEND_NAME_WIDTH, limitFor(perRow));
  const extra = (rowsAt(limit) - 1) * LEGEND_ROW;
  const truncated = widths.some((name) => name > limit);
  if (extra === 0 && !truncated) return option;
  const legendPart = truncated ? { ...shown, textStyle: { ...(shown.textStyle as Part | undefined), width: limit, overflow: "truncate" } } : shown;
  return { ...loweredPlot(option, extra, width, height), legend: legendPart } as ChartOption;
}

/** 그림(축 영역, 원, 레이더)을 위에서 `extra`px만큼 내리고 남은 높이에 맞춘 option. */
function loweredPlot(option: ChartOption, extra: number, width: number, height: number): ChartOption {
  type Part = Record<string, unknown>;
  const each = (value: unknown, change: (part: Part) => Part) =>
    value === undefined ? undefined : Array.isArray(value) ? value.map((part) => change(part as Part)) : change(value as Part);
  const down = (value: unknown) => typeof value === "number" ? value + extra : value;
  const share = (value: unknown) => parseFloat(String(value)) / 100;
  const left = Math.max(0, height - extra);
  const part: Part = {
    ...option,
    series: each(option.series, (item) => item.type === "pie" ? { ...item, top: extra } : item),
  };
  if (option.grid !== undefined) {
    part.grid = each(option.grid, (grid) => ({ ...grid, top: down(grid.top), outerBounds: { ...(grid.outerBounds as Part | undefined), top: down((grid.outerBounds as Part | undefined)?.top) } }));
  }
  if (option.radar !== undefined) {
    part.radar = each(option.radar, (radar) => {
      const [x, y] = radar.center as [unknown, unknown];
      return { ...radar, center: [x, Math.round(extra + left * share(y))], radius: Math.round((Math.min(width, left) / 2) * share(radar.radius)) };
    });
  }
  return part as ChartOption;
}

/** 원·도넛 지시선의 길이(px): ECharts 기본(꺾기 전 15 + 가로 30)과, 자리가 모자랄 때의 짧은 선. */
const PIE_LINE = { length: 15, length2: 30 };
const SHORT_PIE_LINE = { length: 10, length2: 8 };
/** 지시선과 이름 사이, 이름과 그림 가장자리 사이의 여백 합(px). */
const PIE_LABEL_GAP = 16;
/** 이름 자리를 내느라 원을 줄여도 이 비율(그림 짧은 변의 절반 대비)보다 작게 하지 않는다. */
const MIN_PIE_RADIUS = 0.4;

/**
 * 원·도넛의 바깥 이름이 "…"로 잘리지 않게 그림 크기에 맞춘다. 원이 기본 크기일 때 가장 긴 이름이 옆에 들어가면 그대로,
 * 아니면 지시선을 줄이고 원을 이름이 들어갈 만큼 작게 그린다. 더 줄일 수 없는 좁은 그림에서는 이름을 줄바꿈한다(자르지 않음).
 * 크기를 모르면(0) 그대로. 원래 option은 바꾸지 않는다.
 */
export function fittedPieLabels(option: ChartOption, width: number, height: number): ChartOption {
  type Part = Record<string, unknown>;
  if (!(width > 0) || !(height > 0)) return option;
  const series = (Array.isArray(option.series) ? option.series : [option.series]) as (Part | undefined)[];
  if (series.length !== 1 || series[0]?.type !== "pie") return option;
  const part = series[0];
  const radii = (Array.isArray(part.radius) ? part.radius : [part.radius]).map((value) => parseFloat(String(value)) / 100);
  const outerRatio = radii[radii.length - 1];
  const data = (Array.isArray(part.data) ? part.data : []) as { name?: unknown; label?: { formatter?: unknown } }[];
  if (!(outerRatio > 0) || data.length === 0) return option;
  const longest = Math.max(...data.map((item) => labelWidth(String(item.label?.formatter ?? item.name ?? ""), CATEGORY_LABEL_FONT)));
  // 범례 때문에 내린 만큼(fittedLegend) 원이 쓸 높이가 작다.
  const half = Math.min(width, height - (typeof part.top === "number" ? part.top : 0)) / 2;
  const outer = half * outerRatio;
  const room = (line: typeof PIE_LINE) => width / 2 - line.length - line.length2 - PIE_LABEL_GAP - longest;
  if (outer <= room(PIE_LINE)) return option;
  const radius = Math.floor(Math.max(half * MIN_PIE_RADIUS, Math.min(outer, room(SHORT_PIE_LINE))));
  const fitted = {
    ...part,
    radius: radii.length > 1 ? [Math.floor(radius * (radii[0] / outerRatio)), radius] : radius,
    labelLine: { ...(part.labelLine as Part | undefined), ...SHORT_PIE_LINE },
    label: { ...(part.label as Part | undefined), overflow: "break" },
  };
  return { ...option, series: Array.isArray(option.series) ? [fitted] : fitted } as ChartOption;
}

/**
 * 작은 예시 그림(차트 종류 팝업의 목록)용으로 option을 줄인다: 축 이름·눈금 글자·값 라벨·범례·색 막대를 숨기고 여백을 줄인다.
 * 모양(막대 두께, 선, 채우기 등)은 그대로 두어 저장한 모양이 그림에 보인다. 원래 option은 바꾸지 않는다.
 */
export function compactOption(option: ChartOption): ChartOption {
  type Part = Record<string, unknown>;
  const each = (value: unknown, change: (part: Part) => Part) =>
    value === undefined ? undefined : Array.isArray(value) ? value.map((part) => change(part as Part)) : change(value as Part);
  const axis = (part: Part): Part => ({ ...part, name: "", axisLabel: { ...(part.axisLabel as Part | undefined), show: false } });
  return {
    ...option,
    legend: { show: false },
    grid: option.grid ? { left: 4, right: 4, top: 6, bottom: 4, containLabel: false } : undefined,
    xAxis: each(option.xAxis, axis),
    yAxis: each(option.yAxis, axis),
    radar: each(option.radar, (part) => ({ ...part, axisName: { show: false }, radius: "80%", center: ["50%", "50%"] })),
    visualMap: each(option.visualMap, (part) => ({ ...part, show: false })),
    series: each(option.series, (part) => ({ ...part, label: { ...(part.label as Part | undefined), show: false }, labelLine: { show: false } })),
  } as ChartOption;
}

/**
 * tooltip 값 서식을 계열마다 붙인다(`BuiltChart.valueUnits`). option에 함수가 들어가는 유일한 곳이며 그리기 직전에만 쓴다:
 * 표·답과 같은 `formatMeasure`(반올림, 천 단위 묶음, 단위)이고, 0~1 비율은 이미 100을 곱한 값이다(`shownSpec`). 원래 option은 바꾸지 않는다.
 */
export function withValueFormatters(option: ChartOption, units: (string | undefined)[] | undefined, locale: AppLocale): ChartOption {
  if (!units || !Array.isArray(option.series)) return option;
  type Part = Record<string, unknown>;
  const series = option.series.map((part, index) => {
    if (index >= units.length) return part;
    const valueFormatter = (value: unknown) => typeof value === "number" && Number.isFinite(value) ? formatMeasure(value, units[index], locale) : NULL_DISPLAY;
    return { ...part, tooltip: { ...((part as Part).tooltip as Part | undefined), valueFormatter } };
  });
  return { ...option, series } as ChartOption;
}

/** 글자를 줄이는 기준이 되는 그림 칸(대시보드 기본 카드 6칸 × 4줄의 그림 자리쯤)과 가장 작은 비율. */
const FONT_REFERENCE_WIDTH = 480;
const FONT_REFERENCE_HEIGHT = 240;
export const FONT_SCALE_LEAST = 0.65;
/** ECharts가 축 글자·범례에 스스로 쓰는 글자 크기(px): 따로 정하지 않은 곳도 같은 비율로 줄이려고 명시한다. */
const ECHARTS_DEFAULT_FONT = 12;

/**
 * 그림 칸 크기에 맞춘 글자 비율: 기준 칸 대비 가로·세로 비의 기하 평균(넓고 낮은 카드는 거의 그대로), 1을 넘지 않고
 * FONT_SCALE_LEAST보다 작지 않다. 크기를 아직 모르면 1.
 */
export function chartFontScale(width: number, height: number): number {
  if (!(width > 0) || !(height > 0)) return 1;
  const scale = Math.sqrt((width / FONT_REFERENCE_WIDTH) * (height / FONT_REFERENCE_HEIGHT));
  return Math.max(FONT_SCALE_LEAST, Math.min(1, scale));
}

/**
 * 그림의 모든 글자 크기를 `scale`배로(대시보드 카드처럼 칸이 작아진 그림). 정한 `fontSize`는 모두 곱하고, ECharts가 기본값을 쓰는
 * 축 글자·축 이름·범례·색 막대·레이더 축 이름은 기본 크기에 곱한 값을 명시한다. 툴팁 글자는 그대로 둔다. scale이 1 이상이면 그대로.
 */
export function scaledFonts(option: ChartOption, scale: number): ChartOption {
  if (!(scale < 1)) return option;
  type Part = Record<string, unknown>;
  const scaled = (size: number) => Math.round(size * scale * 10) / 10;
  const walk = (value: unknown): unknown => {
    if (Array.isArray(value)) return value.map(walk);
    if (!value || typeof value !== "object") return value;
    const part: Part = {};
    for (const [key, child] of Object.entries(value as Part)) {
      if (key === "tooltip" || key === "dataset") part[key] = child;
      else if (key === "fontSize" && typeof child === "number") part[key] = scaled(child);
      else part[key] = walk(child);
    }
    return part;
  };
  const next = walk(option) as Part;
  const fallback = scaled(ECHARTS_DEFAULT_FONT);
  const withSize = (style: unknown): Part => {
    const part = (style ?? {}) as Part;
    return typeof part.fontSize === "number" ? part : { ...part, fontSize: fallback };
  };
  const each = (value: unknown, change: (part: Part) => Part) =>
    value === undefined ? undefined : Array.isArray(value) ? value.map((part) => change(part as Part)) : change(value as Part);
  for (const key of ["xAxis", "yAxis", "radiusAxis", "angleAxis", "singleAxis"]) {
    if (next[key] !== undefined) next[key] = each(next[key], (axis) => ({ ...axis, axisLabel: withSize(axis.axisLabel), nameTextStyle: withSize(axis.nameTextStyle) }));
  }
  if (next.legend !== undefined) next.legend = each(next.legend, (legend) => ({ ...legend, textStyle: withSize(legend.textStyle) }));
  if (next.visualMap !== undefined) next.visualMap = each(next.visualMap, (map) => ({ ...map, textStyle: withSize(map.textStyle) }));
  if (next.radar !== undefined) next.radar = each(next.radar, (radar) => ({ ...radar, axisName: withSize(radar.axisName) }));
  return next as ChartOption;
}
