"""Phase 5: tray status, panic stop, quick bar, whisper.cpp voice input and the DevTools bridge."""
from __future__ import annotations

import asyncio
import base64
import os
import socket
import stat
import struct
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from core import bootstrap
from core.auth import TAURI_ORIGINS, TOKEN_HEADER
from core.bridge import EXTENSION_ID, KEY_HEADER, Bridge, CaptureIn
from core.vault import FileKeyCipher
from core.voice import Voice, VoiceError, check_wav, clean_transcript
from main import create_app

TOKEN = "phase5-token"
H = {TOKEN_HEADER: TOKEN}
EXT_ORIGIN = f"chrome-extension://{EXTENSION_ID}"


def wav(seconds: float = 0.5, rate: int = 16000, channels: int = 1, bits: int = 16) -> bytes:
    frames = int(seconds * rate)
    data = b"\x00\x00" * frames * channels
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * channels * bits // 8, channels * bits // 8, bits)
    body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


@pytest.fixture
def client(paths):
    app = create_app(paths, token=TOKEN, origins=list(TAURI_ORIGINS),
                     cipher=FileKeyCipher(paths.data / "vault.key"), approval_timeout=10)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c


# --- voice ------------------------------------------------------------------------
def test_wav_must_be_16k_mono_pcm():
    assert check_wav(wav(1.0)) == pytest.approx(1.0)
    with pytest.raises(VoiceError, match="16 kHz mono"):
        check_wav(wav(rate=44100))
    with pytest.raises(VoiceError, match="16 kHz mono"):
        check_wav(wav(channels=2))
    with pytest.raises(VoiceError, match="not a WAV"):
        check_wav(b"ID3" + b"\x00" * 60)


def test_transcript_drops_timestamps_and_blank_audio():
    out = "[00:00:00.000 --> 00:00:02.000]   Open the settings\n[BLANK_AUDIO]\n and   run the tests.\n"
    assert clean_transcript(out) == "Open the settings and run the tests."


