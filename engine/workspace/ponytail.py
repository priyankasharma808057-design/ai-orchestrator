"""Ponytail: "senior engineer" discipline for worker output.

Three parts:
- worker_rules(level): the rules text added to every worker's system prompt.
- review_diff(diff, level): a deterministic review of a proposed change (no model call):
  new dependencies, debug leftovers, swallowed errors, dangerous calls, secrets, oversized
  changes. At "full" and "ultra" serious findings reject the change so the worker fixes it.
- audit(root): a one-shot quality audit of a whole project for the Dashboard.

Levels: off (nothing), lite (rules only, review notes never block), full (default),
ultra (strictest: also blocks new dependencies and large rewrites).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from core.watchdog import contains_secret
from workspace.ast_map import EXT_LANG, SKIP_DIRS

LEVELS = ("off", "lite", "full", "ultra")

_BASE = """Engineering rules (Ponytail):
- Make the smallest change that fully solves the step. Touch only the files the step needs.
- Reuse what the project already has before adding code; never add a dependency the project doesn't need.
- Match the existing style, naming and structure of each file you edit.
- No dead code, commented-out code, stray debug prints or TODOs left behind."""

_FULL = """- Handle errors where they can actually be handled; never swallow exceptions silently.
- Validate input at trust boundaries (user input, files, network). Never build SQL or shell commands by string concatenation.
- Never hard-code secrets, tokens or passwords; read them from configuration.
- If the step has tests, run them; if you change behaviour, update or add the test that covers it."""

_ULTRA = """- Do not add new packages or frameworks at all unless the step explicitly asks for one.
- Keep each change under about 300 changed lines; split larger work into follow-up steps instead.
- Prefer standard-library solutions. Justify any new file in your summary."""


def normalize(level: str | None) -> str:
    return level if level in LEVELS else "full"


def worker_rules(level: str | None) -> str:
    level = normalize(level)
    if level == "off":
        return ""
    if level == "lite":
        return _BASE
    if level == "full":
        return f"{_BASE}\n{_FULL}"
    return f"{_BASE}\n{_FULL}\n{_ULTRA}"


# ---------------------------------------------------------------------------
# Diff review
# ---------------------------------------------------------------------------

MANIFESTS = {
    "package.json": re.compile(r'^\+\s*"(@?[\w./\-]+)"\s*:\s*"[~^<>=*\d]'),
    "requirements.txt": re.compile(r"^\+\s*([A-Za-z0-9_.\-\[\]]+)\s*(?:[<>=!~]=?|$)"),
    "pyproject.toml": re.compile(r'^\+\s*"([A-Za-z0-9_.\-]+)\s*[<>=!~]'),
    "Cargo.toml": re.compile(r"^\+\s*([A-Za-z0-9_\-]+)\s*=\s*[\"{]"),
    "go.mod": re.compile(r"^\+\s*(?:require\s+)?([\w.\-]+/[\w./\-]+)\s+v"),
}

CHECKS: list[tuple[str, str, re.Pattern[str], str]] = [
    # (id, severity, pattern on added lines, message)
    ("debug_print", "minor", re.compile(r"\bconsole\.(?:log|debug)\(|^\s*print\(\s*f?[\"']debug|\bdebugger;|\bdbg!\("),
     "debug output left in"),
    ("todo", "minor", re.compile(r"\b(?:TODO|FIXME|XXX|HACK)\b"), "TODO/FIXME left in"),
    ("bare_except", "major", re.compile(r"^\s*except\s*:\s*(?:pass)?\s*$|^\s*except\s+Exception\s*:\s*pass\s*$|catch\s*\([^)]*\)\s*\{\s*\}"),
     "error swallowed silently"),
    ("eval", "major", re.compile(r"(?<![\w.])(?:eval|exec)\s*\(|new\s+Function\s*\("), "eval/exec of dynamic code"),
    ("shell_true", "major", re.compile(r"shell\s*=\s*True|child_process\.exec\(|os\.system\("),
     "shell command built at run time"),
    ("sql_concat", "major", re.compile(r"(?i)(?:execute|query|raw)\s*\(\s*(?:f[\"']|[\"'].*?(?:SELECT|INSERT|UPDATE|DELETE)\b.*?[\"']\s*(?:\+|%))"),
     "SQL built by string formatting"),
    ("disabled_tls", "major", re.compile(r"verify\s*=\s*False|rejectUnauthorized\s*:\s*false|InsecureSkipVerify:\s*true"),
     "TLS verification turned off"),
    ("ts_ignore", "minor", re.compile(r"@ts-ignore|#\s*type:\s*ignore|eslint-disable(?!-next-line)"), "type/lint check silenced"),
    ("any_type", "minor", re.compile(r":\s*any\b(?![\w-])"), "new 'any' type"),
]


@dataclass
class Finding:
    check: str
    severity: str           # minor | major | critical
    path: str
    line: int | None
    message: str

    def text(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{where} {self.message}"


@dataclass
class DiffStats:
    files: list[str] = field(default_factory=list)
    added: int = 0
    removed: int = 0
    new_files: list[str] = field(default_factory=list)


def _parse(diff: str):
    """Yield (path, new_line_no or None, line) for each added/removed line, tracking hunks."""
    path = None
    new_line = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            path = None if target == "/dev/null" else re.sub(r"^b/", "", target)
            continue
        if raw.startswith("--- "):
            continue
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
        if m:
            new_line = int(m.group(1))
            continue
        if path is None:
            continue
        if raw.startswith("+"):
            yield path, new_line, raw
            new_line += 1
        elif raw.startswith("-"):
            yield path, None, raw
        else:
            new_line += 1


def diff_stats(diff: str) -> DiffStats:
    stats = DiffStats()
    old_is_null = False
    for raw in diff.splitlines():
        if raw.startswith("--- "):
            old_is_null = raw[4:].strip() == "/dev/null"
        elif raw.startswith("+++ "):
            target = raw[4:].strip()
            if target != "/dev/null":
                p = re.sub(r"^b/", "", target)
                if p not in stats.files:
                    stats.files.append(p)
                if old_is_null:
                    stats.new_files.append(p)
        elif raw.startswith("+"):
            stats.added += 1
        elif raw.startswith("-"):
            stats.removed += 1
    return stats


def review_diff(diff: str, level: str | None = "full") -> dict:
    level = normalize(level)
    if level == "off" or not diff.strip():
        return {"approve": True, "issues": [], "findings": [], "level": level}
    findings: list[Finding] = []
    seen: set[tuple[str, str]] = set()
    for path, line, raw in _parse(diff):
        if not raw.startswith("+"):
            continue
        body = raw[1:]
        name = Path(path).name
        manifest = MANIFESTS.get(name)
        if manifest:
            m = manifest.match(raw)
            if m and not body.strip().startswith(("#", "//")):
                key = ("dependency", m.group(1))
                if key not in seen:
                    seen.add(key)
                    findings.append(Finding("dependency", "major" if level == "ultra" else "minor", path, line,
                                            f"adds dependency '{m.group(1)}'"))
            continue
        if contains_secret(body):
            findings.append(Finding("secret", "critical", path, line, "hard-coded secret"))
            continue
        is_test = bool(re.search(r"(^|/)(tests?|__tests__|spec)/|\.(test|spec)\.|_test\.", path))
        for check, severity, pattern, message in CHECKS:
            if check == "debug_print" and is_test:
                continue
            if pattern.search(body):
                key = (check, path)
                if key in seen:
                    continue
                seen.add(key)
                findings.append(Finding(check, severity, path, line, message))
    stats = diff_stats(diff)
    changed = stats.added + stats.removed
    if level == "ultra" and changed > 300:
        findings.append(Finding("size", "major", stats.files[0] if stats.files else "", None,
                                f"change is {changed} lines; split it into smaller steps"))
    elif changed > 800:
        findings.append(Finding("size", "minor", stats.files[0] if stats.files else "", None,
                                f"large change ({changed} lines)"))
    blocking = {"critical"} if level == "lite" else {"critical", "major"}
    if level == "lite":
        blocking = set()
    approve = not any(f.severity in blocking for f in findings)
    return {
        "approve": approve,
        "issues": [f.text() for f in findings],
        "findings": [f.__dict__ for f in findings],
        "level": level,
        "stats": {"files": len(stats.files), "added": stats.added, "removed": stats.removed,
                  "new_files": stats.new_files},
    }


# ---------------------------------------------------------------------------
# Repo audit
# ---------------------------------------------------------------------------

def audit(root: str | Path, *, max_files: int = 4000) -> dict:
    """Walk a project and report risky code, leftovers, large files and test coverage gaps."""
    root = Path(os.path.realpath(root))
    findings: list[Finding] = []
    counts: dict[str, int] = {}
    code_files = 0
    test_files = 0
    lines_total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            p = Path(dirpath) / name
            if p.suffix.lower() not in EXT_LANG or p.is_symlink():
                continue
            code_files += 1
            if code_files > max_files:
                break
            rel = p.relative_to(root).as_posix()
            is_test = bool(re.search(r"(^|/)(tests?|__tests__|spec)/|\.(test|spec)\.|_test\.|^test_", rel))
            test_files += is_test
            try:
                text = p.read_text("utf-8", errors="replace")
            except OSError:
                continue
            lines = text.splitlines()
            lines_total += len(lines)
            if len(lines) > 1500:
                findings.append(Finding("large_file", "minor", rel, None, f"{len(lines)} lines; hard to review"))
            for i, line in enumerate(lines, 1):
                if len(line) > 4000:
                    continue  # minified or generated
                if contains_secret(line):
                    findings.append(Finding("secret", "critical", rel, i, "possible hard-coded secret"))
                    counts["secret"] = counts.get("secret", 0) + 1
                    continue
                for check, severity, pattern, message in CHECKS:
                    if check in ("any_type", "debug_print") and is_test:
                        continue
                    if pattern.search(line):
                        counts[check] = counts.get(check, 0) + 1
                        if severity != "minor" and len(findings) < 400:
                            findings.append(Finding(check, severity, rel, i, message))
    order = {"critical": 0, "major": 1, "minor": 2}
    findings.sort(key=lambda f: (order[f.severity], f.path, f.line or 0))
    score = 100 - min(100, sum({"critical": 15, "major": 4, "minor": 1}[f.severity] for f in findings)
                      + counts.get("todo", 0) // 10 + counts.get("debug_print", 0) // 5)
    if code_files and test_files == 0:
        findings.append(Finding("no_tests", "major", ".", None, "no test files found"))
        score = max(0, score - 10)
    return {
        "score": score,
        "files": code_files,
        "test_files": test_files,
        "lines": lines_total,
        "counts": counts,
        "findings": [f.__dict__ | {"text": f.text()} for f in findings[:200]],
    }
