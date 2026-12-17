"""Sutra local engine: FastAPI + WebSocket on a dynamic localhost port.

Launched by the Tauri shell (src-tauri/src/sidecar.rs), which passes SUTRA_DATA_DIR (the data folder)
and a per-launch SUTRA_TOKEN in the environment and waits for one handshake line on
stdout:  SUTRA_READY {"port": 51234, "pid": 4242}
On a fatal startup problem it prints  SUTRA_FATAL {"code": ..., "message": ...}  instead.
"""
# Nuitka build options (read by `python -m nuitka engine/main.py`; see scripts/build_engine.ps1).
# nuitka-project: --standalone
# nuitka-project: --output-filename=engine
# nuitka-project: --include-data-files={MAIN_DIRECTORY}/db/schema.sql=db/schema.sql
# nuitka-project: --include-data-dir={MAIN_DIRECTORY}/assets=assets
# nuitka-project: --include-package=core
# nuitka-project: --include-package=routes
# nuitka-project: --include-package=connectors
# nuitka-project: --include-package=tools
# nuitka-project: --include-package=workspace
# nuitka-project: --include-package=db
# nuitka-project: --include-package=uvicorn
# nuitka-project: --include-package=websockets
# nuitka-project: --include-package=rapidocr_onnxruntime
# nuitka-project: --include-package-data=rapidocr_onnxruntime
# nuitka-project: --nofollow-import-to=pytest,_pytest,tests,torch,tensorflow,easyocr,paddle,paddleocr
# nuitka-project: --user-plugin={MAIN_DIRECTORY}/../scripts/nuitka_sutra_plugin.py
# nuitka-project: --assume-yes-for-downloads
# nuitka-project-if: {OS} == "Windows":
#    nuitka-project: --include-package=winrt
#    nuitka-project: --windows-icon-from-ico={MAIN_DIRECTORY}/../src-tauri/icons/icon.ico
#    nuitka-project: --windows-company-name=Sutra
#    nuitka-project: --windows-product-name=Sutra Engine
#    nuitka-project: --windows-file-version=0.1.0
#    nuitka-project: --windows-product-version=0.1.0

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # works under `python -I` and Nuitka

import argparse  # noqa: E402
import asyncio  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import platform  # noqa: E402
import socket  # noqa: E402
import sqlite3  # noqa: E402
import threading  # noqa: E402
import uuid  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from logging.handlers import RotatingFileHandler  # noqa: E402
from typing import Any, Callable, Literal  # noqa: E402

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402
from starlette.middleware.trustedhost import TrustedHostMiddleware  # noqa: E402

from core import auth, bootstrap  # noqa: E402
from core.approvals import ApprovalBroker  # noqa: E402
from core.guide import Guide  # noqa: E402
from core.llm_lifecycle import LlmLifecycle  # noqa: E402
from core.orchestrator import Orchestrator  # noqa: E402
from core.settings_schema import SettingError, validate as validate_settings  # noqa: E402
from core.watchdog import PreferenceTracker, Watchdog  # noqa: E402
from core.worker_pool import WorkerPool  # noqa: E402
from core.config import AlreadyRunning, InstanceLock, Paths, resolve_data_dir, startup_report  # noqa: E402
from core.events import EventHub  # noqa: E402
from core.vault import Cipher, VaultError  # noqa: E402
from db.checkpoint import Checkpoints  # noqa: E402
from db.database import Database  # noqa: E402
from connectors.custom_builder import BuilderError, ConnectorStore, MacroStore, SAFE_METHODS, StepDenied  # noqa: E402
from connectors.mcp_client import McpDenied, McpError, tool_tier  # noqa: E402
from connectors.triggers import TriggerError, TriggerManager  # noqa: E402
from core.analytics import Analytics  # noqa: E402
from core.bridge import Bridge  # noqa: E402
from core.voice import Voice  # noqa: E402
from core.voice_input import WakeError, WakeWord, decode_pcm  # noqa: E402
from core import asset_manager, dependencies  # noqa: E402
from core.asset_manager import AssetManager  # noqa: E402
from core.command_router import CommandRouter  # noqa: E402
from core.contacts import Contacts  # noqa: E402
from core.credstore import open_secret_store  # noqa: E402
from core.dispatcher import GuiderDispatcher  # noqa: E402
from core.governor import Governor  # noqa: E402
from core.memories import Memories  # noqa: E402
from core.task_scheduler import BackgroundLane  # noqa: E402
from core.voice_output import PiperBackend, VoiceOutput  # noqa: E402
from connectors.google import GoogleAccount  # noqa: E402
from connectors.mcp_manager import McpManager  # noqa: E402
from tools.app_resolver import AppResolver  # noqa: E402
from tools.web_search import WebSearch  # noqa: E402
from tools.workspace_tools import WorkspaceTools  # noqa: E402
from routes import ai as ai_routes, aurora as aurora_routes, code as code_routes, desktop as desktop_routes, \
    hub as hub_routes  # noqa: E402
from routes import setup as setup_routes  # noqa: E402
from tools.ocr_pipeline import OcrError, OcrPipeline, OcrUnavailable, image_part  # noqa: E402
from workspace.rag_vault import RagVault, VaultIndexError  # noqa: E402
from workspace import ponytail  # noqa: E402
from workspace.ast_map import RepoMap  # noqa: E402
from workspace.git_worktree import Git  # noqa: E402
from workspace.parallel import ParallelRunner  # noqa: E402
from workspace.sandbox import PermissionDenied, Quarantine, Sandbox, SandboxError, is_within  # noqa: E402

