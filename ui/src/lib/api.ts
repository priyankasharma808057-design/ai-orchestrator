import type {
  AuditReport,
  Budgets,
  HistoryState,
  PonytailMode,
  CommandResult,
  Hardware,
  LlmStatus,
  Project,
  ProviderInfo,
  QuarantineEntry,
  ScanResult,
  SetupState,
  Settings,
  Slot,
  SystemInfo,
  Task,
  TaskDetail,
  WorkersState,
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
    return ["sutra.v1", `token.${this.token}`];
  }

  async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    let res: Response;
    try {
      res = await fetch(`http://127.0.0.1:${this.port}${path}`, {
        method,
        headers: {
          "X-Sutra-Token": this.token,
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

  // --- setup & local AI ---------------------------------------------------------
  setup = () => this.request<SetupState>("GET", "/api/setup");
  install = (ids?: string[]) => this.request<{ started: string[] }>("POST", "/api/setup/install", ids ? { ids } : {});
  cancelInstall = () => this.request<{ cancelled: boolean }>("POST", "/api/setup/cancel");
  completeSetup = () => this.request<SetupState>("POST", "/api/setup/complete");
  hardware = () => this.request<Hardware & { llm_threads: number }>("GET", "/api/hardware");
  llm = () => this.request<LlmStatus>("GET", "/api/llm");
  testLlm = () => this.request<{ reply: unknown; usage: { input_tokens: number; output_tokens: number; latency_ms: number }; status: LlmStatus }>("POST", "/api/llm/test");
  unloadLlm = () => this.request<LlmStatus>("POST", "/api/llm/unload");

  // --- workers, guides, budgets ---------------------------------------------------
  providers = () => this.request<ProviderInfo>("GET", "/api/providers");
  workers = () => this.request<WorkersState>("GET", "/api/workers");
  saveWorkers = (slots: Partial<Slot>[]) => this.request<WorkersState>("PUT", "/api/workers", { slots });
  saveGuides = (primary: string | null, secondary: string | null) =>
    this.request<WorkersState>("PUT", "/api/guides", { primary, secondary });
  saveBudgets = (b: Budgets) => this.request<Budgets>("PUT", "/api/budgets", b);
  testSlot = (id: string) =>
    this.request<{ ok: boolean; reply?: string; error?: string; latency_ms?: number }>(
      "POST",
      `/api/workers/${encodeURIComponent(id)}/test`,
    );

  // --- tasks ---------------------------------------------------------------------
  startTask = (pid: string, prompt: string, opts: { project_tag?: string; council?: boolean; maker_checker?: boolean | null } = {}) =>
    this.request<Task>("POST", `/api/projects/${pid}/tasks`, { prompt, ...opts });
  tasks = (pid?: string) => this.request<Task[]>("GET", `/api/tasks${pid ? `?project_id=${pid}` : ""}`);
  task = (id: string) => this.request<TaskDetail>("GET", `/api/tasks/${id}`);
  cancelTask = (id: string) => this.request<{ cancelled: boolean }>("POST", `/api/tasks/${id}/cancel`);
  resumeTask = (id: string) => this.request<{ resumed: boolean }>("POST", `/api/tasks/${id}/resume`);
  answerTask = (id: string, step_id: string, text: string) =>
    this.request<{ resumed: boolean }>("POST", `/api/tasks/${id}/answer`, { step_id, text });

  rules = (pid: string) => this.request<{ rules: string[] }>("GET", `/api/projects/${pid}/rules`);
  acceptRule = (pid: string, signal_id: number, rule?: string) =>
    this.request<{ rules: string[] }>("POST", `/api/projects/${pid}/rules/accept`, { signal_id, rule });
  dismissRule = (pid: string, signal_id: number) =>
    this.request("POST", `/api/projects/${pid}/rules/dismiss`, { signal_id });
  removeRule = (pid: string, rule: string) =>
    this.request<{ rules: string[] }>("POST", `/api/projects/${pid}/rules/remove`, { rule });

  // Phase 3: code map, Ponytail, git history
  repoMap = (pid: string) => this.request<{ map: string; parsers: Record<string, boolean> }>("GET", `/api/projects/${pid}/repo-map`);
  ponytail = (pid: string) => this.request<{ mode: PonytailMode; rules: string }>("GET", `/api/projects/${pid}/ponytail`);
  setPonytail = (pid: string, mode: PonytailMode) =>
    this.request<{ mode: PonytailMode; rules: string }>("PUT", `/api/projects/${pid}/ponytail`, { mode });
  audit = (pid: string) => this.request<AuditReport>("GET", `/api/projects/${pid}/audit`);
  history = (pid: string) => this.request<HistoryState>("GET", `/api/projects/${pid}/history`);
  commitDiff = (pid: string, commit: string) =>
    this.request<{ commit: string; diff: string }>("GET", `/api/projects/${pid}/history/${commit}`);
  rollback = (pid: string, commit: string) =>
    this.request<{ commit: string; saved: string | null; changed: boolean }>("POST", `/api/projects/${pid}/rollback`, { commit });
}
