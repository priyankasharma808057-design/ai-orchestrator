"""Read pass/fail counts out of common test runners' summaries, for The Band's test badges.

Deterministic and local: no model call. Returns None when the output has no recognisable summary.
"""
from __future__ import annotations

import re

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# pytest: "3 failed, 41 passed, 2 skipped in 1.2s" (any order)
_PYTEST = re.compile(r"=+ .*?\b(\d+) (passed|failed|errors?)\b.* in [\d.]+s", re.I)
# vitest: "Tests  1 failed | 17 passed (18)"; jest: "Tests:       1 failed, 17 passed, 18 total"
_JS = re.compile(r"^\s*Tests:?\s+(.*)$", re.M)
# cargo: "test result: ok. 12 passed; 0 failed;"
_CARGO = re.compile(r"test result: \w+\. (\d+) passed; (\d+) failed")
# go test: "--- FAIL: TestX" / "ok  	pkg	0.1s"
_GO_FAIL = re.compile(r"^--- FAIL: ", re.M)
_GO_PASS = re.compile(r"^--- PASS: ", re.M)
# dotnet: "Failed!  - Failed:     1, Passed:    10"
_DOTNET = re.compile(r"Failed:\s+(\d+), Passed:\s+(\d+)")


def _count(text: str, word: str) -> int:
    return sum(int(n) for n in re.findall(rf"(\d+) {word}", text))


def test_counts(output: str) -> dict[str, int] | None:
    text = _ANSI.sub("", output or "")
    m = _CARGO.findall(text)
    if m:
        return {"passed": sum(int(a) for a, _ in m), "failed": sum(int(b) for _, b in m)}
    m = _DOTNET.search(text)
    if m:
        return {"passed": int(m.group(2)), "failed": int(m.group(1))}
    for line in reversed(_JS.findall(text)):
        if "passed" in line or "failed" in line:
            return {"passed": _count(line, "passed"), "failed": _count(line, "failed")}
    lines = [ln for ln in text.splitlines() if _PYTEST.search(ln)]
    if lines:
        last = lines[-1]
        return {"passed": _count(last, "passed"), "failed": _count(last, "failed") + _count(last, "errors?")}
    fails, passes = len(_GO_FAIL.findall(text)), len(_GO_PASS.findall(text))
    if fails or passes:
        return {"passed": passes, "failed": fails}
    return None
