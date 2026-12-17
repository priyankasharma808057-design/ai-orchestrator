"""First-run dependency installer: manifest parsing, Drive links, verified install, fallback, API."""
import asyncio
import hashlib
import importlib
import io
import json
import zipfile

import httpx
import pytest

from core import app_config, bootstrap, gguf
from core import asset_manager as am
from core import dependencies as deps
from core.config import Paths
from core.voice import VOICE_MODELS
from tests.test_api import H, client  # noqa: F401 (fixture)
from tests.test_assets import FakeHub, piper_zip, profile

DRIVE = "https://drive.usercontent.google.com/download?id=MANIFEST123456&export=download&confirm=t"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def gguf_bytes(tmp_path) -> bytes:
    path = tmp_path / "tiny.gguf"
    gguf.write_minimal(path, block_count=4, name="tiny")
    return path.read_bytes()


def ctx_for(paths: Paths, settings: dict, hub: FakeHub) -> deps.Context:
    prof = profile()
    client = httpx.AsyncClient(transport=httpx.MockTransport(hub.handler), follow_redirects=True)

    def set_setting(key, value):
        settings[key] = value

    def model_path():
        return deps.installed_llm(paths) or bootstrap.model_file(paths, am.default_model_url("Q4_K_M"))

    return deps.Context(
        paths=paths, settings=lambda: settings, set_setting=set_setting, model_path=model_path,
        whisper_choice=lambda: bootstrap.whisper_choice(settings, "small-q5_1"),
        piper_path=lambda: am.piper_path(paths),
        requirements=lambda: bootstrap.check(paths, settings, model_path=model_path()),
        make_assets=lambda emit, _c: am.AssetManager(paths, lambda: settings, prof, emit, client),
        make_system=lambda emit, _c: bootstrap.Installer(paths, settings, emit, client=client),
    )


def installer(paths, settings, hub, events):
    async def emit(e):
        events.append(e)

    inst = deps.DependencyInstaller(ctx_for(paths, settings, hub), emit=emit)
    inst.client = httpx.AsyncClient(transport=httpx.MockTransport(hub.handler), follow_redirects=True)
    return inst


def full_manifest(tmp_path, hub: FakeHub) -> dict:
    files = {
        ("llm", "sutra-ai-q4_k_m.gguf"): gguf_bytes(tmp_path),
        ("tts_runtime", "piper_windows_amd64.zip"): piper_zip(),
        ("stt_model", "ggml-small-q5_1.bin"): b"whisper" * 100,
        ("tts_voice", "en_US-ryan-medium.onnx"): b"en-onnx",
        ("tts_voice", "en_US-ryan-medium.onnx.json"): b"{}",
        ("tts_voice", "hi_IN-pratham-medium.onnx"): b"hi-onnx",
        ("tts_voice", "hi_IN-pratham-medium.onnx.json"): b"{}",
        ("wake", "hey_jarvis.onnx"): b"jarvis",
        ("wake", "melspectrogram.onnx"): b"mel",
        ("wake", "embedding_model.onnx"): b"emb",
    }
    entries = []
    for (kind, name), data in files.items():
        url = f"https://files.test/{name}"
        hub.add(url, data)
        entries.append({"kind": kind, "name": name, "url": url, "sha256": sha(data), "size": len(data)})
    manifest = {"version": 1, "files": entries}
    hub.add(DRIVE, json.dumps(manifest).encode())
    return manifest


# -- manifest -----------------------------------------------------------------

SHIPPED_MANIFEST = "https://drive.google.com/uc?export=download&id=1WdgeECLOJQfwccyXBODCTAarqI7x2SOw"


@pytest.fixture(autouse=True)
def _no_shipped_manifest(monkeypatch):
    """Tests never reach the real Drive manifest: each one sets its own link or none."""
    monkeypatch.setattr(app_config, "MANIFEST_URL", "")


