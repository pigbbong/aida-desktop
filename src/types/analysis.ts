export type AnalysisView = "analysis" | "chart" | "data" | "query" | "evidence";

export type AnalysisTab = {
  id: string;
  workspaceId: string;
  title: string;
  position: number;
  activeView: AnalysisView;
  commandText: string;
  lastCommand: string | null;
};

export type AnalysisOperationRecord = {
  operation: string;
  parameters: Record<string, unknown>;
};

export type AnalysisPlanRecord = {
  sourceIds: string[];
  operations: AnalysisOperationRecord[];
  resultLimit: number;
  /** 여러 소스 join 전의 소스 쪽 축약. 단일 소스 계획에는 없다. */
  sourceOperations?: Record<string, AnalysisOperationRecord[]>;
};

export type ChartKind =
  | "table"
  | "bar"
  | "line"
  | "area"
  | "pie"
  | "scatter"
  | "heatmap"
  | "treemap"
  | "sunburst"
  | "metric"
  | "tree"
  | "sankey"
  | "funnel"
  | "radar"
  | "gauge"
  | "histogram"
  | "boxplot"
  | "combo"
  | "pareto"
  | "waterfall";

/** x/y 밖의 차트 역할을 맡는 결과 컬럼(tests/fixtures/contracts/chart-spec.json). */
export type ChartEncoding = {
  series?: string;
  size?: string;
  /** 범주 단계, 바깥 먼저(treemap, sunburst, tree). */
  hierarchy?: string[];
  /** 콤보 차트에서 선으로 그리는 측정값(yFields의 일부, 나머지는 막대). */
  lines?: string[];
};

/** 사용자가 요청할 수 있는 표시 옵션. 그 밖은 renderer에 닿지 않는다. */
export type ChartOptions = {
  orientation?: "vertical" | "horizontal";
  stack?: boolean;
  donut?: boolean;
  sort?: "asc" | "desc";
  colors?: string[];
  legend?: boolean;
  valueLabels?: boolean;
  gridlines?: boolean;
  /** 막대 두께(막대 계열). 예전 결과에는 없다. */
  barWidth?: ChartBarWidth;
  /** 100% 누적(막대·영역): 범주마다 합을 100%로. */
  percent?: boolean;
  /** 둘째 값(콤보는 선)을 오른쪽 보조 축에: 사용자가 요청했거나, 값이 둘이고 크기가 크게 달라 한 축에서 한쪽을 읽을 수 없을 때(막대·선·영역·콤보). */
  secondaryAxis?: boolean;
  /** 선 굵기(선·영역·콤보·방사형). */
  lineWidth?: ChartBarWidth;
  markers?: boolean;
  smooth?: boolean;
  /** 계단형 선. 곡선과 함께 오면 계단이 우선한다. */
  step?: boolean;
  /** 분산형 점 크기. */
  pointSize?: ChartPointSize;
  /** 분산형의 점을 결과 순서대로 잇는다. */
  connectPoints?: boolean;
  /** 방사형 모양을 채운다. */
  fill?: boolean;
};

export type ChartBarWidth = "thin" | "normal" | "thick";
export type ChartPointSize = "small" | "normal" | "large";

/** 기억하고 요청할 수 있는 모양 옵션(tests/fixtures/contracts/chart-look-options.json, sidecar chart_styles.LOOK_OPTIONS). */
export type ChartStyleOptions = Pick<
  ChartOptions,
  "barWidth" | "lineWidth" | "markers" | "smooth" | "step" | "pointSize" | "connectPoints" | "fill" | "valueLabels" | "legend" | "gridlines" | "colors"
>;

/** AIDA 전체 차트 모양 설정(tests/fixtures/contracts/chart-style-settings.json): {차트 종류: 모양 옵션}. */
export type ChartStyleSettings = Record<string, ChartStyleOptions>;

export type ChartSpec = {
  kind: ChartKind;
  title: string;
  columns: string[];
  rows: Record<string, unknown>[];
  xField: string | null;
  yFields: string[];
  reason: string;
  /** ECharts renderer를 위한 선택적 필드. 예전 결과와 대시보드 카드에는 없다. */
  encoding?: ChartEncoding;
  options?: ChartOptions;
  fieldLabels?: Record<string, string>;
  units?: Record<string, string>;
  truncated?: boolean;
  /** 요청한 차트를 그릴 수 없었던 이유(그때 spec은 표다). */
  unavailableReason?: string;
  /** 결과 컬럼의 의미(sidecar result_meanings, tests/fixtures/contracts/chart-spec.json). 의미를 기록하기 전의 결과에는 없다. */
  fieldMeanings?: Record<string, FieldMeaning>;
  /** 사용자가 요청했지만 이 차트에 쓸 수 없어 기본 모양으로 그린 모양의 이름(사용자 언어). 예전 결과에는 없다. */
  unsupportedLooks?: string[];
  /**
   * 지표 카드의 이전 기간 값(sidecar `previous_value`, tests/fixtures/contracts/chart-spec.json): 같은 질의를 바로 앞 같은 길이 기간으로
   * 다시 계산한 값과 그 기간 하나. 비교할 수 없는 카드와 예전 결과에는 없다.
   */
  comparison?: ChartComparison;
};

export type ChartComparison = { value: number; periods: AppliedPeriod[] };

/** 시간 값이 뜻하는 단위. INSTANT는 자르지 않은 시각이다. */
export type TimeGrain = "YEAR" | "QUARTER" | "MONTH" | "WEEK" | "DAY" | "HOUR" | "MINUTE" | "INSTANT";
/** 주기 번호(시각, 요일, 월, 분기). */
export type TimeCycle = "HOUR_OF_DAY" | "DAY_OF_WEEK" | "MONTH_OF_YEAR" | "QUARTER_OF_YEAR";
/** 비율 값의 척도: PERCENT는 0~100, FRACTION은 0~1(표시할 때만 100을 곱한다). */
export type RateScale = "PERCENT" | "FRACTION";

/** 결과 컬럼 하나의 의미. 시간은 단위를 모르면 grain이 없다. CODE는 저장된 값마다 사용자가 메타데이터에 적은 뜻이다. */
export type FieldMeaning =
  | { kind: "TIME"; grain?: TimeGrain }
  | { kind: "CYCLE"; cycle: TimeCycle }
  | { kind: "MEASURE"; scale: RateScale }
  | { kind: "CODE"; values: Record<string, string> };

