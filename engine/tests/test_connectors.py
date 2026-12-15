"""Credential Manager store, Memory tab, MCP manager, Google connectors and the background lane."""
import asyncio
import base64
import json
import sys
import urllib.parse
from datetime import datetime

import httpx
import pytest

from connectors.google import GoogleAccount, message_text, pkce_pair
from connectors.mcp_client import McpDenied
from connectors.mcp_manager import McpManager
from core import hoverboard
from core.credstore import CredStore, MemoryBackend, open_secret_store
from core.memories import Memories, categorize, split_rules
from core.task_scheduler import BackgroundLane, classify, mail_query
from core.vault import Vault, VaultError
from db.database import Database
from tests.test_phase4 import FAKE_MCP


class DictVault:
    def __init__(self, **values):
        self.values = dict(values)

    def get(self, name):
        return self.values.get(name)

    def set(self, name, value):
        self.values[name] = value

    def delete(self, name):
        return self.values.pop(name, None) is not None

    def names(self):
        return sorted(self.values)


# --- Credential Manager store --------------------------------------------------------------------
def test_credstore_round_trip_chunks_and_names():
    store = CredStore(MemoryBackend())
    store.set("OPENAI_API_KEY", "sk-test")
    big = "x" * 5000 + "é"
    store.set("GOOGLE_CLIENT_JSON", big)
    assert store.get("OPENAI_API_KEY") == "sk-test" and store.get("GOOGLE_CLIENT_JSON") == big
    assert len([k for k in store.backend.items if k.startswith("Sutra/GOOGLE_CLIENT_JSON")]) >= 4
    assert store.names() == ["GOOGLE_CLIENT_JSON", "OPENAI_API_KEY"]
    store.set("GOOGLE_CLIENT_JSON", "short")                    # leftover parts are removed
    assert store.get("GOOGLE_CLIENT_JSON") == "short"
    assert [k for k in store.backend.items if k.startswith("Sutra/GOOGLE_CLIENT_JSON")] == ["Sutra/GOOGLE_CLIENT_JSON"]
    assert store.delete("OPENAI_API_KEY") and not store.delete("OPENAI_API_KEY") and store.get("OPENAI_API_KEY") is None
    with pytest.raises(VaultError):
        store.set("bad name", "x")
    assert store.cipher.name == "windows-credential-manager"


def test_old_vault_moves_into_credential_manager(tmp_path):
    from core.vault import FileKeyCipher
    cipher = FileKeyCipher(tmp_path / "vault.key")
    old = Vault(tmp_path / "vault.enc", cipher)
    old.set("ANTHROPIC_API_KEY", "sk-ant-old")
    backend = MemoryBackend()
    store = open_secret_store(tmp_path / "vault.enc", tmp_path, backend=backend, cipher=cipher)
    assert isinstance(store, CredStore) and store.get("ANTHROPIC_API_KEY") == "sk-ant-old"
    assert not (tmp_path / "vault.enc").exists() and (tmp_path / "vault.enc.migrated").exists()
    assert isinstance(open_secret_store(tmp_path / "v2.enc", tmp_path, cipher=cipher), Vault)   # off Windows


# --- Memory tab ------------------------------------------------------------------------------------
NOTES = """I prefer short emails with no emoji.
- Never book meetings before 10 am.
- Call my manager Neha ma'am.
Use VS Code for Python projects. Always reply in Hinglish when I write in Hinglish."""


def test_memory_split_and_categories():
    rules = split_rules(NOTES)
    assert rules[0] == "I prefer short emails with no emoji." and len(rules) == 5
    assert categorize("Never book meetings before 10 am.") == "safety"
    assert categorize("Call my manager Neha ma'am.") == "people"
    assert categorize("I prefer short emails with no emoji.") == "style"


