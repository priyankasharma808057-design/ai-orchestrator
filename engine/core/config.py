"""Sutra's data folder, startup checks and the engine's single-instance lock.

Two folders matter:
- the app folder (SUTRA_APP_DIR): where Sutra.exe and the bundled engine live. Read-only to us.
- the data folder (SUTRA_DATA_DIR, default %LOCALAPPDATA%\\Sutra on Windows): everything the app
  writes. sutra.db (SQLite WAL), models/ (GGUF weights), quarantine/ (7-day soft deletes),
  macros/ (saved workflows), bin/ (downloaded llama-server and MinGit), worktrees/, logs/.
"""
from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

APP_NAME = "Sutra"
MAX_SAFE_ROOT_LENGTH = 80  # leaves ~180 chars for project paths under Windows' 260 MAX_PATH
_RESTRICTED_ENV_DIRS = ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "SystemRoot")


@dataclass(frozen=True)
class Paths:
    """Every path the engine writes, all under the data folder `root`."""
    root: Path

    @property
    def data(self) -> Path:
        return self.root

    @property
    def bin(self) -> Path:
        return self.root / "bin"

    @property
    def models(self) -> Path:
        return self.root / "models"

    @property
    def db(self) -> Path:
        return self.root / "sutra.db"

    @property
    def vault(self) -> Path:
        return self.root / "vault.enc"

    @property
    def quarantine(self) -> Path:
        return self.root / "quarantine"

    @property
    def macros(self) -> Path:
        return self.root / "macros"

    @property
    def worktrees(self) -> Path:
        return self.root / "worktrees"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def cache(self) -> Path:
        return self.root / "cache"

    @property
    def exports(self) -> Path:
        return self.root / "exports"

    def ensure(self) -> None:
        for folder in (self.root, self.bin, self.models, self.quarantine, self.macros, self.worktrees, self.logs):
            folder.mkdir(parents=True, exist_ok=True)


def is_compiled() -> bool:
    """True when running as a Nuitka/PyInstaller-built engine.exe."""
    main = sys.modules.get("__main__")
    return bool(getattr(sys, "frozen", False) or (main is not None and "__compiled__" in vars(main)))


def resolve_data_dir(env: Mapping[str, str] = os.environ, *, platform: str = sys.platform) -> Path:
    """SUTRA_DATA_DIR (set by the Tauri shell) wins; then %LOCALAPPDATA%\\Sutra on Windows,
    ~/Library/Application Support/Sutra on macOS and $XDG_DATA_HOME/Sutra elsewhere."""
    explicit = env.get("SUTRA_DATA_DIR")
    if explicit:
        return Path(explicit).resolve()
    if platform.startswith("win"):
        base = env.get("LOCALAPPDATA") or str(Path(env.get("USERPROFILE", Path.home())) / "AppData" / "Local")
        return Path(base) / APP_NAME
    if platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(env.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / APP_NAME


def resolve_app_dir(env: Mapping[str, str] = os.environ, *, compiled: bool | None = None) -> Path:
    """SUTRA_APP_DIR wins; a compiled engine.exe in ./bin uses the folder above bin;
    a source checkout uses the repository root."""
    explicit = env.get("SUTRA_APP_DIR")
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
                f"The data folder path is {len(root)} characters long. Paths over "
                f"{MAX_SAFE_ROOT_LENGTH} characters can hit Windows' 260-character limit "
                "for models and project files. Set SUTRA_DATA_DIR to a shorter folder, e.g. C:\\SutraData."
            ),
        })

    for var in _RESTRICTED_ENV_DIRS:
        protected = env.get(var)
        if protected and _win_norm(root).startswith(_win_norm(protected)):
            warnings.append({
                "code": "restricted_location",
                "message": (
                    f"The data folder is inside {protected}, which Windows protects. Set SUTRA_DATA_DIR "
                    "to a folder you own, or leave it unset to use %LOCALAPPDATA%\\Sutra."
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
        "data_dir": root,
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
