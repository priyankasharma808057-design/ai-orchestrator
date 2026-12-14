"""Phase 4 endpoints: Smart OCR and searchable PDFs, the RAG Vault, the MCP Hub, custom connectors,
1-click macros, folder/cron triggers, the token dashboard, The Board and the Model Arena.

Long work (OCR, batch folders, indexing, macros) runs as a background job: the call returns a job id
at once, progress arrives over the WebSocket, and GET /api/jobs/{id} gives the result."""
from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from connectors.custom_builder import PRESETS, import_openapi, preset
from tools.ocr_pipeline import FORMATS, SUPPORTED_EXTS, backends_status

if TYPE_CHECKING:
    from main import Engine

MAX_JOBS = 200


class Jobs:
    """In-memory registry of background jobs (they do not survive a restart; their outputs do)."""

    def __init__(self, emit: Callable[[dict[str, Any]], Awaitable[None]]):
        self._emit = emit
        self._jobs: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    def start(self, kind: str, label: str, work: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        job = {"id": job_id, "kind": kind, "label": label, "status": "running", "started_at": time.time(),
               "finished_at": None, "result": None, "error": None}
        self._jobs[job_id] = job
        if len(self._jobs) > MAX_JOBS:
            for old in [j for j in self._jobs.values() if j["status"] != "running"][: len(self._jobs) - MAX_JOBS]:
                self._jobs.pop(old["id"], None)

        async def run() -> None:
            try:
                result = await work()
                job["result"] = result
                job["status"] = "done"
            except asyncio.CancelledError:
                job["status"] = "cancelled"
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced to the UI as the job's error
                job["status"], job["error"] = "failed", str(exc)
            finally:
                job["finished_at"] = time.time()
                self._tasks.pop(job_id, None)
                await self._emit({"type": "job.done", "job": self.public(job)})

        self._tasks[job_id] = asyncio.create_task(run())
        return self.public(job)

    @staticmethod
    def public(job: dict[str, Any]) -> dict[str, Any]:
        return dict(job)

    def get(self, job_id: str) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "No such job")
        return self.public(job)

    def list(self) -> list[dict[str, Any]]:
        return sorted((self.public(j) for j in self._jobs.values()), key=lambda j: -j["started_at"])

    def cancel(self, job_id: str) -> None:
        task = self._tasks.get(job_id)
        if task:
            task.cancel()

    async def shutdown(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)


# --- request bodies ---------------------------------------------------------------
class PathIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class OcrRunIn(PathIn):
    format: str | None = None
    escalate: bool = True
    offline: bool = False
    instructions: str = Field(default="", max_length=4000)
    searchable: bool = False
    ocr_all: bool = False


class OcrBatchIn(BaseModel):
    folder: str = Field(min_length=1, max_length=4096)
    out_format: str = Field(default="xlsx", pattern="^(xlsx|csv)$")
    recursive: bool = False
    escalate: bool = False
    searchable: bool = False


class RagSourceIn(PathIn):
    recursive: bool = True
    watch: bool = False


