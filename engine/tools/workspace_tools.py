"""Thin Local Executor: the only tools a cloud worker gets when the Guider dispatches it.

Workers never touch the disk themselves. They reply with one JSON action at a time and
this executor runs it on the PC:

    list_tree, search_code, read_file_lines, move_or_rename_batch, apply_patch,
    create_file, web_search, verify_build

Guarantees:

* Path Jail: every path is resolved inside the project folder (symlinks followed, `..`
  refused); anything outside, or inside Sutra's own data, is RED and needs the person's yes.
* Undo: the first change in a run commits a git snapshot, so the whole run can be rolled
  back with one click (git_worktree.Git.rollback).
* Fuzzy patching: apply_patch replaces `old` exactly; if the worker's copy drifted
  (whitespace, a renamed variable), the closest block of the same size is used when it is
  at least 86% similar, and the result says so.
* Secret masking: everything sent back to a cloud model passes through the Redactor, so an
  API key in a .env file reaches the worker as {{SECRET_1}}, never as the key. When the
  worker writes {{SECRET_1}} back into a file, the real value is restored locally.
* Commands only run through the sandbox's destructive-command scanner (RED for del, rm,
  Remove-Item, rmtree, registry edits and the like).
"""
from __future__ import annotations

import asyncio
import difflib
import fnmatch
import json
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from core.watchdog import Redactor
from workspace.sandbox import PermissionDenied, Sandbox, SandboxError

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target", ".next", ".idea",
             ".mypy_cache", ".pytest_cache", ".tox", ".gradle"}
MAX_TREE = 400
MAX_LINES = 400
MAX_RESULTS = 60
MAX_OUTPUT = 8000
FUZZY_MIN = 0.86

WebSearch = Callable[[str, int], Awaitable[list[dict[str, str]]]]

TOOLS: list[dict[str, Any]] = [
    {"name": "list_tree", "write": False, "about": "Folder tree (skips .git, node_modules, build output).",
     "args": {"path": "folder, default .", "depth": "1-6, default 3"}},
    {"name": "search_code", "write": False, "about": "Search file contents with a regular expression.",
     "args": {"pattern": "regex", "glob": "optional file pattern such as *.py"}},
    {"name": "read_file_lines", "write": False, "about": "Read numbered lines of one file (max 400 lines).",
     "args": {"path": "file", "start": "first line, default 1", "end": "last line"}},
    {"name": "move_or_rename_batch", "write": True, "about": "Move or rename files and folders.",
     "args": {"moves": "[{\"from\": \"a.txt\", \"to\": \"docs/a.txt\"}]"}},
    {"name": "apply_patch", "write": True, "about": "Replace one block of text in a file (exact, then fuzzy).",
     "args": {"path": "file", "old": "text to replace", "new": "replacement"}},
    {"name": "create_file", "write": True, "about": "Create a new file (fails if it exists).",
     "args": {"path": "file", "content": "full text"}},
    {"name": "web_search", "write": False, "about": "Search the web; returns titles, links and snippets.",
     "args": {"query": "search words", "max": "1-8, default 5"}},
    {"name": "verify_build", "write": False, "about": "Run the project's build or tests and report errors.",
     "args": {"command": "optional; detected from package.json, pyproject or Cargo.toml"}},
]
TOOL_NAMES = {t["name"] for t in TOOLS}


def tools_prompt() -> str:
    lines = ["Tools (reply with ONE JSON object per turn):",
             '  {"tool": "<name>", "args": {...}}   to use a tool, or',
             '  {"final": "<short report for the person>", "changed": ["files"]}   when done.']
    for t in TOOLS:
        args = ", ".join(f"{k}: {v}" for k, v in t["args"].items())
        lines.append(f"- {t['name']}: {t['about']} Args: {args}")
    lines.append("Secrets appear as {{SECRET_n}}; keep them exactly as written.")
    return "\n".join(lines)


class ToolError(RuntimeError):
    pass


