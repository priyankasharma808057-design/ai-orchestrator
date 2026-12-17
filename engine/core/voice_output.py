"""Voice replies: Sutra speaks the short spoken_brief of a result, offline.

Pipeline (all on this PC):

    spoken_brief
      -> normalize()            strip markdown, links, emoji; "Rs 4,250" -> "4250 rupaye"
      -> hinglish()             romanized Hindi words -> Devanagari, so the Hindi voice says them right
      -> segments()             long runs of English go to the English voice, the rest to the Hindi one
      -> plan()                 phrases split at . ? ! , ;  with 130 ms (comma) / 350 ms (sentence) pauses,
                                a soft inhale every 2-3 sentences, length_scale 0.96-1.04 and +-1.5 dB
                                per sentence, and a -2 dB taper over the last phrase
      -> Piper (piper.exe, started on demand, one process per voice and pace, killed after the reply)
         or WinRT SpeechSynthesizer (en-IN) on the Lite profile and while Piper is still downloading
      -> render()               one 16-bit mono WAV in the cache folder
      -> the shell plays it with native audio, ducking other apps, and stops it the instant the
         user speaks or presses Esc (barge-in).

Voice Reply Mode (Settings > Voice & Controls):
    auto     speak the brief when the request came by voice, chimes only when it was typed (default)
    always   always speak the brief
    chimes   never speak; the success / blocked chimes still play

This supersedes the first specification's "Strictly No TTS Voice Output": the newer
voice specification asks for Voice Reply Mode with Chimes Only as one choice, so
TTS exists but can be switched off completely.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import random
import re
import struct
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

log = logging.getLogger("engine.voice_output")

IS_WINDOWS = os.name == "nt"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0
BELOW_NORMAL = 0x00004000

PIPER_VOICES_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
VOICES: dict[str, dict[str, Any]] = {
    "hi_IN-pratham-medium": {"lang": "hi", "label": "Pratham (Hindi, male)", "path": "hi/hi_IN/pratham/medium/",
                             "size_mb": 61, "default": True},
    "en_US-ryan-medium": {"lang": "en", "label": "Ryan (English, male)", "path": "en/en_US/ryan/medium/",
                          "size_mb": 61, "default": True},
    "hi_IN-rohan-medium": {"lang": "hi", "label": "Rohan (Hindi, male)", "path": "hi/hi_IN/rohan/medium/",
                           "size_mb": 61, "default": False},
    "hi_IN-priyamvada-medium": {"lang": "hi", "label": "Priyamvada (Hindi, female)",
                                "path": "hi/hi_IN/priyamvada/medium/", "size_mb": 61, "default": False},
}
DEFAULT_VOICES = {"hi": "hi_IN-pratham-medium", "en": "en_US-ryan-medium"}
REPLY_MODES = ("auto", "always", "chimes")

COMMA_PAUSE_MS = 130
SENTENCE_PAUSE_MS = 350
BREATH_EVERY = (2, 3)
LENGTH_SCALE = (0.96, 1.04)
GAIN_DB = 1.5
TAPER_DB = -2.0
MAX_CHARS = 600            # a spoken brief is two or three sentences; anything longer is cut
ENGLISH_RUN = 4            # this many English words in a row get the English voice


def voice_files(name: str) -> tuple[str, str]:
    return f"{name}.onnx", f"{name}.onnx.json"


def voice_urls(name: str) -> tuple[str, str]:
    base = PIPER_VOICES_URL + VOICES[name]["path"]
    onnx, cfg = voice_files(name)
    return base + onnx, base + cfg


# ---------------------------------------------------------------------------
# Text: normalize, Hinglish, segments
# ---------------------------------------------------------------------------

_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍]")
_URL = re.compile(r"https?://\S+|www\.\S+")
_MD = re.compile(r"[*_`#>|~]+")
_MONEY = re.compile(r"(?:₹|\bRs\.?|\bINR)\s*([\d,]+(?:\.\d+)?)", re.I)
_DOLLAR = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{2,3}\b)")

# Frequent romanized Hindi words. The Hindi Piper voice phonemizes Devanagari; given Latin
# letters it falls back to English rules and "kya" comes out as "kee-ya". Proper nouns and
# English loanwords (mail, meeting, WhatsApp) stay Latin and are read the Indian-English way.
HINGLISH: dict[str, str] = {
    "aap": "आप", "aapka": "आपका", "aapke": "आपके", "aapki": "आपकी", "aapko": "आपको", "main": "मैं",
    "mai": "मैं", "mera": "मेरा", "meri": "मेरी", "mere": "मेरे", "mujhe": "मुझे", "hum": "हम", "humne": "हमने",
    "tum": "तुम", "yeh": "यह", "ye": "ये", "woh": "वह", "wo": "वो", "is": "इस", "us": "उस", "isme": "इसमें",
    "hai": "है", "hain": "हैं", "tha": "था", "thi": "थी", "the": "थे", "ho": "हो", "hoga": "होगा", "hogi": "होगी",
    "gaya": "गया", "gayi": "गई", "gaye": "गए", "kar": "कर", "karo": "करो", "kiya": "किया", "kiye": "किए",
    "karna": "करना", "karke": "करके", "raha": "रहा", "rahi": "रही", "rahe": "रहे", "diya": "दिया", "di": "दी",
    "do": "दो", "de": "दे", "dena": "देना", "lo": "लो", "liya": "लिया", "le": "ले", "bhej": "भेज",
    "bheja": "भेजा", "bhejo": "भेजो", "dekho": "देखो", "dekha": "देखा", "sakta": "सकता", "sakti": "सकती",
    "sakte": "सकते", "chahiye": "चाहिए", "kya": "क्या", "kaun": "कौन", "kab": "कब", "kahan": "कहाँ",
    "kaise": "कैसे", "kyun": "क्यों", "kitna": "कितना", "kitne": "कितने", "aur": "और", "ya": "या",
    "lekin": "लेकिन", "par": "पर", "pe": "पे", "mein": "में", "me": "में", "se": "से", "ko": "को", "ka": "का",
    "ki": "की", "ke": "के", "ne": "ने", "tak": "तक", "bhi": "भी", "hi": "ही", "nahi": "नहीं", "nahin": "नहीं",
    "na": "ना", "haan": "हाँ", "ji": "जी", "theek": "ठीक", "thik": "ठीक", "accha": "अच्छा", "acha": "अच्छा",
    "sab": "सब", "kuch": "कुछ", "koi": "कोई", "ek": "एक", "teen": "तीन", "chaar": "चार",
    "paanch": "पाँच", "naya": "नया", "naye": "नए", "nayi": "नई", "purana": "पुराना", "aaj": "आज", "kal": "कल",
    "abhi": "अभी", "baad": "बाद", "pehle": "पहले", "baje": "बजे", "din": "दिन", "raat": "रात", "subah": "सुबह",
    "shaam": "शाम", "hafte": "हफ़्ते", "wala": "वाला", "wali": "वाली", "wale": "वाले", "zaroori": "ज़रूरी",
    "jaruri": "ज़रूरी", "khatam": "ख़त्म", "shuru": "शुरू", "pura": "पूरा", "poora": "पूरा", "bas": "बस",
    "thoda": "थोड़ा", "bahut": "बहुत", "zyada": "ज़्यादा", "kam": "कम", "liye": "लिए", "saath": "साथ",
    "baat": "बात", "jawab": "जवाब", "sawal": "सवाल", "dhanyavaad": "धन्यवाद", "shukriya": "शुक्रिया",
    "rupaye": "रुपये", "rupay": "रुपये", "bataiye": "बताइए", "batao": "बताओ", "bata": "बता", "sun": "सुन",
    "suno": "सुनो", "mil": "मिल", "mila": "मिला", "mili": "मिली", "mile": "मिले", "aaya": "आया", "aayi": "आई",
    "aaye": "आए", "jaana": "जाना", "jao": "जाओ", "chalo": "चलो", "ruko": "रुको", "phir": "फिर", "fir": "फिर",
    "dobara": "दोबारा", "sirf": "सिर्फ़", "lagta": "लगता", "lagti": "लगती", "matlab": "मतलब",
}
# Two-letter English words that are also common Hindi words: only read them as Hindi
# when the sentence around them is clearly Hindi.
_AMBIGUOUS = {"is", "us", "me", "do", "the", "hi", "par", "main", "le", "ho", "na", "ye", "wo", "bas", "kal", "mil", "sun"}


def normalize(text: str) -> str:
    t = _URL.sub(" link ", text or "")
    t = _EMOJI.sub("", t)
    t = _MD.sub(" ", t)
    t = _MONEY.sub(lambda m: m.group(1).replace(",", "") + " rupaye", t)
    t = _DOLLAR.sub(lambda m: m.group(1).replace(",", "") + " dollars", t)
    t = _THOUSANDS.sub("", t)
    t = re.sub(r"(\d)\s*%", r"\1 percent", t)
    t = re.sub(r"\s*&\s*", " and ", t)
    t = re.sub(r"\.{2,}|…", ".", t)
    t = re.sub(r"\s*\n+\s*", ". ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:MAX_CHARS]


def _is_hindi_context(words: list[str]) -> bool:
    known = sum(1 for w in words if w.lower() in HINGLISH and w.lower() not in _AMBIGUOUS)
    return known >= 2 or bool(_DEVANAGARI.search(" ".join(words)))


def hinglish(text: str) -> str:
    """Rewrites romanized Hindi words in Devanagari, sentence by sentence."""
    out = []
    for sentence in re.split(r"(?<=[.?!।])\s+", text):
        words = sentence.split(" ")
        if not _is_hindi_context([re.sub(r"\W", "", w) for w in words]):
            out.append(sentence)
            continue
        fixed = []
        for word in words:
            m = re.fullmatch(r"([^\w]*)([A-Za-z]+)([^\w]*)", word)
            if m and m.group(2).lower() in HINGLISH:
                fixed.append(m.group(1) + HINGLISH[m.group(2).lower()] + m.group(3))
            else:
                fixed.append(word)
        out.append(" ".join(fixed))
    return " ".join(out)


def text_language(text: str) -> str:
    return "hi" if _DEVANAGARI.search(text) else "en"


def segments(text: str) -> list[tuple[str, str]]:
    """Splits a phrase into (lang, text). Runs of ENGLISH_RUN+ Latin words inside Hindi go to English."""
    if not _DEVANAGARI.search(text):
        return [("en", text)]
    words = text.split(" ")
    out: list[tuple[str, list[str]]] = []
    i = 0
    while i < len(words):
        j = i
        while j < len(words) and not _DEVANAGARI.search(words[j]) and re.search(r"[A-Za-z]", words[j]):
            j += 1
        if j - i >= ENGLISH_RUN:
            out.append(("en", words[i:j]))
            i = j
            continue
        k = max(j, i + 1)
        if out and out[-1][0] == "hi":
            out[-1][1].extend(words[i:k])
        else:
            out.append(("hi", words[i:k]))
        i = k
    return [(lang, " ".join(ws).strip()) for lang, ws in out if " ".join(ws).strip()]


# ---------------------------------------------------------------------------
# Prosody plan
# ---------------------------------------------------------------------------

@dataclass
class Piece:
    kind: str                       # speech | pause | breath
    text: str = ""
    lang: str = "en"
    length_scale: float = 1.0
    gain_db: float = 0.0
    ms: int = 0
    taper: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v not in ("", 0, 0.0, False) or k == "kind"}


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.?!।])\s+", text) if s.strip()]


def phrases(sentence: str) -> list[tuple[str, str]]:
    """(phrase, end) pairs; end is 'comma' or 'stop'. Commas inside numbers never split."""
    parts = re.split(r"(?<=[,;:])\s+", sentence)
    out = []
    for i, part in enumerate(parts):
        part = part.strip()
        if part:
            out.append((part, "stop" if i == len(parts) - 1 else "comma"))
    return out


def _round(x: float, step: float = 0.04) -> float:
    """Pace buckets keep the number of Piper processes small (one per voice and pace)."""
    return round(round(x / step) * step, 2)


def plan(text: str, *, seed: int | None = None) -> list[Piece]:
    clean = hinglish(normalize(text))
    if not clean:
        return []
    rng = random.Random(seed if seed is not None else int(hashlib.sha1(clean.encode()).hexdigest()[:8], 16))
    pieces: list[Piece] = []
    sents = sentences(clean)
    next_breath = rng.choice(BREATH_EVERY)
    for si, sent in enumerate(sents):
        if si and si == next_breath:
            pieces.append(Piece("breath", ms=rng.randint(180, 260)))
            next_breath = si + rng.choice(BREATH_EVERY)
        scale = _round(rng.uniform(*LENGTH_SCALE))
        gain = round(rng.uniform(-GAIN_DB, GAIN_DB), 2)
        phr = phrases(sent)
        for pi, (phrase, end) in enumerate(phr):
            last = si == len(sents) - 1 and pi == len(phr) - 1
            for lang, chunk in segments(phrase):
                pieces.append(Piece("speech", chunk, lang, scale, gain, taper=last))
            if not last:
                pieces.append(Piece("pause", ms=SENTENCE_PAUSE_MS if end == "stop" else COMMA_PAUSE_MS))
    # Only the very last speech chunk carries the taper.
    speech = [p for p in pieces if p.kind == "speech"]
    for p in speech[:-1]:
        p.taper = False
    return pieces


def should_speak(mode: str, via_voice: bool) -> bool:
    if mode == "always":
        return True
    if mode == "chimes":
        return False
    return via_voice


# ---------------------------------------------------------------------------
# Audio helpers (16-bit mono PCM as array of ints via struct; no numpy needed)
# ---------------------------------------------------------------------------

def read_wav(path: Path) -> tuple[list[int], int]:
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"{path.name} is not 16-bit PCM")
        rate, ch, frames = w.getframerate(), w.getnchannels(), w.readframes(w.getnframes())
    samples = list(struct.unpack(f"<{len(frames) // 2}h", frames))
    if ch == 2:
        samples = [(samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples) - 1, 2)]
    return samples, rate


def write_wav(path: Path, samples: list[int], rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def resample(samples: list[int], src: int, dst: int) -> list[int]:
    if src == dst or not samples:
        return samples
    n = max(1, int(len(samples) * dst / src))
    ratio = (len(samples) - 1) / max(1, n - 1)
    out = []
    for i in range(n):
        x = i * ratio
        j = int(x)
        f = x - j
        a = samples[j]
        b = samples[min(j + 1, len(samples) - 1)]
        out.append(int(a + (b - a) * f))
    return out


def trim_silence(samples: list[int], rate: int, threshold: int = 300) -> list[int]:
    """Cuts leading/trailing silence (keeping 15 ms) so the planned pauses are exact."""
    keep = int(rate * 0.015)
    start = next((i for i, s in enumerate(samples) if abs(s) > threshold), len(samples))
    end = next((i for i in range(len(samples) - 1, -1, -1) if abs(samples[i]) > threshold), -1)
    if end < start:
        return []
    return samples[max(0, start - keep):min(len(samples), end + keep + 1)]


def apply_gain(samples: list[int], db: float) -> list[int]:
    if not db:
        return samples
    g = 10 ** (db / 20)
    return [max(-32768, min(32767, int(s * g))) for s in samples]


def apply_taper(samples: list[int], end_db: float = TAPER_DB) -> list[int]:
    """Linear ramp from 0 dB to end_db across the piece: the reply settles instead of stopping."""
    n = len(samples)
    if n < 2:
        return samples
    return [max(-32768, min(32767, int(s * 10 ** ((end_db * i / (n - 1)) / 20)))) for i, s in enumerate(samples)]


def make_breath(ms: int, rate: int, seed: int = 7, level_db: float = -28.0) -> list[int]:
    """A soft inhale: band-limited noise with a rise-and-fall envelope at about -28 dBFS.
    Used when the bundled breath WAVs are missing."""
    rng = random.Random(seed)
    n = int(rate * ms / 1000)
    peak = 32767 * 10 ** (level_db / 20)
    out, lp, hp_prev, hp = [], 0.0, 0.0, 0.0
    for i in range(n):
        x = rng.uniform(-1, 1)
        lp += 0.18 * (x - lp)                  # low-pass: air, not hiss
        hp = 0.97 * (hp + lp - hp_prev)        # high-pass: no rumble
        hp_prev = lp
        t = i / max(1, n - 1)
        env = math.sin(math.pi * t ** 0.7) ** 2
        out.append(int(hp * 3.0 * peak * env))
    return out


def silence(ms: int, rate: int) -> list[int]:
    return [0] * int(rate * ms / 1000)


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------

class TtsError(RuntimeError):
    pass


class PiperBackend:
    """piper.exe, started only for the reply and stopped right after (no resident model)."""
    name = "piper"

    def __init__(self, binary: Callable[[], Path | None], voices_dir: Path):
        self.binary = binary
        self.voices_dir = voices_dir
        self.procs: set[asyncio.subprocess.Process] = set()
        self.stopped = False

    def voice_path(self, name: str) -> Path:
        return self.voices_dir / voice_files(name)[0]

    def has_voice(self, name: str) -> bool:
        onnx, cfg = voice_files(name)
        return (self.voices_dir / onnx).is_file() and (self.voices_dir / cfg).is_file()

    def ready(self, names: list[str]) -> bool:
        return self.binary() is not None and all(self.has_voice(n) for n in names)

    def sample_rate(self, name: str) -> int:
        try:
            cfg = json.loads((self.voices_dir / voice_files(name)[1]).read_text(encoding="utf-8"))
            return int(cfg.get("audio", {}).get("sample_rate") or 22050)
        except (OSError, ValueError):
            return 22050

    async def synth(self, voice: str, items: list[tuple[str, float]], out_dir: Path) -> list[Path]:
        """Synthesizes items [(text, length_scale)] with one process per pace; returns WAV paths in order."""
        binary = self.binary()
        if binary is None:
            raise TtsError("piper is not installed")
        self.stopped = False
        paths: list[Path | None] = [None] * len(items)
        by_scale: dict[float, list[int]] = {}
        for i, (_text, scale) in enumerate(items):
            by_scale.setdefault(scale, []).append(i)
        for scale, idxs in by_scale.items():
            lines = []
            for i in idxs:
                dest = out_dir / f"p{i:03d}.wav"
                paths[i] = dest
                lines.append(json.dumps({"text": items[i][0], "output_file": str(dest)}, ensure_ascii=False))
            args = [str(binary), "--model", str(self.voice_path(voice)), "--json-input",
                    "--length_scale", f"{scale:.2f}", "--sentence_silence", "0", "--quiet"]
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=str(Path(binary).parent),
                creationflags=(NO_WINDOW | BELOW_NORMAL) if IS_WINDOWS else 0,
            )
            self.procs.add(proc)
            try:
                _out, err = await asyncio.wait_for(
                    proc.communicate(("\n".join(lines) + "\n").encode("utf-8")), timeout=60)
            except asyncio.TimeoutError as exc:
                proc.kill()
                raise TtsError("piper took too long") from exc
            finally:
                self.procs.discard(proc)
            if self.stopped:
                raise TtsError("stopped")
            if proc.returncode != 0:
                raise TtsError("piper failed: " + err.decode(errors="replace").strip()[-300:])
        missing = [p for p in paths if p is None or not p.is_file()]
        if missing:
            raise TtsError("piper did not write all phrases")
        return [p for p in paths if p is not None]

    def cancel(self) -> None:
        if self.procs:
            self.stopped = True
        for proc in list(self.procs):
            if proc.returncode is None:
                proc.kill()


WINRT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
$synth = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
$want = $env:SUTRA_TTS_LANG
$voice = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices | Where-Object { $_.Language -eq $want } | Select-Object -First 1
if (-not $voice) { $voice = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices | Where-Object { $_.Language -like 'en-*' } | Select-Object -First 1 }
if ($voice) { $synth.Voice = $voice }
$op = $synth.SynthesizeSsmlToStreamAsync($env:SUTRA_TTS_SSML)
$task = $asTask.MakeGenericMethod([Windows.Media.SpeechSynthesis.SpeechSynthesisStream]).Invoke($null, @($op))
$task.Wait()
$stream = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($task.Result)
$file = [System.IO.File]::Create($env:SUTRA_TTS_OUT)
$stream.CopyTo($file)
$file.Close()
"""


