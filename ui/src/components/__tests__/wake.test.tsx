import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const show = vi.hoisted(() => vi.fn(async () => {}));
vi.mock("../../lib/desktop", async (orig) => {
  const real = await orig<typeof import("../../lib/desktop")>();
  return { ...real, aurora: { ...real.aurora, show } };
});

import type { WakeStatus } from "../../lib/aurora";
import { floatTo16, wakeDebounce } from "../../lib/wake";
import { FakeSocket, mockEngine, withEngine } from "../../test/harness";
import { WakeWordSection } from "../Aurora/AuroraSettings";
import { WAKE_CHANGED, WakeListener } from "../Aurora/WakeListener";

/** The engine socket is a FakeSocket; the wake socket also records binary audio and its URL. */
class Sockets extends FakeSocket {
  static wake: Sockets[] = [];
  static engine: Sockets | null = null;
  binary: ArrayBuffer[] = [];
  binaryType = "blob";
  constructor(readonly url: string, readonly protocols?: string[]) {
    super();
    if (url.endsWith("/ws/wake")) Sockets.wake.push(this);
    else Sockets.engine = this;
  }
  send(data: string | ArrayBuffer) {
    if (typeof data === "string") super.send(data);
    else this.binary.push(data);
  }
  close() {
    this.onclose?.();
  }
}

let processor: { onaudioprocess: ((e: unknown) => void) | null };
const stopTrack = vi.fn();

beforeEach(() => {
  Sockets.wake = [];
  Sockets.engine = null;
  show.mockClear();
  stopTrack.mockClear();
  processor = { onaudioprocess: null };
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia: vi.fn(async () => ({ getTracks: () => [{ stop: stopTrack }] })) },
  });
  class Ctx {
    sampleRate = 16000;
    destination = {};
    createMediaStreamSource = () => ({ connect: vi.fn(), disconnect: vi.fn() });
    createScriptProcessor = () => Object.assign(processor, { connect: vi.fn(), disconnect: vi.fn() });
    close = vi.fn(async () => {});
  }
  vi.stubGlobal("AudioContext", Ctx);
});
afterEach(() => vi.unstubAllGlobals());

const STATUS: WakeStatus = {
  enabled: false, engine: "auto", active: "phrase", reason: null,
  note: "hey_sutra.onnx is not an openWakeWord model.", custom_present: true, custom_frames: null,
  features_present: false, jarvis_present: false, phrase_ready: true, sensitivity: 0.5,
  folder: "C:\\Users\\me\\AppData\\Local\\Sutra\\models\\wakeword",
};

function hello(settings: Record<string, unknown>) {
  act(() => {
    (Sockets.engine ?? FakeSocket.last)?.emit({ type: "hello", version: "1", approvals: [], settings });
  });
}

describe("wake helpers", () => {
  it("packs float audio as 16-bit PCM and debounces repeat wakes", () => {
    const pcm = new Int16Array(floatTo16(new Float32Array([0, 1, -1, 2, 0.5])));
    expect(Array.from(pcm)).toEqual([0, 32767, -32768, 32767, 16383]);
    let t = 0;
    const fresh = wakeDebounce(4000, () => t);
    expect(fresh()).toBe(true);
    t = 3000;
    expect(fresh()).toBe(false);
    t = 7100;
    expect(fresh()).toBe(true);
  });
});