def fuzzy_find(text: str, old: str) -> tuple[int, int, float] | None:
    """Best line window in `text` that resembles `old`. Returns (start_line, end_line, ratio)."""
    lines = text.splitlines(keepends=True)
    want = old.splitlines(keepends=True)
    n = len(want)
    if not n or not lines:
        return None
    target = "".join(want).strip()
    best: tuple[int, int, float] | None = None
    for size in {max(1, n - 1), n, n + 1}:
        for i in range(0, max(1, len(lines) - size + 1)):
            chunk = "".join(lines[i:i + size]).strip()
            ratio = difflib.SequenceMatcher(None, target, chunk, autojunk=False).ratio()
            if best is None or ratio > best[2]:
                best = (i, i + size, ratio)
    return best


def detect_build(root: Path) -> str | None:
    if (root / "package.json").is_file():
        try:
            scripts = json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts", {})
        except (OSError, json.JSONDecodeError):
            scripts = {}
        if "build" in scripts:
            return "npm run build"
        if "test" in scripts:
            return "npm test"
    if (root / "Cargo.toml").is_file():
        return "cargo check"
    if any((root / f).is_file() for f in ("pyproject.toml", "pytest.ini", "setup.cfg")) or (root / "tests").is_dir():
        return "python -m pytest -q"
    if (root / "go.mod").is_file():
        return "go build ./..."
    return None


