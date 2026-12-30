import { useState } from "react";
import { SegmentedControl } from "../../components/ui";
import { COLOR_SCHEMES, COLOR_SWATCHES, colorPlanOf, lookDefault, looksFor, type ColorName, type LookOption } from "../../lib/chartLooks";
import type { AppLocale, ChartKind, ChartStyleOptions } from "../../types/domain";
import type { Copy } from "./i18n";

/** 고른 색이 #hex가 아니면(정정에서 배운 색 이름 등) 직접 고르는 색 칸의 시작 값. */
const FALLBACK_COLOR = "#2a78d6";
/** 앱 기본 색 구성의 theme token(ChartSpecRenderer와 같은 순서). */
const THEME_TOKENS = ["--chart-1", "--chart-2", "--chart-3", "--chart-4", "--chart-5", "--chart-6"];
const SWATCH_NAMES = Object.keys(COLOR_SWATCHES) as ColorName[];

/** 지금 theme의 기본 색 i번째(#hex). 역할별 색에서 고르지 않은 역할을 기본 색으로 채울 때 쓴다. token이 없으면(테스트 환경) 첫 색 구성. */
function themeColor(index: number): string {
  const value = typeof window === "undefined" ? "" : window.getComputedStyle(document.documentElement).getPropertyValue(THEME_TOKENS[index] ?? "").trim();
  return value || COLOR_SCHEMES[0].colors[index % COLOR_SCHEMES[0].colors.length];
}

const sameColor = (a: string | undefined, b: string | undefined) => !!a && !!b && a.toLowerCase() === b.toLowerCase();
const swatchOf = (color: string | undefined) => SWATCH_NAMES.find((name) => sameColor(COLOR_SWATCHES[name], color));

/** `text`: 칩만으로 구별되지 않는 선택지(앱 색, 직접)의 짧은 글자. */
type SwatchChoice = { value: string; label: string; chips: string[]; text?: string };

/** 색 견본 radio 묶음: 선택지마다 색 칩(색 구성이면 여섯 개)과 이름(접근 이름·툴팁). */
function SwatchGroup({ legend, name, value, choices, disabled, onChange }: {
  legend: string; name: string; value: string; choices: SwatchChoice[]; disabled?: boolean; onChange: (value: string) => void;
}) {
  return (
    <fieldset className="chart-swatch-group" disabled={disabled}>
      <legend className="sr-only">{legend}</legend>
      {choices.map((choice) => (
        <label key={choice.value} className="chart-swatch" title={choice.label}>
          <input type="radio" name={name} aria-label={choice.label} checked={value === choice.value} onChange={() => onChange(choice.value)} />
          <span className="chart-swatch-chips" aria-hidden="true">
            {choice.chips.map((chip, index) => <span key={index} style={{ background: chip }} />)}
          </span>
          {choice.text && <span className="chart-swatch-text" aria-hidden="true">{choice.text}</span>}
        </label>
      ))}
    </fieldset>
  );
}

/**
 * 한 차트 종류의 모양 옵션 조정 칸(엑셀의 차트 서식처럼). 켜기/끄기와 크기는 "기본" 없이 그 종류가 실제로 그리는 값이 골라진 채로 시작하고,
 * 그 값을 고르면 옵션을 지운다(`lookDefault`). 색은 종류에 맞춰 고른다(`colorPlanOf`): 계열이 여럿인 차트는 색 구성,
 * 색 하나로 그리는 차트는 색 하나, 역할이 있는 차트(파레토·폭포)는 역할마다 색 하나.
 * 차트 설정(AIDA 전체 기본값)과 결과 차트 모양 편집(그 차트만)이 함께 쓴다. 저장은 부르는 쪽이 한다.
 */
export function ChartLookControls({ kind, looks, idPrefix, copy, locale, disabled, onChange }: {
  kind: ChartKind;
  looks: ChartStyleOptions;
  /** 같은 화면에 칸이 둘 이상일 때 radio 이름이 겹치지 않게. */
  idPrefix: string;
  copy: Copy;
  locale: AppLocale;
  disabled?: boolean;
  onChange: (looks: ChartStyleOptions) => void;
}) {
  const options = looksFor(kind);
  if (options.length === 0) return <p className="text-secondary">{copy.chartLookNone}</p>;
  const set = (key: LookOption["key"], value: unknown) => {
    const next: Record<string, unknown> = { ...looks };
    if (value === undefined) delete next[key];
    else next[key] = value;
    onChange(next as ChartStyleOptions);
  };
  return (
    <div className="chart-look-controls">
      {options.map((option) => {
        const name = option.label[locale];
        const current = (looks as Record<string, unknown>)[option.key];
        if (option.values === "colors") {
          const colors = Array.isArray(current) ? (current as string[]) : [];
          return (
            <div key={option.key} className="chart-look-field chart-look-field-wide">
              <span className="chart-look-label" aria-hidden="true">{name}</span>
              <ColorControl kind={kind} colors={colors} name={name} idPrefix={`${idPrefix}-${option.key}`} copy={copy} locale={locale} disabled={disabled}
                onChange={(next) => set(option.key, next.length ? next : undefined)} />
            </div>
          );
        }
        const fallback = lookDefault(kind, option.key as Exclude<LookOption["key"], "colors">);
        const shown = (option.values === "bool" ? typeof current === "boolean" : typeof current === "string") ? current : fallback;
        const choices = option.values === "bool"
          ? [{ value: "on", label: copy.chartLookOn }, { value: "off", label: copy.chartLookOff }]
          : option.values.map((value) => ({ value, label: copy.chartLookSizes[value] ?? value }));
        const value = option.values === "bool" ? (shown === true ? "on" : "off") : String(shown);
        return (
          <div key={option.key} className="chart-look-field">
            <span className="chart-look-label" aria-hidden="true">{name}</span>
            <SegmentedControl legend={name} name={`${idPrefix}-${option.key}`} value={value} options={choices} disabled={disabled}
              onChange={(choice) => {
                const picked = option.values === "bool" ? choice === "on" : choice;
                // 그 종류가 원래 그리는 값이면 옵션을 지운다: 범례·점 표식의 "필요할 때 보임" 같은 자동 동작이 남는다.
                set(option.key, picked === fallback ? undefined : picked);
              }} />
          </div>
        );
      })}
    </div>
  );
}

