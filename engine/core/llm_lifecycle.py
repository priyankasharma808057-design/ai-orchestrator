"""On-demand lifecycle for the local Watchdog model (llama-server).

The model is never started at boot and never left loaded while idle:

* `acquire()` starts llama-server only when SLM inference is actually needed.
* `release()` drops a reference; when the last user lets go, a cooldown timer
  (15-30 s) runs and then terminates the server, freeing RAM and VRAM. A new
  `acquire()` during the cooldown cancels the timer and reuses the warm server.

Hard caps come from the Resource Governor's profile (core/governor.py): --threads
max(1, physical cores - 2), --ctx-size 2048/3072/4096 (4096 max), a q8_0 KV cache on
Lite, memory-mapped weights (llama.cpp's default, so --no-mmap is never passed),
--n-gpu-layers sized to the VRAM that is free right now (or 99 on Performance), and
BELOW_NORMAL process priority so the desktop always stays responsive.

On Windows the engine already runs inside the shell's Job Object, and children
join that job automatically, so llama-server dies with the app even on a crash.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import subprocess
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx

from core import gguf, hardware
from core.prompts import MODE_A_SYSTEM, split_think, think_sections

log = logging.getLogger("engine.llm")

DEFAULT_CTX = 2048
MAX_CTX = 4096
DEFAULT_COOLDOWN = 20.0
MIN_COOLDOWN, MAX_COOLDOWN = 15.0, 60.0
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
READY_TIMEOUT = 180.0
VRAM_RESERVE_MB = 600  # headroom for the KV cache, compute buffers and the desktop itself

Emit = Callable[[dict[str, Any]], Awaitable[None]]


class LlmUnavailable(RuntimeError):
    """The local model can't run (no server binary, no model, or it failed to start)."""


@dataclass(frozen=True)
class LaunchPlan:
    args: list[str]
    threads: int
    ctx_size: int
    gpu_layers: int
    model: str


