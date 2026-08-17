import type { HTMLAttributes } from "react";

export interface AvatarProps extends Omit<HTMLAttributes<HTMLSpanElement>, "children"> {
  name?: string;
  src?: string;
  /** px diameter -- 24 in dense rows, 32 default, 40 in testimonials */
  size?: number;
  variant?: "default" | "accent";
}

/** Circular avatar; falls back to initials when no image is supplied. */
export function Avatar({ name = "", src, size = 32, variant = "default", className = "", ...rest }: AvatarProps) {
  const initials = name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((w) => w[0])
    .join("")
    .toUpperCase();
  return (
    <span
      className={["u-avatar", variant === "accent" ? "u-avatar--accent" : "", className].filter(Boolean).join(" ")}
      style={{ width: size, height: size, fontSize: Math.round(size * 0.36) }}
      title={name}
      {...rest}
    >
      {src ? <img src={src} alt={name} /> : initials}
    </span>
  );
}
