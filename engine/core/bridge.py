"""Browser DevTools bridge: the Sutra extension sends the element you picked, its computed
CSS and recent console errors (network logs only when you opt in) to the engine.

It listens on its own fixed localhost port (the main engine port changes every launch),
only while turned on in Settings. Every request must come from the Sutra extension's
origin and carry the pairing key shown in Settings. Captured text is scrubbed of secrets
and personal numbers before it is stored, so nothing unredacted can reach a cloud model.
"""
from __future__ import annotations

import asyncio
import collections
import hmac
import logging
import re
import secrets
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from core.watchdog import Redactor

log = logging.getLogger("engine.bridge")

# The extension's manifest carries a public key, so its id is the same on every computer.
EXTENSION_ID = "bdhefkhmdmkckabdfckhdiholhlddikd"
KEY_HEADER = "X-Sutra-Bridge-Key"
MAX_CAPTURES = 20
MAX_HTML = 20_000
MAX_CSS_PROPS = 120
MAX_CONSOLE = 30
MAX_NETWORK = 60

# Computed style properties worth sending: layout, box, type and colour; the rest is noise.
CSS_KEEP = re.compile(
    r"^(display|position|top|right|bottom|left|z-index|float|clear|box-sizing|width|height|min-|max-|margin|padding|"
    r"border(?!-image)|outline|overflow|flex|grid|gap|row-gap|column-gap|align|justify|place|order|"
    r"font|line-height|letter-spacing|text-|white-space|word-|color|background-color|background-image|opacity|"
    r"visibility|transform|transition|animation|cursor|pointer-events|box-shadow|filter|backdrop-filter|content|"
    r"list-style|vertical-align|object-fit|aspect-ratio|inset)"
)
_NETWORK_DROP = re.compile(r"(?i)(authorization|cookie|token|session|password|secret|api[-_]?key)=([^&\s]+)")


class ConsoleEntry(BaseModel):
    level: str = Field(default="error", max_length=16)
    text: str = Field(max_length=4000)
    source: str | None = Field(default=None, max_length=500)
    count: int = Field(default=1, ge=1, le=100_000)


class NetworkEntry(BaseModel):
    method: str = Field(max_length=12)
    url: str = Field(max_length=2000)
    status: int = Field(ge=0, le=999)
    ms: float | None = Field(default=None, ge=0)
    type: str | None = Field(default=None, max_length=40)
    size: int | None = Field(default=None, ge=0)


class ElementIn(BaseModel):
    selector: str = Field(default="", max_length=1000)
    outer_html: str = Field(default="", max_length=200_000)
    css: dict[str, str] = Field(default_factory=dict)


class CaptureIn(BaseModel):
    page_url: str = Field(max_length=2000)
    title: str = Field(default="", max_length=500)
    note: str = Field(default="", max_length=2000)
    element: ElementIn | None = None
    console: list[ConsoleEntry] = Field(default_factory=list, max_length=200)
    network: list[NetworkEntry] = Field(default_factory=list, max_length=500)


def scrub_url(url: str) -> str:
    return _NETWORK_DROP.sub(lambda m: f"{m.group(1)}=[REDACTED]", url)


