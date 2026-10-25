import { useEffect, useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { ApiError, listDevices, listModels, startRun } from "../api";
import { Button, IconButton, Input, Select } from "../umbra";

interface Props {
  onClose: () => void;
}

export function QuickRunDrawer({ onClose }: Props) {
  const navigate = useNavigate();
  const [devices, setDevices] = useState<string[]>([]);
  const [device, setDevice] = useState<string | null>(null);
  const [models, setModels] = useState<{ id: string; provider: string }[]>([]);
  const [model, setModel] = useState<string | null>(null);
  const [goal, setGoal] = useState("");
  const [app, setApp] = useState("");
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    listDevices()
      .then((list) => {
        setDevices(list);
        setDevice((current) => current ?? list[0] ?? null);
      })
      .catch(() => setDevices([]));
    listModels()
      .then((list) => {
        setModels(list);
        setModel((current) => current ?? list[0]?.id ?? null);
      })
      .catch(() => setModels([]));
  }, []);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!goal.trim()) return;
    setStarting(true);
    setError(null);
    try {
      const response = await startRun({ goal: goal.trim(), device, app: app.trim() || null, model });
      navigate(`/app/runs/${response.run_id}`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to start run");
      setStarting(false);
    }
  };

  return (
    <div className="drawer-scrim" onClick={onClose}>
      <div className="drawer-panel" onClick={(e) => e.stopPropagation()}>
        <div className="drawer-head">
          <div>
            <p className="section-eyebrow" style={{ margin: 0 }}>
              Quick run
            </p>
            <p className="page-subtitle" style={{ margin: "4px 0 0" }}>
              A one-off run with no project attached.
            </p>
          </div>
          <IconButton icon="x" label="Close" onClick={onClose} />
        </div>

        <form className="form-grid" onSubmit={handleSubmit}>
          <Input
            label="Goal"
            multiline
            rows={4}
            placeholder="e.g. log in and verify the profile screen shows the right email"
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
          />
          <Select
            label="Device"
            value={device ?? ""}
            onChange={(e) => setDevice(e.target.value)}
            options={devices.length ? devices : [{ value: "", label: "No devices attached" }]}
          />
          <Select
            label="Model"
            value={model ?? ""}
            onChange={(e) => setModel(e.target.value)}
            options={models.map((m) => ({ value: m.id, label: m.id }))}
          />
          <Input
            label="App package"
            hint="Optional -- pre-launches this package before the run starts."
            placeholder="com.example.app"
            value={app}
            onChange={(e) => setApp(e.target.value)}
          />
          <div className="form-actions">
            <Button type="submit" variant="primary" disabled={starting || !device || !goal.trim()}>
              {starting ? "Starting…" : "Start run"}
            </Button>
            {error && <p className="form-error">{error}</p>}
          </div>
        </form>
      </div>
    </div>
  );
}
