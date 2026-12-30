import type { FormEvent } from "react";
import type { DatabaseTableName } from "../../lib/desktop";
import type { Copy } from "./i18n";
import { Button, Checkbox, DialogActions, DialogError, InlineNotice } from "../../components/ui";
import type { ShownError } from "../../lib/errorMessages";

export const tableKey = (name: DatabaseTableName) => JSON.stringify([name.catalog, name.schema, name.table]);

type Props = {
  copy: Copy;
  /** 연결해 찾은 테이블(스키마·데이터셋별로 묶어 보인다). */
  tables: DatabaseTableName[];
  /** 프로젝트에 이미 있는 테이블. 체크·잠금으로 보이고 다시 더하지 않는다. */
  addedTables: readonly DatabaseTableName[];
  selected: ReadonlySet<string>;
  isBusy: boolean;
  error: ShownError | null;
  onSelectedChange: (selected: ReadonlySet<string>) => void;
  onCancel: () => void;
  onBack: () => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
};

/** 연결로 찾은 테이블 중 더할 것을 고르는 화면(RDB 직접 연결과 Cloud 연결이 같이 쓴다). */
export function DatabaseTableChoice({ copy, tables, addedTables, selected, isBusy, error, onSelectedChange, onCancel, onBack, onSubmit }: Props) {
  const added = new Set(addedTables.map(tableKey));
  // 다시 연결인지는 프로젝트에 이 연결의 테이블이 있는지로 정한다(이번 목록과 겹치는지와는 따로다).
  const reconnecting = addedTables.length > 0;
  const newTables = tables.filter((name) => !added.has(tableKey(name)));
  const listedAdded = tables.length - newTables.length;
  const schemas = [...new Set(tables.map((name) => name.schema))];

  const toggle = (name: DatabaseTableName, checked: boolean) => {
    const next = new Set(selected);
    if (checked) next.add(tableKey(name));
    else next.delete(tableKey(name));
    onSelectedChange(next);
  };

  return (
    <form autoComplete="off" onSubmit={onSubmit}>
      {tables.length === 0 ? <InlineNotice tone="info" title={copy.databaseNoTables} /> : (
        <>
          <div className="table-choice-toolbar">
            <span role="status">
              {copy.databaseSelectedCount(selected.size, newTables.length)}
              {listedAdded > 0 && ` · ${copy.databaseAddedTables(listedAdded)}`}
            </span>
            <Button variant="ghost" disabled={isBusy || newTables.length === 0} onClick={() => onSelectedChange(new Set(newTables.map(tableKey)))}>{copy.databaseSelectAll}</Button>
            <Button variant="ghost" disabled={isBusy} onClick={() => onSelectedChange(new Set())}>{copy.databaseClearSelection}</Button>
          </div>
          <div className="table-choice-list">
            {schemas.map((schema) => (
              <fieldset key={schema} className="table-choice-schema">
                <legend>{schema}</legend>
                {tables.filter((name) => name.schema === schema).map((name) => added.has(tableKey(name)) ? (
                  <Checkbox key={tableKey(name)} label={name.table} hint={copy.databaseAlreadyAdded} checked disabled onChange={() => undefined} />
                ) : (
                  <Checkbox key={tableKey(name)} label={name.table} checked={selected.has(tableKey(name))} disabled={isBusy}
                    onChange={(checked) => toggle(name, checked)} />
                ))}
              </fieldset>
            ))}
          </div>
        </>
      )}
      <DialogError message={error} />
      <DialogActions>
        <Button variant="secondary" disabled={isBusy} onClick={onCancel}>{copy.cancel}</Button>
        <Button variant="secondary" disabled={isBusy} onClick={onBack}>{copy.databaseBackToConnection}</Button>
        {/* 다시 연결하며 새 테이블을 고르지 않으면 연결 설정·비밀만 갱신한다(backend가 더할 것이 없어도 연결을 갱신). */}
        <Button type="submit" variant="primary" disabled={isBusy || (selected.size === 0 && !reconnecting)}>
          {isBusy ? copy.databaseAddingTables
            : selected.size === 0 && reconnecting ? copy.databaseSaveConnectionOnly : copy.databaseAddSelected(selected.size)}
        </Button>
      </DialogActions>
    </form>
  );
}
