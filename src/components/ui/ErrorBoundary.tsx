import { Component, type ReactNode } from "react";

type Props = {
  /** 이 값이 바뀌면(새로 저장된 답, 다시 계산한 카드 등) 다시 그려 본다. */
  resetKey?: unknown;
  /** 그리지 못했을 때 그 자리에 둘 것. `retry`는 다시 그려 본다. */
  fallback: (retry: () => void) => ReactNode;
  children: ReactNode;
};

/**
 * 화면 일부를 그리다 난 오류를 그 자리에서 멈춘다(ui-foundation §8). React는 잡지 않은 그리기 오류에 앱 전체를 지우므로,
 * 저장된 내용 하나에 따라 그려지는 자리(대시보드 카드, 채팅의 답)와 화면 단위에 둔다.
 */
export class ErrorBoundary extends Component<Props, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidUpdate(previous: Props) {
    if (this.state.failed && previous.resetKey !== this.props.resetKey) this.setState({ failed: false });
  }

  render() {
    return this.state.failed ? this.props.fallback(() => this.setState({ failed: false })) : this.props.children;
  }
}
