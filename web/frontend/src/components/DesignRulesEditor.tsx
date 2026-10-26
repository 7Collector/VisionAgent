import { useState } from "react";
import { ApiError, updateProject } from "../api";
import type { DesignRule, Project, Severity } from "../types";
import { Button, IconButton, Input, Select, Switch } from "../umbra";

// Team design rules (DesignRule in audit/models.py). "model" rules are free
// text the vision model checks every screen against; the rest map to a
// deterministic checker in audit/checks.py with the params below.

interface ParamSpec {
  key: string;
  label: string;
  kind: "number" | "list";
  placeholder?: string;
}

const CHECKS: { value: string; label: string; params: ParamSpec[] }[] = [
  { value: "model", label: "Written rule (checked by the vision model)", params: [] },
  { value: "min_touch_target", label: "Minimum touch target", params: [{ key: "min_dp", label: "Min size (dp)", kind: "number", placeholder: "48" }] },
  { value: "text_contrast", label: "Text contrast", params: [{ key: "min_ratio", label: "Min ratio", kind: "number", placeholder: "4.5" }] },
  {
    value: "palette",
    label: "Brand palette",
    params: [
      { key: "colors", label: "Allowed colors", kind: "list", placeholder: "#5E6AD2, #FFFFFF" },
      { key: "roles", label: "Applies to roles", kind: "list", placeholder: "button" },
    ],
  },
  {
    value: "spacing_grid",
    label: "Spacing grid",
    params: [
      { key: "grid_dp", label: "Grid (dp)", kind: "number", placeholder: "8" },
      { key: "roles", label: "Applies to roles", kind: "list", placeholder: "button, text" },
    ],
  },
  { value: "min_text_size", label: "Minimum text size", params: [{ key: "min_dp", label: "Min text height (dp)", kind: "number", placeholder: "12" }] },
  {
    value: "button_size",
    label: "Button height",
    params: [
      { key: "min_height_dp", label: "Min height (dp)", kind: "number", placeholder: "40" },
      { key: "max_height_dp", label: "Max height (dp)", kind: "number", placeholder: "56" },
    ],
  },
  { value: "text_truncation", label: "No truncated text", params: [] },
  { value: "missing_label", label: "Every control has a label", params: [] },
  { value: "overlap", label: "No overlapping elements", params: [] },
  { value: "jank", label: "Smooth transitions (jank)", params: [{ key: "max_jank_ratio", label: "Max janky frame ratio", kind: "number", placeholder: "0.1" }] },
];

const SEVERITY_OPTIONS: Severity[] = ["critical", "high", "medium", "low"];

function nextId(rules: DesignRule[]): string {
  let n = rules.length + 1;
  while (rules.some((r) => r.id === `TEAM-${String(n).padStart(2, "0")}`)) n++;
  return `TEAM-${String(n).padStart(2, "0")}`;
}

function paramToText(v: unknown): string {
  if (Array.isArray(v)) return v.join(", ");
  return v == null ? "" : String(v);
}

function textToParam(spec: ParamSpec, text: string): unknown {
  if (spec.kind === "list") {
    const items = text.split(",").map((s) => s.trim()).filter(Boolean);
    return items.length ? items : undefined;
  }
  return text.trim() === "" || Number.isNaN(Number(text)) ? undefined : Number(text);
}

