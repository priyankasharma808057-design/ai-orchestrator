"""Phase 5 desktop routes: tray status, panic stop, quick bar, voice input, browser bridge."""
from __future__ import annotations

import asyncio
import base64
import binascii
import time
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from core.bridge import Bridge
from core.guide import GuideUnavailable
from core.voice import VoiceError

if TYPE_CHECKING:
    from main import Engine

STARTED = time.time()
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".pdf"}


class QuickIn(BaseModel):
    text: str = Field(default="", max_length=8000)
    mode: Literal["ask", "task", "read"] = "ask"
    project_id: str | None = Field(default=None, max_length=64)
    image_path: str | None = Field(default=None, max_length=4096)
    capture_id: str | None = Field(default=None, max_length=32)


class VoiceIn(BaseModel):
    audio: str = Field(min_length=10, max_length=6_000_000)   # base64 WAV, 16 kHz mono
    language: str | None = Field(default=None, max_length=8)


def register(api: APIRouter, engine: "Engine") -> None:
    # --- tray mini-dashboard ------------------------------------------------------
    @api.get("/status")
    def status() -> dict:
        running = []
        for task_id in list(engine.orchestrator._running):
            if not engine.orchestrator.is_running(task_id):
                continue
            try:
                task = engine.checkpoints.task(task_id)
            except KeyError:
                continue
            steps = engine.checkpoints.steps(task_id)
            live = [s for s in steps if s["status"] == "running"]
            running.append({"id": task_id, "prompt": task["prompt"][:160], "status": task["status"],
                            "project_id": task["project_id"], "cost_usd": task["total_cost_usd"],
                            "steps_done": sum(1 for s in steps if s["status"] == "completed"), "steps": len(steps),
                            "workers": sorted({s["worker_slot"] for s in live if s.get("worker_slot")}),
                            "current": live[0]["title"] if live else None})
        slots = []
        for s in engine.pool.slot_status():
            keys = s.get("keys", [])
            if not s.get("enabled"):
                health = "off"
            elif keys and all(k.get("rejected") or not k.get("stored") for k in keys):
                health = "down"
            elif any(k.get("cooling_for", 0) > 0 for k in keys):
                health = "cooling"
            elif s.get("budget_usd") is not None and s.get("spent_usd", 0) >= s["budget_usd"]:
                health = "capped"
            else:
                health = "ok"
            slots.append({"id": s["id"], "label": s["label"], "model": s["model"], "health": health,
                          "spent_usd": s.get("spent_usd", 0), "budget_usd": s.get("budget_usd")})
        budgets = engine.db.get_setting("budgets") or {}
        return {"engine": "ok", "uptime_s": int(time.time() - STARTED), "tasks": running, "slots": slots,
                "jobs": [j for j in engine.jobs.list() if j["status"] == "running"][:10],
                "approvals": len(engine.approvals.pending()), "paused": bool(budgets.get("paused")),
                "llm": {"running": engine.llm.running, "available": engine.llm.available()[0]},
                "voice": engine.voice.status()["ready"], "bridge": engine.bridge.running()}

    @api.post("/panic")
    async def panic() -> dict:
        """Stops everything at once: tasks, background jobs, pending approvals, tool servers and local
        models, and pauses all cloud spending until it is resumed on the Dashboard."""
        tasks = [t for t in list(engine.orchestrator._running) if engine.orchestrator.cancel(t)]
        jobs = [j["id"] for j in engine.jobs.list() if j["status"] == "running"]
        for job_id in jobs:
            engine.jobs.cancel(job_id)
        denied = 0
        for a in engine.approvals.pending():
            denied += bool(engine.approvals.resolve(a["id"], False))
        budgets = {"total_usd": None, "tags": {}, **(engine.db.get_setting("budgets") or {}), "paused": True}
        engine.db.set_setting("budgets", budgets)
        await engine.hub.broadcast({"type": "budgets", "budgets": budgets})
        await asyncio.gather(engine.mcp.shutdown(), engine.llm.shutdown(), engine.vlm.shutdown(),
                             return_exceptions=True)
        result = {"tasks": len(tasks), "jobs": len(jobs), "approvals_denied": denied, "spending_paused": True}
        await engine.audit({"tier": "red", "action": "panic_stop", "detail": result, "title": "Panic stop"})
        await engine.hub.broadcast({"type": "panic", **result})
        return result

    # --- quick bar ------------------------------------------------------------------
    @api.post("/quick")
    async def quick(body: QuickIn) -> dict:
        context = ""
        if body.capture_id:
            try:
                context = Bridge.as_context(engine.bridge.get(body.capture_id))
            except KeyError as exc:
                raise HTTPException(404, "That browser capture is gone. Send it again from the extension.") from exc
        read_text = ""
        if body.image_path:
            path = Path(body.image_path)
            if not path.is_absolute() or not path.is_file() or path.suffix.lower() not in IMAGE_TYPES:
                raise HTTPException(400, "Pick an image or PDF by its full path")
            out = await engine.ocr.run(str(path), offline=True, escalate=False)
            read_text = (out.get("text") or "").strip()
        if body.mode == "read":
            if not body.image_path:
                raise HTTPException(400, "Capture a screen region or pick an image first")
            return {"mode": "read", "text": read_text}

        prompt = body.text.strip()
        if not prompt and not read_text:
            raise HTTPException(400, "Type or say something first")
        parts = [p for p in (context, f"Text read from the captured screen region:\n{read_text}" if read_text else "",
                             prompt) if p]
        full = "\n\n".join(parts)

        if body.mode == "task":
            if not body.project_id:
                raise HTTPException(400, "Open a project in the Playground first, then start a task from here")
            engine.project(body.project_id)
            try:
                task = await engine.orchestrator.start(project_id=body.project_id, prompt=full)
            except GuideUnavailable as exc:
                raise HTTPException(409, str(exc)) from exc
            return {"mode": "task", "task": task}

        slot = engine.db.get_setting("quick_slot") or ""
        if not slot:
            primary, secondary = engine.guide.guides()
            slot = primary or secondary or "local"
        system = ("You are Sutra's quick bar. Answer in a few short sentences or a short list. "
                  "If code is needed, give only the snippet.")
        result = await engine.analytics._run_one(slot, full, system, 700)
        if not result.get("ok"):
            raise HTTPException(502, result.get("error") or "The model did not answer")
        return {"mode": "ask", "slot": result["slot"], "label": result["label"], "text": result["text"],
                "cost_usd": result.get("cost_usd", 0), "masked_values": result.get("masked_values", 0)}

    # --- voice ----------------------------------------------------------------------
    @api.get("/voice")
    def voice_status() -> dict:
        return engine.voice.status()

    @api.post("/voice/transcribe")
    async def voice_transcribe(body: VoiceIn) -> dict:
        try:
            wav = base64.b64decode(body.audio, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(400, "The recording was not sent as base64") from exc
        try:
            return await engine.voice.transcribe(wav, language=body.language)
        except VoiceError as exc:
            raise HTTPException(400, str(exc)) from exc

    # --- browser bridge -----------------------------------------------------------------
    @api.get("/bridge")
    def bridge_status() -> dict:
        return engine.bridge.status()

    @api.post("/bridge/key")
    def bridge_rotate() -> dict:
        engine.bridge.rotate_key()
        return engine.bridge.status()

    @api.get("/bridge/captures")
    def bridge_captures() -> list[dict]:
        return engine.bridge.list()

    @api.delete("/bridge/captures")
    def bridge_clear() -> dict:
        engine.bridge.captures.clear()
        return {"cleared": True}

    @api.get("/bridge/captures/{capture_id}/context")
    def bridge_context(capture_id: str) -> dict:
        try:
            return {"text": Bridge.as_context(engine.bridge.get(capture_id))}
        except KeyError as exc:
            raise HTTPException(404, "No such capture") from exc
