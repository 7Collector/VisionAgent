import type { ButtonHTMLAttributes, ElementType, ReactNode } from "react";
import { Icon } from "./Icon";

export interface ButtonProps extends Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children"> {
  /** primary = indigo CTA; secondary = charcoal + hairline; tertiary = bare text; inverse = white pill-less CTA; danger = destructive */
  variant?: "primary" | "secondary" | "tertiary" | "inverse" | "danger";
  /** sm 28px · md 32px · lg 40px */
  size?: "sm" | "md" | "lg";
  /** Lucide icon name rendered before the label */
  icon?: string;
  /** Lucide icon name rendered after the label */
  iconEnd?: string;
  block?: boolean;
  /** Render as an anchor or other element */
  as?: ElementType;
  children?: ReactNode;
}

/** The Umbra button. Indigo primary is the only chromatic fill in the
 * system -- one per view. */
export function Button({
  variant = "primary",
  size = "md",
  icon,
  iconEnd,
  block,
  as: Tag = "button",
  children,
  className = "",
  ...rest
}: ButtonProps) {
  const cls = ["u-btn", `u-btn--${variant}`, `u-btn--${size}`, block ? "u-btn--block" : "", className]
    .filter(Boolean)
    .join(" ");
  const glyph = size === "lg" ? 15 : 13;
  return (
    <Tag className={cls} {...rest}>
      {icon ? <Icon name={icon} size={glyph} /> : null}
      {children}
      {iconEnd ? <Icon name={iconEnd} size={glyph} /> : null}
    </Tag>
  );
}
