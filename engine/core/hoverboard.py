"""Hover-board reports: what the Aurora HUD shows when a request finishes.

Every finished request becomes one report with two layers:

* Brief Summary Card, on the HUD itself: a title, 2-3 bullets, a status badge and a few
  action chips (for example Today | Last 24h | All Unread).
* Detailed Report Drawer, opened by clicking the card or "View details": sections of
  email previews, file diffs with a one-click Revert, citations and raw results. Esc
  closes it.

Voice reads only `spoken_brief`, one or two short sentences, never the drawer.

Report shape (sent to the UI as JSON):

    {"id", "kind", "status": "done" | "partial" | "blocked" | "needs_input",
     "badge": {"text", "tone": "success" | "info" | "warning" | "danger"},
     "title", "bullets": [...<=3], "spoken_brief", "chips": [{"id", "label", "active"}],
     "details": {"sections": [{"type": "emails" | "events" | "files" | "diff" | "citations" | "raw", ...}]},
     "created"}
"""
from __future__ import annotations

import re
import time
import uuid
from email.utils import parseaddr
from typing import Any

TONES = {"done": "success", "partial": "info", "blocked": "danger", "needs_input": "warning"}
BADGES = {"done": "Done", "partial": "Partly done", "blocked": "Stopped", "needs_input": "Needs you"}
MAIL_FILTERS = [("today", "Today"), ("24h", "Last 24h"), ("unread", "All Unread")]


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def sender(raw: str) -> str:
    name, addr = parseaddr(raw or "")
    return (name or addr or "someone").strip('"')


def make(kind: str, status: str, title: str, bullets: list[str], spoken: str, *, chips: list[dict] | None = None,
         sections: list[dict] | None = None) -> dict[str, Any]:
    status = status if status in TONES else "done"
    return {"id": uuid.uuid4().hex[:10], "kind": kind, "status": status,
            "badge": {"text": BADGES[status], "tone": TONES[status]}, "title": title[:120],
            "bullets": [b[:160] for b in bullets if b][:3], "spoken_brief": spoken[:240], "chips": chips or [],
            "details": {"sections": sections or []}, "created": time.time()}


def mail_report(messages: list[dict[str, Any]], active: str = "today", *, hinglish: bool = False) -> dict[str, Any]:
    chips = [{"id": f"mail:{key}", "label": label, "active": key == active} for key, label in MAIL_FILTERS]
    label = dict(MAIL_FILTERS)[active] if active in dict(MAIL_FILTERS) else "Today"
    unread = [m for m in messages if m.get("unread")]
    if not messages:
        spoken = "Koi naya email nahi hai." if hinglish else "No new email."
        return make("mail", "done", f"No email · {label}", ["Nothing new here."], spoken, chips=chips)
    people: dict[str, int] = {}
    for m in messages:
        people[sender(m.get("from", ""))] = people.get(sender(m.get("from", "")), 0) + 1
    top = sorted(people.items(), key=lambda kv: -kv[1])[:3]
    bullets = [f"{_plural(len(messages), 'email')}, {len(unread)} unread",
               "From " + ", ".join(f"{n} ({c})" if c > 1 else n for n, c in top)]
    first = messages[0]
    bullets.append(f"Latest: {first.get('subject') or '(no subject)'} from {sender(first.get('from', ''))}")
    if hinglish:
        spoken = f"{_plural(len(messages), 'email')} hain, {len(unread)} unread. Sabse naya {sender(first.get('from', ''))} se hai."
    else:
        spoken = f"You have {_plural(len(messages), 'email')}, {len(unread)} unread. The latest is from {sender(first.get('from', ''))}."
    section = {"type": "emails", "items": [{"id": m.get("id"), "from": sender(m.get("from", "")),
                                            "subject": m.get("subject", ""), "date": m.get("date", ""),
                                            "preview": m.get("snippet", "")[:300], "unread": bool(m.get("unread"))}
                                           for m in messages]}
    return make("mail", "done", f"Email · {label}", bullets, spoken, chips=chips, sections=[section])


def calendar_report(events: list[dict[str, Any]], *, hinglish: bool = False) -> dict[str, Any]:
    if not events:
        return make("calendar", "done", "Calendar · Today", ["Nothing on your calendar."],
                    "Aaj calendar khaali hai." if hinglish else "Your calendar is clear today.")

    def clock(value: str) -> str:
        m = re.search(r"T(\d{2}):(\d{2})", value or "")
        return f"{m.group(1)}:{m.group(2)}" if m else "all day"
    bullets = [f"{_plural(len(events), 'event')} today"]
    bullets += [f"{clock(e.get('start', ''))} {e.get('summary', '')}" for e in events[:2]]
    first = events[0]
    spoken = (f"Aaj {_plural(len(events), 'event')} hain. Pehla {clock(first.get('start', ''))} baje {first.get('summary', '')}."
              if hinglish else
              f"You have {_plural(len(events), 'event')} today. First up at {clock(first.get('start', ''))}: {first.get('summary', '')}.")
    return make("calendar", "done", "Calendar · Today", bullets, spoken,
                sections=[{"type": "events", "items": events}])


def search_report(query: str, results: list[dict[str, str]], *, hinglish: bool = False) -> dict[str, Any]:
    if not results:
        return make("search", "partial", f"Search · {query}", ["No results came back."],
                    "Kuch nahi mila." if hinglish else "I found nothing for that.")
    bullets = [r.get("title", "")[:150] for r in results[:3]]
    spoken = (f"{_plural(len(results), 'result')} mile. Sabse upar: {results[0].get('title', '')}." if hinglish else
              f"I found {_plural(len(results), 'result')}. The top one is {results[0].get('title', '')}.")
    return make("search", "done", f"Search · {query}", bullets, spoken,
                sections=[{"type": "citations", "items": [{"title": r.get("title", ""), "url": r.get("url", ""),
                                                           "snippet": r.get("snippet", "")} for r in results]}])


def dispatch_report(report: dict[str, Any], *, diffs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Turns a Guider run (core/dispatcher.py) into a hover-board card."""
    status = "done" if report.get("status") == "done" else "blocked"
    summary = (report.get("summary") or "").strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?।])\s+", summary) if s.strip()]
    changed = report.get("changed") or []
    bullets = sentences[:2] + ([f"Changed {_plural(len(changed), 'file')}"] if changed else [])
    chips = [{"id": "undo", "label": "Revert all"}] if report.get("undo") and changed else []
    sections: list[dict[str, Any]] = []
    if diffs:
        sections.append({"type": "diff", "files": diffs, "revert": bool(report.get("undo"))})
    elif changed:
        sections.append({"type": "files", "items": changed})
    if summary:
        sections.append({"type": "raw", "text": summary})
    spoken = report.get("spoken_brief") or (sentences[0] if sentences else "Done.")
    out = make("task", status, "Done" if status == "done" else "Stopped", bullets or ["Finished."], spoken,
               chips=chips, sections=sections)
    out["run"] = report.get("run")
    return out
