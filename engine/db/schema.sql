PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    root_path TEXT NOT NULL UNIQUE,
    ponytail_mode TEXT DEFAULT 'full', -- lite | full | ultra | off
    learned_rules_json TEXT DEFAULT '[]',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(id),
    project_tag TEXT DEFAULT 'Personal',
    prompt TEXT NOT NULL,
    status TEXT NOT NULL,              -- planning | running | paused | completed | failed
    primary_guide TEXT NOT NULL,
    secondary_guide TEXT,
    total_tokens INTEGER DEFAULT 0,
    total_cost_usd REAL DEFAULT 0.0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS task_checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT REFERENCES tasks(id),
    step_index INTEGER NOT NULL,
    worker_model TEXT NOT NULL,
    worktree_branch TEXT,
    action_type TEXT NOT NULL,         -- read | edit | delete | command | mcp
    watchdog_report_json TEXT,
    git_commit_hash TEXT,
    status TEXT NOT NULL,              -- pending | completed | failed | awaiting_approval
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS api_usage_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT REFERENCES tasks(id),
    project_tag TEXT,
    provider TEXT NOT NULL,
    model_name TEXT NOT NULL,
    role TEXT NOT NULL,                -- guide | watchdog | worker
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    latency_ms INTEGER,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- Phase 1 additions: app settings and the log behind YELLOW "logged auto-run" and RED decisions.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT REFERENCES projects(id),
    tier TEXT NOT NULL,                -- green | yellow | red
    action TEXT NOT NULL,              -- read | write | delete | command | ...
    target TEXT,
    decision TEXT NOT NULL,            -- auto | allow | deny
    detail_json TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_checkpoints_task ON task_checkpoints(task_id, step_index);
CREATE INDEX IF NOT EXISTS idx_usage_task ON api_usage_logs(task_id);
CREATE INDEX IF NOT EXISTS idx_usage_time ON api_usage_logs(timestamp);
CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_log(created_at);
