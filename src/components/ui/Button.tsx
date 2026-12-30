import { forwardRef, type ButtonHTMLAttributes } from "react";
import type { LucideIcon } from "./icons";

export type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";

type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: ButtonVariant;
  size?: "md" | "lg";
  icon?: LucideIcon;
};

/** 공유 변형 네 가지를 가진 텍스트 버튼(ui-foundation §4). */
export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = "secondary", size = "md", icon: Icon, className, children, type = "button", ...rest },
  ref,
) {
  return (
    <button
      ref={ref}
      type={type}
      className={["ui-button", `variant-${variant}`, size === "lg" ? "size-lg" : "", className ?? ""].filter(Boolean).join(" ")}
      {...rest}
    >
      {Icon && <Icon size={16} aria-hidden="true" />}
      {children}
    </button>
  );
});

type IconButtonProps = Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children" | "aria-label"> & {
  /** 접근 가능한 이름. tooltip으로도 보인다. */
  label: string;
  icon: LucideIcon;
  variant?: "ghost" | "secondary" | "primary" | "danger";
  size?: "md" | "lg";
  /** 접근 가능한 이름과 달라야 할 때의 tooltip 텍스트(예: 비활성 이유). */
  tooltip?: string;
};

/** 아이콘만 있는 버튼. 항상 aria-label과 tooltip을 가진다(ui-foundation §5). */
export const IconButton = forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton(
  { label, icon: Icon, variant = "ghost", size = "md", tooltip, className, type = "button", ...rest },
  ref,
) {
  return (
    <button
      ref={ref}
      type={type}
      aria-label={label}
      title={tooltip ?? label}
      className={["ui-icon-button", `variant-${variant}`, size === "lg" ? "size-lg" : "", className ?? ""].filter(Boolean).join(" ")}
      {...rest}
    >
      <Icon size={16} aria-hidden="true" />
    </button>
  );
});
