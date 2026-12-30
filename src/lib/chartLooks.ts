import type { ChartKind, ChartOptions, ChartStyleOptions } from "../types/domain";

/**
 * 차트 모양 옵션 목록(sidecar `chart_styles.LOOK_OPTIONS`, Rust 저장 검사와 같은 목록; tests/fixtures/contracts/chart-look-options.json).
 * 데이터를 바꾸지 않는 표시 옵션이며 종류마다 쓸 수 있는 것이 정해져 있다. 차트 종류 팝업과 결과 차트 모양 편집이 이 목록으로 조정 칸을 만든다.
 */
export type LookKey = keyof ChartStyleOptions;
export type LookValues = "bool" | "colors" | readonly string[];
export type LookOption = { key: LookKey; values: LookValues; kinds: readonly ChartKind[]; label: { ko: string; en: string } };

const BAR_KINDS: readonly ChartKind[] = ["bar", "combo", "pareto", "waterfall"];
const LINE_KINDS: readonly ChartKind[] = ["line", "area", "combo"];
const AXIS_KINDS: readonly ChartKind[] = ["bar", "line", "area", "scatter", "histogram", "boxplot", "combo", "pareto", "waterfall"];
const DRAWN_KINDS: readonly ChartKind[] = [
  "bar", "line", "area", "pie", "scatter", "heatmap", "treemap", "sunburst", "tree", "sankey", "funnel", "radar", "gauge",
  "histogram", "boxplot", "combo", "pareto", "waterfall",
];
const SIZES = ["thin", "normal", "thick"] as const;
/** 범례를 그리지 않는 종류(sidecar `_NO_LEGEND_KINDS`). */
const NO_LEGEND_KINDS: readonly ChartKind[] = ["heatmap", "funnel", "treemap", "sunburst", "tree", "sankey", "gauge"];

export const LOOK_OPTIONS: readonly LookOption[] = [
  { key: "barWidth", values: SIZES, kinds: BAR_KINDS, label: { ko: "막대 두께", en: "bar width" } },
  { key: "lineWidth", values: SIZES, kinds: [...LINE_KINDS, "radar"], label: { ko: "선 굵기", en: "line width" } },
  { key: "markers", values: "bool", kinds: [...LINE_KINDS, "radar"], label: { ko: "점 표식", en: "point markers" } },
  { key: "smooth", values: "bool", kinds: LINE_KINDS, label: { ko: "곡선", en: "smooth lines" } },
  { key: "step", values: "bool", kinds: ["line", "area"], label: { ko: "계단형 선", en: "stepped lines" } },
  { key: "pointSize", values: ["small", "normal", "large"], kinds: ["scatter"], label: { ko: "점 크기", en: "point size" } },
  { key: "connectPoints", values: "bool", kinds: ["scatter"], label: { ko: "점 잇기", en: "connected points" } },
  { key: "fill", values: "bool", kinds: ["radar"], label: { ko: "채우기", en: "filled shapes" } },
  { key: "valueLabels", values: "bool", kinds: DRAWN_KINDS.filter((kind) => kind !== "boxplot" && kind !== "gauge"), label: { ko: "값 라벨", en: "value labels" } },
  { key: "legend", values: "bool", kinds: DRAWN_KINDS.filter((kind) => !NO_LEGEND_KINDS.includes(kind)), label: { ko: "범례", en: "legend" } },
  { key: "gridlines", values: "bool", kinds: AXIS_KINDS, label: { ko: "격자선", en: "gridlines" } },
  { key: "colors", values: "colors", kinds: DRAWN_KINDS, label: { ko: "색", en: "colors" } },
];

/** 그 차트 종류에서 바꿀 수 있는 모양 옵션. */
export function looksFor(kind: ChartKind): LookOption[] {
  return LOOK_OPTIONS.filter((option) => option.kinds.includes(kind));
}

/**
 * 옵션을 정하지 않았을 때 그 종류가 실제로 그리는 값(`chartOptions`의 기본값과 같다). 조정 칸은 "기본" 없이 두 값(또는 크기 셋) 중
 * 이 값이 골라진 채로 시작하고, 이 값을 다시 고르면 옵션을 지운다(그래서 자동 동작이 남는다).
 * 범례와 점 표식의 켜짐은 "필요할 때 보임"이다: 범례는 계열이 둘 이상일 때, 선의 점 표식은 점이 24개 이하일 때 그린다.
 * 방사형 채우기의 꺼짐은 옅은 바탕만 칠한 기본 모양이다(켜면 진하게 채운다).
 */
export function lookDefault(kind: ChartKind, key: Exclude<LookKey, "colors">): boolean | string {
  switch (key) {
    case "barWidth":
    case "lineWidth":
    case "pointSize":
      return "normal";
    case "valueLabels":
      return kind === "funnel";
    case "legend":
    case "gridlines":
    case "markers":
      return true;
    default:
      return false;
  }
}

