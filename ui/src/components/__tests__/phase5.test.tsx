import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { windowKind } from "../../lib/desktop";
import type { DesktopStatus } from "../../lib/types";
import { encodeWav, resample, toBase64 } from "../../lib/voice";
import { FakeSocket, mockEngine, withEngine } from "../../test/harness";
import { normalizeBox } from "../Desktop/CaptureOverlay";
import { DesktopSettings } from "../Desktop/DesktopSettings";
import { projectForFolder } from "../Desktop/DesktopSync";
import { FloatingHUD } from "../Desktop/FloatingHUD";
import { QuickBar } from "../Desktop/QuickBar";
import { TrayPanel } from "../Desktop/TrayPanel";
import { hudPhase, INSPECT_WINDOW_MS } from "../Desktop/useDesktopStatus";

afterEach(() => vi.unstubAllGlobals());

const TASK = {
  id: "t1",
  prompt: "Add a dark mode toggle",
  status: "running",
  project_id: "p1",
  cost_usd: 0.02,
  steps_done: 1,
  steps: 3,
  workers: ["groq-fast", "gemini"],
  current: "Edit the header component",
};

const STATUS: DesktopStatus = {
  engine: "ok",
  uptime_s: 4000,
  tasks: [TASK],
  slots: [
    { id: "groq-fast", label: "Groq Llama", model: "llama", health: "ok", spent_usd: 0.1, budget_usd: 5 },
    { id: "gemini", label: "Gemini Flash", model: "flash", health: "cooling", spent_usd: 0, budget_usd: null },
  ],
  jobs: [],
  approvals: 0,
  paused: false,
  llm: { running: false, available: true },
  voice: false,
  bridge: false,
};

const SETTINGS = {
  hud_mode: "animated",
  hud_click_through: true,
  quickbar_hotkey: "Alt+Space",
  explorer_menu: false,
  voice_model: "base",
  voice_language: "auto",
  quick_slot: "",
  bridge_enabled: true,
  bridge_port: 47821,
  bridge_network_logs: false,
};

const APPROVAL = {
  id: "a1",
  kind: "delete",
  title: "Delete 2 files",
  tier: "red",
  project_id: "p1",
  created_at: 0,
  expires_at: Date.now() / 1000 + 120,
  detail: { paths: ["a.txt", "b.txt"] },
};

function hello(extra: Record<string, unknown> = {}, approvals: unknown[] = []) {
  act(() => {
    FakeSocket.last?.emit({ type: "hello", version: "1", approvals, settings: { ...SETTINGS, ...extra } });
  });
}

describe("companion phase", () => {
  const now = 1_000_000;
  it("puts approvals first, then planning, inspecting and coding", () => {
    expect(hudPhase(null, 0, null, now)).toBe("idle");
    expect(hudPhase(TASK, 1, null, now)).toBe("approval");
    expect(hudPhase({ ...TASK, steps: 0 }, 0, null, now)).toBe("planning");
    expect(hudPhase({ ...TASK, status: "pending" }, 0, null, now)).toBe("planning");
    expect(hudPhase(TASK, 0, null, now)).toBe("coding");
    expect(hudPhase({ ...TASK, current: "Run the tests" }, 0, null, now)).toBe("inspecting");
    const review = { taskId: "t1", event: "review" as const, at: now - 1000 };
    expect(hudPhase(TASK, 0, review, now)).toBe("inspecting");
    expect(hudPhase(TASK, 0, { ...review, at: now - INSPECT_WINDOW_MS - 1 }, now)).toBe("coding");
    expect(hudPhase(TASK, 0, { ...review, taskId: "other" }, now)).toBe("coding");
    expect(hudPhase(TASK, 0, { taskId: "t1", event: "step", question: "Which port?", at: now }, now)).toBe("input");
  });

  it("is the main window outside the desktop shell", () => {
    expect(windowKind()).toBe("main");
  });
});

