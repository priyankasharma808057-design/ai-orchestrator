"""Encrypted key vault (data/vault.enc).

On Windows the vault is sealed with DPAPI (CryptProtectData, current-user scope), so
only the same Windows account on the same machine can open it and no key file
exists on disk. Off Windows (development and CI only) it falls back to AES-256-GCM
with a 0600 key file next to the vault.

The UI can list, set and delete secrets but never read them back; secrets only
leave the engine inside outbound provider calls.
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Protocol

from core.fsio import atomic_write

MAGIC = b"AIOVAULT"
FORMAT_VERSION = 1
NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
MAX_SECRET_BYTES = 16 * 1024


class VaultError(Exception):
    pass


class Cipher(Protocol):
    backend_id: int
    name: str

    def encrypt(self, plaintext: bytes) -> bytes: ...

    def decrypt(self, blob: bytes) -> bytes: ...


class DpapiCipher:
    backend_id = 1
    name = "dpapi"
    _ENTROPY = b"AI-Orchestrator/vault/v1"
    _CRYPTPROTECT_UI_FORBIDDEN = 0x1

    def __init__(self) -> None:
        if os.name != "nt":
            raise VaultError("DPAPI is only available on Windows")
        import ctypes
        from ctypes import wintypes

        class Blob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        self._ctypes = ctypes
        self._Blob = Blob
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        sig = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.POINTER(Blob), ctypes.c_void_p,
               ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        self._protect = crypt32.CryptProtectData
        self._protect.argtypes = sig
        self._protect.restype = wintypes.BOOL
        self._unprotect = crypt32.CryptUnprotectData
        self._unprotect.argtypes = [ctypes.POINTER(Blob), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(Blob),
                                    ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        self._unprotect.restype = wintypes.BOOL
        self._local_free = kernel32.LocalFree
        self._local_free.argtypes = [ctypes.c_void_p]
        self._local_free.restype = ctypes.c_void_p

    def _blob(self, data: bytes):
        buf = self._ctypes.create_string_buffer(data, len(data))
        return self._Blob(len(data), self._ctypes.cast(buf, self._ctypes.POINTER(self._ctypes.c_char))), buf

    def _call(self, fn, data: bytes, description) -> bytes:
        ctypes = self._ctypes
        blob_in, _keep_in = self._blob(data)
        entropy, _keep_e = self._blob(self._ENTROPY)
        blob_out = self._Blob()
        if not fn(ctypes.byref(blob_in), description, ctypes.byref(entropy), None, None,
                  self._CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out)):
            raise VaultError(f"DPAPI call failed (WinError {ctypes.get_last_error()})")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            self._local_free(ctypes.cast(blob_out.pbData, ctypes.c_void_p))

    def encrypt(self, plaintext: bytes) -> bytes:
        return self._call(self._protect, plaintext, "AI Orchestrator vault")

    def decrypt(self, blob: bytes) -> bytes:
        return self._call(self._unprotect, blob, None)


class FileKeyCipher:
    """Non-Windows development fallback. Not used in the Windows build."""

    backend_id = 2
    name = "aes-gcm-keyfile"

    def __init__(self, key_path: Path):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        self._aesgcm_cls = AESGCM
        self.key_path = key_path
        if key_path.exists():
            key = key_path.read_bytes()
            if len(key) != 32:
                raise VaultError(f"{key_path} is not a valid 256-bit key")
        else:
            key = AESGCM.generate_key(bit_length=256)
            atomic_write(key_path, key, mode=0o600)
        self._key = key

    def encrypt(self, plaintext: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._aesgcm_cls(self._key).encrypt(nonce, plaintext, MAGIC)

    def decrypt(self, blob: bytes) -> bytes:
        from cryptography.exceptions import InvalidTag

        try:
            return self._aesgcm_cls(self._key).decrypt(blob[:12], blob[12:], MAGIC)
        except InvalidTag as exc:
            raise VaultError("vault.enc failed its integrity check (tampered or wrong key)") from exc


def default_cipher(data_dir: Path) -> Cipher:
    return DpapiCipher() if os.name == "nt" else FileKeyCipher(data_dir / "vault.key")


class Vault:
    def __init__(self, path: Path, cipher: Cipher):
        self.path = path
        self.cipher = cipher
        self._lock = threading.Lock()

    @staticmethod
    def _check_name(name: str) -> None:
        if not NAME_RE.match(name):
            raise VaultError("Key names use 1-64 letters, digits, '.', '_' or '-'")

    def _load(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        raw = self.path.read_bytes()
        header = len(MAGIC) + 2
        if len(raw) < header or raw[: len(MAGIC)] != MAGIC:
            raise VaultError("vault.enc is not an AI Orchestrator vault")
        version, backend = raw[len(MAGIC)], raw[len(MAGIC) + 1]
        if version != FORMAT_VERSION:
            raise VaultError(f"Unsupported vault version {version}")
        if backend != self.cipher.backend_id:
            raise VaultError(
                "vault.enc was sealed by a different backend (e.g. created on another OS); "
                "it can only be opened where it was created"
            )
        try:
            doc = json.loads(self.cipher.decrypt(raw[header:]).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VaultError("vault.enc decrypted to invalid data") from exc
        return dict(doc.get("secrets", {}))

    def _save(self, secrets: dict[str, str]) -> None:
        body = json.dumps({"version": FORMAT_VERSION, "secrets": secrets}).encode("utf-8")
        header = MAGIC + bytes([FORMAT_VERSION, self.cipher.backend_id])
        atomic_write(self.path, header + self.cipher.encrypt(body), mode=0o600)

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._load())

    def get(self, name: str) -> str | None:
        self._check_name(name)
        with self._lock:
            return self._load().get(name)

    def set(self, name: str, value: str) -> None:
        self._check_name(name)
        if not value:
            raise VaultError("Secret value is empty")
        if len(value.encode("utf-8")) > MAX_SECRET_BYTES:
            raise VaultError("Secret is larger than 16 KB")
        with self._lock:
            secrets = self._load()
            secrets[name] = value
            self._save(secrets)

    def delete(self, name: str) -> bool:
        self._check_name(name)
        with self._lock:
            secrets = self._load()
            if name not in secrets:
                return False
            del secrets[name]
            self._save(secrets)
            return True
