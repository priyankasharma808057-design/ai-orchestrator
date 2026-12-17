import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";

import { inTauri } from "./engine";

/** Which Sutra window this bundle is running in. Every window loads the same UI. */
export type WindowKind = "main" | "hud" | "quickbar" | "tray" | "capture" | "aurora";
const KINDS: WindowKind[] = ["main", "hud", "quickbar", "tray", "capture", "aurora"];

export function windowKind(): WindowKind {
  // Browser development: open http://localhost:1420/?window=hud to preview a companion window.
  const fromQuery = new URLSearchParams(window.location.search).get("window");
  if (fromQuery && (KINDS as string[]).includes(fromQuery)) return fromQuery as WindowKind;
  const label = (window as unknown as { __TAURI_INTERNALS__?: { metadata?: { currentWindow?: { label?: string } } } })
    .__TAURI_INTERNALS__?.metadata?.currentWindow?.label;
  return label && (KINDS as string[]).includes(label) ? (label as WindowKind) : "main";
}

export type LaunchRequest = { kind: "open"; path: string } | { kind: "searchable"; path: string };

/** Calls a desktop command; outside the desktop shell it does nothing and returns `fallback`. */
async function call<T>(cmd: string, args: Record<string, unknown> | undefined, fallback: T): Promise<T> {
  if (!inTauri) return fallback;
  return invoke<T>(cmd, args);
}

export const desktop = {
  showMain: () => call("desktop_show_main", undefined, undefined),
  /** Exits the app cleanly. In a browser preview it closes the tab when the browser allows it. */
  quit: async () => {
    if (!inTauri) {
      window.close();
      return;
    }
    await invoke("desktop_quit");
  },
  showQuickbar: () => call("desktop_show_quickbar", undefined, undefined),
  setHudVisible: (visible: boolean) => call("desktop_set_hud_visible", { visible }, undefined),
  setHotkey: (hotkey: string) => call<string>("desktop_set_hotkey", { hotkey }, hotkey),
  hotkey: () => call<string | null>("desktop_hotkey", undefined, null),
  panic: () => call<{ ok: boolean; detail: string }>("desktop_panic", undefined, { ok: false, detail: "Not in the desktop app" }),
  takeLaunchRequests: () => call<LaunchRequest[]>("desktop_take_launch_requests", undefined, []),
  explorerMenu: () => call<boolean>("desktop_explorer_menu", undefined, false),
  setExplorerMenu: (enabled: boolean) => call<boolean>("desktop_set_explorer_menu", { enabled }, false),
  startCapture: () => call("desktop_start_capture", undefined, undefined),
  captureRegion: (x: number, y: number, width: number, height: number) =>
    call<string>("desktop_capture_region", { x, y, width, height }, ""),
  cancelCapture: () => call("desktop_cancel_capture", undefined, undefined),
  setHotkeyTarget: (target: "aurora" | "quickbar") => call<string>("desktop_set_hotkey_target", { target }, target),
  resetQuickbarPosition: () => call("desktop_reset_quickbar_position", undefined, undefined),
};

/** The Aurora HUD pill. Every call is a no-op outside the desktop shell. */
export const aurora = {
  show: (state?: string) => call("aurora_show", { state }, undefined),
  hide: () => call("aurora_hide", undefined, undefined),
  resize: (width: number, height: number) => call("aurora_resize", { width, height }, undefined),
  setInteractive: (interactive: boolean) => call("aurora_set_interactive", { interactive }, undefined),
  chime: (name: string) => call("aurora_chime", { name }, undefined),
  playReply: (path: string, chime: string | null) => call("aurora_play_reply", { path, chime }, undefined),
  stopAudio: () => call("aurora_stop_audio", undefined, undefined),
  paste: (text: string) => call("aurora_paste", { text }, undefined),
  press: (key: "enter" | "escape") => call("aurora_press", { key }, undefined),
};

/** Subscribes to a desktop event. Returns an unsubscribe function; a no-op outside the desktop shell. */
export function onDesktopEvent<T>(name: string, fn: (payload: T) => void): () => void {
  if (!inTauri) return () => {};
  let disposed = false;
  let unlisten: (() => void) | undefined;
  listen<T>(name, (e) => !disposed && fn(e.payload)).then((off) => {
    if (disposed) off();
    else unlisten = off;
  });
  return () => {
    disposed = true;
    unlisten?.();
  };
}

/** The current window, loaded lazily so tests and the browser never touch the Tauri runtime. */
export async function currentWindow() {
  if (!inTauri) return null;
  const { getCurrentWindow } = await import("@tauri-apps/api/window");
  return getCurrentWindow();
}

export async function hideSelf(): Promise<void> {
  const w = await currentWindow();
  await w?.hide();
}

/** Controls a mouse-down inside a drag handle must leave alone, so typing and clicking still work. */
const NO_DRAG = "input, textarea, select, button, a, label, [role=button], [role=tab], [role=option], [role=slider], [contenteditable=true], [data-no-drag]";

/**
 * Drags a frameless window from anywhere on its handle except its controls. Pair it with
 * data-tauri-drag-region on the handle itself: Tauri only honours that attribute on the exact
 * element pressed, so this covers the handle's plain children (labels, icons, padding).
 */
export function dragWindow(e: { button: number; detail: number; target: EventTarget | null }): void {
  if (e.button !== 0 || e.detail > 1) return; // a double-click is not a drag
  const el = e.target instanceof Element ? e.target : null;
  if (!el || el.closest(NO_DRAG)) return;
  if (el.hasAttribute("data-tauri-drag-region")) return; // Tauri's own handler starts this one
  void currentWindow().then((w) => w?.startDragging());
}

/** Focus loss within this long of being shown is Windows settling (the tray menu closing), not the user leaving. */
export const BLUR_GRACE_MS = 500;

/**
 * Hides a popup window when focus moves to another app, except while `holding()` is true
 * (mic or a request in flight) and during the first BLUR_GRACE_MS after `shownEvent`.
 * A focus loss inside that grace period takes focus back, so the popup stays usable.
 */
export function hideOnBlur(shownEvent: string, holding: () => boolean, now: () => number = Date.now): () => void {
  let shownAt = now();
  let disposed = false;
  let off: (() => void) | undefined;
  const stopShown = onDesktopEvent(shownEvent, () => {
    shownAt = now();
  });
  void currentWindow().then(async (w) => {
    if (!w || disposed) return;
    const unlisten = await w.onFocusChanged(({ payload: focused }) => {
      if (focused || holding()) return;
      const since = now() - shownAt;
      if (since < BLUR_GRACE_MS) {
        setTimeout(() => void w.setFocus(), Math.max(30, BLUR_GRACE_MS - since));
        return;
      }
      void w.hide();
    });
    if (disposed) unlisten();
    else off = unlisten;
  });
  return () => {
    disposed = true;
    stopShown();
    off?.();
  };
}
