import { Button, Dialog, DialogActions, DialogError, Field, TextInput } from "../../components/ui";
import type { Copy } from "./i18n";
import type { ShownError } from "../../lib/errorMessages";

/** 채팅 세션의 이름을 바꾼다(이름 필수). 새 채팅은 이름 없이 첫 메시지로 만들어지고 첫 질문이 이름을 붙인다. */
export function ChatNameDialog({ value, error, isSaving, copy, onChange, onClose, onSubmit }: {
  value: string;
  error: ShownError | null;
  isSaving: boolean;
  copy: Copy;
  onChange: (value: string) => void;
  onClose: () => void;
  onSubmit: () => void;
}) {
  return (
    <Dialog
      title={copy.renameTab}
      closeLabel={copy.close}
      busy={isSaving}
      closeOnBackdrop={false}
      onClose={onClose}
    >
      <form onSubmit={(event) => { event.preventDefault(); onSubmit(); }}>
        <Field label={copy.chatName} htmlFor="chat-name">
          <TextInput id="chat-name" data-autofocus maxLength={80} value={value} disabled={isSaving} onChange={(event) => onChange(event.target.value)} />
        </Field>
        <DialogError message={error} />
        <DialogActions>
          <Button variant="secondary" disabled={isSaving} onClick={onClose}>{copy.cancel}</Button>
          <Button type="submit" variant="primary" disabled={isSaving}>{copy.renameTab}</Button>
        </DialogActions>
      </form>
    </Dialog>
  );
}
