"""Local Watchdog Supervisor: deterministic pre-gate, SLM log compressor, privacy redactor.

Order of work for every terminal result or diff:

1. Redact secrets and PII locally (they never reach a cloud model).
2. Run cheap Python checks: exit code, error regexes, line counts, secret hits,
   destructive-change detection. A clean, short success never wakes the local model.
3. Only for long logs, failures or diffs that need a semantic summary, acquire the
   local SLM, ask for the strict ~50-token JSON report, then release it.
4. If the SLM is not installed or fails, fall back to a deterministic report, so a
   missing model never blocks work.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from connectors.os_control import scan_command
from core.llm_lifecycle import LlmLifecycle, LlmUnavailable
from core.prompts import MODE_B_SYSTEM

log = logging.getLogger("engine.watchdog")

WATCHDOG_SYSTEM_PROMPT = MODE_B_SYSTEM  # Mode B: fast watchdog guard

SHORT_OUTPUT_LINES = 40
SHORT_OUTPUT_CHARS = 4000
HEAD_LINES, TAIL_LINES, MAX_ERROR_LINES = 20, 60, 20
SUMMARY_CHARS = 200

# --- secrets & PII ------------------------------------------------------------
_SECRET_RULES: list[tuple[str, re.Pattern[str], int]] = [
    ("private_key", re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----[\s\S]+?-----END (?:[A-Z ]+ )?PRIVATE KEY-----"), 0),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"), 0),
    ("openai_key", re.compile(r"\bsk-(?:proj-|or-v1-)?[A-Za-z0-9_\-]{20,}"), 0),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"), 0),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 0),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), 0),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"), 0),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"), 0),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), 0),
    ("bearer", re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._\-~+/]{16,}=*)"), 1),
    ("url_password", re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:([^\s@/]{3,})@"), 1),
    ("assignment", re.compile(
        r"""(?ix)\b[A-Z0-9_.\-]*(?:api[_\-]?key|secret|token|passw(?:or)?d|pwd|private[_\-]?key|access[_\-]?key|client[_\-]?secret)[A-Z0-9_.\-]*
            \s*[:=]\s*["']?([^\s"',;]{6,})"""), 1),
]
_PII_RULES: list[tuple[str, re.Pattern[str], int]] = [
    ("email", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), 0),
    ("card", re.compile(r"\b(?:\d[ -]?){13,19}\b"), 0),
    # India: Aadhaar (12 digits, Verhoeff-checked), PAN (AAAAA9999A), bank account numbers next to a label.
    ("aadhaar", re.compile(r"(?<![\d-])[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?![\d-])"), 0),
    ("pan", re.compile(r"\b[A-Z]{3}[ABCFGHJLPT][A-Z]\d{4}[A-Z]\b"), 0),
    ("bank_account", re.compile(
        r"(?i)\b(?:a/?c|acct|account|bank\s*account|khata)(?:\s*(?:no\.?|number|#))?\s*[:\-]?\s*(\d[\d -]{7,20}\d)"), 1),
    ("ifsc", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b"), 0),
]
PII_KINDS = {"email", "card", "aadhaar", "pan", "bank_account", "ifsc"}

_VERHOEFF_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_VERHOEFF_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]


def _verhoeff(number: str) -> bool:
    """Aadhaar numbers carry a Verhoeff check digit; this keeps random 12-digit numbers unmasked."""
    c = 0
    for i, ch in enumerate(reversed(re.sub(r"\D", "", number))):
        c = _VERHOEFF_D[c][_VERHOEFF_P[i % 8][int(ch)]]
    return c == 0


def _luhn(number: str) -> bool:
    digits = [int(d) for d in re.sub(r"\D", "", number)]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


@dataclass
class Redaction:
    text: str
    mapping: dict[str, str] = field(default_factory=dict)   # placeholder -> original
    kinds: dict[str, int] = field(default_factory=dict)

    @property
    def secret_count(self) -> int:
        return sum(v for k, v in self.kinds.items() if k not in PII_KINDS)

    @property
    def pii_count(self) -> int:
        return sum(v for k, v in self.kinds.items() if k in PII_KINDS)


