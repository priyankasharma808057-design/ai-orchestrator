"""The engine wiring for Aurora: routes for the HUD, memories, contacts, connectors, voice replies and assets."""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from connectors.custom_builder import BuilderError, preset, webhook_connector
from core.auth import TAURI_ORIGINS, TOKEN_HEADER
from core.settings_schema import SettingError, validate
from core.vault import FileKeyCipher
from main import create_app

TOKEN = "aurora-token"
H = {TOKEN_HEADER: TOKEN}


@pytest.fixture
def client(paths):
    app = create_app(paths, token=TOKEN, origins=list(TAURI_ORIGINS),
                     cipher=FileKeyCipher(paths.data / "vault.key"), approval_timeout=10)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c


def engine_of(client):
    return client.app.state.engine


def test_open_actions_carry_a_one_use_id_not_a_path(client):
    launched = []
    engine_of(client).apps._launcher = launched.append
    r = client.post("/api/aurora/route", json={"text": "open youtube"}, headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "success" and body["tier"] == 0
    action = body["actions"][0]
    assert action["do"] == "open" and "target" not in action and len(action["id"]) >= 12
    assert client.post("/api/aurora/open", json={"id": action["id"]}, headers=H).json() == {"opened": "YouTube"}
    assert launched and launched[0].target.startswith("https://")
    # The id works once only, and a made-up one opens nothing.
    assert client.post("/api/aurora/open", json={"id": action["id"]}, headers=H).status_code == 404
    assert client.post("/api/aurora/open", json={"id": "x" * 16}, headers=H).status_code == 404


def test_event_and_cancel_on_unknown_sessions_are_harmless(client):
    r = client.post("/api/aurora/event", json={"session": "nope", "kind": "silence"}, headers=H)
    assert r.json()["state"] == "idle"
    r = client.post("/api/aurora/cancel", json={"session": "nope"}, headers=H)
    assert r.json()["title"] == "Cancelled"
    assert client.post("/api/aurora/event", json={"session": "a", "kind": "rm -rf"}, headers=H).status_code == 422


def test_governor_and_new_settings(client):
    status = client.get("/api/governor", headers=H).json()
    assert status["profile"]["name"] in ("lite", "balanced", "performance")
    r = client.put("/api/settings", json={"voice_reply_mode": "chimes", "hotkey_target": "quickbar",
                                          "voice_hi": "hi_IN-rohan-medium", "mcp_idle_seconds": 45}, headers=H)
    assert r.status_code == 200, r.text
    with pytest.raises(SettingError):
        validate({"voice_reply_mode": "loud"})
    with pytest.raises(SettingError):
        validate({"voice_en": "en_GB-alan-medium"})
    assert validate({"wake_word": False}) == {"wake_word": False}


def test_memory_tab_round_trip(client):
    r = client.post("/api/memories", json={"rule_text": "Never book meetings before 10 am", "category": "schedule"},
                    headers=H)
    assert r.status_code == 200, r.text
    mid = r.json()["id"]
    r = client.patch(f"/api/memories/{mid}", json={"enabled": False}, headers=H)
    assert r.json()["enabled"] is False
    assert client.patch("/api/memories/missing", json={"enabled": True}, headers=H).status_code == 404
    listing = client.get("/api/memories", headers=H).json()
    assert [m["id"] for m in listing["memories"]] == [mid]
    assert client.delete(f"/api/memories/{mid}", headers=H).json() == {"deleted": mid}
    saved = client.post("/api/memories/text", json={"text": "I prefer short replies.\nMy manager is Asha."},
                        headers=H).json()
    assert len(saved["memories"]) >= 2


def test_memories_reach_worker_rules(client):
    engine = engine_of(client)
    engine.memories.add("Always reply in Hinglish", "style")
    assert "Always reply in Hinglish" in engine._worker_rules("any-project")


def test_contacts(client):
    r = client.post("/api/contacts", json={"name": "Ravi", "phone": "+91 98765 43210"}, headers=H)
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    assert client.post("/api/contacts", json={"name": "Nobody"}, headers=H).status_code == 400
    vcf = "BEGIN:VCARD\nFN:Asha\nTEL:+919800000000\nEND:VCARD\n"
    assert client.post("/api/contacts/import", json={"text": vcf}, headers=H).json() == {"imported": 1}
    assert {c["name"] for c in client.get("/api/contacts", headers=H).json()} == {"Ravi", "Asha"}
    assert client.delete(f"/api/contacts/{cid}", headers=H).json() == {"deleted": cid}


def test_google_needs_the_users_own_client_id(client):
    status = client.get("/api/google", headers=H).json()
    assert status["configured"] is False and {s["service"] for s in status["services"]} >= {"gmail", "calendar"}
    assert client.post("/api/google/gmail/connect", headers=H).status_code == 400
    assert client.post("/api/google/nope/connect", headers=H).status_code == 404
    assert client.put("/api/google/client", json={"client_id": "123.apps.googleusercontent.com"},
                      headers=H).json() == {"configured": True}
    assert client.get("/api/google", headers=H).json()["configured"] is True


def test_mcp_import_keeps_keys_in_the_vault(client):
    doc = {"mcpServers": {"Files": {"command": "npx", "args": ["-y", "server-filesystem", "C:/notes"],
                                    "env": {"API_KEY": "sk-live-123456"}}}}
    import json
    r = client.post("/api/mcp/import", json={"text": json.dumps(doc)}, headers=H)
    assert r.status_code == 200, r.text
    assert "sk-live-123456" not in r.text
    assert client.post("/api/mcp/import", json={"text": "{}"}, headers=H).status_code == 400
    assert client.get("/api/mcp/cached", headers=H).json() == []


def test_webhook_and_presets():
    cfg = webhook_connector("zap", "https://hooks.zapier.com/hooks/catch/1/abc/", secret="ZAP_KEY")
    assert cfg["base_url"] == "https://hooks.zapier.com" and cfg["operations"][0]["path"] == "/hooks/catch/1/abc/"
    assert cfg["auth"] == {"type": "bearer", "secret": "ZAP_KEY"}
    with pytest.raises(BuilderError):
        webhook_connector("zap", "ftp://example.com/x")
    with pytest.raises(BuilderError):
        webhook_connector("zap", "https://example.com/x?key=secret")
    gh = preset("github")
    assert gh["headers"]["X-GitHub-Api-Version"] and gh["auth"]["type"] == "bearer"
    assert preset("notion")["headers"] == {"Notion-Version": "2022-06-28"}
    from connectors.custom_builder import validate_connector
    with pytest.raises(BuilderError):
        validate_connector({"name": "x", "base_url": "https://a.b", "headers": {"Authorization": "Bearer k"}})


def test_webhook_route(client):
    r = client.post("/api/connectors/webhook", json={"name": "homeassistant",
                                                     "url": "http://192.168.1.5:8123/api/webhook/lights"}, headers=H)
    assert r.status_code == 200, r.text
    assert client.post("/api/connectors/webhook", json={"name": "Bad Name!", "url": "https://x.y/"},
                       headers=H).status_code == 400


def test_voice_output_and_assets_routes(client):
    status = client.get("/api/voice/output", headers=H).json()
    assert status["mode"] == "auto"
    spoken = client.post("/api/voice/speak", json={"text": "Namaste"}, headers=H).json()
    assert spoken["spoken"] is False and "voice" in spoken["reason"].lower()   # no Piper on this machine
    assert client.post("/api/voice/stop", headers=H).json() == {"stopped": False}
    plan = client.get("/api/assets", headers=H).json()
    ids = {a["id"] for a in plan["assets"]}
    assert {"whisper-cli", "piper", "voice:hi_IN-pratham-medium", "llm"} <= ids
    assert plan["installing"] is False
    assert client.delete("/api/assets/voice:hi_IN-pratham-medium", headers=H).status_code == 400
    assert client.post("/api/assets/install", json={"ids": ["nope"]}, headers=H).status_code == 400
    client.put("/api/settings", json={"skip_local_llm": True}, headers=H)
    assert "llm" not in {a["id"] for a in client.get("/api/assets", headers=H).json()["assets"]}


def test_results_are_spoken_only_for_voice_requests(client):
    engine = engine_of(client)
    calls = []

    async def speak(text, *, via_voice=False, outcome="success", reply_id=None):
        calls.append((text, via_voice, outcome, reply_id))

    engine.voice_out.speak = speak
    report = {"status": "done", "spoken_brief": "You have 2 emails."}

    async def run():
        engine.mark_voice("job1")
        await engine._aurora_emit({"type": "lane.report", "job": "job1", "report": report})
        await engine._aurora_emit({"type": "lane.report", "job": "job2", "report": report})
        await engine._aurora_emit({"type": "aurora.result", "session": "s1", "state": "blocked",
                                   "result": {"spoken_brief": "Couldn't finish."}})
        await engine._aurora_emit({"type": "lane.progress", "job": "job1"})

    asyncio.run(run())
    assert calls == [("You have 2 emails.", True, "success", "job1"),
                     ("You have 2 emails.", False, "success", "job2"),
                     ("Couldn't finish.", False, "blocked", "s1")]


def test_lane_chip_rejects_unknown_chips(client):
    assert client.post("/api/lane/chip", json={"chip": "rm:all"}, headers=H).status_code == 400
    assert client.get("/api/lane/jobs", headers=H).json() == []
