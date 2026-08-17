import type { ButtonHTMLAttributes } from "react";
import { Icon } from "./Icon";

export interface IconButtonProps extends Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children"> {
  /** Lucide icon name */
  icon: string;
  size?: "sm" | "md" | "lg";
  variant?: "ghost" | "outline" | "accent";
  /** Accessible label; also the tooltip title */
  label: string;
}

/** Square icon-only control for toolbars, panel headers and composer chrome. */
export function IconButton({ icon, size = "md", variant = "ghost", label, className = "", ...rest }: IconButtonProps) {
  const cls = ["u-iconbtn", `u-iconbtn--${size}`, variant !== "ghost" ? `u-iconbtn--${variant}` : "", className]
    .filter(Boolean)
    .join(" ");
  return (
    <button className={cls} aria-label={label} title={label} {...rest}>
      <Icon name={icon} size={size === "lg" ? 16 : size === "sm" ? 12 : 14} />
    </button>
  );
}
