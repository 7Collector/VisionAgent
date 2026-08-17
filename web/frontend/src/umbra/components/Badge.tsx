import type { HTMLAttributes, ReactNode } from "react";

export interface BadgeProps extends HTMLAttributes<HTMLSpanElement> {
  tone?: "neutral" | "accent" | "success" | "warning" | "danger";
  dot?: boolean;
  children?: ReactNode;
}

/** Pill status marker -- 12px caption type, optional leading dot. */
export function Badge({ tone = "neutral", dot, children, className = "", ...rest }: BadgeProps) {
  return (
    <span className={["u-badge", tone !== "neutral" ? `u-badge--${tone}` : "", className].filter(Boolean).join(" ")} {...rest}>
      {dot ? <span className="u-badge__dot" /> : null}
      {children}
    </span>
  );
}
