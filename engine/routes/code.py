"""Phase 3 endpoints: AST repo map, symbol search, Ponytail mode and audit, git history and rollback."""
from __future__ import annotations

import asyncio
import uuid
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from core.tiers import Tier
from workspace import ast_map, ponytail
from workspace.git_worktree import GitError

if TYPE_CHECKING:
    from main import Engine


class PonytailIn(BaseModel):
    mode: str = Field(pattern="^(off|lite|full|ultra)$")


class RollbackIn(BaseModel):
    commit: str = Field(pattern="^[0-9a-fA-F]{7,40}$")


class ForkIn(BaseModel):
    commit: str = Field(pattern="^[0-9a-fA-F]{7,40}$")
    name: str = Field(min_length=1, max_length=48)


class ReviewIn(BaseModel):
    diff: str = Field(min_length=1, max_length=2_000_000)


def register(api: APIRouter, engine: "Engine") -> None:
    def root_of(project_id: str) -> str:
        return engine.project(project_id)["root_path"]

    @api.get("/projects/{project_id}/repo-map")
    async def repo_map(project_id: str, budget: int = 6000, files: str = "") -> dict:
        root = root_of(project_id)
        wanted = [f for f in files.split(",") if f.strip()] or None
        text = await asyncio.to_thread(engine.repo_maps.repo_map, root, wanted, max(500, min(budget, 40_000)))
        return {"map": text, "parsers": ast_map.tree_sitter_available()}

    @api.get("/projects/{project_id}/symbols")
    async def symbols(project_id: str, q: str = "") -> list[dict]:
        if not q.strip():
            return []
        return await asyncio.to_thread(engine.repo_maps.symbols, root_of(project_id), q.strip())

    @api.get("/projects/{project_id}/ponytail")
    def ponytail_state(project_id: str) -> dict:
        mode = engine.ponytail_mode(project_id)
        return {"mode": mode, "rules": ponytail.worker_rules(mode)}

    @api.put("/projects/{project_id}/ponytail")
    def set_ponytail(project_id: str, body: PonytailIn) -> dict:
        engine.project(project_id)
        engine.db.execute("UPDATE projects SET ponytail_mode = ? WHERE id = ?", (body.mode, project_id))
        return {"mode": body.mode, "rules": ponytail.worker_rules(body.mode)}

    @api.post("/projects/{project_id}/review")
    def review(project_id: str, body: ReviewIn) -> dict:
        return ponytail.review_diff(body.diff, engine.ponytail_mode(project_id))

    @api.get("/projects/{project_id}/audit")
    async def audit(project_id: str) -> dict:
        return await asyncio.to_thread(ponytail.audit, root_of(project_id))

    @api.get("/projects/{project_id}/history")
    async def history(project_id: str, limit: int = 50) -> dict:
        root = root_of(project_id)
        if not engine.git.available():
            return {"git": False, "commits": []}
        try:
            return {"git": True, "commits": await engine.git.history(root, max(1, min(limit, 500))),
                    "worktrees": await engine.git.worktrees(root)}
        except GitError as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.get("/projects/{project_id}/history/{commit}")
    async def commit_diff(project_id: str, commit: str) -> dict:
        try:
            return {"commit": commit, "diff": (await engine.git.diff(root_of(project_id), commit))[:400_000]}
        except GitError as exc:
            raise HTTPException(400, str(exc)) from exc

    @api.post("/projects/{project_id}/rollback")
    async def rollback(project_id: str, body: RollbackIn) -> dict:
        root = root_of(project_id)
        allowed = await engine.approvals.request(
            kind="rollback", title=f"Restore the project to {body.commit[:10]}?",
            detail={"commit": body.commit, "note": "Your current files are saved as a commit first, so this can be undone."},
            tier=Tier.RED.value, project_id=project_id)
        if not allowed:
            raise HTTPException(403, "Rollback was not approved")
        try:
            result = await engine.git.rollback(root, body.commit)
        except GitError as exc:
            raise HTTPException(400, str(exc)) from exc
        await engine.audit({"tier": "red", "action": "rollback", "target": root, "decision": "allow",
                            "project_id": project_id, "detail": result})
        engine.repo_maps.invalidate(root)
        return result

    @api.post("/projects/{project_id}/fork")
    async def fork(project_id: str, body: ForkIn) -> dict:
        """Timeline Fork: a new project folder that starts from one checkpoint."""
        source = engine.project(project_id)
        try:
            path, branch = await engine.git.fork(root_of(project_id), body.commit, body.name)
        except GitError as exc:
            raise HTTPException(400, str(exc)) from exc
        new_id = uuid.uuid4().hex
        engine.db.execute("INSERT INTO projects(id, name, root_path) VALUES(?, ?, ?)",
                          (new_id, f"{source['name']} ({body.name.strip()})", str(path)))
        await engine.audit({"tier": "green", "action": "fork", "target": str(path), "decision": "auto",
                            "project_id": project_id, "detail": {"commit": body.commit, "branch": branch}})
        return {"project": engine.project(new_id), "branch": branch, "path": str(path)}
