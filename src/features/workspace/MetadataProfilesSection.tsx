import { useState, type Dispatch, type SetStateAction } from "react";
import { Button, DialogActions, Disclosure, Field, InlineNotice, PromptDialog, SelectInput } from "../../components/ui";
import { desktop } from "../../lib/desktop";
import type {
  DataSource, GlobalMetadataApplyMode, GlobalMetadataBindingMode, GlobalMetadataProfileCompatibility, SchemaProfileCompatibility, WorkspaceState,
} from "../../types/domain";
import type { ColumnMetadataCopy, Copy } from "./i18n";

const globalSchemaSignature = (source: DataSource): string => JSON.stringify(
  source.schema.fields
    .map((field) => [field.name, field.dataType])
    .sort(([nameA, typeA], [nameB, typeB]) => (nameA === nameB ? typeA.localeCompare(typeB) : nameA.localeCompare(nameB))),
);

type NamePrompt = { kind: "schema" | "global-save" | "global-update"; title: string; label: string; initialValue: string };

type Props = {
  source: DataSource;
  workspaceState: WorkspaceState;
  isSaving: boolean;
  text: ColumnMetadataCopy;
  copy: Copy;
  /** 대화상자의 busy·오류 처리로 desktop 호출 하나를 실행한다. */
  run: (action: () => Promise<void>) => Promise<void>;
  /** 새 상태를 반영하고, 소스가 바뀌었으면 대화상자의 편집 중 값을 다시 읽는다. */
  adoptState: (state: WorkspaceState, reload: boolean) => void;
  setWorkspaceState: Dispatch<SetStateAction<WorkspaceState | null>>;
};

/**
 * 같은 구성의 다른 데이터에 이 설명을 다시 쓰는 프로필(schema 프로필, 전역 메타데이터 프로필). 메타데이터 화면 "이 테이블" 탭 맨 아래의
 * 접힌 영역이다. 적용·저장은 그 자리에서 바로 된다(화면 아래 저장 버튼과 별개).
 */
