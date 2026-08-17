import { useLiveVideo } from "../hooks/useLiveVideo";

interface Props {
  serial: string | null;
  className?: string;
}

export function LiveScreen({ serial, className }: Props) {
  const { frameUrl, connected, fps } = useLiveVideo(serial);

  return (
    <div className={className ? `live-screen ${className}` : "live-screen"}>
      <div className="live-screen-header">
        <span className={`status-dot ${connected ? "status-live" : "status-idle"}`} />
        <span>
          {serial ? (connected ? `Live${fps > 0 ? ` · ${fps}fps` : ""}` : "Connecting…") : "No device selected"}
        </span>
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
