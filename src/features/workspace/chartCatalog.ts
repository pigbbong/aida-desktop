import type { AppLocale, ChartKind, ChartOptions, ChartSpec } from "../../types/domain";

/**
 * 차트 종류 팝업의 목록: AIDA가 그릴 수 있는 종류와 자주 쓰는 변형(가로·누적·100% 누적·도넛·버블·점을 잇는 분산형)을
 * 사용자가 질문에 쓸 이름과 작은 예시 그림으로 보인다. 예시는 고정된 작은 표본 데이터이며 실제 데이터와 관계없다.
 * 아직 그릴 수 없는 종류(지역 지도·주식형)는 넣지 않는다. 표(table)도 차트가 아니므로 넣지 않는다.
 */
export type ChartCatalogEntry = {
  id: string;
  /** 모양을 저장하는 단위(변형은 기본 종류의 모양을 쓴다). */
  kind: ChartKind;
  name: { ko: string; en: string };
  /** 변형을 만드는 배치 옵션(모양 옵션은 사용자가 조정한다). */
  layout?: ChartOptions;
};

export const CHART_CATALOG: readonly ChartCatalogEntry[] = [
  { id: "bar", kind: "bar", name: { ko: "막대", en: "Bar" } },
  { id: "horizontal-bar", kind: "bar", name: { ko: "가로 막대", en: "Horizontal bar" }, layout: { orientation: "horizontal" } },
  { id: "stacked-bar", kind: "bar", name: { ko: "누적 막대", en: "Stacked bar" }, layout: { stack: true } },
  { id: "percent-bar", kind: "bar", name: { ko: "100% 누적 막대", en: "100% stacked bar" }, layout: { stack: true, percent: true } },
  { id: "line", kind: "line", name: { ko: "선", en: "Line" } },
  { id: "area", kind: "area", name: { ko: "영역", en: "Area" } },
  { id: "percent-area", kind: "area", name: { ko: "100% 누적 영역", en: "100% stacked area" }, layout: { stack: true, percent: true } },
  { id: "combo", kind: "combo", name: { ko: "콤보(막대 + 선)", en: "Combo (bar + line)" } },
  { id: "pareto", kind: "pareto", name: { ko: "파레토", en: "Pareto" } },
  { id: "waterfall", kind: "waterfall", name: { ko: "폭포", en: "Waterfall" } },
  { id: "pie", kind: "pie", name: { ko: "원형", en: "Pie" } },
  { id: "donut", kind: "pie", name: { ko: "도넛", en: "Donut" }, layout: { donut: true } },
  { id: "scatter", kind: "scatter", name: { ko: "분산형", en: "Scatter" } },
  { id: "connected-scatter", kind: "scatter", name: { ko: "점을 잇는 분산형", en: "Connected scatter" }, layout: { connectPoints: true } },
  { id: "bubble", kind: "scatter", name: { ko: "버블", en: "Bubble" } },
  { id: "heatmap", kind: "heatmap", name: { ko: "히트맵", en: "Heatmap" } },
  { id: "histogram", kind: "histogram", name: { ko: "히스토그램", en: "Histogram" } },
  { id: "boxplot", kind: "boxplot", name: { ko: "상자 그림", en: "Box plot" } },
  { id: "radar", kind: "radar", name: { ko: "방사형", en: "Radar" } },
  { id: "funnel", kind: "funnel", name: { ko: "깔때기", en: "Funnel" } },
  { id: "treemap", kind: "treemap", name: { ko: "트리맵", en: "Treemap" } },
  { id: "sunburst", kind: "sunburst", name: { ko: "선버스트", en: "Sunburst" } },
  { id: "tree", kind: "tree", name: { ko: "트리", en: "Tree" } },
  { id: "sankey", kind: "sankey", name: { ko: "생키", en: "Sankey" } },
  { id: "gauge", kind: "gauge", name: { ko: "게이지", en: "Gauge" } },
  { id: "metric", kind: "metric", name: { ko: "지표 카드", en: "Metric card" } },
];

/** 같은 기본 종류의 이름(모양을 저장할 때 보이는 이름). */
export function kindName(kind: ChartKind, locale: AppLocale): string {
  return CHART_CATALOG.find((entry) => entry.id === kind || entry.kind === kind)?.name[locale] ?? kind;
}

const MONTHS = ["2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06"];
const MONTH_MEANING = { kind: "TIME", grain: "MONTH" } as const;

function spec(kind: ChartKind, rows: Record<string, unknown>[], roles: Partial<ChartSpec>): ChartSpec {
  return { kind, title: "", columns: Object.keys(rows[0] ?? {}), rows, xField: null, yFields: [], reason: "", fieldMeanings: {}, ...roles };
}