/**
 * 카드의 마지막 새로 고침 실패 분류. 카드는 마지막으로 계산한 값을 유지한다(tests/fixtures/contracts/project-dashboard.json).
 * SOURCE_UNREACHABLE: 원본 DB에 연결하지 못함, TIMED_OUT: 새로 고침 전체 시간 한도 안에 계산하지 못함(2026-12-18).
 */
export type DashboardTileRefreshError = "SOURCE_UNAVAILABLE" | "FIELDS_CHANGED" | "REFRESH_FAILED" | "SOURCE_UNREACHABLE" | "TIMED_OUT";

/** 결과가 적용한 기간의 종류: 새로 고칠 때마다 오늘 기준으로 다시 계산(ROLLING), 고정 기간(FIXED), 기간 없음(NONE). */
export type ChartPeriodKind = "ROLLING" | "FIXED" | "NONE";
/** 다시 계산할 수 없어 대시보드에 넣지 않는 결과의 이유(tests/fixtures/contracts/project-charts.json `blockedReasons`). */
export type ChartRecomputeBlock = "PLAN_UNUSABLE" | "SOURCE_REMOVED" | "SOURCE_FILE_MISSING";

/**
 * 카드 정리 저장 요청의 카드 하나(2026-12-19 칸 크기): 목록 순서가 카드 순서, width는 가로 칸 수(12칸 판의 1~12), height는 세로 줄 수(1~12).
 * null이면 카드 종류로 정한 크기.
 */
export type DashboardTileArrangeInput = { tileId: string; width: number | null; height: number | null };

/** 대시보드를 다시 계산한 계기: 만들 때, 화면을 열 때(마지막 계산이 1분보다 오래됐을 때), "새로 고침". */
export type DashboardSnapshotTrigger = "CREATED" | "OPEN" | "MANUAL";

/** 새로 고침 기록 목록의 한 줄(tests/fixtures/contracts/dashboard-snapshot.json). */
export type DashboardSnapshotSummary = {
  id: string;
  dashboardId: string;
  takenAt: string;
  trigger: DashboardSnapshotTrigger;
  cardCount: number;
  failedCount: number;
};

/** 지난 새로 고침 한 번의 판: 그때 카드들 그대로(읽기 전용, 계획 없음). */
export type DashboardSnapshot = DashboardSnapshotSummary & { cards: DashboardTile[] };

/** 대시보드 "차트 가져오기" 목록의 한 줄(tests/fixtures/contracts/project-charts.json): 프로젝트의 어느 채팅에서 만든 결과인지와
 * 넣으면 카드에 보일 차트의 종류·제목. `question`은 AIDA가 계산한 질문(이어 읽은 질문이면 완결 질문). */
export type ProjectChart = {
  runId: string;
  chatId: string;
  chatTitle: string;
  question: string;
  chartKind: ChartSpec["kind"];
  chartTitle: string;
  createdAt: string;
  /** 사용자가 맞는 답으로 저장한 결과. */
  saved?: boolean;
  /** 결과가 적용한 기간의 종류(만들기 창의 표시). 예전 payload에는 없다(NONE으로 읽는다). */
  periodKind?: ChartPeriodKind;
  /** 다시 계산할 수 없는 결과면 그 이유(만들기 창이 끈다). 없으면 넣을 수 있다. */
  blocked?: ChartRecomputeBlock;
};

/** 프로젝트 대시보드의 카드 하나(tests/fixtures/contracts/project-dashboard.json). */
export type DashboardTile = {
  id: string;
  dashboardId: string;
  position: number;
  sourceRunId: string | null;
  requestText: string;
  chartSpec: ChartSpec;
  /** 카드에 보이는 데이터의 ISO 8601 UTC 시각. */
  snapshotAt: string;
  refreshError: DashboardTileRefreshError | null;
  /** 카드가 결과의 어느 부분을 보여 주는지. 예전 카드에는 없다. */
  scope?: DashboardTileScope | null;
  /** 카드가 저장한 분석 계획(시간 컬럼을 답 화면과 같은 규칙으로 정한다). 읽을 수 없는 저장 계획과 이전 payload에는 없다. */
  plan?: AnalysisPlanRecord | null;
  /** AIDA가 계산한 질문(앞 답에 이어 읽어 대상을 채운 완결 질문). 이어 읽지 않은 질문과 예전 카드에는 없다. */
  question?: string;
  /** 사용자가 정한 가로 칸 수(12칸 판). 없으면 카드 종류로 정한다. 예전 크기 단계는 backend가 칸 수로 바꿔 보낸다. */
  width?: number;
  /** 사용자가 정한 세로 줄 수. 없으면 카드 종류로 정한다. */
  height?: number;
  /** 사용자가 붙인 카드 이름. 없으면 차트 제목. */
  title?: string;
  /** 카드 편집기로 만든 카드의 정의("카드 편집"으로 다시 연다). 채팅 결과에서 온 카드에는 없다. */
  definition?: MetricDefinition;
};

/**
 * 대시보드 카드 편집기의 정의(tests/fixtures/contracts/metric-definition.json): 시작 테이블, 이을 테이블(사용자가 고른 키),
 * 날짜 조건, 그 밖의 조건, 값 여러 개(계산 값 포함), 나눌 기준 여러 개, 남길 개수(큰 쪽·작은 쪽 N개 또는 N%), 차트 종류.
 * 필드·조합 검사와 질의 작성은 sidecar(`metric_builder`)가 한다. 첫 모양으로 저장된 카드는 backend가 이 모양으로 옮겨 보낸다.
 */
export type MetricAggregateKind = "COUNT" | "COUNT_DISTINCT" | "SUM" | "AVG" | "MIN" | "MAX";
export type MetricMeasureKind = MetricAggregateKind | "EXPRESSION";
export type MetricTimeGrain = "DAY" | "WEEK" | "MONTH" | "QUARTER" | "YEAR";
export type MetricFilterOperator = "EQ" | "NE" | "IN" | "NOT_IN" | "GT" | "GTE" | "LT" | "LTE" | "IS_NULL" | "NOT_NULL";
export type MetricChart =
  | "TABLE" | "METRIC" | "BAR" | "LINE" | "AREA" | "PIE" | "COMBO" | "SCATTER" | "HEATMAP" | "TREEMAP" | "SUNBURST"
  | "FUNNEL" | "PARETO" | "WATERFALL" | "RADAR" | "SANKEY";