def ssml(pieces: list[Piece], lang: str = "en-IN") -> str:
    """The same plan as SSML for WinRT: breaks for pauses, prosody for pace and volume."""
    from xml.sax.saxutils import escape

    body = []
    for p in pieces:
        if p.kind == "pause":
            body.append(f'<break time="{p.ms}ms"/>')
        elif p.kind == "breath":
            body.append(f'<break time="{p.ms}ms"/>')
        else:
            rate = f"{(1 / p.length_scale - 1) * 100:+.0f}%"
            vol = f"{p.gain_db + (TAPER_DB if p.taper else 0):+.1f}dB"
            body.append(f'<prosody rate="{rate}" volume="{vol}">{escape(p.text)}</prosody>')
    return (f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="{lang}">'
            + "".join(body) + "</speak>")


class WinRtBackend:
    """Windows' built-in SpeechSynthesizer (en-IN Heera/Ravi where installed). No download, low RAM."""
    name = "winrt"

    def __init__(self):
        self.proc: asyncio.subprocess.Process | None = None

    def ready(self) -> bool:
        return IS_WINDOWS

    async def synth_ssml(self, text: str, dest: Path, lang: str = "en-IN") -> Path:
        if not IS_WINDOWS:
            raise TtsError("WinRT speech is only on Windows")
        env = dict(os.environ, SUTRA_TTS_SSML=text, SUTRA_TTS_OUT=str(dest), SUTRA_TTS_LANG=lang)
        self.proc = await asyncio.create_subprocess_exec(
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", WINRT_SCRIPT,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env, creationflags=NO_WINDOW,
        )
        try:
            _out, err = await asyncio.wait_for(self.proc.communicate(), timeout=40)
        finally:
            proc, self.proc = self.proc, None
        if proc.returncode != 0 or not dest.is_file():
            raise TtsError("Windows speech failed: " + err.decode(errors="replace").strip()[-300:])
        return dest

    def cancel(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            self.proc.kill()


# ---------------------------------------------------------------------------
# Voice output
# ---------------------------------------------------------------------------

def _remove_scratch(folder: Path) -> None:
    """Empties our own temp folder (two levels: voice/phrase.wav) file by file."""
    for root, dirs, files in os.walk(folder, topdown=False):
        for name in files:
            Path(root, name).unlink(missing_ok=True)
        for name in dirs:
            Path(root, name).rmdir()
    folder.rmdir()


Emit = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class Reply:
    id: str
    mode: str
    spoken: bool
    chime: str | None
    backend: str | None = None
    wav: str | None = None
    ms: int = 0
    pieces: list[dict[str, Any]] = field(default_factory=list)
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class VoiceOutput:
    def __init__(self, *, piper: PiperBackend, scratch: Path, settings: Callable[[], dict[str, Any]],
                 breath_dir: Path | None = None, winrt: WinRtBackend | None = None,
                 profile: Callable[[], str] | None = None, emit: Emit | None = None):
        self.piper = piper
        self.winrt = winrt or WinRtBackend()
        self.scratch = scratch
        self._settings = settings
        self.breath_dir = breath_dir
        self.profile = profile or (lambda: "balanced")
        self.emit = emit
        self._lock = asyncio.Lock()
        self._current: asyncio.Task | None = None

    def mode(self) -> str:
        m = self._settings().get("voice_reply_mode") or "auto"
        return m if m in REPLY_MODES else "auto"

    def voices(self) -> dict[str, str]:
        s = self._settings()
        hi = s.get("voice_hi") or DEFAULT_VOICES["hi"]
        en = s.get("voice_en") or DEFAULT_VOICES["en"]
        return {"hi": hi if hi in VOICES else DEFAULT_VOICES["hi"], "en": en if en in VOICES else DEFAULT_VOICES["en"]}

    def backend(self, langs: set[str]) -> str | None:
        """piper when installed (and not Lite); WinRT on Lite or while Piper downloads; else None."""
        needed = [self.voices()[lang] for lang in langs] or list(self.voices().values())
        piper_ok = self.piper.ready(needed)
        if piper_ok and self.profile() != "lite":
            return "piper"
        if self.winrt.ready():
            return "winrt"
        return "piper" if piper_ok else None

    def status(self) -> dict[str, Any]:
        voices = {name: {**meta, "installed": self.piper.has_voice(name)} for name, meta in VOICES.items()}
        return {"mode": self.mode(), "piper": str(self.piper.binary()) if self.piper.binary() else None,
                "backend": self.backend({"hi", "en"}), "voices": voices, "selected": self.voices(),
                "profile": self.profile()}

    def breaths(self, rate: int) -> list[list[int]]:
        out = []
        if self.breath_dir and self.breath_dir.is_dir():
            for path in sorted(self.breath_dir.glob("inhale*.wav")):
                try:
                    samples, src = read_wav(path)
                    out.append(resample(samples, src, rate))
                except (OSError, ValueError, wave.Error):
                    continue
        return out

    def speech_rate(self) -> float:
        """Settings, Voice & Speech: 0.75 (slower) to 1.5 (faster); applied to Piper and the Windows voice."""
        try:
            return max(0.75, min(1.5, float(self._settings().get("speech_rate") or 1.0)))
        except (TypeError, ValueError):
            return 1.0

    async def speak(self, text: str, *, via_voice: bool = False, outcome: str = "success",
                    reply_id: str | None = None) -> Reply:
        """Plans, synthesizes and renders the reply; the shell plays the WAV (and the chime)."""
        rid = reply_id or hashlib.sha1(f"{time.time()}{text}".encode()).hexdigest()[:10]
        chime = "success" if outcome == "success" else "blocked" if outcome == "blocked" else None
        mode = self.mode()
        reply = Reply(rid, mode, False, chime)
        if not should_speak(mode, via_voice) or not (text or "").strip():
            reply.reason = "chimes only" if mode == "chimes" else "typed request" if text else "nothing to say"
            return reply
        pieces = plan(text)
        rate = self.speech_rate()
        if rate != 1.0:
            for p in pieces:
                p.length_scale = round(p.length_scale / rate, 3)
        reply.pieces = [p.to_dict() for p in pieces]
        langs = {p.lang for p in pieces if p.kind == "speech"}
        backend = self.backend(langs)
        if backend is None:
            reply.reason = "No voice is installed yet. Open Setup and add Piper voices."
            return reply
        self.cancel()
        task = asyncio.current_task()
        self._current = task
        started = time.monotonic()
        async with self._lock:
            out_dir = Path(tempfile.mkdtemp(prefix="tts-", dir=self._ensure_scratch()))
            dest = self.scratch / f"reply-{rid}.wav"
            try:
                if backend == "piper":
                    await self._render_piper(pieces, out_dir, dest)
                else:
                    lang = "hi-IN" if langs == {"hi"} else "en-IN"
                    await self.winrt.synth_ssml(ssml(pieces, lang), dest, lang)
            except TtsError as exc:
                reply.reason = str(exc)
                return reply
            finally:
                _remove_scratch(out_dir)
                if self._current is task:
                    self._current = None
        self._prune()
        reply.spoken, reply.backend, reply.wav = True, backend, str(dest)
        reply.ms = int((time.monotonic() - started) * 1000)
        if self.emit:
            await self.emit({"type": "voice.play", "id": rid, "path": str(dest), "duck": True, "chime": chime})
        return reply

    async def _render_piper(self, pieces: list[Piece], out_dir: Path, dest: Path) -> None:
        voices = self.voices()
        speech = [p for p in pieces if p.kind == "speech"]
        by_voice: dict[str, list[int]] = {}
        for i, p in enumerate(speech):
            by_voice.setdefault(voices[p.lang], []).append(i)
        wavs: list[Path | None] = [None] * len(speech)
        for voice, idxs in by_voice.items():
            sub = out_dir / voice
            sub.mkdir(exist_ok=True)
            paths = await self.piper.synth(voice, [(speech[i].text, speech[i].length_scale) for i in idxs], sub)
            for i, path in zip(idxs, paths):
                wavs[i] = path
        rate = self.piper.sample_rate(voices["hi"] if "hi" in {p.lang for p in speech} else voices["en"])
        breaths = self.breaths(rate)
        out: list[int] = []
        si = bi = 0
        for p in pieces:
            if p.kind == "pause":
                out += silence(p.ms, rate)
            elif p.kind == "breath":
                if breaths:
                    b = breaths[bi % len(breaths)]
                    bi += 1
                    out += b[:int(rate * p.ms / 1000)] if len(b) > rate * p.ms / 1000 else b
                else:
                    out += make_breath(p.ms, rate, seed=bi)
                    bi += 1
                out += silence(60, rate)
            else:
                path = wavs[si]
                si += 1
                samples, src = read_wav(path)  # type: ignore[arg-type]
                samples = trim_silence(resample(samples, src, rate), rate)
                samples = apply_gain(samples, p.gain_db)
                if p.taper:
                    samples = apply_taper(samples)
                out += samples
        out += silence(120, rate)
        write_wav(dest, out, rate)

    def cancel(self) -> bool:
        """Barge-in: kill synthesis now. The shell stops playback on its side."""
        busy = self._current is not None
        self.piper.cancel()
        self.winrt.cancel()
        return busy

    def _ensure_scratch(self) -> Path:
        self.scratch.mkdir(parents=True, exist_ok=True)
        return self.scratch

    def _prune(self, keep: int = 5) -> None:
        old = sorted(self.scratch.glob("reply-*.wav"), key=lambda p: p.stat().st_mtime)[:-keep]
        for p in old:
            p.unlink(missing_ok=True)
