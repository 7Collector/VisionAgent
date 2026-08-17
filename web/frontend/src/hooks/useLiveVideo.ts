import { useEffect, useRef, useState } from "react";
import { liveVideoWsUrl } from "../api";

const FPS_WINDOW = 10; // frames

export function useLiveVideo(serial: string | null): { frameUrl: string | null; connected: boolean; fps: number } {
  const [frameUrl, setFrameUrl] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [fps, setFps] = useState(0);
  const urlRef = useRef<string | null>(null);
  const arrivalsRef = useRef<number[]>([]);

  useEffect(() => {
    setFrameUrl(null);
    setFps(0);
    arrivalsRef.current = [];
    if (urlRef.current) {
      URL.revokeObjectURL(urlRef.current);
      urlRef.current = null;
    }
    if (!serial) {
      setConnected(false);
      return;
    }

    const ws = new WebSocket(liveVideoWsUrl(serial));
    ws.binaryType = "blob";
    ws.onopen = () => setConnected(true);
    ws.onclose = () => setConnected(false);
    ws.onerror = () => setConnected(false);
    ws.onmessage = (message: MessageEvent<Blob>) => {
      const url = URL.createObjectURL(message.data);
      if (urlRef.current) URL.revokeObjectURL(urlRef.current);
      urlRef.current = url;
      setFrameUrl(url);

      const now = performance.now();
      const arrivals = [...arrivalsRef.current, now].slice(-FPS_WINDOW);
      arrivalsRef.current = arrivals;
      if (arrivals.length >= 2) {
        const spanS = (arrivals[arrivals.length - 1] - arrivals[0]) / 1000;
        setFps(spanS > 0 ? Math.round(((arrivals.length - 1) / spanS) * 10) / 10 : 0);
      }
    };

    return () => {
      ws.close();
      if (urlRef.current) {
        URL.revokeObjectURL(urlRef.current);
        urlRef.current = null;
      }
    };
  }, [serial]);

  return { frameUrl, connected, fps };
}
