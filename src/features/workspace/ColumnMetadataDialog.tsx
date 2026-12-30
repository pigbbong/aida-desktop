import { useState, type Dispatch, type SetStateAction } from "react";
import { Button, Dialog, DialogActions, DialogError, Disclosure, Field, InlineNotice, Tabs, TextArea } from "../../components/ui";
import { desktop } from "../../lib/desktop";
import { useErrorSentence, WrittenError, type ShownError } from "../../lib/errorMessages";
import { ownValue } from "../../lib/ownValue";
import type { ColumnMetadataInput, ColumnReference, DataSource, WorkspaceState } from "../../types/domain";
import { ColumnDetailsFields } from "./ColumnDetailsFields";
import { ColumnReferenceField, isCollectionSource } from "./ColumnReferenceField";
import { draftChanged, draftFrom, draftInput, type ColumnDraft } from "./columnDrafts";
import { ColumnList, typeLine } from "./ColumnList";
import { DocumentStructureSection, documentField, documentFieldBadges, isDocumentSource } from "./DocumentFields";
import { EventRolesSection } from "./EventRolesSection";
import { MetadataProfilesSection } from "./MetadataProfilesSection";
import { NoteDefinitionCards } from "./NoteDefinitionCards";
import { SourceMeaningFields } from "./SourceMeaningFields";
import { sourceShape } from "./sourceShape";
import { joinTimeZone, sharedTimeZone, splitTimeZone, timeColumnKind, unzonedTimeColumns } from "./timeZones";
import { composeNote, meaningLabels, parseNote } from "./sourceMeaning";
import { schemaTableName } from "./sourcePresentation";
import type { ColumnMetadataCopy, Copy } from "./i18n";
import { caughtError, getErrorMessage } from "./workspaceUtils";

type Props = {
  source: DataSource;
  /** 열 때 골라 둘 컬럼(사이드바에서 컬럼을 눌렀을 때). 없으면 첫 컬럼. */
  initialField?: string;
  workspaceState: WorkspaceState;
  isSaving: boolean;
  setIsSaving: (saving: boolean) => void;
  setWorkspaceState: Dispatch<SetStateAction<WorkspaceState | null>>;
  copy: Copy;
  columnMetadataCopy: ColumnMetadataCopy;
  onClose: () => void;
  /** 텍스트 파일의 읽기 설정(인코딩)을 연다. 형식이 지원할 때만 단추가 보인다. */
  onOpenTextImport?: () => void;
};

type TabId = "columns" | "source";

/**
 * 데이터 소스 하나의 메타데이터(AIDA가 질문을 이해할 때 쓰는 설명).
 * - 탭 둘: 항목(컬럼·필드) 탭은 왼쪽에 컬럼 목록(ColumnList), 오른쪽에 고른 컬럼의 내용(ColumnDetailsFields)이다. "이 테이블" 탭은 AIDA에게 알려 줄 메모, AIDA가 이해한 것, 접힌 세는 기준과
 *   지표, 형식에만 있는 설정(sourceShape), 프로필.
 * - 문서 컬렉션이면 필드 내용 아래에 가리키는 컬렉션·필드(ColumnReferenceField)를 고른다. 참조는 메타데이터와 따로 저장되지만 같은 저장 단추로 함께 보낸다.
 * - 저장 버튼은 하나: 바뀐 메모와 바뀐 컬럼만 차례로 저장한다. 중간에 실패하면 저장된 것을 반영하고 몇 개를 저장했는지 알린다.
 *   저장한 뒤에도 화면은 열려 있고(메모에서 이해한 것을 바로 보도록), 바뀐 것이 없으면 왼쪽 단추는 "닫기"다.
 * 말(컬럼/필드, 테이블/파일/컬렉션/로그)과 형식별 영역은 `sourceShape`가 정한다.
 */
