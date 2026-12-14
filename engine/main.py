"""AI Orchestrator local engine: FastAPI + WebSocket on a dynamic localhost port.

Launched by the Tauri shell (src-tauri/src/sidecar.rs), which passes ORCH_APP_ROOT
and a per-launch ORCH_TOKEN in the environment and waits for one handshake line on
stdout:  ORCH_READY {"port": 51234, "pid": 4242}
On a fatal startup problem it prints  ORCH_FATAL {"code": ..., "message": ...}  instead.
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

from core import auth  # noqa: E402
from core.approvals import ApprovalBroker  # noqa: E402
from core.config import AlreadyRunning, InstanceLock, Paths, resolve_app_root, startup_report  # noqa: E402
from core.events import EventHub  # noqa: E402
from core.vault import Cipher, Vault, VaultError, default_cipher  # noqa: E402
from db.database import Database  # noqa: E402
from workspace.sandbox import PermissionDenied, Quarantine, Sandbox, SandboxError, is_within  # noqa: E402

ENGINE_VERSION = "0.1.0"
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


class SettingsIn(BaseModel):
    ask_before_delete: bool | None = None


class SecretIn(BaseModel):
    value: str = Field(min_length=1, max_length=16_384)


class DecisionIn(BaseModel):
    decision: Literal["allow", "deny"]


class RestoreIn(BaseModel):
    indexes: list[int] | None = None


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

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

    async def audit(self, entry: dict[str, Any]) -> None:
        row = self.db.add_audit(**entry)
        await self.hub.broadcast({"type": "audit", "entry": row})

    def project(self, project_id: str) -> dict:
        row = self.db.query_one("SELECT * FROM projects WHERE id = ?", (project_id,))
        if row is None:
            raise HTTPException(404, "Project not found")
        return row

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
        if on_ready:
            on_ready()
        try:
            yield
        finally:
            purger.cancel()
            engine.db.close()

    app = FastAPI(title="AI Orchestrator Engine", version=ENGINE_VERSION, lifespan=lifespan,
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
    async def put_settings(body: SettingsIn) -> dict:
        if body.ask_before_delete is not None:
            engine.db.set_setting("ask_before_delete", body.ask_before_delete)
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
    parser = argparse.ArgumentParser(description="AI Orchestrator engine")
    parser.add_argument("--port", type=int, default=0, help="0 = let the OS pick a free port (default)")
    args = parser.parse_args(argv)

    paths = Paths(resolve_app_root())
    report = startup_report(paths)
    if report["fatal"]:
        _emit("ORCH_FATAL", {"code": "not_writable", "message": report["error"]})
        return 2
    paths.ensure()
    _configure_logging(paths)

    lock = InstanceLock(paths.data / "engine.lock")
    try:
        lock.acquire()
    except AlreadyRunning as exc:
        _emit("ORCH_FATAL", {"code": "already_running", "message": str(exc)})
        return 3

    token = os.environ.pop("ORCH_TOKEN", None)
    if not token:
        token = auth.new_token()
        print(f"[dev] no ORCH_TOKEN given; session token: {token}", file=sys.stderr, flush=True)
    origins = auth.allowed_origins()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", args.port))
    port = sock.getsockname()[1]

    if os.environ.get("ORCH_PARENT_WATCH") == "stdin":
        _exit_when_parent_dies()

    import uvicorn

    app = create_app(paths, token=token, origins=origins,
                     on_ready=lambda: _emit("ORCH_READY", {"port": port, "pid": os.getpid()}))
    config = uvicorn.Config(app, log_config=None, access_log=False, ws="websockets-sansio",
                            ws_max_size=1_048_576, lifespan="on")
    try:
        uvicorn.Server(config).run(sockets=[sock])
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
