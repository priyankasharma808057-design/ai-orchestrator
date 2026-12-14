"""Push events to every connected UI socket (main window, and later the Floating HUD)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import WebSocket

log = logging.getLogger("engine.events")


class EventHub:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()

    def add(self, ws: WebSocket) -> None:
        self._clients.add(ws)

    def remove(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def broadcast(self, message: dict[str, Any]) -> None:
        clients = list(self._clients)
        if not clients:
            return
        results = await asyncio.gather(*(c.send_json(message) for c in clients), return_exceptions=True)
        for client, result in zip(clients, results):
            if isinstance(result, Exception):
                log.debug("dropping dead socket: %s", result)
                self._clients.discard(client)
