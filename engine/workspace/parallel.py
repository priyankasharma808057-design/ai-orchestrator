"""Runs a plan's independent tracks side by side, each in its own git worktree, then merges them.

Used by the Orchestrator only when the Guide marked the plan parallel and it has two or more
tracks. A plan whose tracks depend on each other runs one track after another in the project
folder instead, because a worktree can't see another worktree's unmerged edits.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

from core.orchestrator import StepOutcome, TaskPaused
from workspace.git_worktree import Git, GitError, Resolver
from workspace.sandbox import Sandbox

log = logging.getLogger("engine.parallel")

MAX_STRANDS = 4


def group_tracks(pending: list[dict], plan_steps: dict[str, dict]) -> tuple[dict[str, list[dict]], bool]:
    """Pending rows grouped by track (plan order kept) and whether any track depends on another."""
    tracks: dict[str, list[dict]] = {}
    track_of: dict[str, str] = {}
    for row in pending:
        track = (plan_steps.get(row["step_id"]) or {}).get("track") or "main"
        tracks.setdefault(track, []).append(row)
        track_of[row["step_id"]] = track
    for step_id, step in plan_steps.items():
        track_of.setdefault(step_id, step.get("track") or "main")
    crossing = any(track_of.get(dep, track_of[row["step_id"]]) != track_of[row["step_id"]]
                   for row in pending for dep in row["depends_on"])
    return tracks, crossing


class ParallelRunner:
    def __init__(self, git: Git, *, sandbox_at: Callable[[str, Path], Sandbox],
                 resolver_for: Callable[[dict], Resolver | None] | None = None,
                 enabled: Callable[[], bool] = lambda: True):
        self.git = git
        self.sandbox_at = sandbox_at          # (project_id, folder) -> Sandbox rooted at a worktree
        self.resolver_for = resolver_for      # (task) -> conflict resolver (the Secondary Guide)
        self.enabled = enabled

    async def __call__(self, orch, task: dict, project: dict, options: dict, pending: list[dict]) -> dict[str, StepOutcome]:
        plan = orch.db.get_setting(f"task_plan:{task['id']}") or {}
        plan_steps = {s["id"]: s for s in plan.get("steps", [])}
        tracks, crossing = group_tracks(pending, plan_steps)
        if crossing or len(tracks) < 2 or len(tracks) > MAX_STRANDS or not self.enabled() or not self.git.available():
            return await self._sequential(orch, task, project, options, pending, plan_steps)

        root = project["root_path"]
        await self.git.ensure_repo(root)
        strands: dict[str, tuple[Path, str]] = {}
        outcomes: dict[str, StepOutcome] = {}
        try:
            for name in tracks:
                strands[name] = await self.git.create_worktree(root, project["id"], f"{task['id'][:8]}-{name}")
            await orch._event(task["id"], "strands", strands=[
                {"track": n, "branch": b, "steps": [r["step_id"] for r in tracks[n]]} for n, (_, b) in strands.items()])

            async def run_track(name: str) -> None:
                path, branch = strands[name]
                sandbox = self.sandbox_at(project["id"], path)
                for row in tracks[name]:
                    step = {**plan_steps.get(row["step_id"], {}), "id": row["step_id"], "worker": row["worker_slot"]}
                    outcomes[row["step_id"]] = await orch.run_step(task, project, step, row["step_index"], options,
                                                                   sandbox=sandbox, branch=branch)

            results = await asyncio.gather(*(run_track(n) for n in tracks), return_exceptions=True)
            errors = [r for r in results if isinstance(r, BaseException)]
            if errors:
                # One strand paused or failed: the others' commits stay on their branches for the resume.
                raise errors[0]

            resolver = self.resolver_for(task) if self.resolver_for else None
            for name, (_, branch) in strands.items():
                result = await self.git.merge_worktree(root, branch, resolver=resolver,
                                                       message=f"[sutra] merge {name} track of: {task['prompt'][:80]}")
                await orch._event(task["id"], "merge", track=name, **result.to_dict())
                if not result.merged:
                    raise TaskPaused(f"The {name} track conflicts with other changes", status="awaiting_input",
                                     question=(f"The {name} changes conflict in {', '.join(result.conflicts[:5])}. "
                                               f"Its work is kept on branch {branch}. Should I retry the merge, "
                                               "or will you merge it yourself?"))
            for path, branch in strands.values():
                await self.git.remove_worktree(root, path, branch)
            strands.clear()
            return outcomes
        except GitError as exc:
            raise TaskPaused(f"Git problem while running tracks in parallel: {exc}", status="failed") from exc
        finally:
            # Clean worktree folders but keep branches with unmerged work for the resume.
            for path, _branch in strands.values():
                await self.git.remove_worktree(root, path, None)

    async def _sequential(self, orch, task, project, options, pending, plan_steps) -> dict[str, StepOutcome]:
        done = {s["step_id"] for s in orch.cp.steps(task["id"]) if s["status"] in ("completed", "skipped")}
        outcomes: dict[str, StepOutcome] = {}
        for row in pending:
            step: dict[str, Any] = {**plan_steps.get(row["step_id"], {}), "id": row["step_id"], "worker": row["worker_slot"]}
            missing = [d for d in row["depends_on"] if d not in done]
            if missing:
                raise TaskPaused(f"Step {row['step_id']} is waiting on {', '.join(missing)}", status="failed")
            outcomes[row["step_id"]] = await orch.run_step(task, project, step, row["step_index"], options)
            done.add(row["step_id"])
        return outcomes


