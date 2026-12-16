/**
 * Wake word listener. While the wake word is on, the main window streams the microphone as 16 kHz
 * 16-bit PCM to the engine's /ws/wake socket, which runs the detector on this PC and answers
 * {"type":"wake"} when it hears the phrase. Audio never leaves this PC and nothing is recorded.
 */
import type { EngineClient } from "./api";
import { resample, TARGET_RATE } from "./voice";

export type WakeEvent =
  | { type: "wake.ready"; engine: string }
  | { type: "wake.off"; reason: string }
  | { type: "wake.error"; message: string }
  | { type: "wake"; engine: string; score: number; heard?: string };

/** Float samples in -1..1 to little-endian 16-bit PCM bytes. */
export function floatTo16(samples: Float32Array): ArrayBuffer {
  const out = new Int16Array(samples.length);
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return out.buffer;
}

export function wakeUrl(client: EngineClient): string {
  return client.wsUrl.replace(/\/ws$/, "/ws/wake");
}

export interface WakeHandle {
  stop: () => void;
}

export interface WakeCallbacks {
  onEvent: (e: WakeEvent) => void;
  /** The socket closed without stop(): the caller decides whether to retry. */
  onClosed: () => void;
}

/** Opens the microphone and the wake socket. Throws when the microphone is unavailable. */
export async function startWakeListener(client: EngineClient, cb: WakeCallbacks): Promise<WakeHandle> {
  if (!navigator.mediaDevices?.getUserMedia) throw new Error("This window has no microphone access.");
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
  });
  let ctx: AudioContext;
  try {
    ctx = new AudioContext({ sampleRate: TARGET_RATE });
  } catch {
    ctx = new AudioContext(); // resampled below
  }
  const source = ctx.createMediaStreamSource(stream);
  const node = ctx.createScriptProcessor(4096, 1, 1);
  const socket = new WebSocket(wakeUrl(client), client.wsProtocols);
  socket.binaryType = "arraybuffer";
  let stopped = false;

  node.onaudioprocess = (e) => {
    if (socket.readyState !== WebSocket.OPEN) return;
    const data = e.inputBuffer.getChannelData(0);
    socket.send(floatTo16(ctx.sampleRate === TARGET_RATE ? data : resample(data, ctx.sampleRate)));
  };
  source.connect(node);
  node.connect(ctx.destination);

  let released = false;
  const release = () => {
    if (released) return;
    released = true;
    node.onaudioprocess = null;
    node.disconnect();
    source.disconnect();
    stream.getTracks().forEach((t) => t.stop());
    void ctx.close();
  };

  socket.onmessage = (m) => {
    try {
      cb.onEvent(JSON.parse(String(m.data)) as WakeEvent);
    } catch {
      /* not JSON: ignore */
    }
  };
  socket.onclose = () => {
    release();
    if (!stopped) cb.onClosed();
  };

  return {
    stop: () => {
      stopped = true;
      socket.close();
      release();
    },
  };
}

/** Ignores a second wake while the HUD is still answering the first. */
export function wakeDebounce(ms = 4000, now: () => number = Date.now): () => boolean {
  let last = -Infinity;
  return () => {
    const t = now();
    if (t - last < ms) return false;
    last = t;
    return true;
  };
}
