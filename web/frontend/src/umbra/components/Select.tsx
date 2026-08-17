import type { SelectHTMLAttributes } from "react";

export interface SelectOption {
  value: string;
  label: string;
}

export interface SelectProps extends Omit<SelectHTMLAttributes<HTMLSelectElement>, "children"> {
  label?: string;
  hint?: string;
  options: Array<string | SelectOption>;
}

let counter = 0;

/** Native select styled to match Input, with a hairline chevron. */
export function Select({ label, hint, options = [], id, className = "", ...rest }: SelectProps) {
  const fid = id || `u-sel-${(counter++).toString(36)}`;
  return (
    <div className="u-field">
      {label ? (
        <label className="u-label" htmlFor={fid}>
          {label}
        </label>
      ) : null}
      <select id={fid} className={["u-input", "u-select", className].filter(Boolean).join(" ")} {...rest}>
        {options.map((o) => {
          const v = typeof o === "string" ? o : o.value;
          const l = typeof o === "string" ? o : o.label;
          return (
            <option key={v} value={v}>
              {l}
            </option>
          );
        })}
      </select>
      {hint ? <span className="u-hint">{hint}</span> : null}
    </div>
  );
}
