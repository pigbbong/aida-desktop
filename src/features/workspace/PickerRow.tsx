import { Button } from "../../components/ui";

/** 고른 파일 경로 한 줄과 고르기 버튼(로컬 파일, Cloud 키 파일). */
export function PickerRow({ path, emptyLabel, buttonLabel, label, disabled, onChoose }: {
  path: string;
  emptyLabel: string;
  buttonLabel: string;
  label: string;
  disabled: boolean;
  onChoose: () => void;
}) {
  return (
    <div className="file-picker-row" aria-live="polite" aria-label={label} role="group">
      <span className={`file-picker-path${path ? "" : " empty"}`} title={path || undefined}>{path || emptyLabel}</span>
      <Button variant="secondary" data-autofocus disabled={disabled} onClick={onChoose}>{buttonLabel}</Button>
    </div>
  );
}