ENGINE_VERSION = "0.2.0"
log = logging.getLogger("engine")


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    root_path: str = Field(min_length=1, max_length=1024)


class PathIn(BaseModel):
    path: str = Field(default=".", max_length=2048)


class WriteIn(BaseModel):
    path: str = Field(min_length=1, max_length=2048)
    content: str = Field(max_length=8 * 1024 * 1024)


class DeleteIn(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=500)
    reason: str = Field(default="deleted from the workspace", max_length=500)


class CommandIn(BaseModel):
    command: str = Field(min_length=1, max_length=32_000)
    timeout: float = Field(default=600.0, gt=0, le=3600)


class SecretIn(BaseModel):
    value: str = Field(min_length=1, max_length=16_384)


class DecisionIn(BaseModel):
    decision: Literal["allow", "deny"]


class RestoreIn(BaseModel):
    indexes: list[int] | None = None


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

class _Snapshots:
    """Orchestrator's version-control hook: git snapshots, unless the person turned them off."""

    def __init__(self, git: Git, enabled: Callable[[], bool]):
        self.git, self.enabled = git, enabled

    async def before_task(self, project_root: str, prompt: str) -> str | None:
        if self.enabled() and self.git.available():
            return await self.git.before_task(project_root, prompt)
        return None

    async def snapshot(self, project_root: str, message: str) -> str | None:
        if self.enabled() and self.git.available():
            return await self.git.snapshot(project_root, message)
        return None


class _CloudVision:
    """Stage 3 OCR through a cloud worker slot that accepts images."""

    def __init__(self, engine: "Engine"):
        self.engine = engine

    def available(self) -> bool:
        return self.engine.vision_slot() is not None

    async def __call__(self, png: bytes, prompt: str) -> str:
        slot = self.engine.vision_slot()
        if slot is None:
            raise OcrUnavailable("No cloud model that reads images is set up")
        result = await self.engine.pool.call(slot, [{"role": "user", "content": [
            {"type": "text", "text": prompt}, image_part(png)]}], role="vision", project_tag="OCR", max_tokens=3000)
        return result.text


