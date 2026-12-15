"""Settings > Connectors & MCP: lazy MCP servers, a tool cache, native Google tools and imports.

Lifecycle (nothing runs while Sutra is idle):

* discover  start the server once, read its tool schemas into `mcp_tool_cache`, stop it.
* select    pick the top 3-5 tools for a request from the cache (BM25 over name and
            description); servers are not started for this.
* call      start the server on demand (below-normal priority, no console window), run
            the tool, and let the idle reaper stop it 45 s after its last call.

Safety: read-only tools run on their own. Anything that writes, sends or deletes (every
tool not marked read-only) first shows the light-red Send/Cancel pill on the Aurora HUD
through the approval broker, and runs only on Send. Results are secret-masked before they
can reach a cloud model.

Secrets for servers live only in the vault (Windows Credential Manager). Importing a
Claude-style `{"mcpServers": {...}}` file moves any literal keys it contains into the
vault and stores only their names.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Callable

from connectors.google import GoogleAccount, GoogleError
from connectors.mcp_client import McpDenied, McpError, McpHub, ServerConfig, tool_tier
from workspace.rag_vault import bm25_rank, tokens

log = logging.getLogger("engine.mcp")

CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_tool_cache (
    server TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    schema_json TEXT NOT NULL DEFAULT '{}',
    annotations_json TEXT NOT NULL DEFAULT '{}',
    tier TEXT NOT NULL DEFAULT 'yellow',
    cached_at REAL NOT NULL,
    PRIMARY KEY (server, name)
);
"""
IDLE_SECONDS = 45
REAP_EVERY = 5
GOOGLE = "google"


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "-", text.lower()).strip("-_")[:40]
    return s or "server"


