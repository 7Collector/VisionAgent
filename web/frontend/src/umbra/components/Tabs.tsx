import type { ReactNode } from "react";

export interface TabItem {
  value: string;
  label: ReactNode;
}

export interface TabsProps {
  items: Array<string | TabItem>;
  value?: string;
  onChange?: (value: string) => void;
  /** pill = surface-2 lift on the selected tab · underline = indigo 1px rule */
  variant?: "pill" | "underline";
  className?: string;
}

/** Tab strip -- pill (segmented, on canvas) or underline (section nav). */
export function Tabs({ items = [], value, onChange, variant = "pill", className = "" }: TabsProps) {
  const first = items[0];
  const active = value ?? (typeof first === "string" ? first : first?.value);
  return (
    <div className={["u-tabs", `u-tabs--${variant}`, className].filter(Boolean).join(" ")} role="tablist">
      {items.map((it) => {
        const v = typeof it === "string" ? it : it.value;
        const l = typeof it === "string" ? it : it.label;
        return (
          <button key={v} type="button" role="tab" className="u-tab" aria-selected={v === active} onClick={() => onChange?.(v)}>
            {l}
          </button>
        );
      })}
    </div>
  );
}
