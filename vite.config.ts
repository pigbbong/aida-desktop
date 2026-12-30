import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  clearScreen: false,
  server: {
    host: "127.0.0.1",
    port: 1420,
    strictPort: true,
    watch: {
      ignored: ["**/src-tauri/target/**", "**/src-tauri/target-test/**"],
    },
  },
  test: {
    environment: "jsdom",
    include: ["tests/frontend/**/*.test.ts?(x)"],
    // ECharts needs a canvas jsdom does not have; tests record the options instead.
    setupFiles: ["tests/frontend/support/echartsMock.ts", "tests/frontend/support/waitTimes.ts"],
    // 한 테스트의 상한: 화면을 기다리는 상한(waitTimes.ts, 5초)을 여러 번 쓰는 테스트가 기본 5초에 걸리지 않게 한다.
    testTimeout: 30000,
    // 테스트 파일을 하나씩 돌린다. 파일을 코어 수만큼 한꺼번에 돌리면 앱 전체를 그리는 화면 테스트가 번갈아 떨어졌다
    // (2026-12-13: 병렬 10번 중 2~7번만 전부 통과, 하나씩은 3번 모두 통과). 전체 실행은 35초에서 140초쯤으로 늘어난다.
    fileParallelism: false,
  },
});
