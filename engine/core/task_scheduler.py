"""The background lane: read-only questions answered without blocking the HUD.

"Aaj ke emails dikhao", "what's on my calendar", "search the web for ..." go here. Each
job runs as its own asyncio task, so the person can keep talking to Sutra while it works.
The HUD shows a small progress line, then the hover-board card (core/hoverboard.py).

Defaults are chosen so most questions need no follow-up: email means today's mail plus
anything unread, with chips to switch to Last 24h or All Unread. The lane only reads.
It never sends, writes or deletes; such requests go through the router's light-red
Send/Cancel pill instead. It pauses for the person only when the target is ambiguous
(for example two connected mail accounts with no default).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable

from core import hoverboard

log = logging.getLogger("engine.lane")

Emit = Callable[[dict[str, Any]], Awaitable[None]]
MAX_JOBS = 50

_MAIL = re.compile(r"\b(e-?mails?|mails?|inbox|gmail|unread)\b", re.I)
_CAL = re.compile(r"\b(calendar|schedule|meetings?|agenda|events?)\b", re.I)
_WEB = re.compile(r"^(?:web\s+search|search\s+the\s+web\s+for|look\s+up)\s+(?P<q>.+)$", re.I)
_SHOW = re.compile(r"\b(show|check|read|dikhao|dikha|batao|bata|kya\s+hai|kitne|any|what'?s|whats|list|summari[sz]e)\b",
                   re.I)
_WRITE = re.compile(r"\b(send|reply|delete|forward|bhejo|bhej|create|add|move|cancel|book)\b", re.I)


def mail_query(filter_key: str, today: datetime | None = None) -> str:
    day = (today or datetime.now()).strftime("%Y/%m/%d")
    today_or_unread = "{after:%s is:unread}" % day          # Gmail braces mean OR
    return {"today": today_or_unread, "24h": "newer_than:1d", "unread": "is:unread"}.get(filter_key, today_or_unread)


def classify(text: str) -> dict[str, Any] | None:
    """A read-only lane job for `text`, or None when the request is not one."""
    t = (text or "").strip()
    m = _WEB.match(t)
    if m:
        return {"kind": "search", "query": m.group("q").strip()}
    if _WRITE.search(t) or not _SHOW.search(t):
        return None
    if _MAIL.search(t):
        key = "unread" if re.search(r"\b(all\s+unread|saare\s+unread|sab\s+unread)\b", t, re.I) else \
            "24h" if re.search(r"\b(24\s*h|last\s+24|kal\s+se)\b", t, re.I) else "today"
        return {"kind": "mail", "filter": key}
    if _CAL.search(t):
        return {"kind": "calendar"}
    return None


class BackgroundLane:
    def __init__(self, *, mcp=None, web_search=None, emit: Emit | None = None):
        self.mcp = mcp
        self.web_search = web_search
        self._emit = emit
        self.jobs: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, asyncio.Task] = {}

    async def _send(self, event: dict[str, Any]) -> None:
        if self._emit:
            await self._emit(event)

    def submit(self, job: dict[str, Any], *, hinglish: bool = False) -> dict[str, Any]:
        jid = uuid.uuid4().hex[:10]
        entry = {"id": jid, "kind": job["kind"], "params": job, "state": "running", "started": time.time(),
                 "report": None}
        self.jobs[jid] = entry
        for old in sorted(self.jobs, key=lambda k: self.jobs[k]["started"])[:-MAX_JOBS]:
            self.jobs.pop(old, None)
        self.tasks[jid] = asyncio.create_task(self._run(entry, hinglish))
        return {"job": jid, "kind": job["kind"], "state": "running"}

    def cancel(self, jid: str) -> bool:
        task = self.tasks.pop(jid, None)
        if task and not task.done():
            task.cancel()
            self.jobs.get(jid, {})["state"] = "cancelled"
            return True
        return False

    async def _run(self, entry: dict[str, Any], hinglish: bool) -> None:
        job = entry["params"]
        await self._send({"type": "lane.progress", "job": entry["id"], "text": {
            "mail": "Checking your email", "calendar": "Checking your calendar",
            "search": "Searching the web"}.get(job["kind"], "Working")})
        try:
            report = await self._work(job, hinglish)
            entry["state"] = "done"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed job becomes a "Stopped" card
            log.info("lane job failed: %s", exc)
            report = hoverboard.make(job["kind"], "blocked", "Couldn't finish", [str(exc)[:160]],
                                     "Ye kaam nahi ho paya." if hinglish else "I couldn't finish that.")
            entry["state"] = "failed"
        report["job"] = entry["id"]
        entry["report"] = report
        await self._send({"type": "lane.report", "job": entry["id"], "report": report})

    async def _work(self, job: dict[str, Any], hinglish: bool) -> dict[str, Any]:
        kind = job["kind"]
        if kind == "mail":
            if self.mcp is None or not self.mcp.google or not self.mcp.google.connected("gmail"):
                return hoverboard.make("mail", "needs_input", "Connect Gmail first",
                                       ["Open Settings > Connectors & MCP and connect Gmail."],
                                       "Pehle Gmail connect karna hoga." if hinglish else "Connect Gmail first.")
            res = await self.mcp.call("google", "gmail_search", {"query": mail_query(job.get("filter", "today")),
                                                                  "max": 20})
            if not res.get("ok"):
                raise RuntimeError(res.get("text") or "Gmail did not answer")
            return hoverboard.mail_report(res["data"]["messages"], job.get("filter", "today"), hinglish=hinglish)
        if kind == "calendar":
            if self.mcp is None or not self.mcp.google or not self.mcp.google.connected("calendar"):
                return hoverboard.make("calendar", "needs_input", "Connect Google Calendar first",
                                       ["Open Settings > Connectors & MCP and connect Google Calendar."],
                                       "Pehle calendar connect karna hoga." if hinglish else "Connect your calendar first.")
            res = await self.mcp.call("google", "calendar_events", {})
            if not res.get("ok"):
                raise RuntimeError(res.get("text") or "Calendar did not answer")
            return hoverboard.calendar_report(res["data"]["events"], hinglish=hinglish)
        if kind == "search":
            if self.web_search is None:
                raise RuntimeError("Web search is not set up")
            return hoverboard.search_report(job["query"], await self.web_search(job["query"], 6), hinglish=hinglish)
        raise RuntimeError(f"Unknown job {kind}")

    def chip(self, chip_id: str, *, hinglish: bool = False) -> dict[str, Any]:
        """A chip on a card, such as "mail:24h", starts the matching job."""
        if chip_id.startswith("mail:"):
            return self.submit({"kind": "mail", "filter": chip_id.split(":", 1)[1]}, hinglish=hinglish)
        raise ValueError(f"Unknown chip {chip_id}")
