"""Task runner: Guide plan -> Workers -> Watchdog -> checkpoints, end to end.

For each step of the Guide's DAG (in dependency order) a worker model gets a small,
targeted context and answers with JSON actions. Reads run immediately (GREEN);
edits are turned into a diff, optionally reviewed by a model from another provider
(Maker-Checker), then applied through the sandbox, so every RED action still stops
at the Allow / Deny gate. Commands run through the same scanner. The Local
Watchdog compresses every result before the next turn, and every step outcome is
checkpointed to SQLite (plus a Git commit when the project is a repository).

Loop breaker: a step that fails twice goes to the Secondary Guide for revised
instructions and a stronger worker; if that fails too, the task pauses and asks
the person.
"""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from core.guide import Guide, GuideUnavailable, PlanError
from core.llm_lifecycle import extract_json
from core.providers import Offline, ProviderError
from core.test_counts import test_counts
from core.watchdog import Watchdog
from core.worker_pool import AllKeysLimited, BudgetExceeded, WorkerPool
from db.checkpoint import Checkpoints
from workspace.sandbox import PermissionDenied, Sandbox, SandboxError

log = logging.getLogger("engine.tasks")

MAX_TURNS = 6
MAX_ATTEMPTS = 2
READ_LIMIT_CHARS = 24_000

WORKER_SYSTEM_PROMPT = """You are a coding Worker inside a local multi-agent orchestrator. You act only through JSON actions,
inside the user's project folder. Paths are relative to the project root.

Reply with ONE JSON object and nothing else:
{"actions": [
   {"type": "read", "path": "src/app.ts", "start": 1, "end": 120},
   {"type": "replace", "path": "src/app.ts", "find": "<exact existing text>", "replace": "<new text>"},
   {"type": "write", "path": "src/new_file.ts", "content": "<complete file content>"},
   {"type": "delete", "paths": ["old.txt"], "reason": "<why>"},
   {"type": "command", "command": "npm test"},
   {"type": "mcp", "server": "<server>", "tool": "<tool>", "arguments": {}}
 ],
 "summary": "<one sentence on what you did or need>",
 "done": true}

Rules:
- Read only the line ranges you need. Prefer "replace" for small edits; use "write" for new files or full rewrites.
- Deletes and risky commands pause for the user's approval; never try to work around a denial.
- Set "done": true only when the step's goal is met (and its tests pass, if it has any).
- If you only need to read first, send just read actions with "done": false.
- Use "mcp" actions only for the MCP tools listed in your step, with arguments that match their schema."""

Emit = Callable[[dict[str, Any]], Awaitable[None]]


class ContextProvider(Protocol):
    def repo_map(self, project_root: str, files: list[str] | None = None) -> str: ...


class VersionControl(Protocol):
    async def snapshot(self, project_root: str, message: str) -> str | None: ...


@dataclass
class StepOutcome:
    ok: bool
    summary: str
    reports: list[dict] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    diff: str = ""
    commit: str | None = None
    turns: int = 0


class TaskPaused(Exception):
    def __init__(self, reason: str, *, status: str = "paused", question: str | None = None):
        super().__init__(reason)
        self.status = status
        self.question = question


def unified_diff(path: str, before: str | None, after: str | None) -> str:
    a = (before or "").splitlines(keepends=True)
    b = (after or "").splitlines(keepends=True)
    return "".join(difflib.unified_diff(a, b, fromfile="/dev/null" if before is None else f"a/{path}",
                                        tofile="/dev/null" if after is None else f"b/{path}"))


def _numbered(text: str, start: int = 1, end: int | None = None) -> str:
    lines = text.splitlines()
    start = max(1, start)
    end = len(lines) if end is None else min(len(lines), end)
    body = "\n".join(f"{i:>5} | {lines[i - 1]}" for i in range(start, end + 1))
    return body[:READ_LIMIT_CHARS]


