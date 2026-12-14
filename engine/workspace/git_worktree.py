"""Git safety net and parallel strands for Sutra.

- ensure_repo(): a project without git gets `git init` and a baseline commit, so the very first
  AI edit can be undone.
- snapshot(): after every successful step, commit what changed ("[sutra] <step title>").
- history() / rollback(): list Sutra's commits and restore the project to one of them. A rollback
  first snapshots the current state, then writes a new commit, so nothing is ever lost.
- Worktrees: genuinely independent tracks of a plan run side by side in their own git worktree
  (a separate folder on branch sutra/<task>-<track>), then merge back. Conflicts go to a resolver
  (the Secondary Guide); if it can't resolve them, the merge is aborted and the user is asked.

Git comes from the bundled MinGit (data\\bin\\mingit) or PATH, via bootstrap.git_path().
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger("engine.git")

IDENTITY = ("-c", "user.name=Sutra", "-c", "user.email=sutra@localhost", "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false", "-c", "core.quotepath=false")
BRANCH_PREFIX = "sutra/"
DEFAULT_IGNORE = """# Added by Sutra on first use. Edit freely.
node_modules/
.venv/
venv/
__pycache__/
*.pyc
dist/
build/
target/
.env
.env.*
"""

Resolver = Callable[[str, str], Awaitable[str | None]]   # (path, text with conflict markers) -> resolved text


class GitError(RuntimeError):
    pass


@dataclass
class MergeResult:
    merged: bool
    commit: str | None = None
    conflicts: list[str] = field(default_factory=list)
    resolved: list[str] = field(default_factory=list)
    message: str = ""

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def _safe_name(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")[:48]
    return slug or "strand"


class Git:
    def __init__(self, git_path: Callable[[], str | Path | None], *, worktree_root: Path, timeout: float = 120.0):
        self._git_path = git_path
        self.worktree_root = Path(worktree_root)
        self.timeout = timeout
        self._locks: dict[str, asyncio.Lock] = {}

    # --- plumbing -------------------------------------------------------------------
    def available(self) -> bool:
        return bool(self._git_path())

    def _lock(self, root: str | Path) -> asyncio.Lock:
        key = os.path.realpath(root)
        return self._locks.setdefault(key, asyncio.Lock())

    async def run(self, cwd: str | Path, *args: str, check: bool = True, stdin: bytes | None = None) -> tuple[int, str, str]:
        git = self._git_path()
        if not git:
            raise GitError("Git is not installed. Run Setup to add the bundled MinGit.")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SUTRA_", "GIT_"))}
        env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"})
        proc = await asyncio.create_subprocess_exec(
            str(git), *IDENTITY, *args, cwd=str(cwd), env=env,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin), self.timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise GitError(f"git {args[0]} timed out") from None
        code = proc.returncode or 0
        text_out, text_err = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
        if check and code != 0:
            raise GitError(f"git {' '.join(args[:2])} failed: {(text_err or text_out).strip()[:400]}")
        return code, text_out, text_err

    async def is_repo(self, root: str | Path) -> bool:
        code, out, _ = await self.run(root, "rev-parse", "--is-inside-work-tree", check=False)
        return code == 0 and out.strip() == "true"

    async def head(self, root: str | Path) -> str | None:
        code, out, _ = await self.run(root, "rev-parse", "--verify", "-q", "HEAD", check=False)
        return out.strip() or None if code == 0 else None

    # --- safety net -----------------------------------------------------------------
    async def ensure_repo(self, root: str | Path) -> dict:
        """Make sure the project is a git repo with at least one commit. Returns {created, baseline}."""
        async with self._lock(root):
            created = False
            if not await self.is_repo(root):
                await self.run(root, "init", "-q")
                ignore = Path(root) / ".gitignore"
                if not ignore.exists():
                    ignore.write_text(DEFAULT_IGNORE, encoding="utf-8")
                created = True
            baseline = await self.head(root)
            if baseline is None:
                await self.run(root, "add", "-A")
                await self.run(root, "commit", "-q", "--allow-empty", "-m", "[sutra] baseline before AI edits")
                baseline = await self.head(root)
            return {"created": created, "baseline": baseline}

    async def snapshot(self, project_root: str, message: str) -> str | None:
        """Commit everything that changed. Returns the new commit, or None when nothing changed."""
        try:
            await self.ensure_repo(project_root)
            async with self._lock(project_root):
                await self.run(project_root, "add", "-A")
                code, _, _ = await self.run(project_root, "diff", "--cached", "--quiet", check=False)
                if code == 0:
                    return None
                await self.run(project_root, "commit", "-q", "--no-verify", "-m", message[:200])
                return await self.head(project_root)
        except GitError as exc:
            log.warning("snapshot skipped: %s", exc)
            return None

    async def before_task(self, project_root: str, prompt: str) -> str | None:
        """Before a task's first step: make sure there is a baseline, and commit the person's own
        unsaved edits separately so the AI's commits contain only AI changes."""
        await self.ensure_repo(project_root)
        return await self.snapshot(project_root, f"[sutra] your changes before: {prompt.splitlines()[0][:80]}")

    async def history(self, root: str | Path, limit: int = 50) -> list[dict]:
        if not await self.is_repo(root) or await self.head(root) is None:
            return []
        _, out, _ = await self.run(root, "log", f"-{int(limit)}", "--format=%H%x1f%h%x1f%ct%x1f%s", "--shortstat")
        commits: list[dict] = []
        for line in out.splitlines():
            if "\x1f" in line:
                full, short, ts, subject = line.split("\x1f", 3)
                commits.append({"commit": full, "short": short, "time": int(ts), "subject": subject,
                                "by_sutra": subject.startswith("[sutra]"), "stat": ""})
            elif line.strip() and commits:
                commits[-1]["stat"] = line.strip()
        return commits

    async def diff(self, root: str | Path, commit: str) -> str:
        self._check_ref(commit)
        _, out, _ = await self.run(root, "show", "--format=", "--patch", commit)
        return out

    async def rollback(self, root: str | Path, commit: str) -> dict:
        """Restore tracked files to `commit` without rewriting history.
        The current state is committed first, so a rollback can itself be rolled back."""
        self._check_ref(commit)
        before = await self.snapshot(str(root), "[sutra] state before rollback")
        async with self._lock(root):
            await self.run(root, "cat-file", "-e", f"{commit}^{{commit}}")
            await self.run(root, "read-tree", "-u", "--reset", commit)
            code, _, _ = await self.run(root, "diff", "--cached", "--quiet", check=False)
            if code == 0:
                return {"commit": await self.head(root), "saved": before, "changed": False}
            await self.run(root, "commit", "-q", "--no-verify", "-m", f"[sutra] rollback to {commit[:10]}")
            return {"commit": await self.head(root), "saved": before, "changed": True}

    @staticmethod
    def _check_ref(ref: str) -> None:
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", ref or ""):
            raise GitError("Pick a commit from the history list")

    # --- parallel strands -----------------------------------------------------------
    def worktree_path(self, project_id: str, name: str) -> Path:
        return self.worktree_root / _safe_name(project_id) / _safe_name(name)

    async def create_worktree(self, root: str | Path, project_id: str, name: str) -> tuple[Path, str]:
        await self.ensure_repo(root)
        path = self.worktree_path(project_id, name)
        branch = BRANCH_PREFIX + _safe_name(name)
        async with self._lock(root):
            if path.exists():
                await self.run(root, "worktree", "remove", "--force", str(path), check=False)
            await self.run(root, "worktree", "prune")
            path.parent.mkdir(parents=True, exist_ok=True)
            await self.run(root, "worktree", "add", "-q", "-B", branch, str(path), "HEAD")
        return path, branch

    async def fork(self, root: str | Path, commit: str, name: str) -> tuple[Path, str]:
        """Timeline Fork: check out `commit` into a new folder beside the project, on its own branch,
        so another path can be tried from that point while the original stays exactly as it is."""
        self._check_ref(commit)
        root = Path(root)
        slug = _safe_name(name)
        branch = f"{BRANCH_PREFIX}fork-{slug}"
        async with self._lock(root):
            await self.run(root, "cat-file", "-e", f"{commit}^{{commit}}")
            code, _, _ = await self.run(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
            n = 2
            while code == 0:
                branch = f"{BRANCH_PREFIX}fork-{slug}-{n}"
                code, _, _ = await self.run(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}",
                                            check=False)
                n += 1
            target = root.parent / f"{root.name}-{branch.removeprefix(BRANCH_PREFIX)}"
            while target.exists():
                target = target.with_name(target.name + "-x")
            await self.run(root, "worktree", "add", "-q", "-b", branch, str(target), commit)
        return target, branch

    async def merge_worktree(self, root: str | Path, branch: str, *, resolver: Resolver | None = None,
                             message: str | None = None) -> MergeResult:
        """Merge a strand's branch into the project's current branch."""
        await self.snapshot(str(root), "[sutra] state before merging parallel work")
        async with self._lock(root):
            code, out, err = await self.run(root, "merge", "--no-ff", "--no-edit", "-m",
                                             message or f"[sutra] merge {branch}", branch, check=False)
            if code == 0:
                return MergeResult(merged=True, commit=await self.head(root), message="merged cleanly")
            _, names, _ = await self.run(root, "diff", "--name-only", "--diff-filter=U", check=False)
            conflicts = [n for n in names.splitlines() if n.strip()]
            if not conflicts:
                await self.run(root, "merge", "--abort", check=False)
                raise GitError(f"merge failed: {(err or out).strip()[:300]}")
            resolved: list[str] = []
            if resolver is not None:
                for rel in conflicts:
                    target = Path(root) / rel
                    try:
                        text = target.read_text("utf-8")
                    except (OSError, UnicodeDecodeError):
                        break
                    try:
                        fixed = await resolver(rel, text)
                    except Exception as exc:  # the resolver is a model call; any failure means "ask the user"
                        log.warning("conflict resolver failed on %s: %s", rel, exc)
                        fixed = None
                    if not fixed or "<<<<<<<" in fixed or ">>>>>>>" in fixed:
                        break
                    target.write_text(fixed, encoding="utf-8")
                    await self.run(root, "add", "--", rel)
                    resolved.append(rel)
            if len(resolved) == len(conflicts):
                await self.run(root, "commit", "-q", "--no-verify", "--no-edit")
                return MergeResult(merged=True, commit=await self.head(root), conflicts=conflicts, resolved=resolved,
                                   message="conflicts resolved by the Guide")
            await self.run(root, "merge", "--abort", check=False)
            return MergeResult(merged=False, conflicts=conflicts, resolved=[],
                               message="conflicts need you: " + ", ".join(conflicts[:5]))

    async def remove_worktree(self, root: str | Path, path: Path, branch: str | None = None) -> None:
        async with self._lock(root):
            await self.run(root, "worktree", "remove", "--force", str(path), check=False)
            await self.run(root, "worktree", "prune", check=False)
            if branch and branch.startswith(BRANCH_PREFIX):
                await self.run(root, "branch", "-D", branch, check=False)

    async def worktrees(self, root: str | Path) -> list[dict]:
        if not await self.is_repo(root):
            return []
        _, out, _ = await self.run(root, "worktree", "list", "--porcelain")
        items, cur = [], {}
        for line in out.splitlines() + [""]:
            if not line.strip():
                if cur:
                    items.append(cur)
                cur = {}
                continue
            key, _, value = line.partition(" ")
            cur[key] = value or True
        root_real = os.path.realpath(root)
        return [{"path": i.get("worktree"), "branch": str(i.get("branch", "")).removeprefix("refs/heads/"),
                 "head": i.get("HEAD")} for i in items if os.path.realpath(str(i.get("worktree"))) != root_real]
