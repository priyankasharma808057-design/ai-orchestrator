"""Sutra local engine: FastAPI + WebSocket on a dynamic localhost port.

Launched by the Tauri shell (src-tauri/src/sidecar.rs), which passes SUTRA_DATA_DIR (the data folder)
and a per-launch SUTRA_TOKEN in the environment and waits for one handshake line on
stdout:  SUTRA_READY {"port": 51234, "pid": 4242}
On a fatal startup problem it prints  SUTRA_FATAL {"code": ..., "message": ...}  instead.
"""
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
from core.vault import Cipher, Vault, VaultError, default_cipher  # noqa: E402
from db.checkpoint import Checkpoints  # noqa: E402
from db.database import Database  # noqa: E402
from routes import ai as ai_routes, code as code_routes, setup as setup_routes  # noqa: E402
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


class Engine:
    """Everything a request handler needs, created once per launch."""

    def __init__(self, paths: Paths, *, cipher: Cipher | None, approval_timeout: float):
        self.paths = paths
        self.db = Database(paths.db)
        self.hub = EventHub()
        self.approvals = ApprovalBroker(self.hub.broadcast, timeout=approval_timeout)
        self.quarantine = Quarantine(paths.quarantine)
        self.vault = Vault(paths.vault, cipher or default_cipher(paths.data))
        self.report = startup_report(paths)
        self.llm = LlmLifecycle(
            server_path=lambda: bootstrap.llama_server_path(paths),
            model_path=lambda: bootstrap.model_file(paths, self.db.get_setting("llm_url") or bootstrap.DEFAULT_LLM_URL),
            settings=self.db.settings, log_dir=paths.logs, emit=self.hub.broadcast,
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
            worker_rules=lambda project_id: ponytail.worker_rules(self.ponytail_mode(project_id)),
            parallel_runner=self.parallel,
            review_diff=self.review_diff,
        )
        self._install_task: asyncio.Task | None = None
        self._installer: bootstrap.Installer | None = None
        self._replay_task: asyncio.Task | None = None

    async def emit(self, event: dict[str, Any]) -> None:
        await self.hub.broadcast(event)
        if event.get("type") == "task.update" and event.get("status") == "paused" and self.pool.queued():
            self.schedule_replay()

    # --- setup installer ------------------------------------------------------
    def install_running(self) -> bool:
        return self._install_task is not None and not self._install_task.done()

    def start_install(self, ids: list[str]) -> None:
        self._installer = bootstrap.Installer(self.paths, self.db.settings(), self.hub.broadcast)

        async def run() -> None:
            results = await self._installer.run(ids)
            await self.hub.broadcast({"type": "setup.done", "results": results})

        self._install_task = asyncio.create_task(run(), name="setup-install")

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
        row = self.db.add_audit(**entry)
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
            await engine.llm.shutdown()
            await engine.pool.close()
            engine.db.close()

    app = FastAPI(title="Sutra Engine", version=ENGINE_VERSION, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=False,
                       allow_methods=["GET", "POST", "PUT", "DELETE"],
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
    ai_routes.register(api, engine)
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
