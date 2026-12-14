import { invoke, isTauri } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";

import type { EngineInfo } from "./types";

export const inTauri = isTauri();
const BROWSER_KEY = "sutra.dev-connection";

/** Follows the engine's startup in the desktop shell. Returns an unsubscribe function. */
export function watchEngine(onInfo: (info: EngineInfo) => void): () => void {
  if (!inTauri) {
    const saved = sessionStorage.getItem(BROWSER_KEY);
    onInfo(saved ? (JSON.parse(saved) as EngineInfo) : { status: "failed", error: "browser" });
    return () => {};
  }
  let disposed = false;
  let unlisten: (() => void) | undefined;
  listen<EngineInfo>("engine://status", (e) => !disposed && onInfo(e.payload)).then((fn) => {
    if (disposed) fn();
    else unlisten = fn;
  });
  // Ask after subscribing so a status emitted in between is never missed.
  invoke<EngineInfo>("engine_info").then((info) => !disposed && onInfo(info));
  return () => {
    disposed = true;
    unlisten?.();
  };
}

/** Browser-only development: connect to an engine started with SUTRA_DEV=1. */
export function saveBrowserConnection(port: number, token: string): EngineInfo {
  const info: EngineInfo = { status: "ready", port, token, data_dir: "", warnings: [] };
  sessionStorage.setItem(BROWSER_KEY, JSON.stringify(info));
  return info;
}

export async function pickFolder(): Promise<string | null> {
  if (!inTauri) return null;
  const { open } = await import("@tauri-apps/plugin-dialog");
  const picked = await open({ directory: true, multiple: false, title: "Choose a project folder" });
  return typeof picked === "string" ? picked : null;
}

export async function pickFile(title = "Choose a file", extensions?: string[]): Promise<string | null> {
  if (!inTauri) return null;
  const { open } = await import("@tauri-apps/plugin-dialog");
  const picked = await open({
    directory: false,
    multiple: false,
    title,
    filters: extensions ? [{ name: "Documents", extensions }] : undefined,
  });
  return typeof picked === "string" ? picked : null;
}

export async function pickAnyFolder(title = "Choose a folder"): Promise<string | null> {
  if (!inTauri) return null;
  const { open } = await import("@tauri-apps/plugin-dialog");
  const picked = await open({ directory: true, multiple: false, title });
  return typeof picked === "string" ? picked : null;
}
