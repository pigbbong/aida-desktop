import { useEffect, useRef, useState, type RefObject } from "react";
import { init, use, type EChartsType } from "echarts/core";
import { CHART_MODULES } from "../../lib/chartModules";
import { formatMetric, localeTag, NULL_DISPLAY } from "../../lib/format";
import { chartFontScale, chartOption, compactOption, fittedCategoryLabels, fittedLegend, fittedPieLabels, fittedSideLabels, scaledFonts, withValueFormatters, type ChartTheme } from "../../lib/chartOptions";
import { columnDisplay, formatMeasure, shownMeasure } from "../../lib/resultDisplay";
import type { AppLocale, ChartSpec } from "../../types/domain";
import { periodText } from "./appliedPeriods";
import { translations, type Copy } from "./i18n";

use(CHART_MODULES);

const CHART_HEIGHT = 280;
const PALETTE_TOKENS = ["--chart-1", "--chart-2", "--chart-3", "--chart-4", "--chart-5", "--chart-6"];

/**
 * ChartSpec을 그린다(ui-foundation §9.2): metric card, 또는 option이 `chartOption`에서만 오는
 * ECharts SVG 차트. 색과 글꼴은 theme token에서 읽고 theme 변경을 따른다.
 */
/** `timeField`: 계획이 시간으로 묶은 결과 컬럼. 결과 의미(`spec.fieldMeanings`)가 없는 예전 결과에서만 쓴다. */
/** `height`: 그림 높이(px). 차트 종류 팝업의 작은 예시 그림, 대시보드 카드의 정한 높이처럼 기본과 다를 때만 준다. */
/** `compact`: 작은 예시 그림으로(축 글자·값 라벨·범례·캡션 없이, `compactOption`). */
/** `fill`: 그림이 감싼 칸의 남은 높이를 채운다(대시보드 카드처럼 카드 높이가 정해진 곳). 이때 `height`는 쓰지 않는다. */
export function ChartSpecRenderer({ spec, copy = translations.en, locale = "en", showTitle = true, timeField = null, height = CHART_HEIGHT, compact = false, fill = false }: {
  spec: ChartSpec; copy?: Copy; locale?: AppLocale; showTitle?: boolean; timeField?: string | null; height?: number; compact?: boolean; fill?: boolean;
}) {
  if (spec.kind === "metric") {
    const field = spec.yFields[0];
    const value = field ? spec.rows[0]?.[field] : undefined;
    const scale = field ? columnDisplay(spec, null).scales.get(field) : undefined;
    const unit = field ? spec.units?.[field] : undefined;
    const format = (number: number) => unit ? formatMeasure(number, unit, locale) : formatMetric(number, locale);
    const shown = typeof value === "number" && Number.isFinite(value) ? shownMeasure(value, scale) : null;
    const previous = spec.comparison && Number.isFinite(spec.comparison.value) ? shownMeasure(spec.comparison.value, scale) : null;
    const period = spec.comparison ? periodText(spec.comparison.periods[0], locale, copy) : null;
    const change = shown !== null && previous !== null ? metricChange(shown, previous, unit === "%" || scale !== undefined, locale) : null;
    return (
      <section className="chart chart-metric" aria-label={copy.chartLabel(spec.title)}>
        {showTitle && <p className="chart-title">{spec.title}</p>}
        <strong className="chart-metric-value">{shown !== null ? format(shown) : NULL_DISPLAY}</strong>
        {previous !== null && period && (
          <p className="chart-metric-compare" aria-label={copy.metricPreviousLabel} title={copy.metricPreviousPeriod(period)}>
            {change && <span className="chart-metric-change">{change}</span>}
            <span>{copy.metricPrevious(format(previous))}</span>
          </p>
        )}
      </section>
    );
  }
  return <EChart spec={spec} copy={copy} locale={locale} showTitle={showTitle} timeField={timeField} height={fill ? null : height} compact={compact} />;
}

/**
 * 이전 기간 대비 변화: 비율 값은 차이(%p), 그 밖에는 변화율(%). 이전 값이 0이면 변화율을 정할 수 없어 없다.
 * 오름·내림만 보이고 좋고 나쁨의 색은 쓰지 않는다(반품처럼 줄어야 좋은 지표도 있다).
 */
function metricChange(current: number, previous: number, rate: boolean, locale: AppLocale): string | null {
  const signed = (number: number, suffix: string) =>
    `${number > 0 ? "▲ +" : number < 0 ? "▼ " : ""}${number.toLocaleString(localeTag(locale), { maximumFractionDigits: 1 })}${suffix}`;
  if (rate) return signed(current - previous, "%p");
  if (previous === 0) return null;
  return signed(((current - previous) / Math.abs(previous)) * 100, "%");
}

