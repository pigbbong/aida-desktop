import { useState } from "react";
import { Button, ConfirmDialog, InlineNotice } from "../../components/ui";
import { desktop } from "../../lib/desktop";
import { shownError, type ShownError } from "../../lib/errorMessages";
import { formatCount, formatDateTime } from "../../lib/format";
import type { AppLocale, StartupState } from "../../types/domain";
import type { Copy } from "./i18n";
import { caughtError } from "./workspaceUtils";

/**
 * 저장 파일을 열지 못했을 때의 시작 화면: 왜 열지 못했는지, 자동으로 보관한 사본 고르기, 다시 시도, 빈 상태로 시작(확인을 거침).
 * 어느 쪽이든 지금 파일은 지우지 않고 따로 둔다(desktop `saved_copies`). 데이터 폴더를 쓸 수 없으면 AIDA를 다시 여는 것뿐이다.
 */
export function StartupRecovery({ startup, locale, copy, onChange, onReady }: {
  startup: StartupState;
  locale: AppLocale;
  copy: Copy;
  /** 여전히 열지 못했을 때의 새 상태(이유·사본이 바뀔 수 있다). */
  onChange: (startup: StartupState) => void;
  onReady: () => void;
}) {
  const text = copy.recovery;
  const reason = startup.reason ?? "DAMAGED";
  const copies = startup.copies;
  const [chosenId, setChosenId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ShownError | null>(null);
  const [confirmingEmpty, setConfirmingEmpty] = useState(false);
  // 고른 사본이 목록에서 사라졌거나 아직 고르지 않았으면 가장 최근 사본.
  const chosen = copies.find((item) => item.id === chosenId) ?? copies[0];

  const run = async (action: () => Promise<StartupState>) => {
    setBusy(true);
    setError(null);
    try {
      const next = await action();
      if (next.status === "READY") {
        onReady();
        return;
      }
      onChange(next);
      setError(text.stillNotOpened);
    } catch (failure) {
      setError(caughtError(failure));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="startup-recovery" aria-labelledby="startup-recovery-title">
      <h1 id="startup-recovery-title">{text.title}</h1>
      <p>{[text.reasons[reason], reason === "FOLDER_UNAVAILABLE" ? "" : copies.length > 0 ? text.chooseCopy : text.noCopies].filter(Boolean).join(" ")}</p>
      {reason !== "FOLDER_UNAVAILABLE" && (
        <>
          {copies.length > 0 && (
            <fieldset className="startup-copies" disabled={busy}>
              <legend className="sr-only">{text.copies}</legend>
              {copies.map((item) => (
                <label key={item.id} className={`startup-copy${item.id === chosen?.id ? " selected" : ""}`}>
                  <input type="radio" name="startup-copy" checked={item.id === chosen?.id} onChange={() => setChosenId(item.id)} />
                  <span className="startup-copy-time">
                    {formatDateTime(item.takenAt, locale) ?? item.takenAt}
                    {item.trigger === "BEFORE_UPDATE" && <small>{text.beforeUpdate}</small>}
                  </span>
                  <span className="startup-copy-counts">
                    {text.counts(formatCount(item.projectCount, locale), formatCount(item.chatCount, locale), formatCount(item.dashboardCount, locale))}
                  </span>
                </label>
              ))}
            </fieldset>
          )}
          {error && <InlineNotice tone="danger" title={shownError(error, locale)} />}
          <div className="startup-actions">
            <Button variant="ghost" disabled={busy} onClick={() => setConfirmingEmpty(true)}>{text.startEmpty}</Button>
            <span className="startup-actions-gap" />
            <Button variant={chosen ? "secondary" : "primary"} disabled={busy} onClick={() => void run(desktop.retryStartup)}>{copy.tryAgain}</Button>
            {chosen && <Button variant="primary" disabled={busy} onClick={() => void run(() => desktop.restoreSavedCopy(chosen.id))}>{text.openCopy}</Button>}
          </div>
        </>
      )}
      {confirmingEmpty && (
        <ConfirmDialog title={text.startEmptyTitle} subject={text.startEmpty} confirmLabel={text.startEmpty} cancelLabel={copy.cancel} closeLabel={copy.close}
          onConfirm={() => { setConfirmingEmpty(false); void run(desktop.startEmpty); }} onCancel={() => setConfirmingEmpty(false)}>
          <p>{text.startEmptyDetail}</p>
        </ConfirmDialog>
      )}
    </section>
  );
}
