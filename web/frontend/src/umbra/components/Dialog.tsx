import type { MouseEvent, ReactNode } from "react";
import { IconButton } from "./IconButton";

export interface DialogProps {
  open?: boolean;
  title: ReactNode;
  description?: ReactNode;
  /** Buttons, right-aligned above a hairline rule */
  footer?: ReactNode;
  onClose?: () => void;
  children?: ReactNode;
  className?: string;
}

/** Modal on a near-black scrim; surface-2 panel, strong hairline, level-3 shadow. */
export function Dialog({ open = true, title, description, footer, onClose, children, className = "" }: DialogProps) {
  if (!open) return null;
  const stop = (e: MouseEvent) => e.stopPropagation();
  return (
    <div className="u-scrim" onClick={onClose}>
      <div className={["u-dialog", className].filter(Boolean).join(" ")} role="dialog" aria-modal="true" onClick={stop}>
        <div className="u-dialog__head">
          <h2 className="u-dialog__title">{title}</h2>
          {onClose ? <IconButton icon="x" size="sm" label="Close" onClick={onClose} /> : null}
        </div>
        <div className="u-dialog__body">
          {description}
          {children}
        </div>
        {footer ? <div className="u-dialog__foot">{footer}</div> : null}
      </div>
    </div>
  );
}
