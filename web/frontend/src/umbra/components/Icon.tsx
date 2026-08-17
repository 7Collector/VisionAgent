import type { CSSProperties } from "react";

const BASE = "https://unpkg.com/lucide-static@0.544.0/icons/";

export interface IconProps {
  /** kebab-case Lucide icon name, e.g. "arrow-right", "sparkles", "git-branch" */
  name: string;
  /** px box; 12/14/16 are the sanctioned UI sizes, 20+ for feature marks */
  size?: number;
  /** Override the fill; defaults to currentColor */
  strokeColor?: string;
  className?: string;
  style?: CSSProperties;
}

/** Lucide icon wrapper -- the system's only icon source (1.5px stroke, 24px
 * grid), rendered as a CSS mask over currentColor so it always inherits the
 * ink tier of its context instead of carrying its own fixed color. */
export function Icon({ name, size = 14, strokeColor, className = "", style, ...rest }: IconProps) {
  const url = `url("${BASE}${name}.svg")`;
  return (
    <span
      className={["u-icon", className].filter(Boolean).join(" ")}
      aria-hidden="true"
      style={{
        width: size,
        height: size,
        WebkitMask: `${url} center/contain no-repeat`,
        mask: `${url} center/contain no-repeat`,
        backgroundColor: strokeColor || "currentColor",
        ...style,
      }}
      {...rest}
    />
  );
}
