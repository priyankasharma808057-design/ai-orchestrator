"""Wake word: the openWakeWord ONNX pipeline, the built-in "Hey Sutra" phrase detector, and their wiring."""
from __future__ import annotations

import asyncio
import base64
import os
import shutil
import wave
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from core import voice_input as vi
from core.auth import TAURI_ORIGINS, TOKEN_HEADER, WS_PROTOCOL
from core.vault import FileKeyCipher
from main import create_app

DATA = Path(__file__).parent / "data"
OWW = Path(os.environ.get("SUTRA_OWW_DIR", "")) if os.environ.get("SUTRA_OWW_DIR") else None
TOKEN = "wake-token"
H = {TOKEN_HEADER: TOKEN}
WS = "ws://127.0.0.1/ws/wake"
PROTOS = [WS_PROTOCOL, f"token.{TOKEN}"]


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.int16)


def tone(seconds: float, amp: int = 6000) -> np.ndarray:
    t = np.arange(int(seconds * 16000)) / 16000
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.int16)


def silence(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * 16000), dtype=np.int16)


# --- phrase matching ----------------------------------------------------------------------

@pytest.mark.parametrize("text", ["Hey Sutra.", "hey sutra", "Hey, Sootra!", "Hi Sutra", "Sutra", "हे सूत्र",
                                  "ok sutra", "Hey Sutraa"])
def test_phrase_matches_hey_sutra(text):
    assert vi.phrase_matches(text)


@pytest.mark.parametrize("text", ["", "hey siri", "the sutra of the day was long and boring", "what time is it",
                                  "open chrome sutra please now", "[BLANK_AUDIO]", "super"])
def test_phrase_ignores_other_speech(text):
    assert not vi.phrase_matches(text)


def test_sensitivity_maps_to_a_score_threshold():
    assert vi.sensitivity_to_threshold(0.5) == 0.5
    assert vi.sensitivity_to_threshold(0.9) == pytest.approx(0.1)
    assert vi.sensitivity_to_threshold(5) == pytest.approx(0.1)      # clamped
    assert vi.sensitivity_to_threshold(0) == pytest.approx(0.9)


def test_pcm_round_trip_and_limits():
    wav = vi.pcm_to_wav(tone(0.5))
    from core.voice import check_wav
    assert check_wav(wav) == pytest.approx(0.5)
    assert len(vi.decode_pcm(b"\x01\x00" * 1280)) == 1280
    with pytest.raises(vi.WakeError):
        vi.decode_pcm(b"\x01\x00\x02")          # odd length
    with pytest.raises(vi.WakeError):
        vi.decode_pcm(b"\x00" * (vi.MAX_MESSAGE_BYTES + 2))


# --- built-in phrase detector -------------------------------------------------------------

def test_phrase_detector_checks_short_bursts_only():
    heard: list[float] = []

    async def transcribe(wav: bytes) -> str:
        heard.append((len(wav) - 44) / 32000)
        return "Hey Sutra."

    async def run():
        det = vi.PhraseWakeDetector(transcribe)
        assert await det.feed(silence(1.0)) is None
        # Ordinary talk (4 s without a pause) is never transcribed.
        await det.feed(np.concatenate([tone(4.0), silence(1.0)]))
        assert await det.drain() is None and heard == []
        # A short burst then a pause: checked once, and it wakes.
        await det.feed(np.concatenate([tone(0.8), silence(0.6)]))
        hit = await det.drain()
        assert hit == {"engine": "phrase", "score": 1.0, "heard": "Hey Sutra."}
        assert len(heard) == 1 and 0.8 <= heard[0] <= 1.6
        # Within the cooldown a second "Hey Sutra" does not wake again.
        await det.feed(np.concatenate([tone(0.8), silence(0.6)]))
        assert await det.drain() is None
        # A tap or click (too short) is ignored.
        det2 = vi.PhraseWakeDetector(transcribe)
        await det2.feed(np.concatenate([silence(0.5), tone(0.1), silence(0.6)]))
        assert await det2.drain() is None

    asyncio.run(run())


def test_phrase_detector_survives_a_failed_transcription():
    async def broken(_wav: bytes) -> str:
        raise RuntimeError("whisper.cpp crashed")

    async def run():
        det = vi.PhraseWakeDetector(broken)
        await det.feed(np.concatenate([silence(0.5), tone(0.8), silence(0.6)]))
        assert await det.drain() is None
        await det.feed(silence(0.2))     # still listening

    asyncio.run(run())


def test_phrase_detector_ignores_other_words():
    async def transcribe(_wav: bytes) -> str:
        return "What time is it?"

    async def run():
        det = vi.PhraseWakeDetector(transcribe)
        await det.feed(np.concatenate([silence(0.5), tone(0.9), silence(0.6)]))
        assert await det.drain() is None

    asyncio.run(run())


# --- openWakeWord pipeline ----------------------------------------------------------------

class _Arg:
    def __init__(self, name, shape):
        self.name, self.shape = name, shape


