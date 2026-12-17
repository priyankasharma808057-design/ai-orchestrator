import type { Job } from "./hub";

export type Tier = "green" | "yellow" | "red";

export type EngineInfo =
  | { status: "starting" }
  | { status: "ready"; port: number; token: string; data_dir: string; warnings: string[] }
  | { status: "failed"; error: string };

export interface Project {
  id: string;
  name: string;
  root_path: string;
  ponytail_mode: string;
  created_at: string;
}

export interface Approval {
  id: string;
  kind: string;
  title: string;
  tier: Tier;
  project_id: string | null;
  created_at: number;
  expires_at: number;
  detail: {
    why?: string;
    path?: string;
    paths?: string[];
    command?: string;
    cwd?: string;
    note?: string;
    bytes?: number;
    findings?: Finding[];
  };
}

export interface Finding {
  category: string;
  rule: string;
  snippet: string;
  source: string;
}

export interface ScanResult {
  command: string;
  tier: Tier;
  destructive: boolean;
  reason: string;
  findings: Finding[];
}

export interface CommandResult {
  scan: ScanResult;
  exit_code: number | null;
  output: string;
  truncated: boolean;
  timed_out: boolean;
  duration_ms: number;
}

export interface AuditEntry {
  id: number;
  project_id: string | null;
  tier: Tier;
  action: string;
  target: string | null;
  decision: "auto" | "allow" | "deny";
  detail_json: string;
  created_at: string;
}

export interface QuarantineItem {
  original_path: string;
  stored_path: string;
  type: "file" | "dir" | "symlink";
  size?: number;
  file_count?: number;
  moved: boolean;
  restored: boolean;
}

export interface QuarantineEntry {
  id: string;
  created_at: number;
  expires_at: number;
  reason: string;
  project_id: string | null;
  items: QuarantineItem[];
}

export interface Settings {
  ask_before_delete: boolean;
  setup_complete: boolean;
  llm_url: string;
  llm_sha256: string;
  llama_variant: "auto" | "cpu" | "vulkan";
  llm_ctx_size: number;
  llm_cooldown_seconds: number;
  llm_gpu_layers: number | "auto" | null;
  maker_checker: boolean;
  command_timeout: number;
  currency: "USD" | "INR";
  usd_to_inr: number;
  pricing_overrides: Record<string, [number, number]>;
  ponytail_default: string;
  auto_review: boolean;
  theme: "system" | "dark" | "light";
  accent_color: string;
  font_scale: number;
  ui_density: "compact" | "comfortable" | "spacious";
  animations: "full" | "reduced" | "off";
  llm_temperature: number;
  response_style: "concise" | "balanced" | "detailed";
  speech_rate: number;
  mic_device_id: string;
  hud_mode: "off" | "pill" | "animated";
  hud_click_through: boolean;
  quickbar_hotkey: string;
  explorer_menu: boolean;
  voice_model: "auto" | "tiny" | "base" | "small" | "base-q5_1" | "small-q5_1";
  voice_language: string;
  performance_profile: "auto" | "lite" | "balanced" | "performance";
  skip_local_llm: boolean;
  hotkey_target: "aurora" | "quickbar";
  aurora_project: string;
  wake_word: boolean;
  wake_engine: "auto" | "custom" | "hey_jarvis" | "phrase";
  wake_sensitivity: number;
  guider_slot: string;
  worker_fast_slot: string;
  worker_deep_slot: string;
  worker_fallback_slot: string;
  search_provider: "auto" | "tavily" | "brave" | "duckduckgo";
  mcp_idle_seconds: number;
  voice_reply_mode: "auto" | "always" | "chimes";
  voice_hi: string;
  voice_en: string;
  quick_slot: string;
  bridge_enabled: boolean;
  bridge_port: number;
  bridge_network_logs: boolean;
  rag_chunk_chars: number;
  [key: string]: unknown;
}

// --- First-run dependency install (engine/core/dependencies.py) -------------------------
export type DependencyComponentId = "core" | "voice_input" | "voice_output" | "wake_word" | "system";

export interface DependencyComponent {
  id: DependencyComponentId;
  label: string;
  installed: boolean;
  detail: string;
  required: boolean;
}

export interface DepsProgress {
  type: "deps.progress";
  step: string;
  file: string;
  percent: number;
  status: "starting" | "downloading" | "installing" | "verifying" | "ok";
}

