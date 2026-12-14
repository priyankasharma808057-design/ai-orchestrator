"""SQLite access in WAL mode. One shared connection guarded by a lock: queries are
small and short, so this stays simpler and faster than a pool."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

def _defaults() -> dict[str, Any]:
    from core.settings_schema import defaults  # local import: settings_schema imports bootstrap

    return defaults()


# Internal (non-UI) settings that still need a default.
INTERNAL_DEFAULTS: dict[str, Any] = {
    "worker_slots": [],
    "guides": {"primary": None, "secondary": None},
    "budgets": {"total_usd": None, "paused": False, "tags": {}},
}


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))

    @property
    def journal_mode(self) -> str:
        return self.query_one("PRAGMA journal_mode")["journal_mode"]

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def query_one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def executescript(self, script: str) -> None:
        """Run DDL (CREATE TABLE ... ; ...). executescript commits on its own, so it never runs inside
        transaction()."""
        with self._lock:
            self._conn.executescript(script)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def get_setting(self, key: str) -> Any:
        row = self.query_one("SELECT value_json FROM settings WHERE key = ?", (key,))
        if row:
            return json.loads(row["value_json"])
        if key in INTERNAL_DEFAULTS:
            return json.loads(json.dumps(INTERNAL_DEFAULTS[key]))  # a fresh copy
        return _defaults().get(key)

    def set_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings(key, value_json) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
            (key, json.dumps(value)),
        )

    def settings(self) -> dict[str, Any]:
        return {key: self.get_setting(key) for key in _defaults()}

    def add_audit(self, *, project_id: str | None, tier: str, action: str, target: str | None,
                  decision: str, detail: dict[str, Any] | None = None) -> dict[str, Any]:
        cur = self.execute(
            "INSERT INTO audit_log(project_id, tier, action, target, decision, detail_json) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (project_id, tier, action, target, decision, json.dumps(detail or {})),
        )
        return self.query_one("SELECT * FROM audit_log WHERE id = ?", (cur.lastrowid,))

    def close(self) -> None:
        with self._lock:
            self._conn.close()
