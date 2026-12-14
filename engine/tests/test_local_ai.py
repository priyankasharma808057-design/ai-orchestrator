"""Phase 2: downloader, GGUF reader, hardware caps, local model lifecycle, Watchdog, setup checks."""
import asyncio
import hashlib
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from core import bootstrap, downloader, gguf, hardware, llm_lifecycle
from core.llm_lifecycle import LlmLifecycle, LlmUnavailable, compute_gpu_layers, extract_json, plan_launch
from core.watchdog import (PreferenceTracker, Redactor, Watchdog, diff_facts, error_lines, trim_log,
                           validate_report)
from db.database import Database
from tests.fakes import RangeServer, fake_llama_prefix

PAYLOAD = bytes(range(256)) * 4096  # 1 MiB
SHA = hashlib.sha256(PAYLOAD).hexdigest()


# --- downloader -------------------------------------------------------------------
def test_download_full_and_verified(tmp_path):
    events = []

    async def on_progress(p):
        events.append(p.to_dict())

    with RangeServer(PAYLOAD) as srv:
        dest = tmp_path / "m.gguf"
        result = asyncio.run(downloader.download(srv.url, dest, download_id="x", expected_sha256=SHA,
                                                 on_progress=on_progress))
    assert dest.read_bytes() == PAYLOAD
    assert result.status == "done" and result.sha256 == SHA
    assert not (tmp_path / "m.gguf.part").exists()
    assert events[-1]["status"] == "done" and events[-1]["percent"] == 100.0


def test_download_resumes_from_part_file(tmp_path):
    dest = tmp_path / "m.gguf"
    (tmp_path / "m.gguf.part").write_bytes(PAYLOAD[:300_000])
    with RangeServer(PAYLOAD) as srv:
        result = asyncio.run(downloader.download(srv.url, dest, download_id="x", expected_sha256=SHA))
        assert srv.requests[0]["range"] == "bytes=300000-"
    assert result.resumed_from == 300_000
    assert dest.read_bytes() == PAYLOAD


