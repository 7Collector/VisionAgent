import type { ReactNode } from "react";

export interface TooltipProps {
  label: ReactNode;
  children: ReactNode;
  className?: string;
}

/** Hover/focus label on a surface-4 bubble above the trigger. */
export function Tooltip({ label, children, className = "" }: TooltipProps) {
  return (
    <span className={["u-tooltip", className].filter(Boolean).join(" ")} tabIndex={-1}>
      {children}
      <span className="u-tooltip__bubble" role="tooltip">
        {label}
      </span>
    </span>
  );
}
