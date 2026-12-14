"""Hardware scan used to cap the local model: physical cores, RAM and free GPU VRAM.

Nothing here polls. Each call takes one quick reading when the engine is about to
decide something (start the local model, show the setup screen).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import asdict, dataclass

import psutil


@dataclass(frozen=True)
class GpuInfo:
    name: str
    total_mb: int
    free_mb: int


@dataclass(frozen=True)
class Hardware:
    physical_cores: int
    logical_cores: int
    total_ram_mb: int
    available_ram_mb: int
    gpus: tuple[GpuInfo, ...]

    @property
    def free_vram_mb(self) -> int:
        return max((g.free_mb for g in self.gpus), default=0)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["free_vram_mb"] = self.free_vram_mb
        return data


def _nvidia_gpus() -> tuple[GpuInfo, ...]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return ()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        out = subprocess.run(
            [exe, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ()
    if out.returncode != 0:
        return ()
    return tuple(parse_nvidia_smi(out.stdout))


def parse_nvidia_smi(text: str) -> list[GpuInfo]:
    gpus: list[GpuInfo] = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 3:
            continue
        try:
            gpus.append(GpuInfo(name=parts[0], total_mb=int(float(parts[1])), free_mb=int(float(parts[2]))))
        except ValueError:
            continue
    return gpus


def scan() -> Hardware:
    vm = psutil.virtual_memory()
    logical = psutil.cpu_count(logical=True) or os.cpu_count() or 1
    physical = psutil.cpu_count(logical=False) or max(1, logical // 2)
    return Hardware(
        physical_cores=physical,
        logical_cores=logical,
        total_ram_mb=vm.total // (1024 * 1024),
        available_ram_mb=vm.available // (1024 * 1024),
        gpus=_nvidia_gpus(),
    )


def thread_cap(hw: Hardware, fraction: float = 0.5) -> int:
    """At most half of the physical cores (spec: --threads <= 50%), never below 1."""
    return max(1, int(hw.physical_cores * max(0.1, min(fraction, 0.5))))
