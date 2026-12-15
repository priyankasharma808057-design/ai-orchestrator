"""Custom connectors and 1-click token-free macros.

Custom connectors
    * "http": a base URL plus a list of operations, built by hand or imported from an
      OpenAPI 3 / Swagger 2 JSON document. Auth secrets come from the vault by name.
    * "script": a local script that reads JSON arguments on stdin and prints its
      result. It runs a program, so its first run asks the user once.
    GET/HEAD operations run and are logged (GREEN). Every other method asks first,
    unless the run was started by the user's own click on a macro they reviewed.

Macros (saved as JSON in the data folder's macros/ directory)
    A macro is a list of steps run in order with no language model involved, so
    they cost no tokens: HTTP calls, MCP tools, project commands (through the
    command scanner and its green/yellow/red tiers), OCR, searchable PDFs, RAG
    indexing and notifications. Values can use templates such as {{trigger.path}},
    {{steps.0.text}}, {{now}} and {{inputs.name}}.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx

from core.watchdog import Redactor

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
SAFE_METHODS = ("GET", "HEAD")
MAX_OPERATIONS = 300
MAX_STEPS = 50
MAX_OUTPUT = 20_000
SCRIPT_TIMEOUT = 120.0
STEP_TYPES = ("http", "mcp", "command", "ocr", "ocr_batch", "searchable_pdf", "rag_index", "notify", "task", "wait")
RISKY_STEPS = {"command", "task"}          # always shown to the user before an interactive run
TEMPLATE = re.compile(r"\{\{\s*([a-zA-Z_][\w.]*)\s*\}\}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS custom_connectors (
    name TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS macro_runs (
    id TEXT PRIMARY KEY,
    macro_id TEXT NOT NULL,
    trigger TEXT NOT NULL,              -- manual | folder | cron | quickbar | explorer
    status TEXT NOT NULL,               -- running | completed | failed | skipped
    started_at REAL NOT NULL,
    finished_at REAL,
    log_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_macro_runs ON macro_runs(macro_id, started_at);
"""


class BuilderError(RuntimeError):
    pass


class StepDenied(BuilderError):
    pass


# --- connectors -------------------------------------------------------------------
def _clean_operation(op: dict[str, Any]) -> dict[str, Any]:
    method = str(op.get("method", "GET")).upper()
    if method not in METHODS:
        raise BuilderError(f"Unsupported HTTP method {method}")
    path = str(op.get("path", "")).strip()
    if not path.startswith("/") or len(path) > 500 or "://" in path:
        raise BuilderError(f"Operation path must start with / ({path!r})")
    op_id = re.sub(r"[^a-zA-Z0-9_]", "_", str(op.get("id") or f"{method.lower()}_{path}")).strip("_")[:80]
    params = []
    for p in op.get("params") or []:
        where = p.get("in", "query")
        if where not in ("path", "query", "header"):
            continue
        params.append({"name": str(p["name"])[:80], "in": where, "required": bool(p.get("required")),
                       "description": str(p.get("description") or "")[:200]})
    return {"id": op_id, "method": method, "path": path, "summary": str(op.get("summary") or "")[:200],
            "params": params, "body": bool(op.get("body"))}


