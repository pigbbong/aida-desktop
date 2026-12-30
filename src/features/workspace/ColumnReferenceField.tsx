import { SelectInput } from "../../components/ui";
import type { ColumnReference, DataSource } from "../../types/domain";
import type { ColumnMetadataCopy } from "./i18n";
import { schemaTableName } from "./sourcePresentation";

type Props = {
  /** 고친 필드와 그 소스. */
  source: DataSource;
  fieldName: string;
  /** 이 프로젝트의 문서 컬렉션들(이 컬렉션 포함: 같은 컬렉션의 다른 필드를 가리킬 수도 있다). */
  collections: DataSource[];
  value: ColumnReference | null;
  disabled: boolean;
  text: ColumnMetadataCopy;
  onChange: (next: ColumnReference | null) => void;
};

/** 문서 컬렉션이면 참조를 고를 수 있는 소스인지(데스크톱도 같은 기준으로 검사한다). */
export function isCollectionSource(source: DataSource): boolean {
  return source.modality === "DOCUMENT_COLLECTION";
}

/** 고를 수 있는 필드: 그 컬렉션의 필드 중 자기 자신을 뺀 것. 바꾼 컬렉션에서는 `_id`가 있으면 그것을 먼저 고른다. */
function targetFields(target: DataSource, source: DataSource, fieldName: string): string[] {
  return target.schema.fields.map((field) => field.name).filter((name) => !(target.id === source.id && name === fieldName));
}

/**
 * 메타데이터 창의 필드 내용 아래: 이 필드가 가리키는 다른 컬렉션과 그 필드(사용자 지정 참조, tests/fixtures/contracts/column-reference.json).
 * AIDA는 참조를 추론하지 않는다. 두 컬렉션을 이을 때 모델에게 이 짝을 알리고, 이 짝으로 이었으면 계산 근거에 남긴다.
 * 저장은 메타데이터 창의 저장 단추 하나로 다른 변경과 함께 한다.
 */
export function ColumnReferenceField({ source, fieldName, collections, value, disabled, text, onChange }: Props) {
  const id = (name: string) => `column-${name}-${fieldName}`;
  const target = value ? collections.find((candidate) => candidate.id === value.sourceId) : undefined;
  const fields = target ? targetFields(target, source, fieldName) : [];
  const chooseCollection = (sourceId: string) => {
    const next = collections.find((candidate) => candidate.id === sourceId);
    if (!next) {
      onChange(null);
      return;
    }
    const choices = targetFields(next, source, fieldName);
    const field = choices.includes("_id") ? "_id" : choices[0];
    onChange(field ? { sourceId: next.id, field } : null);
  };
  return (
    <section className="column-reference" aria-label={text.referenceTitle}>
      <h4>{text.referenceTitle}</h4>
      <p className="ui-field-hint" id={id("reference-hint")}>{text.referenceHint}</p>
      <div className="form-grid">
        <label htmlFor={id("reference-collection")}>{text.referenceCollection}</label>
        <SelectInput id={id("reference-collection")} aria-describedby={id("reference-hint")} value={value?.sourceId ?? ""} disabled={disabled}
          onChange={(event) => chooseCollection(event.target.value)}>
          <option value="">{text.referenceNone}</option>
          {value && !target && <option value={value.sourceId} disabled>{text.referenceGone}</option>}
          {collections.map((candidate) => <option key={candidate.id} value={candidate.id}>{schemaTableName(candidate)}</option>)}
        </SelectInput>
        <label htmlFor={id("reference-field")}>{text.referenceField}</label>
        <SelectInput id={id("reference-field")} value={value?.field ?? ""} disabled={disabled || !target}
          onChange={(event) => value && onChange({ sourceId: value.sourceId, field: event.target.value })}>
          {!target && <option value={value?.field ?? ""}>{value?.field ?? "—"}</option>}
          {fields.map((name) => <option key={name} value={name}>{name}</option>)}
        </SelectInput>
      </div>
    </section>
  );
}
