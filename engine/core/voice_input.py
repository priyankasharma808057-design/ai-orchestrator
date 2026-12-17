"""Wake word ("Hey Sutra") for the Aurora HUD, fully offline.

The main window streams the microphone to the engine as 16 kHz mono 16-bit PCM over the
authenticated /ws/wake socket. No audio is stored or sent anywhere else. Three detectors
can listen:

    custom      models\\wakeword\\hey_sutra.onnx, an openWakeWord-format classifier you
                train for "Hey Sutra" and drop into that folder (or pick in Settings).
                It runs on ONNX Runtime on the CPU, about 1% of one core.
    hey_jarvis  openWakeWord's pretrained "Hey Jarvis" model (1.2 MB download). The same
                pipeline as a custom model, so it is the quickest way to test the path
                before hey_sutra.onnx exists.
    phrase      built in, no download: a short burst of speech followed by a pause is
                transcribed by the voice-input model (whisper.cpp) and matched against
                "Hey Sutra" in Latin or Devanagari script. Slower to react (about one
                second) and heavier, because whisper only runs on speech bursts.

"auto" uses the custom model when it and the two openWakeWord feature models
(melspectrogram.onnx, embedding_model.onnx) are present, and the built-in phrase
detector otherwise. The detector only wakes the HUD; the HUD then records the request
itself, so nothing said before the wake word is kept.

No PyTorch, TensorFlow or openwakeword package: the openWakeWord pipeline is three ONNX
models (mel spectrogram -> 96-d speech embedding -> classifier), run here directly.
"""
from __future__ import annotations

import asyncio
import difflib
import logging
import os
import re
import struct
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

import numpy as np

log = logging.getLogger("engine.wake")

SAMPLE_RATE = 16000
FRAME = 1280                       # 80 ms, the openWakeWord step
MAX_MESSAGE_BYTES = 32000          # one socket message: at most 1 s of audio
CUSTOM_FILE = "hey_sutra.onnx"
MAX_MODEL_BYTES = 30 * 1024 * 1024
OWW_RELEASE = "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/"
FEATURE_FILES = {
    "melspectrogram.onnx": "ba2b0e0f8b7b875369a2c89cb13360ff53bac436f2895cced9f479fa65eb176f",
    "embedding_model.onnx": "70d164290c1d095d1d4ee149bc5e00543250a7316b59f31d056cff7bd3075c1f",
}
JARVIS_FILE = ("hey_jarvis_v0.1.onnx", "94a13cfe60075b132f6a472e7e462e8123ee70861bc3fb58434a73712ee0d2cb")
JARVIS_NAMES = (JARVIS_FILE[0], "hey_jarvis.onnx")   # the second is the name the dependency manifest uses


def jarvis_path(folder: Path) -> Path | None:
    return next((folder / n for n in JARVIS_NAMES if (folder / n).is_file()), None)

ENGINES = ("auto", "custom", "hey_jarvis", "phrase")
COOLDOWN_S = 3.0                    # ignore the detector this long after a wake

# Phrase detector: what counts as one short utterance.
MIN_BURST_S = 0.35
MAX_BURST_S = 2.6
END_SILENCE_S = 0.45
NOISE_FLOOR_MIN = 120.0             # int16 RMS


class WakeError(RuntimeError):
    pass


def feature_url(name: str) -> str:
    return OWW_RELEASE + name


def sensitivity_to_threshold(sensitivity: float) -> float:
    """Settings show sensitivity (higher wakes more easily); the classifier wants a score threshold."""
    s = min(0.9, max(0.1, float(sensitivity)))
    return round(1.0 - s, 3)


def _session(path: Path):
    import onnxruntime as ort   # bundled with rapidocr-onnxruntime; imported lazily

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])


def validate_classifier(path: Path) -> dict[str, Any]:
    """Checks that a file is an openWakeWord classifier: one input [1, N, 96], one score out."""
    try:
        sess = _session(path)
    except Exception as exc:  # onnxruntime raises its own exception types
        raise WakeError(f"This is not a usable ONNX model: {str(exc).splitlines()[0][:200]}") from exc
    inputs, outputs = sess.get_inputs(), sess.get_outputs()
    if len(inputs) != 1 or len(outputs) < 1:
        raise WakeError("A wake-word model needs exactly one input and one output")
    shape = inputs[0].shape
    if len(shape) != 3 or shape[2] != 96 or not isinstance(shape[1], int) or not 1 <= shape[1] <= 64:
        raise WakeError("This model does not take openWakeWord features (expected an input shaped [1, frames, 96]). "
                        "Train it with openWakeWord and export it to ONNX.")
    return {"frames": int(shape[1]), "input": inputs[0].name}