@pytest.mark.skipif(os.name == "nt", reason="uses a shebang script as a stand-in for whisper-cli")
def test_voice_runs_whisper_cli_offline(tmp_path):
    fake = tmp_path / "bin" / "whisper-cli"
    fake.parent.mkdir()
    log = tmp_path / "args.txt"
    fake.write_text(f"#!{sys.executable}\nimport sys\nopen({str(log)!r}, 'w').write(' '.join(sys.argv[1:]))\n"
                    "print('[00:00:00.000 --> 00:00:01.000]  Namaste, start a new task')\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    models = tmp_path / "models"
    models.mkdir()
    (models / "ggml-base.bin").write_bytes(b"model")
    voice = Voice(binary=lambda: fake, models_dir=models, scratch=tmp_path / "scratch",
                  settings=lambda: {"voice_model": "base", "voice_language": "auto"}, threads=2)
    assert voice.status()["ready"]
    out = asyncio.run(voice.transcribe(wav(0.4)))
    assert out["text"] == "Namaste, start a new task" and out["language"] == "auto"
    args = log.read_text()
    assert "-m" in args and "ggml-base.bin" in args and "-l auto" in args and "-nt" in args
    assert list((tmp_path / "scratch").iterdir()) == []          # the recording is deleted afterwards


def test_voice_reports_what_is_missing(tmp_path):
    voice = Voice(binary=lambda: None, models_dir=tmp_path, scratch=tmp_path, settings=lambda: {})
    state = voice.status()
    assert not state["ready"] and "whisper.cpp is not installed" in state["reason"]
    with pytest.raises(VoiceError, match="not installed"):
        asyncio.run(voice.transcribe(wav()))


def test_voice_is_an_optional_setup_item_left_out_of_install_all(client, paths):
    reqs = {r["id"]: r for r in client.get("/api/setup", headers=H).json()["requirements"]}
    assert reqs["voice"]["required"] is False and reqs["voice"]["status"] == "missing"
    assert bootstrap.whisper_dirs(paths)[0] == paths.bin / "whisper"


# --- browser bridge ---------------------------------------------------------------
def make_bridge(tmp_path, **settings):
    events: list = []

    async def emit(e):
        events.append(e)

    base = {"bridge_enabled": False, "bridge_port": 47821, "bridge_network_logs": False}
    base.update(settings)
    return Bridge(tmp_path / "bridge.key", settings=lambda: base, emit=emit), events


CAPTURE = {
    "page_url": "http://localhost:5173/login?token=abc123secret&tab=1",
    "title": "Login",
    "element": {"selector": "button.primary", "outer_html": '<button class="primary">Sign in</button>',
                "css": {"display": "flex", "color": "rgb(0, 0, 0)", "-webkit-tap-highlight-color": "x",
                        "padding-top": "8px"}},
    "console": [{"level": "error", "text": "Failed with key sk-proj-abcdefghijklmnopqrstuvwxyz123456", "count": 3},
                {"level": "log", "text": "hello"}],
    "network": [{"method": "GET", "url": "http://localhost:5173/api/me?session=zzz", "status": 401, "ms": 12.5}],
}


def test_bridge_scrubs_secrets_and_drops_network_unless_opted_in(tmp_path):
    bridge, _ = make_bridge(tmp_path)
    cap = bridge.accept(CaptureIn(**CAPTURE))
    assert "abc123secret" not in cap["page_url"] and cap["page_url"].startswith("http://localhost:5173/login?token=")
    assert "sk-proj" not in cap["console"][0]["text"] and len(cap["console"]) == 1   # logs are left out
    assert set(cap["element"]["css"]) == {"display", "color", "padding-top"}
    assert cap["network"] == [] and cap["network_dropped"] is True
    ctx = Bridge.as_context(cap)
    assert "button.primary" in ctx and "display: flex" in ctx and "x3" in ctx

    opted, _ = make_bridge(tmp_path / "b", bridge_network_logs=True)
    cap2 = opted.accept(CaptureIn(**CAPTURE))
    assert cap2["network"][0]["status"] == 401 and "zzz" not in cap2["network"][0]["url"]


def test_bridge_listener_needs_the_extension_origin_and_pairing_key(tmp_path):
    bridge, events = make_bridge(tmp_path)
    key = bridge.key()
    assert key.startswith("sutra-") and bridge.key() == key            # stable until rotated
    with TestClient(bridge.app(), base_url="http://127.0.0.1") as c:
        assert c.get("/ping", headers={KEY_HEADER: key}).status_code == 403                       # no origin
        assert c.get("/ping", headers={KEY_HEADER: key, "Origin": "https://evil.example"}).status_code == 403
        assert c.get("/ping", headers={KEY_HEADER: "nope", "Origin": EXT_ORIGIN}).status_code == 401
        ok = c.post("/devtools", json=CAPTURE, headers={KEY_HEADER: key, "Origin": EXT_ORIGIN})
        assert ok.status_code == 200 and ok.json()["masked_values"] >= 1
    assert events and events[0]["type"] == "bridge.capture"
    assert bridge.rotate_key() != key


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_bridge_starts_and_stops_with_the_setting(client):
    port = free_port()
    status = client.get("/api/bridge", headers=H).json()
    assert status["running"] is False and status["extension_id"] == EXTENSION_ID
    client.put("/api/settings", json={"bridge_enabled": True, "bridge_port": port}, headers=H).raise_for_status()
    key = client.get("/api/bridge", headers=H).json()["key"]
    deadline = time.time() + 5
    reply = None
    while time.time() < deadline:
        try:
            reply = httpx.post(f"http://127.0.0.1:{port}/devtools", json=CAPTURE,
                               headers={KEY_HEADER: key, "Origin": EXT_ORIGIN}, timeout=2)
            break
        except httpx.TransportError:
            time.sleep(0.1)
    assert reply is not None and reply.status_code == 200
    caps = client.get("/api/bridge/captures", headers=H).json()
    assert caps[0]["title"] == "Login"
    ctx = client.get(f"/api/bridge/captures/{caps[0]['id']}/context", headers=H).json()["text"]
    assert "Sign in" in ctx
    client.put("/api/settings", json={"bridge_enabled": False}, headers=H).raise_for_status()
    assert client.get("/api/bridge", headers=H).json()["running"] is False


# --- tray status, panic stop, quick bar -----------------------------------------------
def test_status_and_panic_stop(client):
    s = client.get("/api/status", headers=H).json()
    assert s["engine"] == "ok" and s["tasks"] == [] and s["paused"] is False and s["voice"] is False
    out = client.post("/api/panic", headers=H).json()
    assert out["spending_paused"] is True
    assert client.get("/api/status", headers=H).json()["paused"] is True
    workers = client.get("/api/workers", headers=H).json()
    assert workers["budgets"]["paused"] is True
    log = client.get("/api/audit", headers=H)
    if log.status_code == 200:
        assert any(e["action"] == "panic_stop" and e["tier"] == "red" for e in log.json())


def test_quick_bar_checks_its_inputs(client, tmp_path):
    assert client.post("/api/quick", json={"text": "", "mode": "ask"}, headers=H).status_code == 400
    assert client.post("/api/quick", json={"mode": "read"}, headers=H).status_code == 400
    bad = client.post("/api/quick", json={"mode": "read", "image_path": "relative.png"}, headers=H)
    assert bad.status_code == 400
    assert client.post("/api/quick", json={"text": "hi", "mode": "task"}, headers=H).status_code == 400
    gone = client.post("/api/quick", json={"text": "hi", "capture_id": "nope"}, headers=H)
    assert gone.status_code == 404


def test_voice_route_rejects_bad_audio(client):
    assert client.get("/api/voice", headers=H).json()["ready"] is False
    assert client.post("/api/voice/transcribe", json={"audio": "!!!not-base64!!!"}, headers=H).status_code == 400
    r = client.post("/api/voice/transcribe", json={"audio": base64.b64encode(wav()).decode()}, headers=H)
    assert r.status_code == 400 and "not installed" in r.json()["detail"]
