import { useEffect, useState } from "react";
import { DialogError, Dialog } from "../../components/ui";
import { lookOptionsOf } from "../../lib/chartLooks";
import { desktop } from "../../lib/desktop";
import type { AppLocale, ChartStyleSettings } from "../../types/domain";
import { CHART_CATALOG, sampleSpec } from "./chartCatalog";
import { ChartSpecRenderer } from "./ChartSpecRenderer";
import type { Copy } from "./i18n";
import { caughtError } from "./workspaceUtils";
import type { ShownError } from "../../lib/errorMessages";

const THUMBNAIL_HEIGHT = 96;

/**
 * 차트 종류 팝업: AIDA가 그릴 수 있는 차트를 이름과 예시 그림으로 보인다(질문에 정확한 이름을 쓰도록). 보기만 한다: 모양 조정은
 * 설정 > 차트 설정(`ChartSettingsDialog`)에서 한다(2026-12-18 사용자 요청). 목록의 그림은 저장된 AIDA 전체 설정으로 그린다.
 * 예전의 "대시보드 틀" 탭(목적별 템플릿 예시)은 템플릿을 없애면서 뺐다(2026-12-18).
 */
export function ChartCatalogDialog({ copy, locale, onClose }: { copy: Copy; locale: AppLocale; onClose: () => void }) {
  const [settings, setSettings] = useState<ChartStyleSettings>({});
  const [error, setError] = useState<ShownError | null>(null);

  useEffect(() => {
    let active = true;
    desktop.chartStyleSettings()
      .then((loaded) => { if (active) setSettings(loaded ?? {}); })
      .catch((loadError) => { if (active) setError(caughtError(loadError)); });
    return () => { active = false; };
  }, []);

  return (
    <Dialog title={copy.chartCatalog} description={copy.chartCatalogDescription} closeLabel={copy.close} size="lg" closeOnBackdrop onClose={onClose}>
      <DialogError message={error} />
      <ul className="chart-catalog-grid" aria-label={copy.chartCatalogCharts}>
        {CHART_CATALOG.map((entry) => (
          <li key={entry.id} className="chart-catalog-card chart-catalog-card-static" aria-label={entry.name[locale]}>
            {/* 예시 그림은 꾸밈이다: 항목 이름은 차트 이름 하나. */}
            <div aria-hidden="true">
              <ChartSpecRenderer spec={sampleSpec(entry, lookOptionsOf(entry.kind, settings[entry.kind]))} copy={copy} locale={locale}
                showTitle={false} height={THUMBNAIL_HEIGHT} compact />
            </div>
            <span className="chart-catalog-name">{entry.name[locale]}</span>
          </li>
        ))}
      </ul>
    </Dialog>
  );
}
