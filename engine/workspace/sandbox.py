"""Project folder lock, 3-tier permissions, atomic writes and the 7-day quarantine.

Every file tool goes through a `Sandbox` bound to one project folder:

* GREEN  (auto-run)        read and list inside the project.
* YELLOW (logged auto-run) create/edit inside the project; delete when ask_before_delete is off.
* RED    (always ask)      delete (by default), anything outside the project, protected app
                           data, and terminal commands the scanner flags.

Paths are resolved with os.path.realpath, so `..`, symlinks and junctions cannot
escape the folder. Deletes never destroy data: approved items move to
data/quarantine/<unix_ts>/ with a manifest.json, restorable for 7 days.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from connectors.os_control import CommandScan, run_command, scan_command
from core.approvals import ApprovalBroker
from core.fsio import atomic_write, move_with_retry, remove_tree
from core.tiers import Tier

log = logging.getLogger("engine.sandbox")

RETENTION_SECONDS = 7 * 24 * 3600
MAX_READ_BYTES = 4 * 1024 * 1024
MAX_HASH_BYTES = 512 * 1024 * 1024
_ENTRY_ID = re.compile(r"^\d{9,12}(?:_\d{1,4})?$")


class SandboxError(Exception):
    """Bad request: missing file, invalid path, refused operation."""


class PermissionDenied(Exception):
    def __init__(self, message: str, tier: Tier = Tier.RED):
        super().__init__(message)
        self.tier = tier


def _norm(path: Path | str) -> str:
    return os.path.normcase(os.path.realpath(path))


def is_within(path: Path | str, root: Path | str) -> bool:
    p, r = _norm(path), _norm(root)
    try:
        return os.path.commonpath([p, r]) == r
    except ValueError:  # different drives
        return False


def _sha256(path: Path) -> str | None:
    if path.stat().st_size > MAX_HASH_BYTES:
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dir_stats(path: Path) -> tuple[int, int]:
    size = count = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            count += 1
            try:
                size += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return size, count


# ---------------------------------------------------------------------------
# Quarantine
# ---------------------------------------------------------------------------


class Quarantine:
    """data/quarantine/<unix_ts>/{manifest.json, files/...}. Items are moved, never copied,
    so a quarantine is as fast as a rename on the same drive."""

    def __init__(self, base: Path, *, retention_seconds: int = RETENTION_SECONDS,
                 clock: Callable[[], float] = time.time):
        self.base = base
        self.retention = retention_seconds
        self.clock = clock
        base.mkdir(parents=True, exist_ok=True)

    def _entry_dir(self, entry_id: str) -> Path:
        if not _ENTRY_ID.match(entry_id):
            raise SandboxError("Invalid quarantine id")
        path = self.base / entry_id
        if not (path / "manifest.json").is_file():
            raise SandboxError(f"Quarantine entry {entry_id} not found")
        return path

    def _new_entry_dir(self) -> Path:
        ts = int(self.clock())
        for n in range(10000):
            path = self.base / (str(ts) if n == 0 else f"{ts}_{n}")
            try:
                path.mkdir()
                return path
            except FileExistsError:
                continue
        raise SandboxError("Could not allocate a quarantine folder")

    @staticmethod
    def _save(entry_dir: Path, manifest: dict) -> None:
        atomic_write(entry_dir / "manifest.json", json.dumps(manifest, indent=2))

    def put(self, items: Iterable[Path], *, sandbox_root: Path, reason: str,
            project_id: str | None = None, task_id: str | None = None) -> dict:
        """Move `items` into a new quarantine entry. All-or-nothing: if any move fails,
        the ones already moved go back and the entry is removed."""
        items = list(items)
        if not items:
            raise SandboxError("Nothing to quarantine")
        entry_dir = self._new_entry_dir()
        created = int(self.clock())
        manifest: dict[str, Any] = {
            "id": entry_dir.name,
            "created_at": created,
            "expires_at": created + self.retention,
            "reason": reason,
            "project_id": project_id,
            "task_id": task_id,
            "sandbox_root": str(sandbox_root),
            "items": [],
        }
        for index, src in enumerate(items):
            if is_within(src.parent, sandbox_root):
                rel = Path(os.path.relpath(src, os.path.realpath(sandbox_root))).as_posix()
            else:
                rel = f"_external/{index}_{src.name}"
            kind = "symlink" if src.is_symlink() else "dir" if src.is_dir() else "file"
            entry: dict[str, Any] = {"original_path": str(src), "stored_path": rel, "type": kind,
                                     "moved": False, "restored": False}
            if kind == "file":
                entry["size"] = src.stat().st_size
                entry["sha256"] = _sha256(src)
            elif kind == "dir":
                entry["size"], entry["file_count"] = _dir_stats(src)
            manifest["items"].append(entry)
        self._save(entry_dir, manifest)  # written before any move, so a crash mid-way is recoverable

        moved: list[dict] = []
        try:
            for src, entry in zip(items, manifest["items"]):
                move_with_retry(src, entry_dir / "files" / entry["stored_path"])
                entry["moved"] = True
                moved.append(entry)
                self._save(entry_dir, manifest)
        except OSError as exc:
            for entry in reversed(moved):
                try:
                    move_with_retry(entry_dir / "files" / entry["stored_path"], Path(entry["original_path"]))
                except OSError:
                    log.exception("rollback failed for %s; it stays in %s", entry["original_path"], entry_dir)
                    raise SandboxError(f"Quarantine failed and rollback is incomplete; see {entry_dir}") from exc
            remove_tree(entry_dir)
            raise SandboxError(f"Could not move {exc.filename or 'item'} to quarantine: {exc.strerror or exc}") from exc
        log.info("quarantined %d item(s) in %s", len(items), entry_dir.name)
        return manifest

    def list(self) -> list[dict]:
        entries = []
        for child in self.base.iterdir() if self.base.exists() else []:
            manifest_path = child / "manifest.json"
            if child.is_dir() and _ENTRY_ID.match(child.name) and manifest_path.is_file():
                try:
                    entries.append(json.loads(manifest_path.read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError):
                    log.warning("unreadable manifest in %s", child)
        return sorted(entries, key=lambda m: m["created_at"], reverse=True)

    def restore(self, entry_id: str, *, indexes: list[int] | None = None) -> list[dict]:
        """Move items back to where they were. If something now exists at the original
        path, the item is restored next to it as `<name>.restored-<ts><ext>`, so nothing is overwritten."""
        entry_dir = self._entry_dir(entry_id)
        manifest = json.loads((entry_dir / "manifest.json").read_text(encoding="utf-8"))
        wanted = set(range(len(manifest["items"]))) if indexes is None else set(indexes)
        results = []
        for index, entry in enumerate(manifest["items"]):
            if index not in wanted or not entry["moved"] or entry["restored"]:
                continue
            stored = entry_dir / "files" / entry["stored_path"]
            if not (stored.exists() or stored.is_symlink()):
                results.append({"index": index, "error": "missing from quarantine"})
                continue
            integrity = "unchecked"
            if entry["type"] == "file" and entry.get("sha256"):
                integrity = "ok" if _sha256(stored) == entry["sha256"] else "mismatch"
            dest = Path(entry["original_path"])
            if dest.exists() or dest.is_symlink():
                dest = dest.with_name(f"{dest.stem}.restored-{int(self.clock())}{dest.suffix}")
            move_with_retry(stored, dest)
            entry["restored"] = True
            entry["restored_to"] = str(dest)
            results.append({"index": index, "restored_to": str(dest), "integrity": integrity})
        if all(e["restored"] or not e["moved"] for e in manifest["items"]):
            remove_tree(entry_dir)
        else:
            self._save(entry_dir, manifest)
        return results

    def purge_expired(self) -> list[str]:
        now = self.clock()
        removed = []
        for manifest in self.list():
            if now >= manifest.get("expires_at", manifest["created_at"] + self.retention):
                try:
                    remove_tree(self.base / manifest["id"])
                    removed.append(manifest["id"])
                except OSError:
                    log.exception("could not purge quarantine entry %s", manifest["id"])
        return removed


# ---------------------------------------------------------------------------
# Sandbox
# ---------------------------------------------------------------------------

AuditSink = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class Target:
    raw: str
    path: Path       # resolved path (for deletes: real parent + the link/file name itself)
    inside: bool
    protected: bool


class Sandbox:
    def __init__(
        self,
        root: Path | str,
        *,
        quarantine: Quarantine,
        approvals: ApprovalBroker | None,
        ask_before_delete: Callable[[], bool] = lambda: True,
        audit: AuditSink | None = None,
        protected: Iterable[Path] = (),
        project_id: str | None = None,
    ):
        real = Path(os.path.realpath(root))
        if not real.is_dir():
            raise SandboxError(f"Project folder does not exist: {root}")
        self.root = real
        self.quarantine = quarantine
        self.approvals = approvals
        self.ask_before_delete = ask_before_delete
        self.audit = audit
        self.protected = [Path(os.path.realpath(p)) for p in protected]
        self.project_id = project_id
        for p in self.protected:
            if is_within(self.root, p):
                raise SandboxError("A project folder cannot be inside the app's own data folder")

    # --- resolution -------------------------------------------------------
    def _target(self, raw: str, *, for_delete: bool = False) -> Target:
        if not raw or "\x00" in raw:
            raise SandboxError("Empty or invalid path")
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        if for_delete:
            # Operate on the entry itself (a symlink is removed, not followed).
            resolved = Path(os.path.realpath(candidate.parent)) / candidate.name
        else:
            resolved = Path(os.path.realpath(candidate))
        inside = is_within(resolved.parent if for_delete else resolved, self.root)
        # Anything inside app data is protected; a delete is also protected if it would
        # take app data with it (e.g. deleting a parent folder of the portable install).
        protected = any(is_within(resolved, p) or (for_delete and is_within(p, resolved)) for p in self.protected)
        return Target(raw=raw, path=resolved, inside=inside, protected=protected)

    def rel(self, path: Path) -> str:
        return Path(os.path.relpath(path, self.root)).as_posix() if is_within(path, self.root) else str(path)

    # --- classification ---------------------------------------------------
    def classify(self, op: str, target: Target) -> tuple[Tier, str]:
        if target.protected:
            return Tier.RED, "touches the app's own protected data"
        if not target.inside:
            return Tier.RED, "outside the project folder"
        if op in ("read", "list"):
            return Tier.GREEN, "read inside the project folder"
        if op == "write":
            return Tier.YELLOW, "edit inside the project folder"
        if op == "delete":
            if self.ask_before_delete():
                return Tier.RED, "delete (ask before delete is on)"
            return Tier.YELLOW, "delete to quarantine (ask before delete is off)"
        raise SandboxError(f"Unknown operation {op}")

    def scan(self, command: str) -> CommandScan:
        return scan_command(command, self.root)

    # --- authorization ----------------------------------------------------
    async def _log(self, tier: Tier, action: str, target: str | None, decision: str, detail: dict) -> None:
        if self.audit is not None:
            await self.audit({"project_id": self.project_id, "tier": tier.value, "action": action,
                              "target": target, "decision": decision, "detail": detail})

    async def authorize(self, *, tier: Tier, action: str, title: str, target: str | None,
                        detail: dict[str, Any]) -> None:
        if tier is Tier.GREEN:
            return
        if tier is Tier.YELLOW:
            await self._log(tier, action, target, "auto", detail)
            return
        if self.approvals is None:
            await self._log(tier, action, target, "deny", {**detail, "why": "no approver connected"})
            raise PermissionDenied(f"{title}: needs approval, but no approver is available")
        allowed = await self.approvals.request(kind=action, title=title, detail=detail, tier=tier.value,
                                               project_id=self.project_id)
        await self._log(tier, action, target, "allow" if allowed else "deny", detail)
        if not allowed:
            raise PermissionDenied(f"{title}: denied")

    # --- file operations --------------------------------------------------
    async def list_dir(self, raw: str = ".") -> dict:
        target = self._target(raw)
        tier, why = self.classify("list", target)
        await self.authorize(tier=tier, action="list", title=f"List {target.path}", target=str(target.path),
                             detail={"path": str(target.path), "why": why})
        if not target.path.is_dir():
            raise SandboxError(f"Not a folder: {raw}")
        entries = []
        for child in sorted(target.path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            try:
                st = child.lstat()
            except OSError:
                continue
            entries.append({"name": child.name, "type": "dir" if child.is_dir() else "file",
                            "size": st.st_size, "modified": int(st.st_mtime)})
        return {"path": self.rel(target.path), "tier": tier.value, "entries": entries}

    async def read_text(self, raw: str) -> dict:
        target = self._target(raw)
        tier, why = self.classify("read", target)
        await self.authorize(tier=tier, action="read", title=f"Read {target.path}", target=str(target.path),
                             detail={"path": str(target.path), "why": why})
        if not target.path.is_file():
            raise SandboxError(f"Not a file: {raw}")
        size = target.path.stat().st_size
        with open(target.path, "rb") as fh:
            data = fh.read(MAX_READ_BYTES)
        return {"path": self.rel(target.path), "tier": tier.value, "size": size,
                "truncated": size > MAX_READ_BYTES, "content": data.decode("utf-8", errors="replace")}

    async def write_text(self, raw: str, content: str) -> dict:
        target = self._target(raw)
        tier, why = self.classify("write", target)
        existed = target.path.exists()
        await self.authorize(tier=tier, action="write",
                             title=f"{'Edit' if existed else 'Create'} {self.rel(target.path)}",
                             target=str(target.path),
                             detail={"path": str(target.path), "bytes": len(content.encode("utf-8")),
                                     "created": not existed, "why": why})
        if target.path.is_dir():
            raise SandboxError(f"{raw} is a folder")
        atomic_write(target.path, content)
        return {"path": self.rel(target.path), "tier": tier.value, "created": not existed,
                "bytes": len(content.encode("utf-8"))}

    async def delete(self, raws: list[str], *, reason: str = "deleted from the workspace",
                     task_id: str | None = None) -> dict:
        targets = [self._target(r, for_delete=True) for r in raws]
        for t in targets:
            if not (t.path.exists() or t.path.is_symlink()):
                raise SandboxError(f"Not found: {t.raw}")
            if _norm(t.path) == _norm(self.root):
                raise SandboxError("The project folder itself cannot be deleted")
        tiers = [self.classify("delete", t) for t in targets]
        tier = Tier.highest(*(t for t, _ in tiers))
        names = [self.rel(t.path) for t in targets]
        title = f"Delete {names[0]}" if len(names) == 1 else f"Delete {len(names)} items"
        await self.authorize(tier=tier, action="delete", title=title, target=", ".join(names)[:500],
                             detail={"paths": [str(t.path) for t in targets], "why": "; ".join({w for _, w in tiers}),
                                     "note": "Approved items move to quarantine for 7 days."})
        return await asyncio.to_thread(self.quarantine.put, [t.path for t in targets], sandbox_root=self.root,
                                       reason=reason, project_id=self.project_id, task_id=task_id)

    # --- terminal ---------------------------------------------------------
    async def run(self, command: str, *, timeout: float = 600.0) -> dict:
        if not command.strip():
            raise SandboxError("Empty command")
        scan = self.scan(command)
        await self.authorize(tier=scan.tier, action="command", title=f"Run: {command[:80]}",
                             target=command[:500],
                             detail={"command": command, "cwd": str(self.root), "why": scan.reason,
                                     "findings": [f.__dict__ for f in scan.findings]})
        result = await run_command(command, self.root, timeout=timeout)
        return {"scan": scan.to_dict(), **result.to_dict()}
