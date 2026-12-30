import { Button, Disclosure, Field, IconButton, Plus, SelectInput, TextArea, TextInput, X } from "../../components/ui";
import type { SemanticType, StoredAsChoice } from "../../types/domain";
import { meaningOfCode, meaningRows, withCodeMeaning, type ColumnDraft } from "./columnDrafts";
import type { ColumnMetadataCopy } from "./i18n";
import { TimeZoneFields } from "./TimeZoneFields";
import { semanticTypeLabel, semanticTypeOptions } from "./workspaceUtils";

const storedAsFormats: StoredAsChoice[] = ["YYYYMMDD", "YYYY.MM.DD", "YYYY/MM/DD", "number with thousands commas"];

type Props = {
  fieldName: string;
  /** 이름 옆에 보이는 타입. */
  type: string;
  draft: ColumnDraft;
  /** 연결 때 읽은 방식(자동이면 보여 줌). */
  observedReading?: StoredAsChoice | string;
  /** 시간대를 고를 수 있는 날짜·시간 컬럼이면 "TIME", 타입이 시간대를 가지면 "DECLARED". */
  timeKind: "TIME" | "DECLARED" | null;
  /** 연결 때 본 저장값(빈 값 제외). */
  codes: string[];
  /** 사이드바에서 이 컬럼을 눌러 열었으면 설명에 포커스를 둔다. */
  autoFocus?: boolean;
  /** 고급 설정을 펼쳐 둔다(저장하다 그 안에 고칠 것이 있을 때). */
  advancedOpen?: boolean;
  disabled: boolean;
  text: ColumnMetadataCopy;
  onChange: (next: ColumnDraft) => void;
};

/**
 * 메타데이터 화면의 오른쪽: 고른 컬럼의 설명, 저장된 값과 뜻, 접힌 "고급 설정"(의미 타입·단위·값 읽는 법·시간대·계산 규칙: 대부분 AIDA가
 * 정하거나 틀렸을 때만 고치는 것). 저장값이 몇 가지뿐인 컬럼은 그 값이 줄로 미리 있어 뜻만 적는다. 다른 값은 "값 추가"로 직접 적는다.
 */