/**
 * 종류마다 색을 쓰는 방식(엑셀의 "색 변경"처럼 종류에 맞춰 고른다). 저장 값은 그대로 색 목록(`colors`)이다.
 * - `palette`: 계열·항목마다 다른 색 → 색 구성(색 목록 전체)을 고른다.
 * - `single`: 색 하나로 그림(크기는 진하기·라벨로 구분) → 색 하나.
 * - `roles`: 색마다 맡은 역할이 있음 → 역할마다 색 하나(목록의 순서가 역할 순서). 폭포의 합계는 늘 회색이라 고르지 않는다.
 */
export type ColorPlan =
  | { type: "palette" }
  | { type: "single" }
  | { type: "roles"; roles: readonly { ko: string; en: string }[] };

const PALETTE_KINDS: readonly ChartKind[] = ["bar", "line", "area", "combo", "scatter", "radar", "pie", "treemap", "sunburst"];
const ROLE_NAMES: Partial<Record<ChartKind, readonly { ko: string; en: string }[]>> = {
  pareto: [{ ko: "막대", en: "Bars" }, { ko: "누적 비율 선", en: "Cumulative line" }],
  waterfall: [{ ko: "증가", en: "Increase" }, { ko: "감소", en: "Decrease" }],
};

export function colorPlanOf(kind: ChartKind): ColorPlan {
  const roles = ROLE_NAMES[kind];
  if (roles) return { type: "roles", roles };
  return PALETTE_KINDS.includes(kind) ? { type: "palette" } : { type: "single" };
}

/**
 * 고를 수 있는 색. dataviz 참조 팔레트의 여덟 색 중 라이트(#ffffff)·다크(#141f2d, #0f2442) 차트 바탕 모두에서 밝기 범위를 지키는 단계다.
 * 색 구성은 주 색(첫 색)마다 하나씩, 이웃한 색끼리 색각 이상 시뮬레이션 ΔE ≥ 8, 일반 시각 ΔE ≥ 15를 세 바탕 모두에서 통과한 순서만 쓴다
 * (dataviz `validate_palette.js`로 확인, 2026-12-18). 같은 색의 진하기 단계(엑셀의 단색형)는 계열 구분 기준을 넘지 못해 두지 않는다.
 * 순서를 바꾸면 검증을 다시 해야 한다.
 */
export const COLOR_SWATCHES = {
  blue: "#338ced", orange: "#e76624", aqua: "#00a888", yellow: "#d28e05", magenta: "#e24d8b", green: "#0aac23", violet: "#9887ef", red: "#eb6263",
} as const;
export type ColorName = keyof typeof COLOR_SWATCHES;

const ORDERS: Record<ColorName, readonly ColorName[]> = {
  blue: ["blue", "orange", "aqua", "yellow", "magenta", "green"],
  orange: ["orange", "blue", "aqua", "yellow", "magenta", "green"],
  aqua: ["aqua", "blue", "orange", "violet", "magenta", "green"],
  yellow: ["yellow", "blue", "orange", "aqua", "violet", "magenta"],
  magenta: ["magenta", "blue", "orange", "aqua", "violet", "green"],
  green: ["green", "blue", "orange", "aqua", "yellow", "magenta"],
  violet: ["violet", "orange", "blue", "yellow", "magenta", "green"],
  red: ["red", "blue", "orange", "aqua", "yellow", "violet"],
};

/** 주 색마다 하나인 색 구성(여섯 색, 앱 기본 색 구성과 같은 수라 그리는 계열 수가 줄지 않는다). */
export const COLOR_SCHEMES: readonly { lead: ColorName; colors: readonly string[] }[] = (Object.keys(ORDERS) as ColorName[])
  .map((lead) => ({ lead, colors: ORDERS[lead].map((name) => COLOR_SWATCHES[name]) }));

const HEX = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/;
/** sidecar `chart_styles.COLOR_NAMES`와 같은 기본 색 이름(정정에서 배운 색이 이름일 수 있다). */
const COLOR_NAMES = new Set(["black", "white", "gray", "grey", "red", "orange", "yellow", "green", "teal", "blue", "navy", "purple", "pink", "brown"]);
const isColor = (value: unknown) => typeof value === "string" && (HEX.test(value) || COLOR_NAMES.has(value));

/** 옵션 중 그 종류의 모양 옵션만, 값 모양이 맞는 것만(배치 옵션·목록 밖 값은 뺀다). */
export function lookOptionsOf(kind: ChartKind, options: ChartOptions | ChartStyleOptions | undefined): ChartStyleOptions {
  const looks: Record<string, unknown> = {};
  for (const option of looksFor(kind)) {
    const value = (options as Record<string, unknown> | undefined)?.[option.key];
    if (option.values === "bool" ? typeof value === "boolean"
      : option.values === "colors" ? Array.isArray(value) && value.length > 0 && value.every(isColor)
        : typeof value === "string" && option.values.includes(value)) {
      looks[option.key] = value;
    }
  }
  return looks as ChartStyleOptions;
}
