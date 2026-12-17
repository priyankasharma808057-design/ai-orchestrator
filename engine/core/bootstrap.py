"""First-launch requirement checks and installers (the Setup Wizard's engine side).

Each requirement reports one of: ok | missing | not_needed | error. `install()`
fetches and sets up whatever is missing, emitting `setup.progress` events so the
wizard can draw live progress. Everything lands in the data folder (./bin, ./models,
./data/venv); only the two Microsoft runtimes install system-wide, through their
own official installers and a Windows elevation prompt the person answers.

Download links for GitHub-hosted tools are resolved at run time from each project's
latest release, so the app never pins a version that later disappears.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

from core import downloader, hardware
from core.config import Paths
from core.fsio import remove_tree

log = logging.getLogger("engine.setup")

IS_WINDOWS = os.name == "nt"
EXE = ".exe" if IS_WINDOWS else ""

# Sutra AI Core: a 4B GGUF model run by llama-server only while it is needed.
# Its files are always saved as models/sutra-ai-<quant>.gguf. A fine-tuned GGUF can replace it:
# paste its URL (and SHA-256) in Setup or Settings, or list it in the dependency manifest
# (core/app_config.py, MANIFEST_URL) as sutra-ai-q4_k_m.gguf.
SUTRA_MODEL_FILE = "sutra-ai-q4_k_m.gguf"
# Built-in download sources, used only while no dependency manifest is configured. They are
# internal links and never shown in the app. quant -> (url, size in MB); saved as sutra-ai-<quant>.gguf.
BUILTIN_MODELS = {
    "Q3_K_M": ("https://huggingface.co/unsloth/Qwen3-4B-GGUF/resolve/main/Qwen3-4B-Q3_K_M.gguf", 1980),
    "Q4_K_M": ("https://huggingface.co/Qwen/Qwen3-4B-GGUF/resolve/main/Qwen3-4B-Q4_K_M.gguf", 2382),
    "Q5_K_M": ("https://huggingface.co/Qwen/Qwen3-4B-GGUF/resolve/main/Qwen3-4B-Q5_K_M.gguf", 2756),
}
MODEL_PRESETS = {
    "sutra-ai-balanced": {"label": "Sutra AI (Balanced), 2.5 GB, fits 8 GB RAM", "url": BUILTIN_MODELS["Q4_K_M"][0],
                          "size_mb": 2382, "min_ram_gb": 8},
    "sutra-ai-high-quality": {"label": "Sutra AI (High Quality), 2.9 GB, needs 16 GB RAM",
                              "url": BUILTIN_MODELS["Q5_K_M"][0], "size_mb": 2756, "min_ram_gb": 16},
}
DEFAULT_LLM_URL = BUILTIN_MODELS["Q4_K_M"][0]


def recommended_preset(total_ram_gb: float) -> str:
    return "sutra-ai-high-quality" if total_ram_gb >= 16 else "sutra-ai-balanced"


def builtin_quant(url: str) -> str | None:
    """The quant of a built-in Sutra AI Core download link, or None for any other link."""
    return next((q for q, (u, _mb) in BUILTIN_MODELS.items() if u == url), None)


def sutra_model_name(quant: str) -> str:
    return f"sutra-ai-{quant.lower()}.gguf"


def migrate_model_names(paths: Paths) -> list[str]:
    """Renames model files saved under the base model's name by older versions to sutra-ai-<quant>.gguf."""
    moved: list[str] = []
    for quant, (url, _mb) in BUILTIN_MODELS.items():
        old = paths.models / downloader.filename_from_url(url)
        new = paths.models / sutra_model_name(quant)
        for src, dst in ((old, new), (old.with_name(old.name + ".part"), new.with_name(new.name + ".part"))):
            if src.is_file() and not dst.exists():
                try:
                    src.rename(dst)
                    moved.append(dst.name)
                except OSError as exc:
                    log.warning("could not rename %s: %s", src.name, exc)
    return moved


WEBVIEW2_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"          # Evergreen bootstrapper
VCREDIST_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
GITHUB_API = "https://api.github.com"

MINGIT_REPO = "git-for-windows/git"
MINGIT_ASSET = re.compile(r"^MinGit-[\d.]+(?:\.windows\.\d+)?-64-bit\.zip$")
LLAMA_REPO = "ggml-org/llama.cpp"
LLAMA_ASSETS = {
    "cpu": re.compile(r"^llama-b\d+-bin-win-cpu-x64\.zip$"),
    "vulkan": re.compile(r"^llama-b\d+-bin-win-vulkan-x64\.zip$"),
}

