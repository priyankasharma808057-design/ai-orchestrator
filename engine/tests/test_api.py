import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

REJECTED = (WebSocketDisconnect, WebSocketDenialResponse)

from core.auth import TAURI_ORIGINS, TOKEN_HEADER, WS_PROTOCOL
from core.vault import FileKeyCipher
from main import create_app

TOKEN = "test-token-123"
H = {TOKEN_HEADER: TOKEN}
WS_URL = "ws://127.0.0.1/ws"  # TrustedHost rejects the default "testserver" host


@pytest.fixture
def client(paths):
    app = create_app(paths, token=TOKEN, origins=list(TAURI_ORIGINS),
                     cipher=FileKeyCipher(paths.data / "vault.key"), approval_timeout=10)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c


def test_requires_token(client):
    assert client.get("/api/system").status_code == 401
    assert client.get("/api/system", headers={TOKEN_HEADER: "wrong"}).status_code == 401
    ok = client.get("/api/system", headers=H)
    assert ok.status_code == 200
    assert ok.json()["journal_mode"] == "wal"


def test_rejects_foreign_origin_and_host(client):
    assert client.get("/api/system", headers={**H, "Origin": "https://evil.example"}).status_code == 403
    assert client.get("/api/system", headers={**H, "Origin": "http://tauri.localhost"}).status_code == 200
    assert client.get("http://evil.example/api/system", headers=H).status_code == 400  # DNS rebinding