def test_manifest_url_default_and_override(monkeypatch):
    monkeypatch.delenv("SUTRA_MANIFEST_URL", raising=False)
    fresh = importlib.reload(app_config)
    try:
        assert fresh.MANIFEST_URL == SHIPPED_MANIFEST and fresh.manifest_url() == SHIPPED_MANIFEST
        assert deps.drive_direct_url(SHIPPED_MANIFEST) == (
            "https://drive.usercontent.google.com/download?id=1WdgeECLOJQfwccyXBODCTAarqI7x2SOw&export=download&confirm=t"
        )
        monkeypatch.setenv("SUTRA_MANIFEST_URL", " https://x.test/m.json ")
        assert fresh.manifest_url() == "https://x.test/m.json"
        monkeypatch.setenv("SUTRA_MANIFEST_URL", "")
        fresh = importlib.reload(app_config)
        assert fresh.MANIFEST_URL == "" and fresh.manifest_url() == ""  # empty: built-in sources, no crash
    finally:
        monkeypatch.delenv("SUTRA_MANIFEST_URL", raising=False)
        importlib.reload(app_config)
        monkeypatch.setattr(app_config, "MANIFEST_URL", "")


def test_drive_share_links_become_direct_downloads():
    direct = "https://drive.usercontent.google.com/download?id=1AbCdEfGhIjKlMn&export=download&confirm=t"
    assert deps.drive_direct_url("https://drive.google.com/file/d/1AbCdEfGhIjKlMn/view?usp=sharing") == direct
    assert deps.drive_direct_url("https://drive.google.com/open?id=1AbCdEfGhIjKlMn") == direct
    assert deps.drive_direct_url("https://drive.google.com/uc?export=download&id=1AbCdEfGhIjKlMn") == direct
    assert deps.drive_direct_url("https://drive.usercontent.google.com/download?id=1AbCdEfGhIjKlMn") == \
        "https://drive.usercontent.google.com/download?id=1AbCdEfGhIjKlMn&confirm=t"
    assert deps.drive_direct_url("https://example.com/m.json") == "https://example.com/m.json"


@pytest.mark.parametrize("bad, words", [
    ({"files": []}, "no files"),
    ({"version": 2, "files": [{}]}, "version 1"),
    ({"files": [{"kind": "exe", "name": "a.exe", "url": "https://x/a", "sha256": "a" * 64}]}, "unknown kind"),
    ({"files": [{"kind": "wake", "name": "../evil.onnx", "url": "https://x/a", "sha256": "a" * 64}]}, "plain file name"),
    ({"files": [{"kind": "wake", "name": "a.gguf", "url": "https://x/a", "sha256": "a" * 64}]}, "must end in .onnx"),
    ({"files": [{"kind": "wake", "name": "a.onnx", "url": "http://x/a", "sha256": "a" * 64}]}, "https"),
    ({"files": [{"kind": "wake", "name": "a.onnx", "url": "https://x/a", "sha256": "abc"}]}, "SHA-256"),
    ({"files": [{"kind": "llm", "name": "a.gguf", "url": "https://x/a", "sha256": "a" * 64},
                {"kind": "llm", "name": "b.gguf", "url": "https://x/b", "sha256": "b" * 64}]}, "one Sutra AI model"),
])
def test_bad_manifests_are_refused_with_a_reason(bad, words):
    with pytest.raises(deps.ManifestError, match=words):
        deps.parse_manifest(bad)


def test_manifest_page_instead_of_json_explains_drive_sharing():
    hub = FakeHub()
    hub.add(DRIVE, b"<!DOCTYPE html><html>Sign in</html>")
    client = httpx.AsyncClient(transport=httpx.MockTransport(hub.handler), follow_redirects=True)
    with pytest.raises(deps.ManifestError, match="Anyone with the link"):
        asyncio.run(deps.fetch_manifest(client, "https://drive.google.com/file/d/MANIFEST123456/view"))


# -- install ------------------------------------------------------------------