class Redactor:
    """Masks secrets and PII (API keys, passwords, Aadhaar, PAN, bank accounts, cards, emails)
    as [REDACTED_SECRET_n] before any cloud call, and puts the originals back locally afterwards."""

    def __init__(self, *, redact_pii: bool = True, placeholder: str = "[REDACTED_SECRET_{n}]"):
        self.redact_pii = redact_pii
        self.placeholder = placeholder   # the Guider dispatcher uses "{{{{SECRET_{n}}}}}" -> {{SECRET_1}}

    def redact(self, text: str) -> Redaction:
        result = Redaction(text=text)
        seen: dict[str, str] = {}
        counter = [0]

        def placeholder(value: str, kind: str, bucket: str) -> str:
            if value in seen:
                return seen[value]
            counter[0] += 1
            ph = self.placeholder.format(n=counter[0])
            seen[value] = ph
            result.mapping[ph] = value
            result.kinds[kind] = result.kinds.get(kind, 0) + 1
            return ph

        def apply(rules: list[tuple[str, re.Pattern[str], int]], bucket: str) -> None:
            for kind, pattern, group in rules:
                def sub(m: re.Match[str]) -> str:
                    value = m.group(group)
                    if kind == "card" and not _luhn(value):
                        return m.group(0)
                    if kind == "aadhaar" and not _verhoeff(value):
                        return m.group(0)
                    if value.startswith("[REDACTED_") or value.startswith("{{SECRET_"):
                        return m.group(0)
                    ph = placeholder(value, kind, bucket)
                    whole = m.group(0)
                    if group == 0:
                        return ph
                    start, end = m.start(group) - m.start(0), m.end(group) - m.start(0)
                    return whole[:start] + ph + whole[end:]
                result.text = pattern.sub(sub, result.text)

        apply(_SECRET_RULES, "secret")
        if self.redact_pii:
            apply(_PII_RULES, "pii")
        return result

    @staticmethod
    def unredact(text: str, mapping: dict[str, str]) -> str:
        for ph, original in mapping.items():
            text = text.replace(ph, original)
        return text


def contains_secret(text: str) -> bool:
    return Redactor(redact_pii=False).redact(text).secret_count > 0


# --- log analysis -------------------------------------------------------------
ERROR_PATTERNS = re.compile(
    r"(?im)^.*(?:traceback \(most recent call last\)|\berror\b[:\[]|\bexception\b|\bfailed\b|\bfailure\b|"
    r"npm err!|fatal:|panicked at|segmentation fault|\bundefined reference\b|cannot find module|"
    r"modulenotfounderror|syntaxerror|typeerror|referenceerror|assertionerror|\b\d+ failed\b|"
    r"error\[e\d+\]|\bTS\d{4}\b|permission denied|access is denied|command not found|is not recognized).*$"
)


def error_lines(text: str, limit: int = MAX_ERROR_LINES) -> list[str]:
    lines = []
    for m in ERROR_PATTERNS.finditer(text):
        line = m.group(0).strip()
        if line and line not in lines:
            lines.append(line[:300])
        if len(lines) >= limit:
            break
    return lines


def trim_log(text: str, head: int = HEAD_LINES, tail: int = TAIL_LINES) -> str:
    """First 20 lines + last 60 lines + error matches from the middle (spec §5)."""
    lines = text.splitlines()
    if len(lines) <= head + tail:
        return text
    middle = "\n".join(lines[head:-tail])
    middle_errors = error_lines(middle)
    parts = lines[:head]
    parts.append(f"... [{len(lines) - head - tail} lines trimmed] ...")
    if middle_errors:
        parts.append("[error lines from the trimmed part]")
        parts.extend(middle_errors)
    parts.extend(lines[-tail:])
    return "\n".join(parts)


