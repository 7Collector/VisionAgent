import { useEffect, useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { ApiError, listDevices, listProjects } from "../api";
import { conditionLabel, listConditions, startAudit } from "../audits";
import type { Project } from "../types";
import { Button, IconButton, Select, Switch } from "../umbra";
import { AppCombobox } from "./AppCombobox";

interface Props {
  onClose: () => void;
  /** Pre-select a project (its app, device, design rules and credentials are used). */
  projectId?: string;
}

const DEPTHS = [
  { value: "60", label: "Quick · ~60 actions (≈2 min per condition)" },
  { value: "150", label: "Standard · ~150 actions (≈4 min)" },
  { value: "400", label: "Deep · ~400 actions (≈10 min)" },
];

export function NewAuditDrawer({ onClose, projectId }: Props) {
  const navigate = useNavigate();
  const [devices, setDevices] = useState<string[]>([]);
  const [device, setDevice] = useState<string | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [project, setProject] = useState<string>(projectId ?? "");
  const [app, setApp] = useState("");
  const [allConditions, setAllConditions] = useState<string[]>([]);
  const [conditions, setConditions] = useState<string[]>(["default"]);
  const [depth, setDepth] = useState("150");
  const [modelReview, setModelReview] = useState(true);
  const [allowStateChanges, setAllowStateChanges] = useState(false);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    listDevices()
      .then((list) => {
        setDevices(list);
        setDevice((current) => current ?? list[0] ?? null);
      })
      .catch(() => setDevices([]));
    listProjects()
      .then(setProjects)
      .catch(() => {});
    listConditions()
      .then(setAllConditions)
      .catch(() => setAllConditions(["default"]));
  }, []);

  const selectedProject = projects.find((p) => p.id === project);
  useEffect(() => {
    if (selectedProject?.app_package) setApp(selectedProject.app_package);
    if (selectedProject?.device_serial) setDevice(selectedProject.device_serial);
  }, [selectedProject]);

  const toggleCondition = (c: string) =>
    setConditions((prev) => (prev.includes(c) ? prev.filter((x) => x !== c) : [...prev, c]));

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!app.trim()) return;
    setStarting(true);
    setError(null);
    try {
      const res = await startAudit({
        app: app.trim(),
        device,
        project_id: project || null,
        conditions: conditions.length ? conditions : ["default"],
        judge_model: modelReview ? null : "",
        max_actions: Number(depth),
        allow_state_changes: allowStateChanges,
      });
      navigate(`/app/audits/${res.audit_id}`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to start audit");
      setStarting(false);
    }
  };

  const minutes = Math.round((Number(depth) * 1.6 * Math.max(1, conditions.length)) / 60);

  return (
    <div className="drawer-scrim" onClick={onClose}>
      <div className="drawer-panel" onClick={(e) => e.stopPropagation()}>
        <div className="drawer-head">
          <div>
            <p className="section-eyebrow" style={{ margin: 0 }}>
              New audit
            </p>
            <p className="page-subtitle" style={{ margin: "4px 0 0" }}>
              Explores the app on its own and reports design, accessibility, animation, performance and crash issues.
            </p>
          </div>
          <IconButton icon="x" label="Close" onClick={onClose} />
        </div>

        <form className="form-grid" onSubmit={handleSubmit}>
          <Select
            label="Project"
            hint="Optional. A project adds your team's design rules, things never to tap, and test credentials."
            value={project}
            onChange={(e) => setProject(e.target.value)}
            options={[{ value: "", label: "None (one-off audit)" }, ...projects.map((p) => ({ value: p.id, label: p.name }))]}
          />
          <Select
            label="Device"
            value={device ?? ""}
            onChange={(e) => setDevice(e.target.value)}
            options={devices.length ? devices : [{ value: "", label: "No devices attached" }]}
          />
          <AppCombobox serial={device} value={app} onChange={(packageId) => setApp(packageId)} />

          <div className="u-field">
            <span className="u-label">Device conditions</span>
            <div className="chip-toggle-row">
              {allConditions.map((c) => (
                <button
                  type="button"
                  key={c}
                  className={`chip-toggle${conditions.includes(c) ? " chip-toggle--on" : ""}`}
                  aria-pressed={conditions.includes(c)}
                  onClick={() => toggleCondition(c)}
                >
                  {conditionLabel(c)}
                </button>
              ))}
            </div>
            <span className="u-hint">Each condition is a full pass. Settings are restored afterwards.</span>
          </div>

          <Select label="Depth" value={depth} onChange={(e) => setDepth(e.target.value)} options={DEPTHS} />

          <Switch
            label="Visual review by a vision model (screens, animations, consistency)"
            checked={modelReview}
            onChange={(e) => setModelReview(e.target.checked)}
          />
          <Switch
            label="Allow changing app settings (toggles, pickers). Test devices only."
            checked={allowStateChanges}
            onChange={(e) => setAllowStateChanges(e.target.checked)}
          />

          <div className="form-actions">
            <Button type="submit" variant="primary" icon="scan-search" disabled={starting || !device || !app.trim()}>
              {starting ? "Starting…" : "Start audit"}
            </Button>
            <span className="u-hint">Roughly {Math.max(1, minutes)} min</span>
            {error && <p className="form-error">{error}</p>}
          </div>
        </form>
      </div>
    </div>
  );
}
