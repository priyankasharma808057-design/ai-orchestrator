"""Tier 2: the Guider AI dispatches one cloud worker and the Thin Local Executor does the work.

The Guider is a manager, not a worker: it reads the (masked) request, picks the worker
role and writes the worker's brief. It never edits files itself.

Worker roles (Settings > Guider AI & Models):

* fast     - files, documents and research (Gemini Flash by default; web search through
             Tavily or Brave, DuckDuckGo when no key is set)
* deep     - coding (Claude Sonnet, OpenAI or DeepSeek)
* fallback - used when the chosen worker is offline, out of budget or has no key

The worker replies with one JSON action per turn; tools/workspace_tools.py runs it inside
the project's Path Jail and sends back masked output. A failing verify_build gets two
auto-heal turns, then the run stops and says what is still broken. Progress goes to the
Aurora HUD as plain sentences ("Editing app.py"), and the final report is written in the
person's own language (Hinglish stays Hinglish).
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from typing import Any, Awaitable, Callable

from core.llm_lifecycle import extract_json
from core.providers import ProviderError
from core.watchdog import Redactor
from tools.workspace_tools import WorkspaceTools, tools_prompt

log = logging.getLogger("engine.dispatch")

MAX_STEPS = 14
MAX_HEALS = 2
Emit = Callable[[dict[str, Any]], Awaitable[None]]

GUIDER_PROMPT = """You are Sutra's Guider: a manager, not a worker. You never do the task yourself.
Read the person's request and reply with ONE JSON object:
{"role": "fast" | "deep", "brief": "<self-contained instructions for the worker>",
 "needs_files": true | false, "spoken_brief": "<one short sentence saying what will happen>"}
