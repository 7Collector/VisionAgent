import type { InputHTMLAttributes, TextareaHTMLAttributes } from "react";

type NativeProps = InputHTMLAttributes<HTMLInputElement> & TextareaHTMLAttributes<HTMLTextAreaElement>;

export interface InputProps extends Omit<NativeProps, "size"> {
  label?: string;
  hint?: string;
  /** Error message; also turns the border red and sets aria-invalid */
  error?: string;
  multiline?: boolean;
}

let counter = 0;

/** Text field (single or multiline) with label, hint and error slots. */
export function Input({ label, hint, error, multiline, id, className = "", ...rest }: InputProps) {
  const fid = id || `u-in-${(counter++).toString(36)}`;
  const Tag = multiline ? "textarea" : "input";
  const cls = ["u-input", multiline ? "u-input--textarea" : "", error ? "u-input--invalid" : "", className]
    .filter(Boolean)
    .join(" ");
  return (
    <div className="u-field">
      {label ? (
        <label className="u-label" htmlFor={fid}>
          {label}
        </label>
      ) : null}
      <Tag id={fid} className={cls} aria-invalid={error ? true : undefined} {...(rest as Record<string, unknown>)} />
      {error ? <span className="u-hint u-hint--error">{error}</span> : hint ? <span className="u-hint">{hint}</span> : null}
    </div>
  );
}