export function ColumnMetadataDialog({ source: initialSource, initialField, workspaceState, isSaving, setIsSaving, setWorkspaceState, copy, columnMetadataCopy: text, onClose, onOpenTextImport }: Props) {
  const [source, setSource] = useState(initialSource);
  const shape = sourceShape(source);
  const nouns = text.shapeNouns[shape.kind];
  const [tab, setTab] = useState<TabId>("columns");
  const [drafts, setDrafts] = useState<Record<string, ColumnDraft>>({});
  const openedOnField = source.schema.fields.some((field) => field.name === initialField);
  const [selectedField, setSelectedField] = useState<string | null>(openedOnField ? initialField ?? null : source.schema.fields[0]?.name ?? null);
  // 저장하다 고급 설정 안에 고칠 것이 있던 컬럼: 그 컬럼의 고급 설정을 펼쳐 보인다.
  const [advancedField, setAdvancedField] = useState<string | null>(null);
  const errorSentence = useErrorSentence();
  const readings = workspaceState.observedColumns?.[source.id] ?? {};
  const observed = workspaceState.observedValues?.[source.id] ?? {};
  const savedOf = (fieldName: string) => source.columnMetadata.find((metadata) => metadata.fieldName === fieldName);
  const timeKindOf = (fieldName: string) => timeColumnKind(source.schema.fields.find((field) => field.name === fieldName)?.dataType, ownValue(readings, fieldName), source.provider);

  // 이 테이블 탭: 메모의 라벨 붙은 줄은 "세는 기준" 칸이 되고 나머지는 자유 메모로 남는다. 시간대는 메모가 아니라 날짜·시간 컬럼에 저장한다.
  const savedNote = workspaceState.sourceNotes?.find((entry) => entry.sourceId === initialSource.id);
  const [initialNote] = useState(() => parseNote(savedNote?.note ?? "", initialSource.schema.fields.map((field) => field.name)));
  const [meaning, setMeaning] = useState(initialNote.meaning);
  const [note, setNote] = useState(initialNote.freeText);
  const [initialZone] = useState(() => splitTimeZone(sharedTimeZone(initialSource, readings)));
  const [sourceZone, setSourceZone] = useState(initialZone);
  // 저장된 메모·시간대(바뀜을 가리는 기준). 저장하면 지금 값이 새 기준이 된다.
  const [baseline, setBaseline] = useState(() => ({
    note: composeNote(initialNote.meaning, initialNote.freeText, meaningLabels[text.meaningLocale]),
    zone: joinTimeZone(initialZone.choice, initialZone.offset),
  }));
  const [justSaved, setJustSaved] = useState(false);
  const unzoned = unzonedTimeColumns(source, readings);
  const timeColumnCount = source.schema.fields.filter((field) => timeKindOf(field.name) === "TIME").length;
  const sourceNote = workspaceState.sourceNotes?.find((entry) => entry.sourceId === source.id);
  const [error, setError] = useState<ShownError | null>(null);

  const composedNote = composeNote(meaning, note, meaningLabels[text.meaningLocale]);
  const noteChanged = composedNote !== baseline.note;
  const zoneChanged = joinTimeZone(sourceZone.choice, sourceZone.offset) !== baseline.zone;
  const changedColumns = Object.entries(drafts).filter(([fieldName, draft]) => draftChanged(draft, savedOf(fieldName))).map(([fieldName]) => fieldName);

  // 고친 참조(필드마다, null은 지움). 저장된 참조와 같으면 바뀐 것이 아니다.
  const [referenceDrafts, setReferenceDrafts] = useState<Record<string, ColumnReference | null>>({});
  const savedReferenceOf = (fieldName: string) => savedOf(fieldName)?.reference ?? null;
  const referenceOf = (fieldName: string) => fieldName in referenceDrafts ? ownValue(referenceDrafts, fieldName) ?? null : savedReferenceOf(fieldName);
  const sameReference = (left: ColumnReference | null, right: ColumnReference | null) =>
    left === right || (left !== null && right !== null && left.sourceId === right.sourceId && left.field === right.field);
  const changedReferences = Object.keys(referenceDrafts).filter((fieldName) => !sameReference(referenceOf(fieldName), savedReferenceOf(fieldName)));
  const collections = isCollectionSource(source) ? workspaceState.dataSources.filter(isCollectionSource) : [];
  // 저장할 것의 수: 바뀐 필드(내용이나 참조) 하나씩, 메모·시간대는 합쳐서 하나.
  const pending = new Set([...changedColumns, ...changedReferences]).size + (noteChanged || zoneChanged ? 1 : 0);

  const draftOf = (fieldName: string) => ownValue(drafts, fieldName) ?? draftFrom(savedOf(fieldName));
  const setDraft = (fieldName: string, next: ColumnDraft) => {
    setJustSaved(false);
    setDrafts((current) => ({ ...current, [fieldName]: next }));
  };

  /** 공유 busy 표시와 대화상자 오류 처리로 데스크톱 호출을 실행한다. 성공하면 true. */
  const run = async (action: () => Promise<void>): Promise<boolean> => {
    setIsSaving(true);
    setError(null);
    try {
      await action();
      return true;
    } catch (actionError) {
      setError(caughtError(actionError));
      return false;
    } finally {
      setIsSaving(false);
    }
  };

  /** 새 상태를 반영한다. 소스가 바뀌었으면(프로필 적용 등) 고치던 컬럼 값은 저장된 값으로 다시 읽는다. */
  const adoptState = (nextState: WorkspaceState, reload: boolean) => {
    setWorkspaceState(nextState);
    const updated = nextState.dataSources.find((candidate) => candidate.id === source.id);
    if (!updated) return;
    setSource(updated);
    if (reload) {
      setDrafts({});
      setReferenceDrafts({});
    }
  };

  const close = () => {
    if (!isSaving) onClose();
  };

  /**
   * 저장. 컬럼마다 최종 입력 하나를 만든다: 고친 내용에, 표 전체 시간대를 바꿨으면 시간대 없는 날짜·시간 컬럼에 그 시간대를
   * 합친다. 그 컬럼에서 시간대를 따로 고쳤으면 그것이 이긴다. desktop은 컬럼을 통째로 바꾸므로 한 컬럼을 두 번 보내지 않는다.
   * 저장은 단위(메모, 컬럼 하나)마다 확정한다: 메모가 저장되면 그 기준을, 컬럼이 저장되면 그 컬럼의 편집 중 값을
   * 바로 지운다. 중간에 실패하면 실패한 것과 남은 것만 다시 저장 대상으로 남는다.
   */
  const save = async () => {
    const zone = joinTimeZone(sourceZone.choice, sourceZone.offset);
    if (zone === null) {
      setTab("source");
      setError(text.timeZoneInvalid);
      return;
    }
    const zoneTargets = zoneChanged && zone ? unzoned : [];
    const fields = [...new Set([...changedColumns, ...zoneTargets])];
    // 먼저 모든 컬럼을 검사해서, 보내기 전에 고칠 곳을 알린다.
    const inputs: ColumnMetadataInput[] = [];
    for (const fieldName of fields) {
      const saved = savedOf(fieldName);
      const draft = draftOf(fieldName);
      const ownZone = Boolean(ownValue(drafts, fieldName)) && joinTimeZone(draft.zone.choice, draft.zone.offset) !== (saved?.timeZone ?? "");
      const merged = zoneTargets.includes(fieldName) && !ownZone ? { ...draft, zone: splitTimeZone(zone) } : draft;
      const input = draftInput(fieldName, merged, saved, timeKindOf(fieldName) === "TIME");
      if (typeof input === "string") {
        setSelectedField(fieldName);
        setAdvancedField(input === "timeZoneInvalid" ? fieldName : null);
        setTab("columns");
        setError(`${fieldName}: ${input === "valueMeaningIncomplete" ? text.valueMeaningIncomplete : text.timeZoneInvalid}`);
        return;
      }
      inputs.push(input);
    }
    const references = changedReferences.map((fieldName) => ({ fieldName, reference: referenceOf(fieldName) }));
    const total = inputs.length + references.length + (noteChanged ? 1 : 0);
    let done = 0;
    let latest: WorkspaceState | null = null;
    await run(async () => {
      try {
        if (noteChanged) {
          latest = await desktop.updateSourceNote(source.id, composedNote);
          done += 1;
          setBaseline((current) => ({ ...current, note: composedNote }));
        }
        for (const input of inputs) {
          latest = await desktop.updateColumnMetadata(source.id, input);
          done += 1;
          setDrafts((current) => {
            const { [input.fieldName]: _saved, ...rest } = current;
            return rest;
          });
        }
        // 메타데이터 저장은 저장된 참조를 그대로 두므로 참조는 그 뒤에 보낸다.
        for (const { fieldName, reference } of references) {
          latest = await desktop.setColumnReference(source.id, fieldName, reference);
          done += 1;
          setReferenceDrafts((current) => {
            const { [fieldName]: _saved, ...rest } = current;
            return rest;
          });
        }
      } catch (saveError) {
        if (latest) adoptState(latest, false);
        if (done === 0) throw saveError;
        throw new WrittenError(`${text.partialSave(done, total)} ${errorSentence(getErrorMessage(saveError))}`);
      }
      // 표 전체 시간대는 대상 컬럼이 모두 저장된 뒤에 기준이 된다(실패하면 다시 저장할 때 아직 없는 컬럼만 다시 고른다).
      setBaseline((current) => ({ ...current, zone }));
      // 저장한 뒤에도 화면은 열어 둔다: 메모에서 AIDA가 이해한 것을 바로 보고, 이어서 고칠 수 있다.
      if (latest) adoptState(latest, true);
      setJustSaved(true);
    });
  };

  const selected = source.schema.fields.find((field) => field.name === selectedField);
  const selectedKind = selected && timeKindOf(selected.name);
  const locale = workspaceState.preferences.locale;
  // 문서형 컬렉션의 경로는 타입 줄에 구조 사실(목록·섞인 타입·있는 비율)을 덧붙인다.
  const selectedType = selected && [
    typeLine(source, selected.name, ownValue(readings, selected.name), text),
    ...(isDocumentSource(source) ? documentFieldBadges(selected, documentField(source, selected.name), copy, locale).notes : []),
  ].join(" · ");
  const tabs = [
    { id: "columns" as const, label: `${nouns.items} ${source.schema.fields.length}` },
    { id: "source" as const, label: text.sourceTab(nouns.container) },
  ];

  return (
    <Dialog title={text.metadataTitle(schemaTableName(source))} description={text.metadataHint} closeLabel={copy.close} busy={isSaving} size="xl" fill onClose={close}>
      <div className={`metadata-layout ${tab === "columns" ? "columns" : "source"}`}>
        <div className="metadata-nav">
          <Tabs label={text.metadataTabs} items={tabs} current={tab} disabled={isSaving} onSelect={setTab} />
          {tab === "columns" && selectedField && (
            <ColumnList source={source} readings={readings} drafts={drafts} selected={selectedField} itemNoun={nouns.item} text={text} onSelect={setSelectedField} />
          )}
        </div>
        <div className="metadata-panel">
      {tab === "columns" ? (
        selected === undefined ? (
          <InlineNotice tone="warning" title={text.noColumns} />
        ) : (
          <>
          <ColumnDetailsFields key={selected.name} fieldName={selected.name} type={selectedType ?? ""}
            draft={draftOf(selected.name)} observedReading={ownValue(readings, selected.name)?.storedAs}
            timeKind={selectedKind === "TIME" || selectedKind === "DECLARED" ? selectedKind : null} codes={ownValue(observed, selected.name) ?? []}
            autoFocus={openedOnField && selected.name === initialField} advancedOpen={advancedField === selected.name} disabled={isSaving} text={text}
            onChange={(next) => setDraft(selected.name, next)} />
          {collections.length > 0 && (
            <ColumnReferenceField key={`reference-${selected.name}`} source={source} fieldName={selected.name} collections={collections}
              value={referenceOf(selected.name)} disabled={isSaving} text={text}
              onChange={(next) => { setJustSaved(false); setReferenceDrafts((current) => ({ ...current, [selected.name]: next })); }} />
          )}
          </>
        )
      ) : (
        <div className="metadata-source-tab">
          <Field label={text.tellAida} htmlFor="source-note">
            <TextArea id="source-note" maxLength={4000} rows={4} value={note} disabled={isSaving} placeholder={text.tellAidaPlaceholder}
              onChange={(event) => { setJustSaved(false); setNote(event.target.value); }} />
          </Field>
          {(sourceNote?.definitions?.summary.length ?? 0) > 0 && (
            <div aria-label={text.sourceNoteUnderstood}>
              <p className="ui-field-hint">{text.sourceNoteUnderstood}</p>
              <ul className="analysis-list">{sourceNote!.definitions!.summary.map((line, index) => <li key={index}>{line}</li>)}</ul>
            </div>
          )}
          {sourceNote?.definitions && <NoteDefinitionCards definitions={sourceNote.definitions} text={text} />}
          <Disclosure summary={text.countingSection}>
            <SourceMeaningFields fieldNames={source.schema.fields.map((field) => field.name)} meaning={meaning} disabled={isSaving} text={text}
              onChange={(next) => { setJustSaved(false); setMeaning(next); }}
              titled={false}
              timeZone={{ ...sourceZone, unzoned: unzoned.length, total: timeColumnCount }} onTimeZoneChange={(choice, offset) => { setJustSaved(false); setSourceZone({ choice, offset }); }} />
          </Disclosure>
          {shape.sections.includes("eventRoles") && (
            <EventRolesSection source={source} workspaceState={workspaceState} isSaving={isSaving} text={text} copy={copy}
              run={async (action) => { await run(action); }} adoptState={adoptState} />
          )}
          {shape.sections.includes("textImport") && onOpenTextImport && (
            <section className="dialog-section" aria-label={text.fileReading}>
              <h3>{text.fileReading}</h3>
              <p className="ui-field-hint">{text.fileReadingHint}</p>
              <div><Button variant="secondary" disabled={isSaving || pending > 0} title={pending > 0 ? text.saveFirst : undefined} onClick={onOpenTextImport}>{copy.textImportSettings}</Button></div>
            </section>
          )}
          <DocumentStructureSection source={source} copy={copy} locale={locale} />
          <MetadataProfilesSection source={source} workspaceState={workspaceState} isSaving={isSaving} text={text} copy={copy}
            run={async (action) => { await run(action); }} adoptState={adoptState} setWorkspaceState={setWorkspaceState} />
        </div>
      )}
        </div>
      </div>
      <DialogError message={error} />
      <div className="metadata-footer">
        <span className="ui-table-range" role="status">{pending > 0 ? text.unsavedChanges(pending) : justSaved ? text.savedAll : text.noUnsavedChanges}</span>
        <DialogActions>
          <Button variant="secondary" disabled={isSaving} onClick={close}>{pending > 0 ? copy.cancel : copy.close}</Button>
          <Button variant="primary" disabled={isSaving || pending === 0} onClick={() => void save()}>{text.saveMetadata}</Button>
        </DialogActions>
      </div>
    </Dialog>
  );
}
