"""Event-driven triggers: folder watchers and cron schedules.

* Folder watchers poll a folder's file list every few seconds (no extra packages,
  works the same on every drive type, including network shares) and fire once a new
  or changed file has stayed the same size for a moment, so half-copied files are
  never picked up.
* Cron triggers use the standard 5-field syntax (minute hour day month weekday) with
  *, lists, ranges and steps, plus @hourly, @daily, @weekly and @monthly.
* A trigger runs a macro (unattended rules apply) or re-indexes a RAG Vault source.
  RAG sources marked "watch" are followed automatically.
"""
from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

log = logging.getLogger("engine.triggers")

POLL_SECONDS = 3.0
SETTLE_SECONDS = 2.0
MAX_WATCH_FILES = 20_000
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,                 -- folder | cron
    spec_json TEXT NOT NULL,            -- folder: {path, recursive, patterns, events}; cron: {cron}
    action_json TEXT NOT NULL,          -- {macro_id} | {rag_source_id}
    enabled INTEGER NOT NULL DEFAULT 1,
    last_fired REAL,
    fire_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""

ALIASES = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@weekly": "0 0 * * 0",
           "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *"}
NAMES = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
         "nov": 11, "dec": 12, "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


class TriggerError(ValueError):
    pass


# --- cron -------------------------------------------------------------------------
def _field(text: str, lo: int, hi: int) -> set[int]:
    values: set[int] = set()
    for part in text.lower().split(","):
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) < 1:
                raise TriggerError(f"bad step in {text!r}")
            step = int(step_s)
        if part in ("*", ""):
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = _num(a, lo, hi), _num(b, lo, hi)
        else:
            start = _num(part, lo, hi)
            end = hi if step > 1 else start
        if start > end:
            raise TriggerError(f"bad range in {text!r}")
        values.update(range(start, end + 1, step))
    return values


