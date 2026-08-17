import type { ReactNode } from "react";
import { IconButton } from "./IconButton";
import { Icon } from "./Icon";

export interface ToastProps {
  tone?: "info" | "success" | "warning" | "danger";
  title: ReactNode;
  description?: ReactNode;
  onDismiss?: () => void;
  className?: string;
}

const GLYPH: Record<string, string> = {
  info: "info",
  success: "check-circle",
  warning: "alert-triangle",
  danger: "alert-octagon",
};

/** Transient surface-3 notification, bottom-right stacked. */
export function Toast({ tone = "info", title, description, onDismiss, className = "" }: ToastProps) {
  return (
    <div className={["u-toast", `u-toast--${tone}`, className].filter(Boolean).join(" ")} role="status">
      <Icon name={GLYPH[tone]} size={14} className="u-toast__icon" />
      <div style={{ flex: 1 }}>
        <p className="u-toast__title">{title}</p>
        {description ? <p className="u-toast__desc">{description}</p> : null}
      </div>
      {onDismiss ? <IconButton icon="x" size="sm" label="Dismiss" onClick={onDismiss} /> : null}
    </div>
  );
}