/** 종류에 맞는 색 고르기. `colors`는 저장된 색 목록이고, 빈 목록은 앱 기본 색이다. */
function ColorControl({ kind, colors, name, idPrefix, copy, locale, disabled, onChange }: {
  kind: ChartKind; colors: string[]; name: string; idPrefix: string; copy: Copy; locale: AppLocale; disabled?: boolean; onChange: (colors: string[]) => void;
}) {
  const plan = colorPlanOf(kind);
  // 색 하나 차트에서 "직접"으로 고른 색. 직접 고른 색이 견본과 같아도 색 칸을 계속 보이게 한다.
  // 저장된 색이 이 색과 같을 때만 "직접"으로 본다: 부르는 쪽이 색을 바꾸면(기본 모양으로 등) 표시가 저장 값을 따른다.
  const [customColor, setCustomColor] = useState<string | null>(null);
  const themeChips = (count: number) => THEME_TOKENS.slice(0, count).map((token) => `var(${token})`);
  const swatchChoices = (index: number): SwatchChoice[] => [
    { value: "", label: copy.chartColorDefault, chips: themeChips(index + 1).slice(index), text: copy.chartColorDefaultShort },
    ...SWATCH_NAMES.map((color) => ({ value: color, label: copy.chartColorNames[color], chips: [COLOR_SWATCHES[color]] })),
  ];

  if (plan.type === "palette") {
    const scheme = COLOR_SCHEMES.find((item) => item.colors.length === colors.length && item.colors.every((color, index) => sameColor(color, colors[index])));
    // 색 구성에 없는 색 목록(정정·질문으로 정한 색)은 "지금 색"으로 보여 그대로 둘 수 있게 한다.
    const value = colors.length === 0 ? "" : scheme ? scheme.lead : "current";
    const choices: SwatchChoice[] = [
      { value: "", label: copy.chartColorDefault, chips: themeChips(THEME_TOKENS.length), text: copy.chartColorDefaultShort },
      ...COLOR_SCHEMES.map((item) => ({ value: item.lead, label: copy.chartColorScheme(copy.chartColorNames[item.lead]), chips: [...item.colors] })),
      ...(value === "current" ? [{ value: "current", label: copy.chartColorCurrent, chips: colors }] : []),
    ];
    return (
      <div className="chart-look-color">
        <SwatchGroup legend={name} name={idPrefix} value={value} choices={choices} disabled={disabled}
          onChange={(choice) => {
            if (choice === "current") return;
            onChange(choice === "" ? [] : [...(COLOR_SCHEMES.find((item) => item.lead === choice)?.colors ?? [])]);
          }} />
      </div>
    );
  }

  if (plan.type === "single") {
    const first = colors[0];
    const value = customColor !== null && sameColor(customColor, first) ? "custom" : !first ? "" : swatchOf(first) ?? "custom";
    const custom = first && first.startsWith("#") ? first : FALLBACK_COLOR;
    return (
      <div className="chart-look-color">
        <SwatchGroup legend={name} name={idPrefix} value={value} disabled={disabled}
          choices={[...swatchChoices(0), { value: "custom", label: copy.chartLookCustom, chips: value === "custom" ? [custom] : [], text: copy.chartLookCustom }]}
          onChange={(choice) => {
            setCustomColor(choice === "custom" ? custom : null);
            onChange(choice === "" ? [] : choice === "custom" ? [custom] : [COLOR_SWATCHES[choice as ColorName]]);
          }} />
        {value === "custom" && (
          <input type="color" aria-label={copy.chartColorCustomPick(name)} value={custom} disabled={disabled}
            onChange={(event) => { setCustomColor(event.target.value); onChange([event.target.value]); }} />
        )}
      </div>
    );
  }

  // 역할별 색: 목록의 i번째가 i번째 역할. 고르지 않은 역할은 지금 theme의 기본 색으로 채우고, 모든 역할이 기본 색이면 목록을 지운다.
  const resolved = plan.roles.map((_, index) => colors[index] ?? themeColor(index));
  const pick = (role: number, choice: string) => {
    const next = resolved.map((color, index) => (index !== role ? color : choice === "" ? themeColor(index) : COLOR_SWATCHES[choice as ColorName]));
    onChange(next.every((color, index) => sameColor(color, themeColor(index))) ? [] : next);
  };
  return (
    <div className="chart-look-roles">
      {plan.roles.map((role, index) => {
        const color = resolved[index];
        const value = sameColor(color, themeColor(index)) ? "" : swatchOf(color) ?? "current";
        const choices = [...swatchChoices(index), ...(value === "current" ? [{ value: "current", label: copy.chartColorCurrent, chips: [color] }] : [])];
        const roleName = `${name}: ${role[locale]}`;
        return (
          <div key={index} className="chart-look-role">
            <span className="chart-look-role-name">{role[locale]}</span>
            <SwatchGroup legend={roleName} name={`${idPrefix}-${index}`} value={value} choices={choices} disabled={disabled}
              onChange={(choice) => { if (choice !== "current") pick(index, choice); }} />
          </div>
        );
      })}
    </div>
  );
}
