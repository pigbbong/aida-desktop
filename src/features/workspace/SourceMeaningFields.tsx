import { Button, Field, IconButton, Plus, SelectInput, TextArea, TextInput, X } from "../../components/ui";
import type { ColumnMetadataCopy } from "./i18n";
import type { SourceMeaning } from "./sourceMeaning";
import { TimeZoneFields } from "./TimeZoneFields";
import type { TimeZoneChoice } from "./timeZones";

type Props = {
  fieldNames: readonly string[];
  meaning: SourceMeaning;
  disabled: boolean;
  text: ColumnMetadataCopy;
  onChange: (next: SourceMeaning) => void;
  /** 시간대가 없는 이 소스의 날짜·시간 컬럼에 줄 시간대. 그런 컬럼이 없으면 숨긴다. */
  timeZone: { choice: TimeZoneChoice; offset: string; unzoned: number; total: number };
  onTimeZoneChange: (choice: TimeZoneChoice, offset: string) => void;
  /** 제목과 안내를 보인다(접힌 영역 안에서 그 영역 제목이 대신하면 false). */
  titled?: boolean;
};

/**
 * 소스의 숫자가 뜻하는 것을 필드로: 한 행, 행을 구분하는 컬럼, 날짜 기준,
 * 항상 빼는 행, 각 지표의 식. 메모와 함께 저장한다(sourceMeaning.composeNote).
 * 시간대는 메모에 들어가지 않고 날짜·시간 컬럼에 저장한다(ColumnMetadata.timeZone).
 */
export function SourceMeaningFields({ fieldNames, meaning, disabled, text, onChange, timeZone, onTimeZoneChange, titled = true }: Props) {
  const set = (patch: Partial<SourceMeaning>) => onChange({ ...meaning, ...patch });
  const remaining = fieldNames.filter((name) => !meaning.uniqueKey.includes(name));
  return (
    <div className="source-meaning" aria-label={text.meaningTitle}>
      {titled && <h3>{text.meaningTitle}</h3>}
      {titled && <p className="ui-field-hint">{text.meaningHint}</p>}
      <Field label={text.meaningRow} htmlFor="source-meaning-row" hint={text.meaningRowHint}>
        <TextInput id="source-meaning-row" maxLength={200} value={meaning.row} disabled={disabled} onChange={(event) => set({ row: event.target.value })} />
      </Field>
      <Field label={text.meaningUniqueKey} htmlFor="source-meaning-key" hint={text.meaningUniqueKeyHint}>
        <div className="source-meaning-keys">
          {meaning.uniqueKey.map((name) => (
            <span key={name} className="source-meaning-key">
              {name}
              <IconButton icon={X} label={text.meaningRemoveKey(name)} disabled={disabled}
                onClick={() => set({ uniqueKey: meaning.uniqueKey.filter((item) => item !== name) })} />
            </span>
          ))}
          <SelectInput id="source-meaning-key" value="" disabled={disabled || remaining.length === 0}
            onChange={(event) => event.target.value && set({ uniqueKey: [...meaning.uniqueKey, event.target.value] })}>
            <option value="">{text.meaningAddKey}</option>
            {remaining.map((name) => <option key={name} value={name}>{name}</option>)}
          </SelectInput>
        </div>
      </Field>
      <div className="form-grid">
        <label htmlFor="source-meaning-date">{text.meaningDateField}</label>
        <SelectInput id="source-meaning-date" value={meaning.dateField} disabled={disabled} onChange={(event) => set({ dateField: event.target.value })}>
          <option value="">{text.meaningNoDateField}</option>
          {fieldNames.map((name) => <option key={name} value={name}>{name}</option>)}
        </SelectInput>
        {timeZone.total > 0 && (
          <>
            <label htmlFor="source-meaning-timezone">{text.meaningTimezone}</label>
            <TimeZoneFields id="source-meaning-timezone" choice={timeZone.choice} offset={timeZone.offset} disabled={disabled} text={text}
              onChange={onTimeZoneChange} />
          </>
        )}
      </div>
      {timeZone.total > 0 && <p className="ui-field-hint">{text.meaningTimezoneHint(timeZone.unzoned, timeZone.total)}</p>}
      <Field label={text.meaningExclusions} htmlFor="source-meaning-exclusions" hint={text.meaningExclusionsHint}>
        <TextArea id="source-meaning-exclusions" maxLength={1000} value={meaning.exclusions} disabled={disabled}
          onChange={(event) => set({ exclusions: event.target.value })} />
      </Field>
      <div className="value-meanings">
        <div className="value-meanings-header">
          <div>
            <h3>{text.metricsTitle}</h3>
            <p className="ui-field-hint">{text.metricsHint}</p>
          </div>
          <Button variant="secondary" icon={Plus} disabled={disabled} onClick={() => set({ metrics: [...meaning.metrics, { name: "", formula: "" }] })}>
            {text.addMetric}
          </Button>
        </div>
        {meaning.metrics.map((metric, index) => (
          <div key={index} className="value-meaning-row">
            <TextInput aria-label={`${text.metricName} ${index + 1}`} placeholder={text.metricName} maxLength={80} value={metric.name} disabled={disabled}
              onChange={(event) => set({ metrics: meaning.metrics.map((item, itemIndex) => itemIndex === index ? { ...item, name: event.target.value } : item) })} />
            <TextInput aria-label={`${text.metricFormula} ${index + 1}`} placeholder={text.metricFormula} maxLength={400} value={metric.formula} disabled={disabled}
              onChange={(event) => set({ metrics: meaning.metrics.map((item, itemIndex) => itemIndex === index ? { ...item, formula: event.target.value } : item) })} />
            <IconButton icon={X} label={`${text.removeMetric} ${index + 1}`} disabled={disabled}
              onClick={() => set({ metrics: meaning.metrics.filter((_, itemIndex) => itemIndex !== index) })} />
          </div>
        ))}
      </div>
    </div>
  );
}
