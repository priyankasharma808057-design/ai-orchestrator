"""Worker pool: model slots, multi-key rotation, budgets, usage logging and the offline queue.

A *slot* is one configured model connection (provider + model + one or more API
keys kept in the encrypted vault). The Guide and every Worker call models through
`WorkerPool.call()`, which:

* rotates to the slot's next key on HTTP 429 and remembers each key's cooldown,
* skips keys the provider rejects,
* refuses calls that would break a budget cap (and broadcasts the auto-pause),
* logs tokens, cost and latency to api_usage_logs and the task totals,
* raises `Offline` when the provider can't be reached, so the caller can park the
  step in the offline queue and resume it when the network is back.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from core import pricing
from core.providers import PROVIDERS, AuthFailed, ChatResult, Offline, ProviderError, RateLimited, chat

log = logging.getLogger("engine.workers")

TIERS = ("frontier", "fast", "local")
MAX_RATE_WAIT = 45.0     # wait this long at most for a cooling key before giving up
SLOT_FIELDS = ("id", "label", "provider", "model", "base_url", "key_names", "tier", "budget_usd", "enabled")

Emit = Callable[[dict[str, Any]], Awaitable[None]]


class BudgetExceeded(RuntimeError):
    pass


class AllKeysLimited(ProviderError):
    def __init__(self, message: str, retry_after: float):
        super().__init__(message, 429)
        self.retry_after = retry_after


class SlotNotFound(KeyError):
    pass


@dataclass
class Slot:
    id: str
    label: str
    provider: str
    model: str
    tier: str = "fast"
    base_url: str | None = None
    key_names: list[str] = field(default_factory=list)
    budget_usd: float | None = None
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Slot":
        provider = str(data.get("provider", ""))
        if provider not in PROVIDERS:
            raise ValueError(f"Unknown provider {provider!r}")
        tier = str(data.get("tier") or ("local" if provider == "ollama" else "fast"))
        if tier not in TIERS:
            raise ValueError(f"Unknown tier {tier!r}")
        model = str(data.get("model", "")).strip()
        if not model:
            raise ValueError("A slot needs a model name")
        keys = [str(k) for k in (data.get("key_names") or []) if str(k).strip()]
        budget = data.get("budget_usd")
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:10]),
            label=str(data.get("label") or f"{PROVIDERS[provider]['label']} · {model}")[:80],
            provider=provider, model=model, tier=tier,
            base_url=(str(data["base_url"]).strip() or None) if data.get("base_url") else None,
            key_names=keys,
            budget_usd=float(budget) if budget not in (None, "") else None,
            enabled=bool(data.get("enabled", True)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {f: getattr(self, f) for f in SLOT_FIELDS}


class KeyState:
    def __init__(self) -> None:
        self.cooldown_until: dict[str, float] = {}
        self.rejected: dict[str, str] = {}

    def ready(self, key_id: str, now: float) -> bool:
        return key_id not in self.rejected and self.cooldown_until.get(key_id, 0.0) <= now


class WorkerPool:
    def __init__(
        self,
        db,
        vault,
        *,
        emit: Emit | None = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.db = db
        self.vault = vault
        self.emit = emit
        self.keys = KeyState()
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=180.0)))
        self._client: httpx.AsyncClient | None = None
        self._sleep = sleep
        self._next_key: dict[str, int] = {}

    # --- configuration --------------------------------------------------------
    def slots(self) -> list[Slot]:
        raw = self.db.get_setting("worker_slots") or []
        out = []
        for item in raw:
            try:
                out.append(Slot.from_dict(item))
            except ValueError:
                continue
        return out

    def slot(self, slot_id: str) -> Slot:
        for s in self.slots():
            if s.id == slot_id:
                return s
        raise SlotNotFound(slot_id)

    def save_slots(self, items: list[dict[str, Any]]) -> list[Slot]:
        slots = [Slot.from_dict(i) for i in items]
        ids = [s.id for s in slots]
        if len(ids) != len(set(ids)):
            raise ValueError("Two slots share the same id")
        self.db.set_setting("worker_slots", [s.to_dict() for s in slots])
        guides = self.db.get_setting("guides") or {}
        changed = False
        for role in ("primary", "secondary"):
            if guides.get(role) and guides[role] not in ids:
                guides[role] = None
                changed = True
        if changed:
            self.db.set_setting("guides", guides)
        return slots

    def slot_status(self) -> list[dict[str, Any]]:
        now = time.time()
        names = set(self.vault.names())
        out = []
        for s in self.slots():
            keys = []
            for name in s.key_names:
                kid = f"{s.id}:{name}"
                keys.append({
                    "name": name, "stored": name in names,
                    "cooling_for": max(0, int(self.keys.cooldown_until.get(kid, 0) - now)),
                    "rejected": self.keys.rejected.get(kid),
                })
            out.append({**s.to_dict(), "keys": keys, "spent_usd": self.spent_usd(slot_id=s.id)})
        return out

    # --- budgets ----------------------------------------------------------------
    def spent_usd(self, *, slot_id: str | None = None, project_tag: str | None = None) -> float:
        sql = "SELECT COALESCE(SUM(cost_usd), 0) AS total FROM api_usage_logs WHERE 1=1"
        params: list[Any] = []
        if slot_id:
            sql += " AND provider || ':' || model_name = ?"
            slot = self.slot(slot_id)
            params.append(f"{slot.provider}:{slot.model}")
        if project_tag:
            sql += " AND project_tag = ?"
            params.append(project_tag)
        row = self.db.query_one(sql, tuple(params))
        return round(float(row["total"] if row else 0.0), 6)

    def check_budget(self, slot: Slot, project_tag: str | None) -> None:
        caps = self.db.get_setting("budgets") or {}
        if caps.get("paused"):
            raise BudgetExceeded("Spending is paused (kill switch is on). Turn it off in the Dashboard to continue.")
        total_cap = caps.get("total_usd")
        if total_cap not in (None, "") and self.spent_usd() >= float(total_cap):
            raise BudgetExceeded(f"The overall budget cap of ${float(total_cap):.2f} is reached.")
        if slot.budget_usd is not None and self.spent_usd(slot_id=slot.id) >= slot.budget_usd:
            raise BudgetExceeded(f"{slot.label} reached its ${slot.budget_usd:.2f} cap.")
        tag_caps = caps.get("tags") or {}
        if project_tag and tag_caps.get(project_tag) not in (None, ""):
            if self.spent_usd(project_tag=project_tag) >= float(tag_caps[project_tag]):
                raise BudgetExceeded(f"The '{project_tag}' billing tag reached its ${float(tag_caps[project_tag]):.2f} cap.")

    # --- calls ------------------------------------------------------------------
    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = self._client_factory()
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _ordered_keys(self, slot: Slot) -> list[str | None]:
        if not slot.key_names:
            return [None]
        start = self._next_key.get(slot.id, 0) % len(slot.key_names)
        return slot.key_names[start:] + slot.key_names[:start]

    async def call(
        self,
        slot_id: str,
        messages: list[dict[str, str]],
        *,
        role: str = "worker",
        task_id: str | None = None,
        project_tag: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.2,
        json_mode: bool = False,
    ) -> ChatResult:
        slot = self.slot(slot_id)
        if not slot.enabled:
            raise ProviderError(f"{slot.label} is turned off")
        self.check_budget(slot, project_tag)
        overrides = self.db.get_setting("pricing_overrides") or {}
        waited = 0.0
        last_error: Exception | None = None
        while True:
            now = time.time()
            soonest: float | None = None
            for name in self._ordered_keys(slot):
                kid = f"{slot.id}:{name}"
                if name is not None and not self.keys.ready(kid, now):
                    if kid not in self.keys.rejected:
                        until = self.keys.cooldown_until.get(kid, now)
                        soonest = until if soonest is None else min(soonest, until)
                    continue
                key = self.vault.get(name) if name else None
                if name is not None and not key:
                    self.keys.rejected[kid] = "not in the vault"
                    continue
                try:
                    result = await chat(self._http(), provider=slot.provider, model=slot.model, messages=messages,
                                        api_key=key, base_url=slot.base_url, max_tokens=max_tokens,
                                        temperature=temperature, json_mode=json_mode)
                except RateLimited as exc:
                    self.keys.cooldown_until[kid] = time.time() + exc.retry_after
                    log.info("%s key %s rate limited for %.0fs, rotating", slot.label, name, exc.retry_after)
                    await self._publish({"type": "worker.key", "slot": slot.id, "key": name, "state": "cooling",
                                         "seconds": exc.retry_after})
                    last_error = exc
                    until = self.keys.cooldown_until[kid]
                    soonest = until if soonest is None else min(soonest, until)
                    continue
                except AuthFailed as exc:
                    if name is None:
                        raise
                    self.keys.rejected[kid] = str(exc)
                    await self._publish({"type": "worker.key", "slot": slot.id, "key": name, "state": "rejected"})
                    last_error = exc
                    continue
                if slot.key_names and name in slot.key_names:
                    self._next_key[slot.id] = slot.key_names.index(name) + 1
                await self._log_usage(slot, result, role=role, task_id=task_id, project_tag=project_tag,
                                      overrides=overrides)
                return result
            if soonest is None:
                if isinstance(last_error, AuthFailed):
                    raise last_error
                raise AuthFailed(f"{slot.label}: no usable API key. Add one in Settings.")
            delay = max(0.5, soonest - time.time())
            if waited + delay > MAX_RATE_WAIT:
                raise AllKeysLimited(f"{slot.label}: every key is rate limited", delay)
            waited += delay
            await self._sleep(delay)

    async def _publish(self, event: dict[str, Any]) -> None:
        if self.emit:
            await self.emit(event)

    async def _log_usage(self, slot: Slot, result: ChatResult, *, role: str, task_id: str | None,
                         project_tag: str | None, overrides: dict) -> None:
        cost = pricing.cost_usd(slot.provider, slot.model, result.input_tokens, result.output_tokens, overrides)
        self.db.execute(
            "INSERT INTO api_usage_logs(task_id, project_tag, provider, model_name, role, input_tokens, "
            "output_tokens, cost_usd, latency_ms) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, project_tag, slot.provider, slot.model, role, result.input_tokens, result.output_tokens,
             cost, result.latency_ms),
        )
        if task_id:
            self.db.execute("UPDATE tasks SET total_tokens = total_tokens + ?, total_cost_usd = total_cost_usd + ? "
                            "WHERE id = ?", (result.input_tokens + result.output_tokens, cost, task_id))
        await self._publish({"type": "usage", "task_id": task_id, "slot": slot.id, "role": role,
                             "provider": slot.provider, "model": slot.model, "input_tokens": result.input_tokens,
                             "output_tokens": result.output_tokens, "cost_usd": cost,
                             "latency_ms": result.latency_ms})

    def log_local_usage(self, *, task_id: str | None, project_tag: str | None, usage: dict, role: str = "watchdog",
                        model: str = "local-watchdog") -> None:
        """Record a local SLM call (cost 0) so the Board can show tokens saved."""
        self.db.execute(
            "INSERT INTO api_usage_logs(task_id, project_tag, provider, model_name, role, input_tokens, "
            "output_tokens, cost_usd, latency_ms) VALUES(?, ?, 'local', ?, ?, ?, ?, 0, ?)",
            (task_id, project_tag, model, role, int(usage.get("input_tokens", 0)),
             int(usage.get("output_tokens", 0)), usage.get("latency_ms")),
        )

    # --- offline queue ----------------------------------------------------------
    def enqueue(self, *, task_id: str | None, slot_id: str, payload: dict[str, Any], error: str) -> str:
        qid = uuid.uuid4().hex
        self.db.execute("INSERT INTO offline_queue(id, task_id, slot, payload_json, attempts, last_error) "
                        "VALUES(?, ?, ?, ?, 0, ?)", (qid, task_id, slot_id, json.dumps(payload), error[:500]))
        return qid

    def queued(self) -> list[dict[str, Any]]:
        return self.db.query("SELECT id, task_id, slot, attempts, last_error, created_at FROM offline_queue "
                             "WHERE status = 'queued' ORDER BY created_at")

    def mark_queue(self, qid: str, *, status: str, error: str | None = None) -> None:
        self.db.execute("UPDATE offline_queue SET status = ?, attempts = attempts + 1, last_error = ? WHERE id = ?",
                        (status, error, qid))

    async def probe(self, slot_id: str) -> bool:
        """True when the slot's provider answers at all (used before replaying the offline queue)."""
        slot = self.slot(slot_id)
        base = (slot.base_url or PROVIDERS[slot.provider]["base_url"]).rstrip("/")
        try:
            await self._http().get(base, timeout=8.0)
            return True
        except httpx.HTTPError:
            return False


__all__ = ["WorkerPool", "Slot", "BudgetExceeded", "AllKeysLimited", "SlotNotFound", "Offline", "ProviderError",
           "RateLimited", "AuthFailed", "TIERS"]
