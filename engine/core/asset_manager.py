"""Asset manager: downloads the offline voice and model files the Setup Wizard offers.

Every file lands under the data folder (%LOCALAPPDATA%\\Sutra on Windows):

    bin\\whisper\\whisper-cli.exe          whisper.cpp release zip (speech to text)
    models\\whisper\\ggml-base-q5_1.bin     57 MB, Lite profile
    models\\whisper\\ggml-small-q5_1.bin    181 MB, Balanced and Performance
    bin\\piper\\piper.exe                   Piper release zip (text to speech, started on demand)
    models\\piper\\hi_IN-pratham-medium.onnx (+ .onnx.json)   default Hindi voice
    models\\piper\\en_US-ryan-medium.onnx    (+ .onnx.json)   default English voice
    models\\piper\\hi_IN-rohan-medium / hi_IN-priyamvada-medium   optional extra voices
    models\\sutra-ai-<quant>.gguf           Sutra AI Core: Q3_K_M (Lite), Q4_K_M (Balanced), Q4/Q5 (Performance)

Downloads resume from <file>.part with an HTTP Range request (core/downloader.py) and
are checked against the SHA-256 that Hugging Face publishes for each LFS file before
they are moved into place. GitHub release zips are checked by size and unpacked with
zip-slip protection. "Skip Local LLM (Use Cloud Guider AI Only)" removes the Sutra AI Core
download from the plan; the voice assets do not depend on it.

While Piper or its voices are still downloading, voice replies use Windows' built-in
WinRT voice (core/voice_output.py), so the app speaks from the first minute.
"""
from __future__ import annotations

import asyncio
import logging
import os
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from core import bootstrap, downloader
from core.config import Paths
from core.voice import VOICE_MODELS, model_url as whisper_url
from core.voice_output import VOICES, voice_files, voice_urls
from core.voice_input import FEATURE_FILES, JARVIS_FILE, feature_url, jarvis_path

log = logging.getLogger("engine.assets")

IS_WINDOWS = os.name == "nt"
EXE = ".exe" if IS_WINDOWS else ""
PIPER_REPO = "rhasspy/piper"
PIPER_ASSET = {True: r"^piper_windows_amd64\.zip$", False: r"^piper_linux_x86_64\.tar\.gz$"}

MODEL_FILES = bootstrap.BUILTIN_MODELS
QUALITY = {"Q3_K_M": "Lite", "Q4_K_M": "Balanced", "Q5_K_M": "High Quality"}

Emit = Callable[[dict[str, Any]], Awaitable[None]]


class AssetError(RuntimeError):
    pass


@dataclass
class Asset:
    id: str
    group: str                       # stt | tts | voice | wake | llm
    label: str
    size_mb: int
    files: list[tuple[str, Path]] = field(default_factory=list)    # (url, dest) for plain files
    release: tuple[str, str] | None = None                        # (repo, asset regex) for zips
    target: Path | None = None                                    # unpack folder for releases
    probe: Callable[[], bool] | None = None                       # installed?
    required: bool = True
    removable: bool = False
    note: str = ""

    def installed(self) -> bool:
        if self.probe is not None:
            return self.probe()
        return all(dest.is_file() for _url, dest in self.files)

    def partial_mb(self) -> int:
        total = 0
        for _url, dest in self.files:
            part = dest.with_name(dest.name + ".part")
            if part.exists():
                total += part.stat().st_size
        return total // (1024 * 1024)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "group": self.group, "label": self.label, "size_mb": self.size_mb,
                "installed": self.installed(), "required": self.required, "removable": self.removable,
                "partial_mb": self.partial_mb(), "note": self.note}


def piper_path(paths: Paths) -> Path | None:
    for folder in (paths.bin / "piper", bootstrap.app_bin() / "piper"):
        found = bootstrap.find_in(folder, f"piper{EXE}")
        if found:
            return found
    return None


def piper_voices_dir(paths: Paths) -> Path:
    return paths.models / "piper"


def default_model_url(quant: str) -> str:
    """The built-in Sutra AI Core download for a quant (used when no manifest is configured)."""
    return MODEL_FILES.get(quant, MODEL_FILES["Q4_K_M"])[0]


def model_label(quant: str) -> str:
    return f"Sutra AI ({QUALITY.get(quant, 'Balanced')})"


