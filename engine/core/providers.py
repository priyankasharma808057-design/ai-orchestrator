"""Direct HTTP clients for the model providers the Guide and Workers use.

One function, `chat()`, speaks to OpenAI-compatible APIs (OpenAI, DeepSeek,
OpenRouter, local Ollama, any custom endpoint), Anthropic and Google Gemini, and
returns text plus token usage. Errors are mapped to a few types the worker pool
acts on: RateLimited (rotate key), AuthFailed (skip key), Offline (queue), and
ProviderError (retry or fail).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

PROVIDERS: dict[str, dict[str, Any]] = {
    "openai": {"label": "OpenAI", "base_url": "https://api.openai.com/v1", "style": "openai", "needs_key": True},
    "anthropic": {"label": "Anthropic Claude", "base_url": "https://api.anthropic.com/v1", "style": "anthropic",
                  "needs_key": True},
    "gemini": {"label": "Google Gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta",
               "style": "gemini", "needs_key": True},
    "deepseek": {"label": "DeepSeek", "base_url": "https://api.deepseek.com/v1", "style": "openai", "needs_key": True},
    "openrouter": {"label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1", "style": "openai",
                   "needs_key": True},
    "ollama": {"label": "Ollama (local)", "base_url": "http://127.0.0.1:11434/v1", "style": "openai",
               "needs_key": False},
    "custom": {"label": "Custom OpenAI-compatible", "base_url": "", "style": "openai", "needs_key": False},
}

ANTHROPIC_VERSION = "2023-06-01"


class ProviderError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.status is None or self.status >= 500


class RateLimited(ProviderError):
    def __init__(self, message: str, retry_after: float):
        super().__init__(message, 429)
        self.retry_after = retry_after


class AuthFailed(ProviderError):
    pass


class Offline(ProviderError):
    """The provider could not be reached at all (no network, DNS failure, server down)."""


@dataclass
class ChatResult:
    text: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    model: str
    provider: str


def _retry_after(resp: httpx.Response, default: float = 20.0) -> float:
    for header in ("retry-after", "x-ratelimit-reset-requests", "anthropic-ratelimit-requests-reset"):
        value = resp.headers.get(header)
        if not value:
            continue
        try:
            return max(1.0, min(float(value.rstrip("s")), 3600.0))
        except ValueError:
            continue
    return default


def _raise_for(resp: httpx.Response, provider: str) -> None:
    if resp.status_code < 400:
        return
    try:
        detail = resp.json()
        message = (detail.get("error", {}) or {}).get("message") if isinstance(detail.get("error"), dict) \
            else detail.get("error") or detail.get("message")
    except ValueError:
        message = None
    message = str(message or resp.text[:200] or f"HTTP {resp.status_code}")
    if resp.status_code == 429:
        raise RateLimited(f"{provider}: rate limited ({message})", _retry_after(resp))
    if resp.status_code in (401, 403):
        raise AuthFailed(f"{provider}: key rejected ({message})", resp.status_code)
    if resp.status_code == 402:
        raise AuthFailed(f"{provider}: out of credit ({message})", resp.status_code)
    raise ProviderError(f"{provider}: {message}", resp.status_code)


def text_of(content: Any) -> str:
    """The text of a message's content, which is a string or a list of parts."""
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content or [] if part.get("type") == "text")


def _parts(content: Any, style: str) -> Any:
    """Render content for a provider. Content is a string, or a list of
    {"type": "text", "text"} and {"type": "image", "mime", "data" (base64)} parts."""
    if isinstance(content, str):
        return content if style != "gemini" else [{"text": content}]
    out: list[dict[str, Any]] = []
    for part in content:
        if part.get("type") == "image":
            mime, data = part.get("mime", "image/png"), part["data"]
            if style == "anthropic":
                out.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
            elif style == "gemini":
                out.append({"inline_data": {"mime_type": mime, "data": data}})
            else:
                out.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
        else:
            text = part.get("text", "")
            out.append({"text": text} if style == "gemini" else {"type": "text", "text": text})
    return out


def _split(messages: list[dict[str, Any]], style: str) -> tuple[str, list[dict[str, Any]]]:
    system = "\n\n".join(text_of(m["content"]) for m in messages if m["role"] == "system")
    rest = [{"role": m["role"], "content": _parts(m["content"], style)} for m in messages if m["role"] != "system"]
    return system, rest


