"""Worker slots, Guides, budgets, tasks, Council and learned project rules."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from core.guide import GuideUnavailable
from core.providers import PROVIDERS, ProviderError
from core.worker_pool import BudgetExceeded, SlotNotFound

if TYPE_CHECKING:
    from main import Engine


class SlotsIn(BaseModel):
    slots: list[dict[str, Any]] = Field(max_length=40)


class GuidesIn(BaseModel):
    primary: str | None = None
    secondary: str | None = None


class BudgetsIn(BaseModel):
    total_usd: float | None = Field(default=None, ge=0)
    paused: bool = False
    tags: dict[str, float] = Field(default_factory=dict)


class TaskIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=20_000)
    project_tag: str = Field(default="Personal", min_length=1, max_length=60)
    council: bool = False
    maker_checker: bool | None = None


class AnswerIn(BaseModel):
    step_id: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=4000)


class CouncilIn(BaseModel):
    question: str = Field(min_length=1, max_length=20_000)
    slots: list[str] | None = Field(default=None, max_length=3)


class CorrectionIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class AcceptIn(BaseModel):
    signal_id: int
    rule: str | None = Field(default=None, max_length=500)


class RuleIn(BaseModel):
    rule: str = Field(min_length=1, max_length=500)


def register(api: APIRouter, engine: "Engine") -> None:
    # --- slots & guides --------------------------------------------------------
    @api.get("/providers")
    def providers() -> dict:
        return {k: {"label": v["label"], "base_url": v["base_url"], "needs_key": v["needs_key"]}
                for k, v in PROVIDERS.items()}

    @api.get("/workers")
    def workers() -> dict:
        primary, secondary = engine.guide.guides()
        return {"slots": engine.pool.slot_status(), "guides": {"primary": primary, "secondary": secondary},
                "budgets": engine.db.get_setting("budgets"), "queue": engine.pool.queued()}

    @api.put("/workers")
    async def save_workers(body: SlotsIn) -> dict:
        try:
            engine.pool.save_slots(body.slots)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        await engine.hub.broadcast({"type": "workers.changed"})
        return workers()

    @api.put("/guides")
    async def save_guides(body: GuidesIn) -> dict:
        ids = {s.id for s in engine.pool.slots()}
        for value in (body.primary, body.secondary):
            if value is not None and value not in ids:
                raise HTTPException(400, f"Unknown slot {value}")
        if body.primary and body.primary == body.secondary:
            raise HTTPException(400, "Pick two different slots, or leave the Secondary Guide empty")
        engine.db.set_setting("guides", {"primary": body.primary, "secondary": body.secondary})
        await engine.hub.broadcast({"type": "workers.changed"})
        return workers()

    @api.put("/budgets")
    async def save_budgets(body: BudgetsIn) -> dict:
        engine.db.set_setting("budgets", body.model_dump())
        await engine.hub.broadcast({"type": "budgets", "budgets": body.model_dump()})
        return body.model_dump()

    @api.post("/workers/{slot_id}/test")
    async def test_slot(slot_id: str) -> dict:
        try:
            result = await engine.pool.call(slot_id, [
                {"role": "user", "content": "Reply with the single word: ready"}], role="worker", max_tokens=10)
        except SlotNotFound as exc:
            raise HTTPException(404, "No such slot") from exc
        except (ProviderError, BudgetExceeded) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "reply": result.text.strip()[:80], "latency_ms": result.latency_ms,
                "tokens": result.input_tokens + result.output_tokens}

    # --- tasks -----------------------------------------------------------------
    @api.post("/projects/{project_id}/tasks")
    async def start_task(project_id: str, body: TaskIn) -> dict:
        engine.project(project_id)
        try:
            return await engine.orchestrator.start(project_id=project_id, prompt=body.prompt,
                                                   project_tag=body.project_tag, council=body.council,
                                                   maker_checker=body.maker_checker)
        except GuideUnavailable as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.get("/tasks")
    def list_tasks(project_id: str | None = None, limit: int = 50) -> list[dict]:
        rows = engine.checkpoints.tasks(project_id=project_id, limit=max(1, min(limit, 500)))
        for r in rows:
            r["running"] = engine.orchestrator.is_running(r["id"])
        return rows

    @api.get("/tasks/{task_id}")
    def get_task(task_id: str) -> dict:
        try:
            task = engine.checkpoints.task(task_id)
        except KeyError as exc:
            raise HTTPException(404, "Task not found") from exc
        return {"task": {**task, "running": engine.orchestrator.is_running(task_id)},
                "plan": engine.db.get_setting(f"task_plan:{task_id}"),
                "steps": engine.checkpoints.steps(task_id),
                "checkpoints": engine.checkpoints.checkpoints(task_id)}

    @api.post("/tasks/{task_id}/cancel")
    def cancel_task(task_id: str) -> dict:
        return {"cancelled": engine.orchestrator.cancel(task_id)}

    @api.post("/tasks/{task_id}/resume")
    def resume_task(task_id: str) -> dict:
        try:
            task = engine.checkpoints.task(task_id)
        except KeyError as exc:
            raise HTTPException(404, "Task not found") from exc
        if task["status"] in ("completed",):
            raise HTTPException(409, "This task already finished")
        engine.checkpoints.set_status(task_id, "running")
        engine.orchestrator.resume(task_id)
        return {"resumed": True}

    @api.post("/tasks/{task_id}/answer")
    async def answer_task(task_id: str, body: AnswerIn) -> dict:
        try:
            await engine.orchestrator.answer(task_id, body.step_id, body.text)
        except KeyError as exc:
            raise HTTPException(404, "Unknown task or step") from exc
        return {"resumed": True}

    @api.post("/council")
    async def council(body: CouncilIn) -> dict:
        try:
            return await engine.guide.council(body.question, slot_ids=body.slots)
        except (GuideUnavailable, BudgetExceeded, ProviderError) as exc:
            raise HTTPException(409, str(exc)) from exc

    # --- learned project rules (auto-preference capture) -------------------------
    @api.get("/projects/{project_id}/rules")
    def rules(project_id: str) -> dict:
        engine.project(project_id)
        return {"rules": engine.preferences.rules(project_id)}

    @api.post("/projects/{project_id}/corrections")
    async def correction(project_id: str, body: CorrectionIn) -> dict:
        engine.project(project_id)
        suggestion = engine.preferences.record(project_id, body.text)
        if suggestion:
            await engine.hub.broadcast({"type": "rule.suggestion", "project_id": project_id, **suggestion})
        return {"suggestion": suggestion}

    @api.post("/projects/{project_id}/rules/accept")
    def accept_rule(project_id: str, body: AcceptIn) -> dict:
        engine.project(project_id)
        try:
            return {"rules": engine.preferences.accept(project_id, body.signal_id, body.rule)}
        except KeyError as exc:
            raise HTTPException(404, "No such suggestion") from exc

    @api.post("/projects/{project_id}/rules/dismiss")
    def dismiss_rule(project_id: str, body: AcceptIn) -> dict:
        engine.project(project_id)
        engine.preferences.dismiss(project_id, body.signal_id)
        return {"dismissed": True}

    @api.post("/projects/{project_id}/rules/remove")
    def remove_rule(project_id: str, body: RuleIn) -> dict:
        engine.project(project_id)
        return {"rules": engine.preferences.remove_rule(project_id, body.rule)}