class FakeSession:
    """Stands in for the three ONNX models: the classifier fires when the mean feature is high."""

    def __init__(self, kind: str):
        self.kind = kind

    def get_inputs(self):
        return [_Arg("x", {"mel": ["b", "n"], "emb": ["b", 76, 32, 1], "clf": [1, 16, 96]}[self.kind])]

    def run(self, _outputs, feeds):
        x = next(iter(feeds.values()))
        if self.kind == "mel":
            loud = float(np.abs(x).mean()) > 1000
            return [np.full((1, 1, 8, 32), 30.0 if loud else -20.0, dtype=np.float32)]
        if self.kind == "emb":
            return [np.full((1, 1, 1, 96), float(x.mean()), dtype=np.float32)]
        return [np.array([[1.0 if float(x[0, -4:].mean()) > 3.0 else 0.0]], dtype=np.float32)]


def fake_detector(threshold=0.5):
    kinds = iter(["mel", "emb", "clf"])
    return vi.OnnxWakeDetector(Path("m"), Path("e"), Path("c"), name="custom", threshold=threshold,
                               sessions=lambda _p: FakeSession(next(kinds)))


def test_onnx_pipeline_buffers_80ms_steps_and_cools_down():
    async def run():
        det = fake_detector()
        assert det.frames == 16
        # Odd-sized messages are re-chunked into 1280-sample steps.
        assert await det.feed(silence(1.0)[:7000]) is None
        assert await det.feed(silence(1.0)[:9000]) is None
        hit = await det.feed(tone(1.0, amp=9000))
        assert hit is not None and hit["engine"] == "custom" and hit["score"] >= 0.5
        # Still loud, but inside the 3 s cooldown: no second wake.
        assert await det.feed(tone(1.0, amp=9000)) is None

    asyncio.run(run())


def test_onnx_pipeline_needs_context_before_scoring():
    async def run():
        det = fake_detector()
        # Loud from the very first frame: the first second never wakes (buffers still empty).
        first = await det.feed(tone(0.5, amp=9000))
        assert first is None

    asyncio.run(run())


def test_validate_classifier_rejects_non_models(tmp_path):
    bad = tmp_path / "hey_sutra.onnx"
    bad.write_bytes(b"not an onnx model" * 100)
    with pytest.raises(vi.WakeError, match="not a usable ONNX model"):
        vi.validate_classifier(bad)


@pytest.mark.skipif(OWW is None, reason="set SUTRA_OWW_DIR to a folder with the openWakeWord v0.5.1 models")
def test_real_openwakeword_models_on_synthetic_speech():
    """End to end with the real feature models and the pretrained Hey Jarvis classifier."""
    assert OWW is not None
    assert vi.validate_classifier(OWW / vi.JARVIS_FILE[0])["frames"] == 16

    def best(path: Path) -> float:
        det = vi.OnnxWakeDetector(OWW / "melspectrogram.onnx", OWW / "embedding_model.onnx",
                                  OWW / vi.JARVIS_FILE[0], name="hey_jarvis", threshold=0.5)
        audio = np.concatenate([silence(1.0), read_wav(path), silence(1.0)])
        scores = []
        for i in range(0, len(audio) - vi.FRAME + 1, vi.FRAME):
            scores.append(det.step(audio[i:i + vi.FRAME]))
        return max(scores)

    assert best(DATA / "hey_jarvis_espeak.wav") > 0.9
    assert best(DATA / "weather_espeak.wav") < 0.1


# --- service, routes and the socket -------------------------------------------------------

@pytest.fixture
def client(paths):
    app = create_app(paths, token=TOKEN, origins=list(TAURI_ORIGINS),
                     cipher=FileKeyCipher(paths.data / "vault.key"), approval_timeout=10)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c


def engine_of(client):
    return client.app.state.engine


def test_status_picks_custom_then_phrase(client, monkeypatch):
    eng = engine_of(client)
    folder = eng.wake.folder
    monkeypatch.setattr(eng.wake, "_phrase_ready", lambda: True)
    status = client.get("/api/wake", headers=H).json()
    assert status["enabled"] is False and status["engine"] == "auto"
    assert status["active"] == "phrase" and status["custom_present"] is False

    # A custom model without the feature models: auto keeps the phrase detector and says why.
    folder.mkdir(parents=True, exist_ok=True)
    (folder / vi.CUSTOM_FILE).write_bytes(b"x" * 2048)
    monkeypatch.setattr(vi, "validate_classifier", lambda _p: {"frames": 16, "input": "x"})
    status = client.get("/api/wake", headers=H).json()
    assert status["active"] == "phrase" and "feature models" in status["note"]
    for name in vi.FEATURE_FILES:
        (folder / name).write_bytes(b"x")
    assert client.get("/api/wake", headers=H).json()["active"] == "custom"

    # Asking for custom explicitly with no voice input and no model gives the reason, not a fallback.
    (folder / vi.CUSTOM_FILE).unlink()
    monkeypatch.setattr(eng.wake, "_phrase_ready", lambda: False)
    client.put("/api/settings", json={"wake_engine": "custom"}, headers=H)
    status = client.get("/api/wake", headers=H).json()
    assert status["active"] is None and vi.CUSTOM_FILE in status["reason"]
    client.put("/api/settings", json={"wake_engine": "hey_jarvis"}, headers=H)
    assert "Hey Jarvis" in client.get("/api/wake", headers=H).json()["reason"]
    assert client.put("/api/settings", json={"wake_engine": "alexa"}, headers=H).status_code == 400
    assert client.put("/api/settings", json={"wake_sensitivity": 2}, headers=H).status_code == 400


