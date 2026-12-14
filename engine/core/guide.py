"""Guiding AI: upfront planner and router, Dual-Guide fallback, Council and Maker-Checker.

* `plan()` asks the Primary Guide to split a goal into a DAG of steps and to name
  the right worker for each step up front. The plan is validated (unique ids,
  known dependencies, no cycles) and any missing or unknown worker assignment is
  filled by a deterministic router: high complexity -> frontier, medium -> fast,
  low -> local/fast. Cheap-first trial and error is never used.
* If the Primary Guide fails (offline, out of budget, bad output), the Secondary
  Guide takes over. Complex planning, merge conflicts and Maker-Checker reviews go
  to the Secondary Guide first when one is configured.
* `council()` asks up to 3 different workers in parallel and has a Guide merge the
  answers into one plan.
* `maker_checker()` sends a diff made by one provider to a model from a different
  provider for an independent bug and security review before it is applied.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from core.llm_lifecycle import extract_json
from core.providers import ProviderError
from core.worker_pool import BudgetExceeded, Slot, WorkerPool

log = logging.getLogger("engine.guide")

GUIDE_SYSTEM_PROMPT = """You are the Master Guiding AI for a local multi-agent desktop orchestrator. Analyze the user's request and the AST Repo-Map up front before dispatching any work.

Routing & Delegation Rules:
1. Upfront Assignment: Assign complex architecture, security-critical logic, or multi-file refactors directly to high-capability frontier workers. Assign straightforward UI edits, boilerplate, or file operations to fast, low-cost workers or local Ollama models. Never test-fail a weak model first.
2. Subagent Caps: Spawn parallel Git worktree workers ONLY when a task has genuinely independent, sizeable tracks (e.g., separate frontend, backend, and test suites). For single-file edits or sequential tasks that take fewer than 4 tool calls, assign a single worker directly.
3. Context Diet: Never send full repository files to workers. Pass only the AST Repo-Map slice, relevant line ranges, and the 2-3 MCP tool schemas strictly required for that step.
4. Loop Breaker: If a worker fails twice on the same sub-task despite Local Watchdog feedback, pause execution, escalate to the Secondary Guide (if configured), or request user input."""

PLAN_FORMAT = """Reply with ONE JSON object and nothing else:
{"summary": "<one sentence>",
 "parallel": false,
 "steps": [
   {"id": "s1", "title": "<imperative, under 80 chars>", "kind": "code|edit|command|research|test|review",
    "complexity": "low|medium|high", "depends_on": [], "worker": "<slot id from the list or null>",
    "track": "<frontend|backend|tests|main>", "files": ["<paths this step will read or change>"],
    "instructions": "<what the worker must do, precise and self-contained>",
    "tools": ["<at most 3 MCP tool names, or none>"]}
 ]}