class RagQueryIn(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    k: int = Field(default=8, ge=1, le=30)


class McpInstallIn(BaseModel):
    name: str
    params: dict[str, str] = Field(default_factory=dict)


class McpCallIn(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class OpenApiIn(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,39}$")
    label: str | None = None
    base_url: str | None = None
    document: dict[str, Any] | str


class ConnectorCallIn(BaseModel):
    operation: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    body: Any = None


class MacroRunIn(BaseModel):
    inputs: dict[str, Any] = Field(default_factory=dict)


class ArenaIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=40_000)
    slots: list[str] = Field(min_length=2, max_length=3)
    system: str | None = Field(default=None, max_length=8000)
    max_tokens: int = Field(default=1024, ge=16, le=8192)


class ArenaRateIn(BaseModel):
    slot: str
    score: int = Field(ge=1, le=5)


def _file(path: str) -> str:
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise HTTPException(400, "Use the file's full path")
    if not p.is_file():
        raise HTTPException(404, f"{p} was not found")
    if p.suffix.lower() not in SUPPORTED_EXTS:
        raise HTTPException(400, f"{p.suffix or 'This file type'} isn't supported (PDF, PNG, JPG, JPEG or WEBP)")
    return str(p)


def register(api: APIRouter, engine: "Engine") -> None:
    jobs: Jobs = engine.jobs

    # --- jobs -----------------------------------------------------------------
    @api.get("/jobs")
    def list_jobs() -> list[dict]:
        return jobs.list()

    @api.get("/jobs/{job_id}")
    def get_job(job_id: str) -> dict:
        return jobs.get(job_id)

    @api.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict:
        jobs.get(job_id)
        jobs.cancel(job_id)
        return {"ok": True}

    # --- Smart OCR --------------------------------------------------------------
    @api.get("/ocr/status")
    def ocr_status() -> dict:
        return {"backends": backends_status(), "formats": list(FORMATS),
                "cloud_vision_slot": engine.vision_slot(), "local_vision": engine.ocr_local_vision_ready()}

    @api.post("/ocr/run")
    async def ocr_run(body: OcrRunIn) -> dict:
        path = _file(body.path)
        if body.format and body.format not in FORMATS:
            raise HTTPException(400, f"format must be one of {', '.join(FORMATS)}")

        async def work() -> dict:
            out = await engine.ocr.run(path, fmt=body.format, escalate=body.escalate, offline=body.offline,
                                       instructions=body.instructions, ocr_all=body.ocr_all)
            if body.searchable:
                out["searchable"] = await asyncio.to_thread(engine.ocr.make_searchable_pdf, path)
            return out

        return jobs.start("ocr", Path(path).name, work)

    @api.post("/ocr/searchable")
    async def ocr_searchable(body: PathIn) -> dict:
        path = _file(body.path)
        return jobs.start("searchable_pdf", Path(path).name,
                          lambda: asyncio.to_thread(engine.ocr.make_searchable_pdf, path))

    @api.post("/ocr/batch")
    async def ocr_batch(body: OcrBatchIn) -> dict:
        folder = Path(body.folder).expanduser()
        if not folder.is_absolute() or not folder.is_dir():
            raise HTTPException(400, "Pick a folder by its full path")
        return jobs.start("ocr_batch", folder.name or str(folder), lambda: engine.ocr.batch(
            folder, out_format=body.out_format, recursive=body.recursive, escalate=body.escalate,
            searchable=body.searchable))

    # --- RAG Vault ------------------------------------------------------------------
    @api.get("/rag")
    def rag_overview() -> dict:
        return {"sources": engine.rag.sources(), "stats": engine.rag.stats()}

    @api.post("/rag/sources")
    def rag_add(body: RagSourceIn) -> dict:
        return engine.rag.add_source(body.path, recursive=body.recursive, watch=body.watch)

    @api.delete("/rag/sources/{source_id}")
    def rag_remove(source_id: int) -> dict:
        engine.rag.remove_source(source_id)
        return {"ok": True}

    @api.post("/rag/sources/{source_id}/index")
    async def rag_index(source_id: int, force: bool = False) -> dict:
        if not any(s["id"] == source_id for s in engine.rag.sources()):
            raise HTTPException(404, "No such source")
        return jobs.start("rag_index", f"source {source_id}",
                          lambda: engine.rag.index_source(source_id, force=force))

    @api.get("/rag/documents")
    def rag_documents(source_id: int | None = None) -> list[dict]:
        return engine.rag.documents(source_id)

    @api.post("/rag/search")
    async def rag_search(body: RagQueryIn) -> list[dict]:
        return await asyncio.to_thread(engine.rag.search, body.query, body.k)

    @api.post("/rag/ask")
    async def rag_ask(body: RagQueryIn) -> dict:
        return await engine.rag.ask(body.query, min(body.k, 10))

    # --- MCP Hub --------------------------------------------------------------------
    @api.get("/mcp/catalog")
    def mcp_catalog() -> list[dict]:
        return engine.mcp.catalog()

    @api.get("/mcp/servers")
    def mcp_servers() -> list[dict]:
        return engine.mcp.status()

    @api.post("/mcp/install")
    def mcp_install(body: McpInstallIn) -> dict:
        return engine.mcp.install(body.name, body.params).public()

    @api.put("/mcp/servers")
    def mcp_save(body: dict[str, Any]) -> dict:
        return engine.mcp.save(body).public()

    @api.post("/mcp/servers/{name}/start")
    async def mcp_start(name: str) -> dict:
        await engine.mcp.start(name)
        return engine.mcp.server(name).public() | {"running": True}

    @api.post("/mcp/servers/{name}/stop")
    async def mcp_stop(name: str) -> dict:
        await engine.mcp.stop(name)
        return {"ok": True}

    @api.post("/mcp/servers/{name}/refresh")
    async def mcp_refresh(name: str) -> dict:
        await engine.mcp.refresh(name)
        return engine.mcp.server(name).public()

    @api.delete("/mcp/servers/{name}")
    async def mcp_remove(name: str) -> dict:
        await engine.mcp.remove(name)
        return {"ok": True}

    @api.post("/mcp/servers/{name}/tools/{tool}")
    async def mcp_call(name: str, tool: str, body: McpCallIn) -> dict:
        return await engine.mcp.call(name, tool, body.arguments)

    # --- custom connectors ------------------------------------------------------------
    @api.get("/connectors")
    def connectors() -> list[dict]:
        return engine.connectors.list()

    @api.get("/connectors/presets")
    def connector_presets() -> list[dict]:
        have = {c["name"] for c in engine.connectors.list()}
        stored = set(engine.vault.names())
        return [{"name": p["name"], "label": p["label"], "description": p["description"],
                 "installed": p["name"] in have, "needs": [p["auth"]["secret"]],
                 "missing": [s for s in [p["auth"]["secret"]] if s not in stored]} for p in PRESETS]

    @api.post("/connectors/presets/{name}")
    def connector_preset_install(name: str) -> dict:
        return engine.connectors.save(preset(name))

    @api.put("/connectors")
    def connector_save(body: dict[str, Any]) -> dict:
        return engine.connectors.save(body)

    @api.post("/connectors/import-openapi")
    def connector_import(body: OpenApiIn) -> dict:
        cfg = import_openapi(body.document, name=body.name, label=body.label, base_url=body.base_url)
        return engine.connectors.save(cfg)

    @api.delete("/connectors/{name}")
    def connector_remove(name: str) -> dict:
        engine.connectors.remove(name)
        return {"ok": True}

    @api.post("/connectors/{name}/call")
    async def connector_call(name: str, body: ConnectorCallIn) -> dict:
        return await engine.connectors.call(name, body.operation, params=body.params, body=body.body)

    # --- macros -----------------------------------------------------------------------
    @api.get("/macros")
    def macros() -> list[dict]:
        return engine.macros.list()

    @api.put("/macros")
    def macro_save(body: dict[str, Any]) -> dict:
        return engine.macros.save(body)

    @api.delete("/macros/{macro_id}")
    def macro_remove(macro_id: str) -> dict:
        engine.macros.remove(macro_id)
        return {"ok": True}

    @api.get("/macros/runs")
    def macro_runs(macro_id: str | None = None) -> list[dict]:
        return engine.macros.runs(macro_id)

    @api.post("/macros/{macro_id}/run")
    async def macro_run(macro_id: str, body: MacroRunIn) -> dict:
        macro = engine.macros.get(macro_id)

        async def work() -> dict:
            result = await engine.macros.run(macro_id, trigger="manual", inputs=body.inputs, interactive=True)
            return {"run_id": result.run_id, "status": result.status, "log": result.log}

        return jobs.start("macro", macro["name"], work)

    # --- triggers -----------------------------------------------------------------------
    @api.get("/triggers")
    def triggers() -> list[dict]:
        return engine.triggers.list()

    @api.post("/triggers")
    def trigger_add(body: dict[str, Any]) -> dict:
        return engine.triggers.save(body)

    @api.put("/triggers/{trigger_id}")
    def trigger_update(trigger_id: int, body: dict[str, Any]) -> dict:
        return engine.triggers.save(body, trigger_id)

    @api.delete("/triggers/{trigger_id}")
    def trigger_remove(trigger_id: int) -> dict:
        engine.triggers.remove(trigger_id)
        return {"ok": True}

    # --- dashboard, The Board, Model Arena -------------------------------------------------
    @api.get("/dashboard")
    def dashboard(days: int = 30) -> dict:
        return engine.analytics.dashboard(max(1, min(days, 365)))

    @api.get("/dashboard/openrouter")
    async def openrouter() -> list[dict]:
        return await engine.analytics.openrouter_balances()

    @api.get("/board")
    def board(days: int = 30) -> dict:
        return engine.analytics.board(max(1, min(days, 365)))

    @api.post("/board/export")
    async def board_export(days: int = 30, project_id: str | None = None) -> dict:
        return await asyncio.to_thread(engine.analytics.export_traces, days=max(1, min(days, 365)),
                                       project_id=project_id)

    @api.post("/arena")
    async def arena(body: ArenaIn) -> dict:
        try:
            return await engine.analytics.arena(body.prompt, body.slots, system=body.system,
                                                max_tokens=body.max_tokens)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @api.get("/arena/runs")
    def arena_runs() -> list[dict]:
        return engine.analytics.arena_runs()

    @api.post("/arena/runs/{run_id}/rate")
    def arena_rate(run_id: str, body: ArenaRateIn) -> dict:
        try:
            engine.analytics.rate_arena(run_id, body.slot, body.score)
        except KeyError as exc:
            raise HTTPException(404, "No such arena run") from exc
        return {"ok": True}

    @api.post("/arena/export")
    async def arena_export() -> dict:
        return await asyncio.to_thread(engine.analytics.export_arena)
