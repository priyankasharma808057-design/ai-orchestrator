import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Pretend to run inside the desktop shell, with a fake current window and event bus.
const win = vi.hoisted(() => ({
  focusHandler: null as null | ((e: { payload: boolean }) => void),
  hide: vi.fn(async () => {}),
  setFocus: vi.fn(async () => {}),
  startDragging: vi.fn(async () => {}),
}));
const events = vi.hoisted(() => new Map<string, (e: { payload: unknown }) => void>());

vi.mock("../../lib/engine", async (orig) => ({ ...(await orig<typeof import("../../lib/engine")>()), inTauri: true }));
vi.mock("@tauri-apps/api/window", () => ({
  getCurrentWindow: () => ({
    hide: win.hide,
    setFocus: win.setFocus,
    startDragging: win.startDragging,
    onFocusChanged: async (fn: (e: { payload: boolean }) => void) => {
      win.focusHandler = fn;
      return () => {
        win.focusHandler = null;
      };
    },
  }),
}));
vi.mock("@tauri-apps/api/event", () => ({
  listen: async (name: string, fn: (e: { payload: unknown }) => void) => {
    events.set(name, fn);
    return () => events.delete(name);
  },
}));

import { BLUR_GRACE_MS, dragWindow, hideOnBlur } from "../../lib/desktop";
import { ErrorBoundary } from "../Shell/ErrorBoundary";

const flush = () => new Promise((r) => setTimeout(r, 0));

beforeEach(() => {
  win.hide.mockClear();
  win.setFocus.mockClear();
  win.startDragging.mockClear();
  win.focusHandler = null;
  events.clear();
});
afterEach(() => vi.useRealTimers());

describe("popup focus grace period", () => {
  it("ignores focus loss right after showing, then hides on a real one", async () => {
    let now = 1000;
    let holding = false;
    const stop = hideOnBlur("quickbar://shown", () => holding, () => now);
    await flush();
    await flush();
    expect(win.focusHandler).not.toBeNull();

    events.get("quickbar://shown")?.({ payload: null });
    now += 120; // the tray menu closing
    win.focusHandler!({ payload: false });
    expect(win.hide).not.toHaveBeenCalled();
    await new Promise((r) => setTimeout(r, BLUR_GRACE_MS));
    expect(win.setFocus).toHaveBeenCalled(); // took focus back

    now += BLUR_GRACE_MS;
    holding = true; // mic is on
    win.focusHandler!({ payload: false });
    expect(win.hide).not.toHaveBeenCalled();

    holding = false;
    win.focusHandler!({ payload: false });
    expect(win.hide).toHaveBeenCalledTimes(1);
    stop();
  });
});

describe("dragging frameless windows", () => {
  function setup() {
    render(
      <div data-tauri-drag-region data-testid="handle" onMouseDown={dragWindow}>
        <span data-testid="label">Sutra</span>
        <input aria-label="Ask" />
        <button type="button">Send</button>
        <div data-no-drag data-testid="scroll">result</div>
      </div>,
    );
  }

  it("drags from plain children but never from controls", async () => {
    setup();
    fireEvent.mouseDown(screen.getByTestId("label"), { button: 0, detail: 1 });
    await flush();
    expect(win.startDragging).toHaveBeenCalledTimes(1);

    fireEvent.mouseDown(screen.getByLabelText("Ask"), { button: 0, detail: 1 });
    fireEvent.mouseDown(screen.getByText("Send"), { button: 0, detail: 1 });
    fireEvent.mouseDown(screen.getByTestId("scroll"), { button: 0, detail: 1 });
    fireEvent.mouseDown(screen.getByTestId("label"), { button: 2, detail: 1 }); // right click
    fireEvent.mouseDown(screen.getByTestId("label"), { button: 0, detail: 2 }); // double click
    // The handle itself is left to Tauri's own data-tauri-drag-region handler.
    fireEvent.mouseDown(screen.getByTestId("handle"), { button: 0, detail: 1 });
    await flush();
    expect(win.startDragging).toHaveBeenCalledTimes(1);
  });
});

describe("error boundary", () => {
  it("shows a crash on a dark card instead of a blank window, and can retry", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    let broken = true;
    function Fragile() {
      if (broken) throw new Error("ggml-base-q5_1.bin is not downloaded yet");
      return <div>All good</div>;
    }
    render(
      <ErrorBoundary>
        <Fragile />
      </ErrorBoundary>,
    );
    expect(screen.getByRole("alert").textContent).toContain("ggml-base-q5_1.bin is not downloaded yet");
    broken = false;
    fireEvent.click(screen.getByText("Try again"));
    expect(screen.getByText("All good")).toBeTruthy();
    spy.mockRestore();
  });
});
