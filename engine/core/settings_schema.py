"""Every setting the UI may read or change, with its default and validation.

Settings live in the SQLite `settings` table as JSON. Slots, guides and budgets have
their own endpoints because they need cross-checks; everything else goes through
`validate()` here, so a bad value never reaches the engine.
"""
from __future__ import annotations

import re
from typing import Any, Callable



class SettingError(ValueError):
    pass


def _bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    raise SettingError("must be true or false")


def _int_range(lo: int, hi: int) -> Callable[[Any], int]:
    def check(v: Any) -> int:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v:
            raise SettingError("must be a whole number")
        if not lo <= int(v) <= hi:
            raise SettingError(f"must be between {lo} and {hi}")
        return int(v)
    return check


def _zero_or(lo: int, hi: int) -> Callable[[Any], int]:
    inner = _int_range(lo, hi)

    def check(v: Any) -> int:
        if v == 0 and not isinstance(v, bool):
            return 0
        try:
            return inner(v)
        except SettingError as exc:
            raise SettingError(f"must be 0 (automatic) or between {lo} and {hi}") from exc
    return check


def _float_range(lo: float, hi: float) -> Callable[[Any], float]:
    def check(v: Any) -> float:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise SettingError("must be a number")
        if not lo <= float(v) <= hi:
            raise SettingError(f"must be between {lo} and {hi}")
        return float(v)
    return check


def _choice(*options: str) -> Callable[[Any], str]:
    def check(v: Any) -> str:
        if v not in options:
            raise SettingError(f"must be one of {', '.join(o or '(blank)' for o in options)}")
        return v
    return check


def _url(v: Any) -> str:
    if not isinstance(v, str) or not re.match(r"^https?://[^\s]+$", v.strip()) or len(v) > 2000:
        raise SettingError("must be an http or https link")
    return v.strip()


def _url_or_blank(v: Any) -> str:
    """A model link, or "" for the built-in Sutra AI Core."""
    if v in ("", None):
        return ""
    return _url(v)


