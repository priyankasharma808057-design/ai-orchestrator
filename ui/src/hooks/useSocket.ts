import { useCallback, useEffect, useRef, useState } from "react";

import type { EngineClient } from "../lib/api";
import type { ServerMessage } from "../lib/types";

export type SocketStatus = "connecting" | "open" | "closed";

/** Authenticated WebSocket to the engine with exponential-backoff reconnects (no polling). */
export function useSocket(client: EngineClient | null, onMessage: (msg: ServerMessage) => void) {
  const [status, setStatus] = useState<SocketStatus>("connecting");
  const socket = useRef<WebSocket | null>(null);
  const handler = useRef(onMessage);
  handler.current = onMessage;

  useEffect(() => {
    if (!client) return;
    let stopped = false;
    let attempt = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const connect = () => {
      setStatus("connecting");
      const ws = new WebSocket(client.wsUrl, client.wsProtocols);
      socket.current = ws;
      ws.onopen = () => {
        attempt = 0;
        setStatus("open");
      };
      ws.onmessage = (event) => {
        try {
          handler.current(JSON.parse(event.data as string) as ServerMessage);
        } catch {
          /* ignore malformed frames */
        }
      };
      ws.onclose = () => {
        if (socket.current === ws) socket.current = null;
        setStatus("closed");
        if (!stopped) timer = setTimeout(connect, Math.min(10_000, 500 * 2 ** attempt++));
      };
    };

    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      socket.current?.close();
      socket.current = null;
    };
  }, [client]);

  const send = useCallback((msg: unknown): boolean => {
    const ws = socket.current;
    if (ws?.readyState !== WebSocket.OPEN) return false;
    ws.send(JSON.stringify(msg));
    return true;
  }, []);

  return { status, send };
}