def secret_name(server: str, key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", f"MCP_{server}_{key}".upper())[:64]


class McpManager(McpHub):
    def __init__(self, db, vault, *, google: GoogleAccount | None = None,
                 settings: Callable[[], dict[str, Any]] | None = None, **kw: Any):
        super().__init__(db, vault, **kw)
        db.executescript(CACHE_SCHEMA)
        self.google = google
        self._settings = settings or (lambda: {})
        self._last_used: dict[str, float] = {}
        self._reaper: asyncio.Task | None = None

    # --- cache --------------------------------------------------------------------------
    def _cache(self, server: str, tools: list[dict[str, Any]]) -> None:
        self.db.execute("DELETE FROM mcp_tool_cache WHERE server = ?", (server,))
        now = time.time()
        for t in tools:
            self.db.execute(
                "INSERT OR REPLACE INTO mcp_tool_cache(server, name, description, schema_json, annotations_json, tier, "
                "cached_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (server, t["name"], (t.get("description") or "")[:2000], json.dumps(t.get("inputSchema") or {}),
                 json.dumps(t.get("annotations") or {}), tool_tier(t), now))

    def cached(self, server: str | None = None) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM mcp_tool_cache" + (" WHERE server = ?" if server else "") +
                             " ORDER BY server, name", (server,) if server else ())
        return [{"server": r["server"], "name": r["name"], "description": r["description"],
                 "inputSchema": json.loads(r["schema_json"]), "annotations": json.loads(r["annotations_json"]),
                 "tier": r["tier"], "cached_at": r["cached_at"]} for r in rows]

    async def start(self, name: str):
        session = await super().start(name)
        self._last_used[name] = time.monotonic()
        self._cache(name, self.server(name).tools)
        self._ensure_reaper()
        return session

    async def discover(self, name: str) -> list[dict[str, Any]]:
        """Start, read the tool list into the cache, and stop again."""
        await self.stop(name)
        try:
            await self.start(name)
        finally:
            await self.stop(name)
        return [{"name": t["name"], "description": t["description"][:300], "tier": t["tier"]}
                for t in self.cached(name)]

    async def remove(self, name: str) -> None:
        await super().remove(name)
        self.db.execute("DELETE FROM mcp_tool_cache WHERE server = ?", (name,))

    def status(self) -> list[dict[str, Any]]:
        out = super().status()
        counts = {r["server"]: r["n"] for r in self.db.query(
            "SELECT server, COUNT(*) AS n FROM mcp_tool_cache GROUP BY server")}
        for s in out:
            s["cached_tools"] = counts.get(s["name"], 0)
            s["idle_seconds"] = (int(time.monotonic() - self._last_used[s["name"]])
                                 if s["running"] and s["name"] in self._last_used else None)
        return out

    # --- idle reaper --------------------------------------------------------------------
    def idle_limit(self) -> int:
        try:
            return max(10, int(self._settings().get("mcp_idle_seconds") or IDLE_SECONDS))
        except (TypeError, ValueError):
            return IDLE_SECONDS

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop())

    async def reap(self, now: float | None = None) -> list[str]:
        now = time.monotonic() if now is None else now
        limit = self.idle_limit()
        stopped = []
        for name in list(self._sessions):
            if now - self._last_used.get(name, 0) >= limit:
                await self.stop(name)
                stopped.append(name)
        return stopped

    async def _reap_loop(self) -> None:
        while self._sessions:
            await asyncio.sleep(REAP_EVERY)
            try:
                for name in await self.reap():
                    log.info("Stopped idle MCP server %s", name)
            except Exception:  # noqa: BLE001 - the reaper must keep going
                log.exception("MCP reaper")

    async def shutdown(self) -> None:
        if self._reaper:
            self._reaper.cancel()
        await super().shutdown()

    # --- selection ----------------------------------------------------------------------
    def _all_tools(self) -> list[dict[str, Any]]:
        enabled = {s.name for s in self.servers() if s.enabled}
        tools = [t for t in self.cached() if t["server"] in enabled]
        cached_servers = {t["server"] for t in tools}
        for s in self.servers():                     # servers discovered before the cache existed
            if s.enabled and s.name not in cached_servers:
                tools += [{"server": s.name, **t, "tier": tool_tier(t)} for t in s.tools]
        if self.google is not None and self.google.configured():
            tools += [{"server": GOOGLE, **t, "tier": tool_tier(t)} for t in self.google.tools()]
        return tools

    def select(self, text: str, k: int = 3) -> list[dict[str, Any]]:
        k = max(3, min(k, 5))
        catalog = self._all_tools()
        if not catalog:
            return []
        docs = [(i, f"{t['server']} {t['name'].replace('_', ' ')} {t.get('description', '')}")
                for i, t in enumerate(catalog)]
        ranked = bm25_rank(tokens(text), docs)[:k]
        return [{"server": catalog[i]["server"], "name": catalog[i]["name"],
                 "description": (catalog[i].get("description") or "")[:400],
                 "input_schema": catalog[i].get("inputSchema") or {"type": "object"},
                 "tier": catalog[i]["tier"]} for i, _ in ranked]

    # --- calls --------------------------------------------------------------------------
    async def _confirm_write(self, label: str, tool: str, args: dict[str, Any], tier: str,
                             project_id: str | None) -> None:
        preview = self.redactor.redact(json.dumps(args, ensure_ascii=False)[:2000]).text
        ok = self.approve is not None and await self.approve(
            kind="mcp_tool", title=f"{label}: {tool.replace('_', ' ')}?",
            detail={"arguments": preview, "pill": True,
                    "why": "This changes or sends something outside your PC. Press Send to go ahead."},
            tier="red" if tier == "red" else "yellow", project_id=project_id)
        if not ok:
            if self.audit:
                await self.audit({"tier": tier, "action": "mcp", "target": f"{label}.{tool}", "decision": "deny",
                                  "project_id": project_id})
            raise McpDenied(f"Cancelled {label}: {tool}")

    async def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None, *,
                   task_id: str | None = None, project_id: str | None = None, redact: bool = True) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        if server == GOOGLE:
            if self.google is None:
                raise McpError("Google is not set up")
            meta = next((t for t in self.google.tools() if t["name"] == tool), None)
            if meta is None:
                raise McpError(f"Google tool {tool} is not connected")
            tier = tool_tier(meta)
            if tier != "green":
                await self._confirm_write("Google", tool, args, tier, project_id)
            try:
                result = await self.google.call(tool, args)
            except GoogleError as exc:
                return {"ok": False, "text": str(exc), "truncated": False}
            text = json.dumps(result, ensure_ascii=False)
            if redact:
                text = self.redactor.redact(text).text
            if self.audit:
                await self.audit({"tier": tier, "action": "google", "target": tool,
                                  "decision": "auto" if tier == "green" else "allow", "project_id": project_id})
            return {"ok": True, "text": text[:12000], "truncated": len(text) > 12000, "data": result}
        cfg = self.server(server)
        meta = next((t for t in cfg.tools if t["name"] == tool), None) or \
            next((t for t in self.cached(server) if t["name"] == tool), None)
        if meta is not None and tool_tier(meta) == "yellow":
            await self._confirm_write(cfg.label, tool, args, "yellow", project_id)
        try:
            return await super().call(server, tool, args, task_id=task_id, project_id=project_id, redact=redact)
        finally:
            self._last_used[server] = time.monotonic()

    # --- import -------------------------------------------------------------------------
    def import_json(self, text: str) -> list[ServerConfig]:
        """Imports Claude Desktop / Cursor style {"mcpServers": {...}}. Literal secrets go to the vault."""
        try:
            doc = json.loads(text)
        except ValueError as exc:
            raise McpError("Paste the mcpServers JSON exactly as your other app shows it") from exc
        servers = doc.get("mcpServers") if isinstance(doc, dict) and "mcpServers" in doc else doc
        if not isinstance(servers, dict) or not servers:
            raise McpError("No servers found under mcpServers")
        saved = []
        for raw_name, spec in list(servers.items())[:30]:
            if not isinstance(spec, dict):
                continue
            name = slug(str(raw_name))
            data: dict[str, Any] = {"name": name, "label": str(raw_name)[:60],
                                    "enabled": not spec.get("disabled", False)}
            if spec.get("url"):
                kind = str(spec.get("type") or spec.get("transport") or "").lower()
                data["transport"] = "sse" if kind == "sse" or str(spec["url"]).rstrip("/").endswith("/sse") else "http"
                data["url"] = spec["url"]
                headers = {}
                for header, value in (spec.get("headers") or {}).items():
                    if not isinstance(value, str) or not value:
                        continue
                    secret = secret_name(name, header)
                    self.vault.set(secret, value)
                    headers[header] = secret
                data["headers"] = headers
            else:
                data["transport"] = "stdio"
                data["command"] = spec.get("command", "")
                data["args"] = [str(a) for a in spec.get("args") or []]
                env = {}
                for var, value in (spec.get("env") or {}).items():
                    if not isinstance(value, str) or not value:
                        continue
                    secret = secret_name(name, var)
                    self.vault.set(secret, value)
                    env[var] = secret
                data["env"] = env
            saved.append(self.save(data))
        if not saved:
            raise McpError("None of the servers could be read")
        return saved
