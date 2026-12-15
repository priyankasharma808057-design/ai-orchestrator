"""MCP Hub: a Model Context Protocol client with Dynamic Tool Discovery.

* Servers are registered from a 1-click catalog or by hand. Each runs over stdio
  (newline-delimited JSON-RPC 2.0, the MCP standard) or Streamable HTTP. Stdio
  servers can run inside Docker for isolation.
* Secrets a server needs (tokens, connection strings) come from the encrypted vault
  by name and are passed as environment variables; they are never stored in the DB.
* Starting a server runs a program, so the first start of each server asks the user
  (YELLOW). Tool calls are tiered from the server's own annotations: read-only tools
  run (GREEN), destructive or open-world tools ask first (RED), the rest run and are
  logged (YELLOW).
* Dynamic Tool Discovery: for each worker step only the 2-3 tool schemas that best
  match the step text are sent, never the whole catalog (Context Diet).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from core.watchdog import Redactor
from workspace.rag_vault import bm25_rank, tokens

log = logging.getLogger("engine.mcp")

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "Sutra", "version": "0.1.0"}
REQUEST_TIMEOUT = 60.0
START_TIMEOUT = 45.0
MAX_OUTPUT = 12_000
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
DOCKER_NODE_IMAGE = "node:22-alpine"
HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,60}$")
NAME_SECRET = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
BELOW_NORMAL_PRIORITY_CLASS = 0x4000

SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_servers (
    name TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    transport TEXT NOT NULL,            -- stdio | http
    command TEXT,
    args_json TEXT NOT NULL DEFAULT '[]',
    env_json TEXT NOT NULL DEFAULT '{}', -- ENV_VAR -> vault secret name
    url TEXT,
    header_secret TEXT,                 -- vault secret sent as "Authorization: Bearer ..." (http)
    docker INTEGER NOT NULL DEFAULT 0,
    docker_image TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    approved INTEGER NOT NULL DEFAULT 0, -- the user allowed this exact command once
    tools_json TEXT NOT NULL DEFAULT '[]',
    headers_json TEXT NOT NULL DEFAULT '{}', -- header name -> vault secret name (http, sse)
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""

# 1-click catalog. Each entry names the vault secrets it needs; the user stores them in Settings > Vault.
CATALOG: list[dict[str, Any]] = [
    {"name": "github", "label": "GitHub", "transport": "http", "url": "https://api.githubcopilot.com/mcp/",
     "header_secret": "GITHUB_TOKEN", "needs": ["GITHUB_TOKEN"],
     "about": "Issues, pull requests, code search and repository files through GitHub's official MCP server."},
    {"name": "postgres", "label": "PostgreSQL", "transport": "stdio", "command": "npx",
     "args": ["-y", "@modelcontextprotocol/server-postgres", "${POSTGRES_URL}"], "env": {},
     "needs": ["POSTGRES_URL"], "about": "Read-only SQL queries and schema inspection."},
    {"name": "playwright", "label": "Playwright browser", "transport": "stdio", "command": "npx",
     "args": ["-y", "@playwright/mcp@latest", "--headless"], "env": {}, "needs": [],
     "about": "Open pages, click, fill forms and take snapshots in a local headless browser."},
    {"name": "notion", "label": "Notion", "transport": "stdio", "command": "npx",
     "args": ["-y", "@notionhq/notion-mcp-server"], "env": {"NOTION_TOKEN": "NOTION_TOKEN"}, "needs": ["NOTION_TOKEN"],
     "about": "Search, read and update Notion pages and databases with an integration token."},
    {"name": "filesystem", "label": "Folder access", "transport": "stdio", "command": "npx",
     "args": ["-y", "@modelcontextprotocol/server-filesystem", "${FOLDER}"], "env": {}, "needs": [],
     "params": ["FOLDER"], "about": "Let workers read and write one extra folder you choose."},
]


class McpError(RuntimeError):
    pass


class McpDenied(McpError):
    """The user said no to a RED tool call."""


@dataclass
class ServerConfig:
    name: str
    label: str
    transport: str = "stdio"
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    header_secret: str | None = None
    docker: bool = False
    docker_image: str | None = None
    enabled: bool = True
    approved: bool = False
    tools: list[dict[str, Any]] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "ServerConfig":
        return cls(name=row["name"], label=row["label"], transport=row["transport"], command=row["command"],
                   args=json.loads(row["args_json"] or "[]"), env=json.loads(row["env_json"] or "{}"),
                   url=row["url"], header_secret=row["header_secret"], docker=bool(row["docker"]),
                   docker_image=row["docker_image"], enabled=bool(row["enabled"]), approved=bool(row["approved"]),
                   tools=json.loads(row["tools_json"] or "[]"),
                   headers=json.loads(row.get("headers_json") or "{}"))

    def public(self) -> dict[str, Any]:
        return {"name": self.name, "label": self.label, "transport": self.transport, "command": self.command,
                "args": self.args, "env": self.env, "url": self.url, "header_secret": self.header_secret,
                "docker": self.docker, "docker_image": self.docker_image, "enabled": self.enabled,
                "headers": self.headers,
                "approved": self.approved, "tools": [{"name": t["name"], "description": t.get("description", "")[:300],
                                                      "tier": tool_tier(t)} for t in self.tools]}


def tool_tier(tool: dict[str, Any]) -> str:
    ann = tool.get("annotations") or {}
    if ann.get("destructiveHint") or (ann.get("readOnlyHint") is not True and ann.get("openWorldHint") is True
                                       and ann.get("destructiveHint") is not False):
        return "red"
    if ann.get("readOnlyHint") is True:
        return "green"
    name = tool.get("name", "").lower()
    if re.search(r"(^|_)(delete|drop|remove|destroy|truncate|merge|push|send|pay|transfer)(_|$)", name):
        return "red"
    if re.search(r"(^|_)(get|list|search|read|query|describe|fetch|show|find)(_|$)", name):
        return "green"
    return "yellow"


def validate_config(data: dict[str, Any]) -> ServerConfig:
    name = str(data.get("name", "")).strip().lower()
    if not NAME.match(name):
        raise McpError("Name must be 1-40 lowercase letters, digits, - or _")
    transport = data.get("transport", "stdio")
    if transport not in ("stdio", "http", "sse"):
        raise McpError("transport must be stdio, http (Streamable HTTP) or sse")
    cfg = ServerConfig(name=name, label=str(data.get("label") or name)[:60], transport=transport)
    if transport == "stdio":
        cfg.command = str(data.get("command", "")).strip()
        if not cfg.command or len(cfg.command) > 260:
            raise McpError("A stdio server needs a command, such as npx or uvx")
        args = data.get("args") or []
        if not isinstance(args, list) or not all(isinstance(a, str) and len(a) < 1000 for a in args) or len(args) > 40:
            raise McpError("args must be a list of strings")
        cfg.args = list(args)
        cfg.docker = bool(data.get("docker", False))
        image = str(data.get("docker_image") or "").strip()
        if image and not re.fullmatch(r"[a-z0-9][a-z0-9._/:@-]{0,199}", image):
            raise McpError("docker_image is not a valid image name")
        cfg.docker_image = image or None
    else:
        url = str(data.get("url", "")).strip()
        if not re.match(r"^https?://[^\s]+$", url):
            raise McpError("An http server needs an http(s) URL")
        cfg.url = url
        cfg.header_secret = str(data.get("header_secret") or "").strip() or None
        headers = data.get("headers") or {}
        if not isinstance(headers, dict) or len(headers) > 10 or not all(
                HEADER_NAME.match(k) and isinstance(v, str) and NAME_SECRET.match(v) for k, v in headers.items()):
            raise McpError("headers map an HTTP header name to the name of a stored secret")
        cfg.headers = dict(headers)
    env = data.get("env") or {}
    if not isinstance(env, dict) or not all(ENV_NAME.match(k) and isinstance(v, str) and v for k, v in env.items()):
        raise McpError("env maps UPPER_CASE variables to vault secret names")
    cfg.env = dict(env)
    cfg.enabled = bool(data.get("enabled", True))
    return cfg


# --- transports -------------------------------------------------------------------
class StdioSession:
    def __init__(self, argv: list[str], env: dict[str, str]):
        self.argv, self.env = argv, env
        self.proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None
        self._stderr: asyncio.Task | None = None
        self._next = 0
        self._write_lock = asyncio.Lock()
        self.stderr_tail: list[str] = []

    async def open(self) -> None:
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            import subprocess
            # No console window, and below-normal priority so a busy server never slows the desktop.
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | BELOW_NORMAL_PRIORITY_CLASS
        else:
            kwargs["preexec_fn"] = _lower_priority
        exe = shutil.which(self.argv[0]) or self.argv[0]
        try:
            self.proc = await asyncio.create_subprocess_exec(
                exe, *self.argv[1:], stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=self.env, limit=8 * 1024 * 1024, **kwargs)
        except (FileNotFoundError, PermissionError) as exc:
            raise McpError(f"Cannot start {self.argv[0]}: {exc}. Is it installed and on PATH?") from exc
        self._reader = asyncio.create_task(self._read())
        self._stderr = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            self.stderr_tail = (self.stderr_tail + [line.decode(errors="replace").rstrip()])[-20:]

    async def _read(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and "id" in msg and ("result" in msg or "error" in msg):
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif isinstance(msg, dict) and msg.get("method") == "ping" and "id" in msg:
                    await self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
                elif isinstance(msg, dict) and "id" in msg and "method" in msg:
                    # Server-to-client requests (sampling, elicitation, roots) are not offered.
                    await self._send({"jsonrpc": "2.0", "id": msg["id"],
                                      "error": {"code": -32601, "message": "Not supported by Sutra"}})
        finally:
            err = McpError("The MCP server stopped. " + " | ".join(self.stderr_tail[-3:]))
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    async def _send(self, msg: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin or self.proc.returncode is not None:
            raise McpError("The MCP server is not running")
        async with self._write_lock:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode())
            await self.proc.stdin.drain()

    async def request(self, method: str, params: dict | None = None, timeout: float = REQUEST_TIMEOUT) -> Any:
        self._next += 1
        rid = self._next
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params else {})})
        try:
            msg = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(rid, None)
            raise McpError(f"{method} timed out") from exc
        if "error" in msg:
            raise McpError(f"{method}: {msg['error'].get('message', msg['error'])}")
        return msg.get("result")

    async def notify(self, method: str, params: dict | None = None) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def close(self) -> None:
        if self.proc and self.proc.returncode is None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
                await asyncio.wait_for(self.proc.wait(), 3.0)
            except (asyncio.TimeoutError, OSError):
                self.proc.kill()
                await self.proc.wait()
        for task in (self._reader, self._stderr):
            if task:
                task.cancel()


class HttpSession:
    """Streamable HTTP transport: JSON-RPC POSTs; replies come as JSON or one SSE stream."""

    def __init__(self, url: str, headers: dict[str, str], client_factory: Callable[[], httpx.AsyncClient]):
        self.url, self.headers = url, headers
        self.client = client_factory()
        self.session_id: str | None = None
        self._next = 0

    async def open(self) -> None:
        return None

    async def _post(self, msg: dict[str, Any], timeout: float) -> Any:
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                   "MCP-Protocol-Version": PROTOCOL_VERSION, **self.headers}
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        try:
            resp = await self.client.post(self.url, json=msg, headers=headers, timeout=timeout)
        except httpx.HTTPError as exc:
            raise McpError(f"Cannot reach {self.url}: {exc.__class__.__name__}") from exc
        if resp.status_code in (401, 403):
            raise McpError("The server refused the token. Check the secret in the vault.")
        if resp.status_code >= 400:
            raise McpError(f"HTTP {resp.status_code} from the MCP server")
        if sid := resp.headers.get("mcp-session-id"):
            self.session_id = sid
        if "id" not in msg:
            return None
        if resp.headers.get("content-type", "").startswith("text/event-stream"):
            for block in resp.text.split("\n\n"):
                data = "\n".join(l[5:].strip() for l in block.splitlines() if l.startswith("data:"))
                if not data:
                    continue
                try:
                    reply = json.loads(data)
                except ValueError:
                    continue
                if reply.get("id") == msg["id"]:
                    return reply
            raise McpError("No reply in the server's event stream")
        return resp.json()

    async def request(self, method: str, params: dict | None = None, timeout: float = REQUEST_TIMEOUT) -> Any:
        self._next += 1
        reply = await self._post({"jsonrpc": "2.0", "id": self._next, "method": method,
                                  **({"params": params} if params else {})}, timeout)
        if "error" in reply:
            raise McpError(f"{method}: {reply['error'].get('message', reply['error'])}")
        return reply.get("result")

    async def notify(self, method: str, params: dict | None = None) -> None:
        await self._post({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})}, 15.0)

    @property
    def alive(self) -> bool:
        return not self.client.is_closed

    async def close(self) -> None:
        await self.client.aclose()


def _lower_priority() -> None:  # pragma: no cover - runs in the child process
    try:
        os.nice(5)
    except OSError:
        pass


class SseSession:
    """The older HTTP+SSE transport: a GET event stream announces a POST endpoint; replies arrive on the stream."""

    def __init__(self, url: str, headers: dict[str, str], client_factory: Callable[[], httpx.AsyncClient]):
        self.url, self.headers = url, headers
        self.client = client_factory()
        self.endpoint: str | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._ready: asyncio.Future | None = None
        self._task: asyncio.Task | None = None
        self._next = 0

    async def open(self) -> None:
        self._ready = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._listen())
        try:
            await asyncio.wait_for(asyncio.shield(self._ready), START_TIMEOUT)
        except asyncio.TimeoutError as exc:
            await self.close()
            raise McpError(f"{self.url} did not announce its message endpoint") from exc

    async def _listen(self) -> None:
        try:
            async with self.client.stream("GET", self.url, headers={"Accept": "text/event-stream", **self.headers},
                                          timeout=httpx.Timeout(15.0, read=None)) as resp:
                if resp.status_code in (401, 403):
                    raise McpError("The server refused the token. Check the secret in the vault.")
                if resp.status_code >= 400:
                    raise McpError(f"HTTP {resp.status_code} from the MCP server")
                event, data = "message", []
                async for line in resp.aiter_lines():
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data.append(line[5:].strip())
                    elif not line and data:
                        self._dispatch(event, "\n".join(data))
                        event, data = "message", []
        except (httpx.HTTPError, McpError) as exc:
            err = exc if isinstance(exc, McpError) else McpError(f"Cannot reach {self.url}: {exc.__class__.__name__}")
            if self._ready and not self._ready.done():
                self._ready.set_exception(err)
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    def _dispatch(self, event: str, data: str) -> None:
        if event == "endpoint":
            self.endpoint = urllib.parse.urljoin(self.url, data)
            if self._ready and not self._ready.done():
                self._ready.set_result(True)
            return
        try:
            msg = json.loads(data)
        except ValueError:
            return
        if isinstance(msg, dict) and "id" in msg:
            fut = self._pending.pop(msg["id"], None)
            if fut and not fut.done():
                fut.set_result(msg)

    async def _post(self, msg: dict[str, Any]) -> None:
        if not self.endpoint:
            raise McpError("The MCP server is not connected")
        try:
            resp = await self.client.post(self.endpoint, json=msg, headers=self.headers, timeout=30.0)
        except httpx.HTTPError as exc:
            raise McpError(f"Cannot reach {self.endpoint}: {exc.__class__.__name__}") from exc
        if resp.status_code >= 400:
            raise McpError(f"HTTP {resp.status_code} from the MCP server")

    async def request(self, method: str, params: dict | None = None, timeout: float = REQUEST_TIMEOUT) -> Any:
        self._next += 1
        rid = self._next
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._post({"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params else {})})
        try:
            msg = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(rid, None)
            raise McpError(f"{method} timed out") from exc
        if "error" in msg:
            raise McpError(f"{method}: {msg['error'].get('message', msg['error'])}")
        return msg.get("result")

    async def notify(self, method: str, params: dict | None = None) -> None:
        await self._post({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    @property
    def alive(self) -> bool:
        return self._task is not None and not self._task.done() and not self.client.is_closed

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
        await self.client.aclose()


# --- the hub ----------------------------------------------------------------------
Approve = Callable[..., Awaitable[bool]]
Audit = Callable[[dict[str, Any]], Awaitable[None]]


class McpHub:
    def __init__(self, db, vault, *, approve: Approve | None = None, audit: Audit | None = None,
                 client_factory: Callable[[], httpx.AsyncClient] | None = None, base_env: dict[str, str] | None = None):
        self.db, self.vault = db, vault
        self.approve, self.audit = approve, audit
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=REQUEST_TIMEOUT))
        self._base_env = base_env if base_env is not None else dict(os.environ)
        self._sessions: dict[str, StdioSession | HttpSession | SseSession] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.redactor = Redactor()
        db.executescript(SCHEMA)
        cols = {r["name"] for r in db.query("PRAGMA table_info(mcp_servers)")}
        if "headers_json" not in cols:
            db.execute("ALTER TABLE mcp_servers ADD COLUMN headers_json TEXT NOT NULL DEFAULT '{}'")

    # --- registry -------------------------------------------------------------
    def catalog(self) -> list[dict[str, Any]]:
        installed = {s.name for s in self.servers()}
        stored = set(self.vault.names()) if hasattr(self.vault, "names") else set()
        return [{**c, "installed": c["name"] in installed, "missing": [n for n in c.get("needs", []) if n not in stored]}
                for c in CATALOG]

    def servers(self) -> list[ServerConfig]:
        return [ServerConfig.from_row(r) for r in self.db.query("SELECT * FROM mcp_servers ORDER BY name")]

    def server(self, name: str) -> ServerConfig:
        row = self.db.query_one("SELECT * FROM mcp_servers WHERE name = ?", (name,))
        if row is None:
            raise McpError(f"No MCP server named {name}")
        return ServerConfig.from_row(row)

    def status(self) -> list[dict[str, Any]]:
        return [{**s.public(), "running": bool(self._sessions.get(s.name) and self._sessions[s.name].alive)}
                for s in self.servers()]

    def save(self, data: dict[str, Any]) -> ServerConfig:
        cfg = validate_config(data)
        old = self.db.query_one("SELECT * FROM mcp_servers WHERE name = ?", (cfg.name,))
        same_cmd = old is not None and old["command"] == cfg.command and json.loads(old["args_json"]) == cfg.args \
            and bool(old["docker"]) == cfg.docker and old["url"] == cfg.url
        self.db.execute(
            "INSERT OR REPLACE INTO mcp_servers(name, label, transport, command, args_json, env_json, url, header_secret, "
            "docker, docker_image, enabled, approved, tools_json, headers_json) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (cfg.name, cfg.label, cfg.transport, cfg.command, json.dumps(cfg.args), json.dumps(cfg.env), cfg.url,
             cfg.header_secret, int(cfg.docker), cfg.docker_image, int(cfg.enabled),
             int(bool(old and old["approved"]) and same_cmd), old["tools_json"] if old and same_cmd else "[]",
             json.dumps(cfg.headers)))
        return self.server(cfg.name)

    def install(self, name: str, params: dict[str, str] | None = None) -> ServerConfig:
        entry = next((c for c in CATALOG if c["name"] == name), None)
        if entry is None:
            raise McpError(f"{name} is not in the catalog")
        params = params or {}
        for p in entry.get("params", []):
            if not str(params.get(p, "")).strip():
                raise McpError(f"{entry['label']} needs {p}")
        data = {k: entry[k] for k in ("name", "label", "transport", "command", "url", "header_secret") if k in entry}
        data["args"] = [_fill(a, params) for a in entry.get("args", [])]
        data["env"] = entry.get("env", {})
        return self.save(data)

    async def remove(self, name: str) -> None:
        await self.stop(name)
        self.db.execute("DELETE FROM mcp_servers WHERE name = ?", (name,))

    # --- lifecycle ------------------------------------------------------------
    def _argv(self, cfg: ServerConfig) -> tuple[list[str], dict[str, str]]:
        secrets = {}
        for var, secret in cfg.env.items():
            value = self.vault.get(secret)
            if not value:
                raise McpError(f"{cfg.label} needs the secret {secret}. Add it in Settings > Vault.")
            secrets[var] = value
        args = []
        for a in cfg.args:
            for ref in re.findall(r"\$\{([A-Z_][A-Z0-9_]*)\}", a):
                value = self.vault.get(ref)
                if not value:
                    raise McpError(f"{cfg.label} needs the secret {ref}. Add it in Settings > Vault.")
                a = a.replace("${" + ref + "}", value)
            args.append(a)
        assert cfg.command
        env = {k: v for k, v in self._base_env.items() if not k.startswith("SUTRA_")}
        if cfg.docker:
            argv = ["docker", "run", "-i", "--rm", "--init"]
            for var in secrets:
                argv += ["-e", var]                 # value comes from the docker CLI's environment
            argv += [cfg.docker_image or DOCKER_NODE_IMAGE, cfg.command, *args]
            return argv, {**env, **secrets}
        return [cfg.command, *args], {**env, **secrets}

    async def start(self, name: str) -> StdioSession | HttpSession | SseSession:
        lock = self._locks.setdefault(name, asyncio.Lock())
        async with lock:
            current = self._sessions.get(name)
            if current is not None and current.alive:
                return current
            cfg = self.server(name)
            if not cfg.enabled:
                raise McpError(f"{cfg.label} is turned off")
            if cfg.transport == "stdio":
                argv, env = self._argv(cfg)
                if not cfg.approved:
                    shown = " ".join([cfg.command or "", *cfg.args])
                    ok = self.approve is not None and await self.approve(
                        kind="mcp_start", title=f"Start the MCP server {cfg.label}?",
                        detail={"command": shown, "docker": cfg.docker,
                                "note": "Sutra asks once per server. It runs this program on your PC."}, tier="yellow")
                    if not ok:
                        raise McpError(f"Starting {cfg.label} was not approved")
                    self.db.execute("UPDATE mcp_servers SET approved = 1 WHERE name = ?", (name,))
                session: StdioSession | HttpSession | SseSession = StdioSession(argv, env)
            else:
                headers = {}
                if cfg.header_secret:
                    token = self.vault.get(cfg.header_secret)
                    if not token:
                        raise McpError(f"{cfg.label} needs the secret {cfg.header_secret}. Add it in Settings > Vault.")
                    headers["Authorization"] = f"Bearer {token}"
                for header, secret in cfg.headers.items():
                    value = self.vault.get(secret)
                    if not value:
                        raise McpError(f"{cfg.label} needs the secret {secret}. Add it in Settings > Vault.")
                    headers[header] = value
                session = (SseSession if cfg.transport == "sse" else HttpSession)(
                    cfg.url or "", headers, self._client_factory)
            await session.open()
            try:
                await session.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                                     "clientInfo": CLIENT_INFO}, timeout=START_TIMEOUT)
                await session.notify("notifications/initialized")
                tools = await self._list_tools(session)
            except BaseException:
                await session.close()
                raise
            self.db.execute("UPDATE mcp_servers SET tools_json = ? WHERE name = ?", (json.dumps(tools), name))
            self._sessions[name] = session
            if self.audit:
                await self.audit({"tier": "yellow", "action": "mcp_start", "target": name, "decision": "auto",
                                  "detail": {"tools": len(tools)}})
            return session

    @staticmethod
    async def _list_tools(session: StdioSession | HttpSession | SseSession) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor = None
        for _ in range(20):
            result = await session.request("tools/list", {"cursor": cursor} if cursor else None) or {}
            tools.extend(t for t in result.get("tools", []) if isinstance(t, dict) and t.get("name"))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    async def stop(self, name: str) -> None:
        session = self._sessions.pop(name, None)
        if session is not None:
            await session.close()

    async def shutdown(self) -> None:
        for name in list(self._sessions):
            await self.stop(name)

    async def refresh(self, name: str) -> list[dict[str, Any]]:
        await self.stop(name)
        await self.start(name)
        return self.server(name).public()["tools"]

    # --- discovery & calls ----------------------------------------------------
    def select(self, text: str, k: int = 3) -> list[dict[str, Any]]:
        """Dynamic Tool Discovery: the k tools whose name and description best match `text`."""
        catalog: list[tuple[int, dict[str, Any]]] = []
        for s in self.servers():
            if not s.enabled:
                continue
            for t in s.tools:
                catalog.append((len(catalog), {"server": s.name, **t}))
        if not catalog:
            return []
        docs = [(i, f"{t['server']} {t['name'].replace('_', ' ')} {t.get('description', '')}") for i, t in catalog]
        ranked = bm25_rank(tokens(text), docs)[:k]
        return [{"server": catalog[i][1]["server"], "name": catalog[i][1]["name"],
                 "description": (catalog[i][1].get("description") or "")[:400],
                 "input_schema": catalog[i][1].get("inputSchema") or {"type": "object"},
                 "tier": tool_tier(catalog[i][1])} for i, _ in ranked]

    @staticmethod
    def prompt_block(tools: list[dict[str, Any]]) -> str:
        if not tools:
            return ""
        lines = ["MCP tools you may call with {\"type\": \"mcp\", \"server\", \"tool\", \"arguments\"}:"]
        for t in tools:
            schema = json.dumps(t["input_schema"], separators=(",", ":"))[:1500]
            lines.append(f"- {t['server']}.{t['name']}: {t['description']}\n  arguments schema: {schema}")
        return "\n".join(lines)

    async def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None, *,
                   task_id: str | None = None, project_id: str | None = None, redact: bool = True) -> dict[str, Any]:
        cfg = self.server(server)
        meta = next((t for t in cfg.tools if t["name"] == tool), None)
        session = await self.start(server)
        if meta is None:
            meta = next((t for t in self.server(server).tools if t["name"] == tool), None)
            if meta is None:
                raise McpError(f"{cfg.label} has no tool named {tool}")
        tier = tool_tier(meta)
        args = arguments if isinstance(arguments, dict) else {}
        if tier == "red":
            ok = self.approve is not None and await self.approve(
                kind="mcp_tool", title=f"Run {cfg.label}: {tool}?",
                detail={"arguments": self.redactor.redact(json.dumps(args)[:2000]).text,
                        "why": "This tool can change or delete data outside your PC."},
                tier="red", project_id=project_id)
            if not ok:
                if self.audit:
                    await self.audit({"tier": "red", "action": "mcp", "target": f"{server}.{tool}", "decision": "deny",
                                      "project_id": project_id})
                raise McpDenied(f"The user denied {server}.{tool}")
        started = time.monotonic()
        result = await session.request("tools/call", {"name": tool, "arguments": args}) or {}
        text = _result_text(result)
        if redact:
            text = self.redactor.redact(text).text
        if self.audit:
            await self.audit({"tier": tier, "action": "mcp", "target": f"{server}.{tool}",
                              "decision": "allow" if tier == "red" else "auto", "project_id": project_id,
                              "detail": {"task_id": task_id, "ms": int((time.monotonic() - started) * 1000),
                                         "error": bool(result.get("isError"))}})
        return {"ok": not result.get("isError"), "text": text[:MAX_OUTPUT], "truncated": len(text) > MAX_OUTPUT}


def _fill(arg: str, params: dict[str, str]) -> str:
    for key, value in params.items():
        arg = arg.replace("${" + key + "}", str(value))
    return arg


def _result_text(result: dict[str, Any]) -> str:
    parts = []
    for item in result.get("content") or []:
        if item.get("type") == "text":
            parts.append(item.get("text", ""))
        elif item.get("type") == "resource":
            res = item.get("resource") or {}
            parts.append(res.get("text") or f"[resource {res.get('uri', '')}]")
        else:
            parts.append(f"[{item.get('type', 'content')}]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"])[:MAX_OUTPUT])
    return "\n".join(parts)