class Detector(Protocol):
    name: str

    async def feed(self, pcm: np.ndarray) -> dict[str, Any] | None: ...


class OnnxWakeDetector:
    """openWakeWord's streaming pipeline: mel spectrogram, speech embedding, classifier."""

    def __init__(self, mel: Path, embedding: Path, classifier: Path, *, name: str, threshold: float,
                 sessions: Callable[[Path], Any] = _session):
        self.name = name
        self.threshold = threshold
        self._mel = sessions(mel)
        self._emb = sessions(embedding)
        self._clf = sessions(classifier)
        self._clf_input = self._clf.get_inputs()[0].name
        frames = self._clf.get_inputs()[0].shape[1]
        self.frames = frames if isinstance(frames, int) else 16
        self._raw = np.zeros(0, dtype=np.int16)
        self._pending = np.zeros(0, dtype=np.int16)
        self._melbuf = np.ones((76, 32), dtype=np.float32)
        self._feats = np.zeros((self.frames, 96), dtype=np.float32)
        self._steps = 0
        self._quiet_until = 0
        self.last_score = 0.0

    def step(self, chunk: np.ndarray) -> float:
        """Scores one 1280-sample chunk."""
        self._raw = np.concatenate([self._raw, chunk])[-SAMPLE_RATE * 2:]
        audio = self._raw[-(FRAME + 480):].astype(np.float32)[None, :]
        mel = self._mel.run(None, {self._mel.get_inputs()[0].name: audio})[0].squeeze() / 10.0 + 2.0
        self._melbuf = np.vstack([self._melbuf, np.atleast_2d(mel)])[-200:]
        window = self._melbuf[-76:][None, :, :, None].astype(np.float32)
        emb = self._emb.run(None, {self._emb.get_inputs()[0].name: window})[0].reshape(-1)[:96]
        self._feats = np.vstack([self._feats, emb])[-self.frames:]
        self._steps += 1
        score = float(np.asarray(self._clf.run(None, {self._clf_input: self._feats[None].astype(np.float32)})[0]).reshape(-1)[0])
        # The first second has too little context to trust (the buffers start empty).
        if self._steps < max(self.frames, 12) or self._steps < self._quiet_until:
            return 0.0
        return score

    async def feed(self, pcm: np.ndarray) -> dict[str, Any] | None:
        self._pending = np.concatenate([self._pending, pcm])
        hit = None
        while len(self._pending) >= FRAME:
            chunk, self._pending = self._pending[:FRAME], self._pending[FRAME:]
            score = self.step(chunk)
            self.last_score = score
            if hit is None and score >= self.threshold:
                hit = {"engine": self.name, "score": round(score, 3)}
                self._quiet_until = self._steps + int(COOLDOWN_S * SAMPLE_RATE / FRAME)
        return hit


# --- built-in phrase detector -------------------------------------------------------------

_LATIN_TARGET = "sutra"
_DEVANAGARI = ("सूत्र", "सुत्र", "सूत्रा", "सुत्रा", "सूतरा", "सुतरा")
_GREETINGS = {"hey", "hay", "he", "hi", "hai", "hei", "ae", "ay", "ok", "okay", "o", "oye", "हे", "है", "ए", "हाय", "ओके"}


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFC", text.lower())
    # Punctuation and symbols become spaces; letters and Devanagari vowel signs stay.
    return "".join(" " if unicodedata.category(c)[0] in "PS" else c for c in text)


def phrase_matches(text: str) -> bool:
    """True for "Hey Sutra" and close transcriptions (Hey Sootra, hey sutra!, हे सूत्र)."""
    words = _fold(text).split()
    if not words or len(words) > 5:
        return False
    for i, word in enumerate(words):
        latin = difflib.SequenceMatcher(None, word, _LATIN_TARGET).ratio() >= 0.8 or word in ("sootra", "suttra", "sutraa")
        devanagari = any(word.startswith(d) or difflib.SequenceMatcher(None, word, d).ratio() >= 0.8 for d in _DEVANAGARI)
        if latin or devanagari:
            # "Sutra" alone in a short burst counts; with more words, a greeting must come first.
            return len(words) <= 2 or (i > 0 and words[i - 1] in _GREETINGS)
    return False