def test_custom_model_upload_is_checked_before_it_replaces_anything(client, monkeypatch):
    eng = engine_of(client)
    junk = base64.b64encode(b"not a model" * 200).decode()
    r = client.post("/api/wake/model", json={"model": junk}, headers=H)
    assert r.status_code == 400 and "ONNX" in r.json()["detail"]
    assert not eng.wake.custom.exists() and list(eng.wake.folder.glob("wake-*")) == []

    monkeypatch.setattr(vi, "validate_classifier", lambda _p: {"frames": 16, "input": "x"})
    ok = base64.b64encode(b"\x08" * 4096).decode()
    r = client.post("/api/wake/model", json={"model": ok}, headers=H)
    assert r.status_code == 200 and r.json()["custom_present"] is True
    assert eng.wake.custom.read_bytes() == b"\x08" * 4096
    assert client.delete("/api/wake/model", headers=H).json()["custom_present"] is False
    assert client.post("/api/wake/model", json={"model": "!!" * 100}, headers=H).status_code == 400


@pytest.mark.skipif(OWW is None, reason="set SUTRA_OWW_DIR to a folder with the openWakeWord v0.5.1 models")
def test_real_custom_model_upload(client):
    model = base64.b64encode((OWW / vi.JARVIS_FILE[0]).read_bytes()).decode()
    r = client.post("/api/wake/model", json={"model": model}, headers=H)
    assert r.status_code == 200 and r.json()["custom_frames"] == 16


def test_socket_refuses_bad_tokens_and_reports_off(client):
    from starlette.testclient import WebSocketDenialResponse
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)):
        with client.websocket_connect(WS, subprotocols=[WS_PROTOCOL, "token.wrong"]) as ws:
            ws.receive_json()
    with client.websocket_connect(WS, subprotocols=PROTOS) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "wake.off" and "Turn it on" in msg["reason"]


def test_socket_wakes_on_hey_sutra_and_tells_every_window(client, monkeypatch):
    eng = engine_of(client)
    monkeypatch.setattr(eng.wake, "_phrase_ready", lambda: True)

    async def transcribe(_wav: bytes) -> str:
        return "Hey Sutra"

    monkeypatch.setattr(eng.wake, "_transcribe", transcribe)
    client.put("/api/settings", json={"wake_word": True, "wake_engine": "phrase"}, headers=H)
    with client.websocket_connect("ws://127.0.0.1/ws", subprotocols=PROTOS) as hub:
        assert hub.receive_json()["type"] == "hello"
        with client.websocket_connect(WS, subprotocols=PROTOS) as ws:
            assert ws.receive_json() == {"type": "wake.ready", "engine": "phrase"}
            ws.send_bytes(b"\x01\x02\x03")     # odd length: reported, not fatal
            assert ws.receive_json()["type"] == "wake.error"
            audio = np.concatenate([silence(0.5), tone(0.8), silence(0.6), silence(0.5)])
            for i in range(0, len(audio), 4000):
                ws.send_bytes(audio[i:i + 4000].astype("<i2").tobytes())
            # The check runs in the background; the next audio carries its answer back.
            for _ in range(10):
                ws.send_bytes(silence(0.1).astype("<i2").tobytes())
            msg = ws.receive_json()
            assert msg["type"] == "wake" and msg["engine"] == "phrase"
        for _ in range(5):
            if hub.receive_json().get("type") == "wake.detected":
                break
        else:
            pytest.fail("no wake.detected on the event socket")


def test_wake_assets_are_offered_only_when_the_wake_word_is_on(client):
    eng = engine_of(client)
    ids = {a["id"]: a for a in eng.assets.plan()["assets"]}
    assert ids["wake-features"]["group"] == "wake" and ids["wake-jarvis"]["removable"] is True
    assert "wake-features" not in eng.assets.plan()["recommended"]
    client.put("/api/settings", json={"wake_word": True}, headers=H)
    plan = eng.assets.plan()
    assert "wake-features" in plan["recommended"] and "wake-jarvis" not in plan["recommended"]
    # The test model can be removed; the feature models are kept.
    folder = eng.wake.folder
    folder.mkdir(parents=True, exist_ok=True)
    (folder / vi.JARVIS_FILE[0]).write_bytes(b"x" * 10)
    assert eng.assets.remove_voice("wake-jarvis")["removed"] is True
    assert not (folder / vi.JARVIS_FILE[0]).exists()
    shutil.rmtree(folder)