/** 어느 테이블(소스 id)의 어느 컬럼인지. */
export type MetricFieldRef = { sourceId: string; field: string };
export type MetricJoin = { sourceId: string; on: { left: MetricFieldRef; right: MetricFieldRef }[]; keepUnmatched: boolean };
/** 날짜 조건: 상대 기간(this_month, last_30_days 등) 또는 날짜 범위(YYYY-MM-DD, 끝 포함) 중 하나. */
export type MetricPeriod = { field: MetricFieldRef; relative: string } | { field: MetricFieldRef; start: string; end: string };
export type MetricFilter = { field: MetricFieldRef; operator: MetricFilterOperator; values: (string | number)[] };
/** 계산 값 식 나무의 마디: 사칙연산, 집계, 수(10진 글자). */
export type MetricExpression =
  | { operator: "ADD" | "SUB" | "MUL" | "DIV"; left: MetricExpression; right: MetricExpression }
  | { aggregate: MetricAggregateKind; field: MetricFieldRef | null }
  | { number: string };
export type MetricMeasure =
  | { kind: MetricAggregateKind; field: MetricFieldRef | null }
  | { kind: "EXPRESSION"; name: string; expression: MetricExpression };
export type MetricGroup = { field: MetricFieldRef; grain: MetricTimeGrain | null };
/** 남길 개수: `by`번째 값의 큰 쪽(TOP)·작은 쪽(BOTTOM)에서 `count`개 또는 `percent`%. */
export type MetricRank =
  | { direction: "TOP" | "BOTTOM"; by: number; count: number }
  | { direction: "TOP" | "BOTTOM"; by: number; percent: number };
export type MetricDefinition = {
  sourceId: string;
  joins: MetricJoin[];
  period: MetricPeriod | null;
  filters: MetricFilter[];
  measures: MetricMeasure[];
  groups: MetricGroup[];
  rank: MetricRank | null;
  chart: MetricChart;
  /** 문서형 컬렉션 카드에서 배열마다 고른 읽는 법(tests/fixtures/contracts/metric-definition-arrays.json). 테이블 카드에는 없다. */
  arrays?: MetricArrayChoice[];
};
/** 배열을 읽는 법: 펼치기(원소 하나가 한 행), 원소 개수, 포함 여부(조건만), 첫 값. */
export type MetricArrayHandling = "UNWIND" | "SIZE" | "ANY" | "FIRST";
export type MetricArrayChoice = { path: string; handling: MetricArrayHandling };
/** 단계마다 남는 행 수: 시작 테이블, 이은 뒤, 조건 뒤, 묶음 수(기준이 있을 때). 원본 행은 보이지 않는다. */
export type MetricSteps = { rows: number; joinedRows?: number; keptRows?: number; groups?: number };
/** sidecar `metric-preview`의 응답(tests/fixtures/contracts/metric-preview.json): 확인한 정의, 계획, 채팅 답과 같은 모양의 결과, 카드 제목, 단계 수. */
export type MetricPreview = {
  definition: MetricDefinition;
  plan: AnalysisPlanRecord;
  result: AnalysisResultRecord;
  title: string;
  /** 세지 못했거나 예전 응답이면 없다. 클라우드처럼 질의마다 요금이 붙는 소스는 세지 않는다(null). */
  steps?: MetricSteps | null;
};
/** 예상 비용의 종류(클라우드마다 청구 방식이 다르다). BYTES_READ: 읽을 바이트(BigQuery). */
export type QueryCostKind = "BYTES_READ";
/** 예상 비용 하나: 그 종류의 양, 연결의 질의당 상한(없으면 null), 어느 질의든 상한을 넘어 거절될지. */
export type QueryCostEstimate = { kind: QueryCostKind; amount: number; limit: number | null; exceedsLimit: boolean };
/** sidecar `metric-estimate`의 응답(tests/fixtures/contracts/metric-estimate.json). 질의마다 요금이 붙지 않는 소스는 null. */
export type MetricEstimate = { estimate: QueryCostEstimate | null };

/**
 * AIDA가 질의에 적용한 기간 하나(scripts/sql_periods.py): 기준 필드, 사용자 현지 시각 [start, end),
 * 상대 기간이면 그 토큰(this_month, last_7_days 등, tests/fixtures/contracts/dashboard-relative-plan.json).
 */
/**
 * 질의가 적용한 기간 하나(sidecar `sql_periods`). 고정 값과의 비교로 쓴 기간은 `comparison`이 있다: 열린 범위는 있는 쪽 경계만(start나 end),
 * `<>`와 시점 비교는 경계 없이 comparison만 둔다(tests/fixtures/contracts/period-comparison.json). 예전 기록은 언제나 start와 end가 있다.
 */
export type AppliedPeriod = {
  field: string;
  start?: string;
  end?: string;
  relative?: string;
  comparison?: { operator: "<" | "<=" | ">" | ">=" | "=" | "<>"; value: string };
};

/**
 * 결과가 실제로 쓴 정의(`sqlChecks.definitions.used`, 공유 fixture: tests/fixtures/contracts/calculation-overrides.json).
 * 지표는 상태와 실제 적용한 구성 요소(부분별 대상 행·집계 단위, 기간 기준 컬럼)를, 조건은 AIDA가 적용한 조건을 담는다.
 */
export type AppliedDefinition =
  | {
      kind: "METRIC";
      table: string;
      name: string;
      status: "CONFIRMED" | "DRAFT";
      description?: string;
      timeColumn?: string;
      formula?: string;
      /** 구성 요소 없이 식만 저장된 예전 지표. */
      expression?: string;
      parts?: Array<{ name: string; function?: string; column?: string; rows?: string; unit?: string[] }>;
    }
  | { kind: "CONDITION"; table: string; condition: string; status: "CONFIRMED"; description?: string; overridden?: boolean };

