"""Terminal destructive-command scanner and sandboxed terminal runner.

Every shell command an agent (or the person) wants to run is scanned before it
executes. Anything that deletes, wipes disks, escalates privileges, pushes to git,
posts to an external endpoint, runs remote code, or hides its content is escalated
to RED, so `ask_before_delete` cannot be bypassed by going through the terminal.

The scanner errs on the side of asking: a false positive costs one click, a false
negative can cost a folder. It is a guard rail, not an OS-level sandbox.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import os
import re
import signal
from dataclasses import dataclass, field
from pathlib import Path

from core.tiers import Tier

# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

# Where a shell verb can start: line start, after separators, after `$(`, a backtick,
# a brace/paren, after wrappers like sudo/xargs/env, after `-exec`, or inside an
# inline-script flag such as `cmd /c "..."` or `powershell -Command "..."`.
_CMD_START = (
    r"(?:^|[;&|(){}\n`]|\$\(|"
    r"\b(?:sudo|doas|gsudo|xargs|exec|nohup|env|call|start|time|nice)\s+(?:-\S+\s+)*|"
    r"-exec(?:dir)?\s+|"
    r"(?:/c|/k|-c|-command|-encodedcommand)\s+[\"']?)\s*[\"'&]?\s*"
)
_END = r"(?:\.exe)?(?=$|[\s\"';&|)}])"
_GIT = r"\bgit(?:\.exe)?\s+(?:-{1,2}[\w-]+(?:[= ]\S+)?\s+)*"
_ARGS = r"[^\n;&|]*"


@dataclass(frozen=True)
class Rule:
    category: str
    name: str
    pattern: re.Pattern
    shell: bool = False  # shell-verb rules are skipped when scanning .py/.js source files


def _rule(category: str, name: str, regex: str, *, shell: bool = False) -> Rule:
    return Rule(category, name, re.compile(regex, re.IGNORECASE), shell)


RULES: tuple[Rule, ...] = (
    # --- file deletion: shell verbs (cmd, PowerShell aliases, POSIX) ---
    _rule("delete", "shell delete command",
          _CMD_START + r"(?:rm|del|erase|rd|rmdir|ri|unlink|shred|srm|wipe|sdelete|truncate)" + _END, shell=True),
    _rule("delete", "PowerShell Remove-Item / Clear-Content",
          r"\b(?:Remove-Item|Remove-ItemProperty|Clear-Content|Clear-Item|Clear-RecycleBin)\b"),
    _rule("delete", "find -delete", r"\bfind\b" + _ARGS + r"\s-delete\b"),
    # --- file deletion: script APIs (Python, Node, .NET) ---
    _rule("delete", "shutil.rmtree", r"\bshutil\s*\.\s*rmtree\b"),
    _rule("delete", "os.remove/unlink/rmdir", r"\bos\s*\.\s*(?:remove|unlink|rmdir|removedirs)\s*\("),
    _rule("delete", "pathlib unlink/rmdir", r"\.\s*(?:unlink|rmdir)\s*\("),
    _rule("delete", "send2trash", r"\bsend2trash\b"),
    _rule("delete", "Node fs remove",
          r"\bfs\b[\"')\]]*(?:\s*\.\s*promises)?\s*\.\s*(?:rm|rmSync|rmdir|rmdirSync|unlink|unlinkSync)\b"
          r"|\.\s*(?:rmSync|rmdirSync|unlinkSync)\s*\("),
    _rule("delete", "rimraf/del-cli", r"\b(?:rimraf|del-cli)\b"),
    _rule("delete", ".NET File/Directory.Delete", r"\b(?:File|Directory)\s*\]?\s*(?:::|\.)\s*Delete\s*\("),
    # --- disks and system state ---
    _rule("disk", "format drive", r"\bformat(?:\.com)?\s+[a-z]:"),
    _rule("disk", "disk/partition cmdlet", r"\b(?:Format-Volume|Clear-Disk|Initialize-Disk|Remove-Partition)\b"),
    _rule("disk", "diskpart", r"\bdiskpart\b"),
    _rule("disk", "mkfs", r"\bmkfs(?:\.\w+)?\b"),
    _rule("disk", "dd to a target", r"\bdd\b" + _ARGS + r"\bof="),
    _rule("disk", "cipher /w wipe", r"\bcipher(?:\.exe)?\s+/w"),
    _rule("disk", "delete shadow copies/backups", r"\b(?:vssadmin|wbadmin)(?:\.exe)?\s+delete\b"),
    _rule("system", "boot configuration", r"\bbcdedit\b"),
    _rule("system", "registry delete", r"\breg(?:\.exe)?\s+delete\b"),
    _rule("system", "shutdown/restart", r"\b(?:shutdown|Stop-Computer|Restart-Computer)\b"),
    _rule("system", "service delete/stop", r"\bsc(?:\.exe)?\s+(?:delete|stop|config)\b"),
    _rule("system", "kill processes", r"\b(?:taskkill|Stop-Process|pkill|killall)\b"),
    # --- git history and working-tree destruction ---
    _rule("git_destructive", "git clean", _GIT + r"clean\b"),
    _rule("git_destructive", "git reset --hard", _GIT + r"reset\b" + _ARGS + r"--hard\b"),
    _rule("git_destructive", "git checkout --/--force", _GIT + r"checkout\b" + _ARGS + r"(?:\s--(?=\s|$)|\s-f\b|--force\b)"),
    _rule("git_destructive", "git restore", _GIT + r"restore\b"),
    _rule("git_destructive", "git rm", _GIT + r"rm\b"),
    _rule("git_destructive", "git branch -D", _GIT + r"branch\b" + _ARGS + r"\s-D\b"),
    _rule("git_destructive", "git stash drop/clear", _GIT + r"stash\s+(?:drop|clear)\b"),
    _rule("git_push", "git push", _GIT + r"push\b"),
    # --- privilege escalation (admin PowerShell, sudo) ---
    _rule("privilege", "elevated process", r"\bStart-Process\b" + _ARGS + r"-Verb\s+[\"']?RunAs"),
    _rule("privilege", "runas/sudo", r"\b(?:runas|sudo|doas|gsudo)(?:\.exe)?\b"),
    _rule("privilege", "execution policy / ACL change",
          r"\b(?:Set-ExecutionPolicy|takeown|net\s+user|net\s+localgroup)\b|\bicacls\b" + _ARGS + r"/grant"),
    # --- outbound writes (external webhooks, uploads) ---
    _rule("network", "curl upload/post",
          r"\bcurl(?:\.exe)?\b" + _ARGS + r"(?:\s-X\s*[\"']?(?:POST|PUT|PATCH|DELETE)\b|\s(?:-d|-F|-T)\b|--data\b|--data-\w+|--form\b|--upload-file\b|--json\b)"),
    _rule("network", "wget post", r"\bwget\b" + _ARGS + r"--post-(?:data|file)\b"),
    _rule("network", "PowerShell web write",
          r"\b(?:Invoke-WebRequest|Invoke-RestMethod|iwr|irm)\b" + _ARGS + r"(?:-Method\s+[\"']?(?:Post|Put|Patch|Delete)\b|-Body\b|-InFile\b)"),
    _rule("network", "HTTP client write in script", r"\b(?:requests|httpx|axios)\s*\.\s*(?:post|put|patch|delete)\s*\("),
    _rule("network", "fetch with write method", r"\bfetch\s*\([^)]*method\s*:\s*[\"'](?:POST|PUT|PATCH|DELETE)"),
    # --- remote or hidden code ---
    _rule("remote_exec", "download piped to a shell",
          r"\b(?:curl|wget|iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b[^\n]*\|\s*(?:sh|bash|zsh|iex|Invoke-Expression|python\d?|node|pwsh|powershell)\b"),
    _rule("obfuscated", "dynamic PowerShell code", r"\b(?:iex|Invoke-Expression)\b"),
    _rule("obfuscated", "base64-decoded execution",
          r"FromBase64String|\bbase64\s+(?:-d|--decode)\b[^\n]*\|\s*(?:sh|bash|zsh|python\d?)\b"),
)

_POWERSHELL = re.compile(r"\b(?:powershell|pwsh)(?:\.exe)?\b", re.IGNORECASE)
_ENCODED_PS = re.compile(r"\s-(?:e|ec|en|enc|enco|encod|encode|encoded|encodedcommand)\s+([A-Za-z0-9+/=]{4,})", re.IGNORECASE)
_REDIRECT_TARGET = re.compile(
    r"(?:>>?|\b(?:Out-File|Set-Content|Add-Content|cd|chdir|Set-Location|pushd|sl)\b(?:\s+-\w+)*)\s*[\"']?([^\s\"';&|]+)",
    re.IGNORECASE,
)
_PARENT_ESCAPE = re.compile(r"(?:^|[\s\"'=(])((?:\.\.[\\/])+[^\s\"';&|]*|\.\.(?=$|[\s\"';&|]))")
_SCRIPT_REF = re.compile(r"[^\s\"';&|]+\.(?:py|ps1|psm1|js|mjs|cjs|ts|bat|cmd|sh)\b", re.IGNORECASE)
_SOURCE_EXT = {".py", ".js", ".mjs", ".cjs", ".ts"}
MAX_SCRIPT_SCAN_BYTES = 1024 * 1024

# Single read-only commands that run without asking (GREEN).
_GREEN_COMMANDS = re.compile(
    r"^\s*(?:"
    r"git(?:\.exe)?\s+(?:status|diff|log|show|rev-parse|ls-files|remote\s+-v|branch(?:\s+(?:-a|-r|-v|--list|--show-current))*)\b"
    r"|ls|dir|pwd|cat|type|head|tail|wc|tree|where|which|whoami|echo|findstr|grep|rg|"
    r"Get-ChildItem|Get-Content|Get-Location|Get-Item|Select-String|gci|gc"
    r")(?=$|\s)[^;&|`<>$]*$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    category: str
    rule: str
    snippet: str
    source: str = "command"  # "command" or the script file it was found in


@dataclass(frozen=True)
class CommandScan:
    command: str
    tier: Tier
    findings: tuple[Finding, ...] = field(default_factory=tuple)

    @property
    def destructive(self) -> bool:
        return any(f.category in {"delete", "disk", "git_destructive"} for f in self.findings)

    @property
    def reason(self) -> str:
        if not self.findings:
            return "read-only command" if self.tier is Tier.GREEN else "runs inside the project folder"
        names = list(dict.fromkeys(f.rule for f in self.findings))
        return "; ".join(names[:4]) + (f" (+{len(names) - 4} more)" if len(names) > 4 else "")

    def to_dict(self) -> dict:
        return {
            "command": self.command,
            "tier": self.tier.value,
            "destructive": self.destructive,
            "reason": self.reason,
            "findings": [f.__dict__ for f in self.findings],
        }


def _snippet(text: str, match: re.Match) -> str:
    start, end = max(match.start() - 10, 0), min(match.end() + 30, len(text))
    return text[start:end].strip()[:120]


def _apply_rules(text: str, source: str, *, include_shell: bool) -> list[Finding]:
    found = []
    for rule in RULES:
        if rule.shell and not include_shell:
            continue
        m = rule.pattern.search(text)
        if m:
            found.append(Finding(rule.category, rule.name, _snippet(text, m), source))
    return found


def _decode_encoded_powershell(command: str) -> list[str] | None:
    """Returns decoded payloads, or None if an -EncodedCommand payload can't be decoded."""
    decoded: list[str] = []
    if not _POWERSHELL.search(command):
        return decoded
    for m in _ENCODED_PS.finditer(command):
        try:
            decoded.append(base64.b64decode(m.group(1), validate=True).decode("utf-16-le"))
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
    return decoded


