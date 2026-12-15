"""App Resolver: turns "open WhatsApp" or "play lofi on YouTube" into the right thing to launch.

The index (data/cache/app_index.json, kept under 30 KB) is built from three Windows sources:

* Registry "App Paths" (HKLM and HKCU), which is where installers register their main .exe.
* Start Menu shortcuts (.lnk) for all users and the current user.
* shell:AppsFolder through Get-StartApps, which also lists Store apps (WhatsApp, Spotify)
  and installed web apps (PWAs from Edge or Chrome) by their AppID.

Resolution order for a name: the native app if it is installed, else a browser deep link
for well-known services (YouTube, WhatsApp Web, Gmail ...). "Play X on YouTube" asks
yt-dlp (if present in bin/) for the first result so the video starts playing; without
yt-dlp it opens the search results page instead. No AI is involved: this is Tier 0 and
answers in well under 50 ms once the index is loaded.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("engine.apps")

IS_WINDOWS = os.name == "nt"
INDEX_BUDGET = 30 * 1024
INDEX_TTL = 24 * 3600
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0

# Start Menu clutter that should never win a match.
_JUNK = re.compile(r"\b(uninstall|uninstaller|readme|read me|help|documentation|release notes|license|"
                   r"website|web site|support|manual|changelog|what'?s new|eula)\b", re.I)

ALIASES: dict[str, list[str]] = {
    "whatsapp": ["wa", "whats app", "watsapp", "whatsap"],
    "visual studio code": ["vs code", "vscode", "code"],
    "google chrome": ["chrome"],
    "microsoft edge": ["edge"],
    "mozilla firefox": ["firefox"],
    "microsoft word": ["word", "ms word"],
    "microsoft excel": ["excel", "ms excel"],
    "microsoft powerpoint": ["powerpoint", "ppt"],
    "microsoft outlook": ["outlook"],
    "microsoft teams": ["teams"],
    "file explorer": ["explorer", "files", "my computer", "this pc"],
    "calculator": ["calc"],
    "notepad": ["notepad"],
    "settings": ["windows settings", "setting"],
    "spotify": ["spotify music"],
    "telegram desktop": ["telegram"],
    "command prompt": ["cmd", "terminal"],
}

# Built-in Windows targets that need no index entry.
BUILTINS: dict[str, tuple[str, str]] = {
    "calculator": ("uri", "calculator:"),
    "settings": ("uri", "ms-settings:"),
    "file explorer": ("exe", "explorer.exe"),
    "notepad": ("exe", "notepad.exe"),
    "command prompt": ("exe", "cmd.exe"),
}


@dataclass(frozen=True)
class WebTarget:
    label: str
    home: str
    search: str | None = None          # {q} is replaced by the url-encoded query

WEB: dict[str, WebTarget] = {
    "youtube": WebTarget("YouTube", "https://www.youtube.com/", "https://www.youtube.com/results?search_query={q}"),
    "whatsapp": WebTarget("WhatsApp Web", "https://web.whatsapp.com/"),
    "gmail": WebTarget("Gmail", "https://mail.google.com/", "https://mail.google.com/mail/u/0/#search/{q}"),
    "google": WebTarget("Google", "https://www.google.com/", "https://www.google.com/search?q={q}"),
    "google calendar": WebTarget("Google Calendar", "https://calendar.google.com/"),
    "google drive": WebTarget("Google Drive", "https://drive.google.com/", "https://drive.google.com/drive/search?q={q}"),
    "github": WebTarget("GitHub", "https://github.com/", "https://github.com/search?q={q}"),
    "spotify": WebTarget("Spotify", "https://open.spotify.com/", "https://open.spotify.com/search/{q}"),
    "amazon": WebTarget("Amazon", "https://www.amazon.in/", "https://www.amazon.in/s?k={q}"),
    "flipkart": WebTarget("Flipkart", "https://www.flipkart.com/", "https://www.flipkart.com/search?q={q}"),
    "netflix": WebTarget("Netflix", "https://www.netflix.com/", "https://www.netflix.com/search?q={q}"),
    "instagram": WebTarget("Instagram", "https://www.instagram.com/"),
    "linkedin": WebTarget("LinkedIn", "https://www.linkedin.com/", "https://www.linkedin.com/search/results/all/?keywords={q}"),
    "chatgpt": WebTarget("ChatGPT", "https://chatgpt.com/"),
    "notion": WebTarget("Notion", "https://www.notion.so/"),
    "wikipedia": WebTarget("Wikipedia", "https://www.wikipedia.org/", "https://en.wikipedia.org/w/index.php?search={q}"),
    "maps": WebTarget("Google Maps", "https://maps.google.com/", "https://www.google.com/maps/search/{q}"),
}
WEB_ALIASES = {"yt": "youtube", "you tube": "youtube", "wa": "whatsapp", "whats app": "whatsapp", "mail": "gmail",
               "calendar": "google calendar", "drive": "google drive", "google maps": "maps", "wiki": "wikipedia"}


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


@dataclass
class Resolution:
    kind: str                 # app | web | none
    label: str
    target: str               # path, AppID, URI or URL
    launch: str               # exe | lnk | uwp | uri | url
    score: float = 1.0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "label": self.label, "target": self.target, "launch": self.launch,
                "score": round(self.score, 3), "detail": self.detail}


# --- scanning ------------------------------------------------------------------------------
def _scan_app_paths() -> list[dict[str, str]]:
    if not IS_WINDOWS:
        return []
    import winreg  # type: ignore[import-not-found]

    out = []
    key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            root = winreg.OpenKey(hive, key_path)
        except OSError:
            continue
        with root:
            for i in range(2000):
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                try:
                    with winreg.OpenKey(root, sub) as k:
                        value, _ = winreg.QueryValueEx(k, "")
                except OSError:
                    continue
                exe = os.path.expandvars(str(value).strip().strip('"'))
                if exe.lower().endswith(".exe"):
                    out.append({"n": Path(sub).stem, "k": "exe", "t": exe})
    return out


def _start_menu_dirs() -> list[Path]:
    dirs = []
    for env in ("ProgramData", "APPDATA"):
        base = os.environ.get(env)
        if base:
            dirs.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return dirs


def _scan_shortcuts(dirs: list[Path]) -> list[dict[str, str]]:
    out = []
    for d in dirs:
        if not d.is_dir():
            continue
        for lnk in d.rglob("*.lnk"):
            if not _JUNK.search(lnk.stem):
                out.append({"n": lnk.stem, "k": "lnk", "t": str(lnk)})
    return out


def _scan_apps_folder() -> list[dict[str, str]]:
    if not IS_WINDOWS:
        return []
    ps = shutil.which("powershell") or "powershell"
    try:
        proc = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command",
                               "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"],
                              capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW)
        data = json.loads(proc.stdout or "[]")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return []
    if isinstance(data, dict):
        data = [data]
    return [{"n": str(d.get("Name", "")), "k": "uwp", "t": str(d.get("AppID", ""))}
            for d in data if d.get("Name") and d.get("AppID") and not _JUNK.search(str(d.get("Name")))]


def compact(entries: list[dict[str, str]], budget: int = INDEX_BUDGET) -> list[dict[str, str]]:
    """De-duplicates by name (shortcut > Store/PWA > App Paths) and trims the list to the byte budget."""
    rank = {"lnk": 0, "uwp": 1, "exe": 2}
    best: dict[str, dict[str, str]] = {}
    for e in entries:
        key = norm(e["n"])
        if not key or len(e["t"]) > 400:
            continue
        if key not in best or rank.get(e["k"], 9) < rank.get(best[key]["k"], 9):
            best[key] = {"n": e["n"][:80], "k": e["k"], "t": e["t"]}
    items = sorted(best.values(), key=lambda e: (len(e["n"]), e["n"].lower()))
    while items and len(json.dumps(items, separators=(",", ":")).encode()) > budget:
        items = items[: int(len(items) * 0.9)]
    return items


# --- the resolver ---------------------------------------------------------------------------
class AppResolver:
    def __init__(self, index_path: Path, *, scanners: list[Callable[[], list[dict[str, str]]]] | None = None,
                 launcher: Callable[[Resolution], None] | None = None, ytdlp: Callable[[], Path | None] | None = None):
        self.index_path = index_path
        self._scanners = scanners if scanners is not None else [
            _scan_app_paths, lambda: _scan_shortcuts(_start_menu_dirs()), _scan_apps_folder]
        self._launcher = launcher or launch
        self._ytdlp = ytdlp or (lambda: None)
        self._entries: list[dict[str, str]] | None = None

    # index ---------------------------------------------------------------------------
    def rebuild(self) -> dict[str, Any]:
        started = time.monotonic()
        raw: list[dict[str, str]] = []
        for scan in self._scanners:
            try:
                raw.extend(scan())
            except Exception as exc:  # noqa: BLE001 - one broken source must not stop the others
                log.warning("app scan failed: %s", exc)
        entries = compact(raw)
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self.index_path.write_text(json.dumps({"built": time.time(), "apps": entries}, separators=(",", ":")),
                                   encoding="utf-8")
        self._entries = entries
        return {"apps": len(entries), "bytes": self.index_path.stat().st_size,
                "ms": int((time.monotonic() - started) * 1000)}

    def entries(self) -> list[dict[str, str]]:
        if self._entries is None:
            try:
                data = json.loads(self.index_path.read_text(encoding="utf-8"))
                if time.time() - float(data.get("built", 0)) > INDEX_TTL:
                    raise ValueError("stale")
                self._entries = list(data.get("apps", []))
            except (OSError, ValueError, json.JSONDecodeError):
                self.rebuild()
        return self._entries or []

    def status(self) -> dict[str, Any]:
        size = self.index_path.stat().st_size if self.index_path.exists() else 0
        return {"apps": len(self.entries()), "bytes": size, "budget": INDEX_BUDGET}

    # matching ------------------------------------------------------------------------
    @staticmethod
    def _candidates(name: str) -> list[str]:
        n = norm(name)
        out = [n]
        for canonical, alts in ALIASES.items():
            if n == canonical or n in alts:
                out.append(canonical)
        return list(dict.fromkeys(out))

    def find_app(self, name: str) -> Resolution | None:
        wanted = self._candidates(name)
        if not wanted[0]:
            return None
        best: tuple[float, dict[str, str]] | None = None
        for e in self.entries():
            have = norm(e["n"])
            for w in wanted:
                if have == w:
                    score = 1.0
                elif have.startswith(w + " ") or have.endswith(" " + w):
                    score = 0.92
                elif set(w.split()) <= set(have.split()):
                    score = 0.85
                else:
                    score = difflib.SequenceMatcher(None, w, have).ratio() * 0.9
                if best is None or score > best[0] or (score == best[0] and len(e["n"]) < len(best[1]["n"])):
                    best = (score, e)
        if best and best[0] >= 0.78:
            e = best[1]
            return Resolution("app", e["n"], e["t"], e["k"], best[0])
        for w in wanted:
            if w in BUILTINS and IS_WINDOWS:
                kind, target = BUILTINS[w]
                return Resolution("app", w.title(), target, kind, 0.8)
        return None

    @staticmethod
    def web_target(name: str) -> tuple[str, WebTarget] | None:
        n = norm(name)
        n = WEB_ALIASES.get(n, n)
        if n in WEB:
            return n, WEB[n]
        return None

    def resolve(self, name: str, *, query: str | None = None) -> Resolution:
        """Native app first, then the service's website; with a query, the site's search page."""
        if not query:
            app = self.find_app(name)
            if app:
                return app
        web = self.web_target(name)
        if web:
            key, site = web
            if query and site.search:
                return Resolution("web", site.label, site.search.format(q=urllib.parse.quote_plus(query)), "url",
                                  detail=f"search {site.label}")
            if query and key == "whatsapp":
                app = self.find_app(name)
                if app:
                    return app
            return Resolution("web", site.label, site.home, "url")
        app = self.find_app(name)
        if app:
            return app
        return Resolution("none", name, "", "none", 0.0, f"No app or website called {name} was found")

    def youtube(self, query: str, *, autoplay: bool = True) -> Resolution:
        """The first YouTube result for `query` (watch page, so it starts playing), via yt-dlp."""
        binary = self._ytdlp()
        if autoplay and binary:
            try:
                proc = subprocess.run([str(binary), "--no-warnings", "--flat-playlist", "--print", "id",
                                       f"ytsearch1:{query}"], capture_output=True, text=True, timeout=15,
                                      creationflags=NO_WINDOW)
                vid = (proc.stdout or "").strip().splitlines()[:1]
                if vid and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid[0]):
                    return Resolution("web", "YouTube", f"https://www.youtube.com/watch?v={vid[0]}", "url",
                                      detail=f"playing the top result for {query}")
            except (OSError, subprocess.TimeoutExpired) as exc:
                log.info("yt-dlp lookup failed: %s", exc)
        return self.resolve("youtube", query=query)

    def open(self, res: Resolution) -> Resolution:
        if res.kind == "none":
            return res
        self._launcher(res)
        return res


def launch(res: Resolution) -> None:
    """Starts the target without a console window and without waiting for it."""
    if IS_WINDOWS:
        if res.launch == "uwp":
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{res.target}"], creationflags=NO_WINDOW)
        elif res.launch == "exe" and not os.path.isabs(res.target):
            subprocess.Popen([res.target], creationflags=NO_WINDOW)
        else:
            os.startfile(res.target)  # type: ignore[attr-defined]  # lnk, exe path, uri, url
        return
    opener = shutil.which("xdg-open") or shutil.which("open")
    if opener:
        subprocess.Popen([opener, res.target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