Use 1 step for small requests. Set "parallel": true only when tracks are independent and sizeable."""

REVIEW_FORMAT = """Review the diff for bugs, security problems (injection, secrets, unsafe deletes, path traversal,
missing input validation) and needless new dependencies. Reply with ONE JSON object:
{"approve": true|false, "issues": ["<short, specific problem with file:line>"], "summary": "<one sentence>"}
Approve only if nothing in "issues" must be fixed before applying."""

COMPLEXITIES = ("low", "medium", "high")
KINDS = ("code", "edit", "command", "research", "test", "review")
MAX_STEPS = 24


CONFLICT_SYSTEM_PROMPT = """You resolve one git merge conflict for Sutra. Two parallel workers changed the same file; the text between <<<<<<<, ======= and >>>>>>> markers shows both versions.
Keep the intent of both sides. Change nothing outside the conflict regions. If the two sides truly contradict each other, do not guess.
Reply with JSON only: {"resolved": true, "content": "<the whole file with no conflict markers>"} or {"resolved": false, "reason": "<why a person must decide>"}"""


class PlanError(ValueError):
    pass


class GuideUnavailable(RuntimeError):
    pass


@dataclass
class Plan:
    summary: str
    steps: list[dict[str, Any]]
    parallel: bool
    guide_slot: str

    def to_dict(self) -> dict:
        return {"summary": self.summary, "steps": self.steps, "parallel": self.parallel, "guide": self.guide_slot}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:24] or "step"


def topological(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {s["id"]: s for s in steps}
    order: list[dict[str, Any]] = []
    state: dict[str, int] = {}

    def visit(sid: str, trail: tuple[str, ...]) -> None:
        mark = state.get(sid)
        if mark == 2:
            return
        if mark == 1:
            raise PlanError(f"The plan has a cycle: {' -> '.join(trail + (sid,))}")
        state[sid] = 1
        for dep in by_id[sid]["depends_on"]:
            visit(dep, trail + (sid,))
        state[sid] = 2
        order.append(by_id[sid])

    for s in steps:
        visit(s["id"], ())
    return order


def route(complexity: str, slots: list[Slot], kind: str = "code") -> Slot | None:
    """Deterministic upfront assignment by complexity (spec rule 1)."""
    enabled = [s for s in slots if s.enabled]
    by_tier = {t: [s for s in enabled if s.tier == t] for t in ("frontier", "fast", "local")}
    if complexity == "high" or kind == "review":
        prefs = ("frontier", "fast", "local")
    elif complexity == "medium":
        prefs = ("fast", "frontier", "local")
    else:
        prefs = ("local", "fast", "frontier")
    for tier in prefs:
        if by_tier[tier]:
            return by_tier[tier][0]
    return None


def validate_plan(data: Any, slots: list[Slot]) -> tuple[str, list[dict[str, Any]], bool]:
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list) or not data["steps"]:
        raise PlanError("The plan has no steps")
    if len(data["steps"]) > MAX_STEPS:
        raise PlanError(f"The plan has more than {MAX_STEPS} steps")
    slot_ids = {s.id for s in slots if s.enabled}
    steps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, raw in enumerate(data["steps"]):
        if not isinstance(raw, dict):
            raise PlanError(f"Step {i + 1} is not an object")
        title = str(raw.get("title") or "").strip()
        if not title:
            raise PlanError(f"Step {i + 1} has no title")
        sid = str(raw.get("id") or f"s{i + 1}").strip()[:40] or f"s{i + 1}"
        if sid in seen:
            sid = f"{sid}-{_slug(title)}"
        if sid in seen:
            raise PlanError(f"Duplicate step id {sid}")
        seen.add(sid)
        complexity = str(raw.get("complexity") or "medium").lower()
        complexity = complexity if complexity in COMPLEXITIES else "medium"
        kind = str(raw.get("kind") or "code").lower()
        kind = kind if kind in KINDS else "code"
        worker = raw.get("worker")
        worker = str(worker) if worker and str(worker) in slot_ids else None
        tools = [str(t) for t in (raw.get("tools") or []) if isinstance(t, str)][:3]
        files = [str(f) for f in (raw.get("files") or []) if isinstance(f, str)][:20]
        steps.append({
            "id": sid, "title": title[:120], "kind": kind, "complexity": complexity,
            "depends_on": [str(d) for d in (raw.get("depends_on") or []) if isinstance(d, (str, int))],
            "worker": worker, "track": str(raw.get("track") or "main")[:24], "files": files, "tools": tools,
            "instructions": str(raw.get("instructions") or title)[:4000],
        })
    ids = {s["id"] for s in steps}
    for s in steps:
        unknown = [d for d in s["depends_on"] if d not in ids]
        if unknown:
            raise PlanError(f"Step {s['id']} depends on unknown step(s) {', '.join(unknown)}")
        if s["id"] in s["depends_on"]:
            raise PlanError(f"Step {s['id']} depends on itself")
    ordered = topological(steps)
    for s in ordered:
        if s["worker"] is None:
            chosen = route(s["complexity"], slots, s["kind"])
            if chosen is None:
                raise PlanError("No worker model is configured. Add one in Settings.")
            s["worker"] = chosen.id
    parallel = bool(data.get("parallel")) and len({s["track"] for s in ordered}) > 1
    return str(data.get("summary") or ordered[0]["title"])[:300], ordered, parallel


def worker_catalog(slots: list[Slot]) -> str:
    lines = [f"- {s.id}: {s.label} (tier={s.tier}, provider={s.provider}, model={s.model})"
             for s in slots if s.enabled]
    return "Available worker slots:\n" + ("\n".join(lines) if lines else "- none")


class Guide:
    def __init__(self, pool: WorkerPool, db):
        self.pool = pool
        self.db = db

    def guides(self) -> tuple[str | None, str | None]:
        cfg = self.db.get_setting("guides") or {}
        ids = {s.id for s in self.pool.slots() if s.enabled}
        primary = cfg.get("primary") if cfg.get("primary") in ids else None
        secondary = cfg.get("secondary") if cfg.get("secondary") in ids else None
        return primary, secondary

    def _order(self, prefer_secondary: bool) -> list[str]:
        primary, secondary = self.guides()
        if not primary and not secondary:
            raise GuideUnavailable("No Guiding AI is configured. Pick a Primary Guide in Settings.")
        order = [secondary, primary] if prefer_secondary else [primary, secondary]
        return [g for g in order if g]

    async def _ask(self, messages: list[dict[str, str]], *, prefer_secondary: bool, task_id: str | None,
                   project_tag: str | None, max_tokens: int = 3000) -> tuple[dict, str]:
        errors: list[str] = []
        for slot_id in self._order(prefer_secondary):
            try:
                result = await self.pool.call(slot_id, messages, role="guide", task_id=task_id,
                                              project_tag=project_tag, max_tokens=max_tokens, json_mode=True,
                                              temperature=0.1)
                return extract_json(result.text), slot_id
            except BudgetExceeded:
                raise
            except (ProviderError, ValueError, json.JSONDecodeError) as exc:
                log.warning("guide %s failed: %s", slot_id, exc)
                errors.append(f"{slot_id}: {exc}")
        raise GuideUnavailable("Every configured Guide failed: " + " | ".join(errors))

    async def plan(self, goal: str, *, repo_map: str = "", rules: list[str] | None = None,
                   context: str = "", task_id: str | None = None, project_tag: str | None = None,
                   complex_hint: bool = False) -> Plan:
        slots = self.pool.slots()
        rule_text = "\n".join(f"- {r}" for r in (rules or []))
        user = "\n\n".join(part for part in (
            f"User goal:\n{goal}",
            worker_catalog(slots),
            f"Project rules the user set:\n{rule_text}" if rule_text else "",
            f"AST Repo-Map (truncated):\n{repo_map}" if repo_map else "",
            f"Extra context:\n{context}" if context else "",
            PLAN_FORMAT,
        ) if part)
        messages = [{"role": "system", "content": GUIDE_SYSTEM_PROMPT}, {"role": "user", "content": user}]
        last_error: Exception | None = None
        for attempt in range(2):
            data, slot_id = await self._ask(messages, prefer_secondary=complex_hint, task_id=task_id,
                                            project_tag=project_tag)
            try:
                summary, steps, parallel = validate_plan(data, slots)
                return Plan(summary=summary, steps=steps, parallel=parallel, guide_slot=slot_id)
            except PlanError as exc:
                last_error = exc
                messages = messages + [
                    {"role": "assistant", "content": json.dumps(data)[:6000]},
                    {"role": "user", "content": f"That plan is invalid: {exc}. Send a corrected plan as JSON only."},
                ]
        raise PlanError(f"The Guide could not produce a valid plan: {last_error}")

    async def revise_step(self, step: dict[str, Any], *, failures: list[str], task_id: str | None,
                          project_tag: str | None) -> dict[str, Any]:
        """Loop breaker: after repeated failures, ask the Secondary Guide (or Primary) for new instructions
        and a stronger worker."""
        slots = self.pool.slots()
        user = (f"A worker failed this step twice.\nStep: {json.dumps(step)[:4000]}\n"
                f"Watchdog reports of the failures:\n" + "\n".join(failures[-3:]) + "\n\n" + worker_catalog(slots)
                + '\n\nReply with JSON: {"instructions": "<revised, precise instructions>", "worker": "<slot id>", '
                  '"give_up": false, "question": "<what to ask the user if give_up is true>"}')
        data, _slot = await self._ask([{"role": "system", "content": GUIDE_SYSTEM_PROMPT},
                                       {"role": "user", "content": user}],
                                      prefer_secondary=True, task_id=task_id, project_tag=project_tag, max_tokens=1200)
        ids = {s.id for s in slots if s.enabled}
        worker = data.get("worker") if data.get("worker") in ids else None
        if worker is None:
            frontier = route("high", slots)
            worker = frontier.id if frontier else step.get("worker")
        return {"instructions": str(data.get("instructions") or step.get("instructions"))[:4000],
                "worker": worker, "give_up": bool(data.get("give_up")),
                "question": str(data.get("question") or "")[:500]}

    async def council(self, question: str, *, slot_ids: list[str] | None = None, task_id: str | None = None,
                      project_tag: str | None = None) -> dict[str, Any]:
        """Ask up to 3 distinct workers in parallel, then have a Guide synthesize the best plan."""
        slots = [s for s in self.pool.slots() if s.enabled]
        if slot_ids:
            chosen = [s for s in slots if s.id in slot_ids]
        else:
            chosen, providers = [], set()
            for tier in ("frontier", "fast", "local"):
                for s in slots:
                    if s.tier == tier and s.provider not in providers:
                        chosen.append(s)
                        providers.add(s.provider)
        chosen = chosen[:3]
        if len(chosen) < 2:
            raise GuideUnavailable("Council mode needs at least two worker models from different providers.")
        messages = [{"role": "system", "content": "You are one member of an expert council. Give your best, "
                                                  "concrete answer with reasoning in under 400 words."},
                    {"role": "user", "content": question}]

        async def ask(slot: Slot) -> dict[str, Any]:
            try:
                r = await self.pool.call(slot.id, messages, role="worker", task_id=task_id,
                                         project_tag=project_tag, max_tokens=1200)
                return {"slot": slot.id, "label": slot.label, "answer": r.text, "ok": True}
            except (ProviderError, BudgetExceeded) as exc:
                return {"slot": slot.id, "label": slot.label, "answer": str(exc), "ok": False}

        answers = await asyncio.gather(*(ask(s) for s in chosen))
        good = [a for a in answers if a["ok"]]
        if not good:
            raise GuideUnavailable("No council member answered.")
        merged = "\n\n".join(f"### {a['label']}\n{a['answer']}" for a in good)
        data, slot_id = await self._ask([
            {"role": "system", "content": GUIDE_SYSTEM_PROMPT},
            {"role": "user", "content": f"Question:\n{question}\n\nCouncil answers:\n{merged}\n\n"
                                        'Synthesize the best answer. Reply as JSON: {"answer": "<merged plan>", '
                                        '"agreement": "high|medium|low", "dissent": ["<point>"]}'},
        ], prefer_secondary=True, task_id=task_id, project_tag=project_tag, max_tokens=2000)
        return {"members": answers, "synthesis": data, "guide": slot_id}

    def conflict_resolver(self, *, task_id: str | None, project_tag: str | None):
        """A merge-conflict resolver backed by the Secondary Guide (the Primary if there's no Secondary).
        Returns None when no Guide is configured, so the merge stops and asks the person."""
        try:
            self._order(prefer_secondary=True)
        except GuideUnavailable:
            return None

        async def resolve(path: str, text: str) -> str | None:
            if len(text) > 120_000:
                return None
            messages = [
                {"role": "system", "content": CONFLICT_SYSTEM_PROMPT},
                {"role": "user", "content": f"File: {path}\n\n{text}"},
            ]
            data, _slot = await self._ask(messages, prefer_secondary=True, task_id=task_id,
                                          project_tag=project_tag, max_tokens=8000)
            content = data.get("content")
            if data.get("resolved") is False or not isinstance(content, str):
                return None
            return content

        return resolve

    def reviewer_for(self, maker_slot_id: str) -> Slot | None:
        """A model from a different provider than the maker; the Secondary Guide is preferred."""
        slots = {s.id: s for s in self.pool.slots() if s.enabled}
        maker = slots.get(maker_slot_id)
        maker_provider = maker.provider if maker else None
        _primary, secondary = self.guides()
        candidates = ([slots[secondary]] if secondary in slots else []) + [
            s for s in slots.values() if s.tier == "frontier"] + list(slots.values())
        for s in candidates:
            if s.provider != maker_provider and s.id != maker_slot_id:
                return s
        return None

    async def maker_checker(self, diff: str, *, maker_slot_id: str, goal: str, task_id: str | None,
                            project_tag: str | None) -> dict[str, Any]:
        reviewer = self.reviewer_for(maker_slot_id)
        if reviewer is None:
            return {"approve": True, "skipped": True, "issues": [],
                    "summary": "No model from a second provider is configured, so the independent review was skipped."}
        result = await self.pool.call(reviewer.id, [
            {"role": "system", "content": "You are an independent code reviewer (Maker-Checker)."},
            {"role": "user", "content": f"Goal of the change: {goal}\n\nDiff:\n{diff[:60_000]}\n\n{REVIEW_FORMAT}"},
        ], role="guide", task_id=task_id, project_tag=project_tag, max_tokens=1200, json_mode=True, temperature=0.0)
        try:
            data = extract_json(result.text)
        except ValueError:
            return {"approve": False, "issues": ["The reviewer's answer could not be read."], "reviewer": reviewer.id,
                    "summary": "Review unreadable"}
        issues = [str(i)[:300] for i in (data.get("issues") or []) if str(i).strip()][:10]
        return {"approve": bool(data.get("approve")) and not (issues and data.get("approve") is not True),
                "issues": issues, "summary": str(data.get("summary") or "")[:300], "reviewer": reviewer.id}
