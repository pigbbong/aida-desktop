import { forwardRef, type InputHTMLAttributes, type ReactNode, type SelectHTMLAttributes, type TextareaHTMLAttributes } from "react";

/** 라벨 + 컨트롤 + 선택적 힌트. 컨트롤은 맞는 id를 가져야 한다. */
export function Field({ label, htmlFor, hint, children, className }: {
  label: ReactNode;
  htmlFor: string;
  hint?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <div className={`ui-field${className ? ` ${className}` : ""}`}>
      <label className="ui-field-label" htmlFor={htmlFor}>{label}</label>
      {children}
      {hint && <p className="ui-field-hint">{hint}</p>}
    </div>
  );
}

export const TextInput = forwardRef<HTMLInputElement, InputHTMLAttributes<HTMLInputElement>>(function TextInput({ className, ...rest }, ref) {
  return <input ref={ref} className={`ui-input${className ? ` ${className}` : ""}`} {...rest} />;
});

export const SelectInput = forwardRef<HTMLSelectElement, SelectHTMLAttributes<HTMLSelectElement>>(function SelectInput({ className, ...rest }, ref) {
  return <select ref={ref} className={`ui-select${className ? ` ${className}` : ""}`} {...rest} />;
});

export const TextArea = forwardRef<HTMLTextAreaElement, TextareaHTMLAttributes<HTMLTextAreaElement>>(function TextArea({ className, ...rest }, ref) {
  return <textarea ref={ref} className={`ui-textarea${className ? ` ${className}` : ""}`} {...rest} />;
});

export type ChoiceOption<T extends string> = { value: T; title: string; description?: string };

/** 제목과 선택지마다 선택적 한 줄 설명이 있는 라디오 목록. */
export function ChoiceGroup<T extends string>({ legend, hint, name, value, options, disabled, onChange }: {
  legend: string;
  hint?: string;
  name: string;
  value: T;
  options: ReadonlyArray<ChoiceOption<T>>;
  disabled?: boolean;
  onChange: (value: T) => void;
}) {
  return (
    <fieldset className="ui-choice-group" disabled={disabled}>
      <legend>{legend}</legend>
      {hint && <p className="ui-choice-group-hint">{hint}</p>}
      {options.map((option) => (
        <label className="ui-choice" key={option.value}>
          <input type="radio" name={name} checked={value === option.value} onChange={() => onChange(option.value)} />
          <span>
            <span className="ui-choice-title">{option.title}</span>
            {option.description && <span className="ui-choice-description">{option.description}</span>}
          </span>
        </label>
      ))}
    </fieldset>
  );
}

/** 폼을 모드 사이에서 바꾸는 작은 단일 선택 컨트롤. */
export function SegmentedControl<T extends string>({ legend, name, value, options, disabled, onChange }: {
  legend: string;
  name: string;
  value: T;
  /** `disabled` 선택지는 보이는 채로 두고 `title`이 이유를 설명한다(ui-foundation §8 Disabled). */
  options: ReadonlyArray<{ value: T; label: string; disabled?: boolean; title?: string }>;
  disabled?: boolean;
  onChange: (value: T) => void;
}) {
  return (
    <fieldset className="ui-segmented" disabled={disabled}>
      <legend>{legend}</legend>
      {options.map((option) => (
        <label className={`ui-segment${option.disabled ? " disabled" : ""}`} key={option.value} title={option.title}>
          <input type="radio" name={name} checked={value === option.value} disabled={option.disabled} onChange={() => onChange(option.value)} />
          <span className="truncate">{option.label}</span>
        </label>
      ))}
    </fieldset>
  );
}

/** 라벨과 선택적 힌트가 있는 켜기/끄기 선택(ui-foundation §4 Radio/Checkbox). */
export function Checkbox({ label, hint, checked, disabled, onChange }: {
  label: string;
  hint?: string;
  checked: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <label className="ui-checkbox">
      <input type="checkbox" checked={checked} disabled={disabled} onChange={(event) => onChange(event.target.checked)} />
      <span className="ui-checkbox-text">
        <span>{label}</span>
        {hint && <small className="ui-checkbox-hint">{hint}</small>}
      </span>
    </label>
  );
}

/** 바로 적용되는 켜기/끄기(설정 한 줄의 끝). 이름은 옆에 보이는 글자의 id로 준다. */
export function Switch({ labelledBy, describedBy, checked, disabled, onChange }: {
  labelledBy: string;
  describedBy?: string;
  checked: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <button type="button" role="switch" className="ui-switch" aria-checked={checked} aria-labelledby={labelledBy} aria-describedby={describedBy}
      disabled={disabled} onClick={() => onChange(!checked)} />
  );
}
