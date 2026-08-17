import type { HTMLAttributes, ReactNode } from "react";

export interface CardProps extends Omit<HTMLAttributes<HTMLDivElement>, "title"> {
  /** default = surface-1/12px · featured = surface-2 lift · screenshot = 16px radius for product captures */
  variant?: "default" | "featured" | "screenshot";
  /** Mono uppercase label above the title */
  eyebrow?: string;
  title?: ReactNode;
  /** Adds hover lift to surface-2 */
  interactive?: boolean;
  /** Removes padding and clips children -- for cards wrapping full-bleed media or tables */
  flush?: boolean;
  children?: ReactNode;
}

/** Surface-1 panel with a hairline border and a 1px top edge highlight --
 * the system's container. */
export function Card({ variant = "default", eyebrow, title, interactive, flush, children, className = "", ...rest }: CardProps) {
  const cls = [
    "u-card",
    variant !== "default" ? `u-card--${variant}` : "",
    flush ? "u-card--flush" : "",
    interactive ? "u-card--interactive" : "",
    className,
  ]
    .filter(Boolean)
    .join(" ");
  return (
    <div className={cls} {...rest}>
      {eyebrow ? <p className="u-card__eyebrow">{eyebrow}</p> : null}
      {title ? <h3 className="u-card__title">{title}</h3> : null}
      {children}
    </div>
  );
}
