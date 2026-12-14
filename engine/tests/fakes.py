"""Test doubles: a scripted model provider (httpx MockTransport), a Range-capable file
server, and a fake llama-server process."""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

import httpx

FAKE_LLAMA = Path(__file__).with_name("fake_llama_server.py")


def openai_reply(text: str, tin: int = 100, tout: int = 20) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": text}}],
                                     "usage": {"prompt_tokens": tin, "completion_tokens": tout}})


class ScriptedProvider:
    """Routes each chat request to a handler by who is calling (guide / worker / reviewer)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.guide: list[Callable[[dict], httpx.Response]] = []
        self.worker: list[Callable[[dict], httpx.Response]] = []
        self.review: list[Callable[[dict], httpx.Response]] = []
        self.other: list[Callable[[dict], httpx.Response]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        text = json.dumps(body)
        self.calls.append({"url": str(request.url), "body": body, "headers": dict(request.headers)})
        if "Master Guiding AI" in text and "independent code reviewer" not in text:
            queue = self.guide
        elif "coding Worker" in text:
            queue = self.worker
        elif "independent code reviewer" in text:
            queue = self.review
        else:
            queue = self.other
        if not queue:
            return httpx.Response(500, json={"error": {"message": "no scripted reply left"}})
        return queue.pop(0)(body)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def client_factory(self) -> Callable[[], httpx.AsyncClient]:
        return lambda: httpx.AsyncClient(transport=self.transport())


def fixed(text: str, tin: int = 100, tout: int = 20) -> Callable[[dict], httpx.Response]:
    return lambda _body: openai_reply(text, tin, tout)


class RangeServer:
    """A tiny HTTP file server that honours Range requests; can drop the first connection mid-way."""

    def __init__(self, payload: bytes, *, drop_after: int | None = None, ignore_range: bool = False):
        self.payload = payload
        self.drop_after = drop_after
        self.ignore_range = ignore_range
        self.requests: list[dict] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output quiet
                pass

            def do_GET(self):
                rng = self.headers.get("Range")
                server.requests.append({"path": self.path, "range": rng})
                data = server.payload
                start = 0
                if rng and not server.ignore_range:
                    start = int(rng.split("=")[1].split("-")[0])
                    if start >= len(data):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(data)}")
                        self.end_headers()
                        return
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                else:
                    self.send_response(200)
                body = data[start:]
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if server.drop_after is not None:
                    cut = server.drop_after
                    server.drop_after = None
                    self.wfile.write(body[:cut])
                    self.wfile.flush()
                    self.connection.shutdown(2)
                    return
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/files/model.gguf"

    def __enter__(self) -> "RangeServer":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def fake_llama_prefix() -> list[str]:
    """Command prefix that runs fake_llama_server.py in place of llama-server."""
    return [sys.executable, str(FAKE_LLAMA)]