class Orchestrator:
    def __init__(
        self,
        *,
        db,
        pool: WorkerPool,
        guide: Guide,
        watchdog: Watchdog,
        checkpoints: Checkpoints,
        sandbox_for: Callable[[str], Sandbox],
        emit: Emit,
        context: ContextProvider | None = None,
        vcs: VersionControl | None = None,
        worker_rules: Callable[[str], str] | None = None,
        parallel_runner: Callable[..., Awaitable[dict[str, StepOutcome]]] | None = None,
        review_diff: Callable[[str, str], Awaitable[dict]] | None = None,
        tools: Any = None,                      # McpHub: select(text, k), prompt_block(tools), call(...)
        tools_per_step: Callable[[], int] | None = None,
    ):
        self.db = db
        self.pool = pool
        self.guide = guide
        self.watchdog = watchdog
        self.cp = checkpoints
        self.sandbox_for = sandbox_for
        self.emit = emit
        self.context = context
        self.vcs = vcs
        self.worker_rules = worker_rules
        self.parallel_runner = parallel_runner
        self.review_diff = review_diff
        self.tools = tools
        self.tools_per_step = tools_per_step or (lambda: 3)
        self._step_tools: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._running: dict[str, asyncio.Task] = {}
        self._cancel: dict[str, asyncio.Event] = {}

    # --- public API ---------------------------------------------------------------
    def is_running(self, task_id: str) -> bool:
        t = self._running.get(task_id)
        return t is not None and not t.done()

    async def start(self, *, project_id: str, prompt: str, project_tag: str = "Personal",
                    council: bool = False, maker_checker: bool | None = None) -> dict:
        primary, secondary = self.guide.guides()
        if not primary and not secondary:
            raise GuideUnavailable("Pick a Primary Guide in Settings before starting a task.")
        task = self.cp.create_task(project_id=project_id, prompt=prompt, primary_guide=primary or secondary,
                                   secondary_guide=secondary if primary else None, project_tag=project_tag)
        options = {"council": council, "maker_checker": maker_checker}
        self.db.set_setting(f"task_options:{task['id']}", options)
        await self._event(task["id"], "created", task=task)
        self._launch(task["id"])
        return task

    def resume(self, task_id: str) -> None:
        if self.is_running(task_id):
            return
        self._launch(task_id)

    def cancel(self, task_id: str) -> bool:
        ev = self._cancel.get(task_id)
        if ev is None:
            return False
        ev.set()
        t = self._running.get(task_id)
        if t and not t.done():
            t.cancel()
        return True

    async def answer(self, task_id: str, step_id: str, text: str) -> None:
        """The person's answer to a paused step: appended to its instructions, then the task resumes."""
        steps = {s["step_id"]: s for s in self.cp.steps(task_id)}
        if step_id not in steps:
            raise KeyError(step_id)
        note = self.db.get_setting(f"step_notes:{task_id}") or {}
        note.setdefault(step_id, []).append(text[:4000])
        self.db.set_setting(f"step_notes:{task_id}", note)
        self.cp.update_step(task_id, step_id, status="pending")
        self.cp.set_status(task_id, "running")
        self.resume(task_id)

    # --- internals ------------------------------------------------------------------
    def _launch(self, task_id: str) -> None:
        self._cancel[task_id] = asyncio.Event()
        self._running[task_id] = asyncio.create_task(self._run(task_id), name=f"task-{task_id}")

    async def _event(self, task_id: str, kind: str, **data: Any) -> None:
        await self.emit({"type": "task.update", "task_id": task_id, "event": kind, **data})

    async def _run(self, task_id: str) -> None:
        try:
            task = self.cp.task(task_id)
            project = self.db.query_one("SELECT * FROM projects WHERE id = ?", (task["project_id"],))
            if project is None:
                raise TaskPaused("The project folder for this task was removed.", status="failed")
            options = self.db.get_setting(f"task_options:{task_id}") or {}
            if not self.cp.steps(task_id):
                await self._plan(task, project, options)
            self.cp.set_status(task_id, "running")
            await self._event(task_id, "status", status="running")
            await self._execute(task, project, options)
            self.cp.set_status(task_id, "completed")
            await self._event(task_id, "status", status="completed", task=self.cp.task(task_id))
        except TaskPaused as exc:
            self.cp.set_status(task_id, exc.status)
            await self._event(task_id, "status", status=exc.status, reason=str(exc), question=exc.question)
        except asyncio.CancelledError:
            self.cp.set_status(task_id, "cancelled")
            await self._event(task_id, "status", status="cancelled")
        except Exception as exc:  # last-resort guard: never leave a task stuck in "running"
            log.exception("task %s failed", task_id)
            self.cp.set_status(task_id, "failed")
            await self._event(task_id, "status", status="failed", reason=str(exc))
        finally:
            self._running.pop(task_id, None)
            self._cancel.pop(task_id, None)

    def _rules(self, project: dict) -> list[str]:
        try:
            return [str(r) for r in json.loads(project.get("learned_rules_json") or "[]")]
        except json.JSONDecodeError:
            return []

    async def _plan(self, task: dict, project: dict, options: dict) -> None:
        repo_map = self.context.repo_map(project["root_path"]) if self.context else ""
        extra = ""
        try:
            if options.get("council"):
                council = await self.guide.council(task["prompt"], task_id=task["id"], project_tag=task["project_tag"])
                extra = "Council synthesis:\n" + json.dumps(council["synthesis"])[:6000]
                await self._event(task["id"], "council", council=council)
            plan = await self.guide.plan(task["prompt"], repo_map=repo_map, rules=self._rules(project), context=extra,
                                         task_id=task["id"], project_tag=task["project_tag"])
        except BudgetExceeded as exc:
            await self.emit({"type": "budget.paused", "reason": str(exc)})
            raise TaskPaused(str(exc)) from exc
        except (Offline, AllKeysLimited) as exc:
            raise TaskPaused(f"Waiting for the network or rate limits: {exc}") from exc
        except (GuideUnavailable, PlanError) as exc:
            raise TaskPaused(str(exc), status="failed") from exc
        self.cp.save_plan(task["id"], plan.steps)
        self.db.set_setting(f"task_plan:{task['id']}", plan.to_dict())
        await self._event(task["id"], "plan", plan=plan.to_dict())

    async def _execute(self, task: dict, project: dict, options: dict) -> None:
        task_id = task["id"]
        plan = self.db.get_setting(f"task_plan:{task_id}") or {}
        pending = self.cp.resume_point(task_id)
        if not pending:
            return
        started = any(s["status"] in ("completed", "skipped") for s in self.cp.steps(task_id))
        before_task = getattr(self.vcs, "before_task", None)
        if before_task is not None and not started:
            await before_task(project["root_path"], task["prompt"])
        if plan.get("parallel") and self.parallel_runner is not None and len({s.get("track") for s in plan.get("steps", [])}) > 1:
            await self.parallel_runner(self, task, project, options, pending)
            return
        done = {s["step_id"] for s in self.cp.steps(task_id) if s["status"] in ("completed", "skipped")}
        plan_steps = {s["id"]: s for s in plan.get("steps", [])}
        for row in pending:
            if self._cancel.get(task_id) and self._cancel[task_id].is_set():
                raise asyncio.CancelledError()
            step = {**plan_steps.get(row["step_id"], {}), "id": row["step_id"], "worker": row["worker_slot"]}
            missing = [d for d in row["depends_on"] if d not in done]
            if missing:
                raise TaskPaused(f"Step {row['step_id']} is waiting on {', '.join(missing)}", status="failed")
            await self.run_step(task, project, step, row["step_index"], options)
            done.add(row["step_id"])

    async def run_step(self, task: dict, project: dict, step: dict, step_index: int, options: dict,
                       *, sandbox: Sandbox | None = None, branch: str | None = None) -> StepOutcome:
        task_id = task["id"]
        sandbox = sandbox or self.sandbox_for(project["id"])
        failures: list[str] = []
        notes = (self.db.get_setting(f"step_notes:{task_id}") or {}).get(step["id"], [])
        attempts = 0
        while True:
            attempts += 1
            self.cp.update_step(task_id, step["id"], status="running", worker_slot=step["worker"], bump_attempts=True)
            await self._event(task_id, "step", step_id=step["id"], status="running", worker=step["worker"],
                              attempt=attempts)
            try:
                outcome = await self._attempt(task, project, step, sandbox, failures, notes, options)
            except BudgetExceeded as exc:
                self.cp.update_step(task_id, step["id"], status="pending")
                await self.emit({"type": "budget.paused", "reason": str(exc)})
                raise TaskPaused(str(exc)) from exc
            except (Offline, AllKeysLimited) as exc:
                self.cp.update_step(task_id, step["id"], status="pending")
                self.pool.enqueue(task_id=task_id, slot_id=step["worker"], payload={"step_id": step["id"]},
                                  error=str(exc))
                raise TaskPaused(f"Paused until the connection is back: {exc}") from exc
            except ProviderError as exc:
                outcome = StepOutcome(ok=False, summary=f"Model error: {exc}")
            if outcome.ok:
                commit = None
                if self.vcs is not None and outcome.changed:
                    commit = await self.vcs.snapshot(str(sandbox.root), f"[sutra] {step['title']}")
                outcome.commit = commit
                self.cp.record(task_id=task_id, step_index=step_index, worker_model=step["worker"],
                               action_type="edit" if outcome.changed else "command", status="completed",
                               report={"summary": outcome.summary, "reports": outcome.reports[-3:],
                                       "changed": outcome.changed}, commit=commit, branch=branch)
                self.cp.update_step(task_id, step["id"], status="completed",
                                    result={"summary": outcome.summary, "changed": outcome.changed, "commit": commit,
                                            "diff": outcome.diff[:20_000]})
                await self._event(task_id, "step", step_id=step["id"], status="completed", summary=outcome.summary,
                                  changed=outcome.changed, commit=commit, diff=outcome.diff[:20_000])
                return outcome
            failures.append(outcome.summary)
            self.cp.record(task_id=task_id, step_index=step_index, worker_model=step["worker"], action_type="edit",
                           status="failed", report={"summary": outcome.summary, "reports": outcome.reports[-3:]},
                           branch=branch)
            await self._event(task_id, "step", step_id=step["id"], status="failed", summary=outcome.summary,
                              attempt=attempts)
            if attempts == MAX_ATTEMPTS:
                try:
                    revised = await self.guide.revise_step(step, failures=failures, task_id=task_id,
                                                           project_tag=task["project_tag"])
                except (GuideUnavailable, ProviderError) as exc:
                    revised = {"give_up": True, "question": f"The step keeps failing ({exc}). How should I continue?"}
                if revised.get("give_up"):
                    return await self._ask_user(task_id, step, revised.get("question") or failures[-1])
                step = {**step, "instructions": revised["instructions"], "worker": revised["worker"]}
                await self._event(task_id, "step", step_id=step["id"], status="escalated", worker=step["worker"])
                continue
            if attempts > MAX_ATTEMPTS:
                return await self._ask_user(task_id, step, f"Step '{step['title']}' failed {attempts} times. "
                                                           f"Last error: {failures[-1]}. How should I continue?")

    async def _ask_user(self, task_id: str, step: dict, question: str) -> StepOutcome:
        self.cp.update_step(task_id, step["id"], status="awaiting_input")
        raise TaskPaused(f"Needs your input on '{step['title']}'", status="awaiting_input", question=question)

    def _step_prompt(self, task: dict, project: dict, step: dict, failures: list[str], notes: list[str]) -> str:
        parts = [f"Overall goal: {task['prompt']}", f"Your step ({step['id']}): {step['title']}",
                 f"Instructions:\n{step.get('instructions') or step['title']}"]
        rules = self._rules(project)
        if rules:
            parts.append("Project rules from the user:\n" + "\n".join(f"- {r}" for r in rules))
        if notes:
            parts.append("The user added:\n" + "\n".join(f"- {n}" for n in notes))
        if self.context is not None:
            slice_ = self.context.repo_map(project["root_path"], step.get("files") or None)
            if slice_:
                parts.append(f"Repo-Map slice:\n{slice_}")
        tools = self._step_tools.get((task["id"], step["id"])) or []
        if tools and self.tools is not None:
            parts.append(self.tools.prompt_block(tools))
        if failures:
            parts.append("Previous attempts failed. Watchdog reports:\n" + "\n".join(failures[-2:]))
        return "\n\n".join(parts)

    async def _attempt(self, task: dict, project: dict, step: dict, sandbox: Sandbox, failures: list[str],
                       notes: list[str], options: dict) -> StepOutcome:
        system = WORKER_SYSTEM_PROMPT
        if self.worker_rules is not None:
            extra = self.worker_rules(project["id"])
            if extra:
                system = f"{system}\n\n{extra}"
        if self.tools is not None:
            k = self.tools_per_step()
            try:
                chosen = self.tools.select(f"{step['title']} {step.get('instructions') or ''}", k) if k else []
            except Exception:  # noqa: BLE001 - tool discovery is optional context
                chosen = []
            self._step_tools[(task["id"], step["id"])] = chosen
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": self._step_prompt(task, project, step, failures, notes)}]
        outcome = StepOutcome(ok=False, summary="The worker did not finish the step")
        for turn in range(1, MAX_TURNS + 1):
            outcome.turns = turn
            result = await self.pool.call(step["worker"], messages, role="worker", task_id=task["id"],
                                          project_tag=task["project_tag"], max_tokens=8000, json_mode=True)
            try:
                reply = extract_json(result.text)
            except ValueError:
                messages += [{"role": "assistant", "content": result.text[:4000]},
                             {"role": "user", "content": "Reply with the JSON object only."}]
                continue
            actions = reply.get("actions") if isinstance(reply.get("actions"), list) else []
            feedback, step_ok = await self._apply(task, project, step, sandbox, actions, outcome, options)
            outcome.summary = str(reply.get("summary") or outcome.summary)[:300]
            if reply.get("done") and step_ok:
                outcome.ok = True
                return outcome
            messages += [{"role": "assistant", "content": json.dumps(reply)[:8000]},
                         {"role": "user", "content": "Results:\n" + ("\n".join(feedback) or "(no actions ran)")
                          + "\nContinue. Reply with JSON only."}]
            if reply.get("done") and not step_ok:
                outcome.summary = feedback[-1] if feedback else outcome.summary
        return outcome

    async def _apply(self, task: dict, project: dict, step: dict, sandbox: Sandbox, actions: list,
                     outcome: StepOutcome, options: dict) -> tuple[list[str], bool]:
        feedback: list[str] = []
        ok = True
        worker = step["worker"]
        # 1) reads
        for act in actions:
            if not isinstance(act, dict) or act.get("type") != "read":
                continue
            try:
                data = await sandbox.read_text(str(act.get("path", "")))
                start = int(act.get("start") or 1)
                end = int(act["end"]) if act.get("end") else None
                feedback.append(f"read {data['path']}:\n{_numbered(data['content'], start, end)}")
            except (SandboxError, PermissionDenied, ValueError) as exc:
                feedback.append(f"read {act.get('path')}: {exc}")
        # 2) edits -> one combined diff -> optional review -> apply
        edits: list[tuple[str, str | None, str]] = []
        for act in actions:
            if not isinstance(act, dict) or act.get("type") not in ("write", "replace"):
                continue
            path = str(act.get("path", "")).strip()
            try:
                current = None
                try:
                    current = (await sandbox.read_text(path))["content"]
                except SandboxError:
                    current = None
                if act["type"] == "write":
                    new = str(act.get("content", ""))
                else:
                    find = str(act.get("find", ""))
                    if current is None or not find or current.count(find) != 1:
                        why = "file not found" if current is None else (
                            "text not found" if not find or find not in current else "text appears more than once")
                        feedback.append(f"replace {path}: {why}; read the file and retry")
                        ok = False
                        continue
                    new = current.replace(find, str(act.get("replace", "")), 1)
                edits.append((path, current, new))
            except (SandboxError, PermissionDenied) as exc:
                feedback.append(f"{act['type']} {path}: {exc}")
                ok = False
        if edits:
            diff = "".join(unified_diff(p, before, after) for p, before, after in edits)
            report = await self.watchdog.inspect_diff(worker=worker, diff=diff)
            outcome.reports.append(report)
            if self.review_diff is not None:
                verdict = await self.review_diff(project["id"], diff)
                if verdict.get("issues"):
                    feedback.append("Code review notes: " + "; ".join(verdict["issues"][:5]))
                    if not verdict.get("approve", True):
                        ok = False
                        edits = []
            use_mc = options.get("maker_checker")
            if use_mc is None:
                use_mc = bool(self.db.get_setting("maker_checker"))
            if edits and use_mc:
                verdict = await self.guide.maker_checker(diff, maker_slot_id=worker, goal=step["title"],
                                                         task_id=task["id"], project_tag=task["project_tag"])
                await self._event(task["id"], "review", step_id=step["id"], verdict=verdict)
                if not verdict.get("approve"):
                    feedback.append("Independent review rejected the change: " + "; ".join(verdict.get("issues", [])))
                    ok = False
                    edits = []
            for path, _before, after in edits:
                try:
                    await sandbox.write_text(path, after)
                    if path not in outcome.changed:
                        outcome.changed.append(path)
                    feedback.append(f"wrote {path}")
                except (SandboxError, PermissionDenied) as exc:
                    feedback.append(f"write {path}: {exc}")
                    ok = False
            if edits:
                outcome.diff += diff
                feedback.append("Watchdog: " + Watchdog.for_guide(report))
        # 3) deletes and commands, in the order given
        for act in actions:
            if not isinstance(act, dict):
                continue
            if act.get("type") == "delete":
                paths = [str(p) for p in (act.get("paths") or []) if str(p).strip()]
                if not paths:
                    continue
                try:
                    await sandbox.delete(paths, reason=str(act.get("reason") or step["title"])[:300], task_id=task["id"])
                    outcome.changed.extend(p for p in paths if p not in outcome.changed)
                    feedback.append(f"moved to quarantine: {', '.join(paths)}")
                except PermissionDenied:
                    feedback.append(f"delete {', '.join(paths)}: the user denied it. Do not retry; continue without it.")
                except SandboxError as exc:
                    feedback.append(f"delete: {exc}")
                    ok = False
            elif act.get("type") == "command":
                command = str(act.get("command", "")).strip()
                if not command:
                    continue
                try:
                    res = await sandbox.run(command, timeout=float(self.db.get_setting("command_timeout") or 600))
                except PermissionDenied:
                    feedback.append(f"$ {command}: the user denied it. Do not retry; continue without it.")
                    continue
                except SandboxError as exc:
                    feedback.append(f"$ {command}: {exc}")
                    ok = False
                    continue
                report = await self.watchdog.inspect_command(worker=worker, command=command,
                                                             exit_code=res["exit_code"], output=res["output"],
                                                             timed_out=res["timed_out"])
                if report.get("usage"):
                    self.pool.log_local_usage(task_id=task["id"], project_tag=task["project_tag"],
                                              usage=report["usage"])
                outcome.reports.append(report)
                counts = test_counts(res["output"])
                if counts is not None:
                    await self._event(task["id"], "tests", step_id=step["id"], command=command[:200], tests=counts)
                feedback.append(f"$ {command} -> " + Watchdog.for_guide(report))
                if report["status"] != "success":
                    ok = False
            elif act.get("type") == "mcp":
                feedback.append(await self._mcp_action(task, project, step, act))
        return feedback, ok

    async def _mcp_action(self, task: dict, project: dict, step: dict, act: dict) -> str:
        server, tool = str(act.get("server", "")), str(act.get("tool", ""))
        offered = {(t["server"], t["name"]) for t in self._step_tools.get((task["id"], step["id"])) or []}
        if self.tools is None or (server, tool) not in offered:
            return f"mcp {server}.{tool}: not offered for this step; use only the listed tools"
        try:
            result = await self.tools.call(server, tool, act.get("arguments") or {}, task_id=task["id"],
                                           project_id=project["id"])
        except Exception as exc:  # noqa: BLE001 - denial, server errors and timeouts all go back to the worker
            if exc.__class__.__name__ == "McpDenied":
                return f"mcp {server}.{tool}: the user denied it. Do not retry; continue without it."
            return f"mcp {server}.{tool}: {exc}"
        self.cp.record(task_id=task["id"], step_index=int(step.get("index", 0) or 0), worker_model=step["worker"],
                       action_type="mcp", status="completed" if result["ok"] else "failed")
        return f"mcp {server}.{tool} ->{' (error)' if not result['ok'] else ''}\n{result['text']}"
