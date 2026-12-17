import type {
  AuditReport,
  BridgeCapture,
  BridgeStatus,
  DesktopStatus,
  PanicResult,
  QuickMode,
  QuickResult,
  VoiceStatus,
  Budgets,
  HistoryState,
  PonytailMode,
  CommandResult,
  DependencyStatus,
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
import type {
  ArenaRun,
  BoardData,
  Connector,
  ConnectorPreset,
  DashboardData,
  Job,
  Macro,
  MacroRun,
  McpCatalogItem,
  McpServer,
  OcrStatus,
  OpenRouterBalance,
  RagAnswer,
  RagHit,
  RagOverview,
  RagSource,
  Trigger,
} from "./hub";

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
  dependencies = () => this.request<DependencyStatus>("GET", "/api/dependencies");
  installDependencies = (repair = false) =>
    this.request<{ started: boolean }>("POST", "/api/dependencies/install", { repair });
  cancelDependencies = () => this.request<{ cancelled: boolean }>("POST", "/api/dependencies/cancel");
  verifyDependencies = () =>
    this.request<{ ok: boolean; problems: string[]; status: DependencyStatus }>("POST", "/api/dependencies/verify");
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

  fork = (pid: string, commit: string, name: string) =>
    this.request<{ project: Project; branch: string; path: string }>("POST", `/api/projects/${pid}/fork`, { commit, name });

  // --- Phase 4: jobs, OCR, vault, MCP hub, automation, analytics ----------------------
  jobs = () => this.request<Job[]>("GET", "/api/jobs");
  job = (id: string) => this.request<Job>("GET", `/api/jobs/${id}`);
  cancelJob = (id: string) => this.request("POST", `/api/jobs/${id}/cancel`);

  ocrStatus = () => this.request<OcrStatus>("GET", "/api/ocr/status");
  ocrRun = (body: { path: string; format?: string | null; escalate?: boolean; offline?: boolean; instructions?: string; searchable?: boolean; ocr_all?: boolean }) =>
    this.request<Job>("POST", "/api/ocr/run", body);
  makeSearchable = (path: string) => this.request<Job>("POST", "/api/ocr/searchable", { path });
  ocrBatch = (body: { folder: string; out_format: "xlsx" | "csv"; recursive?: boolean; escalate?: boolean; searchable?: boolean }) =>
    this.request<Job>("POST", "/api/ocr/batch", body);

  rag = () => this.request<RagOverview>("GET", "/api/rag");
  addRagSource = (path: string, recursive = true, watch = false) =>
    this.request<RagSource>("POST", "/api/rag/sources", { path, recursive, watch });
  removeRagSource = (id: number) => this.request("DELETE", `/api/rag/sources/${id}`);
  indexRagSource = (id: number, force = false) => this.request<Job>("POST", `/api/rag/sources/${id}/index${force ? "?force=true" : ""}`);
  ragSearch = (query: string, k = 8) => this.request<RagHit[]>("POST", "/api/rag/search", { query, k });
  ragAsk = (query: string, k = 6) => this.request<RagAnswer>("POST", "/api/rag/ask", { query, k });

  mcpCatalog = () => this.request<McpCatalogItem[]>("GET", "/api/mcp/catalog");
  mcpServers = () => this.request<McpServer[]>("GET", "/api/mcp/servers");
  mcpInstall = (name: string, params: Record<string, string> = {}) =>
    this.request<McpServer>("POST", "/api/mcp/install", { name, params });
  mcpStart = (name: string) => this.request<McpServer>("POST", `/api/mcp/servers/${encodeURIComponent(name)}/start`);
  mcpStop = (name: string) => this.request("POST", `/api/mcp/servers/${encodeURIComponent(name)}/stop`);
  mcpRefresh = (name: string) => this.request<McpServer>("POST", `/api/mcp/servers/${encodeURIComponent(name)}/refresh`);
  mcpRemove = (name: string) => this.request("DELETE", `/api/mcp/servers/${encodeURIComponent(name)}`);

  connectors = () => this.request<Connector[]>("GET", "/api/connectors");
  connectorPresets = () => this.request<ConnectorPreset[]>("GET", "/api/connectors/presets");
  installPreset = (name: string) => this.request<Connector>("POST", `/api/connectors/presets/${encodeURIComponent(name)}`);
  saveConnector = (cfg: Partial<Connector> & Record<string, unknown>) => this.request<Connector>("PUT", "/api/connectors", cfg);
  importOpenApi = (name: string, document: string, base_url?: string) =>
    this.request<Connector>("POST", "/api/connectors/import-openapi", { name, document, base_url: base_url || null });
  removeConnector = (name: string) => this.request("DELETE", `/api/connectors/${encodeURIComponent(name)}`);
  callConnector = (name: string, operation: string | null, params: Record<string, unknown> = {}, body?: unknown) =>
    this.request<{ ok: boolean; status: number; json?: unknown; text?: string }>("POST", `/api/connectors/${encodeURIComponent(name)}/call`, { operation, params, body });

  macros = () => this.request<Macro[]>("GET", "/api/macros");
  saveMacro = (m: Partial<Macro>) => this.request<Macro>("PUT", "/api/macros", m);
  removeMacro = (id: string) => this.request("DELETE", `/api/macros/${encodeURIComponent(id)}`);
  runMacro = (id: string, inputs: Record<string, unknown> = {}) =>
    this.request<Job<MacroRun>>("POST", `/api/macros/${encodeURIComponent(id)}/run`, { inputs });

  triggers = () => this.request<Trigger[]>("GET", "/api/triggers");
  addTrigger = (t: Omit<Trigger, "id">) => this.request<Trigger>("POST", "/api/triggers", t);
  updateTrigger = (id: number, t: Omit<Trigger, "id">) => this.request<Trigger>("PUT", `/api/triggers/${id}`, t);
  removeTrigger = (id: number) => this.request("DELETE", `/api/triggers/${id}`);

  dashboard = (days = 30) => this.request<DashboardData>("GET", `/api/dashboard?days=${days}`);
  openRouter = () => this.request<OpenRouterBalance[]>("GET", "/api/dashboard/openrouter");
  board = (days = 30) => this.request<BoardData>("GET", `/api/board?days=${days}`);
  exportTraces = (days = 30) => this.request<{ file: string; tasks: number; masked_values: number }>("POST", `/api/board/export?days=${days}`);
  arena = (prompt: string, slots: string[], system?: string) =>
    this.request<ArenaRun>("POST", "/api/arena", { prompt, slots, system: system || null });
  // Phase 5: desktop companions
  status = () => this.request<DesktopStatus>("GET", "/api/status");
  panic = () => this.request<PanicResult>("POST", "/api/panic");
  quick = (body: { text: string; mode: QuickMode; project_id?: string | null; image_path?: string | null; capture_id?: string | null }) =>
    this.request<QuickResult>("POST", "/api/quick", body);
  voice = () => this.request<VoiceStatus>("GET", "/api/voice");
  transcribe = (audio: string, language?: string) =>
    this.request<{ text: string; seconds: number; language: string }>("POST", "/api/voice/transcribe", { audio, language });
  bridge = () => this.request<BridgeStatus>("GET", "/api/bridge");
  rotateBridgeKey = () => this.request<BridgeStatus>("POST", "/api/bridge/key");
  bridgeCaptures = () => this.request<BridgeCapture[]>("GET", "/api/bridge/captures");
  clearBridgeCaptures = () => this.request("DELETE", "/api/bridge/captures");
  arenaRuns = () => this.request<ArenaRun[]>("GET", "/api/arena/runs");
  rateArena = (id: string, slot: string, score: number) => this.request("POST", `/api/arena/runs/${id}/rate`, { slot, score });
  exportArena = () => this.request<{ file: string; runs: number }>("POST", "/api/arena/export");
}
