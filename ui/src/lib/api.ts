import type {
  CommandResult,
  Project,
  QuarantineEntry,
  ScanResult,
  Settings,
  SystemInfo,
} from "./types";

export class EngineError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly denied = false,
  ) {
    super(message);
  }
}

/** Authenticated client for the local engine. Every call carries the per-launch token. */
export class EngineClient {
  constructor(
    readonly port: number,
    private readonly token: string,
  ) {}

  get wsUrl(): string {
    return `ws://127.0.0.1:${this.port}/ws`;
  }

  /** Browsers can't set headers on a WebSocket, so the token rides in the subprotocol list. */
  get wsProtocols(): string[] {
    return ["orchestrator.v1", `token.${this.token}`];
  }

  async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    let res: Response;
    try {
      res = await fetch(`http://127.0.0.1:${this.port}${path}`, {
        method,
        headers: {
          "X-Orchestrator-Token": this.token,
          ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch {
      throw new EngineError("The engine is not reachable.", 0);
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const detail = typeof data.detail === "string" ? data.detail : res.statusText;
      throw new EngineError(detail, res.status, Boolean(data.denied));
    }
    return data as T;
  }

  system = () => this.request<SystemInfo>("GET", "/api/system");
  settings = () => this.request<Settings>("GET", "/api/settings");
  updateSettings = (s: Partial<Settings>) => this.request<Settings>("PUT", "/api/settings", s);

  projects = () => this.request<Project[]>("GET", "/api/projects");
  addProject = (name: string, root_path: string) =>
    this.request<Project>("POST", "/api/projects", { name, root_path });

  list = (pid: string, path = ".") =>
    this.request<{ path: string; entries: { name: string; type: "dir" | "file"; size: number }[] }>(
      "POST",
      `/api/projects/${pid}/fs/list`,
      { path },
    );
  read = (pid: string, path: string) =>
    this.request<{ path: string; size: number; truncated: boolean; content: string; tier: string }>(
      "POST",
      `/api/projects/${pid}/fs/read`,
      { path },
    );
  write = (pid: string, path: string, content: string) =>
    this.request<{ path: string; created: boolean; bytes: number; tier: string }>(
      "POST",
      `/api/projects/${pid}/fs/write`,
      { path, content },
    );
  remove = (pid: string, paths: string[]) =>
    this.request<QuarantineEntry>("POST", `/api/projects/${pid}/fs/delete`, { paths });
  scan = (pid: string, command: string) =>
    this.request<ScanResult>("POST", `/api/projects/${pid}/terminal/scan`, { command });
  run = (pid: string, command: string) =>
    this.request<CommandResult>("POST", `/api/projects/${pid}/terminal/run`, { command });

  quarantine = () => this.request<QuarantineEntry[]>("GET", "/api/quarantine");
  restore = (id: string) =>
    this.request<{ restored: { restored_to?: string; error?: string }[] }>(
      "POST",
      `/api/quarantine/${id}/restore`,
    );

  vault = () => this.request<{ backend: string; names: string[] }>("GET", "/api/vault");
  setSecret = (name: string, value: string) =>
    this.request("PUT", `/api/vault/${encodeURIComponent(name)}`, { value });
  deleteSecret = (name: string) => this.request("DELETE", `/api/vault/${encodeURIComponent(name)}`);

  decide = (id: string, decision: "allow" | "deny") =>
    this.request("POST", `/api/approvals/${id}`, { decision });
}
