import { useEffect, useRef, useState } from "react";
import { liveVideoWsUrl } from "../api";

export function useLiveVideo(serial: string | null): { frameUrl: string | null; connected: boolean } {
  const [frameUrl, setFrameUrl] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const urlRef = useRef<string | null>(null);

  useEffect(() => {
    setFrameUrl(null);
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
    };

    return () => {
      ws.close();
      if (urlRef.current) {
        URL.revokeObjectURL(urlRef.current);
        urlRef.current = null;
      }
    };
  }, [serial]);

  return { frameUrl, connected };
}
