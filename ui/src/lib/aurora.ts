import type { EngineClient } from "./api";

// --- HUD payloads (engine/core/command_router.py) -------------------------------------------
export type AuroraState = "idle" | "listening" | "processing" | "needs_input" | "choose" | "confirm" | "success" | "blocked";

export type AuroraAction =
  | { do: "open"; id: string; label: string; launch: string }
  | { do: "listen" }
  | { do: "keep_listening" }
  | { do: "stop_listening" }
  | { do: "paste"; text: string; delay_ms?: number }
  | { do: "press"; key: "enter" | "escape" };

export interface AuroraChip {
  id: string;
  label: string;
  sub?: string;
  active?: boolean;
}

export interface AuroraPill {
  seconds: number;
  send: string;
  cancel: string;
  preview: string;
}

export interface AuroraPayload {
  session: string | null;
  state: AuroraState;
  title: string;
  tier: number;
  chips: AuroraChip[];
  banner: string | null;
  input: boolean;
  pill: AuroraPill | null;
  listen_ms: number | null;
  actions: AuroraAction[];
  result: Report | { status: string; spoken_brief?: string; job?: string; background?: boolean } | null;
}

// --- hover-board reports (engine/core/hoverboard.py) -----------------------------------------
export type Tone = "success" | "info" | "warning" | "danger";

export interface DiffFile {
  path: string;
  patch: string;
  added: number;
  removed: number;
  cut?: boolean;
  new?: boolean;
}

export type ReportSection =
  | { type: "emails"; items: { id?: string; from: string; subject: string; date: string; preview: string; unread: boolean }[] }
  | { type: "events"; items: { summary?: string; start?: string; end?: string; location?: string }[] }
  | { type: "files"; items: string[] }
  | { type: "diff"; files: DiffFile[]; revert: boolean }
  | { type: "citations"; items: { title: string; url: string; snippet: string }[] }
  | { type: "raw"; text: string };

export interface Report {
  id: string;
  kind: string;
  status: "done" | "partial" | "blocked" | "needs_input";
  badge: { text: string; tone: Tone };
  title: string;
  bullets: string[];
  spoken_brief: string;
  chips: AuroraChip[];
  details: { sections: ReportSection[] };
  created: number;
  job?: string;
}

export function isReport(r: AuroraPayload["result"]): r is Report {
  return !!r && typeof r === "object" && "badge" in r && "bullets" in r;
}

export type AuroraMessage =
  | ({ type: "aurora.result" } & AuroraPayload)
  | { type: "lane.progress"; job: string; message?: string; kind?: string }
  | { type: "lane.report"; job: string; report: Report }
  | { type: "voice.play"; id: string; path: string; duck: boolean; chime: string | null }
  | { type: "assets.progress"; id: string; status: string; message: string; done_mb?: number; total_mb?: number }
  | { type: "assets.done"; results: Record<string, string> };

// --- settings-side records --------------------------------------------------------------------
export interface Memory {
  id: string;
  category: string;
  rule_text: string;
  enabled: boolean;
  source: string;
  updated_at: string;
}

export interface Contact {
  id: string;
  name: string;
  phone: string;
  masked: string;
  email: string;
  note: string;
  source: string;
}

export interface GoogleService {
  service: string;
  label: string;
  connected: boolean;
  client_set: boolean;
  pending: boolean;
  tools: string[];
}

export interface Profile {
  name: "lite" | "balanced" | "performance";
  quant: string;
  ctx_size: number;
  cache_type: string | null;
  gpu_layers: number | null;
  flash_attn: string;
  whisper_model: string;
  unload_seconds: number;
  threads: number;
  reason: string;
}

export interface GovernorStatus {
  profile: Profile;
  automatic: { name: string; reason: string };
  available_ram_mb: number;
  local_llm_allowed: boolean;
  local_llm_reason: string;
  setting: string;
}