def _num(s: str, lo: int, hi: int) -> int:
    s = s.strip()
    value = NAMES.get(s) if s in NAMES else (int(s) if s.isdigit() else None)
    if value is None:
        raise TriggerError(f"{s!r} is not a number")
    if not lo <= value <= hi:
        raise TriggerError(f"{value} is outside {lo}-{hi}")
    return value


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    any_day: bool
    any_weekday: bool

    @classmethod
    def parse(cls, expr: str) -> "Cron":
        expr = ALIASES.get(expr.strip().lower(), expr.strip())
        parts = expr.split()
        if len(parts) != 5:
            raise TriggerError("Cron needs 5 fields: minute hour day month weekday")
        m, h, d, mo, wd = parts
        return cls(frozenset(_field(m, 0, 59)), frozenset(_field(h, 0, 23)), frozenset(_field(d, 1, 31)),
                   frozenset(_field(mo, 1, 12)), frozenset(v % 7 for v in _field(wd, 0, 7)),   # 0 and 7 = Sunday
                   d == "*", wd == "*")

    def matches(self, t: datetime) -> bool:
        if t.minute not in self.minutes or t.hour not in self.hours or t.month not in self.months:
            return False
        dom = t.day in self.days
        dow = ((t.weekday() + 1) % 7) in self.weekdays
        if self.any_day and self.any_weekday:
            return True
        if self.any_day:
            return dow
        if self.any_weekday:
            return dom
        return dom or dow                           # classic cron: either day field may match

    def next_after(self, t: datetime) -> datetime:
        t = t.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for _ in range(366 * 24 * 60):
            if t.month not in self.months:
                t = (t.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
                continue
            if self.matches(t):
                return t
            if t.hour not in self.hours:
                t = t.replace(minute=0) + timedelta(hours=1)
                continue
            t += timedelta(minutes=1)
        raise TriggerError("This schedule never fires")


# --- folder snapshots -------------------------------------------------------------
def snapshot(root: Path, recursive: bool, patterns: list[str]) -> dict[str, tuple[int, float]]:
    out: dict[str, tuple[int, float]] = {}
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if patterns and not any(fnmatch.fnmatch(name.lower(), p.lower()) for p in patterns):
                continue
            p = os.path.join(dirpath, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[p] = (st.st_size, st.st_mtime)
            if len(out) >= MAX_WATCH_FILES:
                return out
        if not recursive:
            break
    return out


class FolderWatch:
    """Diffs successive snapshots; a change is reported once the file has settled."""

    def __init__(self, root: Path, *, recursive: bool = False, patterns: list[str] | None = None,
                 events: tuple[str, ...] = ("created", "modified")):
        self.root, self.recursive, self.patterns, self.events = root, recursive, patterns or [], events
        self.known = snapshot(root, recursive, self.patterns)
        self.pending: dict[str, tuple[tuple[int, float], float, str]] = {}

    def poll(self, now: float | None = None) -> list[tuple[str, str]]:
        now = time.monotonic() if now is None else now
        current = snapshot(self.root, self.recursive, self.patterns)
        changes: list[tuple[str, str]] = []
        for path, sig in current.items():
            old = self.known.get(path)
            if old == sig and path not in self.pending:
                continue
            kind = "created" if old is None and path not in self.pending else (
                self.pending[path][2] if path in self.pending else "modified")
            prev = self.pending.get(path)
            if prev is None or prev[0] != sig:
                self.pending[path] = (sig, now, kind)
            elif now - prev[1] >= SETTLE_SECONDS:
                del self.pending[path]
                self.known[path] = sig
                if kind in self.events:
                    changes.append((kind, path))
        for path in list(self.known):
            if path not in current:
                del self.known[path]
                self.pending.pop(path, None)
                if "deleted" in self.events:
                    changes.append(("deleted", path))
        return changes


# --- the manager ------------------------------------------------------------------
Fire = Callable[[dict[str, Any], dict[str, Any]], Awaitable[Any]]


def validate_trigger(data: dict[str, Any]) -> dict[str, Any]:
    name = str(data.get("name", "")).strip()[:80]
    if not name:
        raise TriggerError("A trigger needs a name")
    kind = data.get("kind")
    spec = data.get("spec") or {}
    if kind == "folder":
        path = Path(str(spec.get("path", ""))).expanduser()
        if not path.is_absolute() or not path.is_dir():
            raise TriggerError("Pick an existing folder to watch")
        patterns = [p for p in (spec.get("patterns") or []) if isinstance(p, str) and p.strip()][:20]
        events = [e for e in (spec.get("events") or ["created"]) if e in ("created", "modified", "deleted")]
        spec = {"path": str(path.resolve()), "recursive": bool(spec.get("recursive")), "patterns": patterns,
                "events": events or ["created"]}
    elif kind == "cron":
        expr = str(spec.get("cron", "")).strip()
        Cron.parse(expr)
        spec = {"cron": expr}
    else:
        raise TriggerError("kind must be folder or cron")
    action = data.get("action") or {}
    if "macro_id" in action:
        action = {"macro_id": str(action["macro_id"])[:40]}
    elif "rag_source_id" in action:
        action = {"rag_source_id": int(action["rag_source_id"])}
    else:
        raise TriggerError("A trigger runs a macro or re-indexes a vault source")
    return {"name": name, "kind": kind, "spec": spec, "action": action, "enabled": bool(data.get("enabled", True))}


class TriggerManager:
    def __init__(self, db, *, fire: Fire, rag_sources: Callable[[], list[dict[str, Any]]] | None = None,
                 rag_changed: Callable[[Path], Awaitable[None]] | None = None,
                 emit: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
                 clock: Callable[[], datetime] = datetime.now):
        self.db, self.fire, self.emit, self.clock = db, fire, emit, clock
        self.rag_sources, self.rag_changed = rag_sources, rag_changed
        self._watches: dict[str, tuple[str, FolderWatch]] = {}
        self._task: asyncio.Task | None = None
        self._last_minute: datetime | None = None
        db.executescript(SCHEMA)

    # --- registry -------------------------------------------------------------
    def list(self) -> list[dict[str, Any]]:
        out = []
        now = self.clock()
        for r in self.db.query("SELECT * FROM triggers ORDER BY id"):
            item = {**r, "spec": json.loads(r.pop("spec_json")), "action": json.loads(r.pop("action_json")),
                    "enabled": bool(r["enabled"])}
            if item["kind"] == "cron":
                try:
                    item["next_fire"] = Cron.parse(item["spec"]["cron"]).next_after(now).isoformat(timespec="minutes")
                except TriggerError:
                    item["next_fire"] = None
            out.append(item)
        return out

    def save(self, data: dict[str, Any], trigger_id: int | None = None) -> dict[str, Any]:
        t = validate_trigger(data)
        if trigger_id is None:
            cur = self.db.execute("INSERT INTO triggers(name, kind, spec_json, action_json, enabled) "
                                  "VALUES(?, ?, ?, ?, ?)", (t["name"], t["kind"], json.dumps(t["spec"]),
                                                            json.dumps(t["action"]), int(t["enabled"])))
            trigger_id = cur.lastrowid
        else:
            self.db.execute("UPDATE triggers SET name = ?, kind = ?, spec_json = ?, action_json = ?, enabled = ? "
                            "WHERE id = ?", (t["name"], t["kind"], json.dumps(t["spec"]), json.dumps(t["action"]),
                                             int(t["enabled"]), trigger_id))
            self._watches.pop(f"t{trigger_id}", None)
        return next(x for x in self.list() if x["id"] == trigger_id)

    def remove(self, trigger_id: int) -> None:
        self.db.execute("DELETE FROM triggers WHERE id = ?", (trigger_id,))
        self._watches.pop(f"t{trigger_id}", None)

    # --- loop -----------------------------------------------------------------
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="triggers")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - one bad trigger must not stop the others
                log.exception("trigger tick failed")
            await asyncio.sleep(POLL_SECONDS)

    def _sync_watches(self, triggers: list[dict[str, Any]]) -> None:
        wanted: dict[str, tuple[str, dict[str, Any]]] = {}
        for t in triggers:
            if t["kind"] == "folder" and t["enabled"]:
                wanted[f"t{t['id']}"] = (t["spec"]["path"], t["spec"])
        for s in (self.rag_sources() if self.rag_sources else []):
            if s.get("watch") and Path(s["path"]).is_dir():
                wanted[f"r{s['id']}"] = (s["path"], {"recursive": s.get("recursive", True), "patterns": [],
                                                      "events": ["created", "modified", "deleted"]})
        for key in list(self._watches):
            if key not in wanted or self._watches[key][0] != wanted[key][0]:
                del self._watches[key]
        for key, (path, spec) in wanted.items():
            if key not in self._watches:
                self._watches[key] = (path, FolderWatch(Path(path), recursive=bool(spec.get("recursive")),
                                                        patterns=spec.get("patterns"),
                                                        events=tuple(spec.get("events") or ["created"])))

    async def tick(self, now_mono: float | None = None) -> list[tuple[int | str, str]]:
        """One pass: cron at most once per minute, then every folder watch. Returns what fired."""
        triggers = self.list()
        fired: list[tuple[int | str, str]] = []
        now = self.clock().replace(second=0, microsecond=0)
        if self._last_minute != now:
            self._last_minute = now
            for t in triggers:
                if t["kind"] == "cron" and t["enabled"]:
                    try:
                        if Cron.parse(t["spec"]["cron"]).matches(now):
                            await self._fire(t, {"kind": "cron", "time": now.isoformat(timespec="minutes")})
                            fired.append((t["id"], "cron"))
                    except TriggerError:
                        continue
        await asyncio.to_thread(self._sync_watches, triggers)
        by_id = {f"t{t['id']}": t for t in triggers}
        for key, (_path, watch) in list(self._watches.items()):
            changes = await asyncio.to_thread(watch.poll, now_mono)
            for kind, path in changes:
                if key.startswith("r"):
                    if self.rag_changed:
                        await self.rag_changed(Path(path))
                    fired.append((key, kind))
                elif key in by_id:
                    await self._fire(by_id[key], {"kind": kind, "path": path, "name": Path(path).name,
                                                   "folder": str(Path(path).parent)})
                    fired.append((by_id[key]["id"], kind))
        return fired

    async def _fire(self, trigger: dict[str, Any], event: dict[str, Any]) -> None:
        error = None
        try:
            await self.fire(trigger, event)
        except Exception as exc:  # noqa: BLE001 - recorded on the trigger and shown in the hub
            error = str(exc)[:500]
            log.warning("trigger %s failed: %s", trigger["name"], exc)
        self.db.execute("UPDATE triggers SET last_fired = ?, fire_count = fire_count + 1, last_error = ? WHERE id = ?",
                        (time.time(), error, trigger["id"]))
        if self.emit:
            await self.emit({"type": "trigger.fired", "trigger_id": trigger["id"], "name": trigger["name"],
                             "event": event, "error": error})
