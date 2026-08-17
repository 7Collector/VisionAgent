import type { Workflow } from "../types";
import { IconButton } from "../umbra";

interface Props {
  workflows: Workflow[];
  activeId: string;
  onSelect: (id: string) => void;
  onAdd: () => void;
}

export function WorkflowTabs({ workflows, activeId, onSelect, onAdd }: Props) {
  return (
    <div className="workflow-tabs-row">
      <div className="u-tabs u-tabs--pill" role="tablist">
        {workflows.map((w) => (
          <button
            key={w.id}
            type="button"
            role="tab"
            className="u-tab"
            aria-selected={w.id === activeId}
            onClick={() => onSelect(w.id)}
          >
            {w.name}
          </button>
        ))}
      </div>
      <IconButton icon="plus" size="sm" variant="outline" label="Add workflow" onClick={onAdd} />
    </div>
  );
}
