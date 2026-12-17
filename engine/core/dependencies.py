"""Dependency installer behind the first-run screen's "Install Dependencies" button.

With a manifest link set (core/app_config.py, MANIFEST_URL), the installer reads
manifest.json from Google Drive (or any https host), downloads each file, checks its
SHA-256, unpacks archives and puts everything in the app's folders:

    {
      "version": 1,
      "files": [
        {"kind": "llm",         "name": "sutra-ai-q4_k_m.gguf",   "url": "...", "sha256": "...", "size": 2497281632},
        {"kind": "llm_runtime", "name": "llama-win-x64.zip",       "url": "...", "sha256": "..."},
        {"kind": "stt_runtime", "name": "whisper-bin-x64.zip",     "url": "...", "sha256": "..."},
        {"kind": "stt_model",   "name": "ggml-small-q5_1.bin",     "url": "...", "sha256": "..."},
        {"kind": "tts_runtime", "name": "piper_windows_amd64.zip", "url": "...", "sha256": "..."},
        {"kind": "tts_voice",   "name": "en_US-ryan-medium.onnx",  "url": "...", "sha256": "..."},
        {"kind": "tts_voice",   "name": "en_US-ryan-medium.onnx.json", "url": "...", "sha256": "..."},
        {"kind": "wake",        "name": "hey_jarvis.onnx",          "url": "...", "sha256": "..."}
      ]
    }

kind decides the folder (see KINDS). "size" is optional and only drives the progress bar
and the free-space check. Google Drive share links work for "url" as well.

With no manifest link set, the same button installs from Sutra's built-in sources
(core/asset_manager.py and core/bootstrap.py), so a missing link never blocks the app.

Progress goes out as {"type": "deps.progress", "step", "file", "percent", "status"} and
the end as {"type": "deps.done", "ok", "error", "cancelled", "status"}.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tarfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from core import app_config, bootstrap, downloader
from core.config import Paths

log = logging.getLogger("engine.dependencies")

IS_WINDOWS = os.name == "nt"
STATE_FILE = "dependencies.json"
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_FILES = 100
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
SPARE_DISK = 500 * 1024 * 1024
DRIVE_HINT = (" Google Drive sent a web page instead of the file. Share it as \"Anyone with the link\""
              " and check the link in the manifest.")

Emit = Callable[[dict[str, Any]], Awaitable[None]]

STEP_SYSTEM = "Installing system components"
STEP_CORE = "Installing Sutra AI Core"
STEP_ENGINE = "Installing Sutra AI Engine"
STEP_STT = "Installing Voice Input"
STEP_TTS = "Installing Voice Engine"
STEP_WAKE = "Installing Wake Word"
STEP_VERIFY = "Verifying files"

COMPONENTS = {
    "core": "Sutra AI Core",
    "voice_input": "Voice Input",
    "voice_output": "Voice Output",
    "wake_word": "Wake Word",
    "system": "System components",
}


@dataclass(frozen=True)
class Kind:
    component: str
    folder: Callable[[Paths], Path]
    suffixes: tuple[str, ...]
    archive: bool
    step: str


KINDS: dict[str, Kind] = {
    "llm": Kind("core", lambda p: p.models, (".gguf",), False, STEP_CORE),
    "llm_runtime": Kind("core", lambda p: p.bin / "llama", (".zip",), True, STEP_ENGINE),
    "stt_runtime": Kind("voice_input", lambda p: p.bin / "whisper", (".zip",), True, STEP_STT),
    "stt_model": Kind("voice_input", lambda p: p.models / "whisper", (".bin",), False, STEP_STT),
    "tts_runtime": Kind("voice_output", lambda p: p.bin / "piper", (".zip", ".tar.gz", ".tgz"), True, STEP_TTS),
    "tts_voice": Kind("voice_output", lambda p: p.models / "piper", (".onnx", ".onnx.json"), False, STEP_TTS),
    "wake": Kind("wake_word", lambda p: p.models / "wakeword", (".onnx",), False, STEP_WAKE),
}
ORDER = ["llm_runtime", "llm", "stt_runtime", "stt_model", "tts_runtime", "tts_voice", "wake"]


class DepsError(RuntimeError):
    pass


class ManifestError(DepsError):
    pass


@dataclass(frozen=True)
class ManifestFile:
    kind: str
    name: str
    url: str
    sha256: str
    size: int | None = None

    def dest(self, paths: Paths) -> Path:
        return KINDS[self.kind].folder(paths) / self.name


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

def drive_direct_url(url: str) -> str:
    """Turns a Google Drive share link into a direct download link; other links are unchanged."""
    u = urlparse(url.strip())
    host = (u.hostname or "").lower()
    query = parse_qs(u.query)
    if host in ("drive.google.com", "docs.google.com"):
        m = re.search(r"/(?:file/)?d/([A-Za-z0-9_-]{10,})", u.path)
        file_id = m.group(1) if m else (query.get("id") or [""])[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{10,}", file_id or ""):
            return "https://drive.usercontent.google.com/download?" + urlencode(
                {"id": file_id, "export": "download", "confirm": "t"})
    if host == "drive.usercontent.google.com" and "confirm" not in query:
        return url.strip() + ("&" if u.query else "?") + "confirm=t"
    return url.strip()


def is_drive(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("drive.google.com", "docs.google.com", "drive.usercontent.google.com")


def parse_manifest(data: Any) -> list[ManifestFile]:
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise ManifestError('manifest.json must be an object with a "files" list')
    if data.get("version", 1) != 1:
        raise ManifestError(f"This app reads manifest version 1, not {data.get('version')!r}")
    raw = data["files"]
    if not raw:
        raise ManifestError("manifest.json lists no files")
    if len(raw) > MAX_FILES:
        raise ManifestError(f"manifest.json lists {len(raw)} files; the limit is {MAX_FILES}")
    out: list[ManifestFile] = []
    seen: set[tuple[str, str]] = set()
    for i, item in enumerate(raw, 1):
        where = f"File {i} in manifest.json"
        if not isinstance(item, dict):
            raise ManifestError(f"{where} is not an object")
        kind, name = str(item.get("kind") or ""), str(item.get("name") or "")
        url, sha = str(item.get("url") or "").strip(), str(item.get("sha256") or "").strip()
        if kind not in KINDS:
            raise ManifestError(f"{where} has an unknown kind {kind!r}. Use one of: {', '.join(KINDS)}")
        if not NAME_RE.fullmatch(name) or ".." in name:
            raise ManifestError(f"{where} needs a plain file name (letters, digits, dot, dash, underscore)")
        if not name.lower().endswith(KINDS[kind].suffixes):
            raise ManifestError(f"{where}: a {kind} file must end in {' or '.join(KINDS[kind].suffixes)}")
        if urlparse(url).scheme != "https":
            raise ManifestError(f"{where} ({name}) needs an https link")
        if not SHA_RE.fullmatch(sha):
            raise ManifestError(f"{where} ({name}) needs its 64-character SHA-256")
        size = item.get("size")
        if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
            raise ManifestError(f"{where} ({name}) has a size that is not a whole number of bytes")
        key = (kind, name.lower())
        if key in seen:
            raise ManifestError(f"{name} is listed twice in manifest.json")
        seen.add(key)
        out.append(ManifestFile(kind, name, drive_direct_url(url), sha.lower(), size))
    if sum(1 for f in out if f.kind == "llm") > 1:
        raise ManifestError("manifest.json may list one Sutra AI model (kind llm)")
    return sorted(out, key=lambda f: ORDER.index(f.kind))


async def fetch_manifest(client: httpx.AsyncClient, url: str) -> list[ManifestFile]:
    link = drive_direct_url(url)
    if urlparse(link).scheme != "https":
        raise ManifestError("The manifest link must start with https://")
    try:
        async with client.stream("GET", link) as resp:
            if resp.status_code != 200:
                raise ManifestError(f"Could not read manifest.json: the server answered HTTP {resp.status_code}")
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_MANIFEST_BYTES:
                    raise ManifestError("manifest.json is over 1 MB; it should only list files")
            ctype = resp.headers.get("content-type", "").lower()
    except httpx.HTTPError as exc:
        raise ManifestError(f"Could not reach the manifest link: {exc}") from exc
    text = bytes(body).decode("utf-8-sig", errors="replace").strip()
    if "text/html" in ctype or text.startswith("<"):
        hint = DRIVE_HINT if is_drive(url) else " Check that the link downloads the file itself."
        raise ManifestError("The manifest link returned a web page instead of manifest.json." + hint)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ManifestError(f"manifest.json is not valid JSON: {exc}") from exc
    return parse_manifest(data)


# ---------------------------------------------------------------------------
# Installed state
# ---------------------------------------------------------------------------

def load_state(paths: Paths) -> dict[str, Any]:
    try:
        data = json.loads((paths.data / STATE_FILE).read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(paths: Paths, state: dict[str, Any]) -> None:
    paths.data.mkdir(parents=True, exist_ok=True)
    tmp = paths.data / (STATE_FILE + ".tmp")
    tmp.write_text(json.dumps(state, indent=1), "utf-8")
    os.replace(tmp, paths.data / STATE_FILE)


def installed_llm(paths: Paths) -> Path | None:
    """The Sutra AI model the manifest installed, else models/sutra-ai-q4_k_m.gguf if it is there."""
    name = load_state(paths).get("llm")
    if isinstance(name, str) and NAME_RE.fullmatch(name) and (paths.models / name).is_file():
        return paths.models / name
    default = paths.models / bootstrap.SUTRA_MODEL_FILE
    return default if default.is_file() else None


def _stamp(path: Path) -> dict[str, int]:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def folder_mb(folder: Path) -> float:
    total = 0
    if folder.is_dir():
        for f in folder.rglob("*"):
            try:
                if f.is_file():
                    total += f.stat().st_size
            except OSError:
                continue
    return round(total / (1024 * 1024), 1)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

@dataclass
class Context:
    """What the installer needs from the engine, as callables so it always sees current values."""
    paths: Paths
    settings: Callable[[], dict[str, Any]]
    set_setting: Callable[[str, Any], None]
    model_path: Callable[[], Path]
    whisper_choice: Callable[[], str]
    piper_path: Callable[[], Path | None]
    requirements: Callable[[], list[bootstrap.Requirement]]
    make_assets: Callable[[Emit, httpx.AsyncClient], Any]          # -> AssetManager
    make_system: Callable[[Emit, httpx.AsyncClient], bootstrap.Installer]


def _voices_ok(ctx: Context) -> tuple[bool, str]:
    from core.voice_output import voice_files

    s = ctx.settings()
    folder = ctx.paths.models / "piper"
    wanted = [s.get("voice_hi") or "hi_IN-pratham-medium", s.get("voice_en") or "en_US-ryan-medium"]
    missing = [v for v in wanted if not all((folder / f).is_file() for f in voice_files(v))]
    if not missing:
        return True, "English and Hindi voices"
    # A manifest may ship other voices: any complete pair counts once the selected ones are absent.
    pairs = [p.name[:-5] for p in folder.glob("*.onnx") if (folder / (p.name + ".json")).is_file()] \
        if folder.is_dir() else []
    if pairs and load_state(ctx.paths).get("source") == "manifest":
        return True, f"{len(pairs)} voice{'s' if len(pairs) != 1 else ''}"
    return False, "Voice missing: " + ", ".join(missing)


def components(ctx: Context) -> list[dict[str, Any]]:
    from core import voice
    from core.voice_input import FEATURE_FILES, jarvis_path

    s = ctx.settings()
    reqs = {r.id: r for r in ctx.requirements()}
    out: list[dict[str, Any]] = []

    def add(cid: str, installed: bool, detail: str, required: bool = True) -> None:
        out.append({"id": cid, "label": COMPONENTS[cid], "installed": installed, "detail": detail,
                    "required": required})

    if s.get("skip_local_llm"):
        add("core", True, "Not needed: Sutra uses the cloud Guider AI only", required=False)
    else:
        model = ctx.model_path()
        server = bootstrap.llama_server_path(ctx.paths)
        if not model.is_file():
            add("core", False, "Sutra AI model not installed")
        elif IS_WINDOWS and server is None:
            add("core", False, "Sutra AI Engine not installed")
        else:
            add("core", True, f"{model.name}, {model.stat().st_size // (1024 * 1024)} MB")

    vmodel = ctx.paths.models / "whisper" / voice.VOICE_MODELS[ctx.whisper_choice()]["file"]
    if not vmodel.is_file():
        add("voice_input", False, "Speech model not installed")
    elif IS_WINDOWS and bootstrap.whisper_path(ctx.paths) is None:
        add("voice_input", False, "Speech engine not installed")
    else:
        add("voice_input", True, f"{vmodel.name}, offline")

    voices_ok, voices_detail = _voices_ok(ctx)
    if ctx.piper_path() is None:
        add("voice_output", False, "Voice engine not installed")
    else:
        add("voice_output", voices_ok, voices_detail)

    wake = ctx.paths.models / "wakeword"
    features = all((wake / f).is_file() for f in FEATURE_FILES)
    if not features:
        add("wake_word", False, "Wake-word feature models not installed")
    elif jarvis_path(wake) is None and not (wake / "hey_sutra.onnx").is_file():
        add("wake_word", False, "No wake-word model installed")
    else:
        add("wake_word", True, "Ready")

    if IS_WINDOWS:
        bad = [reqs[i].label for i in ("vcredist", "webview2", "git") if i in reqs
               and reqs[i].status in ("missing", "error")]
        add("system", not bad, "Missing: " + ", ".join(bad) if bad else "Ready")
    else:
        add("system", True, "Nothing extra needed on this system")
    return out


# ---------------------------------------------------------------------------
# Installer
# ---------------------------------------------------------------------------

@dataclass
class Unit:
    step: str
    label: str
    weight: float
    run: Callable[[Callable[[float, str], Awaitable[None]]], Awaitable[None]]


class DependencyInstaller:
    def __init__(self, ctx: Context, emit: Emit | None = None, client: httpx.AsyncClient | None = None):
        self.ctx = ctx
        self.emit = emit
        self.client = client
        self.cancel = asyncio.Event()
        self.running = False
        self.last: dict[str, Any] | None = None

    # -- status ---------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        comps = components(self.ctx)
        state = load_state(self.ctx.paths)
        p = self.ctx.paths
        storage = [
            {"id": "models", "label": "Models", "path": str(p.models), "mb": folder_mb(p.models)},
            {"id": "bin", "label": "Programs", "path": str(p.bin), "mb": folder_mb(p.bin)},
        ]
        return {
            "manifest_configured": bool(app_config.manifest_url()),
            "manifest_key": "MANIFEST_URL",
            "manifest_file": "engine/core/app_config.py",
            "source": state.get("source") or ("manifest" if app_config.manifest_url() else "builtin"),
            "components": comps,
            "ready": all(c["installed"] for c in comps),
            "running": self.running,
            "progress": self.last,
            "data_dir": str(p.data),
            "storage": storage,
            "verified_at": state.get("verified_at"),
        }

    # -- events ---------------------------------------------------------------

    async def _progress(self, step: str, file: str, percent: float, status: str) -> None:
        self.last = {"type": "deps.progress", "step": step, "file": file,
                     "percent": round(max(0.0, min(100.0, percent)), 1), "status": status}
        if self.emit:
            await self.emit(self.last)

    def _http(self) -> httpx.AsyncClient:
        if self.client is None:
            self.client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0))
        return self.client

    # -- planning -------------------------------------------------------------

    def _system_ids(self, need_llama: bool) -> list[str]:
        if not IS_WINDOWS:
            return []
        reqs = {r.id: r for r in self.ctx.requirements()}
        ids = [i for i in ("vcredist", "webview2", "git") if i in reqs and reqs[i].status in ("missing", "error")]
        if need_llama and "llama" in reqs and reqs["llama"].status in ("missing", "error"):
            ids.append("llama")
        return ids

    def _system_unit(self, ids: list[str]) -> Unit:
        async def run(report: Callable[[float, str], Awaitable[None]]) -> None:
            done: dict[str, float] = {}

            async def on_event(e: dict[str, Any]) -> None:
                if e.get("type") != "setup.progress" or e.get("id") not in ids:
                    return
                pct = ((e.get("download") or {}).get("percent") or 0) / 100
                done[e["id"]] = 1.0 if e.get("status") == "ok" else pct
                await report(sum(done.values()) / len(ids), str(e.get("message") or ""))

            installer = self.ctx.make_system(on_event, self._http())
            installer.cancel = self.cancel
            results = await installer.run(ids)
            if any(v == "cancelled" for v in results.values()):
                raise downloader.DownloadCancelled("Install cancelled")
            failed = {k: v for k, v in results.items() if v != "ok"}
            if failed:
                k, v = next(iter(failed.items()))
                raise DepsError(f"{k}: {v}")

        return Unit(STEP_SYSTEM, "System components", 60.0 * len(ids), run)

    def _manifest_units(self, files: list[ManifestFile], repair: bool, state: dict[str, Any]) -> list[Unit]:
        units: list[Unit] = []
        if not isinstance(state.get("files"), dict):
            state["files"] = {}
        recorded: dict[str, Any] = state["files"]
        for f in files:
            kind = KINDS[f.kind]
            mb = (f.size or 20 * 1024 * 1024) / (1024 * 1024)
            units.append(Unit(kind.step, f.name, max(mb, 1.0), self._file_runner(f, kind, repair, recorded)))
        return units

    def _probe(self, kind: str) -> bool:
        p = self.ctx.paths
        if kind == "llm_runtime":
            return bootstrap.llama_server_path(p) is not None
        if kind == "stt_runtime":
            return bootstrap.whisper_path(p) is not None
        if kind == "tts_runtime":
            return self.ctx.piper_path() is not None
        return True

    def _file_runner(self, f: ManifestFile, kind: Kind, repair: bool, recorded: dict[str, Any]):
        p = self.ctx.paths

        async def fetch(dest: Path, report: Callable[[float, str], Awaitable[None]]) -> None:
            async def on_progress(prog: downloader.Progress) -> None:
                await report((prog.percent or 0) / 100 * 0.95, "downloading")
            try:
                await downloader.download(f.url, dest, download_id=f.name, expected_sha256=f.sha256,
                                          on_progress=on_progress, cancel=self.cancel, client=self._http())
            except downloader.DownloadCancelled:
                raise
            except downloader.DownloadError as exc:
                hint = DRIVE_HINT if is_drive(f.url) and "checksum" in str(exc).lower() else ""
                raise DepsError(f"{f.name}: {str(exc).rstrip('.')}.{hint}") from exc

        async def run(report: Callable[[float, str], Awaitable[None]]) -> None:
            rec = recorded.get(f.name) or {}
            if kind.archive:
                if not repair and rec.get("sha256") == f.sha256 and self._probe(f.kind):
                    await report(1.0, "ok")
                    return
                archive = p.cache / f.name
                await fetch(archive, report)
                await report(0.97, "installing")
                target = kind.folder(p)
                try:
                    if f.name.lower().endswith(".zip"):
                        await asyncio.to_thread(bootstrap.safe_extract, archive, target)
                    else:
                        from core.asset_manager import safe_extract_tar

                        await asyncio.to_thread(safe_extract_tar, archive, target)
                except (zipfile.BadZipFile, tarfile.TarError, OSError) as exc:
                    raise DepsError(f"{f.name} could not be unpacked: {exc}") from exc
                finally:
                    archive.unlink(missing_ok=True)
                if not IS_WINDOWS:
                    for exe in target.rglob("*"):
                        if exe.is_file() and exe.suffix == "" and exe.name in ("piper", "llama-server", "whisper-cli"):
                            exe.chmod(exe.stat().st_mode | 0o111)
                if not self._probe(f.kind):
                    raise DepsError(f"{f.name} unpacked, but the program was not found in it")
                recorded[f.name] = {"kind": f.kind, "sha256": f.sha256}
                await report(1.0, "ok")
                return

            dest = f.dest(p)
            if dest.is_file():
                try:
                    same = not repair and rec.get("sha256") == f.sha256 and _stamp(dest) == {
                        "size": rec.get("size"), "mtime_ns": rec.get("mtime_ns")}
                except OSError:
                    same = False
                if not same:
                    await report(0.0, "verifying")
                    actual = await asyncio.to_thread(downloader.sha256_file, dest)
                    if actual != f.sha256:
                        log.info("%s does not match the manifest; downloading it again", f.name)
                        dest.unlink(missing_ok=True)
            if not dest.is_file():
                await fetch(dest, report)
            if f.kind == "llm":
                from core import gguf

                try:
                    await asyncio.to_thread(gguf.read_info, dest)
                except gguf.GgufError as exc:
                    dest.unlink(missing_ok=True)
                    raise DepsError(f"{f.name} is not a usable Sutra AI model: {exc}") from exc
            recorded[f.name] = {"kind": f.kind, "sha256": f.sha256, **_stamp(dest)}
            await report(1.0, "ok")

        return run

    def _builtin_units(self, assets: Any) -> list[Unit]:
        s = self.ctx.settings()
        wanted = ["whisper-model", "piper", f"voice:{s.get('voice_hi') or 'hi_IN-pratham-medium'}",
                  f"voice:{s.get('voice_en') or 'en_US-ryan-medium'}", "wake-features", "wake-jarvis"]
        if IS_WINDOWS:
            wanted.insert(0, "whisper-cli")
        if not s.get("skip_local_llm"):
            wanted.insert(0, "llm")
        steps = {"llm": STEP_CORE, "stt": STEP_STT, "tts": STEP_TTS, "voice": STEP_TTS, "wake": STEP_WAKE}
        catalog = {a.id: a for a in assets.catalog()}
        units: list[Unit] = []
        for aid in wanted:
            asset = catalog.get(aid)
            if asset is None or asset.installed():
                continue

            def make(a: Any):
                async def run(report: Callable[[float, str], Awaitable[None]]) -> None:
                    assets._unit_report = report
                    await assets.install_one(a)
                    await report(1.0, "ok")
                return run

            units.append(Unit(steps.get(asset.group, STEP_TTS), asset.label, max(float(asset.size_mb), 1.0),
                              make(asset)))
        return units

    def _adopt_settings(self, files: list[ManifestFile]) -> None:
        """Points Settings at the voice and speech models the manifest installed, if the current ones are absent."""
        from core import voice
        from core.voice_output import voice_files

        s = self.ctx.settings()
        p = self.ctx.paths

        def set_quietly(key: str, value: Any) -> None:
            try:
                self.ctx.set_setting(key, value)
            except Exception as exc:  # noqa: BLE001 (a name the schema does not list stays unselected)
                log.info("not selecting %s=%s: %s", key, value, exc)

        chosen = p.models / "whisper" / voice.VOICE_MODELS[self.ctx.whisper_choice()]["file"]
        if not chosen.is_file():
            for f in files:
                key = next((k for k, m in voice.VOICE_MODELS.items() if f.kind == "stt_model" and m["file"] == f.name),
                           None)
                if key:
                    set_quietly("voice_model", key)
                    break
        voices = {f.name[:-5] for f in files if f.kind == "tts_voice" and f.name.endswith(".onnx")}
        for lang, key, default in (("hi_", "voice_hi", "hi_IN-pratham-medium"), ("en_", "voice_en", "en_US-ryan-medium")):
            current = s.get(key) or default
            if all((p.models / "piper" / n).is_file() for n in voice_files(current)):
                continue
            pick = next((v for v in sorted(voices) if v.startswith(lang)), None)
            if pick:
                set_quietly(key, pick)

    # -- run ------------------------------------------------------------------

    async def run(self, repair: bool = False) -> dict[str, Any]:
        if self.running:
            raise DepsError("The install is already running")
        self.running = True
        self.cancel.clear()
        url = app_config.manifest_url()
        result: dict[str, Any] = {"type": "deps.done", "ok": False, "error": None, "cancelled": False}
        try:
            await self._progress("Preparing", "", 0, "starting")
            state = load_state(self.ctx.paths)
            files: list[ManifestFile] = []
            if url:
                await self._progress("Reading the dependency list", "manifest.json", 0, "starting")
                files = await fetch_manifest(self._http(), url)
                has_runtime = any(f.kind == "llm_runtime" for f in files)
                units = []
                sys_ids = self._system_ids(need_llama=not has_runtime and not self.ctx.settings().get("skip_local_llm"))
                if sys_ids:
                    units.append(self._system_unit(sys_ids))
                if self.ctx.settings().get("skip_local_llm"):
                    files = [f for f in files if f.kind not in ("llm", "llm_runtime")]
                units += self._manifest_units(files, repair, state)
            else:
                assets = self.ctx.make_assets(self._asset_event, self._http())
                assets.cancel = self.cancel
                sys_ids = self._system_ids(need_llama=not self.ctx.settings().get("skip_local_llm"))
                units = ([self._system_unit(sys_ids)] if sys_ids else []) + self._builtin_units(assets)
                self._assets = assets
            self._check_disk(files, state, repair)

            total = sum(u.weight for u in units) or 1.0
            done = 0.0
            for unit in units:
                if self.cancel.is_set():
                    raise downloader.DownloadCancelled("Install cancelled")

                async def report(fraction: float, status: str, unit: Unit = unit, base: float = done) -> None:
                    pct = (base + max(0.0, min(1.0, fraction)) * unit.weight) / total * 97
                    await self._progress(unit.step, unit.label, pct, status)

                await report(0.0, "starting")
                await unit.run(report)
                done += unit.weight

            await self._progress(STEP_VERIFY, "", 98, "verifying")
            if url:
                state = {**state, "source": "manifest"}
                for f in files:
                    if not KINDS[f.kind].archive and not f.dest(self.ctx.paths).is_file():
                        raise DepsError(f"{f.name} is missing after the install")
                    if KINDS[f.kind].archive and not self._probe(f.kind):
                        raise DepsError(f"{f.name}: the program is missing after the install")
                llm = next((f.name for f in files if f.kind == "llm"), None)
                if llm:
                    state["llm"] = llm
                self._adopt_settings(files)
            else:
                state = {**state, "source": "builtin"}
            state["verified_at"] = int(time.time())
            save_state(self.ctx.paths, state)
            status = self.status()
            missing = [c["label"] for c in status["components"] if not c["installed"]]
            if missing:
                raise DepsError("Still missing after the install: " + ", ".join(missing))
            await self._progress(STEP_VERIFY, "", 100, "ok")
            result["ok"] = True
        except downloader.DownloadCancelled:
            result["cancelled"] = True
            result["error"] = "Install paused. It resumes where it stopped next time."
        except (DepsError, bootstrap.SetupError, downloader.DownloadError, httpx.HTTPError, OSError) as exc:
            log.warning("dependency install failed: %s", exc)
            result["error"] = str(exc)
        except Exception as exc:  # noqa: BLE001 (asset errors and anything unexpected end the run cleanly)
            log.exception("dependency install failed")
            result["error"] = str(exc) or exc.__class__.__name__
        finally:
            self.running = False
            if self.client is not None:
                await self.client.aclose()
                self.client = None
        result["status"] = self.status()
        if self.emit:
            await self.emit(result)
        return result

    async def _asset_event(self, e: dict[str, Any]) -> None:
        report = getattr(getattr(self, "_assets", None), "_unit_report", None)
        if report is None or e.get("type") != "assets.progress":
            return
        status = e.get("status")
        if status == "downloading":
            await report(((e.get("download") or {}).get("percent") or 0) / 100 * 0.95, "downloading")
        elif status == "installing":
            await report(0.97, "installing")

    def _check_disk(self, files: list[ManifestFile], state: dict[str, Any], repair: bool) -> None:
        need = 0
        for f in files:
            dest = f.dest(self.ctx.paths)
            if f.size and (repair or not dest.is_file()):
                need += f.size * (2 if KINDS[f.kind].archive else 1)
        if not need:
            return
        try:
            free = shutil.disk_usage(self.ctx.paths.data if self.ctx.paths.data.exists() else Path.home()).free
        except OSError:
            return
        if free < need + SPARE_DISK:
            raise DepsError(f"Not enough free disk space: about {(need + SPARE_DISK) / 1e9:.1f} GB is needed and "
                            f"{free / 1e9:.1f} GB is free")

    # -- verify ---------------------------------------------------------------

    async def verify(self) -> dict[str, Any]:
        """Checks every installed file again: the SHA-256 of each manifest file, and each program's presence."""
        if self.running:
            raise DepsError("The install is running; check again when it finishes")
        state = load_state(self.ctx.paths)
        problems: list[str] = []
        recorded: dict[str, Any] = state.get("files") or {}
        for name, rec in recorded.items():
            kind = rec.get("kind")
            if kind not in KINDS:
                continue
            if KINDS[kind].archive:
                if not self._probe(kind):
                    problems.append(f"{name}: program missing")
                continue
            dest = KINDS[kind].folder(self.ctx.paths) / name
            if not dest.is_file():
                problems.append(f"{name}: missing")
                continue
            actual = await asyncio.to_thread(downloader.sha256_file, dest)
            if actual != rec.get("sha256"):
                problems.append(f"{name}: damaged (SHA-256 does not match)")
            else:
                rec.update(_stamp(dest))
        model = self.ctx.model_path()
        if not self.ctx.settings().get("skip_local_llm") and model.is_file():
            from core import gguf

            try:
                await asyncio.to_thread(gguf.read_info, model)
            except gguf.GgufError as exc:
                problems.append(f"{model.name}: not a usable model ({exc})")
        status = self.status()
        problems += [f"{c['label']}: {c['detail']}" for c in status["components"] if not c["installed"]]
        if recorded:
            state["files"] = recorded
        state["verified_at"] = int(time.time())
        save_state(self.ctx.paths, state)
        status["verified_at"] = state["verified_at"]
        return {"ok": not problems, "problems": problems, "status": status}