# Ready-made connectors for services that have no good MCP server, installed from the hub in one click.
PRESETS: list[dict[str, Any]] = [
    {"name": "telegram", "label": "Telegram bot", "kind": "http",
     "description": "Send messages from your own Telegram bot and read what it receives.",
     "base_url": "https://api.telegram.org/bot{secret}", "auth": {"type": "path", "secret": "TELEGRAM_BOT_TOKEN"},
     "operations": [
         {"id": "getMe", "method": "GET", "path": "/getMe", "summary": "Check the bot token"},
         {"id": "getUpdates", "method": "GET", "path": "/getUpdates", "summary": "Messages the bot received",
          "params": [{"name": "offset", "in": "query"}, {"name": "limit", "in": "query"}]},
         {"id": "sendMessage", "method": "POST", "path": "/sendMessage", "body": True,
          "summary": "Send a message (body: chat_id, text)"},
     ]},
    {"name": "github", "label": "GitHub", "kind": "http",
     "description": "Read your repositories, issues and pull requests, and open issues, with a GitHub token.",
     "base_url": "https://api.github.com", "auth": {"type": "bearer", "secret": "GITHUB_TOKEN"},
     "headers": {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
     "operations": [
         {"id": "me", "method": "GET", "path": "/user", "summary": "Check the token"},
         {"id": "myRepos", "method": "GET", "path": "/user/repos", "summary": "Your repositories",
          "params": [{"name": "per_page", "in": "query"}, {"name": "sort", "in": "query"}]},
         {"id": "listIssues", "method": "GET", "path": "/repos/{owner}/{repo}/issues",
          "summary": "Open issues and pull requests of a repository",
          "params": [{"name": "owner", "in": "path", "required": True}, {"name": "repo", "in": "path", "required": True},
                     {"name": "state", "in": "query"}]},
         {"id": "listPulls", "method": "GET", "path": "/repos/{owner}/{repo}/pulls", "summary": "Pull requests",
          "params": [{"name": "owner", "in": "path", "required": True}, {"name": "repo", "in": "path", "required": True},
                     {"name": "state", "in": "query"}]},
         {"id": "createIssue", "method": "POST", "path": "/repos/{owner}/{repo}/issues", "body": True,
          "summary": "Open an issue (body: title, body)",
          "params": [{"name": "owner", "in": "path", "required": True}, {"name": "repo", "in": "path", "required": True}]},
     ]},
    {"name": "notion", "label": "Notion", "kind": "http",
     "description": "Search and read the Notion pages you shared with your own integration, and add pages.",
     "base_url": "https://api.notion.com/v1", "auth": {"type": "bearer", "secret": "NOTION_TOKEN"},
     "headers": {"Notion-Version": "2022-06-28"},
     "operations": [
         {"id": "search", "method": "POST", "path": "/search", "body": True,
          "summary": "Search pages and databases (body: query)"},
         {"id": "getPage", "method": "GET", "path": "/pages/{page_id}", "summary": "Read a page's properties",
          "params": [{"name": "page_id", "in": "path", "required": True}]},
         {"id": "getBlocks", "method": "GET", "path": "/blocks/{block_id}/children", "summary": "Read a page's text",
          "params": [{"name": "block_id", "in": "path", "required": True}]},
         {"id": "createPage", "method": "POST", "path": "/pages", "body": True,
          "summary": "Add a page (body: parent, properties, children)"},
     ]},
]

HEADER_NAME = re.compile(r"[A-Za-z0-9-]{1,60}")
BLOCKED_HEADERS = {"authorization", "cookie", "host", "content-length", "proxy-authorization"}


def webhook_connector(name: str, url: str, *, label: str | None = None, method: str = "POST",
                      secret: str | None = None, secret_header: str | None = None) -> dict[str, Any]:
    """A one-operation connector for a custom HTTP webhook (Zapier, Make, n8n, Home Assistant...).

    The address is split into base and path; a key, if the hook needs one, stays in the vault
    and goes out as a bearer token or in the named header.
    """
    m = re.match(r"^(https?://[^/\s?#]+)(/[^\s#]*)?$", url.strip())
    if not m:
        raise BuilderError("Webhook address must be a full http(s) URL")
    if "?" in (m.group(2) or ""):
        raise BuilderError("Put query values in the call, not in the webhook address")
    auth: dict[str, Any] = {"type": "none"}
    if secret:
        auth = {"type": "header", "secret": secret, "param": secret_header} if secret_header else \
            {"type": "bearer", "secret": secret}
    return validate_connector({
        "name": name, "label": label or name, "kind": "http", "base_url": m.group(1), "auth": auth,
        "operations": [{"id": "send", "method": method.upper(), "path": m.group(2) or "/",
                        "body": method.upper() != "GET", "summary": "Call the webhook (body: JSON to send)"}]})


def preset(name: str) -> dict[str, Any]:
    found = next((p for p in PRESETS if p["name"] == name), None)
    if found is None:
        raise BuilderError(f"No ready-made connector named {name}")
    return validate_connector({k: v for k, v in found.items() if k != "description"})


def validate_connector(data: dict[str, Any]) -> dict[str, Any]:
    name = str(data.get("name", "")).strip().lower()
    if not NAME.match(name):
        raise BuilderError("Name must be 1-40 lowercase letters, digits, - or _")
    kind = data.get("kind", "http")
    cfg: dict[str, Any] = {"name": name, "label": str(data.get("label") or name)[:60], "kind": kind}
    if kind == "http":
        base = str(data.get("base_url", "")).strip().rstrip("/")
        if not re.match(r"^https?://[^\s/]+", base):
            raise BuilderError("base_url must be an http(s) address")
        auth = data.get("auth") or {"type": "none"}
        if auth.get("type") not in ("none", "bearer", "header", "query", "path"):
            raise BuilderError("auth type must be none, bearer, header, query or path")
        if auth["type"] == "path" and base.count("{secret}") != 1:
            raise BuilderError("For path auth, put {secret} once in base_url where the key goes")
        if auth["type"] != "path" and "{secret}" in base:
            raise BuilderError("{secret} in base_url needs path auth")
        if auth["type"] != "none" and not str(auth.get("secret") or "").strip():
            raise BuilderError("Name the vault secret that holds the key")
        if auth["type"] in ("header", "query") and not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", str(auth.get("param") or "")):
            raise BuilderError("auth param must be a header or query name")
        ops = data.get("operations") or []
        if not isinstance(ops, list) or len(ops) > MAX_OPERATIONS:
            raise BuilderError(f"operations must be a list of at most {MAX_OPERATIONS}")
        cleaned = [_clean_operation(o) for o in ops]
        if len({o["id"] for o in cleaned}) != len(cleaned):
            raise BuilderError("Operation ids must be unique")
        headers = data.get("headers") or {}
        if not isinstance(headers, dict) or len(headers) > 10:
            raise BuilderError("headers must be an object of at most 10 fixed headers")
        for key, value in headers.items():
            if not HEADER_NAME.fullmatch(str(key)) or str(key).lower() in BLOCKED_HEADERS or not isinstance(value, str) \
                    or len(value) > 200 or "\n" in value:
                raise BuilderError(f"Header {key} can't be set here (keys go in the vault)")
        cfg.update({"base_url": base, "auth": {k: auth.get(k) for k in ("type", "secret", "param") if auth.get(k)},
                    "operations": cleaned})
        if headers:
            cfg["headers"] = {str(k): v for k, v in headers.items()}
    elif kind == "script":
        command = str(data.get("command", "")).strip()
        script = str(data.get("script", "")).strip()
        if command not in ("python", "py", "node", "powershell", "pwsh", "bash"):
            raise BuilderError("command must be python, py, node, powershell, pwsh or bash")
        if not script or not Path(script).is_absolute():
            raise BuilderError("script must be the full path to the script file")
        cfg.update({"command": command, "script": script, "description": str(data.get("description") or "")[:300]})
    else:
        raise BuilderError("kind must be http or script")
    return cfg


def import_openapi(doc: dict[str, Any] | str, *, name: str, label: str | None = None,
                   base_url: str | None = None) -> dict[str, Any]:
    """Build an http connector from an OpenAPI 3 or Swagger 2 document (JSON)."""
    if isinstance(doc, str):
        try:
            doc = json.loads(doc)
        except ValueError as exc:
            raise BuilderError("Paste the OpenAPI document as JSON") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("paths"), dict):
        raise BuilderError("This is not an OpenAPI document (no paths)")
    if base_url is None:
        servers = doc.get("servers") or []
        if servers and isinstance(servers[0], dict) and servers[0].get("url", "").startswith("http"):
            base_url = servers[0]["url"]
        elif doc.get("host"):
            scheme = (doc.get("schemes") or ["https"])[0]
            base_url = f"{scheme}://{doc['host']}{doc.get('basePath', '')}"
    if not base_url:
        raise BuilderError("The document has no server URL; enter the base URL")
    ops: list[dict[str, Any]] = []
    for path, item in doc["paths"].items():
        if not isinstance(item, dict):
            continue
        shared = item.get("parameters") or []
        for method, spec in item.items():
            if method.upper() not in METHODS or not isinstance(spec, dict):
                continue
            params = [p for p in shared + (spec.get("parameters") or []) if isinstance(p, dict) and "name" in p]
            ops.append({"id": spec.get("operationId") or f"{method}_{path}", "method": method.upper(), "path": path,
                        "summary": spec.get("summary") or spec.get("description") or "",
                        "params": params, "body": "requestBody" in spec or any(p.get("in") == "body" for p in params)})
            if len(ops) >= MAX_OPERATIONS:
                break
    auth: dict[str, Any] = {"type": "none"}
    schemes = (doc.get("components") or {}).get("securitySchemes") or doc.get("securityDefinitions") or {}
    for scheme in schemes.values():
        if scheme.get("type") == "http" and scheme.get("scheme") == "bearer":
            auth = {"type": "bearer", "secret": f"{name.upper().replace('-', '_')}_TOKEN"}
            break
        if scheme.get("type") == "apiKey" and scheme.get("in") in ("header", "query"):
            auth = {"type": scheme["in"], "param": scheme.get("name"),
                    "secret": f"{name.upper().replace('-', '_')}_KEY"}
            break
    seen: set[str] = set()
    unique = []
    for op in ops:
        clean = _clean_operation(op)
        if clean["id"] in seen:
            clean["id"] = f"{clean['id']}_{len(seen)}"
        seen.add(clean["id"])
        unique.append(clean)
    return validate_connector({"name": name, "label": label or doc.get("info", {}).get("title") or name,
                               "kind": "http", "base_url": base_url, "auth": auth, "operations": unique})


