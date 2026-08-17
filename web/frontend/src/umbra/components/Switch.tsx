import type { InputHTMLAttributes, ReactNode } from "react";

export interface SwitchProps extends Omit<InputHTMLAttributes<HTMLInputElement>, "type"> {
  label?: ReactNode;
}

/** 32x18 toggle for instant-apply settings. */
export function Switch({ label, className = "", ...rest }: SwitchProps) {
  return (
    <label className={["u-switch", className].filter(Boolean).join(" ")}>
      <input type="checkbox" role="switch" {...rest} />
      <span className="u-switch__track">
        <span className="u-switch__thumb" />
      </span>
      {label ? <span>{label}</span> : null}
    </label>
  );
}
