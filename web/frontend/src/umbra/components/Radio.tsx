import type { InputHTMLAttributes, ReactNode } from "react";

export interface RadioProps extends Omit<InputHTMLAttributes<HTMLInputElement>, "type"> {
  label?: ReactNode;
  name?: string;
}

export function Radio({ label, name, className = "", ...rest }: RadioProps) {
  return (
    <label className={["u-check", className].filter(Boolean).join(" ")}>
      <input type="radio" name={name} {...rest} />
      <span className="u-check__box u-check__box--radio">
        <span className="u-check__mark u-check__mark--dot" />
      </span>
      {label ? <span>{label}</span> : null}
    </label>
  );
}
