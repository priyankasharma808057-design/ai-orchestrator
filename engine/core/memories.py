"""Settings > Memory: the person's standing rules, written in plain text.

The person types free text ("I prefer short emails. Call my manager Neha ma'am. Never
book meetings before 10."). On save Sutra splits it into separate rules, each a row of
`user_memories`:

    {"id": "...", "category": "style", "rule_text": "Keep emails short.", "enabled": true,
     "updated_at": "..."}

Extraction uses the local model in Mode B when the Resource Governor allows it, and a
deterministic sentence splitter otherwise (so Lite PCs still get cards). The UI shows
each row as an editable card that can be switched off or deleted.

Before a model call, `relevant(text)` picks the enabled rules that matter: always the
"style" and "safety" rules, plus the ones that share words with the request. They reach
cloud workers only after secret masking, like everything else.
"""
from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Awaitable, Callable

log = logging.getLogger("engine.memory")

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_memories (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL DEFAULT 'general',
    rule_text TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'text',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""
CATEGORIES = ("style", "people", "schedule", "work", "apps", "safety", "general")
ALWAYS = ("style", "safety")
MAX_RULES = 200
MAX_RULE = 400
SETTING = "memory_text"

_KEYWORDS = {
    "safety": r"\b(never|don'?t|do not|avoid|mat|kabhi nahi|ask (me )?(first|before)|without asking|confirm)\b",
    "style": r"\b(tone|short|brief|formal|casual|reply|replies|write|writing|emails?|language|hinglish|hindi|"
             r"english|emoji|bullet|answer)\b",
    "people": r"\b(my (wife|husband|mom|mother|dad|father|boss|manager|sister|brother|friend|team)|"
              r"ma'?am|sir|bhai|didi|ji\b|call (him|her|them))",
    "schedule": r"\b(morning|evening|night|before \d|after \d|am\b|pm\b|weekend|monday|tuesday|wednesday|"
                r"thursday|friday|saturday|sunday|meeting|calendar|baje)\b",
    "apps": r"\b(chrome|edge|firefox|whatsapp|spotify|youtube|vs ?code|word|excel|outlook|gmail|notion|"
            r"browser|app)\b",
    "work": r"\b(project|code|repo|client|office|work|deadline|python|react|rust|deploy|report)\b",
}
EXTRACT_PROMPT = """Split the person's notes into separate standing rules for an assistant.
Reply with ONE JSON object: {"rules": [{"category": "<style|people|schedule|work|apps|safety|general>",
"rule_text": "<one short rule in the person's own words>"}]}
Keep each rule self-contained. Do not invent rules. Skip greetings and filler."""
_WORD = re.compile(r"[a-z0-9ऀ-ॿ]{3,}")
_STOP = {"the", "and", "for", "with", "that", "this", "you", "your", "are", "from", "have", "all", "but", "not",
         "can", "will", "should", "please", "always", "when", "what", "mujhe", "mera", "meri", "hai", "hain", "aur"}


def categorize(rule: str) -> str:
    low = rule.lower()
    for cat in ("safety", "style", "people", "schedule", "apps", "work"):
        if re.search(_KEYWORDS[cat], low):
            return cat
    return "general"


def split_rules(text: str) -> list[str]:
    """Bullets, numbered lines and sentences become separate rules."""
    out: list[str] = []
    for line in re.split(r"[\r\n]+", text or ""):
        line = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).strip()
        if not line:
            continue
        for part in re.split(r"(?<=[.!?।])\s+(?=[A-Zऀ-ॿ\"'])", line):
            part = part.strip()
            if len(part) >= 4:
                out.append(part[:MAX_RULE])
    return list(dict.fromkeys(out))[:MAX_RULES]


def words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _STOP}