def test_install_from_manifest_places_and_verifies_every_file(tmp_path, monkeypatch):
    monkeypatch.setenv("SUTRA_MANIFEST_URL", "https://drive.google.com/file/d/MANIFEST123456/view?usp=sharing")
    paths, hub, events = Paths(tmp_path / "data"), FakeHub(), []
    full_manifest(tmp_path, hub)
    settings: dict = {}
    inst = installer(paths, settings, hub, events)

    result = asyncio.run(inst.run())
    assert result["ok"], result["error"]
    assert (paths.models / "sutra-ai-q4_k_m.gguf").is_file()
    assert (paths.models / "whisper" / "ggml-small-q5_1.bin").is_file()
    assert (paths.models / "piper" / "hi_IN-pratham-medium.onnx.json").is_file()
    assert (paths.models / "wakeword" / "hey_jarvis.onnx").is_file()
    assert am.piper_path(paths) is not None
    assert not list(paths.cache.glob("*.zip"))                     # archives are removed after unpacking
    assert deps.installed_llm(paths) == paths.models / "sutra-ai-q4_k_m.gguf"
    status = result["status"]
    assert status["ready"] and {c["id"] for c in status["components"]} == set(deps.COMPONENTS)
    steps = [e["step"] for e in events if e["type"] == "deps.progress"]
    for step in (deps.STEP_CORE, deps.STEP_STT, deps.STEP_TTS, deps.STEP_WAKE, deps.STEP_VERIFY):
        assert step in steps
    pct = [e["percent"] for e in events if e["type"] == "deps.progress"]
    assert pct == sorted(pct) and pct[-1] == 100
    assert events[-1]["type"] == "deps.done" and events[-1]["ok"]
    assert "qwen" not in json.dumps(events).lower()

    # A second run trusts files whose size and time match what was recorded: nothing is downloaded again.
    hub.requests.clear()
    assert asyncio.run(installer(paths, settings, hub, []).run())["ok"]
    assert [str(r.url) for r in hub.requests] == [DRIVE]


def test_damaged_file_is_reported_by_verify_and_fixed_by_repair(tmp_path, monkeypatch):
    monkeypatch.setenv("SUTRA_MANIFEST_URL", DRIVE)
    paths, hub = Paths(tmp_path / "data"), FakeHub()
    full_manifest(tmp_path, hub)
    settings: dict = {}
    assert asyncio.run(installer(paths, settings, hub, []).run())["ok"]
    voice = paths.models / "piper" / "en_US-ryan-medium.onnx"
    voice.write_bytes(b"corrupted")

    report = asyncio.run(installer(paths, settings, hub, []).verify())
    assert not report["ok"] and any("en_US-ryan-medium.onnx: damaged" in p for p in report["problems"])

    assert asyncio.run(installer(paths, settings, hub, []).run(repair=True))["ok"]
    assert voice.read_bytes() == b"en-onnx"
    assert asyncio.run(installer(paths, settings, hub, []).verify())["ok"]


def test_checksum_mismatch_on_drive_explains_sharing(tmp_path, monkeypatch):
    monkeypatch.setenv("SUTRA_MANIFEST_URL", DRIVE)
    paths, hub, events = Paths(tmp_path / "data"), FakeHub(), []
    good = b"jarvis"
    url = "https://drive.google.com/file/d/WAKEFILE123456/view"
    hub.add("https://drive.usercontent.google.com/download?id=WAKEFILE123456&export=download&confirm=t",
            b"<html>virus scan warning</html>")
    hub.add(DRIVE, json.dumps({"files": [{"kind": "wake", "name": "hey_jarvis.onnx", "url": url,
                                          "sha256": sha(good)}]}).encode())
    result = asyncio.run(installer(paths, {}, hub, events).run())
    assert not result["ok"] and "Checksum mismatch" in result["error"] and "Anyone with the link" in result["error"]
    assert not (paths.models / "wakeword" / "hey_jarvis.onnx").exists()