/** 이번 계산에만 적용한 변경(`sqlChecks.definitions.overrides`). 저장된 정의는 바뀌지 않는다. */
export type CalculationOverride = {
  sourceId: string;
  table: string;
  kind: "CONDITION" | "METRIC";
  /** 조건 문장 또는 지표 이름. */
  target: string;
  component: "WHOLE" | "TIME_COLUMN" | "PART_ROWS" | "UNIT";
  part?: string;
  action: "DROP" | "REPLACE";
  value?: string | string[];
  /** 질문에서 변경의 근거가 된 표현. */
  quote: string;
  /** 바꾸기 전 값(조건 문장, 기간 기준 컬럼, 부분의 대상 행 또는 집계 단위). */
  original?: string | string[] | null;
};

/** 결과 검사의 지적 하나(코드와 화면용 값). 모델에게 보낸 문장은 저장하지 않는다. */
export type AnalysisCheckFinding = { code: string; [key: string]: unknown };

/**
 * 결과 상태(공유 fixture: tests/fixtures/contracts/analysis-correction-outcome.json).
 * CORRECTED: 결과 검사로 다시 쓴 질의가 검사를 통과했다(첫 질의와 달라진 기준이 changes에).
 * KEPT: 자동 수정 뒤에도 지적이 남았지만 결과를 유지했다(unresolved). 답은 보이고, sidecar가 답 뒤에 "확인 필요"를 붙인다.
 * CORRECTION_FAILED: 예전 결과(2026-11-27 이전)의 상태. 계산 문제가 남아 결과를 정상 답처럼 보여 주지 않는다(remaining).
 */
export type AnalysisCorrection = {
  status: "CORRECTED" | "KEPT" | "CORRECTION_FAILED";
  remaining?: AnalysisCheckFinding[];
  unresolved?: AnalysisCheckFinding[];
  changes?: Partial<Record<"tables" | "periods" | "filters", { before: unknown[]; after: unknown[] }>>;
};

/** 카드가 보여 주는 분석 결과의 부분(카드는 제한된 수의 행을 유지한다). */
export type DashboardTileScope = {
  shownRows: number;
  /** 결과가 보고했다면 전체 결과의 행 수. */
  totalRows: number | null;
  /** 카드가 결과의 모든 행을 보여 주지 않으면 true. */
  truncated: boolean;
  coverage: string;
  /** 카드의 질의가 마지막으로 적용한 기간. 상대 기간은 새로고침 시각으로 다시 계산한 것이다. 예전 카드에는 없다. */
  periods?: AppliedPeriod[];
};

/** 사용자가 추가한 분석 결과로 만든 프로젝트 범위 대시보드. */
export type ProjectDashboard = {
  id: string;
  workspaceId: string;
  name: string;
  createdAt: string;
  updatedAt: string;
  /** 마지막으로 다시 계산한 시각(가장 최근 기록). 한 번도 계산하지 않은 대시보드에는 없다. */
  refreshedAt?: string;
  tiles: DashboardTile[];
};

/** 차트 이미지를 쓴 곳. */
export type SavedChartImage = {
  path: string;
  fileName: string;
};

export type ProvenanceSourceScope = {
  id: string;
  investigationId: string;
  sourceId: string;
  modality: string;
  sourceKind: string;
  fields: string[];
  table: string | null;
  filters: Record<string, unknown>[];
  timeWindow: Record<string, unknown> | null;
  sourceVersion: string | null;
};

export type ProvenanceExecution = {
  id: string;
  investigationId: string;
  stepId: string;
  sourceScopeIds: string[];
  resultArtifactId: string;
  executor: string;
  operations: string[];
  queryTemplate: string | null;
  parameters: Record<string, unknown>;
  elapsedMs: number | null;
};

export type ProvenanceResultArtifact = {
  id: string;
  investigationId: string;
  stepId: string;
  sourceScopeIds: string[];
  columns: string[];
  rows: Record<string, unknown>[];
  rowCount: number;
  rowLimit: number;
  truncated: boolean;
  coverage: string;
};

export type ProvenanceEvidence = {
  id: string;
  investigationId: string;
  stepId: string;
  sourceScopeId: string;
  executionId: string;
  resultArtifactId: string;
  rowIndex: number | null;
  column: string | null;
  value: unknown;
  metricName: string | null;
  metricValue: unknown;
  unit: string | null;
  groupKey: unknown;
  coverage: string;
  truncated: boolean;
};

export type ProvenanceBundle = {
  version: string;
  investigationId: string;
  sourceScopes: ProvenanceSourceScope[];
  executions: ProvenanceExecution[];
  resultArtifacts: ProvenanceResultArtifact[];
  evidence: ProvenanceEvidence[];
};

export type AnalysisResultRecord = {
  sourceIds: string[];
  executor: string;
  columns: string[];
  rows: Record<string, unknown>[];
  rowLimit: number;
  rowCount?: number;
  truncated: boolean;
  scannedRows: number;
  scanLimited: boolean;
  appliedOperations: string[];
  coverage: string;
  executionDetail: Record<string, unknown>;
  chartSpec?: ChartSpec | null;
  insight?: InsightResultRecord | null;
  investigation?: InvestigationRecord | null;
  provenance?: ProvenanceBundle | null;
  /** 결과를 저장할 때 각 소스의 schema fingerprint. 예전 결과에는 없다. */
  sourceSchemaFingerprints?: Record<string, string>;
  /** GPT 모델이 실행을 계획했을 때만 있다. */
  planning?: AnalysisPlanningRecord | null;
  /** 집계 뒤의 단계: insight(요청이 why를 물음)와 chart(요청이 차트를 요청함). */
  routing?: AnalysisRouting | null;
  /** insight가 돌지 않았을 때의 답(tests/fixtures/contracts/analysis-answer.json). */
  answer?: AnalysisAnswer | null;
  /** 화면이 읽기 쉽게 그릴 답의 조각(같은 fixture의 `answerParts`). `answer.text`와 같은 내용이며 예전 결과에는 없다. */
  answerParts?: AnalysisAnswerParts | null;
  /** 결과 컬럼별 표시 이름. */
  columnLabels?: Record<string, string> | null;
};