class Memories:
    def __init__(self, db, *, local_json: Callable[[str, str], Awaitable[dict]] | None = None,
                 local_allowed: Callable[[], bool] = lambda: False):
        self.db = db
        self._local_json = local_json
        self._local_allowed = local_allowed
        db.executescript(SCHEMA)

    # --- read --------------------------------------------------------------------------
    @staticmethod
    def _row(r: dict[str, Any]) -> dict[str, Any]:
        return {"id": r["id"], "category": r["category"], "rule_text": r["rule_text"], "enabled": bool(r["enabled"]),
                "source": r["source"], "updated_at": r["updated_at"]}

    def all(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM user_memories ORDER BY category, updated_at, rowid")
        return [self._row(r) for r in rows]

    def text(self) -> str:
        return self.db.get_setting(SETTING) or ""

    # --- write -------------------------------------------------------------------------
    async def extract(self, text: str) -> tuple[list[dict[str, str]], str]:
        if self._local_json is not None and self._local_allowed():
            try:
                data = await self._local_json(EXTRACT_PROMPT, text[:6000])
                rules = []
                for item in data.get("rules", [])[:MAX_RULES]:
                    rule = str(item.get("rule_text") or "").strip()[:MAX_RULE]
                    cat = str(item.get("category") or "").lower()
                    if rule:
                        rules.append({"category": cat if cat in CATEGORIES else categorize(rule), "rule_text": rule})
                if rules:
                    return rules, "local-model"
            except Exception as exc:  # noqa: BLE001 - fall back to the splitter
                log.info("Local memory extraction failed: %s", exc)
        return [{"category": categorize(r), "rule_text": r} for r in split_rules(text)], "rules"

    async def save_text(self, text: str) -> dict[str, Any]:
        """Replaces the rules that came from the text box; cards the person added by hand stay."""
        text = (text or "")[:20000]
        rules, method = await self.extract(text)
        keep = {r["rule_text"].strip().lower(): r for r in self.all() if r["source"] == "text"}
        self.db.execute("DELETE FROM user_memories WHERE source = 'text'")
        for rule in rules:
            old = keep.get(rule["rule_text"].strip().lower())
            self.db.execute(
                "INSERT INTO user_memories(id, category, rule_text, enabled, source, updated_at) "
                "VALUES(?, ?, ?, ?, 'text', CURRENT_TIMESTAMP)",
                (old["id"] if old else uuid.uuid4().hex[:12], old["category"] if old else rule["category"],
                 rule["rule_text"], 1 if (old is None or old["enabled"]) else 0))
        self.db.set_setting(SETTING, text)
        return {"method": method, "memories": self.all()}

    def add(self, rule_text: str, category: str = "") -> dict[str, Any]:
        rule_text = (rule_text or "").strip()[:MAX_RULE]
        if not rule_text:
            raise ValueError("A memory needs some text")
        if len(self.all()) >= MAX_RULES:
            raise ValueError("Memory is full (200 rules); delete some first")
        cid = uuid.uuid4().hex[:12]
        cat = category if category in CATEGORIES else categorize(rule_text)
        self.db.execute("INSERT INTO user_memories(id, category, rule_text, enabled, source) VALUES(?, ?, ?, 1, 'manual')",
                        (cid, cat, rule_text))
        return self._row(self.db.query_one("SELECT * FROM user_memories WHERE id = ?", (cid,)))

    def update(self, mid: str, *, rule_text: str | None = None, category: str | None = None,
               enabled: bool | None = None) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM user_memories WHERE id = ?", (mid,))
        if not row:
            return None
        text = (rule_text.strip()[:MAX_RULE] if rule_text is not None else row["rule_text"]) or row["rule_text"]
        cat = category if category in CATEGORIES else row["category"]
        on = int(enabled) if enabled is not None else row["enabled"]
        self.db.execute("UPDATE user_memories SET rule_text = ?, category = ?, enabled = ?, "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = ?", (text, cat, on, mid))
        return self._row(self.db.query_one("SELECT * FROM user_memories WHERE id = ?", (mid,)))

    def delete(self, mid: str) -> bool:
        return self.db.execute("DELETE FROM user_memories WHERE id = ?", (mid,)).rowcount > 0

    # --- use ---------------------------------------------------------------------------
    def relevant(self, request: str, k: int = 8) -> list[str]:
        rows = [r for r in self.all() if r["enabled"]]
        want = words(request)
        always = [r["rule_text"] for r in rows if r["category"] in ALWAYS]
        scored = sorted(((len(want & words(r["rule_text"])), r["rule_text"]) for r in rows
                         if r["category"] not in ALWAYS), key=lambda t: -t[0])
        picked = always + [t for score, t in scored if score > 0]
        return picked[:k]

    def prompt_block(self, request: str) -> str:
        rules = self.relevant(request)
        return ("The person's standing rules (from Settings > Memory):\n" + "\n".join(f"- {r}" for r in rules)
                if rules else "")