WHISPER_REPO = "ggml-org/whisper.cpp"
WHISPER_ASSET = re.compile(r"^whisper-bin-x64\.zip$")

WEBVIEW2_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"

Emit = Callable[[dict[str, Any]], Awaitable[None]]


class SetupError(RuntimeError):
    pass


@dataclass
class Requirement:
    id: str
    label: str
    status: str            # ok | missing | not_needed | error
    detail: str = ""
    required: bool = True

    def to_dict(self) -> dict:
        return dict(self.__dict__)


# ---------------------------------------------------------------------------
# Windows registry probes
# ---------------------------------------------------------------------------

def _reg_value(root: str, key: str, name: str) -> Any:
    if not IS_WINDOWS:
        return None
    import winreg

    hive = {"HKLM": winreg.HKEY_LOCAL_MACHINE, "HKCU": winreg.HKEY_CURRENT_USER}[root]
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as handle:
                return winreg.QueryValueEx(handle, name)[0]
        except OSError:
            continue
    return None


def webview2_version() -> str | None:
    for root, key in (
        ("HKLM", rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}"),
        ("HKLM", rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}"),
        ("HKCU", rf"Software\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}"),
    ):
        value = _reg_value(root, key, "pv")
        if value and value != "0.0.0.0":
            return str(value)
    return None


