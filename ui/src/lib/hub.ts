/** Types for the Phase 4 hub: jobs, OCR, RAG Vault, MCP, connectors, macros, triggers and analytics. */
import type { Budgets, SlotStatus, Tier } from "./types";

export type JobStatus = "running" | "done" | "failed" | "cancelled";

export interface Job<R = unknown> {
  id: string;
  kind: string;
  label: string;
  status: JobStatus;
  started_at: number;
  finished_at: number | null;
  result: R | null;
  error: string | null;
}

export interface OcrStatus {
  backends: { rapidocr: boolean; winrt: boolean };
  formats: string[];
  cloud_vision_slot: string | null;
  local_vision: boolean;
}

export interface OcrSummary {
  pages: number;
  text_layer: number;
  ocr: number;
  vision: number;
  empty: number;
  needs_review: number;
  confidence: number | null;
  chars: number;
}

export interface OcrResult {
  path: string;
  kind: string;
  backend: string | null;
  elapsed_ms: number;
  notes: string[];
  summary: OcrSummary;
  text: string;
  structured?: { format: string; content: string; file?: string };
  searchable?: SearchableResult;
}

export interface SearchableResult {
  file: string;
  pages: number;
  pages_with_new_text: number;
}

export interface BatchResult {
  file: string;
  files: number;
  errors: number;
}

export interface RagSource {
  id: number;
  path: string;
  recursive: boolean;
  watch: boolean;
  exists: boolean;
  documents: number;
  chunks: number;
  needs_review: number;
}

export interface RagOverview {
  sources: RagSource[];
  stats: { docs: number; chunks: number; needs_review: number; fts5: boolean; indexing: unknown };
}

export interface RagHit {
  id: number;
  page: number | null;
  text: string;
  path: string;
  name: string;
  method: string;
  score: number;
  snippet: string;
}

export interface RagAnswer {
  answer: string | null;
  passages: RagHit[];
  note?: string;
  elapsed_ms?: number;
}

export interface McpTool {
  name: string;
  description: string;
  tier: Tier;
}

export interface McpCatalogItem {
  name: string;
  label: string;
  transport: string;
  about: string;
  needs?: string[];
  params?: string[];
  installed: boolean;
  missing: string[];
}

export interface McpServer {
  name: string;
  label: string;
  transport: string;
  command: string | null;
  args: string[];
  url: string | null;
  enabled: boolean;
  approved: boolean;
  running: boolean;
  tools: McpTool[];
}

export interface ConnectorOperation {
  id: string;
  method: string;
  path: string;
  summary?: string;
}

export interface Connector {
  name: string;
  label: string;
  kind: "http" | "script";
  base_url?: string;
  auth?: { type: string; secret?: string; param?: string };
  operations?: ConnectorOperation[];
  command?: string;
  approved: boolean;
}

export interface ConnectorPreset {
  name: string;
  label: string;
  description: string;
  installed: boolean;
  needs: string[];
  missing: string[];
}

export interface MacroStep {
  type: string;
  label?: string;
  [key: string]: unknown;
}

export interface Macro {
  id: string;
  name: string;
  description: string;
  inputs: string[];
  steps: MacroStep[];
  unattended: boolean;
  hotkey_slot: number | null;
  last_run?: { status: string; started_at: number } | null;
}

export interface MacroRun {
  run_id: string;
  status: string;
  log: { step?: number; label?: string; ok?: boolean; ms?: number; error?: string; note?: string }[];
}

export interface Trigger {
  id: number;
  name: string;
  kind: "folder" | "cron";
  spec: { cron?: string; path?: string; recursive?: boolean; patterns?: string[]; events?: string[] };
  action: { macro_id?: string; rag_source_id?: number };
  enabled: boolean;
  next_fire?: string | null;
}

export interface Usage {
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
}

export interface DashboardData {
  days: number;
  totals: Usage & { calls: number };
  today_usd: number;
  by_model: (Usage & { provider: string; model_name: string; role: string; calls: number })[];
  by_tag: { tag: string; cost_usd: number; tokens: number; tasks: number }[];
  slots: (SlotStatus & { period: Usage })[];
  budgets: Partial<Budgets>;
  currency: string;
  usd_to_inr: number;
}

export interface OpenRouterBalance {
  slot: string;
  key: string;
  total_usd?: number;
  used_usd?: number;
  remaining_usd?: number;
  error?: string;
}

export interface BoardData {
  days: number;
  daily: { day: string; cost_usd: number; tokens: number; calls: number }[];
  weekly: { week: string; cost_usd: number; tokens: number }[];
  latency: { provider: string; model_name: string; calls: number; avg_latency_ms: number; tokens_per_sec: number | null }[];
  tasks: { tasks: number; completed: number | null; failed: number | null; cost_usd: number };
  savings: { input_tokens: number; output_tokens: number; calls: number; estimated_usd: number | null; priced_as: string | null };
}

export interface ArenaResult {
  slot: string;
  label: string;
  model?: string;
  ok: boolean;
  text?: string;
  error?: string;
  input_tokens?: number;
  output_tokens?: number;
  cost_usd?: number;
  latency_ms?: number;
  tokens_per_sec?: number | null;
  masked_values?: number;
  score?: number;
}

export interface ArenaRun {
  id: string;
  prompt: string;
  results: ArenaResult[];
  created_at?: number;
}

export type HubMessage =
  | { type: "job.done"; job: Job }
  | { type: "ocr.progress"; stage: string; file: string; page?: number; done?: number; total?: number }
  | { type: "rag.progress"; source_id: number; done: number; total: number; file?: string }
  | { type: "rag.indexed"; source_id: number }
  | { type: "macro.progress"; macro_id: string; run_id: string; step: number; status?: string }
  | { type: "macro.done"; macro_id: string; run_id: string; status: string }
  | { type: "trigger.fired"; trigger_id: number; name: string }
  | { type: "notify"; text: string };
