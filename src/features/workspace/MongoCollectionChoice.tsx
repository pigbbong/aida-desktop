import { useRef, type FormEvent } from "react";
import type { NosqlCollection } from "../../lib/desktop";
import type { Copy } from "./i18n";
import { Button, Checkbox, DialogActions, DialogError, InlineNotice, useFocusOnShow } from "../../components/ui";
import type { ShownError } from "../../lib/errorMessages";
import { formatCount } from "../../lib/format";
import type { AppLocale } from "../../types/domain";

type Props = {
  copy: Copy;
  locale: AppLocale;
  /** 연결해 찾은 컬렉션(이름, 종류, 서버의 문서 수 추정). */
  collections: NosqlCollection[];
  /** 프로젝트에 이미 있는 컬렉션. 체크·잠금으로 보이고 다시 더하지 않는다. */
  addedCollections: readonly string[];
  selected: ReadonlySet<string>;
  isBusy: boolean;
  busyMessage: string | null;
  error: ShownError | null;
  onSelectedChange: (selected: ReadonlySet<string>) => void;
  onCancel: () => void;
  onBack: () => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
};

/** MongoDB 연결로 찾은 컬렉션 중 더할 것을 고르는 화면. 문서 수 추정을 함께 보여 큰 컬렉션을 알아보게 한다. */
export function MongoCollectionChoice({ copy, locale, collections, addedCollections, selected, isBusy, busyMessage, error, onSelectedChange, onCancel, onBack, onSubmit }: Props) {
  const text = copy.mongo;
  // 연결 확인으로 이 화면이 나타나면 누른 단추가 사라진다: 포커스를 첫 컬렉션으로(ui-foundation §6).
  const formRef = useRef<HTMLFormElement>(null);
  useFocusOnShow(formRef);
  const added = new Set(addedCollections);
  const reconnecting = addedCollections.length > 0;
  const newCollections = collections.filter((collection) => !added.has(collection.name));
  const listedAdded = collections.length - newCollections.length;

  const toggle = (name: string, checked: boolean) => {
    const next = new Set(selected);
    if (checked) next.add(name);
    else next.delete(name);
    onSelectedChange(next);
  };
  const hint = (collection: NosqlCollection) => [
    collection.kind === "VIEW" ? text.view : null,
    collection.documentEstimate === null ? text.noEstimate : text.documentEstimate(formatCount(collection.documentEstimate, locale)),
  ].filter(Boolean).join(" · ");
  // 다시 연결하며 새로 고른 것이 없으면 이미 추가한 컬렉션으로 연결 정보만 갱신한다. 그 컬렉션이 목록에 없으면 보낼 것이 없다.
  const canSaveConnectionOnly = reconnecting && listedAdded > 0;

  return (
    <form ref={formRef} autoComplete="off" onSubmit={onSubmit}>
      {collections.length === 0 ? <InlineNotice tone="info" title={text.noCollections} /> : (
        <>
          <div className="table-choice-toolbar">
            <span role="status">
              {copy.databaseSelectedCount(selected.size, newCollections.length)}
              {listedAdded > 0 && ` · ${text.addedCount(listedAdded)}`}
            </span>
            <Button variant="ghost" disabled={isBusy || newCollections.length === 0}
              onClick={() => onSelectedChange(new Set(newCollections.map((collection) => collection.name)))}>{copy.databaseSelectAll}</Button>
            <Button variant="ghost" disabled={isBusy} onClick={() => onSelectedChange(new Set())}>{copy.databaseClearSelection}</Button>
          </div>
          <div className="table-choice-list">
            <div className="table-choice-schema">
              {collections.map((collection) => added.has(collection.name) ? (
                <Checkbox key={collection.name} label={collection.name} hint={`${copy.databaseAlreadyAdded} · ${hint(collection)}`} checked disabled onChange={() => undefined} />
              ) : (
                <Checkbox key={collection.name} label={collection.name} hint={hint(collection)} checked={selected.has(collection.name)} disabled={isBusy}
                  onChange={(checked) => toggle(collection.name, checked)} />
              ))}
            </div>
          </div>
        </>
      )}
      {isBusy && busyMessage && <InlineNotice tone="info" title={busyMessage} role="status" />}
      <DialogError message={error} />
      <DialogActions>
        <Button variant="secondary" disabled={isBusy} onClick={onCancel}>{copy.cancel}</Button>
        <Button variant="secondary" disabled={isBusy} onClick={onBack}>{copy.databaseBackToConnection}</Button>
        <Button type="submit" variant="primary" disabled={isBusy || (selected.size === 0 && !canSaveConnectionOnly)}>
          {isBusy ? text.adding
            : selected.size === 0 && canSaveConnectionOnly ? copy.databaseSaveConnectionOnly : copy.databaseAddSelected(selected.size)}
        </Button>
      </DialogActions>
    </form>
  );
}
