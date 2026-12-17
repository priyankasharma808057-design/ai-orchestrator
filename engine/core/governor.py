"""Resource Governor: one hardware profile decides how heavy the local AI may be.

The Tauri shell measures the machine once at launch (src-tauri/src/resource_governor.rs:
RAM, dedicated VRAM through DXGI, physical cores) and passes the result to the engine
as SUTRA_HW_PROFILE. The engine re-reads free RAM right before each decision, because
that is the number that changes.

Profiles (Settings > Performance can override the automatic pick):

| profile     | when                                   | Sutra AI | ctx  | KV cache | GPU        | voice model        | unload |
|-------------|----------------------------------------|----------|------|----------|------------|--------------------|--------|
| lite        | < 10 GB RAM, or no dedicated GPU       | Q3_K_M   | 2048 | q8_0     | CPU        | whisper base-q5_1  | 20 s   |
| balanced    | 10-16 GB RAM, or < 4 GB VRAM           | Q4_K_M   | 3072 | f16      | fits VRAM  | whisper small-q5_1 | 45 s   |
| performance | 16+ GB RAM and 6+ GB VRAM              | Q4/Q5    | 4096 | f16      | -ngl 99 -fa| whisper small-q5_1 | 60 s   |

Low-RAM bypass: in Lite, or whenever free RAM is under 1.5 GB, the command router
does not load Sutra AI Core at all and goes straight to Tier 0 (deterministic) or Tier 2
(the cloud Guider), so a busy laptop never starts paging.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from typing import Any

from core import hardware

log = logging.getLogger("engine.governor")

PROFILES = ("lite", "balanced", "performance")
LOW_RAM_BYPASS_MB = 1536
GB = 1024


@dataclass(frozen=True)
class Profile:
    name: str
    quant: str                 # Sutra AI Core quantization to download and run
    ctx_size: int
    cache_type: str | None     # -ctk/-ctv value, None = llama.cpp default (f16)
    gpu_layers: int | None     # None = size from free VRAM, 99 = offload everything
    flash_attn: str            # value for --flash-attn: on | auto
    whisper_model: str         # key in core.voice.VOICE_MODELS
    unload_seconds: int
    threads: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Machine:
    """What the shell measured (falls back to the engine's own scan off Windows)."""
    total_ram_mb: int
    physical_cores: int
    vram_mb: int               # dedicated VRAM of the best adapter, 0 = integrated or none
    gpu_name: str = ""

    @classmethod
    def from_env(cls, hw: hardware.Hardware) -> "Machine":
        raw = os.environ.get("SUTRA_HW_PROFILE", "")
        data: dict[str, Any] = {}
        if raw:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                log.warning("SUTRA_HW_PROFILE is not JSON; using the engine's own scan")
        nvidia_vram = max((g.total_mb for g in hw.gpus), default=0)
        return cls(
            total_ram_mb=int(data.get("total_ram_mb") or hw.total_ram_mb),
            physical_cores=int(data.get("physical_cores") or hw.physical_cores),
            vram_mb=max(int(data.get("vram_mb") or 0), nvidia_vram),
            gpu_name=str(data.get("gpu_name") or (hw.gpus[0].name if hw.gpus else "")),
        )


def threads_for(physical_cores: int) -> int:
    """Leave two physical cores to the desktop: max(1, physical - 2)."""
    return max(1, int(physical_cores) - 2)


def pick(machine: Machine) -> tuple[str, str]:
    ram_gb = machine.total_ram_mb / GB
    vram_gb = machine.vram_mb / GB
    if ram_gb < 10 or machine.vram_mb <= 0:
        why = f"{ram_gb:.0f} GB RAM" if ram_gb < 10 else "no dedicated graphics card"
        return "lite", why
    if ram_gb >= 16 and vram_gb >= 6:
        return "performance", f"{ram_gb:.0f} GB RAM and {vram_gb:.0f} GB VRAM"
    return "balanced", f"{ram_gb:.0f} GB RAM and {vram_gb:.1f} GB VRAM"


def build(name: str, machine: Machine, reason: str) -> Profile:
    threads = threads_for(machine.physical_cores)
    if name == "lite":
        return Profile("lite", "Q3_K_M", 2048, "q8_0", 0, "auto", "base-q5_1", 20, threads, reason)
    if name == "balanced":
        return Profile("balanced", "Q4_K_M", 3072, None, None, "auto", "small-q5_1", 45, threads, reason)
    quant = "Q5_K_M" if machine.vram_mb >= 8 * GB else "Q4_K_M"
    return Profile("performance", quant, 4096, None, 99, "on", "small-q5_1", 60, threads, reason)


class Governor:
    def __init__(self, settings, *, hw_scan=hardware.scan):
        self._settings = settings
        self._hw_scan = hw_scan

    def machine(self, hw: hardware.Hardware | None = None) -> Machine:
        return Machine.from_env(hw or self._hw_scan())

    def profile(self, hw: hardware.Hardware | None = None) -> Profile:
        machine = self.machine(hw)
        chosen = str(self._settings().get("performance_profile") or "auto")
        auto_name, why = pick(machine)
        if chosen in PROFILES:
            return build(chosen, machine, "chosen in Settings > Performance")
        return build(auto_name, machine, why)

    def local_llm_allowed(self, hw: hardware.Hardware | None = None) -> tuple[bool, str]:
        """Tier 1 may load Sutra AI Core only outside Lite, with 1.5 GB of RAM free, and when not skipped."""
        s = self._settings()
        if s.get("skip_local_llm"):
            return False, "Local AI is turned off (cloud Guider only)"
        hw = hw or self._hw_scan()
        prof = self.profile(hw)
        if prof.name == "lite":
            return False, "Lite profile: Sutra skips Sutra AI Core to keep this PC responsive"
        if hw.available_ram_mb < LOW_RAM_BYPASS_MB:
            return False, f"Only {hw.available_ram_mb} MB of RAM is free, so Sutra AI Core stays unloaded"
        return True, "ok"

    def status(self) -> dict[str, Any]:
        hw = self._hw_scan()
        prof = self.profile(hw)
        allowed, why = self.local_llm_allowed(hw)
        auto_name, auto_why = pick(self.machine(hw))
        return {"profile": prof.to_dict(), "automatic": {"name": auto_name, "reason": auto_why},
                "machine": asdict(self.machine(hw)), "available_ram_mb": hw.available_ram_mb,
                "local_llm_allowed": allowed, "local_llm_reason": why,
                "setting": self._settings().get("performance_profile") or "auto"}
