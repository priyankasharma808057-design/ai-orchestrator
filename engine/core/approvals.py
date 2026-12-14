"""Blocking Allow/Deny gate for RED-tier actions.

`request()` suspends the caller until the person answers in the UI (main window or
Floating HUD), and denies on timeout so a forgotten prompt never leaves a task hung
with a destructive step pending.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

log = logging.getLogger("engine.approvals")

Publish = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class ApprovalRequest:
    id: str
    kind: str
    title: str
    detail: dict[str, Any]
    tier: str
    project_id: str | None
    created_at: float
    expires_at: float
    future: asyncio.Future = field(repr=False)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "detail": self.detail,
            "tier": self.tier,
            "project_id": self.project_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


class ApprovalBroker:
    def __init__(self, publish: Publish, *, timeout: float = 600.0):
        self._publish = publish
        self._timeout = timeout
        self._pending: dict[str, ApprovalRequest] = {}

    def pending(self) -> list[dict[str, Any]]:
        return [r.public() for r in sorted(self._pending.values(), key=lambda r: r.created_at)]

    async def request(
        self,
        *,
        kind: str,
        title: str,
        detail: dict[str, Any] | None = None,
        tier: str = "red",
        project_id: str | None = None,
        timeout: float | None = None,
    ) -> bool:
        """Returns True only if the person explicitly allowed the action."""
        wait = self._timeout if timeout is None else timeout
        now = time.time()
        req = ApprovalRequest(
            id=uuid.uuid4().hex,
            kind=kind,
            title=title,
            detail=detail or {},
            tier=tier,
            project_id=project_id,
            created_at=now,
            expires_at=now + wait,
            future=asyncio.get_running_loop().create_future(),
        )
        self._pending[req.id] = req
        outcome = "deny"
        try:
            await self._publish({"type": "approval.request", "approval": req.public()})
            allowed = await asyncio.wait_for(asyncio.shield(req.future), wait)
            outcome = "allow" if allowed else "deny"
            return bool(allowed)
        except asyncio.TimeoutError:
            outcome = "timeout"
            return False
        finally:
            self._pending.pop(req.id, None)
            if not req.future.done():
                req.future.cancel()
            log.info("approval %s (%s) -> %s", req.id, title, outcome)
            await self._publish({"type": "approval.resolved", "id": req.id, "decision": outcome})

    def resolve(self, approval_id: str, allow: bool) -> bool:
        req = self._pending.get(approval_id)
        if req is None or req.future.done():
            return False
        req.future.set_result(bool(allow))
        return True
