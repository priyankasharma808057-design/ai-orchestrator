"""Cleans dictated text before Sutra types it into another app, and spots "send it" / "bhej do".

Rules are deterministic (no AI): drop filler sounds in English and Hindi, collapse a
stutter ("I I want" -> "I want"), tidy spaces around punctuation and capitalize the
first letter. A trailing send phrase is cut off and reported, so "kal milte hain bhej do"
types "Kal milte hain" and sends it without the 2-second confirmation pill.
"""
from __future__ import annotations

import re

FILLERS = ["um", "umm", "ummm", "uh", "uhh", "uhm", "er", "erm", "hmm", "hmmm", "ah", "aah",
           "matlab", "you know", "i mean", "basically", "actually like"]
_FILLER_RE = re.compile(r"(?<![\w'])(?:" + "|".join(re.escape(f) for f in sorted(FILLERS, key=len, reverse=True))
                        + r")(?![\w'])[,.]?", re.I)
_SEND_RE = re.compile(r"[\s,.!]*(?:aur\s+|and\s+)?(?:bhej\s*do|bhejdo|bhej\s+dena|send\s+(?:it|kar\s*do|karo|now)|"
                      r"send\s+kar\s+de|bhej\s+de)\s*[.!]*\s*$", re.I)
_CANCEL_RE = re.compile(r"^\s*(?:cancel|stop|rehne\s+do|mat\s+bhejo|nahi|no|chhodo|band\s+karo)\s*[.!]*\s*$", re.I)
_STUTTER_RE = re.compile(r"\b(\w+)(?:\s+\1\b)+", re.I)


def wants_send(text: str) -> bool:
    return bool(_SEND_RE.search(text or ""))


def is_cancel(text: str) -> bool:
    return bool(_CANCEL_RE.match(text or ""))


def clean(text: str) -> tuple[str, bool]:
    """Returns (cleaned text, send_now)."""
    text = (text or "").strip()
    send_now = wants_send(text)
    if send_now:
        text = _SEND_RE.sub("", text)
    text = _FILLER_RE.sub(" ", text)
    text = _STUTTER_RE.sub(r"\1", text)
    text = re.sub(r"\s+([,.!?])", r"\1", text)
    text = re.sub(r"([,.!?])(?=[^\s\d,.!?])", r"\1 ", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" ,")
    if text:
        text = text[0].upper() + text[1:]
    return text, send_now
