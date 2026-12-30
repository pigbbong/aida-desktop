/**
 * ChartSpecRenderer가 그린 차트를 내보내기용 PNG 바이트로 렌더링한다. 차트는
 * SVG(ECharts SVG renderer, 또는 예전 class 스타일 SVG)이며, 래스터화 전에 계산된 스타일을
 * inline으로 복사한다. 제목과 배경은 token에서 온다.
 * metric(단일 집계)은 SVG가 없으므로 텍스트로 그린다.
 */
const INLINE_PROPERTIES = [
  "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin", "opacity",
  "font-family", "font-size", "font-weight", "font-variant-numeric",
] as const;
/** 내보내는 이미지의 장치 픽셀 배율(고해상도 화면에서도 선명하게). */
const EXPORT_SCALE = 2;

function tokenPixels(styles: CSSStyleDeclaration, name: string): number {
  return Number.parseFloat(styles.getPropertyValue(name)) || 0;
}

function inlineStyles(source: Element, target: Element) {
  const computed = window.getComputedStyle(source);
  const style = INLINE_PROPERTIES.map((property) => `${property}:${computed.getPropertyValue(property)}`).join(";");
  target.setAttribute("style", style);
}

type Canvas = { canvas: HTMLCanvasElement; context: CanvasRenderingContext2D };

/** 위쪽에 `title`을 그린, `width` x `height` CSS 픽셀의 token 색 canvas. */
function titledCanvas(tokens: CSSStyleDeclaration, width: number, height: number, title: string): Canvas {
  const padding = tokenPixels(tokens, "--space-4");
  const canvas = document.createElement("canvas");
  canvas.width = Math.ceil(width * EXPORT_SCALE);
  canvas.height = Math.ceil(height * EXPORT_SCALE);
  const context = canvas.getContext("2d");
  if (!context) throw new Error("The chart could not be drawn.");
  context.scale(EXPORT_SCALE, EXPORT_SCALE);
  context.fillStyle = tokens.getPropertyValue("--bg-surface");
  context.fillRect(0, 0, width, height);
  context.fillStyle = tokens.getPropertyValue("--text-primary");
  context.font = font(tokens, "--weight-strong", "--font-lg");
  context.textBaseline = "top";
  context.fillText(title, padding, padding);
  return { canvas, context };
}

function font(tokens: CSSStyleDeclaration, weight: string, size: string): string {
  return `${tokens.getPropertyValue(weight)} ${tokenPixels(tokens, size)}px ${tokens.getPropertyValue("--font-ui")}`;
}

async function pngBytes(canvas: HTMLCanvasElement): Promise<Uint8Array> {
  const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, "image/png"));
  if (!blob) throw new Error("The chart could not be drawn.");
  return new Uint8Array(await blob.arrayBuffer());
}

/** metric card: 제목, 화면에 보이는 그대로 서식화한 값, 그 설명. */
async function renderMetricPng(metric: HTMLElement, tokens: CSSStyleDeclaration, title: string): Promise<Uint8Array> {
  const padding = tokenPixels(tokens, "--space-4");
  const gap = tokenPixels(tokens, "--space-2");
  const value = metric.querySelector(".chart-metric-value")?.textContent ?? "";
  const caption = metric.querySelector(".chart-caption")?.textContent ?? "";
  const lines = [
    { text: title, font: font(tokens, "--weight-strong", "--font-lg"), height: tokenPixels(tokens, "--lh-lg"), color: "--text-primary" },
    { text: value, font: font(tokens, "--weight-strong", "--font-2xl"), height: tokenPixels(tokens, "--lh-2xl"), color: "--text-primary" },
    { text: caption, font: font(tokens, "--weight-regular", "--font-sm"), height: tokenPixels(tokens, "--lh-sm"), color: "--text-secondary" },
  ].filter((line) => line.text);
  const measure = document.createElement("canvas").getContext("2d");
  if (!measure) throw new Error("The chart could not be drawn.");
  const textWidth = Math.max(...lines.map((line) => { measure.font = line.font; return measure.measureText(line.text).width; }));
  const width = textWidth + padding * 2;
  const height = lines.reduce((total, line) => total + line.height, 0) + gap * (lines.length - 1) + padding * 2;
  const { canvas, context } = titledCanvas(tokens, width, height, title);
  let top = padding + lines[0].height + gap;
  for (const line of lines.slice(1)) {
    context.font = line.font;
    context.fillStyle = tokens.getPropertyValue(line.color);
    context.fillText(line.text, padding, top);
    top += line.height + gap;
  }
  return pngBytes(canvas);
}

/** `container`는 `.chart-svg`나 metric을 담은 차트 영역이다. */
export async function renderChartPng(container: HTMLElement, title: string): Promise<Uint8Array> {
  const tokens = window.getComputedStyle(container);
  const svg = container.querySelector<SVGSVGElement>(".chart-echarts svg, svg.chart-svg");
  if (!svg) {
    const metric = container.querySelector<HTMLElement>(".chart-metric");
    if (metric) return renderMetricPng(metric, tokens, title);
    throw new Error("No chart to export.");
  }
  const padding = tokenPixels(tokens, "--space-4");
  const titleLine = tokenPixels(tokens, "--lh-lg");
  const width = svg.width.baseVal.value || svg.getBoundingClientRect().width;
  const height = svg.height.baseVal.value || svg.getBoundingClientRect().height;

  const clone = svg.cloneNode(true) as SVGSVGElement;
  clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
  clone.setAttribute("width", String(width));
  clone.setAttribute("height", String(height));
  inlineStyles(svg, clone);
  const sourceNodes = svg.querySelectorAll("*");
  const targetNodes = clone.querySelectorAll("*");
  sourceNodes.forEach((node, index) => inlineStyles(node, targetNodes[index]));
  clone.querySelectorAll("title").forEach((node) => node.remove());

  const url = URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(clone)], { type: "image/svg+xml" }));
  try {
    const image = await new Promise<HTMLImageElement>((resolve, reject) => {
      const element = new Image();
      element.onload = () => resolve(element);
      element.onerror = () => reject(new Error("The chart could not be drawn."));
      element.src = url;
    });
    const { canvas, context } = titledCanvas(tokens, width + padding * 2, height + titleLine + padding * 3, title);
    context.drawImage(image, padding, padding * 2 + titleLine, width, height);
    return pngBytes(canvas);
  } finally {
    URL.revokeObjectURL(url);
  }
}