function RuleCard({
  rule,
  onChange,
  onRemove,
}: {
  rule: DesignRule;
  onChange: (r: DesignRule) => void;
  onRemove: () => void;
}) {
  const check = CHECKS.find((c) => c.value === rule.check) ?? CHECKS[0];
  return (
    <div className={`rule-card${rule.enabled ? "" : " rule-card--off"}`}>
      <div className="rule-card-head">
        <span className="u-tag u-tag--mono">{rule.id}</span>
        <Switch label="Enabled" checked={rule.enabled} onChange={(e) => onChange({ ...rule, enabled: e.target.checked })} />
        <IconButton icon="trash-2" label="Remove rule" onClick={onRemove} />
      </div>
      <div className="rule-card-grid">
        <Input label="Title" value={rule.title} onChange={(e) => onChange({ ...rule, title: e.target.value })} />
        <Select
          label="Check"
          value={rule.check}
          onChange={(e) => onChange({ ...rule, check: e.target.value, params: {} })}
          options={CHECKS.map((c) => ({ value: c.value, label: c.label }))}
        />
        <Select
          label="Severity"
          value={rule.severity}
          onChange={(e) => onChange({ ...rule, severity: e.target.value as Severity })}
          options={SEVERITY_OPTIONS}
        />
      </div>
      <Input
        label={rule.check === "model" ? "Rule, in plain words" : "Description (shown in the report)"}
        multiline
        rows={rule.check === "model" ? 3 : 2}
        placeholder={
          rule.check === "model"
            ? "e.g. Every screen has exactly one primary (filled) button, and it sits at the bottom."
            : ""
        }
        value={rule.description}
        onChange={(e) => onChange({ ...rule, description: e.target.value })}
      />
      {check.params.length > 0 && (
        <div className="rule-card-grid">
          {check.params.map((p) => (
            <Input
              key={p.key}
              label={p.label}
              placeholder={p.placeholder}
              defaultValue={paramToText(rule.params[p.key])}
              onBlur={(e) => {
                const params = { ...rule.params };
                const v = textToParam(p, e.target.value);
                if (v === undefined) delete params[p.key];
                else params[p.key] = v;
                onChange({ ...rule, params });
              }}
            />
          ))}
        </div>
      )}
    </div>
  );
}

export function DesignRulesEditor({ project, onSaved }: { project: Project; onSaved: (p: Project) => void }) {
  const [rules, setRules] = useState<DesignRule[]>(project.design_rules ?? []);
  const [avoid, setAvoid] = useState((project.avoid_labels ?? []).join(", "));
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<string | null>(null);

  const addRule = (check: string) => {
    const spec = CHECKS.find((c) => c.value === check) ?? CHECKS[0];
    setRules((prev) => [
      ...prev,
      {
        id: nextId(prev),
        title: check === "model" ? "" : spec.label,
        description: "",
        severity: "medium",
        check,
        params: {},
        enabled: true,
      },
    ]);
  };

  const save = async () => {
    setSaving(true);
    setStatus(null);
    try {
      const updated = await updateProject(project.id, {
        design_rules: rules.filter((r) => r.title.trim() || r.description.trim()),
        avoid_labels: avoid.split(",").map((s) => s.trim()).filter(Boolean),
      });
      onSaved(updated);
      setStatus("Saved. The next audit of this project will check these rules.");
    } catch (err) {
      setStatus(err instanceof ApiError ? err.message : "Failed to save");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="rules-editor">
      <p className="page-subtitle">
        Your team's design rules. Every audit of this project checks every screen against them, alongside the
        built-in accessibility rules (touch targets, contrast, truncation, labels). A rule with the same id as a
        built-in one replaces it.
      </p>

      {rules.length === 0 && <div className="empty-state">No team rules yet. Add one below.</div>}
      {rules.map((rule, i) => (
        <RuleCard
          key={rule.id + i}
          rule={rule}
          onChange={(r) => setRules((prev) => prev.map((x, j) => (j === i ? r : x)))}
          onRemove={() => setRules((prev) => prev.filter((_, j) => j !== i))}
        />
      ))}

      <div className="rules-add">
        <Button variant="secondary" icon="plus" onClick={() => addRule("model")}>
          Written rule
        </Button>
        <Button variant="secondary" icon="plus" onClick={() => addRule("palette")}>
          Brand palette
        </Button>
        <Button variant="secondary" icon="plus" onClick={() => addRule("spacing_grid")}>
          Spacing grid
        </Button>
        <Button variant="secondary" icon="plus" onClick={() => addRule("min_touch_target")}>
          Touch target
        </Button>
        <Button variant="secondary" icon="plus" onClick={() => addRule("min_text_size")}>
          Text size
        </Button>
      </div>

      <Input
        label="Never tap"
        hint="Comma-separated labels the explorer must never tap in this app, on top of the defaults (log out, delete, pay, …)."
        placeholder="e.g. Cancel subscription, Reset progress"
        value={avoid}
        onChange={(e) => setAvoid(e.target.value)}
      />

      <div className="form-actions">
        <Button variant="primary" onClick={save} disabled={saving}>
          {saving ? "Saving…" : "Save rules"}
        </Button>
        {status && <span className="u-hint">{status}</span>}
      </div>
    </div>
  );
}