class _LocalVision:
    """Stage 3 OCR through a local vision GGUF and its --mmproj projector (fully offline)."""

    def __init__(self, engine: "Engine"):
        self.engine = engine

    def available(self) -> bool:
        mmproj = self.engine._models_file("ocr_vlm_mmproj")
        return bool(self.engine.vlm.available()[0] and mmproj and mmproj.is_file())

    async def __call__(self, png: bytes, prompt: str) -> str:
        part = image_part(png)
        _thinking, answer, usage = await self.engine.vlm.chat_text(
            "You read document images carefully.", [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:{part['mime']};base64,{part['data']}"}}],
            max_tokens=2000, temperature=0.1)
        self.engine.pool.log_local_usage(task_id=None, project_tag="OCR", usage=usage, role="vision",
                                         model="local-vision")
        return answer


class Engine:
    """Everything a request handler needs, created once per launch."""

    def __init__(self, paths: Paths, *, cipher: Cipher | None, approval_timeout: float):
        self.paths = paths
        self.db = Database(paths.db)
        self.hub = EventHub()
        self.approvals = ApprovalBroker(self.hub.broadcast, timeout=approval_timeout)
        self.quarantine = Quarantine(paths.quarantine)
        # Secrets live in Windows Credential Manager (one-time move out of vault.enc); the file vault elsewhere.
        self.vault = open_secret_store(paths.vault, paths.data, cipher=cipher)
        self.report = startup_report(paths)
        self.governor = Governor(self.db.settings)
        bootstrap.migrate_model_names(paths)
        self.llm = LlmLifecycle(
            server_path=lambda: bootstrap.llama_server_path(paths),
            model_path=self.model_path,
            settings=self.db.settings, log_dir=paths.logs, emit=self.hub.broadcast,
            profile=self.governor.profile, label="Sutra AI Core",
        )
        self.watchdog = Watchdog(self.llm)
        self.pool = WorkerPool(self.db, self.vault, emit=self.hub.broadcast)
        self.guide = Guide(self.pool, self.db)
        self.checkpoints = Checkpoints(self.db)
        self.preferences = PreferenceTracker(self.db)
        self.repo_maps = RepoMap()
        self.git = Git(lambda: bootstrap.git_executable(paths), worktree_root=paths.worktrees)
        self.parallel = ParallelRunner(
            self.git, sandbox_at=self.sandbox_at,
            resolver_for=lambda task: self.guide.conflict_resolver(task_id=task["id"], project_tag=task["project_tag"]),
            enabled=lambda: bool(self.db.get_setting("parallel_worktrees")),
        )
        self.orchestrator = Orchestrator(
            db=self.db, pool=self.pool, guide=self.guide, watchdog=self.watchdog, checkpoints=self.checkpoints,
            sandbox_for=self.sandbox, emit=self.emit,
            context=self.repo_maps,
            vcs=_Snapshots(self.git, lambda: bool(self.db.get_setting("git_snapshots"))),
            worker_rules=self._worker_rules,
            parallel_runner=self.parallel,
            review_diff=self.review_diff,
            tools=None,   # set below, once the MCP hub exists
            tools_per_step=lambda: int(self.db.get_setting("mcp_tools_per_step") or 0),
        )
        # Phase 4: Smart OCR, RAG Vault, MCP Hub, custom connectors, macros, triggers, analytics.
        self.vlm = LlmLifecycle(
            server_path=lambda: bootstrap.llama_server_path(paths),
            model_path=lambda: self._models_file("ocr_vlm_model"),
            settings=self.db.settings, log_dir=paths.logs, emit=self.hub.broadcast,
            extra_args=lambda: ["--mmproj", str(self._models_file("ocr_vlm_mmproj") or "")],
            label="local vision model", profile=self.governor.profile,
        )
        self.ocr = OcrPipeline(settings=self.db.settings, llm=self.llm, vision_cloud=_CloudVision(self),
                               vision_local=_LocalVision(self), approve=self._approve_vision, emit=self.hub.broadcast)
        self.rag = RagVault(self.db, self.ocr, settings=self.db.settings, llm=self.llm, emit=self.hub.broadcast,
                            protected=(paths.root,))
        self.google = GoogleAccount(self.vault)
        self.mcp = McpManager(self.db, self.vault, google=self.google, settings=self.db.settings,
                              approve=self.approvals.request, audit=self.audit)
        self.orchestrator.tools = self.mcp
        self.connectors = ConnectorStore(self.db, self.vault, approve=self.approvals.request, audit=self.audit)
        self.macros = MacroStore(paths.macros, self.db, handlers=self._macro_handlers(), approve=self.approvals.request,
                                 emit=self.hub.broadcast, is_risky=self._macro_step_risky)
        self.triggers = TriggerManager(self.db, fire=self._fire_trigger, rag_sources=self.rag.sources,
                                       rag_changed=self.rag.file_changed, emit=self.hub.broadcast)
        self.analytics = Analytics(self.db, self.pool, llm=self.llm, exports_dir=paths.exports,
                                   settings=self.db.settings)
        self.jobs = hub_routes.Jobs(self.hub.broadcast)
        # Phase 5: push-to-talk voice and the browser DevTools bridge.
        self.voice = Voice(binary=lambda: bootstrap.whisper_path(paths), models_dir=paths.models / "whisper",
                           scratch=paths.cache / "voice", settings=self.db.settings,
                           profile_model=self.profile_whisper)
        self.wake = WakeWord(paths.models / "wakeword", settings=self.db.settings,
                             transcribe=self._wake_transcribe, phrase_ready=lambda: bool(self.voice.status()["ready"]))
        self.bridge = Bridge(paths.data / "bridge.key", settings=self.db.settings, emit=self.hub.broadcast,
                             extra_ids=[e.strip() for e in os.environ.get("SUTRA_EXTENSION_IDS", "").split(",")
                                        if e.strip()])
        # Aurora: 3-tier router, Guider dispatcher, background lane, memories, voice replies, assets.
        self.memories = Memories(self.db, local_json=self._memory_json,
                                 local_allowed=lambda: self.governor.local_llm_allowed()[0])
        self.contacts = Contacts(self.db)
        self.apps = AppResolver(paths.cache / "app_index.json")
        self.web_search = WebSearch(secret=self.vault.get, settings=self.db.settings)
        self.dispatcher = GuiderDispatcher(pool=self.pool, guide=self.guide, settings=self.db.settings,
                                           emit=self.hub.broadcast, memory=self.memories.relevant)
        self._voice_ids: set[str] = set()
        self.lane = BackgroundLane(mcp=self.mcp, web_search=self.web_search, emit=self._aurora_emit)
        self.router = CommandRouter(resolver=self.apps, contacts=self.contacts, governor=self.governor, llm=self.llm,
                                    dispatcher=self.dispatcher, emit=self._aurora_emit, tools_for=self.aurora_tools,
                                    web_search=self.web_search, lane=self.lane)
        self.voice_out = VoiceOutput(
            piper=PiperBackend(lambda: asset_manager.piper_path(paths), asset_manager.piper_voices_dir(paths)),
            scratch=paths.cache, settings=self.db.settings, breath_dir=Path(__file__).resolve().parent / "assets" / "breath",
            profile=lambda: self.governor.profile().name, emit=self.hub.broadcast)
        self.assets = AssetManager(paths, self.db.settings, self.governor.profile, self.hub.broadcast)
        self.deps = dependencies.DependencyInstaller(dependencies.Context(
            paths=paths, settings=self.db.settings, set_setting=self._set_validated,
            model_path=self.model_path, whisper_choice=self.assets.whisper_choice,
            piper_path=lambda: asset_manager.piper_path(paths),
            requirements=lambda: self.setup_check(self.db.settings()),
            make_assets=lambda emit, client: AssetManager(paths, self.db.settings, self.governor.profile, emit, client),
            make_system=lambda emit, client: bootstrap.Installer(
                paths, self.db.settings(), emit, client=client, profile_model=self.profile_whisper(),
                llm_default=self.llm_url()),
        ), emit=self.hub.broadcast)
        self._deps_task: asyncio.Task | None = None
        self._assets_task: asyncio.Task | None = None
        self._install_task: asyncio.Task | None = None
        self._installer: bootstrap.Installer | None = None
        self._replay_task: asyncio.Task | None = None

    # --- Aurora / governor helpers ------------------------------------------------
    def llm_url(self) -> str:
        """The chosen model URL, else the built-in Sutra AI Core quant that matches the performance profile."""
        return self.db.get_setting("llm_url") or asset_manager.default_model_url(self.governor.profile().quant)

    def model_path(self) -> Path:
        """Sutra AI Core on disk: a custom model link wins, then the manifest's model, then the built-in file."""
        url = self.llm_url()
        if bootstrap.builtin_quant(url) is None:
            return bootstrap.model_file(self.paths, url)
        return dependencies.installed_llm(self.paths) or bootstrap.model_file(self.paths, url)

    def _set_validated(self, key: str, value: Any) -> None:
        self.db.set_setting(key, validate_settings({key: value})[key])

    def profile_whisper(self) -> str:
        return self.governor.profile().whisper_model

    def setup_check(self, settings: dict[str, Any]) -> list:
        return bootstrap.check(self.paths, settings, profile_model=self.profile_whisper(), llm_default=self.llm_url(),
                               model_path=self.model_path())

    def _worker_rules(self, project_id: str) -> str:
        parts = [ponytail.worker_rules(self.ponytail_mode(project_id)), self.memories.prompt_block("")]
        return "\n\n".join(p for p in parts if p)

    async def _memory_json(self, system: str, user: str) -> dict:
        result, _usage = await self.llm.chat_json(system, user, max_tokens=700)
        return result

    async def _wake_transcribe(self, wav: bytes) -> str:
        return str((await self.voice.transcribe(wav))["text"])

    def aurora_project(self) -> str | None:
        """The project Aurora tasks work in: the one picked in Settings, else the most recently used one."""
        chosen = self.db.get_setting("aurora_project")
        if chosen and self.db.query_one("SELECT id FROM projects WHERE id = ?", (chosen,)):
            return chosen
        row = self.db.query_one(
            "SELECT p.id FROM projects p LEFT JOIN tasks t ON t.project_id = p.id "
            "GROUP BY p.id ORDER BY MAX(COALESCE(t.created_at, p.created_at)) DESC LIMIT 1")
        return row["id"] if row else None

    def aurora_tools(self) -> WorkspaceTools | None:
        pid = self.aurora_project()
        if not pid:
            return None
        try:
            box = self.sandbox(pid)
        except Exception:  # noqa: BLE001 - a moved or deleted project folder means no workspace tools
            return None
        return WorkspaceTools(box, git=self.git, web_search=self.web_search,
                              snapshots=lambda: bool(self.db.get_setting("git_snapshots")))

    def mark_voice(self, ident: str | None) -> None:
        """Remember that a request came in by voice, so its result is spoken back (Voice Reply Mode: Auto)."""
        if ident:
            self._voice_ids.add(ident)
            while len(self._voice_ids) > 64:
                self._voice_ids.pop()

    async def _aurora_emit(self, event: dict[str, Any]) -> None:
        await self.hub.broadcast(event)
        kind = event.get("type")
        if kind == "aurora.result":
            ident, report = event.get("session"), event.get("result") or {}
            outcome = "success" if event.get("state") == "success" else "blocked"
        elif kind == "lane.report":
            ident, report = event.get("job"), event.get("report") or {}
            outcome = "success" if report.get("status") == "done" else "blocked"
        else:
            return
        await self.speak_result(ident, report, outcome)

    async def speak_result(self, ident: str | None, report: dict[str, Any], outcome: str) -> None:
        spoken = str(report.get("spoken_brief") or "").strip()
        via_voice = ident in self._voice_ids
        self._voice_ids.discard(ident or "")
        if not spoken:
            return
        try:
            await self.voice_out.speak(spoken, via_voice=via_voice, outcome=outcome, reply_id=str(ident or ""))
        except Exception:  # noqa: BLE001 - a failed voice reply must never break the result card
            logging.getLogger("engine").exception("Voice reply failed")

    # --- Phase 4 helpers -----------------------------------------------------------
    def _models_file(self, key: str) -> Path | None:
        name = self.db.get_setting(key)
        return self.paths.models / name if name else None

    async def _approve_vision(self, title: str, detail: dict[str, Any]) -> bool:
        return await self.approvals.request(kind="cloud_vision", title=title, detail=detail, tier="yellow")

    def ocr_local_vision_ready(self) -> bool:
        return _LocalVision(self).available()

    def vision_slot(self) -> str | None:
        """The worker slot used for Stage 3 cloud vision: the one chosen in Settings, else the first
        enabled slot on a provider whose models read images (the primary Guide's slot first)."""
        chosen = self.db.get_setting("ocr_vision_slot")
        slots = {s.id: s for s in self.pool.slots() if s.enabled}
        if chosen:
            return chosen if chosen in slots else None
        primary, _secondary = self.guide.guides()
        order = ([primary] if primary else []) + list(slots)
        for sid in order:
            s = slots.get(sid)
            if s and s.provider in ("openai", "anthropic", "gemini", "openrouter"):
                return sid
        return None

    def _macro_step_risky(self, step: dict[str, Any]) -> bool:
        kind = step.get("type")
        if kind in ("command", "task"):
            return True
        if kind == "http":
            try:
                cfg = self.connectors.get(str(step.get("connector")))
            except Exception:  # noqa: BLE001 - unknown connectors fail at run time anyway
                return True
            if cfg["kind"] == "script":
                return True
            op = next((o for o in cfg["operations"] if o["id"] == step.get("operation")), None)
            return op is None or op["method"] not in SAFE_METHODS
        if kind == "mcp":
            try:
                tools = self.mcp.server(str(step.get("server"))).tools
            except Exception:  # noqa: BLE001
                return True
            meta = next((t for t in tools if t["name"] == step.get("tool")), None)
            return meta is None or tool_tier(meta) != "green"
        return False

    def _macro_handlers(self) -> dict[str, Callable[[dict[str, Any], dict[str, Any]], Any]]:
        async def http(step: dict, ctx: dict) -> Any:
            return await self.connectors.call(step["connector"], step.get("operation"), params=step.get("params"),
                                              body=step.get("body"), preapproved=bool(ctx.get("preapproved")))

        async def mcp(step: dict, ctx: dict) -> Any:
            return await self.mcp.call(step["server"], step["tool"], step.get("arguments") or {})

        async def command(step: dict, ctx: dict) -> Any:
            res = await self.sandbox(step["project_id"]).run(
                step["command"], timeout=float(self.db.get_setting("command_timeout") or 600))
            if res.get("exit_code") not in (0, None) or res.get("timed_out"):
                raise RuntimeError(f"exit code {res.get('exit_code')}: {res.get('output', '')[-300:]}")
            return {"exit_code": res["exit_code"], "text": res["output"][-4000:]}

        async def ocr(step: dict, ctx: dict) -> Any:
            out = await self.ocr.run(step["path"], fmt=step.get("format") or None,
                                     interactive=bool(ctx.get("interactive")))
            if step.get("searchable"):
                out["searchable"] = await asyncio.to_thread(self.ocr.make_searchable_pdf, step["path"])
            return {"text": out["text"], "summary": out["summary"], "structured": out.get("structured"),
                    "searchable": out.get("searchable")}

        async def ocr_batch(step: dict, ctx: dict) -> Any:
            return await self.ocr.batch(step["folder"], out_format=step.get("out_format") or "xlsx",
                                        searchable=bool(step.get("searchable")))

        async def searchable_pdf(step: dict, ctx: dict) -> Any:
            return await asyncio.to_thread(self.ocr.make_searchable_pdf, step["path"])

        async def rag_index(step: dict, ctx: dict) -> Any:
            return await self.rag.index_source(int(step["source_id"]))

        async def notify(step: dict, ctx: dict) -> Any:
            await self.hub.broadcast({"type": "notify", "text": str(step.get("text", ""))[:500]})
            return {"text": step.get("text", "")}

        async def task(step: dict, ctx: dict) -> Any:
            return await self.orchestrator.start(project_id=step["project_id"], prompt=step["prompt"],
                                                 project_tag="Macro")

        async def wait(step: dict, ctx: dict) -> Any:
            await asyncio.sleep(max(0.0, min(float(step.get("seconds") or 1), 300.0)))
            return {}

        return {"http": http, "mcp": mcp, "command": command, "ocr": ocr, "ocr_batch": ocr_batch,
                "searchable_pdf": searchable_pdf, "rag_index": rag_index, "notify": notify, "task": task,
                "wait": wait}

    async def _fire_trigger(self, trigger: dict[str, Any], event: dict[str, Any]) -> Any:
        action = trigger["action"]
        if "macro_id" in action:
            result = await self.macros.run(action["macro_id"], trigger=event.get("kind", "trigger"), context=event,
                                           interactive=False)
            if result.status == "failed":
                raise RuntimeError(next((l.get("error") for l in result.log if l.get("error")), "macro failed"))
            return result
        return await self.rag.index_source(int(action["rag_source_id"]))

    async def emit(self, event: dict[str, Any]) -> None:
        await self.hub.broadcast(event)
        if event.get("type") == "task.update" and event.get("status") == "paused" and self.pool.queued():
            self.schedule_replay()

    # --- setup installer ------------------------------------------------------
    def install_running(self) -> bool:
        return self._install_task is not None and not self._install_task.done()

    def start_install(self, ids: list[str]) -> None:
        self._installer = bootstrap.Installer(self.paths, self.db.settings(), self.hub.broadcast,
                                              profile_model=self.profile_whisper(), llm_default=self.llm_url())

        async def run() -> None:
            results = await self._installer.run(ids)
            await self.hub.broadcast({"type": "setup.done", "results": results})

        self._install_task = asyncio.create_task(run(), name="setup-install")

    # --- first-run dependency install (core/dependencies.py) ----------------------
    def deps_running(self) -> bool:
        return self._deps_task is not None and not self._deps_task.done()

    def start_deps(self, repair: bool = False) -> None:
        async def run() -> None:
            result = await self.deps.run(repair=repair)
            if result.get("ok") and not self.db.get_setting("setup_complete"):
                self.db.set_setting("setup_complete", True)
                await self.hub.broadcast({"type": "settings", "settings": self.db.settings()})

        self._deps_task = asyncio.create_task(run(), name="deps-install")

    # --- Setup Wizard asset downloads (core/asset_manager.py) ----------------------
    def assets_running(self) -> bool:
        return self._assets_task is not None and not self._assets_task.done()

    def start_assets(self, ids: list[str] | None) -> None:
        async def run() -> None:
            results = await self.assets.install(ids)
            await self.hub.broadcast({"type": "assets.done", "results": results})

        self._assets_task = asyncio.create_task(run(), name="assets-install")

    def cancel_install(self) -> bool:
        if self._installer is None or not self.install_running():
            return False
        self._installer.cancel.set()
        return True

    # --- offline queue replay ----------------------------------------------------
    def schedule_replay(self) -> None:
        if self._replay_task is None or self._replay_task.done():
            self._replay_task = asyncio.create_task(self._replay(), name="offline-replay")

    async def _replay(self) -> None:
        """Back off (15 s -> 5 min) while providers are unreachable; resume parked tasks once they answer."""
        delay = 15.0
        while self.pool.queued():
            await asyncio.sleep(delay)
            resumed = False
            for item in self.pool.queued():
                try:
                    reachable = await self.pool.probe(item["slot"])
                except KeyError:
                    self.pool.mark_queue(item["id"], status="failed", error="slot removed")
                    continue
                if not reachable:
                    continue
                self.pool.mark_queue(item["id"], status="done")
                if item["task_id"]:
                    task = self.db.query_one("SELECT status FROM tasks WHERE id = ?", (item["task_id"],))
                    if task and task["status"] == "paused":
                        self.checkpoints.set_status(item["task_id"], "running")
                        self.orchestrator.resume(item["task_id"])
                        resumed = True
            delay = 15.0 if resumed else min(delay * 2, 300.0)

    def mark_interrupted_tasks(self) -> int:
        """After a crash or power cut, tasks left mid-flight become 'paused' so the person can resume them."""
        rows = self.checkpoints.unfinished()
        for row in rows:
            self.checkpoints.set_status(row["id"], "paused")
        return len(rows)

    async def audit(self, entry: dict[str, Any]) -> None:
        known = {"project_id", "tier", "action", "target", "decision", "detail"}
        extra = {k: v for k, v in entry.items() if k not in known}
        detail = {**(entry.get("detail") or {}), **extra}
        row = self.db.add_audit(project_id=entry.get("project_id"), tier=entry.get("tier", "yellow"),
                                action=entry.get("action", "unknown"), target=entry.get("target"),
                                decision=entry.get("decision", "auto"), detail=detail)
        await self.hub.broadcast({"type": "audit", "entry": row})

    def project(self, project_id: str) -> dict:
        row = self.db.query_one("SELECT * FROM projects WHERE id = ?", (project_id,))
        if row is None:
            raise HTTPException(404, "Project not found")
        return row

    def ponytail_mode(self, project_id: str) -> str:
        row = self.db.query_one("SELECT ponytail_mode FROM projects WHERE id = ?", (project_id,))
        mode = (row or {}).get("ponytail_mode")
        return ponytail.normalize(mode or self.db.get_setting("ponytail_default"))

    async def review_diff(self, project_id: str, diff: str) -> dict:
        mode = self.ponytail_mode(project_id)
        if not self.db.get_setting("auto_review") and mode != "off":
            mode = "lite"   # notes only, never blocks
        return ponytail.review_diff(diff, mode)

    def sandbox_at(self, project_id: str, folder: Path) -> Sandbox:
        """A sandbox rooted at a parallel worktree inside the data folder."""
        p = self.paths
        return Sandbox(
            folder, quarantine=self.quarantine, approvals=self.approvals,
            ask_before_delete=lambda: bool(self.db.get_setting("ask_before_delete")),
            audit=self.audit,
            protected=[p.bin, p.models, p.quarantine, p.macros, p.logs, p.cache, p.vault, p.db],
            project_id=project_id,
        )

    def sandbox(self, project_id: str) -> Sandbox:
        project = self.project(project_id)
        try:
            return Sandbox(
                project["root_path"],
                quarantine=self.quarantine,
                approvals=self.approvals,
                ask_before_delete=lambda: bool(self.db.get_setting("ask_before_delete")),
                audit=self.audit,
                protected=[self.paths.data, self.paths.bin],
                project_id=project_id,
            )
        except SandboxError as exc:
            raise HTTPException(409, str(exc)) from exc


def create_app(
    paths: Paths,
    *,
    token: str,
    origins: list[str],
    cipher: Cipher | None = None,
    approval_timeout: float = 600.0,
    on_ready: Callable[[], None] | None = None,
) -> FastAPI:
    paths.ensure()
    engine = Engine(paths, cipher=cipher, approval_timeout=approval_timeout)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async def purge_daily() -> None:
            while True:
                removed = await asyncio.to_thread(engine.quarantine.purge_expired)
                if removed:
                    log.info("purged %d expired quarantine entries", len(removed))
                await asyncio.sleep(24 * 3600)

        purger = asyncio.create_task(purge_daily())
        interrupted = engine.mark_interrupted_tasks()
        if interrupted:
            log.info("%d task(s) were interrupted last time and are paused for resume", interrupted)
        if engine.pool.queued():
            engine.schedule_replay()
        engine.triggers.start()
        await engine.bridge.sync()
        if on_ready:
            on_ready()
        try:
            yield
        finally:
            purger.cancel()
            for task_id in list(engine.orchestrator._running):
                engine.orchestrator.cancel(task_id)
            if engine._replay_task:
                engine._replay_task.cancel()
            await engine.jobs.shutdown()
            for job_id in list(engine.lane.tasks):
                engine.lane.cancel(job_id)
            for sid in list(engine.router.tasks):
                engine.router.cancel(sid)
            engine.voice_out.cancel()
            if engine._deps_task:
                engine.deps.cancel.set()
                engine._deps_task.cancel()
            if engine._assets_task:
                engine.assets.cancel.set()
                engine._assets_task.cancel()
            if engine.assets.client is not None:
                await engine.assets.client.aclose()
            await engine.triggers.stop()
            await engine.bridge.stop()
            await engine.mcp.shutdown()
            await engine.llm.shutdown()
            await engine.vlm.shutdown()
            await engine.pool.close()
            engine.db.close()

    app = FastAPI(title="Sutra Engine", version=ENGINE_VERSION, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=False,
                       allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                       allow_headers=[auth.TOKEN_HEADER, "Content-Type"], max_age=600)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(auth.ALLOWED_HOSTS))

    def require_auth(request: Request,
                     x_orchestrator_token: str | None = Header(default=None, alias=auth.TOKEN_HEADER)) -> None:
        if not auth.origin_allowed(request.headers.get("origin"), origins):
            raise HTTPException(403, "Origin not allowed")
        if not auth.token_matches(token, x_orchestrator_token):
            raise HTTPException(401, "Missing or invalid session token")

    @app.exception_handler(PermissionDenied)
    async def _denied(_req: Request, exc: PermissionDenied) -> JSONResponse:
        return JSONResponse({"detail": str(exc), "tier": exc.tier.value, "denied": True}, status_code=403)

    @app.exception_handler(SandboxError)
    async def _bad(_req: Request, exc: SandboxError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(VaultError)
    async def _vault(_req: Request, exc: VaultError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(McpDenied)
    @app.exception_handler(StepDenied)
    async def _p4_denied(_req: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc), "denied": True}, status_code=403)

    @app.exception_handler(OcrError)
    @app.exception_handler(McpError)
    @app.exception_handler(BuilderError)
    @app.exception_handler(TriggerError)
    @app.exception_handler(VaultIndexError)
    async def _p4_bad(_req: Request, exc: Exception) -> JSONResponse:
        status = 503 if isinstance(exc, OcrUnavailable) else 400
        return JSONResponse({"detail": str(exc)}, status_code=status)

    api = APIRouter(prefix="/api", dependencies=[Depends(require_auth)])

    # --- system & settings -------------------------------------------------
    @api.get("/system")
    def system() -> dict:
        return {
            "version": ENGINE_VERSION,
            "platform": platform.platform(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "journal_mode": engine.db.journal_mode,
            "vault_backend": engine.vault.cipher.name,
            "startup": engine.report,
            "ui_clients": engine.hub.client_count,
        }

    @api.get("/settings")
    def get_settings() -> dict:
        return engine.db.settings()

    @api.put("/settings")
    async def put_settings(body: dict[str, Any]) -> dict:
        try:
            clean = validate_settings(body)
        except SettingError as exc:
            raise HTTPException(400, str(exc)) from exc
        for key, value in clean.items():
            engine.db.set_setting(key, value)
        if clean:
            await engine.hub.broadcast({"type": "settings", "settings": engine.db.settings()})
        if any(k.startswith("bridge_") for k in clean):
            await engine.bridge.sync()
        return engine.db.settings()

    # --- projects ----------------------------------------------------------
    @api.get("/projects")
    def list_projects() -> list[dict]:
        return engine.db.query("SELECT * FROM projects ORDER BY created_at DESC")

    @api.post("/projects")
    def add_project(body: ProjectIn) -> dict:
        root = Path(os.path.realpath(os.path.expanduser(body.root_path.strip())))
        if not root.is_dir():
            raise HTTPException(400, f"Folder does not exist: {body.root_path}")
        if is_within(root, paths.data) or is_within(root, paths.bin):
            raise HTTPException(400, "Pick a project folder outside the app's own data folder")
        existing = engine.db.query_one("SELECT * FROM projects WHERE root_path = ?", (str(root),))
        if existing:
            return existing
        project_id = uuid.uuid4().hex
        engine.db.execute("INSERT INTO projects(id, name, root_path) VALUES(?, ?, ?)",
                          (project_id, body.name.strip(), str(root)))
        return engine.project(project_id)

    # --- sandboxed file & terminal tools ------------------------------------
    @api.post("/projects/{project_id}/fs/list")
    async def fs_list(project_id: str, body: PathIn) -> dict:
        return await engine.sandbox(project_id).list_dir(body.path)

    @api.post("/projects/{project_id}/fs/read")
    async def fs_read(project_id: str, body: PathIn) -> dict:
        return await engine.sandbox(project_id).read_text(body.path)

    @api.post("/projects/{project_id}/fs/write")
    async def fs_write(project_id: str, body: WriteIn) -> dict:
        return await engine.sandbox(project_id).write_text(body.path, body.content)

    @api.post("/projects/{project_id}/fs/delete")
    async def fs_delete(project_id: str, body: DeleteIn) -> dict:
        manifest = await engine.sandbox(project_id).delete(body.paths, reason=body.reason)
        await engine.hub.broadcast({"type": "quarantine.changed"})
        return manifest

    @api.post("/projects/{project_id}/terminal/scan")
    def terminal_scan(project_id: str, body: CommandIn) -> dict:
        return engine.sandbox(project_id).scan(body.command).to_dict()

    @api.post("/projects/{project_id}/terminal/run")
    async def terminal_run(project_id: str, body: CommandIn) -> dict:
        return await engine.sandbox(project_id).run(body.command, timeout=body.timeout)

    # --- quarantine ----------------------------------------------------------
    @api.get("/quarantine")
    def quarantine_list() -> list[dict]:
        return engine.quarantine.list()

    @api.post("/quarantine/{entry_id}/restore")
    async def quarantine_restore(entry_id: str, body: RestoreIn | None = None) -> dict:
        restored = engine.quarantine.restore(entry_id, indexes=body.indexes if body else None)
        await engine.audit({"project_id": None, "tier": "yellow", "action": "restore", "target": entry_id,
                            "decision": "allow", "detail": {"restored": restored}})
        await engine.hub.broadcast({"type": "quarantine.changed"})
        return {"id": entry_id, "restored": restored}

    # --- vault (write-only from the UI) -------------------------------------
    @api.get("/vault")
    def vault_list() -> dict:
        return {"backend": engine.vault.cipher.name, "names": engine.vault.names()}

    @api.put("/vault/{name}")
    def vault_set(name: str, body: SecretIn) -> dict:
        engine.vault.set(name, body.value)
        return {"name": name, "stored": True}

    @api.delete("/vault/{name}")
    def vault_delete(name: str) -> dict:
        return {"name": name, "deleted": engine.vault.delete(name)}

    # --- approvals & audit ---------------------------------------------------
    @api.get("/approvals")
    def approvals_pending() -> list[dict]:
        return engine.approvals.pending()

    @api.post("/approvals/{approval_id}")
    def approvals_decide(approval_id: str, body: DecisionIn) -> dict:
        if not engine.approvals.resolve(approval_id, body.decision == "allow"):
            raise HTTPException(404, "No pending approval with that id")
        return {"id": approval_id, "decision": body.decision}

    @api.get("/audit")
    def audit_log(limit: int = 100) -> list[dict]:
        return engine.db.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (max(1, min(limit, 1000)),))

    setup_routes.register(api, engine)
    code_routes.register(api, engine)
    hub_routes.register(api, engine)
    ai_routes.register(api, engine)
    desktop_routes.register(api, engine)
    aurora_routes.register(api, engine)
    app.include_router(api)

    # --- websocket ----------------------------------------------------------
    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        protocols = websocket.scope.get("subprotocols", [])
        if (not auth.origin_allowed(websocket.headers.get("origin"), origins)
                or auth.WS_PROTOCOL not in protocols
                or not auth.token_matches(token, auth.token_from_subprotocols(protocols))):
            await websocket.close(code=4401)
            return
        await websocket.accept(subprotocol=auth.WS_PROTOCOL)
        engine.hub.add(websocket)
        try:
            await websocket.send_json({"type": "hello", "version": ENGINE_VERSION,
                                       "approvals": engine.approvals.pending(),
                                       "settings": engine.db.settings()})
            while True:
                msg = await websocket.receive_json()
                kind = msg.get("type") if isinstance(msg, dict) else None
                if kind == "approval.response":
                    engine.approvals.resolve(str(msg.get("id")), msg.get("decision") == "allow")
                elif kind == "ping":
                    await websocket.send_json({"type": "pong"})
        except (WebSocketDisconnect, ValueError):
            pass
        finally:
            engine.hub.remove(websocket)

    # Wake word: the main window streams 16 kHz mono 16-bit PCM here while "Hey Sutra" is on.
    # Audio stays in memory for the detector's few seconds of context and is never written out.
    @app.websocket("/ws/wake")
    async def ws_wake(websocket: WebSocket) -> None:
        protocols = websocket.scope.get("subprotocols", [])
        if (not auth.origin_allowed(websocket.headers.get("origin"), origins)
                or auth.WS_PROTOCOL not in protocols
                or not auth.token_matches(token, auth.token_from_subprotocols(protocols))):
            await websocket.close(code=4401)
            return
        await websocket.accept(subprotocol=auth.WS_PROTOCOL)
        try:
            detector = engine.wake.detector()
        except WakeError as exc:
            await websocket.send_json({"type": "wake.off", "reason": str(exc)})
            await websocket.close(code=1000)
            return
        except Exception as exc:  # a broken model file must not take the engine down
            log.warning("wake detector failed to start: %s", exc)
            await websocket.send_json({"type": "wake.off", "reason": f"The wake-word model could not start: {exc}"[:300]})
            await websocket.close(code=1000)
            return
        await websocket.send_json({"type": "wake.ready", "engine": detector.name})
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if not data:
                    continue
                try:
                    pcm = decode_pcm(data)
                except WakeError as exc:
                    await websocket.send_json({"type": "wake.error", "reason": str(exc)})
                    continue
                hit = await detector.feed(pcm)
                if hit:
                    await websocket.send_json({"type": "wake", **hit})
                    await engine.hub.broadcast({"type": "wake.detected", "engine": hit["engine"]})
        except (WebSocketDisconnect, RuntimeError):
            pass

    return app