export interface DependencyStatus {
  manifest_configured: boolean;
  manifest_key: string;
  manifest_file: string;
  source: "manifest" | "builtin";
  components: DependencyComponent[];
  ready: boolean;
  running: boolean;
  progress: DepsProgress | null;
  data_dir: string;
  storage: { id: string; label: string; path: string; mb: number }[];
  verified_at: number | null;
  setup_complete?: boolean;
}

export interface DepsDone {
  type: "deps.done";
  ok: boolean;
  error: string | null;
  cancelled: boolean;
  status: DependencyStatus;
}

// --- Phase 2: setup, local AI, workers, tasks -----------------------------------------

export interface Requirement {
  id: string;
  label: string;
  status: "ok" | "missing" | "not_needed" | "error";
  detail: string;
  required: boolean;
}

export interface Hardware {
  physical_cores: number;
  logical_cores: number;
  total_ram_mb: number;
  available_ram_mb: number;
  gpus: { name: string; total_mb: number; free_mb: number }[];
  free_vram_mb: number;
}

export interface SetupState {
  requirements: Requirement[];
  ready: boolean;
  missing: string[];
  installing: boolean;
  setup_complete: boolean;
  llm_url: string;
  hardware: Hardware;
  platform: "windows" | "other";
  model_presets?: ModelPreset[];
  recommended_preset?: string;
}

export interface ModelPreset {
  id: string;
  label: string;
  url: string;
  size_mb: number;
  min_ram_gb: number;
}

export interface DownloadProgress {
  id: string;
  downloaded: number;
  total: number | null;
  percent: number | null;
  speed_mbps: number;
  status: string;
  resumed_from: number;
  error: string | null;
}

export interface SetupProgress {
  id: string;
  status: string;
  message: string;
  download?: DownloadProgress;
}

export interface LlmStatus {
  available: boolean;
  reason: string;
  running: boolean;
  refs: number;
  pid: number | null;
  port: number | null;
  unload_pending: boolean;
  started_count: number;
  plan: { threads: number; ctx_size: number; gpu_layers: number } | null;
}

export type SlotTier = "frontier" | "fast" | "local";

export interface Slot {
  id: string;
  label: string;
  provider: string;
  model: string;
  base_url: string | null;
  key_names: string[];
  tier: SlotTier;
  budget_usd: number | null;
  enabled: boolean;
}

export interface SlotStatus extends Slot {
  keys: { name: string; stored: boolean; cooling_for: number; rejected: string | null }[];
  spent_usd: number;
}

export interface Budgets {
  total_usd: number | null;
  paused: boolean;
  tags: Record<string, number>;
}

export interface WorkersState {
  slots: SlotStatus[];
  guides: { primary: string | null; secondary: string | null };
  budgets: Budgets;
  queue: { id: string; task_id: string | null; slot: string; attempts: number; last_error: string }[];
}

export type ProviderInfo = Record<string, { label: string; base_url: string; needs_key: boolean }>;

export type TaskStatus = "planning" | "running" | "paused" | "awaiting_input" | "completed" | "failed" | "cancelled";
export type StepStatus = "pending" | "running" | "completed" | "failed" | "awaiting_input" | "skipped" | "escalated";

export interface Task {
  id: string;
  project_id: string | null;
  project_tag: string;
  prompt: string;
  status: TaskStatus;
  primary_guide: string;
  secondary_guide: string | null;
  total_tokens: number;
  total_cost_usd: number;
  created_at: string;
  updated_at: string;
  running?: boolean;
}

export interface PlanStep {
  id: string;
  title: string;
  kind: string;
  complexity: "low" | "medium" | "high";
  depends_on: string[];
  worker: string;
  track: string;
  files: string[];
  instructions: string;
}

export interface Plan {
  summary: string;
  steps: PlanStep[];
  parallel: boolean;
  guide_slot: string;
}

export interface TaskStep {
  task_id: string;
  step_id: string;
  step_index: number;
  title: string;
  kind: string;
  complexity: string;
  depends_on: string[];
  worker_slot: string;
  status: StepStatus;
  attempts: number;
  result: { summary?: string; changed?: string[]; commit?: string | null; diff?: string } | null;
}

export interface TaskDetail {
  task: Task;
  plan: Plan | null;
  steps: TaskStep[];
  checkpoints: { id: number; step_index: number; status: string; git_commit_hash: string | null }[];
}

export interface TaskUpdate {
  type: "task.update";
  task_id: string;
  event: "created" | "plan" | "status" | "step" | "review" | "council" | "tests";
  tests?: { passed: number; failed: number };
  command?: string;
  changed?: string[];
  commit?: string | null;
  status?: string;
  step_id?: string;
  summary?: string;
  reason?: string;
  question?: string | null;
  worker?: string;
  attempt?: number;
  diff?: string;
  task?: Task;
  plan?: Plan;
  verdict?: { approve: boolean; issues: string[]; summary?: string; reviewer?: string; skipped?: boolean };
}