Approve = Callable[..., Awaitable[bool]]
Audit = Callable[[dict[str, Any]], Awaitable[None]]


class ConnectorStore:
    def __init__(self, db, vault, *, approve: Approve | None = None, audit: Audit | None = None,
                 client_factory: Callable[[], httpx.AsyncClient] | None = None):
        self.db, self.vault, self.approve, self.audit = db, vault, approve, audit
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=60.0, follow_redirects=False))
        self.redactor = Redactor()
        db.executescript(SCHEMA)

    def list(self) -> list[dict[str, Any]]:
        out = []
        for r in self.db.query("SELECT * FROM custom_connectors ORDER BY name"):
            cfg = json.loads(r["config_json"])
            cfg["approved"] = bool(r["approved"])
            out.append(cfg)
        return out

    def get(self, name: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM custom_connectors WHERE name = ?", (name,))
        if row is None:
            raise BuilderError(f"No connector named {name}")
        cfg = json.loads(row["config_json"])
        cfg["approved"] = bool(row["approved"])
        return cfg

    def save(self, data: dict[str, Any]) -> dict[str, Any]:
        cfg = validate_connector(data)
        old = self.db.query_one("SELECT config_json, approved FROM custom_connectors WHERE name = ?", (cfg["name"],))
        keep = bool(old and old["approved"]) and cfg["kind"] == "script" and json.loads(old["config_json"]).get(
            "script") == cfg.get("script") and json.loads(old["config_json"]).get("command") == cfg.get("command")
        self.db.execute("INSERT OR REPLACE INTO custom_connectors(name, config_json, approved) VALUES(?, ?, ?)",
                        (cfg["name"], json.dumps(cfg), int(keep)))
        return self.get(cfg["name"])

    def remove(self, name: str) -> None:
        self.db.execute("DELETE FROM custom_connectors WHERE name = ?", (name,))

    async def call(self, name: str, operation: str | None = None, *, params: dict[str, Any] | None = None,
                   body: Any = None, preapproved: bool = False) -> dict[str, Any]:
        cfg = self.get(name)
        if cfg["kind"] == "script":
            return await self._run_script(cfg, body if body is not None else (params or {}), preapproved=preapproved)
        op = next((o for o in cfg["operations"] if o["id"] == operation), None)
        if op is None:
            raise BuilderError(f"{cfg['label']} has no operation {operation}")
        params = dict(params or {})
        path = op["path"]
        query: dict[str, str] = {}
        headers: dict[str, str] = dict(cfg.get("headers") or {})
        for p in op["params"]:
            value = params.pop(p["name"], None)
            if value is None:
                if p["required"]:
                    raise BuilderError(f"{op['id']} needs {p['name']}")
                continue
            if p["in"] == "path":
                path = path.replace("{" + p["name"] + "}", quote(str(value), safe=""))
            elif p["in"] == "query":
                query[p["name"]] = str(value)
            else:
                headers[p["name"]] = str(value)
        query.update({k: str(v) for k, v in params.items()})   # extra values go in the query string
        if "{" in path:
            raise BuilderError(f"{op['id']} is missing a path value")
        auth = cfg.get("auth") or {}
        if auth.get("type", "none") != "none":
            secret = self.vault.get(auth["secret"])
            if not secret:
                raise BuilderError(f"{cfg['label']} needs the secret {auth['secret']}. Add it in Settings > Vault.")
            if auth["type"] == "bearer":
                headers["Authorization"] = f"Bearer {secret}"
            elif auth["type"] == "header":
                headers[auth["param"]] = secret
            elif auth["type"] == "query":
                query[auth["param"]] = secret
        base_url = cfg["base_url"]
        if auth.get("type") == "path":
            base_url = base_url.replace("{secret}", quote(secret, safe=":"))
        target = f"{cfg['label']} {op['method']} {op['path']}"
        tier = "green" if op["method"] in SAFE_METHODS else ("red" if op["method"] == "DELETE" else "yellow")
        if tier != "green" and not preapproved:
            ok = self.approve is not None and await self.approve(
                kind="connector", title=f"Send {op['method']} {op['path']} to {cfg['label']}?",
                detail={"body": self.redactor.redact(json.dumps(body)[:1500]).text if body is not None else None},
                tier=tier)
            if not ok:
                raise StepDenied(f"The user denied {target}")
        started = time.monotonic()
        async with self._client_factory() as client:
            try:
                resp = await client.request(op["method"], base_url + path, params=query or None,
                                            headers=headers, json=body if op["body"] and body is not None else None)
            except httpx.HTTPError as exc:
                raise BuilderError(f"{target}: {exc.__class__.__name__}") from exc
        text = resp.text
        try:
            data: Any = resp.json()
        except ValueError:
            data = None
        if self.audit:
            await self.audit({"tier": tier, "action": "connector", "target": target,
                              "decision": "allow" if tier != "green" else "auto",
                              "detail": {"status": resp.status_code, "ms": int((time.monotonic() - started) * 1000)}})
        return {"ok": resp.status_code < 400, "status": resp.status_code, "json": data,
                "text": self.redactor.redact(text[:MAX_OUTPUT]).text}

    async def _run_script(self, cfg: dict[str, Any], payload: Any, *, preapproved: bool) -> dict[str, Any]:
        script = Path(cfg["script"])
        if not script.is_file():
            raise BuilderError(f"{script} does not exist")
        if not cfg["approved"]:
            ok = self.approve is not None and await self.approve(
                kind="connector_script", title=f"Run the script connector {cfg['label']}?",
                detail={"command": f"{cfg['command']} {script}", "note": "Sutra asks once per script."}, tier="yellow")
            if not ok:
                raise StepDenied(f"Running {cfg['label']} was not approved")
            self.db.execute("UPDATE custom_connectors SET approved = 1 WHERE name = ?", (cfg["name"],))
        argv = {"python": ["python"], "py": ["py", "-3"], "node": ["node"], "bash": ["bash"],
                "powershell": ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"],
                "pwsh": ["pwsh", "-NoProfile", "-File"]}[cfg["command"]]
        exe = shutil.which(argv[0])
        if exe is None:
            raise BuilderError(f"{argv[0]} is not installed or not on PATH")
        env = {k: v for k, v in os.environ.items() if not k.startswith("SUTRA_")}
        proc = await asyncio.create_subprocess_exec(exe, *argv[1:], str(script), stdin=asyncio.subprocess.PIPE,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                    cwd=str(script.parent), env=env)
        try:
            out, err = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode()), SCRIPT_TIMEOUT)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise BuilderError(f"{cfg['label']} took longer than {int(SCRIPT_TIMEOUT)} s") from exc
        text = out.decode(errors="replace")
        try:
            data: Any = json.loads(text)
        except ValueError:
            data = None
        if self.audit:
            await self.audit({"tier": "yellow", "action": "connector_script", "target": cfg["name"],
                              "decision": "auto", "detail": {"exit_code": proc.returncode}})
        return {"ok": proc.returncode == 0, "status": proc.returncode, "json": data,
                "text": self.redactor.redact(text[:MAX_OUTPUT]).text,
                "stderr": self.redactor.redact(err.decode(errors="replace")[-2000:]).text}