def test_cors_preflight_only_for_tauri(client):
    good = client.options("/api/system", headers={"Origin": "http://tauri.localhost",
                                                  "Access-Control-Request-Method": "GET",
                                                  "Access-Control-Request-Headers": TOKEN_HEADER})
    assert good.headers.get("access-control-allow-origin") == "http://tauri.localhost"
    bad = client.options("/api/system", headers={"Origin": "https://evil.example",
                                                 "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in bad.headers


def test_websocket_auth(client):
    with pytest.raises(REJECTED):
        with client.websocket_connect(WS_URL, subprotocols=[WS_PROTOCOL, "token.wrong"]) as ws:
            ws.receive_json()
    with pytest.raises(REJECTED):
        with client.websocket_connect(WS_URL, subprotocols=[WS_PROTOCOL, f"token.{TOKEN}"],
                                      headers={"Origin": "https://evil.example"}) as ws:
            ws.receive_json()
    with client.websocket_connect(WS_URL, subprotocols=[WS_PROTOCOL, f"token.{TOKEN}"]) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello" and hello["approvals"] == []
        assert hello["settings"]["ask_before_delete"] is True


def _project(client, folder: Path) -> str:
    res = client.post("/api/projects", headers=H, json={"name": "Demo", "root_path": str(folder)})
    assert res.status_code == 200, res.text
    return res.json()["id"]


def test_project_registration_rules(client, project, paths):
    pid = _project(client, project)
    assert _project(client, project) == pid  # same folder, same project
    assert client.post("/api/projects", headers=H,
                       json={"name": "x", "root_path": str(project / "nope")}).status_code == 400
    assert client.post("/api/projects", headers=H,
                       json={"name": "x", "root_path": str(paths.data)}).status_code == 400


def test_delete_approval_flow_over_websocket(client, project):
    """End to end: HTTP delete blocks on a RED approval, the UI socket allows it,
    the file lands in quarantine, then a restore brings it back."""
    pid = _project(client, project)
    result: dict = {}

    with client.websocket_connect(WS_URL, subprotocols=[WS_PROTOCOL, f"token.{TOKEN}"]) as ws:
        assert ws.receive_json()["type"] == "hello"

        def do_delete():
            result["res"] = client.post(f"/api/projects/{pid}/fs/delete", headers=H, json={"paths": ["README.md"]})

        worker = threading.Thread(target=do_delete)
        worker.start()
        msg = ws.receive_json()
        assert msg["type"] == "approval.request" and msg["approval"]["tier"] == "red"
        assert (project / "README.md").exists()  # nothing happens before the decision
        assert client.get("/api/approvals", headers=H).json()[0]["id"] == msg["approval"]["id"]
        ws.send_json({"type": "approval.response", "id": msg["approval"]["id"], "decision": "allow"})
        worker.join(5)

        kinds = []
        while "quarantine.changed" not in kinds:
            kinds.append(ws.receive_json()["type"])
        assert "approval.resolved" in kinds and "audit" in kinds

    assert result["res"].status_code == 200, result["res"].text
    assert not (project / "README.md").exists()
    [entry] = client.get("/api/quarantine", headers=H).json()
    restored = client.post(f"/api/quarantine/{entry['id']}/restore", headers=H).json()
    assert restored["restored"][0]["integrity"] == "ok"
    assert (project / "README.md").read_text() == "# demo\n"


def test_denied_delete_via_rest(client, project):
    pid = _project(client, project)
    result: dict = {}
    worker = threading.Thread(target=lambda: result.setdefault(
        "res", client.post(f"/api/projects/{pid}/fs/delete", headers=H, json={"paths": ["src"]})))
    worker.start()
    for _ in range(200):
        pending = client.get("/api/approvals", headers=H).json()
        if pending:
            break
        threading.Event().wait(0.02)
    assert client.post(f"/api/approvals/{pending[0]['id']}", headers=H, json={"decision": "deny"}).status_code == 200
    worker.join(5)
    assert result["res"].status_code == 403 and result["res"].json()["denied"]
    assert (project / "src" / "main.py").exists()


def test_settings_write_and_scan(client, project):
    pid = _project(client, project)
    assert client.put("/api/settings", headers=H, json={"ask_before_delete": False}).json()["ask_before_delete"] is False
    assert client.put("/api/settings", headers=H, json={"llm_ctx_size": 99999}).status_code == 400
    assert client.put("/api/settings", headers=H, json={"no_such_key": 1}).status_code == 400
    res = client.post(f"/api/projects/{pid}/fs/delete", headers=H, json={"paths": ["README.md"]})
    assert res.status_code == 200  # YELLOW now: no prompt, still quarantined
    scan = client.post(f"/api/projects/{pid}/terminal/scan", headers=H, json={"command": "git push"}).json()
    assert scan["tier"] == "red" and scan["findings"][0]["category"] == "git_push"
    audit = client.get("/api/audit", headers=H).json()
    assert audit[0]["action"] == "delete" and audit[0]["tier"] == "yellow"


def test_vault_is_write_only(client):
    assert client.put("/api/vault/OPENAI_API_KEY", headers=H, json={"value": "sk-1"}).status_code == 200
    listing = client.get("/api/vault", headers=H).json()
    assert listing == {"backend": "aes-gcm-keyfile", "names": ["OPENAI_API_KEY"]}
    assert "sk-1" not in json.dumps(listing)
    assert client.put("/api/vault/bad name", headers=H, json={"value": "x"}).status_code in (400, 404)
    assert client.delete("/api/vault/OPENAI_API_KEY", headers=H).json()["deleted"] is True


def test_engine_process_handshake(tmp_path):
    """The contract sidecar.rs relies on: SUTRA_READY on stdout, token auth, exit on stdin EOF."""
    env = {**os.environ, "SUTRA_DATA_DIR": str(tmp_path / "root"), "SUTRA_TOKEN": TOKEN,
           "SUTRA_PARENT_WATCH": "stdin"}
    main_py = Path(__file__).resolve().parents[1] / "main.py"
    proc = subprocess.Popen([sys.executable, "-I", "-u", str(main_py)], env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        line = proc.stdout.readline()
        assert line.startswith("SUTRA_READY "), line
        port = json.loads(line.split(" ", 1)[1])["port"]
        base = f"http://127.0.0.1:{port}"
        assert httpx.get(f"{base}/api/system", timeout=5).status_code == 401
        system = httpx.get(f"{base}/api/system", headers=H, timeout=5).json()
        assert system["startup"]["data_dir"] == str((tmp_path / "root").resolve())
        assert (tmp_path / "root" / "sutra.db").exists()

        second = subprocess.run([sys.executable, "-I", "-u", str(main_py)], env=env, capture_output=True,
                                text=True, timeout=20, stdin=subprocess.DEVNULL)
        assert second.returncode == 3 and "already_running" in second.stdout

        proc.stdin.close()  # the shell exiting
        assert proc.wait(timeout=10) == 0 or proc.returncode is not None
    finally:
        if proc.poll() is None:
            proc.kill()


# --- Phase 2 endpoints ------------------------------------------------------------------
def test_setup_and_hardware_endpoints(client):
    state = client.get("/api/setup", headers=H).json()
    assert {r["id"] for r in state["requirements"]} >= {"llama", "model", "git"}
    assert state["setup_complete"] is False and state["hardware"]["logical_cores"] >= 1
    assert client.post("/api/setup/install", headers=H, json={"ids": ["bogus"]}).status_code == 400
    done = client.post("/api/setup/complete", headers=H).json()
    assert done["setup_complete"] is True
    assert client.get("/api/llm", headers=H).json()["running"] is False
    red = client.post("/api/watchdog/redact", headers=H,
                      json={"worker": "w", "command": "x", "exit_code": 0,
                            "output": "OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz1234"}).json()
    assert "sk-abc" not in red["text"]


def test_workers_guides_budgets_and_tasks(client, project):
    slots = [{"id": "g", "provider": "deepseek", "model": "deepseek-chat", "tier": "frontier", "key_names": ["DS"]},
             {"id": "w", "provider": "ollama", "model": "qwen2.5-coder", "tier": "local"}]
    assert client.put("/api/workers", headers=H, json={"slots": [{"provider": "nope", "model": "x"}]}).status_code == 400
    out = client.put("/api/workers", headers=H, json={"slots": slots}).json()
    assert [s["id"] for s in out["slots"]] == ["g", "w"] and out["slots"][0]["keys"][0]["stored"] is False
    assert client.put("/api/guides", headers=H, json={"primary": "zzz"}).status_code == 400
    assert client.put("/api/guides", headers=H, json={"primary": "g", "secondary": "g"}).status_code == 400
    assert client.put("/api/guides", headers=H, json={"primary": "g", "secondary": "w"}).json()["guides"] == \
        {"primary": "g", "secondary": "w"}
    assert client.put("/api/budgets", headers=H, json={"total_usd": 5, "paused": True}).json()["paused"] is True
    assert client.put("/api/budgets", headers=H, json={"total_usd": -1}).status_code == 422

    pid = client.post("/api/projects", headers=H, json={"name": "Demo", "root_path": str(project)}).json()["id"]
    task = client.post(f"/api/projects/{pid}/tasks", headers=H, json={"prompt": "Add a test"}).json()
    assert task["status"] == "planning"
    detail = client.get(f"/api/tasks/{task['id']}", headers=H).json()
    assert detail["task"]["id"] == task["id"]
    assert client.get("/api/tasks/nope", headers=H).status_code == 404
    assert client.post(f"/api/tasks/{task['id']}/answer", headers=H,
                       json={"step_id": "missing", "text": "x"}).status_code == 404


def test_rule_capture_endpoints(client, project):
    pid = client.post("/api/projects", headers=H, json={"name": "Demo", "root_path": str(project)}).json()["id"]
    assert client.post(f"/api/projects/{pid}/corrections", headers=H, json={"text": "Always use pnpm"}).json() == \
        {"suggestion": None}
    sug = client.post(f"/api/projects/{pid}/corrections", headers=H, json={"text": "always use pnpm"}).json()
    rules = client.post(f"/api/projects/{pid}/rules/accept", headers=H,
                        json={"signal_id": sug["suggestion"]["signal_id"], "rule": "Use pnpm, not npm"}).json()
    assert rules["rules"] == ["Use pnpm, not npm"]
    assert client.get(f"/api/projects/{pid}/rules", headers=H).json()["rules"] == ["Use pnpm, not npm"]


def test_phase3_code_endpoints(client, project):
    import shutil
    pid = client.post("/api/projects", headers=H, json={"name": "Demo", "root_path": str(project)}).json()["id"]
    rmap = client.get(f"/api/projects/{pid}/repo-map", headers=H).json()
    assert "src/main.py" in rmap["map"] and rmap["parsers"]["python"]
    assert client.get(f"/api/projects/{pid}/ponytail", headers=H).json()["mode"] == "full"
    assert client.put(f"/api/projects/{pid}/ponytail", headers=H, json={"mode": "ultra"}).json()["mode"] == "ultra"
    assert client.put(f"/api/projects/{pid}/ponytail", headers=H, json={"mode": "max"}).status_code == 422
    review = client.post(f"/api/projects/{pid}/review", headers=H,
                         json={"diff": "--- a/x.py\n+++ b/x.py\n@@ -0,0 +1 @@\n+eval(data)\n"}).json()
    assert review["approve"] is False and review["level"] == "ultra"
    audit = client.get(f"/api/projects/{pid}/audit", headers=H).json()
    assert "score" in audit and audit["files"] == 1
    if shutil.which("git") is None:
        return
    engine = client.app.state.engine
    import asyncio
    base = asyncio.run(engine.git.ensure_repo(project))["baseline"]
    (project / "src" / "main.py").write_text("print('changed')\n")
    hist = client.get(f"/api/projects/{pid}/history", headers=H).json()
    assert hist["git"] and hist["commits"][0]["commit"] == base
    assert client.get(f"/api/projects/{pid}/history/{base}", headers=H).status_code == 200

    async def deny(**kw):
        return False

    async def allow(**kw):
        assert kw["tier"] == "red" and kw["kind"] == "rollback"
        return True

    engine.approvals.request = deny
    assert client.post(f"/api/projects/{pid}/rollback", headers=H, json={"commit": base}).status_code == 403
    assert (project / "src" / "main.py").read_text() == "print('changed')\n"
    engine.approvals.request = allow
    res = client.post(f"/api/projects/{pid}/rollback", headers=H, json={"commit": base}).json()
    assert res["changed"] and res["saved"]                     # the unsaved edit was committed first
    assert (project / "src" / "main.py").read_text() == "print('hi')\n"
    assert client.post(f"/api/projects/{pid}/rollback", headers=H, json={"commit": "../../etc"}).status_code == 422


def _wait_job(client, job_id, tries=200):
    import time as _t
    for _ in range(tries):
        job = client.get(f"/api/jobs/{job_id}", headers=H).json()
        if job["status"] != "running":
            return job
        _t.sleep(0.05)
    raise AssertionError("job did not finish")


def test_phase4_hub_endpoints(client, tmp_path, paths):
    status = client.get("/api/ocr/status", headers=H).json()
    assert "rapidocr" in status["backends"] and "markdown" in status["formats"]
    assert client.post("/api/ocr/run", headers=H, json={"path": "relative.pdf"}).status_code == 400
    assert client.post("/api/ocr/run", headers=H, json={"path": str(tmp_path / "gone.pdf")}).status_code == 404

    docs = tmp_path / "kb"
    docs.mkdir()
    (docs / "faq.md").write_text("Refunds are processed within 7 working days.")
    # The data folder itself cannot be indexed.
    assert client.post("/api/rag/sources", headers=H, json={"path": str(paths.root)}).status_code == 400
    src = client.post("/api/rag/sources", headers=H, json={"path": str(docs), "watch": True}).json()
    job = client.post(f"/api/rag/sources/{src['id']}/index", headers=H).json()
    done = _wait_job(client, job["id"])
    assert done["status"] == "done" and done["result"]["indexed"] == 1
    hits = client.post("/api/rag/search", headers=H, json={"query": "refund days"}).json()
    assert hits[0]["name"] == "faq.md"
    answer = client.post("/api/rag/ask", headers=H, json={"query": "refund days"}).json()
    assert answer["passages"]                      # no local model in tests: passages only

    catalog = client.get("/api/mcp/catalog", headers=H).json()
    assert {"github", "postgres", "playwright", "notion"} <= {c["name"] for c in catalog}
    assert client.put("/api/mcp/servers", headers=H, json={"name": "Bad!", "command": "npx"}).status_code == 400

    macro = client.put("/api/macros", headers=H, json={"name": "Ping", "steps": [
        {"type": "notify", "text": "hello {{inputs.who}}"}], "inputs": ["who"]}).json()
    job = client.post(f"/api/macros/{macro['id']}/run", headers=H, json={"inputs": {"who": "Asha"}}).json()
    run = _wait_job(client, job["id"])["result"]
    assert run["status"] == "completed" and run["log"][0]["output"]["text"] == "hello Asha"

    trig = client.post("/api/triggers", headers=H, json={"name": "nightly", "kind": "cron",
                                                         "spec": {"cron": "0 2 * * *"},
                                                         "action": {"macro_id": macro["id"]}}).json()
    assert client.get("/api/triggers", headers=H).json()[0]["next_fire"]
    assert client.post("/api/triggers", headers=H, json={"name": "x", "kind": "cron", "spec": {"cron": "bad"},
                                                         "action": {"macro_id": "m"}}).status_code == 400
    assert client.delete(f"/api/triggers/{trig['id']}", headers=H).json() == {"ok": True}

    api = {"openapi": "3.0.0", "servers": [{"url": "https://api.example.com"}],
           "paths": {"/ping": {"get": {"operationId": "ping"}}}}
    conn = client.post("/api/connectors/import-openapi", headers=H, json={"name": "demo", "document": api}).json()
    assert conn["operations"][0]["id"] == "ping"

    dash = client.get("/api/dashboard", headers=H).json()
    assert "totals" in dash and "slots" in dash
    board = client.get("/api/board", headers=H).json()
    assert "savings" in board
    export = client.post("/api/board/export", headers=H).json()
    assert Path(export["file"]).parent == paths.exports
    assert client.post("/api/arena", headers=H, json={"prompt": "hi", "slots": ["only-one"]}).status_code == 422
