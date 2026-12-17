"""Token Dashboard, The Board and Model Arena data.

Everything is computed from the local SQLite logs (api_usage_logs, tasks,
task_steps, task_checkpoints); nothing is sent anywhere. Trace exports are JSONL
files for fine-tuning research, with secrets and PII masked first.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from core import pricing
from core.providers import ProviderError
from core.watchdog import Redactor
from core.worker_pool import BudgetExceeded

ARENA_SCHEMA = """
CREATE TABLE IF NOT EXISTS arena_runs (
    id TEXT PRIMARY KEY,
    prompt TEXT NOT NULL,
    system TEXT,
    results_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""
LOCAL_SLOT = "local"


def _since(days: int) -> str:
    return f"-{max(1, min(int(days), 3650))} days"


class Analytics:
    def __init__(self, db, pool, *, llm: Any = None, exports_dir: Path, settings: Callable[[], dict[str, Any]]):
        self.db, self.pool, self.llm = db, pool, llm
        self.exports_dir = exports_dir
        self._settings = settings
        self.redactor = Redactor()
        db.executescript(ARENA_SCHEMA)

    # --- dashboard ------------------------------------------------------------
    def dashboard(self, days: int = 30) -> dict[str, Any]:
        since = _since(days)
        by_model = self.db.query(
            "SELECT provider, model_name, role, SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens, "
            "SUM(cost_usd) AS cost_usd, COUNT(*) AS calls FROM api_usage_logs "
            "WHERE timestamp >= datetime('now', ?) GROUP BY provider, model_name, role ORDER BY cost_usd DESC",
            (since,))
        by_tag = self.db.query(
            "SELECT COALESCE(project_tag, 'Untagged') AS tag, SUM(cost_usd) AS cost_usd, "
            "SUM(input_tokens + output_tokens) AS tokens, COUNT(DISTINCT task_id) AS tasks FROM api_usage_logs "
            "WHERE timestamp >= datetime('now', ?) GROUP BY tag ORDER BY cost_usd DESC", (since,))
        totals = self.db.query_one(
            "SELECT COALESCE(SUM(cost_usd), 0) AS cost_usd, COALESCE(SUM(input_tokens), 0) AS input_tokens, "
            "COALESCE(SUM(output_tokens), 0) AS output_tokens, COUNT(*) AS calls FROM api_usage_logs "
            "WHERE timestamp >= datetime('now', ?)", (since,)) or {}
        today = self.db.query_one("SELECT COALESCE(SUM(cost_usd), 0) AS cost_usd FROM api_usage_logs "
                                  "WHERE timestamp >= datetime('now', 'start of day')") or {}
        slots = []
        for s in self.pool.slot_status():
            usage = self.db.query_one(
                "SELECT COALESCE(SUM(input_tokens), 0) AS input_tokens, COALESCE(SUM(output_tokens), 0) AS output_tokens,"
                " COALESCE(SUM(cost_usd), 0) AS cost_usd FROM api_usage_logs WHERE provider = ? AND model_name = ? "
                "AND timestamp >= datetime('now', ?)", (s["provider"], s["model"], since)) or {}
            slots.append({**s, "period": usage})
        return {"days": days, "totals": totals, "today_usd": today.get("cost_usd", 0.0), "by_model": by_model,
                "by_tag": by_tag, "slots": slots, "budgets": self.db.get_setting("budgets") or {},
                "currency": self._settings().get("currency", "USD"),
                "usd_to_inr": self._settings().get("usd_to_inr", 83.0)}

    async def openrouter_balances(self) -> list[dict[str, Any]]:
        from core.providers import openrouter_balance
        out = []
        for slot in self.pool.slots():
            if slot.provider != "openrouter" or not slot.key_names:
                continue
            for name in slot.key_names:
                key = self.pool.vault.get(name)
                if not key:
                    continue
                info = await openrouter_balance(self.pool._http(), key)
                out.append({"slot": slot.id, "key": name, **(info or {"error": "unavailable"})})
        return out

    # --- the board ------------------------------------------------------------
    def board(self, days: int = 30) -> dict[str, Any]:
        since = _since(days)
        daily = self.db.query(
            "SELECT date(timestamp) AS day, SUM(cost_usd) AS cost_usd, SUM(input_tokens + output_tokens) AS tokens, "
            "COUNT(*) AS calls FROM api_usage_logs WHERE timestamp >= datetime('now', ?) GROUP BY day ORDER BY day",
            (since,))
        weekly = self.db.query(
            "SELECT strftime('%Y-W%W', timestamp) AS week, SUM(cost_usd) AS cost_usd, "
            "SUM(input_tokens + output_tokens) AS tokens FROM api_usage_logs WHERE timestamp >= datetime('now', ?) "
            "GROUP BY week ORDER BY week", (since,))
        latency = self.db.query(
            "SELECT provider, model_name, COUNT(*) AS calls, AVG(latency_ms) AS avg_latency_ms, "
            "SUM(output_tokens) * 1000.0 / NULLIF(SUM(latency_ms), 0) AS tokens_per_sec FROM api_usage_logs "
            "WHERE timestamp >= datetime('now', ?) AND latency_ms > 0 GROUP BY provider, model_name "
            "ORDER BY tokens_per_sec DESC", (since,))
        tasks = self.db.query_one(
            "SELECT COUNT(*) AS tasks, SUM(status = 'completed') AS completed, SUM(status = 'failed') AS failed, "
            "COALESCE(SUM(total_cost_usd), 0) AS cost_usd FROM tasks WHERE created_at >= datetime('now', ?)",
            (since,)) or {}
        return {"days": days, "daily": daily, "weekly": weekly, "latency": latency, "tasks": tasks,
                "savings": self._savings(since)}

    def _savings(self, since: str) -> dict[str, Any]:
        """Estimated cloud cost avoided: work the local model did (Watchdog, OCR structuring, vault
        answers), priced at the cheapest cloud worker you have configured. An estimate, labelled so."""
        local = self.db.query_one(
            "SELECT COALESCE(SUM(input_tokens), 0) AS input_tokens, COALESCE(SUM(output_tokens), 0) AS output_tokens, "
            "COUNT(*) AS calls FROM api_usage_logs WHERE cost_usd = 0 AND provider = 'local' "
            "AND timestamp >= datetime('now', ?)", (since,)) or {}
        overrides = self.db.get_setting("pricing_overrides") or {}
        rates = []
        for s in self.pool.slots():
            if s.provider in ("ollama", "custom"):
                continue
            rate = pricing.cost_usd(s.provider, s.model, 1_000_000, 1_000_000, overrides)
            if rate > 0:
                rates.append((rate, s))
        if not rates:
            return {**local, "estimated_usd": None, "priced_as": None}
        rate, slot = min(rates, key=lambda r: r[0])
        est = pricing.cost_usd(slot.provider, slot.model, int(local.get("input_tokens") or 0),
                               int(local.get("output_tokens") or 0), overrides)
        return {**local, "estimated_usd": round(est, 4), "priced_as": f"{slot.label} ({slot.model})"}

    # --- JSONL trace export -----------------------------------------------------
    def export_traces(self, *, days: int = 30, project_id: str | None = None) -> dict[str, Any]:
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        sql = "SELECT * FROM tasks WHERE created_at >= datetime('now', ?)"
        params: list[Any] = [_since(days)]
        if project_id:
            sql += " AND project_id = ?"
            params.append(project_id)
        tasks = self.db.query(sql + " ORDER BY created_at", tuple(params))
        target = self.exports_dir / f"sutra-traces-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
        masked = 0
        with open(target, "w", encoding="utf-8") as fh:
            for task in tasks:
                steps = self.db.query("SELECT step_id, step_index, title, kind, complexity, worker_slot, status, "
                                      "attempts, result_json FROM task_steps WHERE task_id = ? ORDER BY step_index",
                                      (task["id"],))
                checkpoints = self.db.query("SELECT step_index, worker_model, action_type, watchdog_report_json, "
                                            "git_commit_hash, status, created_at FROM task_checkpoints WHERE task_id = ?"
                                            " ORDER BY id", (task["id"],))
                usage = self.db.query("SELECT provider, model_name, role, input_tokens, output_tokens, cost_usd, "
                                      "latency_ms, timestamp FROM api_usage_logs WHERE task_id = ? ORDER BY id",
                                      (task["id"],))
                record = {"task_id": task["id"], "created_at": task["created_at"], "project_tag": task["project_tag"],
                          "prompt": task["prompt"], "status": task["status"], "guides": [task["primary_guide"],
                                                                                         task["secondary_guide"]],
                          "steps": [{**s, "result": json.loads(s.pop("result_json") or "null")} for s in steps],
                          "checkpoints": [{**c, "watchdog": json.loads(c.pop("watchdog_report_json") or "null")}
                                          for c in checkpoints],
                          "usage": usage, "total_tokens": task["total_tokens"], "total_cost_usd": task["total_cost_usd"]}
                red = self.redactor.redact(json.dumps(record, ensure_ascii=False, default=str))
                masked += len(red.mapping)
                fh.write(red.text + "\n")
        return {"file": str(target), "tasks": len(tasks), "masked_values": masked}

    # --- model arena ------------------------------------------------------------
    async def _run_one(self, slot_id: str, prompt: str, system: str | None, max_tokens: int) -> dict[str, Any]:
        started = time.monotonic()
        if slot_id == LOCAL_SLOT:
            if self.llm is None or not self.llm.available()[0]:
                return {"slot": slot_id, "label": "Sutra AI Core", "ok": False, "error": "Local model not installed"}
            try:
                thinking, answer, usage = await self.llm.chat_text(
                    (system or "You are Sutra AI, a helpful assistant.") + self.llm.style_note(), prompt,
                    max_tokens=max_tokens, temperature=self.llm.answer_temperature())
            except Exception as exc:  # noqa: BLE001
                return {"slot": slot_id, "label": "Sutra AI Core", "ok": False, "error": str(exc)}
            self.pool.log_local_usage(task_id=None, project_tag="Arena", usage=usage, role="arena")
            return {"slot": slot_id, "label": "Sutra AI Core", "ok": True, "text": answer, "thinking": thinking,
                    "input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"], "cost_usd": 0.0,
                    "latency_ms": usage.get("latency_ms") or int((time.monotonic() - started) * 1000)}
        try:
            slot = self.pool.slot(slot_id)
        except KeyError:
            return {"slot": slot_id, "label": slot_id, "ok": False, "error": "No such slot"}
        # Cloud models never see secrets or ID numbers: mask them, then put them back in the answer.
        sep = "\n\u241e\n"            # one redaction pass keeps placeholder numbers unique
        red = self.redactor.redact(f"{system}{sep}{prompt}" if system else prompt)
        mapping = red.mapping
        red_system, red_prompt = red.text.split(sep, 1) if system and sep in red.text else (None, red.text)
        messages = ([{"role": "system", "content": red_system}] if red_system else []) + [
            {"role": "user", "content": red_prompt}]
        try:
            result = await self.pool.call(slot_id, messages, role="arena", project_tag="Arena", max_tokens=max_tokens)
        except (ProviderError, BudgetExceeded) as exc:
            return {"slot": slot_id, "label": slot.label, "ok": False, "error": str(exc)}
        cost = pricing.cost_usd(slot.provider, slot.model, result.input_tokens, result.output_tokens,
                                self.db.get_setting("pricing_overrides") or {})
        text = Redactor.unredact(result.text, mapping) if mapping else result.text
        return {"slot": slot_id, "label": slot.label, "model": slot.model, "ok": True, "text": text,
                "masked_values": len(mapping),
                "input_tokens": result.input_tokens, "output_tokens": result.output_tokens, "cost_usd": cost,
                "latency_ms": result.latency_ms,
                "tokens_per_sec": round(result.output_tokens * 1000 / result.latency_ms, 1) if result.latency_ms else None}

    async def arena(self, prompt: str, slots: list[str], *, system: str | None = None,
                    max_tokens: int = 1024) -> dict[str, Any]:
        slots = list(dict.fromkeys(slots))[:3]
        if len(slots) < 2:
            raise ValueError("Pick 2 or 3 models to compare")
        results = await asyncio.gather(*(self._run_one(s, prompt, system, max_tokens) for s in slots))
        run_id = uuid.uuid4().hex[:12]
        self.db.execute("INSERT INTO arena_runs(id, prompt, system, results_json, created_at) VALUES(?, ?, ?, ?, ?)",
                        (run_id, prompt, system, json.dumps(results), time.time()))
        return {"id": run_id, "prompt": prompt, "results": results}

    def arena_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM arena_runs ORDER BY created_at DESC LIMIT ?", (limit,))
        for r in rows:
            r["results"] = json.loads(r.pop("results_json"))
        return rows

    def rate_arena(self, run_id: str, slot: str, score: int) -> None:
        row = self.db.query_one("SELECT results_json FROM arena_runs WHERE id = ?", (run_id,))
        if row is None:
            raise KeyError(run_id)
        results = json.loads(row["results_json"])
        for r in results:
            if r["slot"] == slot:
                r["score"] = max(0, min(int(score), 5))
        self.db.execute("UPDATE arena_runs SET results_json = ? WHERE id = ?", (json.dumps(results), run_id))

    def export_arena(self) -> dict[str, Any]:
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        target = self.exports_dir / f"sutra-arena-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
        runs = self.arena_runs(limit=10_000)
        with open(target, "w", encoding="utf-8") as fh:
            for run in runs:
                fh.write(self.redactor.redact(json.dumps(run, ensure_ascii=False)).text + "\n")
        return {"file": str(target), "runs": len(runs)}
