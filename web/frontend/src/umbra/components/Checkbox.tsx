import type { InputHTMLAttributes, ReactNode } from "react";

export interface CheckboxProps extends Omit<InputHTMLAttributes<HTMLInputElement>, "type"> {
  label?: ReactNode;
}

export function Checkbox({ label, className = "", ...rest }: CheckboxProps) {
  return (
    <label className={["u-check", className].filter(Boolean).join(" ")}>
      <input type="checkbox" {...rest} />
      <span className="u-check__box">
        <span className="u-check__mark u-check__mark--tick" />
      </span>
      {label ? <span>{label}</span> : null}
    </label>
  );
}
