import { useEffect, useRef } from "react";
import { InlineNotice, SelectInput } from "../../components/ui";
import { formatDateTime } from "../../lib/format";
import type { AppLocale, LlmModelOption } from "../../types/domain";
import type { Copy } from "./i18n";

/** 목록이 보이는 문장. API key와 ChatGPT 플랜이 각자 자기 말을 쓴다. */
export type ModelListWords = {
  notCheckedHint: string;
  emptyTitle: string;
  emptyDetail: string;
};

/**
 * 모델 목록: 묶음 없이 한 목록으로, AIDA가 검증한 모델을 먼저 두고 그 밖의 모델을 이어 둔다(각자 받은 순서). 목록에 없는 지금 선택은 "(현재 선택)".
 * API key 줄(사용 중인 API)과 ChatGPT 플랜이 함께 쓴다.
 */
export function LlmModelSelect({ model, models, modelsCheckedAt, words, locale, copy, disabled, onSelect }: {
  model: string | null;
  models: LlmModelOption[];
  modelsCheckedAt: string | null;
  words: ModelListWords;
  locale: AppLocale;
  copy: Copy;
  disabled: boolean;
  onSelect: (model: string) => void;
}) {
  const ordered = [...models.filter((option) => option.verified), ...models.filter((option) => !option.verified)];
  const listed = models.some((option) => option.id === model);
  const checkedAt = formatDateTime(modelsCheckedAt, locale);
  // 모델을 고르면 저장하는 동안 목록이 꺼져 focus가 body로 빠진다. 다시 켜질 때 focus를 잃은 채면 목록으로 돌려
  // 키보드로 계속 고르고 Esc로 창을 닫을 수 있게 한다(그 사이 사용자가 다른 곳으로 옮겼으면 건드리지 않는다).
  const select = useRef<HTMLSelectElement>(null);
  const refocus = useRef(false);
  useEffect(() => {
    if (disabled || !refocus.current) return;
    refocus.current = false;
    const active = document.activeElement;
    if (!active || active === document.body) select.current?.focus();
  }, [disabled]);
  return (
    <>
      <label htmlFor="llm-model">{copy.gptModel}</label>
      <SelectInput ref={select} id="llm-model" value={model ?? ""} disabled={disabled}
        onChange={(event) => {
          const picked = event.target.value;
          if (picked && picked !== model) {
            refocus.current = true;
            onSelect(picked);
          }
        }}>
        {model === null && <option value="" disabled>{copy.gptModelPlaceholder}</option>}
        {model !== null && !listed && <option value={model}>{copy.gptModelCurrent(model)}</option>}
        {ordered.map((option) => <option key={option.id} value={option.id}>{option.id}</option>)}
      </SelectInput>
      <p className="model-connection-hint">
        {checkedAt ? copy.gptModelsCheckedAt(checkedAt) : words.notCheckedHint}
      </p>
      {checkedAt && models.length === 0 && (
        <div className="model-connection-notice">
          <InlineNotice tone="warning" title={words.emptyTitle} detail={words.emptyDetail} />
        </div>
      )}
    </>
  );
}
