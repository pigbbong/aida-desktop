import { useState } from "react";
import { Button, DialogActions, Field, PromptDialog, SelectInput } from "../../components/ui";
import { desktop } from "../../lib/desktop";
import type { DataSource, EventFieldBinding, WorkspaceState } from "../../types/domain";
import type { ColumnMetadataCopy, Copy } from "./i18n";
import { eventBindingsFromSource, eventRoles } from "./workspaceUtils";

type Props = {
  source: DataSource;
  workspaceState: WorkspaceState;
  isSaving: boolean;
  text: ColumnMetadataCopy;
  copy: Copy;
  run: (action: () => Promise<void>) => Promise<void>;
  adoptState: (state: WorkspaceState, reload: boolean) => void;
};

/**
 * 로그 형식에만 있는 설정(sourceShape "eventRoles"): 어느 필드가 시각·서비스·상태 같은 이벤트 역할인지와 그것을 담은 파서 프로필.
 * 적용·저장은 그 자리에서 바로 된다.
 */
export function EventRolesSection({ source, workspaceState, isSaving, text, copy, run, adoptState }: Props) {
  const [parserProfileCandidate, setParserProfileCandidate] = useState(source.logParserProfileId ?? "");
  const [eventFieldBindings, setEventFieldBindings] = useState<EventFieldBinding[]>(eventBindingsFromSource(source));
  const [naming, setNaming] = useState(false);
  const fieldOptions = source.schema.fields.map((field) => <option key={field.name} value={field.name}>{field.name}</option>);

  const selectParserProfile = (profileId: string) => {
    setParserProfileCandidate(profileId);
    const profile = workspaceState.logParserProfiles.find((candidate) => candidate.id === profileId);
    if (!profileId || !profile) return;
    const current = eventBindingsFromSource(source);
    setEventFieldBindings(profile.fieldBindings.map((binding) => ({
      role: binding.role,
      fieldName: source.schema.fields.some((field) => field.name === binding.fieldName)
        ? binding.fieldName
        : current.find((candidate) => candidate.role === binding.role)?.fieldName ?? "",
    })).filter((binding) => binding.fieldName));
  };

  const updateEventFieldBinding = (role: EventFieldBinding["role"], nextFieldName: string) => {
    setEventFieldBindings((current) => {
      const withoutRole = current.filter((binding) => binding.role !== role);
      return nextFieldName ? [...withoutRole, { role, fieldName: nextFieldName }] : withoutRole;
    });
  };

  return (
    <section className="dialog-section" aria-label={text.parserProfileTitle}>
      <h3>{text.parserProfileTitle}</h3>
      <p className="ui-field-hint">{text.parserProfileHint}</p>
      <Field label={text.parserProfile} htmlFor="log-parser-profile">
        <SelectInput id="log-parser-profile" value={parserProfileCandidate} disabled={isSaving} onChange={(event) => selectParserProfile(event.target.value)}>
          <option value="">{text.noParserProfile}</option>
          {workspaceState.logParserProfiles
            .filter((profile) => profile.format === source.format)
            .map((profile) => <option key={profile.id} value={profile.id}>{profile.name}</option>)}
        </SelectInput>
      </Field>
      <div className="event-field-bindings">
        {eventRoles.map((role) => (
          <Field key={role} label={text.eventRoles[role] ?? role} htmlFor={`event-role-${role}`}>
            <SelectInput id={`event-role-${role}`} value={eventFieldBindings.find((binding) => binding.role === role)?.fieldName ?? ""} disabled={isSaving}
              onChange={(event) => updateEventFieldBinding(role, event.target.value)}>
              <option value="">{text.notMapped}</option>
              {fieldOptions}
            </SelectInput>
          </Field>
        ))}
      </div>
      <DialogActions>
        <Button variant="secondary" disabled={isSaving} onClick={() => setNaming(true)}>{text.saveParserProfile}</Button>
        <Button variant="secondary" disabled={isSaving || !parserProfileCandidate}
          onClick={() => void run(async () => adoptState(await desktop.applyLogParserProfile(source.id, parserProfileCandidate, eventFieldBindings), false))}>
          {text.applyParserProfile}
        </Button>
      </DialogActions>
      {naming && (
        <PromptDialog title={text.saveParserProfile} label={text.parserProfileName} initialValue={text.defaultParserProfileName(source.displayName)}
          submitLabel={copy.save} cancelLabel={copy.cancel} closeLabel={copy.close} busy={isSaving}
          onSubmit={(name) => { setNaming(false); void run(async () => adoptState(await desktop.saveLogParserProfile(source.id, name, eventFieldBindings), false)); }}
          onCancel={() => setNaming(false)} />
      )}
    </section>
  );
}
