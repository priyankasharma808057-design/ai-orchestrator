"""Stands in for llama-server in tests. Accepts llama-server's arguments, writes them to
args.json next to the model, serves /health and /v1/chat/completions."""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

argv = sys.argv[1:]
if argv and not argv[0].startswith("-"):
    argv = argv[1:]  # the "server path" placeholder
opts = {argv[i]: argv[i + 1] for i in range(0, len(argv) - 1, 2) if argv[i].startswith("--") or argv[i] == "-m"}
model = Path(opts["-m"])
(model.parent / "args.json").write_text(json.dumps(argv))
REPLY = model.parent / "reply.json"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        content = REPLY.read_text() if REPLY.exists() else json.dumps(
            {"worker": "w", "status": "error", "risk_level": "green", "summary": "fake slm summary",
             "needs_guide": True})
        body = json.dumps({"choices": [{"message": {"content": content}}],
                           "usage": {"prompt_tokens": 50, "completion_tokens": 30}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


ThreadingHTTPServer(("127.0.0.1", int(opts["--port"])), Handler).serve_forever()