export interface UsageEvent {
  type: "usage";
  task_id: string | null;
  slot: string;
  role: string;
  provider: string;
  model: string;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  latency_ms: number;
}

export interface RuleSuggestion {
  type: "rule.suggestion";
  project_id: string;
  signal_id: number;
  text: string;
  count: number;
}

export interface SystemInfo {
  version: string;
  platform: string;
  python: string;
  journal_mode: string;
  vault_backend: string;
  startup: { data_dir: string; warnings: { code: string; message: string }[] };
}

export type ServerMessage =
  | import("./hub").HubMessage
  | { type: "hello"; version: string; approvals: Approval[]; settings: Settings }
  | { type: "approval.request"; approval: Approval }
  | { type: "approval.resolved"; id: string; decision: "allow" | "deny" | "timeout" }
  | { type: "audit"; entry: AuditEntry }
  | { type: "settings"; settings: Settings }
  | { type: "quarantine.changed" }
  | { type: "pong" }
  | ({ type: "setup.progress" } & SetupProgress)
  | { type: "setup.done"; results: Record<string, string> }
  | DepsProgress
  | DepsDone
  | { type: "llm.state"; state: string; status: LlmStatus }
  | TaskUpdate
  | UsageEvent
  | { type: "budget.paused"; reason: string }
  | { type: "budgets"; budgets: Budgets }
  | { type: "workers.changed" }
  | { type: "worker.key"; slot: string; key: string; state: "cooling" | "rejected"; seconds?: number }
  | RuleSuggestion
  | { type: "panic"; tasks: number; jobs: number; approvals_denied: number; spending_paused: boolean }
  | { type: "bridge.capture"; capture: BridgeCapture }
  | import("./aurora").AuroraMessage;

// --- Phase 3 ------------------------------------------------------------------
export type PonytailMode = "off" | "lite" | "full" | "ultra";

export interface AuditFinding {
  check: string;
  severity: "minor" | "major" | "critical";
  path: string;
  line: number | null;
  message: string;
  text: string;
}

export interface AuditReport {
  score: number;
  files: number;
  test_files: number;
  lines: number;
  counts: Record<string, number>;
  findings: AuditFinding[];
}

export interface CommitInfo {
  commit: string;
  short: string;
  time: number;
  subject: string;
  by_sutra: boolean;
  stat: string;
}

export interface HistoryState {
  git: boolean;
  commits: CommitInfo[];
  worktrees?: { path: string; branch: string; head: string }[];
}

// --- Phase 5: desktop companions ---------------------------------------------------

export interface DesktopTask {
  id: string;
  prompt: string;
  status: string;
  project_id: string;
  cost_usd: number;
  steps_done: number;
  steps: number;
  workers: string[];
  current: string | null;
}

export interface DesktopStatus {
  engine: "ok";
  uptime_s: number;
  tasks: DesktopTask[];
  slots: { id: string; label: string; model: string; health: "ok" | "cooling" | "down" | "capped" | "off"; spent_usd: number; budget_usd: number | null }[];
  jobs: Job[];
  approvals: number;
  paused: boolean;
  llm: { running: boolean; available: boolean };
  voice: boolean;
  bridge: boolean;
}

export interface PanicResult {
  tasks: number;
  jobs: number;
  approvals_denied: number;
  spending_paused: boolean;
}

export type QuickMode = "ask" | "task" | "read";

export type QuickResult =
  | { mode: "ask"; slot: string; label: string; text: string; cost_usd: number; masked_values: number }
  | { mode: "task"; task: Task }
  | { mode: "read"; text: string };

export interface VoiceStatus {
  ready: boolean;
  binary: string | null;
  model: string;
  model_present: boolean;
  language: string;
  reason: string | null;
}

export interface BridgeCapture {
  id: string;
  at: number;
  page_url: string;
  title: string;
  note: string;
  element: { selector: string; outer_html: string; css: Record<string, string> } | null;
  console: { level: string; text: string; source: string; count: number }[];
  network: { method: string; url: string; status: number; ms: number; type: string; size: number }[];
  masked_values?: number;
  network_dropped?: boolean;
}

export interface BridgeStatus {
  enabled: boolean;
  running: boolean;
  port: number;
  error: string | null;
  key: string;
  extension_id: string;
  network_logs: boolean;
  captures: number;
}
