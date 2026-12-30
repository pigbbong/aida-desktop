import { ArrowUp, Button, ChartColumn, IconButton, Square } from "../../components/ui";
import type { Copy } from "./i18n";

/** 보내기/멈춤 컨트롤이 있는 자연어 명령 입력. */
export function AnalysisCommandComposer({
  copy,
  value,
  disabled,
  sendBlocked = null,
  blockedAction = null,
  hasData = true,
  isRunning = false,
  centered = false,
  onChange,
  onBlur,
  onSubmit,
  onCancel,
  onOpenChartCatalog,
}: {
  copy: Copy;
  value: string;
  disabled: boolean;
  /** 쓰기는 되지만 지금은 보낼 수 없는 이유(다른 채팅에서 분석이 도는 중). 있으면 보내기를 막고 입력창 아래에 알린다(ui-foundation §8 Disabled). */
  sendBlocked?: string | null;
  /** 보낼 수 없는 이유를 사용자가 바로 고치는 동작(모델이 없으면 "모델 연결"). 이유 옆에 버튼으로 둔다. */
  blockedAction?: { label: string; onClick: () => void } | null;
  /** 세션 상태에 맞도록 placeholder를 바꾼다(ui-foundation §7). */
  hasData?: boolean;
  isRunning?: boolean;
  centered?: boolean;
  onChange: (value: string) => void;
  onBlur: () => void;
  onSubmit: () => void;
  onCancel?: () => void;
  /** 그릴 수 있는 차트 종류를 이름과 그림으로 보여 주는 팝업을 연다(질문에 정확한 이름을 쓰도록). */
  onOpenChartCatalog?: () => void;
}) {
  return (
    <form
      className={`command-bar${centered ? " centered" : ""}`}
      autoComplete="off"
      onSubmit={(event) => {
        event.preventDefault();
        if (!isRunning && !sendBlocked) onSubmit();
      }}
    >
      <div className="command-bar-field">
        <label className="sr-only" htmlFor="analysis-command">{copy.commandLabel}</label>
        <input
          id="analysis-command"
          name="analysis-command"
          autoComplete="off"
          placeholder={hasData ? copy.commandPlaceholder : copy.commandPlaceholderNoData}
          value={value}
          disabled={disabled}
          onChange={(event) => onChange(event.target.value)}
          onBlur={onBlur}
        />
        {onOpenChartCatalog && <IconButton icon={ChartColumn} label={copy.chartCatalog} size="lg" onClick={onOpenChartCatalog} />}
        {isRunning ? (
          <IconButton icon={Square} label={copy.stopAnalysis} variant="danger" size="lg" disabled={!onCancel} onClick={onCancel} />
        ) : (
          <IconButton icon={ArrowUp} label={copy.run} variant="primary" size="lg" type="submit" disabled={disabled || Boolean(sendBlocked) || value.trim().length === 0} tooltip={sendBlocked ?? undefined} />
        )}
      </div>
      {sendBlocked && (blockedAction ? (
        <div className="command-bar-note command-bar-note-action">
          <p role="status">{sendBlocked}</p>
          <Button variant="secondary" onClick={blockedAction.onClick}>{blockedAction.label}</Button>
        </div>
      ) : <p className="command-bar-note" role="status">{sendBlocked}</p>)}
    </form>
  );
}