describe("voice recording helpers", () => {
  it("resamples to 16 kHz and writes a valid mono PCM WAV", () => {
    const input = new Float32Array(48000).map((_, i) => Math.sin(i / 10));
    const out = resample(input, 48000);
    expect(out.length).toBe(16000);
    const wav = encodeWav(new Float32Array([0, 1, -1, 2]));
    const view = new DataView(wav.buffer);
    const tag = (o: number) => String.fromCharCode(...wav.subarray(o, o + 4));
    expect([tag(0), tag(8), tag(12), tag(36)]).toEqual(["RIFF", "WAVE", "fmt ", "data"]);
    expect(view.getUint16(20, true)).toBe(1);
    expect(view.getUint16(22, true)).toBe(1);
    expect(view.getUint32(24, true)).toBe(16000);
    expect(view.getUint16(34, true)).toBe(16);
    expect(view.getUint32(40, true)).toBe(8);
    expect(view.getInt16(46, true)).toBe(32767);
    expect(view.getInt16(48, true)).toBe(-32768);
    expect(view.getInt16(50, true)).toBe(32767); // clipped
    expect(atob(toBase64(wav)).length).toBe(wav.length);
  });
});

describe("capture and Explorer helpers", () => {
  it("normalizes a box dragged in any direction", () => {
    expect(normalizeBox(100, 80, 20, 10)).toEqual({ x: 20, y: 10, w: 80, h: 70 });
  });

  it("reuses a project for the same folder and adds one otherwise", async () => {
    const existing = { id: "p1", name: "Demo", root_path: "C:\\Code\\Demo", created_at: "", ponytail_mode: "full" as const };
    const add = vi.fn(async (name: string, root: string) => ({ ...existing, id: "p2", name, root_path: root }));
    expect((await projectForFolder("c:/code/demo/", [existing], add)).id).toBe("p1");
    expect(add).not.toHaveBeenCalled();
    const made = await projectForFolder("D:\\Work\\site\\", [existing], add);
    expect(add).toHaveBeenCalledWith("site", "D:\\Work\\site\\");
    expect(made.id).toBe("p2");
  });
});

describe("floating companion", () => {
  it("shows the phase, the current step and the workers", async () => {
    mockEngine({ "GET /api/projects": [], "GET /api/status": STATUS });
    render(withEngine(<FloatingHUD />));
    hello();
    expect(await screen.findByText("Coding")).toBeTruthy();
    expect(screen.getByText("Edit the header component")).toBeTruthy();
    expect(screen.getByText("1/3 steps")).toBeTruthy();
    expect(screen.getByText("groq-fast")).toBeTruthy();
  });

  it("lets the person allow or deny right from the companion", async () => {
    mockEngine({ "GET /api/projects": [], "GET /api/status": STATUS });
    render(withEngine(<FloatingHUD />));
    hello({}, [APPROVAL]);
    expect(await screen.findByText("Awaiting approval")).toBeTruthy();
    expect(screen.getByText("2 files")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Deny/ }));
    await waitFor(() => expect(FakeSocket.last?.sent).toContainEqual({ type: "approval.response", id: "a1", decision: "deny" }));
    await waitFor(() => expect(screen.queryByText("Awaiting approval")).toBeNull());
  });

  it("draws a minimal pill when asked", async () => {
    mockEngine({ "GET /api/projects": [], "GET /api/status": { ...STATUS, tasks: [] } });
    render(withEngine(<FloatingHUD />));
    hello({ hud_mode: "pill" });
    expect(await screen.findByTestId("hud-pill")).toBeTruthy();
    expect(screen.getByText("Idle")).toBeTruthy();
  });
});

describe("tray panel", () => {
  it("shows health and needs two presses before stopping everything", async () => {
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/status": STATUS,
      "POST /api/panic": { tasks: 1, jobs: 0, approvals_denied: 0, spending_paused: true },
    });
    render(withEngine(<TrayPanel />));
    expect(await screen.findByText("Groq Llama")).toBeTruthy();
    expect(screen.getByText("Rate-limited, cooling")).toBeTruthy();
    expect(screen.getByText("Add a dark mode toggle")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Panic stop" }));
    expect(calls.some((c) => c.path === "/api/panic")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Press again to stop everything" }));
    expect(await screen.findByText(/Stopped 1 task and 0 jobs/)).toBeTruthy();
    expect(calls.filter((c) => c.path === "/api/panic")).toHaveLength(1);
  });
});

