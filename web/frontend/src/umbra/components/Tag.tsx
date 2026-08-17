import type { HTMLAttributes, ReactNode } from "react";

export interface TagProps extends HTMLAttributes<HTMLSpanElement> {
  /** Set mono type for IDs, hashes and model/element names */
  mono?: boolean;
  /** Renders a remove affordance */
  onRemove?: () => void;
  children?: ReactNode;
}

/** Squared 6px chip for metadata, filters and model/ID tokens. */
export function Tag({ mono, onRemove, children, className = "", ...rest }: TagProps) {
  return (
    <span className={["u-tag", mono ? "u-tag--mono" : "", className].filter(Boolean).join(" ")} {...rest}>
      {children}
      {onRemove ? <button type="button" className="u-tag__remove" aria-label="Remove" onClick={onRemove} /> : null}
    </span>
  );
}