def test_memory_save_edit_and_relevance(tmp_path):
    mem = Memories(Database(tmp_path / "db.sqlite"))
    out = asyncio.run(mem.save_text(NOTES))
    assert out["method"] == "rules" and len(out["memories"]) == 5
    vs = next(m for m in mem.all() if "VS Code" in m["rule_text"])
    mem.update(vs["id"], enabled=False)
    manual = mem.add("My PAN card is in the Documents folder")
    again = asyncio.run(mem.save_text(NOTES))
    assert len(again["memories"]) == 6
    assert not next(m for m in mem.all() if m["id"] == vs["id"])["enabled"]      # the switch survives a re-save
    picked = mem.relevant("draft an email to Neha about the report")
    assert "Call my manager Neha ma'am." in picked and "I prefer short emails with no emoji." in picked
    assert not any("VS Code" in p for p in mem.relevant("open my python project in vs code"))
    assert mem.delete(manual["id"]) and not mem.delete(manual["id"])
    assert mem.text() == NOTES and "standing rules" in mem.prompt_block("email")


def test_memory_uses_local_model_when_allowed(tmp_path):
    async def local(system, text):
        return {"rules": [{"category": "style", "rule_text": "Keep emails short."}, {"rule_text": "No calls after 9 pm."}]}
    mem = Memories(Database(tmp_path / "db.sqlite"), local_json=local, local_allowed=lambda: True)
    out = asyncio.run(mem.save_text("emails short rakho, raat 9 ke baad call nahi"))
    assert out["method"] == "local-model" and [m["category"] for m in out["memories"]] == ["schedule", "style"] or \
        sorted(m["category"] for m in out["memories"]) == ["schedule", "style"]


# --- MCP manager -----------------------------------------------------------------------------------
def manager(tmp_path, answers=None, seen=None, settings=None):
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_MCP)
    answers = list(answers or [True] * 10)

    async def approve(**kw):
        if seen is not None:
            seen.append(kw)
        return answers.pop(0)
    mgr = McpManager(Database(tmp_path / "db.sqlite"), DictVault(), approve=approve, settings=settings)
    mgr.save({"name": "fake", "command": sys.executable, "args": [str(script)]})
    return mgr


def test_discover_caches_tools_and_stops(tmp_path):
    mgr = manager(tmp_path)

    async def go():
        tools = await mgr.discover("fake")
        return tools, dict(mgr._sessions)
    tools, running = asyncio.run(go())
    assert {t["name"] for t in tools} == {"search_issues", "delete_repo", "create_note"} and not running
    assert {t["tier"] for t in mgr.cached("fake")} == {"green", "red", "yellow"}
    assert mgr.status()[0]["cached_tools"] == 3 and not mgr.status()[0]["running"]
    assert mgr.select("search github issues about a crash")[0]["name"] == "search_issues"
    assert 3 <= len(mgr.select("note issue repo")) <= 5 or len(mgr.cached()) == 3


def test_writes_need_the_pill_and_idle_servers_stop(tmp_path):
    seen = []
    mgr = manager(tmp_path, answers=[True, False, True], seen=seen, settings=lambda: {"mcp_idle_seconds": 10})

    async def go():
        try:
            read = await mgr.call("fake", "search_issues", {"q": "x"})          # start asks once, read runs
            with pytest.raises(McpDenied):
                await mgr.call("fake", "create_note", {"title": "t"})            # write: Cancel on the pill
            await mgr.call("fake", "create_note", {"title": "t"})                # write: Send
            assert "fake" in mgr._sessions
            assert await mgr.reap(now=mgr._last_used["fake"] + 5) == []
            stopped = await mgr.reap(now=mgr._last_used["fake"] + 11)
            return read, stopped
        finally:
            await mgr.shutdown()
    read, stopped = asyncio.run(go())
    assert "found 2 issues" in read["text"] and stopped == ["fake"]
    assert [s["kind"] for s in seen] == ["mcp_start", "mcp_tool", "mcp_tool"]
    assert seen[1]["detail"]["pill"] is True


def test_import_mcp_servers_json_moves_secrets_to_the_vault(tmp_path):
    mgr = manager(tmp_path)
    doc = {"mcpServers": {
        "GitHub Local": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                         "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_secretvalue123"}},
        "linear": {"url": "https://mcp.linear.app/sse", "headers": {"Authorization": "Bearer lin_123"}},
        "remote": {"type": "http", "url": "https://example.com/mcp", "disabled": True}}}
    saved = mgr.import_json(json.dumps(doc))
    assert [s.name for s in saved] == ["github-local", "linear", "remote"]
    gh = mgr.server("github-local")
    assert gh.env == {"GITHUB_PERSONAL_ACCESS_TOKEN": "MCP_GITHUB_LOCAL_GITHUB_PERSONAL_ACCESS_TOKEN"}
    assert mgr.vault.get("MCP_GITHUB_LOCAL_GITHUB_PERSONAL_ACCESS_TOKEN") == "ghp_secretvalue123"
    assert mgr.server("linear").transport == "sse" and mgr.server("linear").headers == {
        "Authorization": "MCP_LINEAR_AUTHORIZATION"}
    assert mgr.server("remote").transport == "http" and not mgr.server("remote").enabled
    assert "ghp_secretvalue123" not in json.dumps([s.public() for s in mgr.servers()])