class WorkspaceTools:
    def __init__(self, sandbox: Sandbox, *, git=None, web_search: WebSearch | None = None,
                 snapshots: Callable[[], bool] = lambda: True, redactor: Redactor | None = None):
        self.sandbox = sandbox
        self.root = sandbox.root
        self.git = git
        self._web = web_search
        self._snapshots = snapshots
        self.redactor = redactor or Redactor(placeholder="{{{{SECRET_{n}}}}}")
        self.secrets: dict[str, str] = {}        # placeholder -> original, for this run only
        self.baseline: str | None = None
        self.changed: list[str] = []

    # --- masking ---------------------------------------------------------------------
    def mask(self, text: str) -> str:
        known = {v: k for k, v in self.secrets.items()}
        for value, ph in known.items():
            text = text.replace(value, ph)
        red = self.redactor.redact(text)
        for ph, value in red.mapping.items():
            if value in known:
                red.text = red.text.replace(ph, known[value])
                continue
            new_ph = "{{SECRET_%d}}" % (len(self.secrets) + 1)
            self.secrets[new_ph] = value
            red.text = red.text.replace(ph, new_ph)
        return red.text

    def unmask(self, text: str) -> str:
        for ph, value in self.secrets.items():
            text = text.replace(ph, value)
        return text

    # --- path jail ---------------------------------------------------------------------
    def _path(self, raw: Any, *, must_exist: bool = False) -> Path:
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError("A path is required")
        if any(part == ".." for part in re.split(r"[\\/]", raw)):
            raise ToolError("Paths may not use .. to leave the project folder")
        target = self.sandbox._target(raw)
        if target.protected or not target.inside:
            raise PermissionDenied(f"{raw} is outside the project folder")
        if must_exist and not target.path.exists():
            raise ToolError(f"Not found: {raw}")
        return target.path

    async def _before_write(self) -> None:
        if self.baseline is None and self.git is not None and self._snapshots():
            try:
                if self.git.available():
                    await self.git.ensure_repo(str(self.root))
                    await self.git.snapshot(str(self.root), "[sutra] before Guider edits")
                    self.baseline = await self.git.head(str(self.root))
            except Exception:  # noqa: BLE001 - no git means no undo, not a failed edit
                self.baseline = None

    async def undo(self) -> dict[str, Any]:
        if not (self.git and self.baseline):
            raise ToolError("Nothing to undo: no snapshot was taken")
        return await self.git.rollback(str(self.root), self.baseline)

    async def changes(self, max_files: int = 20, max_chars: int = 8000) -> list[dict[str, Any]]:
        """Per-file diffs since the snapshot taken before the first edit, for the report drawer."""
        if not (self.git and self.baseline):
            return []
        root = str(self.root)
        _, out, _ = await self.git.run(root, "diff", "--no-color", "--no-ext-diff", self.baseline, check=False)
        files: list[dict[str, Any]] = []
        for chunk in re.split(r"(?m)^(?=diff --git )", out):
            m = re.match(r"diff --git a/(.+?) b/(.+)", chunk)
            if not m:
                continue
            lines = chunk.splitlines()
            files.append({"path": m.group(2), "patch": self.mask(chunk[:max_chars]),
                          "added": sum(1 for x in lines if x.startswith("+") and not x.startswith("+++")),
                          "removed": sum(1 for x in lines if x.startswith("-") and not x.startswith("---")),
                          "cut": len(chunk) > max_chars})
        _, extra, _ = await self.git.run(root, "ls-files", "--others", "--exclude-standard", check=False)
        for rel in [x for x in extra.splitlines() if x.strip()]:
            path = self.root / rel
            try:
                text = path.read_text(encoding="utf-8", errors="replace")[:max_chars]
            except OSError:
                continue
            patch = f"new file {rel}\n" + "".join(f"+{line}\n" for line in text.splitlines())
            files.append({"path": rel, "patch": self.mask(patch), "added": text.count("\n") + 1, "removed": 0,
                          "cut": False, "new": True})
        return files[:max_files]

    # --- dispatch --------------------------------------------------------------------
    async def call(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        args = args if isinstance(args, dict) else {}
        if name not in TOOL_NAMES:
            return {"ok": False, "output": f"Unknown tool {name}. Use one of: {', '.join(sorted(TOOL_NAMES))}"}
        try:
            out = await getattr(self, f"_t_{name}")(args)
            ok = True
        except (ToolError, SandboxError) as exc:
            out, ok = str(exc), False
        except PermissionDenied as exc:
            out, ok = f"Not allowed: {exc}", False
        text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
        text = self.mask(text)
        if len(text) > MAX_OUTPUT:
            text = text[:MAX_OUTPUT] + "\n[output cut]"
        return {"ok": ok, "output": text}

    # --- tools ------------------------------------------------------------------------
    async def _t_list_tree(self, a: dict[str, Any]) -> str:
        base = self._path(a.get("path") or ".", must_exist=True)
        depth = max(1, min(int(a.get("depth") or 3), 6))
        lines: list[str] = []

        def walk(folder: Path, level: int) -> None:
            if len(lines) >= MAX_TREE:
                return
            try:
                kids = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError:
                return
            for p in kids:
                if p.name in SKIP_DIRS or len(lines) >= MAX_TREE:
                    continue
                lines.append("  " * level + p.name + ("/" if p.is_dir() else ""))
                if p.is_dir() and not p.is_symlink() and level + 1 < depth:
                    walk(p, level + 1)

        await asyncio.to_thread(walk, base, 0)
        if len(lines) >= MAX_TREE:
            lines.append(f"... (first {MAX_TREE} entries)")
        return "\n".join(lines) or "(empty)"

    async def _t_search_code(self, a: dict[str, Any]) -> str:
        pattern = str(a.get("pattern") or "")
        if not pattern:
            raise ToolError("pattern is required")
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))
        glob = str(a.get("glob") or "*")
        hits: list[str] = []

        def scan() -> None:
            for dirpath, dirnames, filenames in os.walk(self.root):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
                for fn in filenames:
                    if not fnmatch.fnmatch(fn, glob):
                        continue
                    p = Path(dirpath) / fn
                    try:
                        if p.stat().st_size > 2_000_000:
                            continue
                        with open(p, encoding="utf-8", errors="strict") as fh:
                            for no, line in enumerate(fh, 1):
                                if rx.search(line):
                                    hits.append(f"{self.sandbox.rel(p)}:{no}: {line.strip()[:200]}")
                                    if len(hits) >= MAX_RESULTS:
                                        return
                    except (OSError, UnicodeDecodeError):
                        continue

        await asyncio.to_thread(scan)
        return "\n".join(hits) or "No matches"

    async def _t_read_file_lines(self, a: dict[str, Any]) -> str:
        path = self._path(a.get("path"), must_exist=True)
        start = max(1, int(a.get("start") or 1))
        end = int(a.get("end") or start + MAX_LINES - 1)
        end = max(start, min(end, start + MAX_LINES - 1))
        data = (await self.sandbox.read_text(str(path)))["content"]
        lines = data.splitlines()
        body = [f"{i}: {lines[i - 1]}" for i in range(start, min(end, len(lines)) + 1)]
        return f"{self.sandbox.rel(path)} lines {start}-{min(end, len(lines))} of {len(lines)}\n" + "\n".join(body)

    async def _t_move_or_rename_batch(self, a: dict[str, Any]) -> str:
        moves = a.get("moves")
        if not isinstance(moves, list) or not moves or len(moves) > 200:
            raise ToolError("moves must be a list of 1-200 {from, to} pairs")
        plan = []
        for m in moves:
            if not isinstance(m, dict):
                raise ToolError("each move is {\"from\": ..., \"to\": ...}")
            src, dst = self._path(m.get("from"), must_exist=True), self._path(m.get("to"))
            if dst.exists():
                raise ToolError(f"{m.get('to')} already exists; Sutra never overwrites on a move")
            plan.append((src, dst))
        await self._before_write()
        for src, dst in plan:
            await self.sandbox.authorize(tier=self.sandbox.classify("write", self.sandbox._target(str(dst)))[0],
                                         action="move", title=f"Move {self.sandbox.rel(src)}", target=str(dst),
                                         detail={"from": str(src), "to": str(dst)})
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dst)
            self.changed += [self.sandbox.rel(src), self.sandbox.rel(dst)]
        return f"Moved {len(plan)} item(s)"

    async def _t_apply_patch(self, a: dict[str, Any]) -> str:
        path = self._path(a.get("path"), must_exist=True)
        old, new = self.unmask(str(a.get("old") or "")), self.unmask(str(a.get("new") or ""))
        if not old:
            raise ToolError("old is required (the exact text to replace)")
        text = (await self.sandbox.read_text(str(path)))["content"]
        count = text.count(old)
        mode = "exact"
        if count == 1:
            updated = text.replace(old, new, 1)
        elif count > 1:
            raise ToolError(f"old appears {count} times; include more surrounding lines so it is unique")
        else:
            found = fuzzy_find(text, old)
            if not found or found[2] < FUZZY_MIN:
                near = f" (closest match {found[2]:.0%})" if found else ""
                raise ToolError(f"Could not find the text to replace{near}. Read the file again first.")
            lines = text.splitlines(keepends=True)
            start, end, ratio = found
            replaced = "".join(lines[start:end])
            replacement = new + "\n" if replaced.endswith("\n") and not new.endswith("\n") else new
            updated = "".join(lines[:start]) + replacement + "".join(lines[end:])
            mode = f"fuzzy {ratio:.0%} at lines {start + 1}-{end}"
        await self._before_write()
        await self.sandbox.write_text(str(path), updated)
        self.changed.append(self.sandbox.rel(path))
        return f"Patched {self.sandbox.rel(path)} ({mode})"

    async def _t_create_file(self, a: dict[str, Any]) -> str:
        path = self._path(a.get("path"))
        if path.exists():
            raise ToolError(f"{a.get('path')} already exists; use apply_patch to change it")
        content = self.unmask(str(a.get("content") or ""))
        await self._before_write()
        path.parent.mkdir(parents=True, exist_ok=True)
        await self.sandbox.write_text(str(path), content)
        self.changed.append(self.sandbox.rel(path))
        return f"Created {self.sandbox.rel(path)} ({len(content)} characters)"

    async def _t_web_search(self, a: dict[str, Any]) -> str:
        if self._web is None:
            raise ToolError("Web search is not set up")
        query = str(a.get("query") or "").strip()
        if not query:
            raise ToolError("query is required")
        results = await self._web(query, max(1, min(int(a.get("max") or 5), 8)))
        return "\n".join(f"- {r.get('title', '')} <{r.get('url', '')}>\n  {r.get('snippet', '')[:300]}"
                         for r in results) or "No results"

    async def _t_verify_build(self, a: dict[str, Any]) -> dict[str, Any]:
        command = str(a.get("command") or "").strip() or detect_build(self.root)
        if not command:
            raise ToolError("No build or test command was found; pass one in command")
        result = await self.sandbox.run(command, timeout=600)
        out = (result.get("output") or result.get("stdout") or "") + (result.get("stderr") or "")
        tail = "\n".join(out.splitlines()[-60:])
        return {"command": command, "exit_code": result.get("exit_code"), "passed": result.get("exit_code") == 0,
                "output_tail": tail}