def _accent(v: Any) -> str:
    if not isinstance(v, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", v.strip()):
        raise SettingError("must be a colour like #e2a84b")
    return v.strip().lower()


def _device(v: Any) -> str:
    if v in ("", None):
        return ""
    if not isinstance(v, str) or len(v) > 300 or any(ord(c) < 32 for c in v):
        raise SettingError("must be a device id from this PC")
    return v


def _sha(v: Any) -> str:
    if v in ("", None):
        return ""
    if not isinstance(v, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", v.strip()):
        raise SettingError("must be a 64-character SHA-256 hex string, or blank")
    return v.strip().lower()


def _gpu_layers(v: Any) -> Any:
    if v == "auto":
        return v
    return _int_range(0, 999)(v)


def _hotkey(v: Any) -> str:
    if not isinstance(v, str) or not re.fullmatch(r"(?:(?:Ctrl|Alt|Shift|Super|CmdOrCtrl)\+){1,3}[A-Za-z0-9]+|"
                                                  r"(?:(?:Ctrl|Alt|Shift|Super|CmdOrCtrl)\+){1,3}(?:Space|F\d{1,2})", v):
        raise SettingError("must look like Alt+Space or Ctrl+Shift+K")
    return v


def _model_file(v: Any) -> str:
    """A .gguf file name inside the data folder's models/ directory (no paths), or blank."""
    if v in ("", None):
        return ""
    if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,150}\.gguf", v.strip()):
        raise SettingError("must be the name of a .gguf file in the models folder, or blank")
    return v.strip()


def _slot_id(v: Any) -> str:
    if v in ("", None):
        return ""
    if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", v):
        raise SettingError("must be a worker slot id, or blank for automatic")
    return v


def _language(v: Any) -> str:
    if not isinstance(v, str) or not re.fullmatch(r"auto|[a-z]{2,3}", v):
        raise SettingError("must be auto or a language code such as en or hi")
    return v


def _quick_slot(v: Any) -> str:
    return "local" if v == "local" else _slot_id(v)


def _prices(v: Any) -> dict:
    if not isinstance(v, dict):
        raise SettingError("must be an object of model -> [input, output] USD per 1M tokens")
    out = {}
    for k, pair in v.items():
        if not isinstance(pair, (list, tuple)) or len(pair) != 2 or not all(
                isinstance(x, (int, float)) and x >= 0 for x in pair):
            raise SettingError(f"price for {k} must be [input, output]")
        out[str(k)[:80]] = [float(pair[0]), float(pair[1])]
    return out


SCHEMA: dict[str, tuple[Any, Callable[[Any], Any]]] = {
    "ask_before_delete": (True, _bool),
    "setup_complete": (False, _bool),
    "llm_url": ("", _url_or_blank),                       # "" = built-in Sutra AI Core for the profile
    "llm_sha256": ("", _sha),
    "llama_variant": ("", _choice("", "cpu", "vulkan")),
    "llm_ctx_size": (0, _zero_or(512, 4096)),            # 0 = the hardware profile's size
    "llm_cooldown_seconds": (0, _zero_or(15, 60)),       # 0 = the hardware profile's 20/45/60 s
    "performance_profile": ("auto", _choice("auto", "lite", "balanced", "performance")),
    "skip_local_llm": (False, _bool),
    "llm_gpu_layers": ("auto", _gpu_layers),
    "maker_checker": (False, _bool),
    "command_timeout": (600, _int_range(10, 3600)),
    "currency": ("USD", _choice("USD", "INR")),
    "usd_to_inr": (83.0, _float_range(1.0, 1000.0)),
    "pricing_overrides": ({}, _prices),
    "ponytail_default": ("full", _choice("lite", "full", "ultra", "off")),
    "auto_review": (True, _bool),
    "git_snapshots": (True, _bool),
    "parallel_worktrees": (True, _bool),
    "theme": ("dark", _choice("system", "dark", "light")),
    # Appearance (Settings, Appearance).
    "accent_color": ("#e2a84b", _accent),
    "font_scale": (1.0, _float_range(0.85, 1.25)),
    "ui_density": ("comfortable", _choice("compact", "comfortable", "spacious")),
    "animations": ("full", _choice("full", "reduced", "off")),
    # Sutra AI Engine: how the local model writes its free-text answers (Mode A, Model Arena).
    "llm_temperature": (0.2, _float_range(0.0, 1.2)),
    "response_style": ("balanced", _choice("concise", "balanced", "detailed")),
    # Voice & Speech.
    "speech_rate": (1.0, _float_range(0.75, 1.5)),
    "mic_device_id": ("", _device),
    "hud_mode": ("animated", _choice("animated", "pill", "off")),
    "hud_click_through": (False, _bool),
    "quickbar_hotkey": ("Alt+Space", _hotkey),
    "explorer_menu": (False, _bool),
    "rag_chunk_chars": (1200, _int_range(300, 4000)),
    # Smart OCR (tools/ocr_pipeline.py)
    "ocr_backend": ("auto", _choice("auto", "rapidocr", "winrt")),
    "ocr_dpi": (200, _int_range(100, 400)),
    "ocr_low_confidence": (0.75, _float_range(0.3, 0.98)),
    "ocr_cloud_vision": ("ask", _choice("ask", "always", "never")),
    "ocr_vision_slot": ("", _slot_id),
    "ocr_max_vision_pages": (8, _int_range(0, 50)),
    "ocr_offline_only": (False, _bool),
    "ocr_vlm_model": ("", _model_file),
    "ocr_vlm_mmproj": ("", _model_file),
    "mcp_tools_per_step": (3, _int_range(0, 5)),
    # Phase 5: desktop companions, voice and the browser bridge.
    "voice_model": ("auto", _choice("auto", "tiny", "base", "small", "base-q5_1", "small-q5_1")),
    "voice_language": ("auto", _language),
    "quick_slot": ("", _quick_slot),
    "bridge_enabled": (False, _bool),
    "bridge_port": (47821, _int_range(1024, 65535)),
    "bridge_network_logs": (False, _bool),
    # Aurora HUD, command router and Guider dispatcher.
    "hotkey_target": ("aurora", _choice("aurora", "quickbar")),
    "aurora_project": ("", _slot_id),
    "wake_word": (False, _bool),
    # auto: hey_sutra.onnx when it is installed, else the built-in phrase detector (core/voice_input.py).
    "wake_engine": ("auto", _choice("auto", "custom", "hey_jarvis", "phrase")),
    "wake_sensitivity": (0.5, _float_range(0.1, 0.9)),
    "guider_slot": ("", _slot_id),
    "worker_fast_slot": ("", _slot_id),
    "worker_deep_slot": ("", _slot_id),
    "worker_fallback_slot": ("", _slot_id),
    "search_provider": ("auto", _choice("auto", "tavily", "brave", "duckduckgo")),
    # Connectors & MCP.
    "mcp_idle_seconds": (45, _int_range(10, 600)),
    # Voice Reply Mode (core/voice_output.py).
    "voice_reply_mode": ("auto", _choice("auto", "always", "chimes")),
    "voice_hi": ("hi_IN-pratham-medium", _choice("hi_IN-pratham-medium", "hi_IN-rohan-medium",
                                                  "hi_IN-priyamvada-medium")),
    "voice_en": ("en_US-ryan-medium", _choice("en_US-ryan-medium")),
}


def defaults() -> dict[str, Any]:
    return {k: v[0] for k, v in SCHEMA.items()}


def validate(changes: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(changes, dict):
        raise SettingError("Settings must be an object")
    clean: dict[str, Any] = {}
    for key, value in changes.items():
        if key not in SCHEMA:
            raise SettingError(f"Unknown setting {key}")
        try:
            clean[key] = SCHEMA[key][1](value)
        except SettingError as exc:
            raise SettingError(f"{key} {exc}") from exc
    return clean
