import type { ReactNode } from "react";
import { vi } from "vitest";

import { EngineProvider } from "../components/Shell/EngineProvider";
import { EngineClient } from "../lib/api";

/** Socket stand-in: lets a test push engine events into the provider. */
export class FakeSocket {
  static last: FakeSocket | null = null;
  static OPEN = 1;
  readyState = 1;
  sent: unknown[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  constructor() {
    FakeSocket.last = this;
    setTimeout(() => this.onopen?.(), 0);
  }
  send(data: string) {
    this.sent.push(JSON.parse(data));
  }
  close() {}
  emit(msg: unknown) {
    this.onmessage?.({ data: JSON.stringify(msg) });
  }
}

export type Routes = Record<string, unknown | ((body: unknown) => unknown)>;

/** Installs a fetch mock keyed by "METHOD /path" and returns the list of calls made. */
export function mockEngine(routes: Routes) {
  const calls: { method: string; path: string; body: unknown }[] = [];
  vi.stubGlobal("WebSocket", FakeSocket);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const u = new URL(url);
      const method = init?.method ?? "GET";
      const key = `${method} ${u.pathname}`;
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ method, path: u.pathname + u.search, body });
      const route = routes[key];
      if (route === undefined) return new Response(JSON.stringify({ detail: `no mock for ${key}` }), { status: 404 });
      const data = typeof route === "function" ? (route as (b: unknown) => unknown)(body) : route;
      return new Response(JSON.stringify(data), { status: 200, headers: { "Content-Type": "application/json" } });
    }),
  );
  return calls;
}

export function withEngine(ui: ReactNode) {
  const client = new EngineClient(5555, "tok");
  return (
    <EngineProvider client={client} dataDir="C:/Users/me/AppData/Local/Sutra">
      {ui}
    </EngineProvider>
  );
}
