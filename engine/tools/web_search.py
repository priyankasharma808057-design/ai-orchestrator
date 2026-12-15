"""Web search for the Research worker: Tavily or Brave with a key, DuckDuckGo without one.

Keys live in the credential store (Windows Credential Manager) as TAVILY_API_KEY and
BRAVE_API_KEY. If the chosen provider fails or has no key, the DuckDuckGo HTML endpoint
is used, which needs no account.
"""
from __future__ import annotations

import html
import logging
import re
import urllib.parse
from typing import Any, Callable

import httpx

log = logging.getLogger("engine.search")

PROVIDERS = ("auto", "tavily", "brave", "duckduckgo")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Sutra/0.1"


def _strip(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


def parse_duckduckgo(page: str, limit: int) -> list[dict[str, str]]:
    out = []
    for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>(.*?)'
                         r'(?:class="result__snippet"[^>]*>(.*?)</a>|</div>\s*</div>)', page, re.S):
        href = html.unescape(m.group(1))
        if "uddg=" in href:
            href = urllib.parse.unquote(urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("uddg", [href])[0])
        if href.startswith("//"):
            href = "https:" + href
        out.append({"title": _strip(m.group(2)), "url": href, "snippet": _strip(m.group(4) or "")})
        if len(out) >= limit:
            break
    return out


class WebSearch:
    def __init__(self, *, secret: Callable[[str], str | None], settings: Callable[[], dict[str, Any]],
                 client_factory: Callable[[], httpx.AsyncClient] | None = None):
        self._secret = secret
        self._settings = settings
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=20.0, follow_redirects=True,
                                                                             headers={"User-Agent": UA}))

    def provider(self) -> str:
        chosen = self._settings().get("search_provider") or "auto"
        if chosen == "auto":
            if self._secret("TAVILY_API_KEY"):
                return "tavily"
            if self._secret("BRAVE_API_KEY"):
                return "brave"
            return "duckduckgo"
        return chosen

    async def __call__(self, query: str, limit: int = 5) -> list[dict[str, str]]:
        first = self.provider()
        for provider in dict.fromkeys([first, "duckduckgo"]):
            try:
                results = await getattr(self, f"_{provider}")(query, limit)
                if results:
                    return results
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                log.info("%s search failed: %s", provider, exc)
        return []

    async def _tavily(self, query: str, limit: int) -> list[dict[str, str]]:
        key = self._secret("TAVILY_API_KEY")
        if not key:
            raise KeyError("TAVILY_API_KEY")
        async with self._client_factory() as client:
            r = await client.post("https://api.tavily.com/search",
                                  json={"api_key": key, "query": query, "max_results": limit})
            r.raise_for_status()
        return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")}
                for x in r.json().get("results", [])][:limit]

    async def _brave(self, query: str, limit: int) -> list[dict[str, str]]:
        key = self._secret("BRAVE_API_KEY")
        if not key:
            raise KeyError("BRAVE_API_KEY")
        async with self._client_factory() as client:
            r = await client.get("https://api.search.brave.com/res/v1/web/search",
                                 params={"q": query, "count": limit},
                                 headers={"X-Subscription-Token": key, "Accept": "application/json"})
            r.raise_for_status()
        return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": _strip(x.get("description", ""))}
                for x in r.json().get("web", {}).get("results", [])][:limit]

    async def _duckduckgo(self, query: str, limit: int) -> list[dict[str, str]]:
        async with self._client_factory() as client:
            r = await client.post("https://html.duckduckgo.com/html/", data={"q": query})
            r.raise_for_status()
        return parse_duckduckgo(r.text, limit)
