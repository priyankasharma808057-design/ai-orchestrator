"""Crash-proof task state: every task, plan step and step outcome is committed to
SQLite (WAL) the moment it happens, so a task interrupted by a power cut or a
dropped connection resumes at the exact step where it stopped.

Each finished step can carry the Git commit hash taken right after it, which is
what the 1-click rollback in workspace/git_worktree.py returns the project to.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

TASK_STATUSES = ("planning", "running", "paused", "awaiting_input", "completed", "failed", "cancelled")
STEP_STATUSES = ("pending", "running", "completed", "failed", "awaiting_input", "skipped")
CHECKPOINT_STATUSES = ("pending", "completed", "failed", "awaiting_approval")


class Checkpoints:
    def __init__(self, db):
        self.db = db

    # --- tasks ----------------------------------------------------------------
    def create_task(self, *, project_id: str | None, prompt: str, primary_guide: str,
                    secondary_guide: str | None, project_tag: str = "Personal") -> dict:
        task_id = uuid.uuid4().hex
        self.db.execute(
            "INSERT INTO tasks(id, project_id, project_tag, prompt, status, primary_guide, secondary_guide) "
            "VALUES(?, ?, ?, ?, 'planning', ?, ?)",
            (task_id, project_id, project_tag or "Personal", prompt, primary_guide, secondary_guide),
        )
        return self.task(task_id)

    def task(self, task_id: str) -> dict:
        row = self.db.query_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        return row

    def set_status(self, task_id: str, status: str) -> None:
        if status not in TASK_STATUSES:
            raise ValueError(status)
        self.db.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))

    def tasks(self, *, project_id: str | None = None, limit: int = 50) -> list[dict]:
        if project_id:
            return self.db.query("SELECT * FROM tasks WHERE project_id = ? ORDER BY created_at DESC LIMIT ?",
                                 (project_id, limit))
        return self.db.query("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))

    def unfinished(self) -> list[dict]:
        return self.db.query("SELECT * FROM tasks WHERE status IN ('planning', 'running') ORDER BY created_at")

    # --- plan steps -------------------------------------------------------------
    def save_plan(self, task_id: str, steps: list[dict[str, Any]]) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM task_steps WHERE task_id = ?", (task_id,))
            for index, step in enumerate(steps):
                conn.execute(
                    "INSERT INTO task_steps(task_id, step_id, step_index, title, kind, complexity, depends_on_json, "
                    "worker_slot, status) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                    (task_id, step["id"], index, step["title"], step["kind"], step["complexity"],
                     json.dumps(step.get("depends_on", [])), step.get("worker")),
                )

    def steps(self, task_id: str) -> list[dict]:
        rows = self.db.query("SELECT * FROM task_steps WHERE task_id = ? ORDER BY step_index", (task_id,))
        for row in rows:
            row["depends_on"] = json.loads(row.pop("depends_on_json") or "[]")
            row["result"] = json.loads(row.pop("result_json")) if row.get("result_json") else None
        return rows

    def update_step(self, task_id: str, step_id: str, *, status: str | None = None, result: dict | None = None,
                    worker_slot: str | None = None, bump_attempts: bool = False) -> None:
        sets, params = [], []
        if status is not None:
            if status not in STEP_STATUSES:
                raise ValueError(status)
            sets.append("status = ?")
            params.append(status)
        if result is not None:
            sets.append("result_json = ?")
            params.append(json.dumps(result))
        if worker_slot is not None:
            sets.append("worker_slot = ?")
            params.append(worker_slot)
        if bump_attempts:
            sets.append("attempts = attempts + 1")
        if not sets:
            return
        params.extend([task_id, step_id])
        self.db.execute(f"UPDATE task_steps SET {', '.join(sets)} WHERE task_id = ? AND step_id = ?", tuple(params))

    def resume_point(self, task_id: str) -> list[dict]:
        """Steps still to run, in plan order. A step left 'running' by a crash runs again."""
        return [s for s in self.steps(task_id) if s["status"] not in ("completed", "skipped")]

    # --- checkpoints ------------------------------------------------------------
    def record(self, *, task_id: str, step_index: int, worker_model: str, action_type: str, status: str,
               report: dict | None = None, commit: str | None = None, branch: str | None = None) -> int:
        if status not in CHECKPOINT_STATUSES:
            raise ValueError(status)
        cur = self.db.execute(
            "INSERT INTO task_checkpoints(task_id, step_index, worker_model, worktree_branch, action_type, "
            "watchdog_report_json, git_commit_hash, status) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, step_index, worker_model, branch, action_type, json.dumps(report) if report else None,
             commit, status),
        )
        return int(cur.lastrowid)

    def checkpoints(self, task_id: str) -> list[dict]:
        rows = self.db.query("SELECT * FROM task_checkpoints WHERE task_id = ? ORDER BY id", (task_id,))
        for row in rows:
            raw = row.pop("watchdog_report_json")
            row["report"] = json.loads(raw) if raw else None
        return rows

    def commit_before(self, task_id: str, checkpoint_id: int) -> str | None:
        """The commit to return to when rolling back to just before a checkpoint."""
        row = self.db.query_one(
            "SELECT git_commit_hash FROM task_checkpoints WHERE task_id = ? AND id < ? AND git_commit_hash IS NOT NULL "
            "ORDER BY id DESC LIMIT 1", (task_id, checkpoint_id))
        return row["git_commit_hash"] if row else None

    def baseline_commit(self, task_id: str) -> str | None:
        row = self.db.query_one(
            "SELECT git_commit_hash FROM task_checkpoints WHERE task_id = ? AND action_type = 'baseline' "
            "ORDER BY id LIMIT 1", (task_id,))
        return row["git_commit_hash"] if row else None
