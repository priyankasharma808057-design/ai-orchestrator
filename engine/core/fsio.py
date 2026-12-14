"""Crash-safe file primitives shared by the sandbox, quarantine and vault.

Windows antivirus scanners, indexers and editors often hold short-lived locks on
files, which surface as WinError 32 (sharing violation) or WinError 5 (access
denied). Every replace/move goes through `retry_on_lock` with exponential backoff.
"""
from __future__ import annotations

import contextlib
import errno
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, TypeVar

T = TypeVar("T")

_RETRYABLE_WINERRORS = {5, 32, 33}  # access denied, sharing violation, lock violation
_RETRYABLE_ERRNOS = {errno.EBUSY, errno.EACCES, getattr(errno, "ETXTBSY", errno.EBUSY)}


def is_lock_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in _RETRYABLE_WINERRORS
    return exc.errno in _RETRYABLE_ERRNOS


def retry_on_lock(
    fn: Callable[[], T],
    *,
    attempts: int = 6,
    base_delay: float = 0.05,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Run `fn`, retrying transient file-lock errors (0.05s, 0.1s, 0.2s, ... backoff)."""
    for attempt in range(attempts):
        try:
            return fn()
        except OSError as exc:
            if attempt == attempts - 1 or not is_lock_error(exc):
                raise
            sleep(base_delay * (2**attempt))
    raise AssertionError("unreachable")


def atomic_write(
    path: str | os.PathLike[str],
    data: bytes | str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Write `data` to `path` so readers only ever see the old or the new content.

    The payload goes to a temp file in the same directory, is fsynced, then swapped
    in with os.replace (atomic on NTFS and POSIX), retrying while the target is locked.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode(encoding) if isinstance(data, str) else data
    if mode is None:
        try:
            mode = stat.S_IMODE(os.stat(target).st_mode)
        except FileNotFoundError:
            mode = 0o644
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        retry_on_lock(lambda: os.replace(tmp, target), sleep=sleep)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def move_with_retry(src: Path, dst: Path, *, sleep: Callable[[float], None] = time.sleep) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    retry_on_lock(lambda: shutil.move(str(src), str(dst)), sleep=sleep)


def _clear_readonly_and_retry(func, path, *_):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def remove_tree(path: Path) -> None:
    """rmtree that also clears Windows read-only bits (e.g. files from .git)."""
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly_and_retry)
    else:  # pragma: no cover - 3.11 path
        shutil.rmtree(path, onerror=_clear_readonly_and_retry)
