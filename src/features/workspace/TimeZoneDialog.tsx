import { useState, type Dispatch, type SetStateAction } from "react";
import { Button, Dialog, DialogActions, DialogError, Field } from "../../components/ui";
import type { DataSource, WorkspaceState } from "../../types/domain";
import type { ColumnMetadataCopy, Copy } from "./i18n";
import { TimeZoneFields } from "./TimeZoneFields";
import { applyTimeZone, joinTimeZone, PartialTimeZoneSave, type TimeZoneChoice } from "./timeZones";
import { caughtError } from "./workspaceUtils";
import type { ShownError } from "../../lib/errorMessages";

/** 나머지를 세기 전에 이름으로 나열하는 테이블 수. */
const SHOWN_TABLES = 8;

type Props = {
  /** 시간대가 없는 날짜·시간 컬럼을 가진 프로젝트 소스(비어 있지 않은 항목만). */
  targets: Array<{ source: DataSource; fields: string[] }>;
  isSaving: boolean;
  setIsSaving: (saving: boolean) => void;
  setWorkspaceState: Dispatch<SetStateAction<WorkspaceState | null>>;
  copy: Copy;
  text: ColumnMetadataCopy;
  onClose: () => void;
};

/** 시간대가 없는 프로젝트의 모든 날짜·시간 컬럼에 줄 시간대 하나. 시간대가 있는 컬럼은 유지한다. 미리 고른 것은 없다. */
export function TimeZoneDialog({ targets, isSaving, setIsSaving, setWorkspaceState, copy, text, onClose }: Props) {
  const [zone, setZone] = useState<{ choice: TimeZoneChoice; offset: string }>({ choice: "", offset: "" });
  const [error, setError] = useState<ShownError | null>(null);
  const columns = targets.reduce((total, target) => total + target.fields.length, 0);

  const apply = async () => {
    const timeZone = joinTimeZone(zone.choice, zone.offset);
    if (timeZone === null) {
      setError(text.timeZoneInvalid);
      return;
    }
    if (!timeZone) return; // 아무것도 고르지 않음: 어떤 컬럼도 저장하지 않는다
    setIsSaving(true);
    setError(null);
    let saved = false;
    try {
      const state = await applyTimeZone(targets, timeZone);
      if (state) setWorkspaceState(state);
      saved = true;
    } catch (applyError) {
      // 실패 전에 저장한 컬럼을 보여 주므로, 목록(과 다시 시도)은 남은 것만 담는다.
      if (applyError instanceof PartialTimeZoneSave && applyError.state) setWorkspaceState(applyError.state);
      setError(caughtError(applyError));
    } finally {
      setIsSaving(false);
    }
    if (saved) onClose();
  };

  return (
    <Dialog title={text.timeZoneDialogTitle} description={text.timeZoneDialogDescription(columns, targets.length)} closeLabel={copy.close}
      busy={isSaving} onClose={onClose}>
      <form onSubmit={(event) => { event.preventDefault(); void apply(); }}>
        <Field label={text.timeZone} htmlFor="bulk-time-zone" hint={text.timeZoneHint}>
          <TimeZoneFields id="bulk-time-zone" choice={zone.choice} offset={zone.offset} disabled={isSaving} text={text}
            onChange={(choice, offset) => setZone({ choice, offset })} />
        </Field>
        <div aria-label={text.timeZoneDialogTables}>
          <p className="ui-field-hint">{text.timeZoneDialogTables}</p>
          <ul className="analysis-list">
            {targets.slice(0, SHOWN_TABLES).map(({ source, fields }) => (
              <li key={source.id}>{source.displayName} · {fields.join(", ")}</li>
            ))}
            {targets.length > SHOWN_TABLES && <li>{text.timeZoneDialogMore(targets.length - SHOWN_TABLES)}</li>}
          </ul>
        </div>
        <DialogError message={error} />
        <DialogActions>
          <Button variant="secondary" disabled={isSaving} onClick={onClose}>{copy.cancel}</Button>
          <Button type="submit" variant="primary" disabled={isSaving || !zone.choice}>{text.timeZoneApply}</Button>
        </DialogActions>
      </form>
    </Dialog>
  );
}