async def chat(
    client: httpx.AsyncClient,
    *,
    provider: str,
    model: str,
    messages: list[dict[str, Any]],
    api_key: str | None,
    base_url: str | None = None,
    max_tokens: int = 2048,
    temperature: float = 0.2,
    json_mode: bool = False,
    timeout: float = 180.0,
) -> ChatResult:
    spec = PROVIDERS.get(provider)
    if spec is None:
        raise ProviderError(f"Unknown provider {provider}")
    base = (base_url or spec["base_url"]).rstrip("/")
    if not base:
        raise ProviderError("This connection has no base URL")
    if spec["needs_key"] and not api_key:
        raise AuthFailed(f"{spec['label']}: no API key stored for this slot")
    style = spec["style"]
    started = time.monotonic()
    try:
        if style == "anthropic":
            system, rest = _split(messages, style)
            body: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "temperature": temperature,
                                    "messages": rest or [{"role": "user", "content": "(empty)"}]}
            if system:
                body["system"] = system
            resp = await client.post(f"{base}/messages", json=body, timeout=timeout, headers={
                "x-api-key": api_key or "", "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"})
            _raise_for(resp, spec["label"])
            data = resp.json()
            text = "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")
            usage = data.get("usage", {})
            tin, tout = int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
        elif style == "gemini":
            system, rest = _split(messages, style)
            body = {
                "contents": [{"role": "model" if m["role"] == "assistant" else "user", "parts": m["content"]}
                             for m in rest],
                "generationConfig": {"maxOutputTokens": max_tokens, "temperature": temperature},
            }
            if json_mode:
                body["generationConfig"]["responseMimeType"] = "application/json"
            if system:
                body["systemInstruction"] = {"parts": [{"text": system}]}
            resp = await client.post(f"{base}/models/{model}:generateContent", json=body, timeout=timeout,
                                     headers={"x-goog-api-key": api_key or ""})
            _raise_for(resp, spec["label"])
            data = resp.json()
            candidates = data.get("candidates") or []
            parts = (candidates[0].get("content") or {}).get("parts", []) if candidates else []
            text = "".join(p.get("text", "") for p in parts)
            usage = data.get("usageMetadata", {})
            tin, tout = int(usage.get("promptTokenCount", 0)), int(usage.get("candidatesTokenCount", 0))
        else:
            body = {"model": model, "messages": [{"role": m["role"], "content": _parts(m["content"], style)}
                                                 for m in messages], "max_tokens": max_tokens, "temperature": temperature}
            if json_mode:
                body["response_format"] = {"type": "json_object"}
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            if provider == "openrouter":
                headers.update({"X-Title": "Sutra"})
            resp = await client.post(f"{base}/chat/completions", json=body, timeout=timeout, headers=headers)
            _raise_for(resp, spec["label"])
            data = resp.json()
            choices = data.get("choices") or []
            text = (choices[0].get("message") or {}).get("content") or "" if choices else ""
            usage = data.get("usage") or {}
            tin, tout = int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise Offline(f"{spec['label']}: cannot reach {base} ({exc.__class__.__name__})") from exc
    except httpx.TimeoutException as exc:
        raise ProviderError(f"{spec['label']}: request timed out") from exc
    except httpx.TransportError as exc:
        raise Offline(f"{spec['label']}: connection failed ({exc.__class__.__name__})") from exc
    except ValueError as exc:
        raise ProviderError(f"{spec['label']}: unreadable response") from exc
    if not tin:
        tin = estimate_tokens("".join(text_of(m["content"]) for m in messages))
    if not tout:
        tout = estimate_tokens(text)
    return ChatResult(text=text, input_tokens=tin, output_tokens=tout,
                      latency_ms=int((time.monotonic() - started) * 1000), model=model, provider=provider)


def estimate_tokens(text: str) -> int:
    """Rough count (~4 characters per token) for providers that omit usage."""
    return max(1, len(text) // 4) if text else 0


async def openrouter_balance(client: httpx.AsyncClient, api_key: str) -> dict | None:
    try:
        resp = await client.get("https://openrouter.ai/api/v1/credits",
                                headers={"Authorization": f"Bearer {api_key}"}, timeout=15.0)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    data = (resp.json() or {}).get("data") or {}
    total, used = float(data.get("total_credits", 0)), float(data.get("total_usage", 0))
    return {"total_usd": total, "used_usd": used, "remaining_usd": round(total - used, 4)}