describe("quick bar", () => {
  it("asks the quick-bar model and shows the answer", async () => {
    const calls = mockEngine({
      "GET /api/projects": [{ id: "p1", name: "Demo", root_path: "C:/demo", created_at: "", ponytail_mode: "full" }],
      "GET /api/bridge/captures": [],
      "POST /api/quick": (body: unknown) =>
        (body as { mode: string }).mode === "ask"
          ? { mode: "ask", slot: "local", label: "Local Watchdog AI", text: "Use git stash.", cost_usd: 0, masked_values: 0 }
          : { mode: "task", task: { id: "t9" } },
    });
    render(withEngine(<QuickBar />));
    hello();
    const box = screen.getByLabelText("Ask Sutra");
    fireEvent.change(box, { target: { value: "How do I park my changes?" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(await screen.findByText("Use git stash.")).toBeTruthy();
    expect(screen.getByText("Answer from Local Watchdog AI")).toBeTruthy();
    expect(calls.find((c) => c.path === "/api/quick")?.body).toMatchObject({ mode: "ask", text: "How do I park my changes?", project_id: null });

    fireEvent.click(screen.getByRole("tab", { name: "Task" }));
    await screen.findByText("Project: Demo");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByText(/Task started/)).toBeTruthy();
    expect(calls.filter((c) => c.path === "/api/quick")[1].body).toMatchObject({ mode: "task", project_id: "p1" });
  });

  it("offers a fresh DevTools capture and sends it along", async () => {
    const capture = { id: "c1", at: Date.now() / 1000, page_url: "http://localhost:5173/", title: "My app", note: "", element: null, console: [], network: [] };
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/bridge/captures": [capture],
      "POST /api/quick": { mode: "ask", slot: "s", label: "Gemini", text: "The button has no z-index.", cost_usd: 0, masked_values: 0 },
    });
    render(withEngine(<QuickBar />));
    const chip = await screen.findByRole("button", { name: /DevTools capture: My app/ });
    expect(chip.getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(chip);
    fireEvent.change(screen.getByLabelText("Ask Sutra"), { target: { value: "Why is it hidden?" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await screen.findByText("The button has no z-index.");
    expect(calls.find((c) => c.path === "/api/quick")?.body).toMatchObject({ capture_id: "c1" });
  });
});

describe("desktop settings", () => {
  it("shows the pairing key, rotates it and installs voice on request", async () => {
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/workers": { slots: [], guides: { primary: null, secondary: null }, budgets: {}, queue: [] },
      "GET /api/voice": { ready: false, binary: null, model: "base", model_present: false, language: "auto", reason: "Voice input is not installed yet." },
      "GET /api/bridge": { enabled: true, running: true, port: 47821, error: null, key: "sutra-old", extension_id: "bdhefkhmdmkckabdfckhdiholhlddikd", network_logs: false, captures: 0 },
      "POST /api/bridge/key": { enabled: true, running: true, port: 47821, error: null, key: "sutra-new", extension_id: "bdhefkhmdmkckabdfckhdiholhlddikd", network_logs: false, captures: 0 },
      "POST /api/setup/install": { started: ["voice"] },
    });
    render(withEngine(<DesktopSettings />));
    hello();
    expect(await screen.findByDisplayValue("sutra-old")).toBeTruthy();
    expect(screen.getByText(/Listening on 127.0.0.1:47821/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /New key/ }));
    expect(await screen.findByDisplayValue("sutra-new")).toBeTruthy();

    expect(await screen.findByText("Voice input is not installed yet.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Install voice/ }));
    await waitFor(() => expect(calls.find((c) => c.path === "/api/setup/install")?.body).toEqual({ ids: ["voice"] }));
  });
  it("sets the OCR engine and the local vision model files", async () => {
    const calls = mockEngine({
      "GET /api/projects": [],
      "GET /api/workers": { slots: [], guides: { primary: null, secondary: null }, budgets: {}, queue: [] },
      "GET /api/ocr/status": { backends: { rapidocr: true, winrt: false }, formats: ["markdown"], cloud_vision_slot: null, local_vision: false },
      "PUT /api/settings": (b: unknown) => ({ ...SETTINGS, ocr_backend: "auto", ...(b as object) }),
    });
    render(withEngine(<DesktopSettings />));
    hello({ ocr_backend: "auto", ocr_cloud_vision: "ask", ocr_offline_only: false, ocr_vlm_model: "", ocr_vlm_mmproj: "" });
    expect(await screen.findByText(/Available: RapidOCR\./)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("OCR engine"), { target: { value: "rapidocr" } });
    await waitFor(() => expect(calls.some((c) => c.path === "/api/settings" && (c.body as { ocr_backend?: string }).ocr_backend === "rapidocr")).toBe(true));
    const model = screen.getByLabelText("Local vision model");
    fireEvent.change(model, { target: { value: " vision.gguf " } });
    fireEvent.blur(model);
    await waitFor(() => expect(calls.some((c) => (c.body as { ocr_vlm_model?: string } | undefined)?.ocr_vlm_model === "vision.gguf")).toBe(true));
  });
});