Choose "deep" for writing, fixing or refactoring code; "fast" for files, documents, research and questions.
Secrets in the request appear as {{SECRET_n}}; keep them as written."""

WORKER_PROMPT = """You are a Sutra worker. A local executor runs your tools on the person's PC.
Work in small steps, read before you edit, keep edits minimal, and run verify_build after code changes.
{tools}
{memory}
Write the "final" report for a non-technical person: 2-4 short sentences, no jargon, in this language: {language}."""

PROGRESS = {
    "list_tree": "Looking through your files",
    "search_code": "Searching your code",
    "read_file_lines": "Reading {path}",
    "move_or_rename_batch": "Moving files",
    "apply_patch": "Editing {path}",
    "create_file": "Creating {path}",
    "web_search": "Searching the web",
    "verify_build": "Checking that everything still works",
}
_HINGLISH = re.compile(r"\b(hai|hain|karo|kar|kya|mujhe|mera|meri|bhejo|bhej|ko|ka|ki|ke|nahi|aur|kaise|kyun|"
                       r"batao|dikhao|chahiye|wala|wali|pe|par|se)\b", re.I)


def detect_language(text: str) -> str:
    if re.search(r"[ऀ-ॿ]", text):
        return "Hindi (Devanagari script)"
    if len(_HINGLISH.findall(text)) >= 2:
        return "Hinglish (Hindi in Latin script, like the request)"
    return "English"


def pick_role(request: str) -> str:
    return "deep" if re.search(r"\b(code|bug|fix|refactor|function|compile|build|error|test|api|script|class|"
                               r"python|javascript|typescript|rust|react)\b", request, re.I) else "fast"


def progress_text(tool: str, args: dict[str, Any]) -> str:
    text = PROGRESS.get(tool, "Working")
    path = str(args.get("path") or "").replace("\\", "/").split("/")[-1] or "a file"
    return text.format(path=path)


class GuiderDispatcher:
    def __init__(self, *, pool, guide, settings: Callable[[], dict[str, Any]], emit: Emit | None = None,
                 memory: Callable[[str], list[str]] | None = None):
        self.pool = pool
        self.guide = guide
        self._settings = settings
        self._emit = emit
        self._memory = memory or (lambda _text: [])
        self.runs: dict[str, dict[str, Any]] = {}

    # --- configuration ------------------------------------------------------------------
    def slots(self) -> dict[str, str | None]:
        s = self._settings()
        primary, _secondary = self.guide.guides()
        enabled = [x.id for x in self.pool.slots() if x.enabled]

        def ok(sid: Any) -> str | None:
            return sid if sid in enabled else None
        return {"guider": ok(s.get("guider_slot")) or ok(primary),
                "fast": ok(s.get("worker_fast_slot")), "deep": ok(s.get("worker_deep_slot")),
                "fallback": ok(s.get("worker_fallback_slot")) or (enabled[0] if enabled else None)}

    def ready(self) -> tuple[bool, str]:
        slots = self.slots()
        if not any(slots.values()):
            return False, "Add a cloud model in Settings > Guider AI & Models to handle bigger requests."
        return True, "ok"

    async def _progress(self, run_id: str, text: str, **extra: Any) -> None:
        run = self.runs.get(run_id)
        if run is not None:
            run["steps"].append({"t": time.time(), "text": text})
        if self._emit:
            await self._emit({"type": "aurora.progress", "run": run_id, "text": text, **extra})

    async def _call(self, slot: str, messages: list[dict[str, str]], *, role: str, run_id: str) -> str:
        result = await self.pool.call(slot, messages, role=role, task_id=f"aurora:{run_id}", max_tokens=2048,
                                      temperature=0.2, json_mode=False)
        return result.text

    # --- the run ----------------------------------------------------------------------
    async def dispatch(self, request: str, *, tools: WorkspaceTools | None = None,
                       web_only: Callable[..., Awaitable[list[dict[str, str]]]] | None = None) -> dict[str, Any]:
        ok, why = self.ready()
        if not ok:
            return {"status": "blocked", "summary": why, "changed": []}
        run_id = uuid.uuid4().hex[:10]
        self.runs[run_id] = {"id": run_id, "request": request[:500], "steps": [], "started": time.time()}
        slots = self.slots()
        redactor = tools.redactor if tools else Redactor(placeholder="{{{{SECRET_{n}}}}}")
        masked = tools.mask(request) if tools else redactor.redact(request).text
        language = detect_language(request)
        await self._progress(run_id, "Planning the work", state="delegating")

        role, brief, spoken = pick_role(request), masked, ""
        if slots["guider"]:
            try:
                text = await self._call(slots["guider"], [{"role": "system", "content": GUIDER_PROMPT},
                                                         {"role": "user", "content": masked}],
                                        role="guide", run_id=run_id)
                plan = extract_json(text)
                role = plan.get("role") if plan.get("role") in ("fast", "deep") else role
                brief = str(plan.get("brief") or masked)[:6000]
                spoken = str(plan.get("spoken_brief") or "")[:200]
            except (ProviderError, ValueError, json.JSONDecodeError) as exc:
                log.info("Guider unavailable, routing by keywords: %s", exc)

        worker = slots[role] or slots["fallback"]
        if not worker:
            return {"status": "blocked", "summary": "No worker model is set up for this kind of request.",
                    "changed": [], "run": run_id}
        rules = self._memory(request)
        memory = ("The person's standing rules:\n" + "\n".join(f"- {r}" for r in rules)) if rules else ""
        executor = tools
        tool_list = tools_prompt() if executor else (
            'Tools (reply with ONE JSON object per turn):\n  {"tool": "web_search", "args": {"query": "..."}}\n'
            '  {"final": "<short report>"}')
        messages = [{"role": "system", "content": WORKER_PROMPT.format(tools=tool_list, memory=memory,
                                                                        language=language)},
                    {"role": "user", "content": brief}]
        heals = 0
        switched = False
        summary, status = "", "done"
        for _step in range(MAX_STEPS):
            try:
                reply = await self._call(worker, messages, role="worker", run_id=run_id)
            except ProviderError as exc:
                if not switched and slots["fallback"] and slots["fallback"] != worker:
                    worker, switched = slots["fallback"], True
                    await self._progress(run_id, "Switching to the backup model")
                    continue
                status, summary = "blocked", f"The cloud model could not be reached ({exc})."
                break
            messages.append({"role": "assistant", "content": reply})
            try:
                action = extract_json(reply)
            except ValueError:
                messages.append({"role": "user", "content": "Reply with ONE JSON object: a tool call or a final."})
                continue
            if "final" in action:
                summary = str(action.get("final") or "")
                break
            name = str(action.get("tool") or "")
            args = action.get("args") if isinstance(action.get("args"), dict) else {}
            await self._progress(run_id, progress_text(name, args))
            if executor is not None:
                result = await executor.call(name, args)
            elif name == "web_search" and web_only is not None:
                hits = await web_only(str(args.get("query") or ""), 5)
                result = {"ok": True, "output": redactor.redact(json.dumps(hits, ensure_ascii=False)).text}
            else:
                result = {"ok": False, "output": "Only web_search is available for this request."}
            feedback = result["output"]
            if name == "verify_build" and executor is not None:
                passed = '"passed": true' in feedback
                if not passed:
                    heals += 1
                    if heals > MAX_HEALS:
                        status = "blocked"
                        summary = "The build still fails after two repair attempts, so Sutra stopped."
                        break
                    feedback += f"\nThe build failed. Fix the cause (repair attempt {heals} of {MAX_HEALS})."
            messages.append({"role": "user", "content": f"Result of {name}: {feedback}"})
        else:
            status, summary = "blocked", "The worker used every step without finishing."
        if executor is not None:
            summary = executor.unmask(summary)
        report = {"status": status, "summary": summary.strip(), "spoken_brief": spoken, "role": role,
                  "changed": sorted(set(executor.changed)) if executor else [],
                  "undo": bool(executor and executor.baseline), "run": run_id, "language": language}
        self.runs[run_id]["report"] = report
        await self._progress(run_id, "Done" if status == "done" else "Stopped", state="success" if status == "done"
                             else "blocked")
        return report