describe("wake listener", () => {
  it("streams the microphone only while the wake word is on and opens the HUD on a wake", async () => {
    mockEngine({ "GET /api/projects": [] });
    vi.stubGlobal("WebSocket", Sockets);
    const { unmount } = render(withEngine(<WakeListener />));
    hello({ wake_word: false, wake_engine: "auto", wake_sensitivity: 0.5 });
    await act(async () => {});
    expect(Sockets.wake).toHaveLength(0);
    expect(navigator.mediaDevices.getUserMedia).not.toHaveBeenCalled();

    hello({ wake_word: true, wake_engine: "auto", wake_sensitivity: 0.5 });
    await waitFor(() => expect(Sockets.wake).toHaveLength(1));
    const ws = Sockets.wake[0];
    expect(ws.url).toBe("ws://127.0.0.1:5555/ws/wake");
    expect(ws.protocols).toEqual(["sutra.v1", "token.tok"]);
    expect(ws.binaryType).toBe("arraybuffer");

    // One audio callback becomes one PCM message.
    processor.onaudioprocess?.({ inputBuffer: { getChannelData: () => new Float32Array(4096).fill(0.25) } });
    expect(ws.binary).toHaveLength(1);
    expect(ws.binary[0].byteLength).toBe(8192);

    act(() => ws.emit({ type: "wake", engine: "phrase", score: 1 }));
    act(() => ws.emit({ type: "wake", engine: "phrase", score: 1 })); // straight after: ignored
    expect(show).toHaveBeenCalledTimes(1);
    expect(show).toHaveBeenCalledWith("listening");

    // A new model reconnects; turning the wake word off releases the microphone.
    act(() => {
      window.dispatchEvent(new Event(WAKE_CHANGED));
    });
    await waitFor(() => expect(Sockets.wake).toHaveLength(2));
    hello({ wake_word: false, wake_engine: "auto", wake_sensitivity: 0.5 });
    await waitFor(() => expect(stopTrack).toHaveBeenCalledTimes(2));
    unmount();
  });
});

describe("wake word settings", () => {
  it("shows what listens, installs a custom model and offers the test word", async () => {
    let status = STATUS;
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/wake": () => status,
      "PUT /api/settings": (b: unknown) => b,
      "POST /api/wake/model": () => (status = { ...STATUS, active: "custom", note: null, custom_frames: 16, features_present: true }),
      "DELETE /api/wake/model": () => (status = { ...STATUS, custom_present: false, note: null }),
      "POST /api/assets/install": { started: ["wake-features", "wake-jarvis"] },
    });
    const changed = vi.fn();
    window.addEventListener(WAKE_CHANGED, changed);
    render(withEngine(<WakeWordSection />));
    hello({ wake_word: false, wake_engine: "auto", wake_sensitivity: 0.5 });

    const card = await screen.findByTestId("wake-status");
    expect(card.textContent).toContain('Will listen with the built-in "Hey Sutra"');
    expect(card.textContent).toContain("not an openWakeWord model");
    expect(screen.getByText("Installed, but not usable")).toBeTruthy();
    expect(screen.getByText(/models\\wakeword/)).toBeTruthy();

    fireEvent.click(screen.getByRole("switch", { name: "Wake word" }));
    await waitFor(() => expect(calls.some((c) => c.method === "PUT" && (c.body as { wake_word?: boolean }).wake_word === true)).toBe(true));
    fireEvent.change(screen.getByLabelText("Wake word engine"), { target: { value: "hey_jarvis" } });
    await waitFor(() => expect(calls.some((c) => (c.body as { wake_engine?: string })?.wake_engine === "hey_jarvis")).toBe(true));
    const slider = screen.getByLabelText("Wake sensitivity");
    fireEvent.change(slider, { target: { value: "0.7" } });
    fireEvent.pointerUp(slider);
    await waitFor(() => expect(calls.some((c) => (c.body as { wake_sensitivity?: number })?.wake_sensitivity === 0.7)).toBe(true));

    // The test word needs the feature models too, so both download together.
    fireEvent.click(screen.getAllByRole("button", { name: /Download/ })[1]);
    await waitFor(() => expect(calls.find((c) => c.path === "/api/assets/install")?.body).toEqual({ ids: ["wake-features", "wake-jarvis"] }));
    act(() => FakeSocket.last?.emit({ type: "assets.done", results: {} }));

    const bytes = new Uint8Array([1, 2, 3, 250]);
    // jsdom's File has no arrayBuffer(); WebView2's does.
    const file = Object.assign(new File([bytes], "hey_sutra_v1.onnx"), { arrayBuffer: async () => bytes.buffer });
    fireEvent.change(screen.getByLabelText("Wake word model file"), { target: { files: [file] } });
    await waitFor(() => expect(screen.getByText("hey_sutra_v1.onnx is installed as hey_sutra.onnx.")).toBeTruthy());
    expect(calls.find((c) => c.path === "/api/wake/model")?.body).toEqual({ model: "AQID+g==" });
    expect(changed).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("wake-status").textContent).toContain("your hey_sutra.onnx");

    fireEvent.click(screen.getByRole("button", { name: "Remove hey_sutra.onnx" }));
    await waitFor(() => expect(changed).toHaveBeenCalledTimes(2));
    window.removeEventListener(WAKE_CHANGED, changed);
  });
});
