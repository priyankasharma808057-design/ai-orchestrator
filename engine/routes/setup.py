"""Setup Wizard and local-model endpoints."""
from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from core import bootstrap, dependencies, hardware
from core.llm_lifecycle import LlmUnavailable

if TYPE_CHECKING:
    from main import Engine


class InstallIn(BaseModel):
    ids: list[str] | None = Field(default=None, max_length=10)


class DepsInstallIn(BaseModel):
    repair: bool = False


class InspectIn(BaseModel):
    worker: str = Field(default="manual", max_length=60)
    command: str = Field(default="", max_length=32_000)
    exit_code: int | None = 0
    output: str = Field(default="", max_length=2_000_000)


class DiffIn(BaseModel):
    worker: str = Field(default="manual", max_length=60)
    diff: str = Field(min_length=1, max_length=2_000_000)


def register(api: APIRouter, engine: "Engine") -> None:
    def state() -> dict:
        settings = engine.db.settings()
        reqs = engine.setup_check(settings)
        out = bootstrap.summary(reqs)
        hw = hardware.scan()
        out.update({
            "model_presets": [{"id": k, **v} for k, v in bootstrap.MODEL_PRESETS.items()],
            "recommended_preset": bootstrap.recommended_preset(hw.total_ram_mb / 1024),
            "installing": engine.install_running(),
            "setup_complete": bool(settings.get("setup_complete")),
            "llm_url": settings.get("llm_url"),
            "hardware": hw.to_dict(),
            "platform": "windows" if bootstrap.IS_WINDOWS else "other",
        })
        return out

    @api.get("/setup")
    def setup_state() -> dict:
        return state()

    @api.post("/setup/install")
    async def setup_install(body: InstallIn | None = None) -> dict:
        if engine.install_running():
            raise HTTPException(409, "Setup is already running")
        settings = engine.db.settings()
        reqs = engine.setup_check(settings)
        # Voice input is opt-in: it is only installed when asked for by id.
        wanted = [r.id for r in reqs if r.status in ("missing", "error") and r.id != "voice"]
        if body and body.ids:
            unknown = set(body.ids) - {r.id for r in reqs}
            if unknown:
                raise HTTPException(400, f"Unknown requirement(s): {', '.join(sorted(unknown))}")
            wanted = [i for i in body.ids if i in {r.id for r in reqs}]
        # System runtimes first: llama-server needs the VC++ runtime.
        order = ["vcredist", "webview2", "git", "venv", "llama", "model", "voice"]
        wanted = sorted(wanted, key=lambda i: order.index(i) if i in order else 99)
        engine.start_install(wanted)
        return {"started": wanted}

    @api.post("/setup/cancel")
    def setup_cancel() -> dict:
        return {"cancelled": engine.cancel_install()}

    @api.post("/setup/complete")
    async def setup_complete() -> dict:
        engine.db.set_setting("setup_complete", True)
        await engine.hub.broadcast({"type": "settings", "settings": engine.db.settings()})
        return state()

    # First-run screen and Settings, Dependencies & Storage (core/dependencies.py).
    def deps_status() -> dict:
        out = engine.deps.status()
        out["running"] = engine.deps_running()
        out["setup_complete"] = bool(engine.db.get_setting("setup_complete"))
        return out

    @api.get("/dependencies")
    def deps_get() -> dict:
        return deps_status()

    @api.post("/dependencies/install")
    async def deps_install(body: DepsInstallIn | None = None) -> dict:
        if engine.deps_running() or engine.install_running() or engine.assets_running():
            raise HTTPException(409, "An install is already running")
        engine.start_deps(repair=bool(body and body.repair))
        return {"started": True}

    @api.post("/dependencies/cancel")
    def deps_cancel() -> dict:
        running = engine.deps_running()
        if running:
            engine.deps.cancel.set()
        return {"cancelled": running}

    @api.post("/dependencies/verify")
    async def deps_verify() -> dict:
        if engine.deps_running():
            raise HTTPException(409, "The install is running; check again when it finishes")
        try:
            return await engine.deps.verify()
        except dependencies.DepsError as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.get("/hardware")
    def hw() -> dict:
        info = hardware.scan()
        return {**info.to_dict(), "llm_threads": hardware.thread_cap(info)}

    @api.get("/llm")
    def llm_status() -> dict:
        return engine.llm.status()

    @api.post("/llm/test")
    async def llm_test() -> dict:
        try:
            data, usage = await engine.llm.chat_json(
                "Reply with JSON only.", 'Return {"ok": true}', max_tokens=40)
        except LlmUnavailable as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"reply": data, "usage": usage, "status": engine.llm.status()}

    @api.post("/llm/unload")
    async def llm_unload() -> dict:
        await engine.llm.shutdown()
        return engine.llm.status()

    @api.post("/watchdog/inspect")
    async def watchdog_inspect(body: InspectIn) -> dict:
        return await engine.watchdog.inspect_command(worker=body.worker, command=body.command,
                                                     exit_code=body.exit_code, output=body.output)

    @api.post("/watchdog/diff")
    async def watchdog_diff(body: DiffIn) -> dict:
        return await engine.watchdog.inspect_diff(worker=body.worker, diff=body.diff)

    @api.post("/watchdog/redact")
    def watchdog_redact(body: InspectIn) -> dict:
        r = engine.watchdog.redactor.redact(body.output)
        return {"text": r.text, "kinds": r.kinds, "count": len(r.mapping)}

    @api.get("/watchdog/stats")
    def watchdog_stats() -> dict:
        return dict(engine.watchdog.stats)

