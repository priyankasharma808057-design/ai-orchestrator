"""Push-to-talk voice input with whisper.cpp, fully offline.

The quick bar records audio in the webview, resamples it to 16 kHz mono 16-bit PCM WAV
and posts it here. whisper.cpp (whisper-cli) turns it into text on this computer; no
audio leaves the machine. The binary and a ggml model are installed by Setup into the
data folder (bin/whisper, models/whisper); a portable build can also ship them in the
app folder's bin/whisper.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("engine.voice")

IS_WINDOWS = os.name == "nt"
EXE = ".exe" if IS_WINDOWS else ""
WHISPER_REPO = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"
VOICE_MODELS = {
    # Multilingual models: they understand English, Hindi and ~95 other languages.
    "tiny": {"file": "ggml-tiny.bin", "size_mb": 75, "label": "Tiny (75 MB, fastest)"},
    "base": {"file": "ggml-base.bin", "size_mb": 142, "label": "Base (142 MB, good default)"},
    "small": {"file": "ggml-small.bin", "size_mb": 466, "label": "Small (466 MB, most accurate)"},
}
MAX_WAV_BYTES = 4 * 1024 * 1024           # about two minutes of 16 kHz mono speech
MAX_SECONDS = 120


class VoiceError(RuntimeError):
    pass


def model_url(name: str) -> str:
    return WHISPER_REPO + VOICE_MODELS.get(name, VOICE_MODELS["base"])["file"]


def check_wav(data: bytes) -> float:
    """Validates a 16 kHz mono 16-bit PCM WAV and returns its length in seconds."""
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise VoiceError("The recording is not a WAV file")
    if len(data) > MAX_WAV_BYTES:
        raise VoiceError("The recording is too long. Keep voice input under two minutes.")
    pos = 12
    fmt = None
    data_len = None
    while pos + 8 <= len(data):
        chunk, size = data[pos:pos + 4], struct.unpack("<I", data[pos + 4:pos + 8])[0]
        body = data[pos + 8:pos + 8 + size]
        if chunk == b"fmt " and len(body) >= 16:
            fmt = struct.unpack("<HHIIHH", body[:16])
        elif chunk == b"data":
            data_len = min(size, len(data) - pos - 8)
            break
        pos += 8 + size + (size & 1)
    if fmt is None or data_len is None:
        raise VoiceError("The WAV file is missing its format or data")
    audio_format, channels, rate, _byte_rate, _align, bits = fmt
    if audio_format != 1 or channels != 1 or rate != 16000 or bits != 16:
        raise VoiceError("Voice input must be 16 kHz mono 16-bit PCM")
    seconds = data_len / (rate * 2)
    if seconds > MAX_SECONDS:
        raise VoiceError("The recording is too long. Keep voice input under two minutes.")
    return seconds


_TIMESTAMP = re.compile(r"^\s*\[\d\d:\d\d[:.\d]*\s*-->\s*\d\d:\d\d[:.\d]*\]\s*")
_NOISE = re.compile(r"^\s*[\[(](?:BLANK_AUDIO|MUSIC|NOISE|SILENCE|inaudible|music|silence)[\])]\s*$", re.I)


def clean_transcript(stdout: str) -> str:
    lines = []
    for raw in stdout.splitlines():
        line = _TIMESTAMP.sub("", raw).strip()
        if line and not _NOISE.match(line):
            lines.append(line)
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


class Voice:
    def __init__(self, *, binary: Callable[[], Path | None], models_dir: Path, scratch: Path,
                 settings: Callable[[], dict[str, Any]], threads: int | None = None):
        self.binary = binary
        self.models_dir = models_dir
        self.scratch = scratch
        self._settings = settings
        self.threads = threads or max(1, min(8, (os.cpu_count() or 4) - 1))
        self._lock = asyncio.Lock()

    def model(self) -> Path:
        name = self._settings().get("voice_model") or "base"
        return self.models_dir / VOICE_MODELS.get(name, VOICE_MODELS["base"])["file"]

    def status(self) -> dict[str, Any]:
        binary, model = self.binary(), self.model()
        reason = None
        if binary is None:
            reason = "whisper.cpp is not installed. Open Settings, Setup and install Voice input."
        elif not model.is_file():
            reason = f"The voice model {model.name} is not downloaded yet. Open Setup and install Voice input."
        return {"ready": reason is None, "binary": str(binary) if binary else None, "model": model.name,
                "model_present": model.is_file(), "language": self._settings().get("voice_language") or "auto",
                "reason": reason}

    async def transcribe(self, wav: bytes, *, language: str | None = None) -> dict[str, Any]:
        seconds = check_wav(wav)
        state = self.status()
        if not state["ready"]:
            raise VoiceError(state["reason"])
        lang = language or state["language"] or "auto"
        if not re.fullmatch(r"auto|[a-z]{2,3}", lang):
            raise VoiceError("language must be auto or a language code such as en or hi")
        self.scratch.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="voice-", suffix=".wav", dir=self.scratch)
        path = Path(name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(wav)
            args = [state["binary"], "-m", str(self.model()), "-f", str(path), "-l", lang,
                    "-t", str(self.threads), "-nt", "-np"]
            started = time.monotonic()
            async with self._lock:   # one transcription at a time keeps RAM use small
                proc = await asyncio.create_subprocess_exec(
                    *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0,
                )
                try:
                    out, err = await asyncio.wait_for(proc.communicate(), timeout=max(60.0, seconds * 6))
                except asyncio.TimeoutError as exc:
                    proc.kill()
                    await proc.wait()
                    raise VoiceError("whisper.cpp took too long on this recording") from exc
            if proc.returncode != 0:
                tail = err.decode(errors="replace").strip().splitlines()[-3:]
                raise VoiceError("whisper.cpp could not read the recording: " + " ".join(tail)[:300])
            text = clean_transcript(out.decode("utf-8", errors="replace"))
            return {"text": text, "seconds": round(seconds, 2), "language": lang,
                    "ms": int((time.monotonic() - started) * 1000)}
        finally:
            path.unlink(missing_ok=True)