export function MetadataProfilesSection({ source, workspaceState, isSaving, text, copy, run, adoptState, setWorkspaceState }: Props) {
  const [schemaProfileCandidate, setSchemaProfileCandidate] = useState(source.schemaProfileId ?? "");
  const [schemaProfileCompatibility, setSchemaProfileCompatibility] = useState<SchemaProfileCompatibility | null>(null);
  const [globalProfileCandidate, setGlobalProfileCandidate] = useState(source.globalMetadataProfileId ?? "");
  const [globalProfileCompatibility, setGlobalProfileCompatibility] = useState<GlobalMetadataProfileCompatibility | null>(null);
  const [applyMode, setApplyMode] = useState<GlobalMetadataApplyMode>(workspaceState.globalMetadataSettings?.applyMode ?? "MANUAL");
  const [bindingMode, setBindingMode] = useState<GlobalMetadataBindingMode>(workspaceState.globalMetadataSettings?.bindingMode ?? "LINKED");
  const [namePrompt, setNamePrompt] = useState<NamePrompt | null>(null);
  const selectedGlobalProfile = workspaceState.globalMetadataProfiles?.find((profile) => profile.id === globalProfileCandidate);

  const unreadable = (workspaceState.unreadableRecords ?? []).filter((record) => record.kind === "SAVED_PROFILE");

  const selectSchemaProfile = async (profileId: string) => {
    setSchemaProfileCandidate(profileId);
    setSchemaProfileCompatibility(null);
    if (!profileId) return;
    await run(async () => setSchemaProfileCompatibility(await desktop.schemaProfileCompatibility(source.id, profileId)));
  };

  const selectGlobalProfile = async (profileId: string) => {
    setGlobalProfileCandidate(profileId);
    setGlobalProfileCompatibility(null);
    if (!profileId) return;
    await run(async () => setGlobalProfileCompatibility(await desktop.globalMetadataProfileCompatibility(source.id, profileId)));
  };

  const submitName = (name: string) => {
    const prompt = namePrompt;
    setNamePrompt(null);
    if (!prompt) return;
    switch (prompt.kind) {
      case "schema":
        void run(async () => setWorkspaceState(await desktop.saveSchemaProfile(source.id, name)));
        break;
      case "global-save":
        void run(async () => {
          const nextState = await desktop.saveGlobalMetadataProfile(source.id, name);
          setWorkspaceState(nextState);
          const matching = nextState.globalMetadataProfiles?.find((profile) => profile.schemaSignature === globalSchemaSignature(source));
          if (matching) {
            setGlobalProfileCandidate(matching.id);
            setGlobalProfileCompatibility({ sourceId: source.id, globalMetadataProfileId: matching.id, exactMatch: true, compatible: true });
          }
        });
        break;
      case "global-update":
        if (selectedGlobalProfile) void run(async () => setWorkspaceState(await desktop.saveGlobalMetadataProfile(source.id, name, selectedGlobalProfile.id)));
        break;
    }
  };

  return (
    <>
      <Disclosure summary={text.profiles}>
        <p className="ui-field-hint">{text.profilesHint}</p>
        {unreadable.length > 0 && <InlineNotice tone="warning" role="status" title={copy.unreadable.profiles(unreadable.map((record) => record.name || copy.unreadable.profile).join(", "))} />}
        <section className="dialog-section" aria-label={text.schemaProfile}>
          <h3>{text.schemaProfile}</h3>
          <Field label={text.schemaProfile} htmlFor="schema-profile">
            <SelectInput id="schema-profile" value={schemaProfileCandidate} disabled={isSaving} onChange={(event) => void selectSchemaProfile(event.target.value)}>
              <option value="">{text.noSchemaProfile}</option>
              {workspaceState.schemaProfiles.map((profile) => <option key={profile.id} value={profile.id}>{profile.name}</option>)}
            </SelectInput>
          </Field>
          {schemaProfileCompatibility && (
            <div aria-label={text.schemaProfileCompatibility} aria-live="polite">
              {schemaProfileCompatibility.compatible
                ? <InlineNotice tone="success" title={text.schemaProfileCompatible} />
                : <InlineNotice tone="warning" title={text.schemaProfileIncompatible} role="status" />}
            </div>
          )}
          <DialogActions>
            <Button variant="secondary" disabled={isSaving}
              onClick={() => setNamePrompt({ kind: "schema", title: text.saveSchemaProfile, label: text.schemaProfileName, initialValue: text.defaultSchemaProfileName(source.displayName) })}>
              {text.saveSchemaProfile}
            </Button>
            <Button variant="secondary" disabled={isSaving || !schemaProfileCandidate || !schemaProfileCompatibility?.compatible}
              onClick={() => void run(async () => adoptState(await desktop.applySchemaProfile(source.id, schemaProfileCandidate), true))}>
              {text.applySchemaProfile}
            </Button>
          </DialogActions>
        </section>

        <section className="dialog-section" aria-label={text.globalMetadataProfile}>
          <h3>{text.globalMetadataProfile}</h3>
          <p>{text.globalMetadataProfileHint}</p>
          <div className="form-grid">
            <label htmlFor="global-metadata-apply-mode">{text.profileApplication}</label>
            <SelectInput id="global-metadata-apply-mode" value={applyMode} disabled={isSaving} onChange={(event) => setApplyMode(event.target.value as GlobalMetadataApplyMode)}>
              <option value="MANUAL">{text.manualApply}</option>
              <option value="AUTO">{text.automaticApply}</option>
            </SelectInput>
            <label htmlFor="global-metadata-binding-mode">{text.bindingMode}</label>
            <SelectInput id="global-metadata-binding-mode" value={bindingMode} disabled={isSaving} onChange={(event) => setBindingMode(event.target.value as GlobalMetadataBindingMode)}>
              <option value="LINKED">{text.linkedBinding}</option>
              <option value="COPIED">{text.copiedBinding}</option>
            </SelectInput>
          </div>
          <DialogActions>
            <Button variant="secondary" disabled={isSaving}
              onClick={() => void run(async () => setWorkspaceState(await desktop.updateGlobalMetadataSettings(applyMode, bindingMode)))}>
              {text.saveGlobalSettings}
            </Button>
          </DialogActions>
          <Field label={text.availableProfile} htmlFor="global-metadata-profile">
            <SelectInput id="global-metadata-profile" value={globalProfileCandidate} disabled={isSaving} onChange={(event) => void selectGlobalProfile(event.target.value)}>
              <option value="">{text.noGlobalProfile}</option>
              {(workspaceState.globalMetadataProfiles ?? []).map((profile) => <option key={profile.id} value={profile.id}>{profile.name}</option>)}
            </SelectInput>
          </Field>
          {globalProfileCompatibility && (
            <div aria-label={text.globalProfileCompatibility} aria-live="polite">
              {globalProfileCompatibility.compatible
                ? <InlineNotice tone="success" title={text.globalProfileCompatible} />
                : <InlineNotice tone="warning" title={text.globalProfileIncompatible} role="status" />}
            </div>
          )}
          <DialogActions>
            <Button variant="secondary" disabled={isSaving}
              onClick={() => setNamePrompt({ kind: "global-save", title: text.saveGlobalProfile, label: text.globalProfileName, initialValue: selectedGlobalProfile?.name ?? text.defaultGlobalProfileName(source.displayName) })}>
              {text.saveGlobalProfile}
            </Button>
            <Button variant="secondary" disabled={isSaving || !selectedGlobalProfile}
              onClick={() => selectedGlobalProfile && setNamePrompt({ kind: "global-update", title: text.updateGlobalProfile, label: text.globalProfileName, initialValue: selectedGlobalProfile.name })}>
              {text.updateGlobalProfile}
            </Button>
            {globalProfileCompatibility?.compatible && (
              <Button variant="secondary" disabled={isSaving || !globalProfileCandidate}
                onClick={() => void run(async () => adoptState(await desktop.applyGlobalMetadataProfile(source.id, globalProfileCandidate), true))}>
                {text.applyGlobalProfile}
              </Button>
            )}
          </DialogActions>
        </section>
      </Disclosure>
      {namePrompt && (
        <PromptDialog title={namePrompt.title} label={namePrompt.label} initialValue={namePrompt.initialValue} submitLabel={copy.save} cancelLabel={copy.cancel}
          closeLabel={copy.close} busy={isSaving} onSubmit={submitName} onCancel={() => setNamePrompt(null)} />
      )}
    </>
  );
}
