"""Asset manager: profile-matched catalog, resumable verified downloads, release unpacking, voice removal."""
import asyncio
import hashlib
import io
import json
import os
import zipfile
from types import SimpleNamespace

import httpx
import pytest

from core import asset_manager as am
from core import bootstrap


def profile(name="balanced", quant="Q4_K_M", whisper="small-q5_1"):
    return lambda: SimpleNamespace(name=name, quant=quant, whisper_model=whisper)


def piper_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("piper/piper" + am.EXE, b"binary")
        zf.writestr("piper/espeak-ng-data/phontab", b"x")
    return buf.getvalue()


class FakeHub:
    """Serves Hugging Face files (with LFS sha256 in the tree API) and GitHub releases."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.requests: list[httpx.Request] = []
        self.fail_after: dict[str, int] = {}

    def add(self, url: str, data: bytes):
        self.files[url] = data

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url.startswith("https://api.github.com/repos/"):
            repo = url.split("/repos/")[1].split("/releases")[0]
            name = "piper_windows_amd64.zip" if os.name == "nt" else "piper_linux_x86_64.tar.gz"
            if repo == am.PIPER_REPO:
                name = "piper_windows_amd64.zip"
            return httpx.Response(200, json={"assets": [{"name": name, "browser_download_url": f"https://gh.test/{name}"}]})
        if url.startswith("https://huggingface.co/api/models/"):
            path = url.split("/api/models/")[1]
            repo = "/".join(path.split("/")[:2])
            folder = path.split("/tree/main")[1].lstrip("/")
            entries = []
            for full, data in self.files.items():
                prefix = f"https://huggingface.co/{repo}/resolve/main/"
                if full.startswith(prefix):
                    rel = full[len(prefix):]
                    if (rel.rsplit("/", 1)[0] if "/" in rel else "") == folder:
                        entries.append({"path": rel, "lfs": {"oid": hashlib.sha256(data).hexdigest()}})
            return httpx.Response(200, json=entries)
        data = self.files.get(url)
        if data is None:
            return httpx.Response(404)
        start = 0
        rng = request.headers.get("range")
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
        body = data[start:]
        cut = self.fail_after.pop(url, None)
        if cut is not None:
            body = body[:cut]
            headers = {"content-length": str(len(data) - start)}
            if start:
                headers["content-range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
            return httpx.Response(206 if start else 200, content=body, headers=headers)
        headers = {"content-length": str(len(body))}
        if start:
            headers["content-range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
            return httpx.Response(206, content=body, headers=headers)
        return httpx.Response(200, content=body, headers=headers)


def manager(paths, settings=None, prof=None, hub=None, events=None):
    hub = hub or FakeHub()

    async def emit(msg):
        if events is not None:
            events.append(msg)

    client = httpx.AsyncClient(transport=httpx.MockTransport(hub.handler), follow_redirects=True)
    return am.AssetManager(paths, lambda: settings or {}, prof or profile(), emit=emit, client=client), hub


def test_catalog_follows_profile_and_skip_toggle(paths):
    lite, _ = manager(paths, prof=profile("lite", "Q3_K_M", "base-q5_1"))
    items = {a.id: a for a in lite.catalog()}
    assert items["whisper-model"].files[0][1].name == "ggml-base-q5_1.bin"
    assert items["llm"].files[0][0] == bootstrap.BUILTIN_MODELS["Q3_K_M"][0]
    assert items["llm"].files[0][1].name == "sutra-ai-q3_k_m.gguf" and items["llm"].label == "Sutra AI Core, Sutra AI (Lite)"
    perf, _ = manager(paths, prof=profile("performance", "Q5_K_M", "small-q5_1"))
    assert {a.id: a for a in perf.catalog()}["llm"].files[0][1].name == "sutra-ai-q5_k_m.gguf"
    skip, _ = manager(paths, settings={"skip_local_llm": True})
    assert "llm" not in {a.id for a in skip.catalog()}
    plan = skip.plan()
    assert "voice:hi_IN-pratham-medium" in plan["recommended"]
    assert "voice:hi_IN-rohan-medium" not in plan["recommended"]          # extra voices are opt-in
    assert plan["skip_local_llm"] is True


def test_settings_voice_model_overrides_profile(paths):
    m, _ = manager(paths, settings={"voice_model": "base"}, prof=profile("performance", "Q4_K_M", "small-q5_1"))
    assert {a.id: a for a in m.catalog()}["whisper-model"].files[0][1].name == "ggml-base.bin"
    assert bootstrap.whisper_choice({}, "base-q5_1") == "base-q5_1"
    assert bootstrap.whisper_choice({"voice_model": "auto"}, None) == "base-q5_1"


def test_install_voice_resumes_and_verifies_sha(paths):
    events: list = []
    m, hub = manager(paths, events=events)
    onnx_url, cfg_url = am.voice_urls("hi_IN-rohan-medium")
    payload = os.urandom(300_000)
    hub.add(onnx_url, payload)
    hub.add(cfg_url, json.dumps({"audio": {"sample_rate": 22050}}).encode())
    hub.fail_after[onnx_url] = 120_000                      # the first attempt drops mid-file
    results = asyncio.run(m.install(["voice:hi_IN-rohan-medium"]))
    assert results == {"voice:hi_IN-rohan-medium": "ok"}
    dest = am.piper_voices_dir(paths) / "hi_IN-rohan-medium.onnx"
    assert dest.read_bytes() == payload
    ranged = [r for r in hub.requests if r.headers.get("range")]
    assert ranged and ranged[0].headers["range"].startswith("bytes=120000-")
    assert any(e["status"] == "downloading" for e in events) and events[-1]["status"] == "ok"


def test_bad_sha_is_rejected_and_file_not_moved_into_place(paths):
    m, hub = manager(paths)
    url = am.whisper_url("small-q5_1")
    hub.add(url, b"real model bytes")

    real = hub.handler

    def tamper(request):
        resp = real(request)
        if str(request.url) == url:
            return httpx.Response(200, content=b"tampered bytes!!", headers={"content-length": "16"})
        return resp

    m.client = httpx.AsyncClient(transport=httpx.MockTransport(tamper))
    results = asyncio.run(m.install(["whisper-model"]))
    assert results["whisper-model"] != "ok"
    assert not (paths.models / "whisper" / "ggml-small-q5_1.bin").exists()


def test_piper_release_zip_unpacks_and_is_found(paths):
    m, hub = manager(paths)
    hub.add("https://gh.test/piper_windows_amd64.zip", piper_zip())
    if os.name != "nt":
        am.PIPER_ASSET[False] = am.PIPER_ASSET[True]       # the fake hub only serves the zip
    try:
        results = asyncio.run(m.install(["piper"]))
    finally:
        am.PIPER_ASSET[False] = r"^piper_linux_x86_64\.tar\.gz$"
    assert results == {"piper": "ok"}
    assert am.piper_path(paths) is not None
    assert not list(paths.cache.glob("*.zip"))


def test_tar_extract_refuses_escape(tmp_path):
    import tarfile

    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tf:
        info = tarfile.TarInfo("../evil.txt")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(am.AssetError):
        am.safe_extract_tar(bad, tmp_path / "out")
    link = tmp_path / "link.tar.gz"
    with tarfile.open(link, "w:gz") as tf:
        info = tarfile.TarInfo("piper/lib.so")
        info.type = tarfile.SYMTYPE
        info.linkname = "../../etc/passwd"
        tf.addfile(info)
    with pytest.raises(am.AssetError):
        am.safe_extract_tar(link, tmp_path / "out2")


def test_remove_only_extra_unselected_voices(paths):
    m, _ = manager(paths, settings={"voice_hi": "hi_IN-priyamvada-medium"})
    vdir = am.piper_voices_dir(paths)
    vdir.mkdir(parents=True)
    for name in ("hi_IN-rohan-medium", "hi_IN-priyamvada-medium", "hi_IN-pratham-medium"):
        for f in am.voice_files(name):
            (vdir / f).write_bytes(b"x" * 1024)
    out = m.remove_voice("voice:hi_IN-rohan-medium")
    assert out["removed"] and not (vdir / "hi_IN-rohan-medium.onnx").exists()
    with pytest.raises(am.AssetError):
        m.remove_voice("voice:hi_IN-priyamvada-medium")     # selected
    with pytest.raises(am.AssetError):
        m.remove_voice("voice:hi_IN-pratham-medium")        # default
    with pytest.raises(am.AssetError):
        m.remove_voice("llm")


def test_unknown_asset_and_concurrent_install(paths):
    m, _ = manager(paths)
    with pytest.raises(am.AssetError):
        asyncio.run(m.install(["nope"]))
    m.running = "llm"
    with pytest.raises(am.AssetError):
        asyncio.run(m.install(["piper"]))


def test_bootstrap_check_respects_skip_and_profile_default(paths):
    reqs = {r.id: r for r in bootstrap.check(paths, {"skip_local_llm": True})}
    assert reqs["model"].status == "not_needed" and not reqs["model"].required
    reqs = {r.id: r for r in bootstrap.check(paths, {}, llm_default=am.default_model_url("Q3_K_M"))}
    assert "sutra-ai-q3_k_m.gguf" in reqs["model"].detail and reqs["model"].label == "Sutra AI Core"