export interface PiperVoice {
  lang: "hi" | "en";
  label: string;
  size_mb: number;
  default: boolean;
  installed: boolean;
}

export interface VoiceOutputStatus {
  mode: "auto" | "always" | "chimes";
  piper: string | null;
  backend: "piper" | "winrt" | null;
  voices: Record<string, PiperVoice>;
  selected: { hi: string; en: string };
  profile: string;
}

export interface Asset {
  id: string;
  label: string;
  group: string;
  size_mb: number;
  partial_mb: number;
  installed: boolean;
  required: boolean;
  removable: boolean;
  note: string;
}

export interface AssetsPlan {
  assets: Asset[];
  recommended: string[];
  running: string | null;
  installing: boolean;
  skip_local_llm: boolean;
  download_mb: number;
}

/** Wake word state (engine/core/voice_input.py WakeStatus). */
export interface WakeStatus {
  enabled: boolean;
  engine: "auto" | "custom" | "hey_jarvis" | "phrase";
  /** The detector that runs now, or null when none can. */
  active: "custom" | "hey_jarvis" | "phrase" | null;
  reason: string | null;
  note: string | null;
  custom_present: boolean;
  custom_frames: number | null;
  features_present: boolean;
  jarvis_present: boolean;
  phrase_ready: boolean;
  sensitivity: number;
  folder: string;
}

export interface CachedTool {
  server: string;
  name: string;
  description: string;
  tier: string;
}

export interface LaneJob {
  id: string;
  kind: string;
  state: string;
  started: number;
  report: Report | null;
}

/** Engine calls for the Aurora HUD and its settings. Kept apart from EngineClient so each window loads only what it uses. */
export function auroraApi(c: EngineClient) {
  const r = c.request.bind(c);
  return {
    route: (text: string, session: string | null, via_voice: boolean) =>
      r<AuroraPayload>("POST", "/api/aurora/route", { text, session, via_voice }),
    event: (session: string, kind: "silence" | "pill_done" | "send" | "cancel" | "pick", value = "") =>
      r<AuroraPayload>("POST", "/api/aurora/event", { session, kind, value }),
    cancel: (session: string) => r<AuroraPayload>("POST", "/api/aurora/cancel", { session }),
    open: (id: string) => r<{ opened: string }>("POST", "/api/aurora/open", { id }),
    revert: (reportId: string) => r<{ commit: string; changed: boolean }>("POST", `/api/aurora/revert/${encodeURIComponent(reportId)}`),
    governor: () => r<GovernorStatus>("GET", "/api/governor"),
    apps: () => r<{ apps: number; bytes: number }>("GET", "/api/aurora/apps"),
    rebuildApps: () => r<{ apps: number }>("POST", "/api/aurora/apps/rebuild"),
    laneChip: (chip: string, hinglish = false) => r<{ job: string }>("POST", "/api/lane/chip", { chip, hinglish }),
    laneJobs: () => r<LaneJob[]>("GET", "/api/lane/jobs"),
    voiceOutput: () => r<VoiceOutputStatus>("GET", "/api/voice/output"),
    speak: (text: string) => r<{ spoken: boolean; reason?: string }>("POST", "/api/voice/speak", { text }),
    stopVoice: () => r<{ stopped: boolean }>("POST", "/api/voice/stop"),
    wake: () => r<WakeStatus>("GET", "/api/wake"),
    installWakeModel: (model: string) => r<WakeStatus>("POST", "/api/wake/model", { model }),
    removeWakeModel: () => r<WakeStatus>("DELETE", "/api/wake/model"),
    assets: () => r<AssetsPlan>("GET", "/api/assets"),
    installAssets: (ids?: string[]) => r<{ started: string[] }>("POST", "/api/assets/install", ids ? { ids } : {}),
    cancelAssets: () => r<{ cancelled: boolean }>("POST", "/api/assets/cancel"),
    removeAsset: (id: string) => r<{ freed_mb: number }>("DELETE", `/api/assets/${encodeURIComponent(id)}`),
    memories: () => r<{ text: string; memories: Memory[] }>("GET", "/api/memories"),
    saveMemoryText: (text: string) => r<{ method: string; memories: Memory[] }>("POST", "/api/memories/text", { text }),
    addMemory: (rule_text: string, category = "") => r<Memory>("POST", "/api/memories", { rule_text, category }),
    updateMemory: (id: string, patch: Partial<Pick<Memory, "rule_text" | "category" | "enabled">>) =>
      r<Memory>("PATCH", `/api/memories/${id}`, patch),
    deleteMemory: (id: string) => r<{ deleted: string }>("DELETE", `/api/memories/${id}`),
    contacts: () => r<Contact[]>("GET", "/api/contacts"),
    addContact: (c2: { name: string; phone?: string; email?: string }) => r<Contact>("POST", "/api/contacts", c2),
    importContacts: (text: string) => r<{ imported: number }>("POST", "/api/contacts/import", { text }),
    deleteContact: (id: string) => r<{ deleted: string }>("DELETE", `/api/contacts/${id}`),
    google: () => r<{ configured: boolean; services: GoogleService[] }>("GET", "/api/google"),
    setGoogleClient: (client_id: string, client_secret: string) =>
      r<{ configured: boolean }>("PUT", "/api/google/client", { client_id, client_secret }),
    connectGoogle: (service: string) => r<{ started: string }>("POST", `/api/google/${service}/connect`),
    disconnectGoogle: (service: string) => r<{ disconnected: string }>("POST", `/api/google/${service}/disconnect`),
    importMcp: (text: string) => r<{ imported: { name: string; label: string }[] }>("POST", "/api/mcp/import", { text }),
    discoverMcp: (name: string) => r<{ tools: CachedTool[] }>("POST", `/api/mcp/servers/${encodeURIComponent(name)}/discover`),
    cachedTools: () => r<CachedTool[]>("GET", "/api/mcp/cached"),
    addWebhook: (w: { name: string; url: string; label?: string; method?: string; secret?: string; secret_header?: string }) =>
      r<{ name: string }>("POST", "/api/connectors/webhook", w),
  };
}

