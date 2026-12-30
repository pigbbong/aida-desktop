import { useState } from "react";
import { Button, Dialog, DialogActions, DialogError } from "../../components/ui";
import { lookOptionsOf } from "../../lib/chartLooks";
import type { AppLocale, ChartOptions, ChartSpec, ChartStyleOptions, WorkspaceState } from "../../types/domain";
import { ChartLookControls } from "./ChartLookControls";
import { ChartSpecRenderer } from "./ChartSpecRenderer";
import { DrawGuard } from "./DrawFailure";
import type { Copy } from "./i18n";
import { caughtError } from "./workspaceUtils";
import type { ShownError } from "../../lib/errorMessages";

const PREVIEW_HEIGHT = 240;

/** 차트의 배치 옵션(가로·누적·100% 누적·도넛·정렬·보조 축)만: 모양을 바꿔도 그대로 둔다. */
function layoutOf(options: ChartOptions | undefined): ChartOptions {
  const { orientation, stack, percent, donut, sort, secondaryAxis } = options ?? {};
  return Object.fromEntries(Object.entries({ orientation, stack, percent, donut, sort, secondaryAxis }).filter(([, value]) => value !== undefined));
}

/**
 * 차트 하나의 모양 편집: 그 차트의 모양 옵션을 조정하며 미리보기에 바로 반영하고, 저장하면 그 차트에만 남는다. 결과 화면의 "모양 편집"
 * (`desktop.updateAnalysisRunChartLooks`, 그 결과만)과 대시보드 카드 메뉴의 "차트 설정"(`desktop.updateDashboardTileChartLooks`, 그 카드만)이
 * 함께 쓴다. 어디에 저장할지는 `save`가 정한다. 다른 차트와 프로젝트·AIDA 기본값은 바뀌지 않는다.
 */
export function ChartLookEditDialog({ chart, save: saveLooks, copy, locale, onSaved, onClose }: {
  chart: ChartSpec;
  /** 정리한 모양 옵션을 저장하고 바뀐 상태를 돌려준다. */
  save: (looks: ChartStyleOptions) => Promise<WorkspaceState>;
  copy: Copy;
  locale: AppLocale;
  onSaved: (state: WorkspaceState) => void;
  onClose: () => void;
}) {
  const [draft, setDraft] = useState<ChartStyleOptions>(() => lookOptionsOf(chart.kind, chart.options));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ShownError | null>(null);
  const preview: ChartSpec = { ...chart, options: { ...layoutOf(chart.options), ...draft } };

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      onSaved(await saveLooks(lookOptionsOf(chart.kind, draft)));
      onClose();
    } catch (saveError) {
      setError(caughtError(saveError));
      setBusy(false);
    }
  };

  return (
    <Dialog title={copy.chartEditTitle} description={copy.chartEditDescription} closeLabel={copy.close} size="lg" busy={busy} onClose={onClose}>
      <div className="chart-look-layout">
        <DrawGuard part="view" copy={copy} resetKey={draft}>
          <ChartSpecRenderer spec={preview} copy={copy} locale={locale} height={PREVIEW_HEIGHT} />
        </DrawGuard>
        <ChartLookControls kind={chart.kind} looks={draft} idPrefix="result-look" copy={copy} locale={locale} disabled={busy} onChange={setDraft} />
        <DialogError message={error} />
        <DialogActions>
          <Button variant="ghost" disabled={busy} onClick={() => setDraft({})}>{copy.chartLookReset}</Button>
          <Button variant="primary" disabled={busy} onClick={() => void save()}>{copy.chartLookSave}</Button>
        </DialogActions>
      </div>
    </Dialog>
  );
}