def test_download_recovers_from_dropped_connection(tmp_path, monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(downloader.asyncio, "sleep", lambda *_a: real_sleep(0))
    dest = tmp_path / "m.gguf"
    with RangeServer(PAYLOAD, drop_after=200_000) as srv:
        asyncio.run(downloader.download(srv.url, dest, download_id="x", expected_sha256=SHA))
        assert len(srv.requests) >= 2 and srv.requests[1]["range"].startswith("bytes=")
    assert dest.read_bytes() == PAYLOAD


def test_download_restarts_when_server_ignores_range(tmp_path):
    dest = tmp_path / "m.gguf"
    (tmp_path / "m.gguf.part").write_bytes(b"garbage" * 100)
    with RangeServer(PAYLOAD, ignore_range=True) as srv:
        asyncio.run(downloader.download(srv.url, dest, download_id="x", expected_sha256=SHA))
    assert dest.read_bytes() == PAYLOAD


def test_download_rejects_bad_checksum(tmp_path):
    with RangeServer(PAYLOAD) as srv:
        with pytest.raises(downloader.DownloadError, match="Checksum mismatch"):
            asyncio.run(downloader.download(srv.url, tmp_path / "m.gguf", download_id="x", expected_sha256="0" * 64))
    assert not (tmp_path / "m.gguf").exists() and not (tmp_path / "m.gguf.part").exists()


def test_download_cancel_keeps_part(tmp_path):
    cancel = asyncio.Event()

    async def on_progress(p):
        if p.downloaded > 0:
            cancel.set()

    with RangeServer(PAYLOAD * 4) as srv:
        with pytest.raises(downloader.DownloadCancelled):
            asyncio.run(downloader.download(srv.url, tmp_path / "m.gguf", download_id="x", cancel=cancel,
                                            on_progress=on_progress))
    assert (tmp_path / "m.gguf.part").exists()


def test_download_refuses_non_http(tmp_path):
    with pytest.raises(downloader.DownloadError):
        asyncio.run(downloader.download("file:///etc/passwd", tmp_path / "x", download_id="x"))


def test_filename_from_url():
    assert downloader.filename_from_url("https://h/x/resolve/main/qwen2.5-3b-q4_k_m.gguf?download=1") == \
        "qwen2.5-3b-q4_k_m.gguf"
    assert downloader.filename_from_url("https://h/") == "download.bin"


# --- gguf & hardware ---------------------------------------------------------------
def test_gguf_reader(tmp_path):
    path = tmp_path / "m.gguf"
    gguf.write_minimal(path, arch="qwen2", block_count=36, context_length=32768, name="Qwen test")
    info = gguf.read_info(path)
    assert (info.architecture, info.block_count, info.context_length, info.name) == ("qwen2", 36, 32768, "Qwen test")
    bad = tmp_path / "bad.gguf"
    bad.write_bytes(b"NOPE" + b"\0" * 20)
    with pytest.raises(gguf.GgufError):
        gguf.read_info(bad)


def test_gpu_layer_sizing():
    assert compute_gpu_layers(free_vram_mb=0, model_mb=2000, block_count=36) == 0
    assert compute_gpu_layers(free_vram_mb=8000, model_mb=2000, block_count=36) == 37   # all fits
    partial = compute_gpu_layers(free_vram_mb=1800, model_mb=2000, block_count=36)
    assert 0 < partial < 37
    assert compute_gpu_layers(free_vram_mb=500, model_mb=2000, block_count=36) == 0     # below reserve
    assert compute_gpu_layers(free_vram_mb=8000, model_mb=2000, block_count=None) == 0


def test_nvidia_smi_parse():
    gpus = hardware.parse_nvidia_smi("NVIDIA RTX 3060, 12288, 10240\nbad line\n")
    assert gpus == [hardware.GpuInfo("NVIDIA RTX 3060", 12288, 10240)]


def test_launch_plan_caps(tmp_path):
    model = tmp_path / "m.gguf"
    gguf.write_minimal(model, block_count=28, padding=4096)
    hw = hardware.Hardware(physical_cores=8, logical_cores=16, total_ram_mb=16000, available_ram_mb=8000, gpus=())
    plan = plan_launch(model, 5555, hw, {"llm_ctx_size": 99999})
    assert plan.threads == 4                      # <= 50% of physical cores
    assert plan.ctx_size == 4096                  # hard max
    assert plan.gpu_layers == 0                   # no GPU
    assert "--no-mmap" not in plan.args and "--mlock" not in plan.args
    assert plan.args[plan.args.index("--host") + 1] == "127.0.0.1"
    hw1 = hardware.Hardware(physical_cores=1, logical_cores=2, total_ram_mb=4000, available_ram_mb=2000, gpus=())
    assert plan_launch(model, 1, hw1, {}).threads == 1


def test_extract_json_tolerates_fences():
    assert extract_json('```json\n{"a": {"b": "}"}}\n```') == {"a": {"b": "}"}}
    assert extract_json('noise {"x": 1} trailing') == {"x": 1}
    with pytest.raises(ValueError):
        extract_json("no json here")


# --- lifecycle ----------------------------------------------------------------------
def _lifecycle(tmp_path, *, cooldown=0.2, events=None):
    model = tmp_path / "models" / "m.gguf"
    model.parent.mkdir(parents=True, exist_ok=True)
    gguf.write_minimal(model)
    server = tmp_path / "bin" / "llama-server"
    server.parent.mkdir(parents=True, exist_ok=True)
    server.write_text("placeholder")

    async def emit(e):
        if events is not None:
            events.append(e)

    return LlmLifecycle(server_path=lambda: server, model_path=lambda: model,
                        settings=lambda: {"llm_cooldown_seconds": cooldown}, log_dir=tmp_path / "logs",
                        emit=emit, command_prefix=fake_llama_prefix()), model


def test_lifecycle_spawns_on_demand_and_unloads(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_lifecycle, "MIN_COOLDOWN", 0.1)
    events = []
    llm, model = _lifecycle(tmp_path, events=events)

    async def scenario():
        assert not llm.running                       # nothing at boot
        data, usage = await llm.chat_json("sys", "user")
        assert data["summary"] == "fake slm summary" and usage["input_tokens"] == 50
        assert llm.running and llm.status()["unload_pending"]
        # Back-to-back use during the cooldown reuses the warm server.
        await llm.chat_json("sys", "again")
        assert llm.started_count == 1
        await asyncio.sleep(0.6)
        assert not llm.running                       # unloaded after the cooldown
        args = json.loads((model.parent / "args.json").read_text())
        assert "--threads" in args and "--ctx-size" in args
        await llm.shutdown()

    asyncio.run(scenario())
    states = [e["state"] for e in events if e["type"] == "llm.state"]
    assert states[:2] == ["starting", "ready"] and states[-1] == "stopped"


def test_lifecycle_refcount_holds_server(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_lifecycle, "MIN_COOLDOWN", 0.1)
    llm, _ = _lifecycle(tmp_path)

    async def scenario():
        await llm.acquire()
        await llm.acquire()
        await llm.release()
        await asyncio.sleep(0.4)
        assert llm.running                           # one holder left
        await llm.release()
        await asyncio.sleep(0.5)
        assert not llm.running

    asyncio.run(scenario())


def test_lifecycle_unavailable_without_model(tmp_path):
    llm = LlmLifecycle(server_path=lambda: None, model_path=lambda: None, settings=dict, log_dir=tmp_path)
    assert llm.available()[0] is False
    with pytest.raises(LlmUnavailable):
        asyncio.run(llm.acquire())


# --- watchdog -----------------------------------------------------------------------
def test_redactor_masks_and_restores():
    text = ("OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz123456\n"
            "db: postgres://admin:hunter2pass@db.local/x\nmail bob@example.com\n"
            "Authorization: Bearer abcdefghijklmnop1234567890\ncard 4111 1111 1111 1111\n"
            "phone? no. version 1234567890123 is not a card\n")
    r = Redactor().redact(text)
    assert "sk-proj" not in r.text and "hunter2pass" not in r.text and "bob@example.com" not in r.text
    assert "4111 1111 1111 1111" not in r.text and "1234567890123" in r.text
    assert "[REDACTED_SECRET_1]" in r.text and r.secret_count >= 3
    assert Redactor.unredact(r.text, r.mapping) == text


def test_pregate_skips_llm_for_clean_success():
    wd = Watchdog(llm=None)
    rep = asyncio.run(wd.inspect_command(worker="w1", command="npm test", exit_code=0, output="5 passed\n"))
    assert rep["source"] == "pregate" and rep["status"] == "success" and rep["needs_guide"] is False
    assert "5 passed" in rep["summary"]
    assert len(Watchdog.for_guide(rep)) < 300


def test_failure_without_slm_uses_fallback():
    wd = Watchdog(llm=None)
    out = "line\n" * 200 + "Traceback (most recent call last):\nValueError: boom\n"
    rep = asyncio.run(wd.inspect_command(worker="w1", command="python x.py", exit_code=1, output=out))
    assert rep["source"] == "fallback" and rep["status"] == "error" and rep["needs_guide"]
    assert "Traceback" in rep["summary"] or "ValueError" in rep["summary"]


def test_secret_in_output_never_pregated():
    wd = Watchdog(llm=None)
    rep = asyncio.run(wd.inspect_command(worker="w", command="cat .env", exit_code=0,
                                         output="API_KEY=supersecretvalue123\n"))
    assert rep["source"] == "fallback" and "supersecretvalue123" not in rep["summary"]


class FakeLlm:
    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def available(self):
        return True, "ok"

    async def chat_json(self, system, user, **_kw):
        self.prompts.append(user)
        return self.reply, {"input_tokens": 10, "output_tokens": 5, "latency_ms": 1}


def test_slm_path_redacts_before_model_and_validates():
    fake = FakeLlm({"worker": "w", "status": "success", "risk_level": "green", "summary": "built", "needs_guide": False})
    wd = Watchdog(llm=fake)
    out = "token=ghp_abcdefghijklmnopqrstuvwxyz0123456789\n" + "log\n" * 100
    rep = asyncio.run(wd.inspect_command(worker="w", command="rm -rf build", exit_code=2, output=out))
    assert "ghp_" not in fake.prompts[0]
    assert rep["source"] == "slm" and rep["status"] == "error"      # non-zero exit can't be "success"
    assert rep["risk_level"] == "red"                                 # scanner risk wins over the SLM's


def test_bad_slm_json_falls_back():
    wd = Watchdog(llm=FakeLlm({"status": "great"}))
    rep = asyncio.run(wd.inspect_command(worker="w", command="make", exit_code=1, output="x\n" * 100))
    assert rep["source"] == "fallback"


def test_trim_log_keeps_head_tail_and_errors():
    lines = [f"line {i}" for i in range(500)]
    lines[250] = "ERROR: database locked"
    trimmed = trim_log("\n".join(lines))
    assert "line 0" in trimmed and "line 499" in trimmed and "ERROR: database locked" in trimmed
    assert "line 100" not in trimmed
    assert error_lines("ok\nnpm ERR! code E404\n") == ["npm ERR! code E404"]


def test_diff_facts_flags_risk():
    diff = ("--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1,2 @@\n-x = 1\n+x = 2\n+shutil.rmtree('/')\n"
            "--- a/old.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-bye\n"
            "--- a/../secrets.txt\n+++ b/../secrets.txt\n")
    facts = diff_facts(diff)
    assert facts.deleted_files == ["old.txt"] and facts.outside == ["../secrets.txt"]
    assert facts.risky_lines and facts.risk == "red"
    rep = asyncio.run(Watchdog(llm=None).inspect_diff(worker="w", diff=diff))
    assert rep["status"] == "blocked" and rep["risk_level"] == "red"


def test_validate_report():
    ok = validate_report({"status": "success", "risk_level": "green", "summary": "x" * 500}, "w")
    assert ok["needs_guide"] is False and len(ok["summary"]) <= 200
    with pytest.raises(ValueError):
        validate_report({"status": "success", "risk_level": "purple"}, "w")


def test_preference_capture(tmp_path):
    db = Database(tmp_path / "db.sqlite")
    db.execute("INSERT INTO projects(id, name, root_path) VALUES('p', 'P', '/tmp/p')")
    prefs = PreferenceTracker(db)
    assert prefs.record("p", "Use tabs, not spaces, in Python files") is None
    offer = prefs.record("p", "use tabs not spaces in python files!")
    assert offer and offer["count"] == 2
    assert prefs.rules("p") == []                       # nothing saved until accepted
    assert prefs.accept("p", offer["signal_id"]) == ["use tabs not spaces in python files!"]
    assert prefs.remove_rule("p", "use tabs not spaces in python files!") == []
    db.close()


# --- setup checks ---------------------------------------------------------------------
def test_setup_check_reports_missing(paths):
    reqs = {r.id: r for r in bootstrap.check(paths, {})}
    assert reqs["model"].status == "missing" and reqs["llama"].status in ("missing", "ok")
    if not bootstrap.IS_WINDOWS:
        assert reqs["webview2"].status == "not_needed"
    summary = bootstrap.summary(list(reqs.values()))
    assert "model" in summary["missing"] and summary["ready"] is False


def test_safe_extract_blocks_zip_slip(tmp_path):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../outside.txt", "x")
    with pytest.raises(bootstrap.SetupError):
        bootstrap.safe_extract(archive, tmp_path / "out")
    assert not (tmp_path / "outside.txt").exists()


def test_release_asset_and_hf_sha_lookup():
    sha = "a" * 64

    def handler(req: httpx.Request) -> httpx.Response:
        if "releases/latest" in str(req.url):
            return httpx.Response(200, json={"assets": [
                {"name": "MinGit-2.47.1-busybox-64-bit.zip", "browser_download_url": "https://x/busy.zip"},
                {"name": "MinGit-2.47.1-64-bit.zip", "browser_download_url": "https://x/mingit.zip"}]})
        if "/api/models/" in str(req.url):
            return httpx.Response(200, json=[{"path": "m-q4.gguf", "lfs": {"oid": sha, "size": 1}}])
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            name, url = await bootstrap.latest_asset_url(c, bootstrap.MINGIT_REPO, bootstrap.MINGIT_ASSET)
            got = await bootstrap.huggingface_sha256(c, "https://huggingface.co/org/repo/resolve/main/m-q4.gguf")
            none = await bootstrap.huggingface_sha256(c, "https://example.com/m.gguf")
            return name, url, got, none

    assert asyncio.run(go()) == ("MinGit-2.47.1-64-bit.zip", "https://x/mingit.zip", sha, None)


def test_installer_downloads_model_with_progress(paths):
    model_bytes_path = paths.root / "src.gguf"
    gguf.write_minimal(model_bytes_path, padding=50_000)
    payload = model_bytes_path.read_bytes()
    events = []

    async def emit(e):
        events.append(e)

    with RangeServer(payload) as srv:
        settings = {"llm_url": srv.url, "llm_sha256": hashlib.sha256(payload).hexdigest()}
        installer = bootstrap.Installer(paths, settings, emit)
        results = asyncio.run(installer.run(["model"]))
    assert results == {"model": "ok"}
    assert bootstrap.model_file(paths, srv.url).read_bytes() == payload
    assert any(e.get("status") == "downloading" for e in events)
    assert {r.id: r.status for r in bootstrap.check(paths, settings)}["model"] == "ok"


def test_installer_rejects_non_gguf(paths):
    with RangeServer(b"<html>not a model</html>") as srv:
        installer = bootstrap.Installer(paths, {"llm_url": srv.url}, lambda e: asyncio.sleep(0))
        results = asyncio.run(installer.run(["model"]))
    assert "not a usable model" in results["model"]
    assert not bootstrap.model_file(paths, srv.url).exists()