def _one_line(text: str, limit: int = SUMMARY_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _last_meaningful_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""


REPORT_KEYS = ("worker", "status", "risk_level", "summary", "needs_guide")


def validate_report(data: Any, worker: str) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Report is not an object")
    status = data.get("status")
    risk = data.get("risk_level")
    if status not in ("success", "error", "blocked"):
        raise ValueError(f"Bad status {status!r}")
    if risk not in ("green", "yellow", "red"):
        raise ValueError(f"Bad risk_level {risk!r}")
    needs = data.get("needs_guide")
    if not isinstance(needs, bool):
        needs = status != "success"
    return {"worker": str(data.get("worker") or worker)[:60], "status": status, "risk_level": risk,
            "summary": _one_line(str(data.get("summary") or "")), "needs_guide": needs}


_RISK_ORDER = {"green": 0, "yellow": 1, "red": 2}


def _max_risk(a: str, b: str) -> str:
    return a if _RISK_ORDER[a] >= _RISK_ORDER[b] else b


# --- diff analysis --------------------------------------------------------------
@dataclass
class DiffFacts:
    files: list[str]
    added: int
    removed: int
    deleted_files: list[str]
    outside: list[str]
    risky_lines: list[str]

    @property
    def risk(self) -> str:
        if self.deleted_files or self.outside or self.risky_lines:
            return "red"
        return "yellow" if self.files else "green"


def diff_facts(diff: str) -> DiffFacts:
    files: list[str] = []
    deleted: list[str] = []
    outside: list[str] = []
    risky: list[str] = []
    added = removed = 0
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            path = line[4:].strip()
            if path.startswith(("a/", "b/")):
                path = path[2:]
            if path != "/dev/null":
                current = path
                if path not in files:
                    files.append(path)
                if path.startswith(("/", "\\")) or ".." in re.split(r"[\\/]", path) or re.match(r"^[A-Za-z]:", path):
                    if path not in outside:
                        outside.append(path)
            elif line.startswith("+++ ") and current:
                deleted.append(current)
        elif line.startswith("deleted file mode"):
            if current and current not in deleted:
                deleted.append(current)
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
            scan = scan_command(line[1:])
            if scan.destructive:
                risky.append(_one_line(line[1:], 120))
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return DiffFacts(files=files, added=added, removed=removed, deleted_files=deleted,
                     outside=outside, risky_lines=risky[:5])


# --- the supervisor -------------------------------------------------------------
class Watchdog:
    def __init__(self, llm: LlmLifecycle | None, *, redactor: Redactor | None = None):
        self.llm = llm
        self.redactor = redactor or Redactor()
        self.stats = {"pregate": 0, "slm": 0, "fallback": 0}

    def pre_gate(self, *, worker: str, command: str, exit_code: int | None, output: str,
                 timed_out: bool = False) -> dict | None:
        """A report built in Python, or None when the SLM should look at it."""
        scan = scan_command(command) if command else None
        risk = scan.tier.value if scan else "green"
        lines = output.count("\n") + (1 if output else 0)
        secret = contains_secret(output)
        if timed_out:
            return {"worker": worker, "status": "error", "risk_level": risk, "needs_guide": True,
                    "summary": _one_line(f"Timed out: {command}")}
        if exit_code == 0 and lines <= SHORT_OUTPUT_LINES and len(output) <= SHORT_OUTPUT_CHARS and not secret:
            last = _last_meaningful_line(output)
            summary = f"`{_one_line(command, 80)}` exited 0" + (f": {last}" if last else "")
            return {"worker": worker, "status": "success", "risk_level": risk, "needs_guide": False,
                    "summary": _one_line(summary)}
        return None

    def deterministic(self, *, worker: str, command: str, exit_code: int | None, output: str) -> dict:
        scan = scan_command(command) if command else None
        risk = scan.tier.value if scan else "green"
        if exit_code == 0:
            last = _last_meaningful_line(self.redactor.redact(output).text)
            return {"worker": worker, "status": "success", "risk_level": risk, "needs_guide": False,
                    "summary": _one_line(f"exited 0: {last}" if last else "exited 0")}
        errors = error_lines(self.redactor.redact(output).text)
        line = errors[0] if errors else _last_meaningful_line(self.redactor.redact(output).text)
        return {"worker": worker, "status": "error", "risk_level": risk, "needs_guide": True,
                "summary": _one_line(f"exit {exit_code}: {line}" if line else f"exit {exit_code}")}

    async def _ask_slm(self, worker: str, kind: str, body: str) -> tuple[dict, dict] | None:
        if self.llm is None or not self.llm.available()[0]:
            return None
        prompt = f"worker: {worker}\nkind: {kind}\n---\n{body}"
        try:
            data, usage = await self.llm.chat_json(WATCHDOG_SYSTEM_PROMPT, prompt, max_tokens=200)
            return validate_report(data, worker), usage
        except (LlmUnavailable, ValueError, KeyError, json.JSONDecodeError) as exc:
            log.warning("watchdog SLM unavailable, using fallback: %s", exc)
            return None
        except Exception as exc:  # network errors from httpx and similar
            log.warning("watchdog SLM failed, using fallback: %s", exc)
            return None

    async def inspect_command(self, *, worker: str, command: str, exit_code: int | None, output: str,
                              timed_out: bool = False) -> dict:
        gated = self.pre_gate(worker=worker, command=command, exit_code=exit_code, output=output, timed_out=timed_out)
        if gated is not None:
            self.stats["pregate"] += 1
            return {**gated, "source": "pregate"}
        redacted = self.redactor.redact(output)
        body = f"$ {command}\nexit_code: {exit_code}\n{trim_log(redacted.text)}"
        asked = await self._ask_slm(worker, "terminal", body)
        if asked is not None:
            report, usage = asked
            scan_risk = scan_command(command).tier.value if command else "green"
            report["risk_level"] = _max_risk(report["risk_level"], scan_risk)
            if exit_code not in (0, None) and report["status"] == "success":
                report["status"], report["needs_guide"] = "error", True
            self.stats["slm"] += 1
            return {**report, "source": "slm", "usage": usage, "redacted": redacted.secret_count}
        self.stats["fallback"] += 1
        report = self.deterministic(worker=worker, command=command, exit_code=exit_code, output=output)
        return {**report, "source": "fallback", "redacted": redacted.secret_count}

    async def inspect_diff(self, *, worker: str, diff: str) -> dict:
        facts = diff_facts(diff)
        redacted = self.redactor.redact(diff)
        base = {
            "worker": worker, "status": "blocked" if facts.outside else "success",
            "risk_level": facts.risk, "needs_guide": bool(facts.outside or facts.deleted_files or facts.risky_lines),
        }
        parts = [f"{len(facts.files)} file(s), +{facts.added}/-{facts.removed}"]
        if facts.deleted_files:
            parts.append(f"deletes {', '.join(facts.deleted_files[:3])}")
        if facts.outside:
            parts.append(f"touches paths outside the project: {', '.join(facts.outside[:3])}")
        if facts.risky_lines:
            parts.append(f"adds destructive code: {facts.risky_lines[0]}")
        small = facts.added + facts.removed <= 80 and not redacted.secret_count
        if small:
            self.stats["pregate"] += 1
            return {**base, "summary": _one_line("; ".join(parts)), "source": "pregate", "files": facts.files}
        asked = await self._ask_slm(worker, "diff", trim_log(redacted.text, head=40, tail=80))
        if asked is not None:
            report, usage = asked
            report["risk_level"] = _max_risk(report["risk_level"], facts.risk)
            if facts.outside:
                report["status"] = "blocked"
            report["needs_guide"] = report["needs_guide"] or base["needs_guide"]
            self.stats["slm"] += 1
            return {**report, "source": "slm", "usage": usage, "files": facts.files}
        self.stats["fallback"] += 1
        return {**base, "summary": _one_line("; ".join(parts)), "source": "fallback", "files": facts.files}

    @staticmethod
    def for_guide(report: dict) -> str:
        """The compact JSON line the Guiding AI sees (internal fields stripped)."""
        return json.dumps({k: report[k] for k in REPORT_KEYS if k in report}, separators=(",", ":"))


# --- auto preference capture ------------------------------------------------------
def _norm_correction(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return " ".join(text.split())


class PreferenceTracker:
    """Notices when the person corrects the same thing repeatedly and offers to make it
    a permanent project rule. Nothing is saved until they accept the offer."""

    THRESHOLD = 2
    SIMILARITY = 0.72

    def __init__(self, db):
        self.db = db

    def record(self, project_id: str, correction: str) -> dict | None:
        text = correction.strip()
        if len(text) < 6:
            return None
        norm = _norm_correction(text)
        rows = self.db.query("SELECT id, text, normalized, count FROM preference_signals WHERE project_id = ? "
                             "AND status = 'open'", (project_id,))
        match = None
        for row in rows:
            if SequenceMatcher(None, row["normalized"], norm).ratio() >= self.SIMILARITY:
                match = row
                break
        if match:
            count = match["count"] + 1
            self.db.execute("UPDATE preference_signals SET count = ?, text = ?, updated_at = CURRENT_TIMESTAMP "
                            "WHERE id = ?", (count, text, match["id"]))
            signal_id = match["id"]
        else:
            cur = self.db.execute("INSERT INTO preference_signals(project_id, text, normalized, count) "
                                  "VALUES(?, ?, ?, 1)", (project_id, text, norm))
            signal_id, count = cur.lastrowid, 1
        if count >= self.THRESHOLD:
            return {"signal_id": signal_id, "rule": text, "count": count}
        return None

    def rules(self, project_id: str) -> list[str]:
        row = self.db.query_one("SELECT learned_rules_json FROM projects WHERE id = ?", (project_id,))
        if not row:
            return []
        try:
            data = json.loads(row["learned_rules_json"] or "[]")
        except json.JSONDecodeError:
            return []
        return [str(r) for r in data if isinstance(r, str)]

    def accept(self, project_id: str, signal_id: int, rule: str | None = None) -> list[str]:
        row = self.db.query_one("SELECT text FROM preference_signals WHERE id = ? AND project_id = ?",
                                (signal_id, project_id))
        if not row:
            raise KeyError("No such suggestion")
        text = (rule or row["text"]).strip()[:500]
        rules = self.rules(project_id)
        if text and text not in rules:
            rules.append(text)
        self.db.execute("UPDATE projects SET learned_rules_json = ? WHERE id = ?", (json.dumps(rules), project_id))
        self.db.execute("UPDATE preference_signals SET status = 'accepted' WHERE id = ?", (signal_id,))
        return rules

    def dismiss(self, project_id: str, signal_id: int) -> None:
        self.db.execute("UPDATE preference_signals SET status = 'dismissed' WHERE id = ? AND project_id = ?",
                        (signal_id, project_id))

    def remove_rule(self, project_id: str, rule: str) -> list[str]:
        rules = [r for r in self.rules(project_id) if r != rule]
        self.db.execute("UPDATE projects SET learned_rules_json = ? WHERE id = ?", (json.dumps(rules), project_id))
        return rules
