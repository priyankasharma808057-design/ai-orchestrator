export type Tier = "green" | "yellow" | "red";

export type EngineInfo =
  | { status: "starting" }
  | { status: "ready"; port: number; token: string; app_root: string; warnings: string[] }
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
}

export interface SystemInfo {
  version: string;
  platform: string;
  python: string;
  journal_mode: string;
  vault_backend: string;
  startup: { app_root: string; warnings: { code: string; message: string }[] };
}

export type ServerMessage =
  | { type: "hello"; version: string; approvals: Approval[]; settings: Settings }
  | { type: "approval.request"; approval: Approval }
  | { type: "approval.resolved"; id: string; decision: "allow" | "deny" | "timeout" }
  | { type: "audit"; entry: AuditEntry }
  | { type: "settings"; settings: Settings }
  | { type: "quarantine.changed" }
  | { type: "pong" };