def vcredist_version() -> str | None:
    installed = _reg_value("HKLM", r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64", "Installed")
    if installed == 1:
        return str(_reg_value("HKLM", r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64", "Version") or "14.x")
    return None


# ---------------------------------------------------------------------------
# Paths of bundled tools
# ---------------------------------------------------------------------------

def find_in(folder: Path, name: str) -> Path | None:
    if not folder.is_dir():
        return None
    direct = folder / name
    if direct.is_file():
        return direct
    for found in folder.rglob(name):
        if found.is_file():
            return found
    return None


def git_executable(paths: Paths) -> str | None:
    """Bundled MinGit first, then a git on PATH."""
    for root in (paths.bin, app_bin()):
        bundled = root / "mingit" / "cmd" / f"git{EXE}"
        if bundled.is_file():
            return str(bundled)
    return shutil.which("git")


def app_bin() -> Path:
    """The app folder's bin/: a portable build can ship llama.cpp, whisper.cpp and MinGit there."""
    from core.config import resolve_app_dir

    return resolve_app_dir() / "bin"


def llama_server_path(paths: Paths) -> Path | None:
    return find_in(paths.bin / "llama", f"llama-server{EXE}") or find_in(app_bin() / "llama", f"llama-server{EXE}") or (
        Path(shutil.which("llama-server")) if shutil.which("llama-server") else None
    )


def whisper_dirs(paths: Paths) -> list[Path]:
    return [paths.bin / "whisper", app_bin() / "whisper"]


def whisper_path(paths: Paths) -> Path | None:
    for folder in whisper_dirs(paths):
        for name in (f"whisper-cli{EXE}", f"whisper{EXE}"):
            found = find_in(folder, name)
            if found:
                return found
    on_path = shutil.which("whisper-cli")
    return Path(on_path) if on_path else None


def venv_python(paths: Paths) -> Path:
    venv = paths.data / "venv"
    return venv / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")


def system_python() -> list[str] | None:
    """A real Python to build the venv with (the engine itself may be a compiled .exe)."""
    if IS_WINDOWS and shutil.which("py"):
        return ["py", "-3"]
    for name in ("python3", "python"):
        exe = shutil.which(name)
        if exe and "WindowsApps" not in exe:  # skip the Microsoft Store stub
            return [exe]
    if not getattr(sys, "frozen", False) and "__compiled__" not in globals():
        return [sys.executable]
    return None


def model_file(paths: Paths, url: str) -> Path:
    quant = builtin_quant(url)
    if quant:
        return paths.models / sutra_model_name(quant)
    return paths.models / downloader.filename_from_url(url, "sutra-ai-custom.gguf")


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def whisper_choice(settings: dict[str, Any], profile_model: str | None = None) -> str:
    """The whisper model to use: the Settings pick, or the Resource Governor's when it is auto."""
    from core import voice

    name = settings.get("voice_model") or "auto"
    if name == "auto":
        name = profile_model or "base-q5_1"
    return name if name in voice.VOICE_MODELS else "base"


def check(paths: Paths, settings: dict[str, Any], profile_model: str | None = None,
          llm_default: str | None = None, model_path: Path | None = None) -> list[Requirement]:
    reqs: list[Requirement] = []
    if IS_WINDOWS:
        wv = webview2_version()
        reqs.append(Requirement("webview2", "Microsoft Edge WebView2", "ok" if wv else "missing",
                                f"version {wv}" if wv else "Needed to draw the app window"))
        vc = vcredist_version()
        reqs.append(Requirement("vcredist", "Visual C++ x64 runtime", "ok" if vc else "missing",
                                f"version {vc}" if vc else "Needed by Sutra AI Engine"))
    else:
        reqs.append(Requirement("webview2", "Microsoft Edge WebView2", "not_needed", "Windows only"))
        reqs.append(Requirement("vcredist", "Visual C++ x64 runtime", "not_needed", "Windows only"))

    git = git_executable(paths)
    reqs.append(Requirement("git", "Portable Git (MinGit)", "ok" if git else "missing",
                            git or "Used for checkpoints, rollback and parallel worktrees"))

    py = venv_python(paths)
    reqs.append(Requirement("venv", "Isolated Python environment", "ok" if py.is_file() else "missing",
                            str(py.parent.parent) if py.is_file()
                            else "Created in data/venv for running project scripts and tests",
                            required=False))

    server = llama_server_path(paths)
    reqs.append(Requirement("llama", "Sutra AI Engine (llama.cpp)", "ok" if server else "missing",
                            str(server) if server else "Runs Sutra AI Core offline, on demand"))

    from core import voice

    whisper = whisper_path(paths)
    vmodel = paths.models / "whisper" / voice.VOICE_MODELS[whisper_choice(settings, profile_model)]["file"]
    voice_ok = whisper is not None and vmodel.is_file()
    reqs.append(Requirement("voice", "Voice input (whisper.cpp)", "ok" if voice_ok else "missing",
                            f"{vmodel.name}, offline" if voice_ok
                            else "Optional: push-to-talk in the quick bar, transcribed on this PC", required=False))

    url = settings.get("llm_url") or llm_default or DEFAULT_LLM_URL
    gguf = model_path if model_path is not None and model_path.is_file() else model_file(paths, url)
    if settings.get("skip_local_llm"):
        reqs.append(Requirement("model", "Sutra AI Core", "not_needed",
                                "Skipped: Sutra uses the cloud Guider AI only", required=False))
    elif gguf.is_file():
        reqs.append(Requirement("model", "Sutra AI Core", "ok",
                                f"{gguf.name} ({gguf.stat().st_size // (1024 * 1024)} MB)"))
    else:
        partial = gguf.with_name(gguf.name + ".part")
        detail = (f"Paused at {partial.stat().st_size // (1024 * 1024)} MB, will resume"
                  if partial.exists() else f"Downloads {gguf.name} into models/")
        reqs.append(Requirement("model", "Sutra AI Core", "missing", detail))
    return reqs


def summary(reqs: list[Requirement]) -> dict:
    blocking = [r.id for r in reqs if r.required and r.status in ("missing", "error")]
    return {"requirements": [r.to_dict() for r in reqs], "ready": not blocking, "missing": blocking}


# ---------------------------------------------------------------------------
# Release resolution
# ---------------------------------------------------------------------------

async def latest_asset_url(client: httpx.AsyncClient, repo: str, pattern: re.Pattern[str]) -> tuple[str, str]:
    resp = await client.get(f"{GITHUB_API}/repos/{repo}/releases/latest",
                            headers={"Accept": "application/vnd.github+json", "User-Agent": "sutra"})
    if resp.status_code != 200:
        raise SetupError(f"Could not look up the latest {repo} release (HTTP {resp.status_code})")
    for asset in resp.json().get("assets", []):
        name = asset.get("name", "")
        if pattern.match(name):
            return name, asset["browser_download_url"]
    raise SetupError(f"The latest {repo} release has no file matching {pattern.pattern}")


async def huggingface_sha256(client: httpx.AsyncClient, url: str) -> str | None:
    """For huggingface.co/<repo>/resolve/<rev>/<file> links, read the file's LFS sha256 from the Hub API."""
    parsed = urlparse(url)
    if parsed.hostname not in ("huggingface.co", "hf.co"):
        return None
    m = re.match(r"^/([^/]+/[^/]+)/resolve/([^/]+)/(.+)$", parsed.path)
    if not m:
        return None
    repo, rev, file_path = m.groups()
    folder = file_path.rsplit("/", 1)[0] if "/" in file_path else ""
    api = f"https://huggingface.co/api/models/{repo}/tree/{rev}" + (f"/{folder}" if folder else "")
    try:
        resp = await client.get(api, headers={"User-Agent": "sutra"})
        if resp.status_code != 200:
            return None
        for entry in resp.json():
            if entry.get("path") == file_path and isinstance(entry.get("lfs"), dict):
                oid = entry["lfs"].get("oid") or entry["lfs"].get("sha256")
                if isinstance(oid, str) and re.fullmatch(r"[0-9a-f]{64}", oid):
                    return oid
    except (httpx.HTTPError, ValueError):
        return None
    return None


# ---------------------------------------------------------------------------
# Installers
# ---------------------------------------------------------------------------

def safe_extract(archive: Path, dest: Path) -> None:
    """Extract a zip, refusing entries that would land outside dest (zip-slip)."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            target = (dest / member.filename).resolve()
            if target != root and root not in target.parents:
                raise SetupError(f"Refusing unsafe path in archive: {member.filename}")
        zf.extractall(dest)


async def _run_elevated_installer(exe: Path, args: list[str]) -> int:
    """Start a Microsoft installer with a UAC prompt and wait for it."""
    if not IS_WINDOWS:
        raise SetupError("System runtimes are only installed on Windows")
    arg_list = ",".join("'" + a.replace("'", "''") + "'" for a in args)
    script = (f"$p = Start-Process -FilePath '{str(exe).replace(chr(39), chr(39) * 2)}' "
              f"-ArgumentList {arg_list} -Verb RunAs -Wait -PassThru; exit $p.ExitCode")
    proc = await asyncio.create_subprocess_exec(
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return await proc.wait()


class Installer:
    def __init__(self, paths: Paths, settings: dict[str, Any], emit: Emit,
                 client: httpx.AsyncClient | None = None, profile_model: str | None = None,
                 llm_default: str | None = None):
        self.profile_model = profile_model
        self.llm_default = llm_default
        self.paths = paths
        self.settings = settings
        self.emit = emit
        self.client = client
        self._own_client = client is None
        self.cancel = asyncio.Event()

    async def _status(self, req_id: str, status: str, message: str, **extra: Any) -> None:
        await self.emit({"type": "setup.progress", "id": req_id, "status": status, "message": message, **extra})

    async def _download(self, req_id: str, url: str, dest: Path, sha: str | None = None) -> Path:
        async def on_progress(p: downloader.Progress) -> None:
            await self._status(req_id, "downloading", f"Downloading {dest.name}", download=p.to_dict())

        await downloader.download(url, dest, download_id=req_id, expected_sha256=sha, on_progress=on_progress,
                                  cancel=self.cancel, client=self.client)
        return dest

    async def install_webview2(self) -> None:
        exe = await self._download("webview2", WEBVIEW2_URL, self.paths.cache / "MicrosoftEdgeWebview2Setup.exe")
        await self._status("webview2", "installing", "Waiting for the WebView2 installer")
        code = await _run_elevated_installer(exe, ["/silent", "/install"])
        if code not in (0, 3010) or not webview2_version():
            raise SetupError(f"The WebView2 installer finished with code {code}")

    async def install_vcredist(self) -> None:
        exe = await self._download("vcredist", VCREDIST_URL, self.paths.cache / "vc_redist.x64.exe")
        await self._status("vcredist", "installing", "Waiting for the Visual C++ installer (approve the Windows prompt)")
        code = await _run_elevated_installer(exe, ["/install", "/quiet", "/norestart"])
        if code not in (0, 1638, 3010):  # 1638: a newer version is already installed
            raise SetupError(f"The Visual C++ installer finished with code {code}")

    async def install_git(self) -> None:
        if not IS_WINDOWS:
            raise SetupError("Install git with your system package manager (MinGit is Windows only)")
        name, url = await latest_asset_url(self._http(), MINGIT_REPO, MINGIT_ASSET)
        archive = await self._download("git", url, self.paths.cache / name)
        await self._status("git", "installing", "Unpacking MinGit")
        target = self.paths.bin / "mingit"
        if target.exists():
            await asyncio.to_thread(remove_tree, target)
        await asyncio.to_thread(safe_extract, archive, target)
        archive.unlink(missing_ok=True)
        if not git_executable(self.paths):
            raise SetupError("MinGit unpacked, but git.exe was not found in it")

    async def install_llama(self) -> None:
        if not IS_WINDOWS:
            raise SetupError("On Linux or macOS, build llama.cpp or install llama-server and put it on PATH")
        variant = self.settings.get("llama_variant") or ("vulkan" if hardware.scan().gpus else "cpu")
        pattern = LLAMA_ASSETS.get(variant, LLAMA_ASSETS["cpu"])
        name, url = await latest_asset_url(self._http(), LLAMA_REPO, pattern)
        archive = await self._download("llama", url, self.paths.cache / name)
        await self._status("llama", "installing", f"Unpacking llama.cpp ({variant})")
        target = self.paths.bin / "llama"
        if target.exists():
            await asyncio.to_thread(remove_tree, target)
        await asyncio.to_thread(safe_extract, archive, target)
        archive.unlink(missing_ok=True)
        if not llama_server_path(self.paths):
            raise SetupError("llama.cpp unpacked, but llama-server was not found in it")

    async def install_venv(self) -> None:
        python = system_python()
        if not python:
            raise SetupError("No Python 3 found to build data/venv. Install Python 3.11+ and run Repair again.")
        await self._status("venv", "installing", "Creating data/venv")
        venv = self.paths.data / "venv"
        proc = await asyncio.create_subprocess_exec(
            *python, "-m", "venv", str(venv), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0,
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0 or not venv_python(self.paths).is_file():
            raise SetupError(f"Creating the venv failed: {out.decode(errors='replace')[-400:]}")

    async def install_model(self) -> None:
        url = self.settings.get("llm_url") or self.llm_default or DEFAULT_LLM_URL
        sha = (self.settings.get("llm_sha256") or "").strip() or await huggingface_sha256(self._http(), url)
        dest = model_file(self.paths, url)
        await self._download("model", url, dest, sha=sha)
        from core import gguf

        try:
            info = await asyncio.to_thread(gguf.read_info, dest)
        except gguf.GgufError as exc:
            dest.unlink(missing_ok=True)
            raise SetupError(f"The downloaded file is not a usable model: {exc}") from exc
        await self._status("model", "ok", f"Sutra AI Core is ready ({dest.name}, {info.block_count} layers)", sha256=sha)

    async def install_voice(self) -> None:
        from core import voice

        if IS_WINDOWS and not whisper_path(self.paths):
            name, url = await latest_asset_url(self._http(), WHISPER_REPO, WHISPER_ASSET)
            archive = await self._download("voice", url, self.paths.cache / name)
            await self._status("voice", "installing", "Unpacking whisper.cpp")
            target = self.paths.bin / "whisper"
            if target.exists():
                await asyncio.to_thread(remove_tree, target)
            await asyncio.to_thread(safe_extract, archive, target)
            archive.unlink(missing_ok=True)
        elif not IS_WINDOWS and not whisper_path(self.paths):
            raise SetupError("On Linux or macOS, build whisper.cpp and copy whisper-cli into data/bin/whisper")
        choice = whisper_choice(self.settings, self.profile_model)
        url = voice.model_url(choice)
        dest = self.paths.models / "whisper" / voice.VOICE_MODELS[choice]["file"]
        if not dest.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            sha = await huggingface_sha256(self._http(), url)
            await self._download("voice", url, dest, sha=sha)

    def _http(self) -> httpx.AsyncClient:
        if self.client is None:
            self.client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, read=60.0))
        return self.client

    async def run(self, ids: list[str]) -> dict[str, str]:
        """Install the given requirement ids in order; returns id -> ok|error message."""
        handlers = {
            "vcredist": self.install_vcredist, "webview2": self.install_webview2, "git": self.install_git,
            "venv": self.install_venv, "llama": self.install_llama, "model": self.install_model,
            "voice": self.install_voice,
        }
        results: dict[str, str] = {}
        try:
            for req_id in ids:
                handler = handlers.get(req_id)
                if handler is None:
                    continue
                if self.cancel.is_set():
                    results[req_id] = "cancelled"
                    continue
                await self._status(req_id, "starting", "Starting")
                try:
                    await handler()
                    results[req_id] = "ok"
                    await self._status(req_id, "ok", "Done")
                except downloader.DownloadCancelled:
                    results[req_id] = "cancelled"
                    await self._status(req_id, "cancelled", "Paused. The download resumes next time.")
                except (SetupError, downloader.DownloadError, OSError, httpx.HTTPError, zipfile.BadZipFile) as exc:
                    log.warning("setup step %s failed: %s", req_id, exc)
                    results[req_id] = str(exc)
                    await self._status(req_id, "error", str(exc))
        finally:
            if self._own_client and self.client is not None:
                await self.client.aclose()
                self.client = None
        return results
