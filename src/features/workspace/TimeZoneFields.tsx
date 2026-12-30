import { SelectInput, TextInput } from "../../components/ui";
import type { ColumnMetadataCopy } from "./i18n";
import type { TimeZoneChoice } from "./timeZones";

type Props = {
  id: string;
  choice: TimeZoneChoice;
  offset: string;
  disabled: boolean;
  text: ColumnMetadataCopy;
  onChange: (choice: TimeZoneChoice, offset: string) => void;
};

/** 저장된 시간대를 선택으로(설정 안 함, UTC, 현지 시각, 고정 offset), 그리고 고르면 offset. */
export function TimeZoneFields({ id, choice, offset, disabled, text, onChange }: Props) {
  return (
    <div className="time-zone-fields">
      <SelectInput id={id} value={choice} disabled={disabled} onChange={(event) => onChange(event.target.value as TimeZoneChoice, offset)}>
        <option value="">{text.timeZoneNotSet}</option>
        <option value="UTC">{text.timeZoneUtc}</option>
        <option value="LOCAL">{text.timeZoneLocal}</option>
        <option value="OFFSET">{text.timeZoneOffset}</option>
      </SelectInput>
      {choice === "OFFSET" && (
        <TextInput aria-label={text.timeZoneOffsetLabel} maxLength={6} value={offset} placeholder={text.timeZoneOffsetHint} disabled={disabled}
          onChange={(event) => onChange(choice, event.target.value)} />
      )}
    </div>
  );
}