const categories = ["A", "B", "C", "D"];
const byCategory = (values: number[]) => categories.map((name, index) => ({ name, value: values[index] }));
const byMonth = (values: number[]) => MONTHS.map((month, index) => ({ month, value: values[index] }));
const grouped = () => categories.slice(0, 3).flatMap((name, index) => ["x", "y", "z"].map((group, part) => ({ name, group, value: [5, 3, 2][part] + index * (part + 1) })));
const monthGroups = () => MONTHS.flatMap((month, index) => ["x", "y", "z"].map((group, part) => ({ month, group, value: [6, 3, 2][part] + index * (2 - part) })));

/** 종류마다 작은 표본 결과로 만든 예시 spec(축 이름·범례 없이). 모양 옵션(`looks`)은 미리보기가 그 위에 얹는다. */
export function sampleSpec(entry: ChartCatalogEntry, looks: ChartOptions = {}): ChartSpec {
  const options: ChartOptions = { ...entry.layout, ...looks };
  const timed = { fieldMeanings: { month: MONTH_MEANING } };
  switch (entry.id) {
    case "bar":
    case "horizontal-bar":
      return spec("bar", byCategory([8, 5, 6, 3]), { xField: "name", yFields: ["value"], options });
    case "stacked-bar":
    case "percent-bar":
      return spec("bar", grouped(), { xField: "name", yFields: ["value"], encoding: { series: "group" }, options });
    case "line":
      return spec("line", byMonth([3, 5, 4, 6, 7, 6]), { xField: "month", yFields: ["value"], options, ...timed });
    case "area":
      return spec("area", byMonth([3, 5, 4, 6, 7, 6]), { xField: "month", yFields: ["value"], options, ...timed });
    case "percent-area":
      return spec("area", monthGroups(), { xField: "month", yFields: ["value"], encoding: { series: "group" }, options, ...timed });
    case "combo":
      return spec("combo", MONTHS.map((month, index) => ({ month, bars: [4, 6, 5, 7, 8, 7][index], line: [3, 4, 4, 6, 6, 8][index] })),
        { xField: "month", yFields: ["bars", "line"], encoding: { lines: ["line"] }, options, ...timed });
    case "pareto":
      return spec("pareto", byCategory([9, 5, 3, 1]), { xField: "name", yFields: ["value"], options });
    case "waterfall":
      return spec("waterfall", [{ step: "A", value: 6 }, { step: "B", value: 3 }, { step: "C", value: -4 }, { step: "D", value: 2 }],
        { xField: "step", yFields: ["value"], options });
    case "pie":
    case "donut":
      return spec("pie", byCategory([5, 3, 2, 1]), { xField: "name", yFields: ["value"], options });
    case "scatter":
    case "connected-scatter":
      return spec("scatter", [[1, 3], [2, 5], [3, 4], [4, 7], [5, 6]].map(([x, y]) => ({ x, y })), { xField: "x", yFields: ["y"], options });
    case "bubble":
      return spec("scatter", [[1, 3, 2], [2, 5, 6], [3, 4, 3], [4, 7, 9]].map(([x, y, size]) => ({ x, y, size })),
        { xField: "x", yFields: ["y"], encoding: { size: "size" }, options });
    case "heatmap":
      return spec("heatmap", ["A", "B", "C"].flatMap((row, index) => ["x", "y", "z"].map((column, part) => ({ row, column, value: (index + 1) * (part + 2) }))),
        { xField: "row", yFields: ["value"], encoding: { series: "column" }, options });
    case "histogram":
      return spec("histogram", ["0-10", "10-20", "20-30", "30-40", "40-50"].map((bin, index) => ({ bin, count: [2, 6, 9, 5, 1][index] })),
        { xField: "bin", yFields: ["count"], options });
    case "boxplot":
      return spec("boxplot", ["A", "B", "C"].map((name, index) => ({ name, low: 1 + index, q1: 3 + index, median: 5 + index, q3: 7 + index, high: 9 + index })),
        { xField: "name", yFields: ["low", "q1", "median", "q3", "high"], options });
    case "radar":
      return spec("radar", [{ name: "A", a: 8, b: 6, c: 7, d: 5 }, { name: "B", a: 5, b: 8, c: 4, d: 7 }], { xField: "name", yFields: ["a", "b", "c", "d"], options });
    case "funnel":
      return spec("funnel", byCategory([10, 7, 4, 2]), { xField: "name", yFields: ["value"], options });
    case "treemap":
    case "sunburst":
    case "tree":
      return spec(entry.kind, [{ top: "A", leaf: "a1", value: 5 }, { top: "A", leaf: "a2", value: 3 }, { top: "B", leaf: "b1", value: 4 }, { top: "B", leaf: "b2", value: 2 }],
        { yFields: ["value"], encoding: { hierarchy: ["top", "leaf"] }, options });
    case "sankey":
      return spec("sankey", [{ from: "A", to: "B", value: 5 }, { from: "A", to: "C", value: 3 }, { from: "B", to: "D", value: 4 }],
        { xField: "from", yFields: ["value"], encoding: { series: "to" }, options });
    case "gauge":
      return spec("gauge", [{ value: 72 }], { yFields: ["value"], units: { value: "%" }, options });
    default:
      return spec("metric", [{ value: 1280 }], { yFields: ["value"], options });
  }
}
