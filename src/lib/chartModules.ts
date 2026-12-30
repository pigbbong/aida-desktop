import {
  BarChart,
  BoxplotChart,
  FunnelChart,
  GaugeChart,
  HeatmapChart,
  LineChart,
  PieChart,
  RadarChart,
  SankeyChart,
  ScatterChart,
  SunburstChart,
  TreeChart,
  TreemapChart,
} from "echarts/charts";
import { GridComponent, LegendComponent, RadarComponent, TooltipComponent, VisualMapComponent } from "echarts/components";
import { LabelLayout } from "echarts/features";
import { SVGRenderer } from "echarts/renderers";

/**
 * AIDA가 그리는 차트 종류와 컴포넌트만 번들에 넣는다(visualization.md, output).
 * LabelLayout: 겹치는 라벨 숨김(`labelLayout.hideOverlap`). 앱(브라우저)에서는 이것이 없으면 그 설정이 무시된다.
 * SSR(테스트의 renderToSVGString)은 없어도 숨기므로, 테스트 그림으로는 이 차이를 볼 수 없다.
 */
export const CHART_MODULES = [
  BarChart,
  LineChart,
  PieChart,
  ScatterChart,
  HeatmapChart,
  TreemapChart,
  SunburstChart,
  TreeChart,
  SankeyChart,
  FunnelChart,
  RadarChart,
  GaugeChart,
  BoxplotChart,
  GridComponent,
  LegendComponent,
  RadarComponent,
  TooltipComponent,
  VisualMapComponent,
  LabelLayout,
  SVGRenderer,
];
