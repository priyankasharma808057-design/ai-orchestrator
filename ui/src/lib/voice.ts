/**
 * Push-to-talk recording for the quick bar. The microphone is read with Web Audio, resampled to
 * 16 kHz mono and packed as a 16-bit PCM WAV, which is exactly what whisper.cpp reads. Nothing is
 * recorded unless the person holds the mic button, and audio never leaves this PC.
 */

export const TARGET_RATE = 16000;
export const MAX_SECONDS = 120;

/** Linear-interpolation resampler. Good enough for speech at these rates. */
export function resample(input: Float32Array, fromRate: number, toRate = TARGET_RATE): Float32Array {
  if (fromRate === toRate || input.length === 0) return input.slice();
  const ratio = fromRate / toRate;
  const length = Math.max(1, Math.floor(input.length / ratio));
  const out = new Float32Array(length);
  for (let i = 0; i < length; i++) {
    const pos = i * ratio;
    const left = Math.floor(pos);
    const right = Math.min(left + 1, input.length - 1);
    const frac = pos - left;
    out[i] = input[left] * (1 - frac) + input[right] * frac;
  }
  return out;
}

/** 16-bit little-endian PCM WAV, one channel. */
export function encodeWav(samples: Float32Array, rate = TARGET_RATE): Uint8Array {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const text = (offset: number, s: string) => {
    for (let i = 0; i < s.length; i++) view.setUint8(offset + i, s.charCodeAt(i));
  };
  text(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  text(8, "WAVE");
  text(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  text(36, "data");
  view.setUint32(40, samples.length * 2, true);
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return new Uint8Array(buffer);
}

export function toBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  return btoa(binary);
}

export interface Recording {
  /** Stops the microphone and returns the WAV as base64, or null if nothing was said. */
  stop: () => Promise<{ wav: string; seconds: number } | null>;
  cancel: () => void;
  /** Live input level from 0 to 1, for the meter. */
  level: () => number;
}

/** Microphone constraints; deviceId is the Settings pick (Voice & Speech), "" for the system default. */
export function micConstraints(deviceId?: string): MediaStreamConstraints {
  return {
    audio: {
      channelCount: 1,
      echoCancellation: true,
      noiseSuppression: true,
      // "ideal", so an unplugged microphone falls back to the default instead of failing.
      ...(deviceId ? { deviceId: { ideal: deviceId } } : {}),
    },
  };
}

export async function startRecording(deviceId?: string): Promise<Recording> {
  if (!navigator.mediaDevices?.getUserMedia) throw new Error("This window has no microphone access.");
  const stream = await navigator.mediaDevices.getUserMedia(micConstraints(deviceId));
  const ctx = new AudioContext();
  const source = ctx.createMediaStreamSource(stream);
  // ScriptProcessor is deprecated but works everywhere WebView2 runs and needs no worklet file.
  const node = ctx.createScriptProcessor(4096, 1, 1);
  const chunks: Float32Array[] = [];
  let total = 0;
  let peak = 0;
  node.onaudioprocess = (e) => {
    const data = e.inputBuffer.getChannelData(0);
    if (total / ctx.sampleRate < MAX_SECONDS) {
      chunks.push(new Float32Array(data));
      total += data.length;
    }
    let max = 0;
    for (let i = 0; i < data.length; i += 16) max = Math.max(max, Math.abs(data[i]));
    peak = max;
  };
  source.connect(node);
  node.connect(ctx.destination);

  const close = () => {
    node.disconnect();
    source.disconnect();
    stream.getTracks().forEach((t) => t.stop());
    void ctx.close();
  };

  return {
    level: () => Math.min(1, peak * 3),
    cancel: close,
    stop: async () => {
      const rate = ctx.sampleRate;
      close();
      if (total < rate * 0.3) return null; // under 0.3 s: a tap, not speech
      const joined = new Float32Array(total);
      let offset = 0;
      for (const c of chunks) {
        joined.set(c, offset);
        offset += c.length;
      }
      const mono16k = resample(joined, rate);
      return { wav: toBase64(encodeWav(mono16k)), seconds: mono16k.length / TARGET_RATE };
    },
  };
}
