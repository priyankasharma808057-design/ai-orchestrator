import { useEffect, useState } from "react";

import { aurora } from "../../lib/desktop";
import { startWakeListener, wakeDebounce, type WakeHandle } from "../../lib/wake";
import { useEngine } from "../Shell/EngineProvider";

/** Settings fires this after a wake model is added or removed, so the listener reconnects. */
export const WAKE_CHANGED = "sutra:wake-changed";

const RETRY_MS = 5000;

/**
 * Runs in the main window. While the wake word is on it streams the microphone to the engine and
 * opens the Aurora HUD, listening, when the engine hears the phrase. Renders nothing.
 */
export function WakeListener() {
  const { client, settings, subscribe } = useEngine();
  const [generation, setGeneration] = useState(0);
  const on = Boolean(settings?.wake_word);
  const engine = settings?.wake_engine;
  const sensitivity = settings?.wake_sensitivity;
  const micId = settings?.mic_device_id || undefined;

  // A new model, new feature files or a new voice model all mean a fresh detector.
  useEffect(() => {
    const bump = () => setGeneration((g) => g + 1);
    window.addEventListener(WAKE_CHANGED, bump);
    const off = subscribe((m) => {
      if (m.type === "assets.done") bump();
    });
    return () => {
      window.removeEventListener(WAKE_CHANGED, bump);
      off();
    };
  }, [subscribe]);

  useEffect(() => {
    if (!on) return;
    let handle: WakeHandle | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let cancelled = false;
    let off = false; // the engine said no detector can run: wait for a settings change
    const fresh = wakeDebounce();

    const connect = async () => {
      try {
        handle = await startWakeListener(client, {
          onEvent: (e) => {
            if (e.type === "wake.off") off = true;
            if (e.type === "wake" && fresh()) void aurora.show("listening");
          },
          onClosed: () => {
            handle = null;
            if (!cancelled && !off) retry = setTimeout(() => void connect(), RETRY_MS);
          },
        }, micId);
        if (cancelled) handle.stop();
      } catch {
        // No microphone or permission refused: try again later rather than nag.
        if (!cancelled) retry = setTimeout(() => void connect(), RETRY_MS * 6);
      }
    };
    void connect();
    return () => {
      cancelled = true;
      clearTimeout(retry);
      handle?.stop();
    };
  }, [client, on, engine, sensitivity, micId, generation]);

  return null;
}
