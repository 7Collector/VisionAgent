import { useLiveVideo } from "../hooks/useLiveVideo";

interface Props {
  serial: string | null;
}

export function LiveScreen({ serial }: Props) {
  const { frameUrl, connected } = useLiveVideo(serial);

  return (
    <div className="live-screen">
      <div className="live-screen-header">
        <span className={`status-dot ${connected ? "status-live" : "status-idle"}`} />
        <span>{serial ? (connected ? "Live" : "Connecting…") : "No device selected"}</span>
      </div>
      <div className="live-screen-frame">
        {frameUrl ? (
          <img src={frameUrl} alt="Live device screen" />
        ) : (
          <div className="live-screen-placeholder">
            {serial ? "Waiting for first frame…" : "Select a device to see its screen"}
          </div>
        )}
      </div>
    </div>
  );
}