/** 차트 판단. insight는 예전 결과(해석 경로가 있던 때)에만 있다. */
/** `dashboard`: 사용자가 이 답을 대시보드에 넣어 달라고 했다(그때만 있다, `dashboardName`은 말한 이름). tests/fixtures/contracts/dashboard-request.json. */
export type AnalysisRouting = { insight?: boolean; chart: boolean; dashboard?: boolean; dashboardName?: string };

/**
 * 말로 대시보드를 요청한 답의 만들기 제안(2026-12-18, 데스크톱이 남긴다, tests/fixtures/contracts/dashboard-request.json `dashboardOffer`):
 * 넣을 결과 id들(순서대로), 결과마다 계산한 질문, 말한 이름. 화면은 이 결과들을 미리 고른 만들기 창을 연다.
 */
export type DashboardOffer = { runIds: string[]; questions?: string[]; dashboardName?: string };

/** 2026-12-18 이전에 말로 만든 대시보드의 기록(읽기만 한다). */
export type DashboardAdded = {
  dashboardId: string;
  dashboardName: string;
  runId: string;
  runIds?: string[];
  questions?: string[];
  created?: boolean;
};

/** TEMPLATE: 결과 값으로 채운 모델의 문장. SUMMARY: 템플릿이 맞지 않아 AIDA가 쓴 것. */
export type AnalysisAnswer = {
  text: string;
  kind: "TEMPLATE" | "SUMMARY";
  /** 답을 어떻게 계산했는지, 첫 문단으로 보인다. 예전 실행에는 없다. */
  approach?: string;
  /** 결과가 달랐던 질문의 다른 읽기, 답 뒤에 보인다. 없으면 없다. */
  alternative?: { approach: string; text: string };
};

/**
 * 답의 조각: 답 문장(목록만 있는 요약이면 없음), 모든 행이 같은 분류, 목록형 결과의 항목 또는 표(둘 중 하나),
 * 참고·확인 필요 안내(한 줄씩).
 */
export type AnalysisAnswerParts = {
  lead?: string;
  fixed?: { label: string; value: string }[];
  list?: AnalysisAnswerList;
  table?: AnalysisAnswerTable;
  notes?: string[];
};

/** 목록형 결과의 앞 항목과 나머지 개수. 값 글은 sidecar가 답 문장과 같은 서식으로 채운다. */
export type AnalysisAnswerList = {
  /** 항목 값의 이름(값 컬럼마다 하나). */
  valueLabels: string[];
  /** 순위로 정렬한 결과면 true(순위 번호를 단다). */
  ranked: boolean;
  /** 나열하지 않은 나머지 항목 수(상세 결과표에서 본다). */
  more: number;
  items: { name: string; values: string[] }[];
};

/** 한 줄 목록으로 읽히지 않는 결과(값이나 이름이 여럿)의 앞 행들. 열은 이름 먼저, 값 나중이고 셀 글은 sidecar가 채운다. */
export type AnalysisAnswerTable = {
  /** `value`가 true면 값 열(오른쪽 정렬), 아니면 행의 이름. */
  columns: { label: string; value: boolean }[];
  ranked: boolean;
  more: number;
  rows: string[][];
};

/** 실행 중인 분석의 단계(tests/fixtures/contracts/analysis-progress.json). */
export type AnalysisProgressStage = "PLANNING" | "WRITING_QUERY" | "AGGREGATING" | "CHARTING";

/** `analysis-progress` 창 event. `operationId`로 요청과 맞춘다. */
export type AnalysisProgressEvent = {
  operationId: string;
  stage: AnalysisProgressStage;
  /** 한 메시지의 여러 질문 중 몇 번째 질문의 단계인지(0부터). 질문이 하나면 없다. */
  questionIndex?: number;
};

/**
 * 한 메시지의 여러 질문 중 하나의 묶음 정보(tests/fixtures/contracts/analysis-request-group.json).
 * 결과의 `planning.requestGroup`에 남고, 실패한 질문 하나를 다시 계산할 때 desktop.runAnalysis로 같은 값을 보낸다.
 */
export type AnalysisRequestGroup = {
  id: string;
  /** 사용자가 보낸 원래 메시지. */
  text: string;
  index: number;
  total: number;
  /** 결과에 기대는 앞 질문 번호(0부터). */
  dependsOn: number[];
  /** 질문 수 상한(7)을 넘어 계산하지 않은 질문들. */
  skipped?: string[];
};

/** 묶음의 질문 하나의 진행(`analysis-group` 창 event). */
export type AnalysisGroupStatus = "QUEUED" | "RUNNING" | "SAVED" | "FAILED" | "CANCELED";
export type AnalysisGroupEvent = {
  operationId: string;
  groupId: string;
  index: number;
  total: number;
  question: string;
  status: AnalysisGroupStatus;
  /** 이 질문이 기대는 앞 질문 번호(0부터). */
  dependsOn: number[];
  /** 질문 수 상한을 넘어 계산하지 않은 질문들. */
  skipped?: string[];
  runId?: string;
  error?: string;
};

