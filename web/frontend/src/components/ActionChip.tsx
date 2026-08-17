import { useState } from "react";
import type { TurnChip } from "../lib/turns";

function summarize(chip: TurnChip): string {
  const { toolName, args } = chip;
  switch (toolName) {
    case "tap":
      return args.element_id != null ? `tap · [${args.element_id}]` : `tap · (${args.x}, ${args.y})`;
    case "input_text":
      return `type · "${String(args.text ?? "").slice(0, 24)}"`;
    case "scroll": {
      const arrow = { up: "↑", down: "↓", left: "←", right: "→" }[String(args.direction)] ?? "";
      return `scroll ${arrow}`.trim();
    }
    case "scroll_to_end": {
      const arrow = { up: "↑", down: "↓", left: "←", right: "→" }[String(args.direction)] ?? "";
      return `scroll to end ${arrow}`.trim();
    }
    case "press_key":
      return `press · ${args.key}`;
    case "launch_app":
      return `launch · ${args.package}`;
    case "stop_app":
      return `stop · ${args.package}`;
    case "restart_app":
      return `restart · ${args.package}`;
    case "get_ui_hierarchy":
      return "re-read hierarchy";
    case "update_plan":
      return "update plan";
    case "remember":
      return "remember";
    case "finish":
      return `finish · ${args.verdict}`;
    default:
      return toolName;
  }
}

interface Props {
  chip: TurnChip;
}

/** Collapsed tool-call summary; click to expand raw args/coordinates/frame. */
export function ActionChip({ chip }: Props) {
  const [expanded, setExpanded] = useState(false);
  const stateClass = !chip.finished ? "pending" : chip.ok ? "ok" : "fail";

  return (
    <div>
      <button type="button" className={`action-chip ${stateClass}`} onClick={() => setExpanded((e) => !e)}>
        {summarize(chip)}
        {chip.finished && chip.ok === false ? " ✕" : ""}
        {chip.noVisibleChange ? " · no change" : ""}
      </button>
      {expanded && (
        <div className="action-chip-details">
          {JSON.stringify(chip.args)}
          {chip.message ? `\n${chip.message}` : ""}
          {chip.hint ? `\n${chip.hint}` : ""}
          {chip.frameUrl && <img className="action-chip-frame" src={chip.frameUrl} alt="" />}
        </div>
      )}
    </div>
  );
}
