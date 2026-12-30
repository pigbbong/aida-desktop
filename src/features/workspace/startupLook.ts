import type { AppLocale, AppPreferences, AppTheme } from "../../types/domain";

const KEY = "aida.startup-look";

export type StartupLook = { locale: AppLocale; theme: AppTheme };

/**
 * 프로젝트를 읽기 전 화면의 언어와 테마. 저장된 설정은 저장 파일을 열어야 알 수 있으므로, 마지막으로 연 설정을 화면 쪽에 따로 남겨 둔다.
 * 남긴 것이 없거나 읽을 수 없으면 Windows 언어와 기본 테마다.
 */
export function startupLook(): StartupLook {
  const fallback: StartupLook = { locale: navigator.language?.toLowerCase().startsWith("ko") ? "ko" : "en", theme: "dark" };
  try {
    const saved = JSON.parse(localStorage.getItem(KEY) ?? "null") as Partial<StartupLook> | null;
    return {
      locale: saved?.locale === "ko" || saved?.locale === "en" ? saved.locale : fallback.locale,
      theme: saved?.theme === "light" || saved?.theme === "dark" ? saved.theme : fallback.theme,
    };
  } catch {
    return fallback;
  }
}

export function rememberStartupLook({ locale, theme }: Pick<AppPreferences, "locale" | "theme">): void {
  try {
    localStorage.setItem(KEY, JSON.stringify({ locale, theme }));
  } catch {
    // 남기지 못해도 다음 시작 화면의 언어만 기본값이 된다.
  }
}