/** 모델이 쓴 질의를 실행한 뒤 AIDA가 검사한 것(sql_planning.py). 내부용이며 보이지 않는다. */
export type AnalysisSqlChecks = {
  findings: string[];
  /**
   * NOT_NEEDED: 다시 쓰기 지적 없음. KEPT: 모델이 유지해도 되는 지적만 있었고 질의를 유지함. CORRECTED: 다시 쓴 질의가 검사를
   * 통과했다. CORRECTION_FAILED: 다시 쓰기 지적이 남았다(planning.correction).
   */
  outcome: "NOT_NEEDED" | "KEPT" | "CORRECTED" | "CORRECTION_FAILED";
  /**
   * AIDA가 질의에 적용한 소스 메모의 지표(이름)와 조건, 그리고 질의의 기간 참조에서 AIDA가 계산한 기간
   * (사용자 현지 시각, 끝 제외; 예전 실행과 기간 참조가 없는 질의에는 없다).
   */
  definitions?: {
    metrics: string[];
    conditions: string[];
    periods?: AppliedPeriod[];
    /** 사용한 정의와 상태. 예전 실행에는 없다. */
    used?: AppliedDefinition[];
    /** 확인되지 않아 자동 적용하지 않은 소스 조건. */
    unappliedConditions?: Array<{ table: string; condition: string; description?: string; reason?: "NOT_PORTABLE" | "ARRAY_FIELD" }>;
    /** 이번 계산에만 적용한 변경. */
    overrides?: CalculationOverride[];
    /**
     * 길이 없는 "최근"으로 계산한 기간(2026-11-25 "답 먼저"): 필드, 날 수, 데이터가 지금 전에 끝나 그 마지막 날까지로 옮겼으면 그 날(`latest`).
     */
    recentPeriods?: AppliedRecentPeriod[];
    /** 질의가 읽는 필드 중 코드표의 대응을 함께 본 필드와 그 코드표(코드 수). */
    codeMappings?: AppliedCodeMapping[];
    /** (MongoDB) 사용자가 지정한 참조로 이은 `$lookup`. 예전 실행과 참조로 잇지 않은 집계에는 없다. */
    references?: AppliedReference[];
  };
  /** 질의를 쓰기 전에 모델이 고른 테이블(결과 없음). 예전 실행에는 없다. */
  exploration?: AnalysisSqlLookup[];
  /** 테이블 선택이 질문을 읽은 방식, 질의 호출에 준 그대로. 예전 실행에는 없다. */
  reading?: string;
  /** 테이블 선택의 지시와 지도의 digest: 메타데이터가 바뀌지 않으면 프로젝트의 질문마다 같다. */
  mapDigest?: string;
  /**
   * 맥락에 따라 맞을 수 있는 신호(행 없음, 빈 컬럼, 0..100을 벗어난 비율, 반복된 join 키):
   * 기록하며 AIDA가 질의를 다시 쓰게 하는 이유가 되지 않는다. 데이터에서 확인한 근거가 있는 것은 모델에게 한 번 알린다.
   */
  warnings?: string[];
  /** 질문의 두 번째 읽기와 그 결과: SAME, DIFFERENT(답과 함께 보임), FAILED. */
  alternative?: { reading: string; outcome: "PLANNED" | "SAME" | "DIFFERENT" | "FAILED" };
  /** 질의가 계산한다고 선언한 것(measureKind, rateScale, rowsAre). 예전 실행에는 없다. */
  statement?: { measureKind?: string; rateScale?: string; rowsAre?: string };
  /**
   * 보여 주는 결과의 경고(ZERO_VALUE, EMPTY_VALUE, NO_ROWS, RATE_SAME, GROWING_FUNNEL, VALUE_NOT_FOUND, CONDITION_UNMATCHED,
   * PERIOD_COVERAGE, 초안 UNUSED_METRIC).
   * sidecar가 답 문장 뒤에 적는다. 예전 실행에는 RATE_RANGE·VALUE_ROWS·WHY_RECORDS가 있을 수 있다.
   */
  resultWarnings?: AnalysisCheckFinding[];
};

export type AnalysisSqlLookup = {
  tool: "describe_tables";
  tables: string[];
};

/** 요청의 측정값에 대해 AIDA가 하는 질문(공유 fixture: tests/fixtures/contracts/analysis-clarification.json). */
export type AnalysisClarificationQuestion = {
  question: string;
  options: string[];
};

/** 그 질문에 대한 사용자의 답. 같은 요청과 함께 다시 보낸다(desktop.runAnalysis). */
export type AnalysisClarificationAnswer = {
  question: string;
  answer: string;
};

/** "왜?" 질문의 지원 범위 안내(tests/fixtures/contracts/analysis-why-guide.json). 안내 문장은 화면이 쓴다. */
export type AnalysisWhyGuide = {
  suggestions: string[];
};

/** 길이 없는 "최근"으로 계산한 기간 하나(sidecar `definitions.recentPeriods`). */
export type AppliedRecentPeriod = { field: string; days: number; latest?: string };

/** 코드표의 대응을 함께 보고 계산한 필드(sidecar `definitions.codeMappings`). `codeTable`은 "table.from -> to"다. */
export type AppliedCodeMapping = { field: string; codeTable: string; codes: number };
/** 집계가 쓴 사용자 지정 참조: `collection.field`의 값이 `toCollection.toField`를 가리킨다. */
export type AppliedReference = { collection: string; field: string; toCollection: string; toField: string };

/**
 * 같은 채팅의 이전 질문 이어받기(sidecar `follow_up`, `planning.followUp`). CORRECTION: 직전 답을 고쳐 다시 계산. FOLLOW_UP: 이전 질문에
 * 기댄 새 질문. NEW: 규칙만 있을 때. `rule`은 데스크톱이 소스 메모에 더한 계속 지킬 규칙이다. 계약: `analysis-result-follow-up.json`.
 */
export type AnalysisFollowUp = {
  kind: "NEW" | "CORRECTION" | "FOLLOW_UP" | "DASHBOARD";
  asked: string;
  question: string;
  change?: string;
  previousQuestion?: string;
  previousRunId?: string;
  rule?: string;
  /** 규칙을 소스 메모에 실제로 더한 결과(데스크톱): ADDED, ALREADY_IN_NOTE(이미 있음), FAILED(예: 메모 길이 제한). 없으면 저장을 시도하지 않은 기록이다. */
  ruleSaved?: "ADDED" | "ALREADY_IN_NOTE" | "FAILED";
  /**
   * 고친 것(CORRECTION)이 앞으로도 적용할 기준이면 정정에서 배운 선호(문장, 다루는 용어, 그것이 대체한 기존 선호 id). 데스크톱이 프로젝트 선호로
   * 저장한다(내부, 화면에 보이지 않음, tests/fixtures/contracts/answer-preferences.json).
   */
  preference?: { text: string; terms: string[]; replaces: string[] };
  /**
   * 고친 것(CORRECTION)이 앞으로도 쓸 차트 모양이면 그 모양(차트 종류, 없으면 "*" = 모든 차트, 표시 옵션). 데스크톱이 프로젝트 차트
   * 기본값으로 저장한다(내부, 화면에 보이지 않음, tests/fixtures/contracts/chart-style-defaults.json).
   */
  chartStyle?: { kind: string; options: ChartStyleOptions };
};