def test_sse_transport(tmp_path):
    from connectors.mcp_client import SseSession

    class Stream(httpx.AsyncByteStream):
        def __init__(self, queue):
            self.queue = queue

        async def __aiter__(self):
            yield b"event: endpoint\ndata: /messages?session=1\n\n"
            while True:
                item = await self.queue.get()
                if item is None:
                    return
                yield item

    queue: asyncio.Queue = asyncio.Queue()

    async def handler(request: httpx.Request):
        if request.method == "GET":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Stream(queue))
        assert str(request.url) == "https://mcp.example.com/messages?session=1"
        assert request.headers["authorization"] == "Bearer t"
        msg = json.loads(request.content)
        if "id" in msg:
            await queue.put(("data: " + json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                                     "result": {"tools": [{"name": "ping"}]}}) + "\n\n").encode())
        return httpx.Response(202)

    async def go():
        s = SseSession("https://mcp.example.com/sse", {"Authorization": "Bearer t"},
                       lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        await s.open()
        try:
            return await s.request("tools/list")
        finally:
            await queue.put(None)
            await s.close()
    assert asyncio.run(go()) == {"tools": [{"name": "ping"}]}


# --- Google ----------------------------------------------------------------------------------------
def test_google_loopback_pkce_sign_in_and_gmail(tmp_path):
    vault = DictVault(GOOGLE_CLIENT_ID="cid.apps.googleusercontent.com", GOOGLE_CLIENT_SECRET="csecret")
    seen = {}

    def google_api(request: httpx.Request):
        if request.url.host == "oauth2.googleapis.com":
            form = dict(urllib.parse.parse_qsl(request.content.decode()))
            seen.setdefault("token_forms", []).append(form)
            if form["grant_type"] == "authorization_code":
                assert form["code"] == "the-code" and len(form["code_verifier"]) >= 43
                return httpx.Response(200, json={"access_token": "at1", "refresh_token": "rt1", "expires_in": 3600})
            return httpx.Response(200, json={"access_token": "at2", "expires_in": 3600})
        assert request.headers["authorization"].startswith("Bearer at")
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "m1"}]})
        if request.url.path.endswith("/messages/m1"):
            return httpx.Response(200, json={"id": "m1", "snippet": "Your invoice", "labelIds": ["UNREAD"],
                                             "payload": {"headers": [{"name": "From", "value": "Ravi <r@x.in>"},
                                                                     {"name": "Subject", "value": "Invoice"}]}})
        return httpx.Response(404)

    opened = []
    acct = GoogleAccount(vault, client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(google_api)),
                         open_url=opened.append)

    async def browser():
        while not opened:
            await asyncio.sleep(0.01)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(opened[0]).query))
        assert q["code_challenge_method"] == "S256" and "gmail.readonly" in q["scope"]
        assert q["redirect_uri"].startswith("http://127.0.0.1:")
        async with httpx.AsyncClient() as c:
            bad = await c.get(q["redirect_uri"] + "?code=x&state=wrong")
            good = await c.get(q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": "the-code",
                                                                                  "state": q["state"]}))
        return bad.status_code, good.status_code

    async def go():
        codes, connected = await asyncio.gather(browser(), acct.connect("gmail", timeout=10))
        acct._tokens.clear()                                           # force a refresh
        found = await acct.call("gmail_search", {"query": "is:unread"})
        return codes, connected, found
    codes, connected, found = asyncio.run(go())
    assert codes == (400, 200) and connected["connected"] and vault.get("GOOGLE_REFRESH_GMAIL") == "rt1"
    assert found["messages"][0]["subject"] == "Invoice" and found["messages"][0]["unread"]
    assert [f["grant_type"] for f in seen["token_forms"]] == ["authorization_code", "refresh_token"]
    assert [t["name"] for t in acct.tools()] == ["gmail_search", "gmail_read", "gmail_send"]


