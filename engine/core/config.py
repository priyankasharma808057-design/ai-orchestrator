"""Portable APP_ROOT resolution, startup checks and the engine's single-instance lock.

Everything the app writes lives under APP_ROOT, the folder that holds the .exe, so
the whole install can be moved or deleted as one folder.
"""
from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

MAX_SAFE_ROOT_LENGTH = 80  # leaves ~180 chars for project paths under Windows' 260 MAX_PATH
_RESTRICTED_ENV_DIRS = ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "SystemRoot")


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def bin(self) -> Path:
        return self.root / "bin"

    @property
    def models(self) -> Path:
        return self.root / "models"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def db(self) -> Path:
        return self.data / "orchestrator.db"

    @property
    def vault(self) -> Path:
        return self.data / "vault.enc"

    @property
    def quarantine(self) -> Path:
        return self.data / "quarantine"

    @property
    def worktrees(self) -> Path:
        return self.data / "worktrees"

    @property
    def logs(self) -> Path:
        return self.data / "logs"

    def ensure(self) -> None:
        for folder in (self.bin, self.models, self.data, self.quarantine, self.worktrees, self.logs):
            folder.mkdir(parents=True, exist_ok=True)


def is_compiled() -> bool:
    """True when running as a Nuitka/PyInstaller-built engine.exe."""
    main = sys.modules.get("__main__")
    return bool(getattr(sys, "frozen", False) or (main is not None and "__compiled__" in vars(main)))


def resolve_app_root(env: Mapping[str, str] = os.environ, *, compiled: bool | None = None) -> Path:
    """ORCH_APP_ROOT (set by the Tauri shell) wins; a compiled engine.exe in ./bin
    uses the folder above bin; a source checkout uses the repository root."""
    explicit = env.get("ORCH_APP_ROOT")
    if explicit:
        return Path(explicit).resolve()
    if is_compiled() if compiled is None else compiled:
        exe_dir = Path(sys.argv[0]).resolve().parent
        return exe_dir.parent if exe_dir.name.lower() == "bin" else exe_dir
    return Path(__file__).resolve().parents[2]


def _win_norm(path: str) -> str:
    return path.replace("/", "\\").rstrip("\\").casefold() + "\\"


def startup_report(paths: Paths, env: Mapping[str, str] = os.environ) -> dict:
    """Checks a fresh launch: can we write, is the path too long, is it a protected folder."""
    root = str(paths.root)
    warnings: list[dict[str, str]] = []

    if len(root) > MAX_SAFE_ROOT_LENGTH:
        warnings.append({
            "code": "path_too_long",
            "message": (
                f"The app folder path is {len(root)} characters long. Paths over "
                f"{MAX_SAFE_ROOT_LENGTH} characters can hit Windows' 260-character limit "
                "for models and project files. Move the folder closer to the drive root, e.g. C:\\AI-Orchestrator."
            ),
        })

    for var in _RESTRICTED_ENV_DIRS:
        protected = env.get(var)
        if protected and _win_norm(root).startswith(_win_norm(protected)):
            warnings.append({
                "code": "restricted_location",
                "message": (
                    f"The app is inside {protected}, which Windows protects. Extract it to a "
                    "folder you own, e.g. C:\\AI-Orchestrator or your Documents folder."
                ),
            })
            break

    writable = True
    error = None
    try:
        paths.data.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=paths.data, prefix=".write-probe-", delete=True) as probe:
            probe.write(b"ok")
            probe.flush()
    except OSError as exc:
        writable = False
        error = f"Cannot write to {paths.data}: {exc.strerror or exc}"

    return {
        "app_root": root,
        "writable": writable,
        "fatal": not writable,
        "error": error,
        "warnings": warnings,
    }


class AlreadyRunning(RuntimeError):
    pass


class InstanceLock:
    """An OS-level exclusive lock on data/engine.lock. The OS frees it if the engine dies,
    so a crash never leaves a stale lock behind."""

    def __init__(self, path: Path):
        self.path = path
        self._handle = None

    def acquire(self) -> "InstanceLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise AlreadyRunning(f"Another engine is already using {self.path.parent}") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()).encode())
        handle.flush()
        self._handle = handle
        return self

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None