/** 다시 쓴 이전 답: 실행 id, 질문한 시각(저장 시각, UTC "YYYY-MM-DD HH:MM:SS"), 사용자가 확인한 답인지. */
export type AnalysisReusedRun = { runId: string; askedAt: string; confirmed: boolean };

/**
 * 계획 키(내부)와 다시 쓸 기록(내부, 보이지 않음), 그리고 이 답이 다시 쓴 이전 답(`reusedFrom`, 계산 근거에 한 줄).
 * 다시 쓴 계획이 검사에서 거부돼 새로 계획했으면 `reuseRejectedFrom`(내부)만 있다.
 */
export type AnalysisPlanReuse = {
  planKey: string;
  replay?: Record<string, unknown>;
  reusedFrom?: AnalysisReusedRun;
  reuseRejectedFrom?: AnalysisReusedRun;
  /** 실제로 채택한 재사용 계획에 반영된 프로젝트 선호의 id(내부, 화면에 보이지 않음). 데스크톱이 사용 기록을 갱신한다. */
  preferencesUsed?: string[];
};

/** GPT 모델이 요청을 해석한 방식. 사용량은 내부용이며 보이지 않는다. */
/** 질의에서 읽은 계산 기준 하나씩(sidecar `query_criteria.py`). 풀어 쓰지 못한 조건은 개수(`otherFilters`)로만 있다. */
export type AnalysisCriteria = {
  filters: Array<{ field: string; operator: "EQ" | "NE" | "GT" | "GTE" | "LT" | "LTE" | "IN" | "LIKE" | "IS_NULL" | "NOT_NULL" | "BETWEEN"; value: string | null }>;
  otherFilters: number;
  /** `expression`: 대상이 컬럼 하나가 아닐 때 질의에 적힌 식 그대로(그때 `field`는 null). */
  aggregates: Array<{ function: "SUM" | "AVG" | "COUNT" | "MIN" | "MAX"; field: string | null; distinct: boolean; expression?: string }>;
  /** 풀어 쓰지 못한 집계의 수(예전 결과에는 없다). */
  otherAggregates?: number;
  groupBy: string[];
  orderBy: Array<{ field: string; direction: "ASC" | "DESC" }>;
  limit: number | null;
  /** 계산 단계(SELECT) 수. 둘 이상이면 항목이 전체 계산을 다 말하지 못한다. */
  steps: number;
  /** MongoDB 집계가 펼친 배열 경로(원소 하나가 한 행, tests/fixtures/contracts/analysis-criteria-mongodb.json). SQL 답에는 없다. */
  unwound?: string[];
};

/** AI가 고른 뜻 하나: 질문에 나온 말, 계산한 뜻, 다르게 볼 수 있는 뜻. */
export type ChosenReading = { term: string; meaning: string; other: string };

export type AnalysisPlanningRecord = {
  planner: "LLM";
  /** 계획 모델에 보낸 프로젝트 선호(정정에서 배운 계산 규칙)의 id. 이 답에 맞는지는 모델이 판단했다(내부, 화면에 보이지 않음). 데스크톱이 사용 기록을 갱신한다. 예전 실행과 선호가 없는 답에는 없다. */
  preferencesApplied?: string[];
  /** 프로젝트 차트 모양 기본값으로 채운 차트 옵션(내부, 화면에 보이지 않음). 채운 것이 없으면 없다. */
  chartStyleApplied?: { kind: string; options: ChartStyleOptions };
  provider: string;
  model: string;
  /** 이 요청의 기준 시각(UTC offset이 붙은 ISO 시각). 상대 기간은 이 시각에서 계산했다. 예전 실행에는 없다. */
  requestedAt?: string;
  /**
   * NO_MATCHING_DATA: 모델이 요청에 답할 프로젝트 데이터를 찾지 못했다(오류가 아니라 저장된다).
   * NEEDS_CLARIFICATION: 모델이 요청이 뜻하는 측정값을 묻는다. 아무것도 실행하지 않았다(clarification 참고).
   * WHY_UNSUPPORTED: 원인·이유를 묻는 질문. AIDA는 원인을 추정하지 않으므로 아무것도 실행하지 않았다(whyGuide 참고).
   * DASHBOARD_ADD: 앞 답을 대시보드에 넣어 달라는 말뿐. 다시 계산하지 않았다(dashboardRequest, dashboardAdded 참고).
   */
  outcome?: "PLANNED" | "NO_MATCHING_DATA" | "NEEDS_CLARIFICATION" | "WHY_UNSUPPORTED" | "DASHBOARD_ADD";
  /** DASHBOARD_ADD: 넣을 답(앞 답이 없으면 없음)과 말한 대시보드 이름. */
  dashboardRequest?: { runId?: string; dashboardName?: string; runIds?: string[] };
  /** 말로 요청한 대시보드의 만들기 제안(데스크톱이 남긴다). */
  dashboardOffer?: DashboardOffer;
  /** 2026-12-18 이전 답: 말로 요청해 만든 대시보드(읽기만). */
  dashboardAdded?: DashboardAdded;
  /** 대시보드에 넣지 못한 이유(내부 문장, 화면은 자기 문장을 보인다). */
  dashboardAddError?: string;
  /** 이 정정 답이 고친 답에서 만든 대시보드 카드를 덮어썼다(2026-12-11, 데스크톱이 남긴다): 덮은 카드 수와 그 대시보드. tests/fixtures/contracts/dashboard-correction.json. */
  dashboardCorrected?: { cards: number; dashboards: { dashboardId: string; dashboardName: string }[] };
  /** AIDA가 사용자에게 묻는 것, 고를 답 2~3개와 함께. NEEDS_CLARIFICATION 실행에만 있다. */
  clarification?: AnalysisClarificationQuestion;
  /** 질문 뒤에 왔을 때 이 실행을 계획한 사용자의 답. */
  clarificationAnswer?: AnalysisClarificationAnswer;
  /** "왜?" 질문 대신 사용자가 고를 수 있는 비교 집계 질문(0~3개). WHY_UNSUPPORTED 실행에만 있다. */
  whyGuide?: AnalysisWhyGuide;
  cannotAnswerReason?: string | null;
  assumptions: string[];
  /** 아무것도 정해 주지 않아 AI가 고른 뜻(최대 2개, 질문에 있는 말만): 화면에 "AI가 정한 기준"으로 보인다. 고른 것이 없거나 예전 실행이면 없다(tests/fixtures/contracts/chosen-readings.json). */
  chosenReadings?: ChosenReading[];
  unmatchedTerms: string[];
  /** 실행 전에 데이터와 대조한 필터 값. NOT_FOUND인 것만 보여 준다. */
  valueChecks?: AnalysisValueCheck[];
  /** 계획의 수정(내부 기록, 보이지 않음). 기록하기 전에 저장한 실행에는 없다. */
  revisions?: AnalysisPlanRevision[];
  /** 모델이 쓴 질의 결과의 검사(내부 기록, 보이지 않음). SQL planner가 만든 실행에만 있다. */
  sqlChecks?: AnalysisSqlChecks;
  /** 채택한 질의에서 코드가 읽어낸 계산 기준(조건·집계·묶음·정렬). 읽지 못했거나 예전 실행에는 없다(tests/fixtures/contracts/analysis-criteria.json). */
  criteria?: AnalysisCriteria;
  /** 결과 상태: 다시 쓴 결과(달라진 기준) 또는 수정 실패(남은 지적). 그 밖의 실행과 예전 실행에는 없다. */
  correction?: AnalysisCorrection;
  /** 진행 단계별 초와 TOTAL(내부 기록, 보이지 않음). 예전 실행에는 없다. */
  stageSeconds?: Record<string, number>;
  /** planner가 요청한 차트, 요청한 그대로(내부 기록, 보이지 않음). 요청이 없었거나 예전 실행에는 없다. */
  chartRequest?: Record<string, unknown>;
  /** 같은 질문의 이전 계산 방식 다시 쓰기(계획 W8, sidecar `plan_reuse`). SQL planner 실행에만 있다. */
  reuse?: AnalysisPlanReuse;
  /** MongoDB planner의 답이 결과 검사를 깨끗하게 통과했음(내부 기록, 보이지 않음). 데스크톱이 이 답을 검증된 예시로 쓴다. 다른 답·예전 실행에는 없다. */
  checkedClean?: boolean;
  /** 이번 말을 같은 채팅의 이전 질문으로 읽은 것(다시 계산, 이어진 질문, 메모에 더한 규칙). 새 질문이면 없다. */
  followUp?: AnalysisFollowUp;
  /** 한 메시지의 여러 질문 중 하나로 계산한 답이면 그 묶음 정보. */
  requestGroup?: AnalysisRequestGroup;
  usage: {
    calls: number;
    attempts: number;
    inputTokens: number;
    outputTokens: number;
    /** inputTokens / outputTokens의 일부. 기록하기 전에 저장한 실행에는 없다. */
    cachedInputTokens?: number;
    reasoningTokens?: number;
    /** 답을 받은 요청마다 항목 하나, 호출 순서대로. */
    byCall?: LlmCallUsage[];
  };
};

