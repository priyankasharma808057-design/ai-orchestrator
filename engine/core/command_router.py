"""The 3-tier command router behind the Aurora HUD (Alt+Space, or "Hey Sutra" when on).

Tier 0  deterministic grammar, English and Hinglish, no model, under 50 ms:
        open/kholo, play on YouTube/chalao, search ... on ..., WhatsApp messages
        ("Rahul ko WhatsApp pe message bhejo"), picking a chip ("2 number wala"), cancel.
Tier 1  Sutra AI Core (local) in Mode B turns a free-form sentence into the same intents,
        only when the Resource Governor allows a local model (not in Lite, and at least
        1.5 GB of RAM free); otherwise the request skips straight to Tier 2.
Tier 2  the Guider AI dispatcher (core/dispatcher.py) for real work: files, research, code.

Every reply is a HUD payload. Multi-step requests are small sessions:

    "Rahul ko WhatsApp pe message bhejo"
      -> choose   numbered chips, one per matching contact
    "2 number wala"
      -> listening WhatsApp opens on that chat, the mic stays open for 2.5 s
    (silence)
      -> needs_input light-red banner "Please type or speak your message", inline box
    "kal 5 baje milte hain"
      -> confirm  cleaned text is pasted, a 2-second Send/Cancel pill counts down
    (pill ends, or the person said "bhej do")
      -> success  Rust presses Enter in the focused chat

The router never types or presses keys itself: it returns `actions` for the Rust shell
(open, paste, press). Only the person's own words are pasted, and only into the chat they
picked.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from core import dictation, hoverboard
from core.dispatcher import detect_language
from core.task_scheduler import classify

log = logging.getLogger("engine.router")

LISTEN_MS = 2500
PILL_SECONDS = 2
SESSION_TTL = 300
MAX_REVERTS = 10
Emit = Callable[[dict[str, Any]], Awaitable[None]]

ORDINALS = {"first": 1, "pehla": 1, "pehle": 1, "pahla": 1, "ek": 1, "one": 1,
            "second": 2, "doosra": 2, "dusra": 2, "doosre": 2, "dusre": 2, "do": 2, "two": 2,
            "third": 3, "teesra": 3, "tisra": 3, "teesre": 3, "teen": 3, "three": 3,
            "fourth": 4, "chautha": 4, "char": 4, "chaar": 4, "four": 4,
            "fifth": 5, "paanchva": 5, "panch": 5, "paanch": 5, "five": 5,
            "last": -1, "aakhri": -1, "akhri": -1}

_POLITE = r"(?:\s*(?:please|plz|pls|na|jara|zara|ji))*"
_OPEN = [re.compile(r"^(?:please\s+)?(?:open|launch|start|run)\s+(?:the\s+|my\s+)?(?P<app>.+?)(?:\s+app)?" + _POLITE + r"$", re.I),
         re.compile(r"^(?P<app>.+?)(?:\s+app)?\s+(?:kholo|khol\s*do|kholna|chalu\s+karo|start\s+karo|open\s+karo|"
                    r"open\s+kar\s*do|launch\s+karo)" + _POLITE + r"$", re.I)]
_PLAY = [re.compile(r"^(?:play|put\s+on)\s+(?P<q>.+?)\s+on\s+(?:youtube|yt)" + _POLITE + r"$", re.I),
         re.compile(r"^(?:youtube|yt)\s+(?:pe|par|par\s+se)\s+(?P<q>.+?)\s+(?:chalao|lagao|bajao|play\s+karo|"
                    r"chala\s+do|laga\s+do|baja\s+do)" + _POLITE + r"$", re.I),
         re.compile(r"^(?P<q>.+?)\s+(?:youtube|yt)\s+(?:pe|par)\s+(?:chalao|lagao|bajao|play\s+karo|chala\s+do|"
                    r"laga\s+do|baja\s+do)" + _POLITE + r"$", re.I)]
_SEARCH = [re.compile(r"^(?:search|look\s+up|find)\s+(?:for\s+)?(?P<q>.+?)\s+on\s+(?P<site>.+?)" + _POLITE + r"$", re.I),
           re.compile(r"^(?P<site>[\w\s]+?)\s+(?:pe|par|mein|me)\s+(?P<q>.+?)\s+(?:search\s+karo|search\s+kar\s*do|"
                      r"dhundo|dhoondo|khojo|dekho)" + _POLITE + r"$", re.I),
           re.compile(r"^(?:google|search)\s+(?P<q>.+?)" + _POLITE + r"$", re.I)]
_MSG = [re.compile(r"^(?P<who>.+?)\s+ko\s+(?:whatsapp|wa|whats\s+app)\s+(?:pe|par|par\s+se|pe\s+se)\s+"
                   r"(?:message|msg|text)\s+(?:bhejo|bhej\s*do|karo|kar\s*do|send\s+karo)"
                   r"(?:\s+(?:ki|that|ke)\s+(?P<text>.+))?$", re.I),
        re.compile(r"^(?:send\s+)?(?:a\s+)?(?:whatsapp|wa)\s+(?:message\s+)?to\s+(?P<who>.+?)"
                   r"(?:\s+(?:saying|that)\s+(?P<text>.+))?$", re.I),
        re.compile(r"^(?:message|text)\s+(?P<who>.+?)\s+on\s+(?:whatsapp|wa)(?:\s+(?:saying|that)\s+(?P<text>.+))?$",
                   re.I)]
_PICK_NUM = re.compile(r"^(?:number\s+)?(?P<n>\d{1,2})(?:\s*(?:number|no\.?|nambar)\s*(?:wala|wali|waale|vala)?)?"
                       r"(?:\s+(?:wala|wali|waale|vala|one|please|wale)\b)?(?:\s+\w+){0,2}$", re.I)
_PICK_WORD = re.compile(r"^(?:the\s+)?(?P<w>[a-z]+)(?:\s+(?:wala|wali|waale|one|vala|wale|number))?(?:\s+\w+){0,2}$", re.I)

INTENT_PROMPT = """Turn the request into ONE JSON object, nothing else:
{"intent": "open" | "play" | "search" | "message" | "task",
 "app": "<app or website, for open/search>", "query": "<what to search or play>",
 "contact": "<person, for message>", "text": "<message words, if given>"}