export function ColumnDetailsFields({
  fieldName, type, draft, observedReading, timeKind, codes, autoFocus = false, advancedOpen = false, disabled, text, onChange,
}: Props) {
  const set = (patch: Partial<ColumnDraft>) => onChange({ ...draft, ...patch });
  const id = (name: string) => `column-${name}-${fieldName}`;
  const rows = meaningRows(draft, codes);
  const count = rows.codes.length + rows.others.length;
  const setEntry = (index: number, patch: { value?: string; meaning?: string }) =>
    set({ valueMeanings: draft.valueMeanings.map((item, at) => at === index ? { ...item, ...patch } : item) });
  return (
    <section className="column-details" aria-label={text.detailsOf(fieldName)}>
      <h3 className="column-details-title">{fieldName} <span className="column-list-type">{type}</span></h3>
      <Field label={text.description} htmlFor={id("description")}>
        <TextArea id={id("description")} aria-label={`${text.columnDescription} ${fieldName}`} maxLength={2000} rows={3} disabled={disabled}
          placeholder={text.descriptionPlaceholder} data-autofocus={autoFocus || undefined}
          value={draft.description} onChange={(event) => set({ description: event.target.value })} />
      </Field>
      <section className="value-meanings" aria-label={text.valueMeanings}>
        <div className="value-meanings-header">
          <h4>{text.valueMeanings}{count > 0 && <span className="value-meanings-count">{text.valueCount(count)}</span>}</h4>
          <Button variant="ghost" icon={Plus} disabled={disabled} onClick={() => set({ valueMeanings: [...draft.valueMeanings, { value: "", meaning: "", typed: true }] })}>
            {text.addValueMeaning}
          </Button>
        </div>
        {rows.manyValues.length > 0
          ? <p className="ui-field-hint">{text.manyValues(rows.manyValues.join(", "))}</p>
          : count === 0 && <p className="ui-field-hint">{text.noStoredValues}</p>}
        {rows.codes.map((code) => (
          <div key={`code-${code}`} className="value-meaning-row">
            <span className="value-meaning-code">{code}</span>
            <TextInput aria-label={text.meaningOf(code)} placeholder={text.meaning} maxLength={2000} value={meaningOfCode(draft, code)} disabled={disabled}
              onChange={(event) => onChange(withCodeMeaning(draft, code, event.target.value))} />
          </div>
        ))}
        {rows.others.map((index, at) => (
          <div key={`entry-${index}`} className="value-meaning-row">
            <TextInput aria-label={`${text.value} ${at + 1}`} placeholder={text.value} maxLength={256} value={draft.valueMeanings[index].value} disabled={disabled}
              onChange={(event) => setEntry(index, { value: event.target.value })} />
            <TextInput aria-label={`${text.meaning} ${at + 1}`} placeholder={text.meaning} maxLength={2000} value={draft.valueMeanings[index].meaning} disabled={disabled}
              onChange={(event) => setEntry(index, { meaning: event.target.value })} />
            <IconButton icon={X} label={`${text.removeValueMeaning} ${at + 1}`} disabled={disabled}
              onClick={() => set({ valueMeanings: draft.valueMeanings.filter((_, entry) => entry !== index) })} />
          </div>
        ))}
      </section>
      <Disclosure key={advancedOpen ? "open" : "closed"} defaultOpen={advancedOpen} className="column-advanced"
        summary={<>{text.advanced} <span className="column-advanced-items">{[text.semanticType, text.unit, text.storedAs, ...(timeKind ? [text.timeZone] : []), text.columnRule].join(" · ")}</span></>}>
        <div className="form-grid">
          <label htmlFor={id("semantic-type")}>{text.semanticType}</label>
          <SelectInput id={id("semantic-type")} value={draft.semanticType ?? ""} disabled={disabled} onChange={(event) => set({ semanticType: (event.target.value || null) as SemanticType | null })}>
            <option value="">{text.noSemanticType}</option>
            {semanticTypeOptions.map((option) => <option key={option} value={option}>{semanticTypeLabel(option, text.semanticTypes)}</option>)}
          </SelectInput>
          <label htmlFor={id("unit")}>{text.unit}</label>
          <TextInput id={id("unit")} maxLength={64} value={draft.unit} disabled={disabled} placeholder={text.unitHint} onChange={(event) => set({ unit: event.target.value })} />
          <label htmlFor={id("stored-as")}>{text.storedAs}</label>
          <SelectInput id={id("stored-as")} value={draft.storedAs} disabled={disabled} title={text.storedAsHint} onChange={(event) => set({ storedAs: event.target.value as StoredAsChoice })}>
            <option value="">{observedReading ? text.storedAsAutomaticFound(text.storedAsLabel(observedReading)) : text.storedAsAutomatic}</option>
            <option value="AS_IS">{text.storedAsAsIs}</option>
            {storedAsFormats.map((format) => <option key={format} value={format}>{text.storedAsLabel(format)}</option>)}
          </SelectInput>
          {timeKind === "TIME" && (
            <>
              <label htmlFor={id("time-zone")}>{text.timeZone}</label>
              <TimeZoneFields id={id("time-zone")} choice={draft.zone.choice} offset={draft.zone.offset} disabled={disabled} text={text}
                onChange={(choice, offset) => set({ zone: { choice, offset } })} />
            </>
          )}
        </div>
        {timeKind === "DECLARED" && <p className="ui-field-hint">{text.timeZoneDeclared}</p>}
        <Field label={text.columnRule} htmlFor={id("rule")}>
          <TextArea id={id("rule")} maxLength={2000} rows={2} value={draft.rule} disabled={disabled} placeholder={text.columnRulePlaceholder}
            onChange={(event) => set({ rule: event.target.value })} />
        </Field>
      </Disclosure>
    </section>
  );
}
