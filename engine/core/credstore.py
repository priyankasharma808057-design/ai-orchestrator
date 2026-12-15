"""API keys and connector tokens in Windows Credential Manager.

Every secret is a generic credential named "Sutra/<name>" under the signed-in Windows
account (Control Panel > Credential Manager > Windows Credentials shows them). Windows
protects them with the account's own DPAPI keys, so nothing secret sits in Sutra's data
folder and uninstalling Sutra leaves them removable from that panel.

Credential Manager caps one credential at 2,560 bytes, so longer secrets (an OAuth
client JSON, a service-account key) are split over "Sutra/<name>", "Sutra/<name>#1", ...

CredStore has the same interface as core.vault.Vault (names, get, set, delete), so the
engine swaps one for the other. On first start a vault.enc written by an older build is
moved into Credential Manager and renamed vault.enc.migrated. Off Windows (development
and CI) the DPAPI/AES file vault stays in use.
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Protocol

from core.vault import MAX_SECRET_BYTES, NAME_RE, Vault, VaultError, default_cipher

log = logging.getLogger("engine.credstore")

PREFIX = "Sutra/"
CHUNK = 2048                      # bytes of UTF-16 text per credential, under the 2,560-byte cap
MAX_PARTS = MAX_SECRET_BYTES * 2 // CHUNK + 2


class Backend(Protocol):
    def write(self, target: str, blob: bytes) -> None: ...
    def read(self, target: str) -> bytes | None: ...
    def delete(self, target: str) -> bool: ...
    def enumerate(self, prefix: str) -> list[str]: ...


class MemoryBackend:
    """Stands in for Credential Manager in tests."""

    def __init__(self) -> None:
        self.items: dict[str, bytes] = {}

    def write(self, target: str, blob: bytes) -> None:
        if len(blob) > 2560:
            raise VaultError("credential blob too large")
        self.items[target] = blob

    def read(self, target: str) -> bytes | None:
        return self.items.get(target)

    def delete(self, target: str) -> bool:
        return self.items.pop(target, None) is not None

    def enumerate(self, prefix: str) -> list[str]:
        return [k for k in self.items if k.startswith(prefix)]


class WinCredBackend:  # pragma: no cover - Windows only
    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2
    ERROR_NOT_FOUND = 1168

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

        class CREDENTIALW(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                        ("Comment", wintypes.LPWSTR), ("LastWritten", FILETIME),
                        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                        ("UserName", wintypes.LPWSTR)]

        self.ctypes, self.wintypes, self.CREDENTIALW = ctypes, wintypes, CREDENTIALW
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        self.CredWriteW = adv.CredWriteW
        self.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
        self.CredWriteW.restype = wintypes.BOOL
        self.CredReadW = adv.CredReadW
        self.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
        self.CredReadW.restype = wintypes.BOOL
        self.CredDeleteW = adv.CredDeleteW
        self.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self.CredDeleteW.restype = wintypes.BOOL
        self.CredEnumerateW = adv.CredEnumerateW
        self.CredEnumerateW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                        ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(CREDENTIALW)))]
        self.CredEnumerateW.restype = wintypes.BOOL
        self.CredFree = adv.CredFree
        self.CredFree.argtypes = [ctypes.c_void_p]

    def _fail(self, what: str) -> VaultError:
        return VaultError(f"Credential Manager {what} failed (Windows error {self.ctypes.get_last_error()})")

    def write(self, target: str, blob: bytes) -> None:
        c = self.ctypes
        buf = (c.c_ubyte * len(blob)).from_buffer_copy(blob)
        cred = self.CREDENTIALW()
        cred.Type = self.CRED_TYPE_GENERIC
        cred.TargetName = target
        cred.Comment = "Sutra - Local AI Orchestrator"
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = c.cast(buf, c.POINTER(c.c_ubyte))
        cred.Persist = self.CRED_PERSIST_LOCAL_MACHINE
        cred.UserName = "Sutra"
        if not self.CredWriteW(c.byref(cred), 0):
            raise self._fail("write")

    def read(self, target: str) -> bytes | None:
        c = self.ctypes
        ptr = c.POINTER(self.CREDENTIALW)()
        if not self.CredReadW(target, self.CRED_TYPE_GENERIC, 0, c.byref(ptr)):
            if c.get_last_error() == self.ERROR_NOT_FOUND:
                return None
            raise self._fail("read")
        try:
            cred = ptr.contents
            return bytes(c.string_at(cred.CredentialBlob, cred.CredentialBlobSize))
        finally:
            self.CredFree(ptr)

    def delete(self, target: str) -> bool:
        if self.CredDeleteW(target, self.CRED_TYPE_GENERIC, 0):
            return True
        if self.ctypes.get_last_error() == self.ERROR_NOT_FOUND:
            return False
        raise self._fail("delete")

    def enumerate(self, prefix: str) -> list[str]:
        c = self.ctypes
        count = self.wintypes.DWORD(0)
        creds = c.POINTER(c.POINTER(self.CREDENTIALW))()
        if not self.CredEnumerateW(prefix + "*", 0, c.byref(count), c.byref(creds)):
            if c.get_last_error() == self.ERROR_NOT_FOUND:
                return []
            raise self._fail("enumerate")
        try:
            return [creds[i].contents.TargetName for i in range(count.value)]
        finally:
            self.CredFree(creds)


class _Label:
    name = "windows-credential-manager"


class CredStore:
    cipher = _Label()

    def __init__(self, backend: Backend):
        self.backend = backend
        self._lock = threading.Lock()

    @staticmethod
    def _check(name: str) -> None:
        if not NAME_RE.match(name):
            raise VaultError("Key names use 1-64 letters, digits, '.', '_' or '-'")

    @staticmethod
    def _target(name: str, part: int = 0) -> str:
        return f"{PREFIX}{name}" if part == 0 else f"{PREFIX}{name}#{part}"

    def names(self) -> list[str]:
        with self._lock:
            found = {t[len(PREFIX):] for t in self.backend.enumerate(PREFIX)}
        return sorted(n for n in found if "#" not in n and NAME_RE.match(n))

    def get(self, name: str) -> str | None:
        self._check(name)
        with self._lock:
            first = self.backend.read(self._target(name))
            if first is None:
                return None
            parts, part = [first], 1
            while part < MAX_PARTS:
                more = self.backend.read(self._target(name, part))
                if more is None:
                    break
                parts.append(more)
                part += 1
        return b"".join(parts).decode("utf-16-le")

    def set(self, name: str, value: str) -> None:
        self._check(name)
        if not value:
            raise VaultError("Secret value is empty")
        if len(value.encode("utf-8")) > MAX_SECRET_BYTES:
            raise VaultError("Secret is larger than 16 KB")
        blob = value.encode("utf-16-le")
        chunks = [blob[i:i + CHUNK] for i in range(0, len(blob), CHUNK)]
        with self._lock:
            for i, chunk in enumerate(chunks):
                self.backend.write(self._target(name, i), chunk)
            part = len(chunks)
            while self.backend.delete(self._target(name, part)):     # drop leftovers of a longer value
                part += 1

    def delete(self, name: str) -> bool:
        self._check(name)
        with self._lock:
            removed = self.backend.delete(self._target(name))
            part = 1
            while self.backend.delete(self._target(name, part)):
                part += 1
        return removed

    def migrate_from(self, vault: Vault) -> int:
        """Moves every secret of an older vault.enc into Credential Manager; returns how many moved."""
        moved = 0
        for name in vault.names():
            value = vault.get(name)
            if value and self.get(name) is None:
                self.set(name, value)
                moved += 1
        return moved


def open_secret_store(vault_path: Path, data_dir: Path, *, backend: Backend | None = None, cipher=None):
    """Credential Manager on Windows (with a one-time move out of vault.enc); the file vault elsewhere."""
    if backend is None and os.name != "nt":
        return Vault(vault_path, cipher or default_cipher(data_dir))
    store = CredStore(backend or WinCredBackend())
    if vault_path.exists():
        try:
            moved = store.migrate_from(Vault(vault_path, cipher or default_cipher(data_dir)))
            vault_path.replace(vault_path.with_name(vault_path.name + ".migrated"))
            log.info("Moved %d secrets from vault.enc to Windows Credential Manager", moved)
        except (VaultError, OSError) as exc:
            log.warning("Could not move vault.enc into Credential Manager: %s", exc)
    return store
