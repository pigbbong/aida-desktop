import type { ReactNode } from "react";
import { InlineNotice, KeyValueList, type KeyValueEntry } from "../../components/ui";
import type { NoteMetric, NoteMetricPart, SourceNoteDefinitions } from "../../types/domain";
import type { ColumnMetadataCopy } from "./i18n";

type Props = {
  definitions: SourceNoteDefinitions;
  text: ColumnMetadataCopy;
};

/**
 * AIDA가 메모에서 만든 계산 정의(지표와 소스 전체 조건)를 실행하는 구조 그대로 보여 준다. 확인 단계는 없다(2026-11-25 "답 먼저"):
 * 이해한 정의는 바로 쓰이고, 답의 계산 근거에 쓴 정의가 보인다. 잘못 이해했으면 메모를 고친다.
 * 표시는 sidecar가 실행 식을 만드는 같은 구조(부분의 대상 행·집계·한 건의 기준, formula, 기간 기준)에서 나온다.
 * AI 요약 문장만 보여 주면 빠진 대상 조건이 요약에서도 빠질 수 있기 때문이다(tests/fixtures/contracts/note-definitions.json).
 */
export function NoteDefinitionCards({ definitions, text }: Props) {
  const metrics = definitions.metrics ?? [];
  const conditions = definitions.conditions ?? [];
  const unsupported = definitions.unsupported ?? [];
  const changes = definitions.changes ?? [];
  if (metrics.length === 0 && conditions.length === 0 && unsupported.length === 0 && changes.length === 0) return null;
  return (
    <section className="note-definitions" aria-label={text.noteDefinitionsTitle}>
      <div>
        <h3>{text.noteDefinitionsTitle}</h3>
        <p className="ui-field-hint">{text.noteDefinitionsHint}</p>
      </div>
      {changes.length > 0 && (
        <InlineNotice tone="warning" title={text.definitionChangesTitle}
          detail={changes.map((change) => `${change.name} (${text.definitionChangeKinds[change.change]})`).join(", ")} />
      )}
      {metrics.map((metric) => (
        <DefinitionCard key={metric.name} title={metric.name}>
          <KeyValueList entries={metricEntries(metric, text)} />
        </DefinitionCard>
      ))}
      {conditions.length > 0 && (
        <div className="note-definition-group" aria-label={text.definitionConditionsTitle}>
          <p className="ui-field-hint">{text.definitionConditionsTitle}</p>
          {conditions.map((condition) => (
            <DefinitionCard key={condition.condition} title={condition.condition}>
              {condition.description && <p className="text-secondary">{condition.description}</p>}
            </DefinitionCard>
          ))}
        </div>
      )}
      {unsupported.length > 0 && (
        // backend의 이유 문구는 내부 영문이라 보조 정보(툴팁)로만 둔다(ui-foundation §8).
        <InlineNotice tone="info" title={text.definitionUnsupportedTitle}
          detail={<span title={unsupported.map((item) => `${item.name}: ${item.reason}`).join("\n")}>{text.definitionUnsupportedDetail(unsupported.map((item) => item.name).join(", "))}</span>} />
      )}
    </section>
  );
}

function DefinitionCard({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <article className="note-definition">
      <header className="note-definition-header">
        <strong>{title}</strong>
      </header>
      {children}
    </article>
  );
}

/** 지표 하나의 표시 줄: 계산(formula), 부분마다 집계와 대상 기록, 기간 기준. 예전에 저장된 지표는 계산식만 있다. */
function metricEntries(metric: NoteMetric, text: ColumnMetadataCopy): KeyValueEntry[] {
  const parts = metric.parts ?? [];
  if (parts.length === 0) {
    return [{ key: "expression", label: text.definitionComputation, value: metric.expression }];
  }
  const entries: KeyValueEntry[] = [];
  // formula가 부분 하나의 이름뿐일 때만 생략한다. 부분이 하나여도 배율·단위 변환(total / 10000)은 실행되는
  // 계산이므로 보여 준다.
  const showFormula = Boolean(metric.formula) && !(parts.length === 1 && metric.formula!.trim().toLowerCase() === parts[0].name.toLowerCase());
  if (showFormula) {
    entries.push({ key: "formula", label: text.definitionComputation, value: readableFormula(metric.formula!) });
  }
  for (const part of parts) {
    entries.push({
      key: `part-${part.name}`,
      label: showFormula ? part.name : text.definitionComputation,
      value: (
        <>
          <span>{partText(part, text)}</span>
          <br />
          <span className="text-secondary">{text.definitionRows}: {part.rows ?? text.definitionAllRows}</span>
        </>
      ),
    });
  }
  entries.push({ key: "time", label: text.definitionTimeColumn, value: metric.timeColumn || text.definitionTimeColumnNone });
  if (metric.description) entries.push({ key: "description", label: text.definitionDescription, value: metric.description });
  return entries;
}

function partText(part: NoteMetricPart, text: ColumnMetadataCopy): string {
  const name = text.definitionFunctions[part.function];
  if (part.function === "COUNT" && part.unit.length > 0) return text.definitionCountPerUnit(part.unit.join(" + "));
  if (part.function === "COUNT" && !part.column) return text.definitionCountRecords;
  return `${name}: ${part.column}`;
}

/** formula의 연산자를 읽기 쉬운 기호로(나눗셈은 비율로 계산한다). */
function readableFormula(formula: string): string {
  return formula.replace(/\s*\/\s*/g, " ÷ ").replace(/\s*\*\s*/g, " × ");
}