def test_no_manifest_falls_back_to_builtin_sources(tmp_path, monkeypatch):
    monkeypatch.delenv("SUTRA_MANIFEST_URL", raising=False)
    paths, hub, events = Paths(tmp_path / "data"), FakeHub(), []
    from core.voice import model_url as whisper_url
    from core.voice_input import FEATURE_FILES, JARVIS_FILE, feature_url
    from core.voice_output import VOICES, voice_urls

    hub.add(am.default_model_url("Q4_K_M"), gguf_bytes(tmp_path))
    hub.add(whisper_url("small-q5_1"), b"w" * 50)
    hub.add("https://gh.test/piper_windows_amd64.zip", piper_zip())
    for name in VOICES:
        for u in voice_urls(name):
            hub.add(u, b"v")
    for name in FEATURE_FILES:
        hub.add(feature_url(name), b"f")
    hub.add(feature_url(JARVIS_FILE[0]), b"j")
    monkeypatch.setattr("core.voice_input.FEATURE_FILES", {n: sha(b"f") for n in FEATURE_FILES})
    monkeypatch.setattr(am, "FEATURE_FILES", {n: sha(b"f") for n in FEATURE_FILES})
    monkeypatch.setattr(am, "JARVIS_FILE", (JARVIS_FILE[0], sha(b"j")))
    monkeypatch.setitem(am.PIPER_ASSET, False, am.PIPER_ASSET[True])   # the fake hub only serves the zip

    result = asyncio.run(installer(paths, {}, hub, events).run())
    assert result["ok"], result["error"]
    assert (paths.models / bootstrap.SUTRA_MODEL_FILE).is_file()
    assert result["status"]["source"] == "builtin" and not result["status"]["manifest_configured"]
    assert deps.STEP_CORE in {e.get("step") for e in events}


def test_status_lists_missing_components(tmp_path):
    paths = Paths(tmp_path / "data")
    inst = installer(paths, {}, FakeHub(), [])
    status = inst.status()
    assert not status["ready"] and status["manifest_key"] == "MANIFEST_URL"
    assert status["manifest_file"] == "engine/core/app_config.py"
    missing = {c["id"] for c in status["components"] if not c["installed"]}
    assert {"core", "voice_input", "voice_output", "wake_word"} <= missing
    skip = installer(paths, {"skip_local_llm": True}, FakeHub(), []).status()
    core = next(c for c in skip["components"] if c["id"] == "core")
    assert core["installed"] and not core["required"]
    assert VOICE_MODELS  # the speech model table the status reads


def test_dependency_api(client, monkeypatch):
    monkeypatch.delenv("SUTRA_MANIFEST_URL", raising=False)
    r = client.get("/api/dependencies", headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["manifest_configured"] is False and body["running"] is False and body["ready"] is False
    assert client.post("/api/dependencies/cancel", headers=H).json() == {"cancelled": False}
    v = client.post("/api/dependencies/verify", headers=H).json()
    assert v["ok"] is False and v["problems"]


def test_new_settings_are_validated():
    from core.settings_schema import SettingError, defaults, validate

    d = defaults()
    assert d["llm_url"] == "" and d["accent_color"] == "#e2a84b" and d["speech_rate"] == 1.0
    assert validate({"accent_color": "#AABBCC"})["accent_color"] == "#aabbcc"
    assert validate({"llm_url": ""})["llm_url"] == ""
    assert validate({"ui_density": "compact", "animations": "off", "response_style": "concise"})
    for bad in ({"accent_color": "red"}, {"font_scale": 3}, {"speech_rate": 0.2}, {"llm_temperature": 2},
                {"mic_device_id": "a\nb"}):
        with pytest.raises(SettingError):
            validate(bad)


def test_engine_temperature_and_response_style_follow_settings(tmp_path):
    from core.llm_lifecycle import LlmLifecycle

    settings = {"llm_temperature": 0.7, "response_style": "concise"}
    llm = LlmLifecycle(server_path=lambda: None, model_path=lambda: tmp_path / "m.gguf",
                       settings=lambda: settings, log_dir=tmp_path)
    assert llm.answer_temperature() == 0.7 and "short" in llm.style_note()
    settings.update(llm_temperature="x", response_style="balanced")
    assert llm.answer_temperature() == 0.2 and llm.style_note() == ""
