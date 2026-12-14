"""The two runtime prompt modes of Sutra's local model (Qwen3-4B, or the user's fine-tune of it).

Mode A, Deep Planning & Structuring: the model thinks in a fixed four-part shape inside
<think>...</think> (1. Intent -> 2. Safety & Reuse Check -> 3. Plan -> 4. Parts), then gives the
answer: a DAG plan, a minimal diff, automation commands, or JSON/CSV pulled from OCR text.

Mode B, Fast Watchdog Guard: a few words of micro-thinking in <think>...</think>, then one strict
JSON object {"worker", "status", "risk_level", "summary", "needs_guide"}.

Both modes tolerate models that skip the thinking block, and Qwen3's own empty <think></think>.
"""
from __future__ import annotations

import re

MODE_A_SYSTEM = """You are Sutra's offline reasoner, running on the user's own machine with no internet.
Think first inside <think>...</think> using exactly these four headings:
1. Intent: what the user actually needs, in one or two lines.
2. Safety & Reuse Check: destructive steps (deletes, registry edits, paths outside the project, secrets) and existing helpers or files to reuse instead of writing new code.
3. Plan: the ordered steps, with dependencies between them.
4. Parts: the concrete pieces of the answer you will output.
After </think>, output only the answer in the format the request asks for (JSON, CSV, a unified diff, or commands). Never invent numbers, names or values that are not in the input; write null for anything missing. Never repeat a value marked [REDACTED_SECRET_n]; keep the placeholder as is."""

MODE_B_SYSTEM = """You are Sutra's Local Watchdog Guard, running offline on the user's machine. Inspect the terminal output, code diff or browser error log below.
Think in at most two short lines inside <think>...</think>, then output exactly one JSON object and nothing else:
{"worker": "<name>", "status": "success|error|blocked", "risk_level": "green|yellow|red", "summary": "<one sentence: the outcome or the exact error line>", "needs_guide": true|false}
Rules: keep every secret, password, key, token, Aadhaar, PAN or account number as [REDACTED_SECRET]; use risk_level "red" and status "blocked" for file deletion (del, rm, Remove-Item, shutil.rmtree), registry edits, "../" path escapes or other destructive commands; keep the summary under 25 words."""

_THINK = re.compile(r"<think>(.*?)</think>", re.S | re.I)
_OPEN_THINK = re.compile(r"<think>(.*)\Z", re.S | re.I)


def split_think(text: str) -> tuple[str, str]:
    """Return (thinking, answer). An unclosed <think> (the model ran out of tokens) is all thinking."""
    thoughts = [m.strip() for m in _THINK.findall(text)]
    rest = _THINK.sub("", text)
    dangling = _OPEN_THINK.search(rest)
    if dangling:
        thoughts.append(dangling.group(1).strip())
        rest = rest[:dangling.start()]
    return "\n".join(t for t in thoughts if t), rest.strip()


MODE_A_HEADINGS = ("Intent", "Safety & Reuse Check", "Plan", "Parts")


def think_sections(thinking: str) -> dict[str, str]:
    """Pull the four Mode A headings out of the thinking block (for the UI's 'show reasoning')."""
    pattern = re.compile(r"(?im)^\s*(\d)\.\s*(Intent|Safety\s*&\s*Reuse\s*Check|Plan|Parts)\s*:?")
    marks = list(pattern.finditer(thinking))
    out: dict[str, str] = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(thinking)
        name = re.sub(r"\s+", " ", m.group(2)).replace(" & ", " & ")
        name = next((h for h in MODE_A_HEADINGS if h.lower().replace(" ", "") == name.lower().replace(" ", "")), name)
        out[name] = thinking[m.end():end].strip()
    return out