export type AuroraApi = ReturnType<typeof auroraApi>;

/** Hinglish or Hindi in Latin or Devanagari script, so chips can ask for replies in the same style. */
export function looksHinglish(text: string): boolean {
  if (/[ऀ-ॿ]/.test(text)) return true;
  return /\b(kya|hai|hain|karo|mein|bhej|do|aaj|kal|wala|nahi|haan|batao|dikhao|mera|meri)\b/i.test(text);
}

/** Colour of the HUD rim for each state (brand: cyan/gold listening, amber/blue processing, #FF6B6B needs input). */
export const STATE_STYLE: Record<AuroraState, { rim: string; glow: string; label: string; chime?: string }> = {
  idle: { rim: "rgba(255,255,255,0.14)", glow: "transparent", label: "Ready" },
  listening: { rim: "#4FD8E8", glow: "rgba(79,216,232,0.28)", label: "Listening", chime: "listen" },
  processing: { rim: "#E2A84B", glow: "rgba(91,141,239,0.24)", label: "Working", chime: "processing" },
  needs_input: { rim: "#FF6B6B", glow: "rgba(255,107,107,0.26)", label: "Needs you", chime: "needs_input" },
  choose: { rim: "#FF6B6B", glow: "rgba(255,107,107,0.22)", label: "Pick one", chime: "needs_input" },
  confirm: { rim: "#FF6B6B", glow: "rgba(255,107,107,0.22)", label: "Confirm" },
  success: { rim: "#34D399", glow: "rgba(52,211,153,0.26)", label: "Done", chime: "success" },
  blocked: { rim: "#DC2643", glow: "rgba(220,38,67,0.30)", label: "Stopped", chime: "blocked" },
};