# ---------------------------------------------------------------------------
# Process entry point
# ---------------------------------------------------------------------------

def _emit(kind: str, payload: dict) -> None:
    print(f"{kind} {json.dumps(payload)}", flush=True)


def _configure_logging(paths: Paths) -> None:
    handler = RotatingFileHandler(paths.logs / "engine.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler(sys.stderr)])


def _exit_when_parent_dies() -> None:
    """The shell keeps our stdin open; EOF means it exited (a Job Object also covers crashes on Windows)."""
    def watch() -> None:
        try:
            while sys.stdin.buffer.read(1024):
                pass
        finally:
            os._exit(0)

    threading.Thread(target=watch, name="parent-watch", daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sutra engine")
    parser.add_argument("--port", type=int, default=0, help="0 = let the OS pick a free port (default)")
    args = parser.parse_args(argv)

    paths = Paths(resolve_data_dir())
    report = startup_report(paths)
    if report["fatal"]:
        _emit("SUTRA_FATAL", {"code": "not_writable", "message": report["error"]})
        return 2
    paths.ensure()
    _configure_logging(paths)

    lock = InstanceLock(paths.data / "engine.lock")
    try:
        lock.acquire()
    except AlreadyRunning as exc:
        _emit("SUTRA_FATAL", {"code": "already_running", "message": str(exc)})
        return 3

    token = os.environ.pop("SUTRA_TOKEN", None)
    if not token:
        token = auth.new_token()
        print(f"[dev] no SUTRA_TOKEN given; session token: {token}", file=sys.stderr, flush=True)
    origins = auth.allowed_origins()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", args.port))
    port = sock.getsockname()[1]

    if os.environ.get("SUTRA_PARENT_WATCH") == "stdin":
        _exit_when_parent_dies()

    import uvicorn

    app = create_app(paths, token=token, origins=origins,
                     on_ready=lambda: _emit("SUTRA_READY", {"port": port, "pid": os.getpid()}))
    config = uvicorn.Config(app, log_config=None, access_log=False, ws="websockets-sansio",
                            ws_max_size=1_048_576, lifespan="on")
    try:
        uvicorn.Server(config).run(sockets=[sock])
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