class Bridge:
    def __init__(self, key_file: Path, *, settings: Callable[[], dict[str, Any]],
                 emit: Callable[[dict[str, Any]], Awaitable[None]], extra_ids: list[str] | None = None):
        self.key_file = key_file
        self._settings = settings
        self._emit = emit
        self.extension_ids = [EXTENSION_ID, *[i for i in (extra_ids or []) if i.isalnum()]]
        self.captures: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_CAPTURES)
        self.redactor = Redactor()
        self._server: Any = None
        self._task: asyncio.Task | None = None
        self.error: str | None = None
        self.port: int | None = None

    # --- pairing key ---------------------------------------------------------------
    def key(self) -> str:
        try:
            value = self.key_file.read_text(encoding="utf-8").strip()
            if len(value) >= 24:
                return value
        except OSError:
            pass
        return self.rotate_key()

    def rotate_key(self) -> str:
        value = "sutra-" + secrets.token_urlsafe(24)
        self.key_file.parent.mkdir(parents=True, exist_ok=True)
        self.key_file.write_text(value, encoding="utf-8")
        return value

    def origins(self) -> list[str]:
        return [f"chrome-extension://{i}" for i in self.extension_ids]

    # --- captures ------------------------------------------------------------------
    def accept(self, body: CaptureIn) -> dict[str, Any]:
        masked = 0

        def clean(text: str) -> str:
            nonlocal masked
            red = self.redactor.redact(text)
            masked += len(red.mapping)
            return red.text

        element = None
        if body.element:
            css = {k: v[:300] for k, v in body.element.css.items() if CSS_KEEP.match(k)}
            element = {"selector": clean(body.element.selector),
                       "outer_html": clean(body.element.outer_html[:MAX_HTML]),
                       "truncated": len(body.element.outer_html) > MAX_HTML,
                       "css": dict(list(css.items())[:MAX_CSS_PROPS])}
        console = [{**c.model_dump(), "text": clean(c.text)}
                   for c in body.console if c.level in ("error", "warn", "warning", "exception")][-MAX_CONSOLE:]
        network: list[dict[str, Any]] = []
        if self._settings().get("bridge_network_logs"):
            network = [{**n.model_dump(), "url": clean(scrub_url(n.url))} for n in body.network][-MAX_NETWORK:]
        capture = {"id": uuid.uuid4().hex[:10], "at": time.time(), "page_url": clean(scrub_url(body.page_url)),
                   "title": clean(body.title), "note": clean(body.note), "element": element,
                   "console": console, "network": network, "network_dropped": bool(body.network) and not network,
                   "masked_values": masked}
        self.captures.appendleft(capture)
        return capture

    def list(self) -> list[dict[str, Any]]:
        return list(self.captures)

    def get(self, capture_id: str) -> dict[str, Any]:
        for c in self.captures:
            if c["id"] == capture_id:
                return c
        raise KeyError(capture_id)

    @staticmethod
    def as_context(c: dict[str, Any]) -> str:
        """Plain-text block that is put in front of a task prompt when the person attaches it."""
        parts = [f"Browser context from {c['page_url']}" + (f" ({c['title']})" if c["title"] else "")]
        if c.get("note"):
            parts.append(f"Note: {c['note']}")
        el = c.get("element")
        if el:
            parts.append(f"Selected element {el['selector']}:\n{el['outer_html']}")
            if el["css"]:
                parts.append("Computed CSS:\n" + "\n".join(f"  {k}: {v}" for k, v in el["css"].items()))
        if c.get("console"):
            parts.append("Console errors:\n" + "\n".join(
                f"  [{e['level']}] {e['text']}" + (f" ({e['source']})" if e.get("source") else "")
                + (f" x{e['count']}" if e.get("count", 1) > 1 else "") for e in c["console"]))
        if c.get("network"):
            parts.append("Network:\n" + "\n".join(f"  {n['method']} {n['status']} {n['url']}" for n in c["network"]))
        return "\n\n".join(parts)

    # --- the listener ----------------------------------------------------------------
    def app(self) -> FastAPI:
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        app.add_middleware(CORSMiddleware, allow_origins=self.origins(), allow_credentials=False,
                           allow_methods=["GET", "POST"], allow_headers=[KEY_HEADER, "Content-Type"], max_age=600)

        def check(request: Request, key: str | None) -> None:
            if request.headers.get("origin") not in self.origins():
                raise HTTPException(403, "Only the Sutra browser extension can use this port")
            if not key or not hmac.compare_digest(key.encode(), self.key().encode()):
                raise HTTPException(401, "Wrong pairing key. Copy it from Sutra, Settings, Browser bridge.")

        @app.get("/ping")
        def ping(request: Request, key: str | None = Header(default=None, alias=KEY_HEADER)) -> dict:
            check(request, key)
            return {"app": "sutra", "ok": True, "network_logs": bool(self._settings().get("bridge_network_logs"))}

        @app.post("/devtools")
        async def devtools(body: CaptureIn, request: Request,
                           key: str | None = Header(default=None, alias=KEY_HEADER)) -> dict:
            check(request, key)
            capture = self.accept(body)
            await self._emit({"type": "bridge.capture", "capture": capture})
            return {"ok": True, "id": capture["id"], "masked_values": capture["masked_values"],
                    "network_kept": len(capture["network"])}

        return app

    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running():
            return
        import uvicorn

        port = int(self._settings().get("bridge_port") or 47821)

        class _Quiet(uvicorn.Server):
            def capture_signals(self):  # the main engine server owns Ctrl+C handling
                import contextlib
                return contextlib.nullcontext()

        config = uvicorn.Config(self.app(), host="127.0.0.1", port=port, log_config=None, access_log=False,
                                lifespan="off")
        self._server = _Quiet(config)
        self.error = None
        self.port = port

        async def serve() -> None:
            try:
                await self._server.serve()
            except (OSError, SystemExit) as exc:
                self.error = f"Port {port} is in use. Pick another bridge port in Settings."
                log.warning("bridge could not listen on %s: %s", port, exc)

        self._task = asyncio.create_task(serve(), name="devtools-bridge")
        await asyncio.sleep(0.05)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=3)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        self._task = None
        self._server = None
        self.port = None

    async def sync(self) -> None:
        """Start or stop the listener to match Settings."""
        want = bool(self._settings().get("bridge_enabled"))
        port = int(self._settings().get("bridge_port") or 47821)
        if want and self.running() and self.port != port:
            await self.stop()
        if want and not self.running():
            await self.start()
        elif not want and self.running():
            await self.stop()

    def status(self) -> dict[str, Any]:
        return {"enabled": bool(self._settings().get("bridge_enabled")), "running": self.running(),
                "port": self.port or int(self._settings().get("bridge_port") or 47821), "error": self.error,
                "key": self.key(), "extension_id": EXTENSION_ID,
                "network_logs": bool(self._settings().get("bridge_network_logs")), "captures": len(self.captures)}
