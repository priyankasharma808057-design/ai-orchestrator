"""Per-launch session token and origin allowlist for the localhost API.

Browsers cannot set custom headers on a WebSocket, so the socket carries the token
in its subprotocol list: ["orchestrator.v1", "token.<token>"]. HTTP calls use the
X-Orchestrator-Token header. Both are compared in constant time.
"""
from __future__ import annotations

import hmac
import os
import secrets
from typing import Iterable, Mapping

TOKEN_HEADER = "X-Orchestrator-Token"
WS_PROTOCOL = "orchestrator.v1"
WS_TOKEN_PREFIX = "token."

# Tauri v2 serves the UI from tauri://localhost (macOS/Linux) and http(s)://tauri.localhost (Windows).
TAURI_ORIGINS = ("tauri://localhost", "http://tauri.localhost", "https://tauri.localhost")
DEV_ORIGINS = ("http://localhost:1420", "http://127.0.0.1:1420")
ALLOWED_HOSTS = ("127.0.0.1", "localhost")


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_matches(expected: str, presented: str | None) -> bool:
    if not presented:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), presented.encode("utf-8"))


def token_from_subprotocols(protocols: Iterable[str]) -> str | None:
    for proto in protocols:
        if proto.startswith(WS_TOKEN_PREFIX):
            return proto[len(WS_TOKEN_PREFIX):]
    return None


def allowed_origins(env: Mapping[str, str] = os.environ) -> list[str]:
    """The Tauri UI, the Vite dev server when ORCH_DEV=1, and paired browser extensions."""
    origins = list(TAURI_ORIGINS)
    if env.get("ORCH_DEV") == "1":
        origins.extend(DEV_ORIGINS)
    for ext_id in filter(None, (e.strip() for e in env.get("ORCH_EXTENSION_IDS", "").split(","))):
        if ext_id.isalnum():
            origins.append(f"chrome-extension://{ext_id}")
    return origins


def origin_allowed(origin: str | None, allowed: Iterable[str]) -> bool:
    """Requests without an Origin come from native clients (the Tauri shell, tests) and
    still need the token; browser requests must also come from an allowed origin."""
    return origin is None or origin in set(allowed)