def compute_gpu_layers(*, free_vram_mb: int, model_mb: int, block_count: int | None,
                       ctx_size: int = DEFAULT_CTX) -> int:
    """How many transformer layers fit in the VRAM that is free now (0 = CPU only)."""
    if not block_count or free_vram_mb <= 0 or model_mb <= 0:
        return 0
    reserve = VRAM_RESERVE_MB + ctx_size // 16  # ~128 MB more per 2k of context
    usable = free_vram_mb - reserve
    if usable <= 0:
        return 0
    layers_total = block_count + 1  # +1 for the output layer
    per_layer = model_mb / layers_total
    return max(0, min(layers_total, int(usable // per_layer)))


def plan_launch(model: Path, port: int, hw: hardware.Hardware, settings: dict[str, Any],
                extra_args: list[str] | None = None, profile: Any = None) -> LaunchPlan:
    """`profile` is a core.governor.Profile; settings that are set (non-zero) win over it."""
    ctx = int(settings.get("llm_ctx_size") or (profile.ctx_size if profile else DEFAULT_CTX))
    ctx = max(512, min(ctx, MAX_CTX))
    threads = profile.threads if profile else hardware.thread_cap(hw)
    try:
        info = gguf.read_info(model)
        block_count = info.block_count
    except (gguf.GgufError, OSError):
        block_count = None
    override = settings.get("llm_gpu_layers")
    if isinstance(override, int) and override >= 0:
        gpu_layers = override
    elif profile is not None and profile.gpu_layers is not None:
        gpu_layers = profile.gpu_layers
    else:
        gpu_layers = compute_gpu_layers(free_vram_mb=hw.free_vram_mb, model_mb=model.stat().st_size // (1024 * 1024),
                                        block_count=block_count, ctx_size=ctx)
    args = [
        "-m", str(model),
        "--host", "127.0.0.1",
        "--port", str(port),
        "--threads", str(threads),
        "--threads-batch", str(threads),
        "--ctx-size", str(ctx),
        "--n-gpu-layers", str(gpu_layers),
        "--parallel", "1",
        *(["--flash-attn", profile.flash_attn] if profile else []),
        *(["--cache-type-k", profile.cache_type, "--cache-type-v", profile.cache_type]
          if profile and profile.cache_type else []),
        # Keep the model's <think> block in the reply text; split_think() separates it.
        "--reasoning-format", "none",
        *(extra_args or []),
        "--jinja",  # use the model's own chat template (Sutra AI Core needs it); flag last, it takes no value
    ]
    return LaunchPlan(args=args, threads=threads, ctx_size=ctx, gpu_layers=gpu_layers, model=model.name)


def _lower_priority() -> None:  # pragma: no cover - runs in the child process
    try:
        os.nice(5)
    except OSError:
        pass


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LlmLifecycle:
    def __init__(
        self,
        *,
        server_path: Callable[[], Path | None],
        model_path: Callable[[], Path | None],
        settings: Callable[[], dict[str, Any]],
        log_dir: Path,
        emit: Emit | None = None,
        command_prefix: list[str] | None = None,   # tests run a fake server through python
        hw_scan: Callable[[], hardware.Hardware] = hardware.scan,
        extra_args: Callable[[], list[str]] | None = None,   # e.g. --mmproj for a local vision model
        label: str = "Sutra AI Core",
        profile: Callable[[], Any] | None = None,            # core.governor.Governor.profile
    ):
        self._server_path = server_path
        self._model_path = model_path
        self._settings = settings
        self._log_dir = log_dir
        self._emit = emit
        self._prefix = command_prefix or []
        self._hw_scan = hw_scan
        self._extra_args = extra_args or (lambda: [])
        self.label = label
        self._profile = profile
        self._lock = asyncio.Lock()
        self._refs = 0
        self._proc: asyncio.subprocess.Process | None = None
        self._port: int | None = None
        self._plan: LaunchPlan | None = None
        self._unload_task: asyncio.Task | None = None
        self._log_file = None
        self.started_count = 0
        self.last_used: float | None = None

    # --- state -------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def base_url(self) -> str:
        if not self.running or self._port is None:
            raise LlmUnavailable(f"{self.label} is not running")
        return f"http://127.0.0.1:{self._port}"

    def available(self) -> tuple[bool, str]:
        if not self._server_path():
            return False, "Sutra AI Engine is not installed yet (Install Dependencies)"
        model = self._model_path()
        if not model or not model.is_file():
            return False, f"{self.label} is not downloaded yet (Install Dependencies)"
        return True, "ready"

    def status(self) -> dict:
        ok, why = self.available()
        return {
            "available": ok, "reason": why, "running": self.running, "refs": self._refs,
            "pid": self._proc.pid if self.running and self._proc else None,
            "port": self._port if self.running else None,
            "plan": self._plan.__dict__ if self._plan and self.running else None,
            "unload_pending": bool(self._unload_task and not self._unload_task.done()),
            "started_count": self.started_count, "last_used": self.last_used,
        }

    def _cooldown(self) -> float:
        value = self._settings().get("llm_cooldown_seconds")
        try:
            value = float(value)
        except (TypeError, ValueError):
            value = 0.0
        if not value:   # 0 = follow the hardware profile (20 / 45 / 60 s)
            value = float(self._profile().unload_seconds) if self._profile else DEFAULT_COOLDOWN
        return max(MIN_COOLDOWN, min(value, MAX_COOLDOWN))

    async def _publish(self, state: str) -> None:
        if self._emit:
            await self._emit({"type": "llm.state", "state": state, "status": self.status()})

    # --- acquire / release ---------------------------------------------------
    async def acquire(self) -> str:
        async with self._lock:
            if self._unload_task and not self._unload_task.done():
                self._unload_task.cancel()
            self._unload_task = None
            if not self.running:
                await self._start()
            self._refs += 1
            self.last_used = time.time()
            return self.base_url

    async def release(self) -> None:
        async with self._lock:
            self._refs = max(0, self._refs - 1)
            self.last_used = time.time()
            if self._refs == 0 and self.running:
                self._unload_task = asyncio.create_task(self._unload_after(self._cooldown()))

    @asynccontextmanager
    async def session(self) -> AsyncIterator[str]:
        url = await self.acquire()
        try:
            yield url
        finally:
            await self.release()

    async def _unload_after(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        async with self._lock:
            if self._refs == 0:
                await self._stop()

    # --- process management -------------------------------------------------
    async def _start(self) -> None:
        server = self._server_path()
        model = self._model_path()
        if not server:
            raise LlmUnavailable("Sutra AI Engine is not installed. Open Settings, Dependencies & Storage, and install it.")
        if not model or not model.is_file():
            raise LlmUnavailable(f"The {self.label} is missing. Open Setup to download it.")
        port = _free_port()
        hw = self._hw_scan()
        profile = self._profile() if self._profile else None
        plan = plan_launch(model, port, hw, self._settings(), self._extra_args(), profile)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._log_file = open(self._log_dir / "llama-server.log", "ab")
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | BELOW_NORMAL_PRIORITY_CLASS
        else:
            kwargs["preexec_fn"] = _lower_priority
        log.info("starting llama-server: threads=%s ctx=%s gpu_layers=%s", plan.threads, plan.ctx_size, plan.gpu_layers)
        self._proc = await asyncio.create_subprocess_exec(
            *self._prefix, str(server), *plan.args,
            stdin=asyncio.subprocess.DEVNULL, stdout=self._log_file, stderr=self._log_file, **kwargs,
        )
        self._port, self._plan = port, plan
        await self._publish("starting")
        try:
            await self._wait_ready()
        except BaseException:
            await self._stop()
            raise
        self.started_count += 1
        await self._publish("ready")

    async def _wait_ready(self) -> None:
        deadline = time.monotonic() + READY_TIMEOUT
        delay = 0.1
        async with httpx.AsyncClient(timeout=2.0) as client:
            while time.monotonic() < deadline:
                if self._proc is None or self._proc.returncode is not None:
                    raise LlmUnavailable("llama-server exited while loading. See data/logs/llama-server.log.")
                try:
                    resp = await client.get(f"http://127.0.0.1:{self._port}/health")
                    if resp.status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 1.0)
        raise LlmUnavailable("llama-server did not become ready in time")

    async def _stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
            log.info("llama-server unloaded")
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None
        self._port = None
        await self._publish("stopped")

    async def shutdown(self) -> None:
        async with self._lock:
            if self._unload_task and not self._unload_task.done():
                self._unload_task.cancel()
            self._refs = 0
            await self._stop()

    # --- inference ----------------------------------------------------------
    async def chat_text(self, system: str, user: Any, *, max_tokens: int = 160,
                        temperature: float = 0.0, json_object: bool = False) -> tuple[str, str, dict]:
        """One chat turn. Returns (thinking, answer, usage); <think> blocks are split off.
        `user` is text, or a list of OpenAI content parts (text and image_url) for a vision model."""
        async with self.session() as base:
            started = time.monotonic()
            payload: dict[str, Any] = {
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "max_tokens": max_tokens, "temperature": temperature,
            }
            if json_object:
                payload["response_format"] = {"type": "json_object"}
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=180.0)) as client:
                resp = await client.post(f"{base}/v1/chat/completions", json=payload)
            if resp.status_code != 200:
                raise LlmUnavailable(f"Local model error (HTTP {resp.status_code})")
            body = resp.json()
            message = body["choices"][0]["message"]
            text = message.get("content") or ""
            usage = body.get("usage") or {}
            usage = {"input_tokens": int(usage.get("prompt_tokens", 0)),
                     "output_tokens": int(usage.get("completion_tokens", 0)),
                     "latency_ms": int((time.monotonic() - started) * 1000)}
            thinking, answer = split_think(text)
            # llama-server with --reasoning-format puts the thinking in its own field.
            thinking = "\n".join(t for t in (message.get("reasoning_content") or "", thinking) if t)
            return thinking, answer, usage

    def answer_temperature(self) -> float:
        """Settings, Sutra AI Engine: temperature for free-text answers (JSON turns stay at 0)."""
        try:
            return max(0.0, min(1.2, float(self._settings().get("llm_temperature", 0.2))))
        except (TypeError, ValueError):
            return 0.2

    def style_note(self) -> str:
        """Settings, Sutra AI Engine: response style, added to the system prompt of free-text answers."""
        style = self._settings().get("response_style") or "balanced"
        return {"concise": "\n\nKeep the answer short: the result first, no more than a few lines.",
                "detailed": "\n\nGive a thorough answer: explain each step and note trade-offs."}.get(style, "")

    async def chat_json(self, system: str, user: str, *, max_tokens: int = 256,
                        temperature: float = 0.0) -> tuple[dict, dict]:
        """Mode B style turn: optional micro-thinking, then one JSON object. Returns (parsed_json, usage).
        No JSON grammar is forced, because it would stop the model from writing its <think> block."""
        _thinking, answer, usage = await self.chat_text(system, user, max_tokens=max_tokens, temperature=temperature)
        return extract_json(answer), usage

    async def reason(self, request: str, *, max_tokens: int = 1536) -> dict:
        """Mode A: deep planning or structuring. Returns {thinking, sections, answer, usage}."""
        thinking, answer, usage = await self.chat_text(MODE_A_SYSTEM + self.style_note(), request,
                                                       max_tokens=max_tokens, temperature=self.answer_temperature())
        return {"thinking": thinking, "sections": think_sections(thinking), "answer": answer, "usage": usage}


def extract_json(text: str) -> dict:
    """Parse the first JSON object in a model reply (tolerates <think> blocks, code fences or stray prose)."""
    text = split_think(text)[1] if "<think>" in text.lower() else text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):] if "{" in text else text
    start = text.find("{")
    if start < 0:
        raise ValueError("No JSON object in the model reply")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:i + 1])
    raise ValueError("Unterminated JSON object in the model reply")
