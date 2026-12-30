import { useEffect, useState } from "react";
import { Button, ChevronLeft, ChevronRight, Dialog, DialogActions, DialogError, InlineNotice } from "../../components/ui";
import { lookOptionsOf, looksFor } from "../../lib/chartLooks";
import { desktop } from "../../lib/desktop";
import type { AppLocale, ChartStyleOptions, ChartStyleSettings } from "../../types/domain";
import { CHART_CATALOG, sampleSpec, type ChartCatalogEntry } from "./chartCatalog";
import { ChartLookControls } from "./ChartLookControls";
import { ChartSpecRenderer } from "./ChartSpecRenderer";
import type { Copy } from "./i18n";
import { caughtError } from "./workspaceUtils";
import type { ShownError } from "../../lib/errorMessages";

const THUMBNAIL_HEIGHT = 96;
const PREVIEW_HEIGHT = 220;

/** 모양을 저장하는 단위(기본 종류) 하나에 한 항목: 변형(가로 막대·도넛 등)은 기본 종류의 모양을 쓰므로 따로 두지 않는다. 바꿀 모양이 없는 종류(지표 카드)는 뺀다. */
const SETTING_ENTRIES: readonly ChartCatalogEntry[] = CHART_CATALOG.filter((entry) => entry.id === entry.kind && looksFor(entry.kind).length > 0);

/** 설정 창의 차트 설정 줄(모델 연결 줄과 같은 모양). 누르면 차트 설정 팝업을 연다. */
export function ChartSettingsEntry({ copy, onOpen }: { copy: Copy; onOpen: () => void }) {
  return (
    <button type="button" className="model-connection-entry" aria-haspopup="dialog" onClick={onOpen}>
      <strong>{copy.chartSettings}</strong>
      <span className="model-connection-entry-summary">{copy.chartSettingsSummary}</span>
      <ChevronRight aria-hidden="true" />
    </button>
  );
}

/**
 * 차트 설정 팝업(설정 > 차트 설정): 차트 종류를 고르면 그 종류의 모양을 조정하며 미리보기에 바로 반영하고, 저장하면 AIDA 전체 설정
 * (모든 프로젝트의 새 차트 기본값, `desktop.saveChartStyleSettings`)이 된다. 목록의 그림도 저장된 설정으로 그린다.
 * 입력창 옆 "차트 종류"는 보기만 한다(2026-12-18 사용자 요청: 모양 조정은 설정으로).
 */
export function ChartSettingsDialog({ copy, locale, onClose }: { copy: Copy; locale: AppLocale; onClose: () => void }) {
  const [settings, setSettings] = useState<ChartStyleSettings>({});
  const [selected, setSelected] = useState<ChartCatalogEntry | null>(null);
  const [draft, setDraft] = useState<ChartStyleOptions>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ShownError | null>(null);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    let active = true;
    desktop.chartStyleSettings()
      .then((loaded) => { if (active) setSettings(loaded ?? {}); })
      .catch((loadError) => { if (active) setError(caughtError(loadError)); });
    return () => { active = false; };
  }, []);

  const open = (entry: ChartCatalogEntry) => {
    setSelected(entry);
    setDraft(lookOptionsOf(entry.kind, settings[entry.kind]));
    setSaved(false);
    setError(null);
  };

  const save = async () => {
    if (!selected) return;
    setBusy(true);
    setError(null);
    try {
      setSettings(await desktop.saveChartStyleSettings(selected.kind, lookOptionsOf(selected.kind, draft)));
      setSaved(true);
    } catch (saveError) {
      setError(caughtError(saveError));
    } finally {
      setBusy(false);
    }
  };

  if (!selected) {
    return (
      <Dialog title={copy.chartSettings} description={copy.chartSettingsDescription} closeLabel={copy.close} size="lg" closeOnBackdrop onClose={onClose}>
        <DialogError message={error} />
        <div className="chart-catalog-grid">
          {SETTING_ENTRIES.map((entry) => (
            <button key={entry.id} type="button" className="chart-catalog-card" aria-label={entry.name[locale]} onClick={() => open(entry)}>
              {/* 예시 그림은 꾸밈이다: 버튼 이름은 차트 이름 하나. */}
              <div aria-hidden="true">
                <ChartSpecRenderer spec={sampleSpec(entry, lookOptionsOf(entry.kind, settings[entry.kind]))} copy={copy} locale={locale}
                  showTitle={false} height={THUMBNAIL_HEIGHT} compact />
              </div>
              <span className="chart-catalog-name">{entry.name[locale]}</span>
            </button>
          ))}
        </div>
      </Dialog>
    );
  }

  return (
    <Dialog title={copy.chartLookTitle(selected.name[locale])} description={copy.chartLookDescription} closeLabel={copy.close} size="lg" busy={busy} onClose={onClose}>
      <div className="chart-look-layout">
        <div>
          <Button variant="ghost" icon={ChevronLeft} disabled={busy} onClick={() => setSelected(null)}>{copy.chartSettingsBack}</Button>
        </div>
        <section aria-label={copy.chartLookPreview(selected.name[locale])}>
          <ChartSpecRenderer spec={sampleSpec(selected, draft)} copy={copy} locale={locale} showTitle={false} height={PREVIEW_HEIGHT} />
        </section>
        <ChartLookControls kind={selected.kind} looks={draft} idPrefix="settings-look" copy={copy} locale={locale} disabled={busy}
          onChange={(looks) => { setDraft(looks); setSaved(false); }} />
        {saved && <InlineNotice tone="success" title={copy.chartLookSaved} role="status" />}
        <DialogError message={error} />
        <DialogActions>
          <Button variant="ghost" disabled={busy} onClick={() => { setDraft({}); setSaved(false); }}>{copy.chartLookReset}</Button>
          <Button variant="primary" disabled={busy} onClick={() => void save()}>{copy.chartLookSave}</Button>
        </DialogActions>
      </div>
    </Dialog>
  );
}