def pcm_to_wav(pcm: np.ndarray) -> bytes:
    data = pcm.astype("<i2").tobytes()
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " + struct.pack(
        "<IHHIIHH", 16, 1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16) + b"data" + struct.pack("<I", len(data))
    return header + data


Transcribe = Callable[[bytes], Awaitable[str]]


class PhraseWakeDetector:
    """Finds short speech bursts with an energy gate and asks whisper.cpp whether they say "Hey Sutra"."""

    name = "phrase"

    def __init__(self, transcribe: Transcribe, *, sensitivity: float = 0.5, clock: Callable[[], float] = time.monotonic):
        self._transcribe = transcribe
        self._clock = clock
        # Higher sensitivity: a lower gate above the noise floor.
        self._gate = 3.5 - 2.0 * min(0.9, max(0.1, sensitivity))
        self._floor = NOISE_FLOOR_MIN
        self._burst: list[np.ndarray] = []
        self._burst_len = 0
        self._silent = 0
        self._skip = 0          # after long talk: quiet samples still needed before a new burst may start
        self._busy: asyncio.Task | None = None
        self._quiet_until = 0.0
        self._hits: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def _rms(self, chunk: np.ndarray) -> float:
        return float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2))) if len(chunk) else 0.0

    def _ended(self) -> np.ndarray | None:
        burst = np.concatenate(self._burst) if self._burst else np.zeros(0, np.int16)
        self._burst, self._burst_len, self._silent = [], 0, 0
        speech = (len(burst) - END_SILENCE_S * SAMPLE_RATE) / SAMPLE_RATE
        return burst if MIN_BURST_S <= speech <= MAX_BURST_S else None

    async def _check(self, burst: np.ndarray) -> None:
        try:
            text = await self._transcribe(pcm_to_wav(burst))
        except Exception as exc:  # a failed transcription must not stop listening
            log.info("wake phrase check failed: %s", exc)
            return
        if phrase_matches(text) and self._clock() >= self._quiet_until:
            self._quiet_until = self._clock() + COOLDOWN_S
            await self._hits.put({"engine": self.name, "score": 1.0, "heard": text[:60]})

    async def feed(self, pcm: np.ndarray) -> dict[str, Any] | None:
        step = FRAME
        for start in range(0, len(pcm), step):
            chunk = pcm[start:start + step]
            level = self._rms(chunk)
            loud = level > self._floor * self._gate
            if self._skip:
                # The tail of ordinary talk is not a new burst: wait for a real pause first.
                self._skip = END_SILENCE_S * SAMPLE_RATE if loud else max(0, self._skip - len(chunk))
                continue
            if not self._burst:
                if loud:
                    self._burst, self._burst_len, self._silent = [chunk], len(chunk), 0
                else:
                    # Track the room's noise floor slowly while nobody speaks.
                    self._floor = max(NOISE_FLOOR_MIN, 0.95 * self._floor + 0.05 * level)
                continue
            self._burst.append(chunk)
            self._burst_len += len(chunk)
            self._silent = 0 if loud else self._silent + len(chunk)
            too_long = self._burst_len > (MAX_BURST_S + END_SILENCE_S) * SAMPLE_RATE
            if too_long:
                # Ordinary talk, not a wake phrase: drop it and wait for the next pause.
                self._burst, self._burst_len, self._silent = [], 0, 0
                self._skip = END_SILENCE_S * SAMPLE_RATE
                continue
            if self._silent >= END_SILENCE_S * SAMPLE_RATE:
                burst = self._ended()
                if burst is not None and (self._busy is None or self._busy.done()) and self._clock() >= self._quiet_until:
                    self._busy = asyncio.create_task(self._check(burst))
        if self._hits.empty():
            return None
        return self._hits.get_nowait()

    async def drain(self) -> dict[str, Any] | None:
        """Waits for a running check (tests and shutdown)."""
        if self._busy is not None:
            await self._busy
        return None if self._hits.empty() else self._hits.get_nowait()


# --- service ------------------------------------------------------------------------------