def safe_extract_tar(archive: Path, dest: Path) -> None:
    """Unpacks a .tar.gz, refusing entries or links that would land outside dest."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            target = (dest / member.name).resolve()
            if target != root and root not in target.parents:
                raise AssetError(f"Refusing unsafe path in archive: {member.name}")
            if member.issym() or member.islnk():
                link = (target.parent / member.linkname).resolve() if member.issym() else (dest / member.linkname).resolve()
                if root not in link.parents:
                    raise AssetError(f"Refusing unsafe link in archive: {member.name}")
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, filter="data")
        else:
            tf.extractall(dest)


class AssetManager:
    def __init__(self, paths: Paths, settings: Callable[[], dict[str, Any]], profile: Callable[[], Any],
                 emit: Emit | None = None, client: httpx.AsyncClient | None = None):
        self.paths = paths
        self._settings = settings
        self._profile = profile
        self.emit = emit
        self.client = client
        self.cancel = asyncio.Event()
        self.running: str | None = None

    # -- catalog ------------------------------------------------------------

    def whisper_choice(self) -> str:
        return bootstrap.whisper_choice(self._settings(), self._profile().whisper_model)

    def llm_quant(self) -> str:
        return self._profile().quant

    def catalog(self) -> list[Asset]:
        s = self._settings()
        prof = self._profile()
        voices_dir = piper_voices_dir(self.paths)
        selected = {s.get("voice_hi") or "hi_IN-pratham-medium", s.get("voice_en") or "en_US-ryan-medium"}
        out: list[Asset] = []

        out.append(Asset("whisper-cli", "stt", "Speech to text engine (whisper.cpp)", 4,
                         release=(bootstrap.WHISPER_REPO, bootstrap.WHISPER_ASSET.pattern),
                         target=self.paths.bin / "whisper", probe=lambda: bootstrap.whisper_path(self.paths) is not None,
                         note="" if IS_WINDOWS else "On Linux, build whisper.cpp and put whisper-cli in data/bin/whisper"))
        wm = self.whisper_choice()
        out.append(Asset("whisper-model", "stt", f"Voice model {VOICE_MODELS[wm]['label']}", VOICE_MODELS[wm]["size_mb"],
                         files=[(whisper_url(wm), self.paths.models / "whisper" / VOICE_MODELS[wm]["file"])],
                         note=f"Picked for the {prof.name} profile" if (s.get("voice_model") or "auto") == "auto" else ""))

        out.append(Asset("piper", "tts", "Voice replies engine (Piper)", 22,
                         release=(PIPER_REPO, PIPER_ASSET[IS_WINDOWS]), target=self.paths.bin / "piper",
                         probe=lambda: piper_path(self.paths) is not None, required=False,
                         note="Until it is ready, replies use the Windows voice"))
        for name, meta in VOICES.items():
            onnx_url, cfg_url = voice_urls(name)
            onnx, cfg = voice_files(name)
            default = meta["default"]
            out.append(Asset(f"voice:{name}", "voice", meta["label"], meta["size_mb"],
                             files=[(onnx_url, voices_dir / onnx), (cfg_url, voices_dir / cfg)],
                             required=False, removable=not default and name not in selected,
                             note="Default voice" if default else "Extra voice"))

        wake_dir = self.paths.models / "wakeword"
        out.append(Asset("wake-features", "wake", "Wake-word feature models (openWakeWord)", 3,
                         files=[(feature_url(name), wake_dir / name) for name in FEATURE_FILES],
                         required=False, note="Needed by hey_sutra.onnx and Hey Jarvis"))
        out.append(Asset("wake-jarvis", "wake", "Test wake word: Hey Jarvis", 2,
                         files=[(feature_url(JARVIS_FILE[0]), wake_dir / JARVIS_FILE[0])],
                         probe=lambda: jarvis_path(wake_dir) is not None, required=False, removable=True, note="Try the wake word before hey_sutra.onnx exists"))

        if not s.get("skip_local_llm"):
            quant = self.llm_quant()
            url = s.get("llm_url") or default_model_url(quant)
            builtin = bootstrap.builtin_quant(url)
            size = MODEL_FILES[builtin][1] if builtin else 0
            out.append(Asset("llm", "llm", f"Sutra AI Core, {model_label(builtin)}" if builtin else "Sutra AI Core (custom)",
                             size, files=[(url, bootstrap.model_file(self.paths, url))],
                             note=f"Matched to the {prof.name} profile"))
        return out

    def plan(self) -> dict[str, Any]:
        items = [a.to_dict() for a in self.catalog()]
        wake_on = bool(self._settings().get("wake_word"))
        default_ids = [a["id"] for a in items if not a["installed"]
                       and (a["group"] != "voice" or VOICES[a["id"].split(":", 1)[1]]["default"])
                       and (a["group"] != "wake" or (wake_on and a["id"] == "wake-features"))]
        return {"assets": items, "recommended": default_ids, "running": self.running,
                "skip_local_llm": bool(self._settings().get("skip_local_llm")),
                "download_mb": sum(a["size_mb"] - a["partial_mb"] for a in items if a["id"] in default_ids)}

    # -- install / remove ---------------------------------------------------

    async def _status(self, asset_id: str, status: str, message: str, **extra: Any) -> None:
        if self.emit:
            await self.emit({"type": "assets.progress", "id": asset_id, "status": status, "message": message, **extra})

    def _http(self) -> httpx.AsyncClient:
        if self.client is None:
            self.client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, read=60.0))
        return self.client

    async def _fetch(self, asset_id: str, url: str, dest: Path) -> None:
        known = {**FEATURE_FILES, JARVIS_FILE[0]: JARVIS_FILE[1]}
        if dest.name in known and url.startswith("https://github.com/"):
            sha: str | None = known[dest.name]
        else:
            sha = await bootstrap.huggingface_sha256(self._http(), url) if url.endswith((".bin", ".gguf", ".onnx")) else None

        async def on_progress(p: downloader.Progress) -> None:
            await self._status(asset_id, "downloading", f"Downloading {dest.name}", download=p.to_dict())

        await downloader.download(url, dest, download_id=asset_id, expected_sha256=sha, on_progress=on_progress,
                                  cancel=self.cancel, client=self._http())

    async def _install_release(self, asset: Asset) -> None:
        import re

        repo, pattern = asset.release  # type: ignore[misc]
        if asset.id == "whisper-cli" and not IS_WINDOWS:
            raise AssetError(asset.note)
        name, url = await bootstrap.latest_asset_url(self._http(), repo, re.compile(pattern))
        archive = self.paths.cache / name
        await self._fetch(asset.id, url, archive)
        await self._status(asset.id, "installing", f"Unpacking {name}")
        target = asset.target
        assert target is not None
        if name.endswith(".zip"):
            await asyncio.to_thread(bootstrap.safe_extract, archive, target)
        else:
            await asyncio.to_thread(safe_extract_tar, archive, target)
        archive.unlink(missing_ok=True)
        if not IS_WINDOWS:
            for exe in target.rglob("piper"):
                if exe.is_file():
                    exe.chmod(exe.stat().st_mode | 0o111)
        if not asset.installed():
            raise AssetError(f"{name} unpacked, but the program was not found in it")

    async def install_one(self, asset: Asset) -> None:
        if asset.installed():
            return
        if asset.release:
            await self._install_release(asset)
            return
        for url, dest in asset.files:
            if not dest.is_file():
                await self._fetch(asset.id, url, dest)
        if asset.group == "llm":
            from core import gguf

            dest = asset.files[0][1]
            try:
                await asyncio.to_thread(gguf.read_info, dest)
            except gguf.GgufError as exc:
                dest.unlink(missing_ok=True)
                raise AssetError(f"The downloaded file is not a usable model: {exc}") from exc

    async def install(self, ids: list[str] | None = None) -> dict[str, str]:
        if self.running:
            raise AssetError("A download is already running")
        catalog = {a.id: a for a in self.catalog()}
        ids = ids or self.plan()["recommended"]
        unknown = [i for i in ids if i not in catalog]
        if unknown:
            raise AssetError(f"Unknown asset: {', '.join(unknown)}")
        self.cancel.clear()
        results: dict[str, str] = {}
        try:
            for asset_id in ids:
                self.running = asset_id
                if self.cancel.is_set():
                    results[asset_id] = "cancelled"
                    continue
                await self._status(asset_id, "starting", "Starting")
                try:
                    await self.install_one(catalog[asset_id])
                    results[asset_id] = "ok"
                    await self._status(asset_id, "ok", "Ready")
                except downloader.DownloadCancelled:
                    results[asset_id] = "cancelled"
                    await self._status(asset_id, "cancelled", "Paused. The download resumes next time.")
                except (AssetError, bootstrap.SetupError, downloader.DownloadError, OSError, httpx.HTTPError,
                        zipfile.BadZipFile, tarfile.TarError) as exc:
                    log.warning("asset %s failed: %s", asset_id, exc)
                    results[asset_id] = str(exc)
                    await self._status(asset_id, "error", str(exc))
        finally:
            self.running = None
            if self.client is not None:
                await self.client.aclose()
                self.client = None
        return results

    def remove_voice(self, asset_id: str) -> dict[str, Any]:
        """Removes an extra Piper voice (Rohan, Priyamvada). Default and selected voices stay."""
        asset = next((a for a in self.catalog() if a.id == asset_id), None)
        if asset is None or asset.group not in ("voice", "wake"):
            raise AssetError("Only Piper voices and the test wake word can be removed here")
        if not asset.removable:
            raise AssetError("This voice is a default or the one in use. Pick another voice first.")
        freed = 0
        folder = (piper_voices_dir(self.paths) if asset.group == "voice" else self.paths.models / "wakeword").resolve()
        for _url, dest in asset.files:
            for f in (dest, dest.with_name(dest.name + ".part")):
                if f.is_file() and f.resolve().parent == folder:
                    freed += f.stat().st_size
                    f.unlink()
        return {"id": asset_id, "removed": True, "freed_mb": round(freed / (1024 * 1024), 1)}
