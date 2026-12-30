import type { ReactNode } from "react";
import { Button, ErrorBoundary, InlineNotice } from "../../components/ui";
import { translations, type Copy } from "./i18n";
import { startupLook } from "./startupLook";

/** 그리지 못한 자리: 대시보드 카드 하나, 채팅의 답 하나, 화면(분석·대시보드·앱) 하나. */
type DrawnPart = "card" | "answer" | "view";

/**
 * 그리다 오류가 나면 그 자리만 안내로 바꾼다: 저장된 것은 그대로라는 것과 "다시 표시". `frame`은 안내를 두를 자리(답이면 질문 말풍선 아래 등).
 */
export function DrawGuard({ part, copy, resetKey, frame, children }: {
  part: DrawnPart;
  copy: Copy;
  /** 바뀌면 다시 그려 본다(그 답·카드의 새 내용). */
  resetKey?: unknown;
  frame?: (notice: ReactNode) => ReactNode;
  children: ReactNode;
}) {
  return (
    <ErrorBoundary
      resetKey={resetKey}
      fallback={(retry) => {
        const notice = (
          <InlineNotice tone="warning" role="alert" title={copy.notDrawn[part].title} detail={copy.notDrawn[part].detail}
            actions={<Button variant="secondary" onClick={retry}>{copy.drawAgain}</Button>} />
        );
        return frame ? frame(notice) : notice;
      }}
    >
      {children}
    </ErrorBoundary>
  );
}

/** 앱 전체의 마지막 보호: 다른 자리에서 막지 못한 오류에도 빈 창 대신 안내를 보인다. "다시 표시"는 저장된 상태부터 다시 읽는다. */
export function AppDrawGuard({ children }: { children: ReactNode }) {
  const look = startupLook();
  return (
    <DrawGuard part="view" copy={translations[look.locale]}
      frame={(notice) => <main className="startup-screen" data-theme={look.theme}><section className="startup-panel">{notice}</section></main>}>
      {children}
    </DrawGuard>
  );
}
