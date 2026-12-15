"""People Sutra can message: a small local address book in sutra.db.

Contacts come from a .vcf export (phone, Google Contacts or Outlook can all export one),
from the Google connector's read-only People API sync, or from Settings by hand. They
never leave the PC; the router only uses them to fill a messaging deep link and to show
numbered choices when a name matches more than one person.
"""
from __future__ import annotations

import re
import uuid
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT,
    email TEXT,
    note TEXT,
    source TEXT NOT NULL DEFAULT 'manual',   -- manual | vcf | google
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS contacts_name ON contacts(name);
"""


class ContactError(ValueError):
    pass


def clean_phone(raw: str | None) -> str:
    """Digits with an optional leading +; WhatsApp deep links need the country code."""
    if not raw:
        return ""
    raw = raw.strip()
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""
    if raw.startswith("00"):
        digits = digits[2:]
    elif not raw.startswith("+") and len(digits) == 10:
        digits = "91" + digits          # bare 10-digit numbers are Indian mobiles
    return "+" + digits


def masked(phone: str) -> str:
    return f"•••• {phone[-4:]}" if len(phone) >= 4 else phone


def parse_vcf(text: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    # Unfold continuation lines (RFC 6350 3.2).
    text = re.sub(r"\r?\n[ \t]", "", text)
    for block in re.findall(r"BEGIN:VCARD(.*?)END:VCARD", text, re.S | re.I):
        card: dict[str, str] = {}
        for line in block.splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            prop = key.split(";")[0].upper()
            value = value.strip()
            if prop == "FN" and value:
                card["name"] = value
            elif prop == "N" and "name" not in card:
                parts = [p for p in value.split(";")[:2] if p]
                if parts:
                    card["name"] = " ".join(reversed(parts))
            elif prop == "TEL" and value and "phone" not in card:
                card["phone"] = value
            elif prop == "EMAIL" and value and "email" not in card:
                card["email"] = value
        if card.get("name") and (card.get("phone") or card.get("email")):
            out.append(card)
    return out


class Contacts:
    def __init__(self, db):
        self.db = db
        db.executescript(SCHEMA)

    def all(self) -> list[dict[str, Any]]:
        return [self.public(r) for r in self.db.query("SELECT * FROM contacts ORDER BY name COLLATE NOCASE")]

    @staticmethod
    def public(row: dict[str, Any]) -> dict[str, Any]:
        return {"id": row["id"], "name": row["name"], "phone": row["phone"] or "", "email": row["email"] or "",
                "note": row.get("note") or "", "source": row["source"], "masked": masked(row["phone"] or "")}

    def add(self, name: str, *, phone: str = "", email: str = "", note: str = "", source: str = "manual") -> dict:
        name = name.strip()[:120]
        if not name:
            raise ContactError("A contact needs a name")
        phone = clean_phone(phone)
        if not phone and not email:
            raise ContactError("Add a phone number or an email address")
        existing = self.db.query_one("SELECT id FROM contacts WHERE name = ? AND COALESCE(phone,'') = ?",
                                     (name, phone))
        cid = existing["id"] if existing else uuid.uuid4().hex[:12]
        self.db.execute(
            "INSERT OR REPLACE INTO contacts(id, name, phone, email, note, source, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)", (cid, name, phone, email.strip()[:200], note[:200], source))
        return self.public(self.db.query_one("SELECT * FROM contacts WHERE id = ?", (cid,)))

    def delete(self, cid: str) -> bool:
        return self.db.execute("DELETE FROM contacts WHERE id = ?", (cid,)).rowcount > 0

    def import_vcf(self, text: str, source: str = "vcf") -> int:
        count = 0
        for card in parse_vcf(text)[:5000]:
            try:
                self.add(card["name"], phone=card.get("phone", ""), email=card.get("email", ""), source=source)
                count += 1
            except ContactError:
                continue
        return count

    def search(self, name: str, *, need: str = "phone") -> list[dict[str, Any]]:
        """People whose name contains every word of `name` (word-prefix match), best first."""
        words = [w for w in re.findall(r"\w+", name.lower()) if w]
        if not words:
            return []
        rows = self.db.query("SELECT * FROM contacts")
        scored = []
        for r in rows:
            if need == "phone" and not r["phone"]:
                continue
            parts = re.findall(r"\w+", r["name"].lower())
            if all(any(p.startswith(w) for p in parts) for w in words):
                exact = sum(1 for w in words if w in parts)
                scored.append((-exact, len(r["name"]), r))
        scored.sort(key=lambda t: (t[0], t[1], t[2]["name"]))
        return [self.public(r) for *_, r in scored[:9]]
