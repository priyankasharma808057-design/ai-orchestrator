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
        assert hello["settings"] == {"ask_before_delete": True}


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
    assert client.put("/api/settings", headers=H, json={"ask_before_delete": False}).json() == {"ask_before_delete": False}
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
    """The contract sidecar.rs relies on: ORCH_READY on stdout, token auth, exit on stdin EOF."""
    env = {**os.environ, "ORCH_APP_ROOT": str(tmp_path / "root"), "ORCH_TOKEN": TOKEN,
           "ORCH_PARENT_WATCH": "stdin"}
    main_py = Path(__file__).resolve().parents[1] / "main.py"
    proc = subprocess.Popen([sys.executable, "-I", "-u", str(main_py)], env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        line = proc.stdout.readline()
        assert line.startswith("ORCH_READY "), line
        port = json.loads(line.split(" ", 1)[1])["port"]
        base = f"http://127.0.0.1:{port}"
        assert httpx.get(f"{base}/api/system", timeout=5).status_code == 401
        system = httpx.get(f"{base}/api/system", headers=H, timeout=5).json()
        assert system["startup"]["app_root"] == str((tmp_path / "root").resolve())
        assert (tmp_path / "root" / "data" / "orchestrator.db").exists()

        second = subprocess.run([sys.executable, "-I", "-u", str(main_py)], env=env, capture_output=True,
                                text=True, timeout=20, stdin=subprocess.DEVNULL)
        assert second.returncode == 3 and "already_running" in second.stdout

        proc.stdin.close()  # the shell exiting
        assert proc.wait(timeout=10) == 0 or proc.returncode is not None
    finally:
        if proc.poll() is None:
            proc.kill()