@dataclass
class WakeStatus:
    enabled: bool
    engine: str
    active: str | None
    reason: str | None
    note: str | None
    custom_present: bool
    custom_frames: int | None
    features_present: bool
    jarvis_present: bool
    phrase_ready: bool
    sensitivity: float
    folder: str

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class WakeWord:
    def __init__(self, folder: Path, *, settings: Callable[[], dict[str, Any]],
                 transcribe: Transcribe, phrase_ready: Callable[[], bool]):
        self.folder = folder
        self._settings = settings
        self._transcribe = transcribe
        self._phrase_ready = phrase_ready
        self._frames_cache: tuple[float, int | None] | None = None

    @property
    def custom(self) -> Path:
        return self.folder / CUSTOM_FILE

    def features_present(self) -> bool:
        return all((self.folder / name).is_file() for name in FEATURE_FILES)

    def _custom_frames(self) -> int | None:
        if not self.custom.is_file():
            return None
        mtime = self.custom.stat().st_mtime
        if self._frames_cache and self._frames_cache[0] == mtime:
            return self._frames_cache[1]
        try:
            frames: int | None = validate_classifier(self.custom)["frames"]
        except WakeError as exc:
            log.warning("hey_sutra.onnx is not usable: %s", exc)
            frames = None
        self._frames_cache = (mtime, frames)
        return frames

    def status(self) -> WakeStatus:
        s = self._settings()
        engine = s.get("wake_engine") or "auto"
        engine = engine if engine in ENGINES else "auto"
        features = self.features_present()
        custom_present = self.custom.is_file()
        frames = self._custom_frames() if custom_present else None
        jarvis = jarvis_path(self.folder) is not None
        phrase = self._phrase_ready()
        no_phrase = "The built-in Hey Sutra needs voice input. Install Voice input in Setup first."

        def check_custom() -> str | None:
            if not custom_present:
                return f"Put {CUSTOM_FILE} in the wakeword folder or choose it in Settings."
            if frames is None:
                return f"{CUSTOM_FILE} is not an openWakeWord model. Replace it with one trained for Hey Sutra."
            if not features:
                return "Download the wake-word feature models in Settings, Wake word."
            return None

        active: str | None = None
        reason: str | None = None
        note: str | None = None
        if engine == "custom":
            reason = check_custom()
            active = None if reason else "custom"
        elif engine == "hey_jarvis":
            if jarvis and features:
                active = "hey_jarvis"
            else:
                reason = "Download the Hey Jarvis test word and the feature models in Settings, Wake word."
        elif engine == "phrase":
            active, reason = ("phrase", None) if phrase else (None, no_phrase)
        else:
            problem = check_custom() if custom_present else None
            if custom_present and problem is None:
                active = "custom"
            elif phrase:
                active, note = "phrase", problem
            else:
                reason = problem or no_phrase
        return WakeStatus(enabled=bool(s.get("wake_word")), engine=engine, active=active, reason=reason,
                          note=note, custom_present=custom_present, custom_frames=frames, features_present=features,
                          jarvis_present=jarvis, phrase_ready=phrase,
                          sensitivity=float(s.get("wake_sensitivity") or 0.5), folder=str(self.folder))

    def detector(self) -> Detector:
        state = self.status()
        if not state.enabled:
            raise WakeError("The wake word is off. Turn it on in Settings, Wake word.")
        if state.active is None:
            raise WakeError(state.reason or "No wake-word detector is available")
        if state.active == "phrase":
            return PhraseWakeDetector(self._transcribe, sensitivity=state.sensitivity)
        classifier = self.custom if state.active == "custom" else (jarvis_path(self.folder) or self.folder / JARVIS_FILE[0])
        return OnnxWakeDetector(self.folder / "melspectrogram.onnx", self.folder / "embedding_model.onnx",
                                classifier, name=state.active, threshold=sensitivity_to_threshold(state.sensitivity))

    def install_custom(self, data: bytes) -> WakeStatus:
        if len(data) < 1024:
            raise WakeError("That file is too small to be a wake-word model")
        if len(data) > MAX_MODEL_BYTES:
            raise WakeError("Wake-word models are a few MB; this file is over 30 MB")
        self.folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="wake-", suffix=".onnx", dir=self.folder)
        tmp = Path(name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            validate_classifier(tmp)
            os.replace(tmp, self.custom)
        finally:
            tmp.unlink(missing_ok=True)
        self._frames_cache = None
        return self.status()

    def remove_custom(self) -> WakeStatus:
        self.custom.unlink(missing_ok=True)
        self._frames_cache = None
        return self.status()


def decode_pcm(message: bytes) -> np.ndarray:
    if len(message) % 2 or len(message) > MAX_MESSAGE_BYTES:
        raise WakeError("Wake audio must be 16-bit PCM, at most 1 s per message")
    return np.frombuffer(message, dtype="<i2").astype(np.int16)