Use "task" for anything that needs real work (files, documents, research, code, questions).
The request may be in English, Hindi or Hinglish."""


@dataclass
class Session:
    id: str
    kind: str                       # message | task
    state: str
    data: dict[str, Any] = field(default_factory=dict)
    updated: float = field(default_factory=time.time)


def pick_index(text: str, count: int) -> int | None:
    """'2', '2 number wala', 'doosra', 'last one' -> a 0-based index, or None."""
    t = text.strip().lower().rstrip(".!?")
    m = _PICK_NUM.match(t)
    if m:
        n = int(m.group("n"))
        return n - 1 if 1 <= n <= count else None
    m = _PICK_WORD.match(t)
    if m and m.group("w") in ORDINALS:
        n = ORDINALS[m.group("w")]
        if n == -1:
            return count - 1 if count else None
        return n - 1 if n <= count else None
    return None


def whatsapp_links(phone: str, text: str = "") -> tuple[str, str]:
    digits = re.sub(r"\D", "", phone)
    q = {"phone": digits}
    if text:
        q["text"] = text
    query = urllib.parse.urlencode(q, quote_via=urllib.parse.quote)
    return f"whatsapp://send?{query}", f"https://web.whatsapp.com/send?{query}"


class CommandRouter:
    def __init__(self, *, resolver, contacts, governor=None, llm=None, dispatcher=None, emit: Emit | None = None,
                 tools_for: Callable[[], Any] | None = None, web_search=None, lane=None):
        self.resolver = resolver
        self.contacts = contacts
        self.governor = governor
        self.llm = llm
        self.dispatcher = dispatcher
        self._emit = emit
        self._tools_for = tools_for or (lambda: None)
        self.web_search = web_search
        self.lane = lane
        self.sessions: dict[str, Session] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.reverts: dict[str, Any] = {}

    # --- payloads ---------------------------------------------------------------------------
    @staticmethod
    def payload(session: str | None, state: str, title: str, *, tier: int = 0, chips: list[dict] | None = None,
                banner: str | None = None, input: bool = False, pill: dict | None = None,
                listen_ms: int | None = None, actions: list[dict] | None = None,
                result: dict | None = None) -> dict[str, Any]:
        return {"session": session, "state": state, "title": title, "tier": tier, "chips": chips or [],
                "banner": banner, "input": input, "pill": pill, "listen_ms": listen_ms,
                "actions": actions or [], "result": result}

    def _session(self, kind: str, state: str, **data: Any) -> Session:
        self._expire()
        s = Session(uuid.uuid4().hex[:10], kind, state, dict(data))
        self.sessions[s.id] = s
        return s

    def _expire(self) -> None:
        cutoff = time.time() - SESSION_TTL
        for sid in [k for k, s in self.sessions.items() if s.updated < cutoff]:
            self.sessions.pop(sid, None)

    def _open_action(self, res) -> dict[str, Any]:
        return {"do": "open", "target": res.target, "launch": res.launch, "label": res.label}

    # --- entry points ---------------------------------------------------------------------
    async def route(self, text: str, *, session: str | None = None) -> dict[str, Any]:
        text = (text or "").strip()
        s = self.sessions.get(session or "")
        if s:
            s.updated = time.time()
            if dictation.is_cancel(text):
                return self.cancel(s.id)
            return await self._continue(s, text)
        if not text:
            return self.payload(None, "idle", "Say or type what you need")
        if dictation.is_cancel(text):
            return self.payload(None, "idle", "Cancelled")
        job = classify(text) if self.lane is not None else None
        if job is not None:
            hinglish = detect_language(text).startswith(("Hinglish", "Hindi"))
            sub = self.lane.submit(job, hinglish=hinglish)
            return self.payload(None, "processing", {"mail": "Checking your email", "calendar": "Checking your calendar",
                                                     "search": "Searching the web"}[job["kind"]],
                                result={"job": sub["job"], "background": True})
        hit = self.tier0(text)
        if hit is not None:
            return await self._run(hit, tier=0, original=text)
        allowed, why = self.governor.local_llm_allowed() if self.governor else (False, "no governor")
        if allowed and self.llm is not None:
            intent = await self.tier1(text)
            if intent and intent.get("intent") != "task":
                return await self._run(intent, tier=1, original=text)
        else:
            log.debug("Tier 1 skipped: %s", why)
        return self.tier2(text)

    async def revert(self, report_id: str) -> dict[str, Any]:
        """The drawer's Revert: puts the project's files back as they were before that run's edits."""
        tools = self.reverts.pop(report_id, None)
        if tools is None:
            raise KeyError(report_id)
        return await tools.undo()

    def cancel(self, session: str) -> dict[str, Any]:
        self.sessions.pop(session, None)
        task = self.tasks.pop(session, None)
        if task and not task.done():
            task.cancel()
        return self.payload(session, "idle", "Cancelled", actions=[{"do": "stop_listening"}])

    async def event(self, session: str, kind: str, value: str = "") -> dict[str, Any]:
        """HUD events: silence (the 2.5 s window closed), pill_done (2 s ran out), send, cancel."""
        s = self.sessions.get(session)
        if not s:
            return self.payload(session, "idle", "That request has finished")
        s.updated = time.time()
        if kind == "cancel":
            return self.cancel(session)
        if kind == "silence" and s.state == "listening":
            s.state = "needs_input"
            return self.payload(s.id, "needs_input", f"Message for {s.data['name']}",
                                banner="Please type or speak your message", input=True, listen_ms=None,
                                actions=[{"do": "keep_listening"}])
        if kind in ("pill_done", "send") and s.state == "confirm":
            return self._send(s)
        if kind == "pick" and s.state == "choose":
            return self._picked(s, value)
        return self.payload(s.id, s.state, "Waiting for you", input=s.state in ("listening", "needs_input"))

    # --- tier 0 -------------------------------------------------------------------------------
    def tier0(self, text: str) -> dict[str, Any] | None:
        t = re.sub(r"\s+", " ", text.strip().rstrip(".!?")).strip()
        m = _OPEN[1].match(t)
        if m and len(m.group("app").split()) <= 4:
            return {"intent": "open", "app": m.group("app").strip()}
        for rx in _MSG:
            m = rx.match(t)
            if m:
                who = re.sub(r"^(?:to\s+)", "", m.group("who").strip(), flags=re.I)
                return {"intent": "message", "contact": who, "text": (m.group("text") or "").strip()}
        for rx in _PLAY:
            m = rx.match(t)
            if m:
                return {"intent": "play", "query": m.group("q").strip()}
        for rx in _SEARCH:
            m = rx.match(t)
            if m:
                site = (m.groupdict().get("site") or "google").strip()
                if self.resolver.web_target(site) is None and site.lower() not in ("google", "web", "internet"):
                    continue
                return {"intent": "search", "app": site, "query": m.group("q").strip()}
        for rx in _OPEN:
            m = rx.match(t)
            if m:
                app = m.group("app").strip()
                if len(app.split()) <= 4:
                    return {"intent": "open", "app": app}
        return None

    # --- tier 1 -------------------------------------------------------------------------------
    async def tier1(self, text: str) -> dict[str, Any] | None:
        try:
            intent, _usage = await asyncio.wait_for(self.llm.chat_json(INTENT_PROMPT, text, max_tokens=200), 25)
        except Exception as exc:  # noqa: BLE001 - any local model failure falls through to Tier 2
            log.info("Tier 1 failed, using Tier 2: %s", exc)
            return None
        if not isinstance(intent, dict) or intent.get("intent") not in ("open", "play", "search", "message", "task"):
            return None
        return intent

    # --- tier 2 -------------------------------------------------------------------------------
    def tier2(self, text: str) -> dict[str, Any]:
        if self.dispatcher is None:
            return self.payload(None, "blocked", "Sutra can't handle that yet", tier=2,
                                banner="Add a cloud model in Settings > Guider AI & Models")
        ok, why = self.dispatcher.ready()
        if not ok:
            return self.payload(None, "blocked", why, tier=2)
        s = self._session("task", "processing", request=text)

        async def run() -> None:
            try:
                tools = self._tools_for()
                report = await self.dispatcher.dispatch(text, tools=tools, web_only=self.web_search)
                state = "success" if report.get("status") == "done" else "blocked"
                diffs = await tools.changes() if tools is not None and report.get("undo") else None
                card = hoverboard.dispatch_report(report, diffs=diffs)
                if diffs:
                    self.reverts[card["id"]] = tools
                    while len(self.reverts) > MAX_REVERTS:
                        self.reverts.pop(next(iter(self.reverts)))
                payload = self.payload(s.id, state, "Done" if state == "success" else "Stopped", tier=2, result=card)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("Dispatch failed")
                payload = self.payload(s.id, "blocked", f"Something went wrong: {exc}", tier=2)
            self.sessions.pop(s.id, None)
            if self._emit:
                await self._emit({"type": "aurora.result", **payload})

        self.tasks[s.id] = asyncio.create_task(run())
        return self.payload(s.id, "processing", "Working on it", tier=2)

    # --- intents ------------------------------------------------------------------------------
    async def _run(self, intent: dict[str, Any], *, tier: int, original: str) -> dict[str, Any]:
        kind = intent.get("intent")
        if kind == "open":
            res = self.resolver.resolve(str(intent.get("app") or ""))
            if res.kind == "none":
                return self.tier2(original) if tier == 1 else self.payload(None, "blocked", res.detail, tier=tier)
            return self.payload(None, "success", f"Opening {res.label}", tier=tier, actions=[self._open_action(res)])
        if kind == "play":
            res = await asyncio.to_thread(self.resolver.youtube, str(intent.get("query") or ""))
            return self.payload(None, "success", f"Playing {intent.get('query')}", tier=tier,
                                actions=[self._open_action(res)])
        if kind == "search":
            site = str(intent.get("app") or "google")
            site = "google" if site.lower() in ("web", "internet") else site
            res = self.resolver.resolve(site, query=str(intent.get("query") or ""))
            if res.kind == "none":
                res = self.resolver.resolve("google", query=f"{intent.get('query')} {site}")
            return self.payload(None, "success", f"Searching {res.label}", tier=tier, actions=[self._open_action(res)])
        if kind == "message":
            return self._message(str(intent.get("contact") or ""), str(intent.get("text") or ""), tier=tier,
                                 lang=detect_language(original))
        return self.tier2(original)

    def _message(self, who: str, text: str, *, tier: int, lang: str) -> dict[str, Any]:
        people = self.contacts.search(who, need="phone") if who else []
        if not people:
            return self.payload(None, "needs_input", f"I couldn't find {who or 'that person'} in your contacts",
                                tier=tier, banner="Add them in Settings > Contacts, or import a .vcf file")
        s = self._session("message", "choose", who=who, people=people, text=text, lang=lang, tier=tier)
        if len(people) == 1:
            return self._picked(s, "1")
        chips = [{"id": str(i + 1), "label": p["name"], "sub": p["masked"]} for i, p in enumerate(people)]
        return self.payload(s.id, "choose", f"Which {who}?", tier=tier, chips=chips, input=True,
                            listen_ms=LISTEN_MS * 2)

    async def _continue(self, s: Session, text: str) -> dict[str, Any]:
        if s.kind == "message" and s.state == "choose":
            return self._picked(s, text)
        if s.kind == "message" and s.state in ("listening", "needs_input"):
            return self._dictated(s, text)
        if s.kind == "message" and s.state == "confirm":
            if dictation.wants_send(text) or text.lower() in ("send", "haan", "yes", "ok", "bhejo"):
                return self._send(s)
            return self._dictated(s, text)
        return self.payload(s.id, s.state, "Still working on it", tier=s.data.get("tier", 2))

    def _picked(self, s: Session, text: str) -> dict[str, Any]:
        people = s.data["people"]
        idx = pick_index(text, len(people))
        if idx is None:
            narrowed = [p for p in people if all(w in p["name"].lower() for w in text.lower().split())]
            idx = people.index(narrowed[0]) if len(narrowed) == 1 else None
        if idx is None:
            chips = [{"id": str(i + 1), "label": p["name"], "sub": p["masked"]} for i, p in enumerate(people)]
            return self.payload(s.id, "choose", "Say the number, like \"2 number wala\"", chips=chips, input=True,
                                tier=s.data["tier"], listen_ms=LISTEN_MS * 2)
        person = people[idx]
        s.data.update(name=person["name"], phone=person["phone"])
        app_link, web_link = whatsapp_links(person["phone"])
        native = self.resolver.find_app("whatsapp")
        s.data["link"] = app_link if native else web_link
        open_action = {"do": "open", "target": s.data["link"], "launch": "uri" if native else "url",
                       "label": f"WhatsApp: {person['name']}"}
        if s.data.get("text"):
            return self._dictated(s, s.data.pop("text"), extra=[open_action])
        s.state = "listening"
        return self.payload(s.id, "listening", f"Message for {person['name']}", tier=s.data["tier"],
                            listen_ms=LISTEN_MS, input=True, actions=[open_action, {"do": "listen"}])

    def _dictated(self, s: Session, raw: str, *, extra: list[dict] | None = None) -> dict[str, Any]:
        text, send_now = dictation.clean(raw)
        if not text:
            s.state = "needs_input"
            return self.payload(s.id, "needs_input", f"Message for {s.data['name']}", tier=s.data["tier"],
                                banner="Please type or speak your message", input=True, actions=extra)
        s.data["message"] = text
        actions = list(extra or []) + [{"do": "paste", "text": text, "delay_ms": 900 if extra else 0}]
        if send_now:
            s.state = "confirm"
            return self._send(s, actions)
        s.state = "confirm"
        return self.payload(s.id, "confirm", f"Send to {s.data['name']}?", tier=s.data["tier"],
                            pill={"seconds": PILL_SECONDS, "send": "Send", "cancel": "Cancel", "preview": text},
                            actions=actions)

    def _send(self, s: Session, actions: list[dict] | None = None) -> dict[str, Any]:
        self.sessions.pop(s.id, None)
        return self.payload(s.id, "success", f"Sent to {s.data['name']}", tier=s.data["tier"],
                            actions=list(actions or []) + [{"do": "press", "key": "enter"}],
                            result={"status": "done", "spoken_brief": f"Sent to {s.data['name']}."})
