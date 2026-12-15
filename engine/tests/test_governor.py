"""Resource Governor: hardware profiles, the low-RAM bypass and the llama-server launch plan."""
import json

from core import gguf, governor, hardware, llm_lifecycle
from core.governor import Governor, Machine
from core.llm_lifecycle import plan_launch
from core.settings_schema import SettingError, validate

import pytest


def hw(total_gb=16, free_mb=8000, cores=8, gpus=()):
    return hardware.Hardware(physical_cores=cores, logical_cores=cores * 2, total_ram_mb=int(total_gb * 1024),
                             available_ram_mb=free_mb, gpus=gpus)


def gov(settings=None, scan=None, monkeypatch=None, env=None):
    return Governor(lambda: settings or {}, hw_scan=scan or (lambda: hw()))


def test_profiles_follow_ram_and_vram(monkeypatch):
    monkeypatch.delenv("SUTRA_HW_PROFILE", raising=False)
    assert governor.pick(Machine(8 * 1024, 4, 6 * 1024))[0] == "lite"          # under 10 GB RAM
    assert governor.pick(Machine(32 * 1024, 8, 0))[0] == "lite"                 # integrated graphics only
    assert governor.pick(Machine(12 * 1024, 6, 6 * 1024))[0] == "balanced"      # 10-16 GB
    assert governor.pick(Machine(32 * 1024, 8, 3 * 1024))[0] == "balanced"      # under 4 GB VRAM
    assert governor.pick(Machine(16 * 1024, 8, 6 * 1024))[0] == "performance"
    perf = governor.build("performance", Machine(32 * 1024, 8, 12 * 1024), "x")
    assert (perf.quant, perf.ctx_size, perf.gpu_layers, perf.flash_attn, perf.unload_seconds) == \
        ("Q5_K_M", 4096, 99, "on", 60)
    lite = governor.build("lite", Machine(8 * 1024, 4, 0), "x")
    assert (lite.quant, lite.ctx_size, lite.cache_type, lite.whisper_model, lite.unload_seconds, lite.threads) == \
        ("Q3_K_M", 2048, "q8_0", "base-q5_1", 20, 2)
    assert governor.threads_for(1) == 1 and governor.threads_for(12) == 10


def test_shell_measurement_wins_over_engine_scan(monkeypatch):
    monkeypatch.setenv("SUTRA_HW_PROFILE", json.dumps({"total_ram_mb": 32768, "physical_cores": 12,
                                                       "vram_mb": 8192, "gpu_name": "Radeon RX 7600"}))
    g = Governor(lambda: {}, hw_scan=lambda: hw(total_gb=8))
    prof = g.profile()
    assert prof.name == "performance" and prof.threads == 10
    assert g.status()["machine"]["gpu_name"] == "Radeon RX 7600"


def test_settings_override_and_low_ram_bypass(monkeypatch):
    monkeypatch.setenv("SUTRA_HW_PROFILE", json.dumps({"total_ram_mb": 16384, "physical_cores": 8, "vram_mb": 4096}))
    assert Governor(lambda: {}, hw_scan=lambda: hw()).profile().name == "balanced"
    assert Governor(lambda: {"performance_profile": "lite"}, hw_scan=lambda: hw()).profile().name == "lite"
    ok, _ = Governor(lambda: {}, hw_scan=lambda: hw(free_mb=6000)).local_llm_allowed()
    assert ok
    ok, why = Governor(lambda: {}, hw_scan=lambda: hw(free_mb=900)).local_llm_allowed()
    assert not ok and "900 MB" in why
    ok, why = Governor(lambda: {"performance_profile": "lite"}, hw_scan=lambda: hw()).local_llm_allowed()
    assert not ok and "Lite" in why
    ok, why = Governor(lambda: {"skip_local_llm": True}, hw_scan=lambda: hw()).local_llm_allowed()
    assert not ok and "cloud" in why


def test_launch_plan_uses_profile(tmp_path):
    model = tmp_path / "m.gguf"
    gguf.write_minimal(model, block_count=28, padding=4096)
    lite = governor.build("lite", Machine(8 * 1024, 4, 0), "x")
    plan = plan_launch(model, 5555, hw(cores=4), {}, profile=lite)
    a = plan.args
    assert plan.ctx_size == 2048 and plan.threads == 2 and plan.gpu_layers == 0
    assert a[a.index("--cache-type-k") + 1] == "q8_0" and a[a.index("--cache-type-v") + 1] == "q8_0"
    assert "--no-mmap" not in a and a[-1] == "--jinja"
    perf = governor.build("performance", Machine(32 * 1024, 8, 8192), "x")
    plan = plan_launch(model, 5555, hw(), {"llm_ctx_size": 3072}, profile=perf)
    assert plan.gpu_layers == 99 and plan.ctx_size == 3072            # a set value wins over the profile
    assert plan.args[plan.args.index("--flash-attn") + 1] == "on" and "--cache-type-k" not in plan.args


def test_cooldown_follows_profile(tmp_path):
    prof = governor.build("balanced", Machine(12 * 1024, 6, 2048), "x")
    llm = llm_lifecycle.LlmLifecycle(server_path=lambda: None, model_path=lambda: None, settings=lambda: {},
                                     log_dir=tmp_path, profile=lambda: prof)
    assert llm._cooldown() == 45
    llm2 = llm_lifecycle.LlmLifecycle(server_path=lambda: None, model_path=lambda: None,
                                      settings=lambda: {"llm_cooldown_seconds": 90}, log_dir=tmp_path)
    assert llm2._cooldown() == 60


def test_settings_validation():
    assert validate({"llm_ctx_size": 0, "llm_cooldown_seconds": 0}) == {"llm_ctx_size": 0, "llm_cooldown_seconds": 0}
    assert validate({"performance_profile": "lite", "skip_local_llm": True})["performance_profile"] == "lite"
    with pytest.raises(SettingError):
        validate({"llm_cooldown_seconds": 5})
    with pytest.raises(SettingError):
        validate({"performance_profile": "turbo"})