/** `height`가 null이면 감싼 칸의 남은 높이를 채운다(크기는 ResizeObserver가 따라간다). */
function EChart({ spec, copy, locale, showTitle, timeField, height, compact }: {
  spec: ChartSpec; copy: Copy; locale: AppLocale; showTitle: boolean; timeField: string | null; height: number | null; compact: boolean;
}) {
  const host = useRef<HTMLDivElement>(null);
  const chart = useRef<EChartsType | null>(null);
  const themeKey = useThemeKey(host);
  const [omitted, setOmitted] = useState(0);
  const [incomplete, setIncomplete] = useState(0);
  const [drawable, setDrawable] = useState(true);
  const [width, setWidth] = useState(0);
  const [boxHeight, setBoxHeight] = useState(0);

  useEffect(() => {
    const node = host.current;
    if (!node) return;
    chart.current = init(node, null, height === null ? { renderer: "svg" } : { renderer: "svg", height });
    // 크기가 바뀌면 다시 그리고 범주·조각 이름을 새 크기에 맞춘다(fitted* 함수).
    const resize = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => {
      chart.current?.resize();
      setWidth(node.clientWidth);
      setBoxHeight(node.clientHeight);
    });
    resize?.observe(node);
    return () => {
      resize?.disconnect();
      chart.current?.dispose();
      chart.current = null;
    };
  }, []);

  useEffect(() => {
    const node = host.current;
    if (!node || !chart.current) return;
    const built = chartOption(spec, themeFrom(node), locale, timeField);
    setDrawable(built !== null);
    setOmitted(built?.omittedSeries ?? 0);
    setIncomplete(built?.incompleteShapes ?? 0);
    if (built) {
      const across = width || node.clientWidth;
      const tall = boxHeight || node.clientHeight;
      // 칸을 채우는 그림(대시보드 카드)은 칸이 작을수록 글자도 같은 비율로 줄인다(chartFontScale, 기본 카드 크기면 그대로).
      const fontScale = height === null ? chartFontScale(across, tall) : 1;
      const fitted = () => fittedSideLabels(fittedPieLabels(fittedLegend(fittedCategoryLabels(built.option, across), across, tall), across, tall), across);
      const shown = compact ? compactOption(built.option) : scaledFonts(fitted(), fontScale);
      // tooltip 값 서식(함수)은 마지막에 붙인다: 앞의 맞춤 단계는 데이터인 option만 다룬다.
      chart.current.setOption(withValueFormatters(shown, built.valueUnits, locale), { notMerge: true });
    }
    else chart.current.clear();
  }, [spec, locale, themeKey, timeField, compact, width, boxHeight, height]);

  // 정한 높이가 바뀌면 그림도 그 높이로(처음 높이는 init이 정한다). 칸을 채우는 그림은 ResizeObserver가 따라간다.
  useEffect(() => {
    if (height !== null) chart.current?.resize({ height });
  }, [height]);

  return (
    <section className={height === null ? "chart fill" : "chart"} aria-label={copy.chartLabel(spec.title)}>
      {showTitle && <p className="chart-title">{spec.title}</p>}
      <div ref={host} className="chart-echarts" role="img" aria-label={copy.chartPoints(spec.title, spec.rows.length)} style={height === null ? undefined : { height }} />
      {!drawable && <p className="chart-empty">{copy.noPlottableValues}</p>}
      {omitted > 0 && <small className="chart-caption">{copy.chartSeriesOmitted(omitted)}</small>}
      {incomplete > 0 && <small className="chart-caption">{copy.chartShapesIncomplete(incomplete)}</small>}
      {spec.truncated && <small className="chart-caption">{copy.chartPartial}</small>}
      {spec.unsupportedLooks?.length ? <small className="chart-caption">{copy.chartLooksUnsupported(spec.unsupportedLooks.join(", "))}</small> : null}
    </section>
  );
}

/** 앱이 theme을 바꿀 때 바뀐다(감싸는 앱 root의 `data-theme`). */
function useThemeKey(host: RefObject<HTMLElement | null>): string {
  const [key, setKey] = useState("");
  useEffect(() => {
    const root = host.current?.closest("[data-theme]");
    if (!root || typeof MutationObserver === "undefined") return;
    setKey(root.getAttribute("data-theme") ?? "");
    const observer = new MutationObserver(() => setKey(root.getAttribute("data-theme") ?? ""));
    observer.observe(root, { attributes: true, attributeFilter: ["data-theme"] });
    return () => observer.disconnect();
  }, [host]);
  return key;
}

function themeFrom(node: HTMLElement): ChartTheme {
  const styles = window.getComputedStyle(node);
  const token = (name: string) => styles.getPropertyValue(name).trim();
  return {
    palette: PALETTE_TOKENS.map(token).filter(Boolean),
    text: token("--text-primary"),
    textMuted: token("--text-secondary"),
    grid: token("--chart-grid"),
    axis: token("--chart-axis"),
    surface: token("--bg-surface"),
    fontFamily: token("--font-ui"),
    fontSize: Number.parseFloat(token("--font-xs")) || 12,
  };
}