# --- macros -----------------------------------------------------------------------
def render(value: Any, ctx: dict[str, Any]) -> Any:
    """Fill {{a.b.c}} templates from ctx. A string that is exactly one template keeps the value's type."""
    if isinstance(value, dict):
        return {k: render(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [render(v, ctx) for v in value]
    if not isinstance(value, str):
        return value

    def lookup(path: str) -> Any:
        cur: Any = ctx
        for part in path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                cur = cur[int(part)]
            else:
                raise BuilderError(f"Unknown template value {{{{{path}}}}}")
        return cur

    whole = TEMPLATE.fullmatch(value.strip())
    if whole:
        return lookup(whole.group(1))
    return TEMPLATE.sub(lambda m: str(lookup(m.group(1))), value)


def validate_macro(data: dict[str, Any]) -> dict[str, Any]:
    name = str(data.get("name", "")).strip()
    if not name or len(name) > 80:
        raise BuilderError("A macro needs a name (up to 80 characters)")
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps or len(steps) > MAX_STEPS:
        raise BuilderError(f"A macro needs 1 to {MAX_STEPS} steps")
    clean_steps = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("type") not in STEP_TYPES:
            raise BuilderError(f"Step {i + 1} needs a type: {', '.join(STEP_TYPES)}")
        clean_steps.append({k: v for k, v in step.items() if k in (
            "type", "label", "connector", "operation", "params", "body", "server", "tool", "arguments", "project_id",
            "command", "path", "folder", "format", "out_format", "searchable", "source_id", "text", "prompt", "seconds",
            "continue_on_error")})
    macro_id = str(data.get("id") or uuid.uuid4().hex[:12])
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", macro_id):
        raise BuilderError("Invalid macro id")
    inputs = data.get("inputs") or []
    if not isinstance(inputs, list) or not all(isinstance(x, str) and re.fullmatch(r"[a-zA-Z_]\w{0,39}", x)
                                                for x in inputs):
        raise BuilderError("inputs must be a list of simple names")
    return {"id": macro_id, "name": name, "description": str(data.get("description") or "")[:300],
            "inputs": inputs, "steps": clean_steps, "unattended": bool(data.get("unattended", False)),
            "hotkey_slot": data.get("hotkey_slot") if data.get("hotkey_slot") in (None, 1, 2, 3, 4, 5, 6, 7, 8, 9)
            else None}


Handler = Callable[[dict[str, Any], dict[str, Any]], Awaitable[Any]]
Emit = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class RunResult:
    run_id: str
    status: str
    log: list[dict[str, Any]]


class MacroStore:
    def __init__(self, folder: Path, db, *, handlers: dict[str, Handler], approve: Approve | None = None,
                 emit: Emit | None = None, is_risky: Callable[[dict[str, Any]], bool] | None = None):
        self.folder, self.db, self.handlers, self.approve, self.emit = folder, db, handlers, approve, emit
        # A step is risky when it runs a command, starts an AI task, or may change data outside the PC.
        self.is_risky = is_risky or (lambda step: step["type"] in RISKY_STEPS | {"http", "mcp"})
        folder.mkdir(parents=True, exist_ok=True)
        db.executescript(SCHEMA)

    def _file(self, macro_id: str) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", macro_id):
            raise BuilderError("Invalid macro id")
        return self.folder / f"{macro_id}.json"

    def list(self) -> list[dict[str, Any]]:
        out = []
        for f in sorted(self.folder.glob("*.json")):
            try:
                out.append(validate_macro(json.loads(f.read_text(encoding="utf-8"))))
            except (ValueError, BuilderError, OSError):
                continue
        last = {r["macro_id"]: r for r in self.db.query(
            "SELECT macro_id, status, MAX(started_at) AS started_at FROM macro_runs GROUP BY macro_id")}
        for m in out:
            m["last_run"] = last.get(m["id"])
        return sorted(out, key=lambda m: m["name"].lower())

    def get(self, macro_id: str) -> dict[str, Any]:
        f = self._file(macro_id)
        if not f.is_file():
            raise BuilderError("No such macro")
        return validate_macro(json.loads(f.read_text(encoding="utf-8")))

    def save(self, data: dict[str, Any]) -> dict[str, Any]:
        macro = validate_macro(data)
        tmp = self._file(macro["id"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(macro, indent=2), encoding="utf-8")
        os.replace(tmp, self._file(macro["id"]))
        return macro

    def remove(self, macro_id: str) -> None:
        f = self._file(macro_id)
        if f.exists():
            f.unlink()

    def runs(self, macro_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM macro_runs", ()
        if macro_id:
            sql, params = sql + " WHERE macro_id = ?", (macro_id,)
        rows = self.db.query(sql + " ORDER BY started_at DESC LIMIT ?", params + (limit,))
        for r in rows:
            r["log"] = json.loads(r.pop("log_json") or "[]")
        return rows

    async def run(self, macro_id: str, *, trigger: str = "manual", context: dict[str, Any] | None = None,
                  inputs: dict[str, Any] | None = None, interactive: bool = True) -> RunResult:
        macro = self.get(macro_id)
        run_id = uuid.uuid4().hex[:12]
        risky = [s for s in macro["steps"] if self.is_risky(s)]
        log: list[dict[str, Any]] = []
        self.db.execute("INSERT INTO macro_runs(id, macro_id, trigger, status, started_at) VALUES(?, ?, ?, ?, ?)",
                        (run_id, macro_id, trigger, "running", time.time()))

        async def finish(status: str) -> RunResult:
            self.db.execute("UPDATE macro_runs SET status = ?, finished_at = ?, log_json = ? WHERE id = ?",
                            (status, time.time(), json.dumps(log)[:200_000], run_id))
            if self.emit:
                await self.emit({"type": "macro.done", "macro_id": macro_id, "run_id": run_id, "status": status,
                                 "name": macro["name"]})
            return RunResult(run_id, status, log)

        if risky and not interactive and not macro["unattended"]:
            log.append({"note": "Skipped: this macro calls outside services or runs commands, and it is not "
                                "allowed to run unattended. Turn on 'Allow unattended runs' to let triggers run it."})
            return await finish("skipped")
        preapproved = False
        if risky and interactive:
            preview = [s.get("label") or s.get("command") or s.get("prompt") or s["type"] for s in risky][:10]
            if self.approve is None or not await self.approve(
                    kind="macro", title=f"Run the macro {macro['name']}?", detail={"steps": preview}, tier="yellow"):
                log.append({"note": "The user did not approve this run."})
                return await finish("skipped")
            preapproved = True
        ctx: dict[str, Any] = {"trigger": context or {}, "inputs": inputs or {}, "steps": [], "interactive": interactive,
                               "now": time.strftime("%Y-%m-%d %H:%M:%S"), "date": time.strftime("%Y-%m-%d"),
                               "preapproved": preapproved or (not interactive and macro["unattended"])}
        status = "completed"
        for i, step in enumerate(macro["steps"]):
            label = step.get("label") or step["type"]
            if self.emit:
                await self.emit({"type": "macro.progress", "macro_id": macro_id, "run_id": run_id, "step": i,
                                 "total": len(macro["steps"]), "label": label})
            started = time.monotonic()
            try:
                filled = render({k: v for k, v in step.items() if k not in ("type", "label", "continue_on_error")},
                                ctx)
                handler = self.handlers.get(step["type"])
                if handler is None:
                    raise BuilderError(f"{step['type']} steps are not available")
                output = await handler(filled, ctx)
                ctx["steps"].append(output)
                log.append({"step": i, "label": label, "ok": True, "ms": int((time.monotonic() - started) * 1000),
                            "output": _short(output)})
            except Exception as exc:  # noqa: BLE001 - one failed step is reported, then the macro stops or goes on
                ctx["steps"].append({"error": str(exc)})
                log.append({"step": i, "label": label, "ok": False, "error": str(exc)[:500],
                            "ms": int((time.monotonic() - started) * 1000)})
                if not step.get("continue_on_error"):
                    status = "failed"
                    break
        return await finish(status)


def _short(value: Any) -> Any:
    text = json.dumps(value, default=str)
    return value if len(text) <= 2000 else text[:2000] + "..."