/** GPT 계획의 수정 하나: 원인, 대체한 계획, 수정한 계획이 실행됐는지. */
export type AnalysisPlanRevision = {
  trigger: "MALFORMED_ANSWER" | "PLAN_REJECTED" | "FILTER_VALUES_NOT_FOUND" | "EXECUTION_ERROR" | "RESULT_CHECK";
  reason: string;
  replacedPlan: Record<string, unknown> | null;
  /** 모델이 일부러 조건을 뺐다고 말한 필드. */
  droppedConditions: string[];
  outcome: "USED" | "KEPT_FIRST_PLAN" | "FAILED";
};

/** GPT 답 하나의 토큰. `name`은 요청 종류(`analysis_plan`, `insight`). */
export type LlmCallUsage = {
  name: string;
  inputTokens: number;
  cachedInputTokens: number;
  outputTokens: number;
  reasoningTokens: number;
};

export type AnalysisValueCheck = {
  sourceId: string;
  field: string;
  values: string[];
  observedValues: string[];
  observedComplete: boolean;
  /** 값을 가리던 예전 기록의 필드(2026-12-11에 값을 가리지 않게 되어 새 기록에는 없다). */
  valuesWithheld?: boolean;
  /** REVISED: 모델이 값을 고쳤다. NOT_FOUND: 맞는 저장값을 찾지 못했다. */
  resolution: "REVISED" | "NOT_FOUND";
};

export type InsightFinding = {
  statement?: string;
  text?: string;
  confidence?: string;
  evidence?: Array<Record<string, unknown>>;
  sourceIds?: string[];
  [key: string]: unknown;
};

export type InsightResultRecord = {
  status?: string;
  summary?: string;
  findings?: InsightFinding[];
  /** 예전 심층 해석 모드(2026-11-11 제거)가 썼다. 그때 저장된 결과는 계속 보여 준다. */
  hypotheses?: string[];
  /** 각 가설이 근거로 삼는 fact ID, 같은 순서(내부 기록, 보이지 않음). */
  hypothesisFactIds?: string[][];
  implications?: string[];
  nextQuestions?: string[];
  /** 해석의 STANDARD 또는 DEEP. 예전 결과에는 없다. */
  mode?: string;
  limitations?: string[];
  followUpRequests?: Array<Record<string, unknown>>;
  terminationReason?: string;
  [key: string]: unknown;
};

export type InvestigationStepRecord = {
  id?: string;
  stepId?: string;
  request?: string | Record<string, unknown>;
  requestText?: string;
  sourceIds?: string[];
  status?: string;
  [key: string]: unknown;
};

export type InvestigationRecord = {
  steps?: InvestigationStepRecord[];
  iterationCount?: number;
  toolCalls?: number;
  terminationReason?: string;
  [key: string]: unknown;
};

export type AnalysisRun = {
  id: string;
  tabId: string;
  workspaceId: string;
  requestText: string;
  selectedSourceIds: string[];
  plan: AnalysisPlanRecord;
  result: AnalysisResultRecord;
  repaired: boolean;
  repairNote: string | null;
  createdAt: string;
  /** 이 결과를 만든 뒤 schema가 바뀐 선택 소스. */
  staleSourceIds?: string[];
  /** 사용자가 맞는 답으로 저장한 때. 저장한 답만 같은 질문에 다시 쓰고, 비슷한 질문의 예시에서 먼저 간다. */
  confirmedAt?: string;
};