def _within(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([os.path.normcase(path), os.path.normcase(root)]) == os.path.normcase(root)
    except ValueError:  # different drives on Windows
        return False


def _outside_sandbox_refs(command: str, root: Path) -> list[Finding]:
    found = []
    for m in _PARENT_ESCAPE.finditer(command):
        target = Path(os.path.realpath(root / m.group(1)))
        if not _within(target, root):
            found.append(Finding("outside_sandbox", "path outside the project folder", m.group(1)))
    for m in _REDIRECT_TARGET.finditer(command):
        raw = m.group(1)
        candidate = Path(raw)
        if candidate.is_absolute() or re.match(r"^[a-zA-Z]:[\\/]", raw):
            target = Path(os.path.realpath(candidate))
            if not _within(target, root) and raw.lower() not in {"nul", "/dev/null", "$null"}:
                found.append(Finding("outside_sandbox", "writes or moves outside the project folder", raw))
    return found


def _script_findings(command: str, root: Path) -> list[Finding]:
    found = []
    for m in _SCRIPT_REF.finditer(command):
        candidate = Path(os.path.realpath(root / m.group(0)))
        if not (_within(candidate, root) and candidate.is_file()):
            continue
        try:
            if candidate.stat().st_size > MAX_SCRIPT_SCAN_BYTES:
                found.append(Finding("obfuscated", "script too large to inspect", m.group(0), m.group(0)))
                continue
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        found.extend(_apply_rules(text, m.group(0), include_shell=candidate.suffix.lower() not in _SOURCE_EXT))
    return found


def scan_command(command: str, sandbox_root: Path | None = None) -> CommandScan:
    """Classify a shell command (and any local script it runs) into a permission tier."""
    findings = _apply_rules(command, "command", include_shell=True)

    decoded = _decode_encoded_powershell(command)
    if decoded is None:
        findings.append(Finding("obfuscated", "undecodable -EncodedCommand payload", command[:120]))
    else:
        for payload in decoded:
            findings.extend(
                Finding(f.category, f.rule, f.snippet, "encoded payload")
                for f in _apply_rules(payload, "encoded payload", include_shell=True)
            )

    if sandbox_root is not None:
        root = Path(os.path.realpath(sandbox_root))
        findings.extend(_outside_sandbox_refs(command, root))
        findings.extend(_script_findings(command, root))

    if findings:
        tier = Tier.RED
    elif _GREEN_COMMANDS.match(command):
        tier = Tier.GREEN
    else:
        tier = Tier.YELLOW
    return CommandScan(command=command, tier=tier, findings=tuple(findings))


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

MAX_OUTPUT_BYTES = 256 * 1024
_ENGINE_ONLY_ENV = ("SUTRA_TOKEN",)


def child_env() -> dict[str, str]:
    """Environment for commands: never leak the session token or other SUTRA_* internals,
    or a command could call the engine API and approve its own RED actions."""
    return {k: v for k, v in os.environ.items() if not k.startswith("SUTRA_") and k not in _ENGINE_ONLY_ENV}


def shell_argv(command: str) -> list[str]:
    if os.name == "nt":
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command]
    return ["/bin/sh", "-c", command]


