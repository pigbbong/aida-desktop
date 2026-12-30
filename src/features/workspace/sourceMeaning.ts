/**
 * 소스의 숫자가 뜻하는 것. 필드로 입력하고 소스 메모에 둔다(각각 라벨 붙은 한 줄). 그래서
 * planner와 메모 이해가 다른 메모처럼 읽고 계약은 바뀌지 않는다:
 * 한 행이 무엇인지, 행을 구분하는 컬럼, 질문이 세는 날짜(와 그 시간대),
 * 모든 집계가 빼는 행, 각 지표의 계산 방법. 알려진 라벨이 없는 줄은 자유 텍스트로 남는다.
 */

export type SourceMetric = { name: string; formula: string };

export type SourceMeaning = {
  row: string;
  uniqueKey: string[];
  dateField: string;
  timezone: string;
  exclusions: string;
  metrics: SourceMetric[];
};

export type MeaningLabels = { row: string; uniqueKey: string; dateField: string; timezone: string; exclusions: string; metric: string };

// 두 언어 모두 다시 읽으므로, 한 locale로 쓴 메모도 다른 locale에서 필드를 채운다.
export const meaningLabels: Record<"ko" | "en", MeaningLabels> = {
  ko: { row: "한 행", uniqueKey: "중복 구분 키", dateField: "기준 날짜", timezone: "시간대", exclusions: "항상 제외", metric: "지표" },
  en: { row: "One row", uniqueKey: "Unique key", dateField: "Date basis", timezone: "time zone", exclusions: "Always exclude", metric: "Metric" },
};

export const emptyMeaning = (): SourceMeaning => ({ row: "", uniqueKey: [], dateField: "", timezone: "", exclusions: "", metrics: [] });

const oneLine = (value: string) => value.replace(/\s+/g, " ").trim();

/** 메모: 라벨 붙은 줄 먼저(채운 것만), 이어서 자유 텍스트. */
export function composeNote(meaning: SourceMeaning, freeText: string, labels: MeaningLabels): string {
  const lines: string[] = [];
  if (oneLine(meaning.row)) lines.push(`${labels.row}: ${oneLine(meaning.row)}`);
  const keys = meaning.uniqueKey.map(oneLine).filter(Boolean);
  if (keys.length) lines.push(`${labels.uniqueKey}: ${keys.join(", ")}`);
  if (oneLine(meaning.dateField)) {
    const zone = oneLine(meaning.timezone);
    lines.push(`${labels.dateField}: ${oneLine(meaning.dateField)}${zone ? ` (${labels.timezone} ${zone})` : ""}`);
  }
  if (oneLine(meaning.exclusions)) lines.push(`${labels.exclusions}: ${oneLine(meaning.exclusions)}`);
  for (const metric of meaning.metrics) {
    if (oneLine(metric.name) && oneLine(metric.formula)) lines.push(`${labels.metric} ${oneLine(metric.name)}: ${oneLine(metric.formula)}`);
  }
  const free = freeText.trim();
  return [lines.join("\n"), free].filter(Boolean).join("\n\n");
}

/** 저장된 메모의 필드와 자유 텍스트. 알 수 없는 키 컬럼은 버린다(schema가 바뀌었을 수 있다). */
export function parseNote(note: string, fieldNames: readonly string[]): { meaning: SourceMeaning; freeText: string } {
  const meaning = emptyMeaning();
  const free: string[] = [];
  const known = new Set(fieldNames);
  const sets = Object.values(meaningLabels);
  const field = (line: string, label: (labels: MeaningLabels) => string) => {
    for (const labels of sets) {
      const prefix = `${label(labels)}:`;
      if (line.startsWith(prefix)) return { value: line.slice(prefix.length).trim(), labels };
    }
    return null;
  };
  for (const raw of note.split("\n")) {
    const line = raw.trim();
    const row = field(line, (labels) => labels.row);
    const key = field(line, (labels) => labels.uniqueKey);
    const date = field(line, (labels) => labels.dateField);
    const exclusions = field(line, (labels) => labels.exclusions);
    const metric = sets.map((labels) => line.match(new RegExp(`^${escape(labels.metric)} (.+?): (.+)$`))).find(Boolean);
    if (row) meaning.row = row.value;
    else if (key) meaning.uniqueKey = key.value.split(",").map((item) => item.trim()).filter((item) => known.has(item));
    else if (date) {
      const zone = date.value.match(new RegExp(`^(.*?) \\(${escape(date.labels.timezone)} (.+)\\)$`));
      meaning.dateField = known.has((zone ? zone[1] : date.value).trim()) ? (zone ? zone[1] : date.value).trim() : "";
      meaning.timezone = zone ? zone[2].trim() : "";
    } else if (exclusions) meaning.exclusions = exclusions.value;
    else if (metric) meaning.metrics.push({ name: metric[1].trim(), formula: metric[2].trim() });
    else free.push(raw);
  }
  return { meaning, freeText: free.join("\n").trim() };
}

function escape(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