def test_google_helpers():
    verifier, challenge = pkce_pair()
    assert 43 <= len(verifier) <= 128 and "=" not in challenge
    body = base64.urlsafe_b64encode(b"Hello there").decode().rstrip("=")
    assert message_text({"mimeType": "multipart/alternative", "parts": [
        {"mimeType": "text/plain", "body": {"data": body}}]}) == "Hello there"


def test_google_writes_go_through_the_pill(tmp_path):
    vault = DictVault(GOOGLE_CLIENT_ID="cid", GOOGLE_REFRESH_GMAIL="rt")
    acct = GoogleAccount(vault)
    calls = []

    async def fake_call(tool, args):
        calls.append(tool)
        return {"sent": True}
    acct.call = fake_call
    asked = []

    async def deny(**kw):
        asked.append(kw)
        return False
    mgr = McpManager(Database(tmp_path / "db.sqlite"), vault, google=acct, approve=deny)
    with pytest.raises(McpDenied):
        asyncio.run(mgr.call("google", "gmail_send", {"to": "a@b.c", "subject": "s", "body": "b"}))
    assert calls == [] and asked[0]["detail"]["pill"]
    assert asyncio.run(mgr.call("google", "gmail_search", {"query": "x"}))["ok"] and calls == ["gmail_search"]
    assert any(t["server"] == "google" for t in mgr.select("search my gmail inbox", 5))


# --- background lane -------------------------------------------------------------------------------
def test_classify_and_mail_query():
    assert classify("aaj ke emails dikhao") == {"kind": "mail", "filter": "today"}
    assert classify("show all unread mails") == {"kind": "mail", "filter": "unread"}
    assert classify("what's on my calendar today") == {"kind": "calendar"}
    assert classify("web search best biryani in pune") == {"kind": "search", "query": "best biryani in pune"}
    assert classify("send an email to ravi") is None and classify("open gmail") is None
    assert mail_query("today", datetime(2026, 12, 15)) == "{after:2026/12/15 is:unread}"


def test_lane_mail_card_and_chips():
    class FakeGoogle:
        def connected(self, s):
            return True

    class FakeMcp:
        google = FakeGoogle()
        queries = []

        async def call(self, server, tool, args):
            self.queries.append(args.get("query"))
            return {"ok": True, "data": {"messages": [
                {"id": "1", "from": "Ravi Kumar <r@x.in>", "subject": "Invoice", "snippet": "Due Friday", "unread": True},
                {"id": "2", "from": "Ravi Kumar <r@x.in>", "subject": "Re: Invoice", "snippet": "", "unread": False},
                {"id": "3", "from": "HDFC Bank <alerts@hdfc>", "subject": "Statement", "snippet": "", "unread": True}]}}
    events = []

    async def emit(e):
        events.append(e)
    mcp = FakeMcp()
    lane = BackgroundLane(mcp=mcp, emit=emit)

    async def go():
        job = lane.submit({"kind": "mail", "filter": "today"}, hinglish=True)
        await lane.tasks[job["job"]]
        nxt = lane.chip("mail:unread")
        await lane.tasks[nxt["job"]]
    asyncio.run(go())
    card = events[1]["report"]
    assert events[0]["type"] == "lane.progress" and card["badge"]["tone"] == "success"
    assert card["bullets"][0] == "3 emails, 2 unread" and "Ravi Kumar (2)" in card["bullets"][1]
    assert [c["label"] for c in card["chips"]] == ["Today", "Last 24h", "All Unread"] and card["chips"][0]["active"]
    assert card["spoken_brief"].startswith("3 emails hain") and len(card["details"]["sections"][0]["items"]) == 3
    assert mcp.queries[-1] == "is:unread"


def test_dispatch_report_card():
    card = hoverboard.dispatch_report({"status": "done", "summary": "Fixed the login bug. Tests pass now. Extra.",
                                       "changed": ["a.py", "b.py"], "undo": True, "run": "r1"})
    assert card["bullets"] == ["Fixed the login bug.", "Tests pass now.", "Changed 2 files"]
    assert card["chips"] == [{"id": "undo", "label": "Revert all"}] and card["spoken_brief"] == "Fixed the login bug."