@dataclass
class CommandResult:
    exit_code: int | None
    output: str
    truncated: bool
    timed_out: bool
    duration_ms: int

    def to_dict(self) -> dict:
        return dict(self.__dict__)


async def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    if os.name == "nt":
        killer = await asyncio.create_subprocess_exec(
            "taskkill", "/T", "/F", "/PID", str(proc.pid),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await killer.wait()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    await proc.wait()


async def run_command(command: str, cwd: Path, *, timeout: float = 600.0) -> CommandResult:
    """Run a command that has already been authorized. Output is capped at 256 KB
    (keeping the tail, where errors usually are)."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(
        *shell_argv(command),
        cwd=str(cwd),
        env=child_env(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **kwargs,
    )
    buf = bytearray()
    truncated = False

    async def pump() -> None:
        nonlocal truncated
        assert proc.stdout is not None
        while chunk := await proc.stdout.read(65536):
            buf.extend(chunk)
            if len(buf) > MAX_OUTPUT_BYTES:
                del buf[: len(buf) - MAX_OUTPUT_BYTES]
                truncated = True
        await proc.wait()

    timed_out = False
    try:
        await asyncio.wait_for(pump(), timeout)
    except asyncio.TimeoutError:
        timed_out = True
        await _kill_tree(proc)
    except asyncio.CancelledError:
        await _kill_tree(proc)
        raise

    encoding = "oem" if os.name == "nt" else "utf-8"  # PowerShell pipes use the OEM code page
    return CommandResult(
        exit_code=proc.returncode,
        output=buf.decode(encoding, errors="replace"),
        truncated=truncated,
        timed_out=timed_out,
        duration_ms=int((loop.time() - started) * 1000),
    )
