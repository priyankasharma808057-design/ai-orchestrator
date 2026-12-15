"""App resolver, contacts, dictation, the 3-tier router, the Thin Local Executor and the Guider dispatcher."""
import asyncio
import json
import shutil
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from core import dictation
from core.command_router import CommandRouter, pick_index, whatsapp_links
from core.contacts import Contacts, clean_phone, parse_vcf
from core.dispatcher import GuiderDispatcher, detect_language, pick_role
from db.database import Database
from tests.conftest import auto_broker
from tools.app_resolver import AppResolver, compact
from tools.web_search import WebSearch, parse_duckduckgo
from tools.workspace_tools import WorkspaceTools, fuzzy_find
from workspace.git_worktree import Git
from workspace.sandbox import Quarantine, Sandbox

GIT = shutil.which("git")


def run(coro):
    return asyncio.run(coro)


APPS = [
    {"n": "WhatsApp", "k": "uwp", "t": "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"},
    {"n": "Google Chrome", "k": "lnk", "t": r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Google Chrome.lnk"},
    {"n": "Google Chrome", "k": "exe", "t": r"C:\Program Files\Google\Chrome\Application\chrome.exe"},
    {"n": "Visual Studio Code", "k": "lnk", "t": r"C:\Users\me\AppData\Roaming\Code.lnk"},
    {"n": "Spotify", "k": "uwp", "t": "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"},
]


def resolver(tmp_path, apps=APPS, opened=None):
    return AppResolver(tmp_path / "app_index.json", scanners=[lambda: list(apps)],
                       launcher=lambda r: opened.append(r) if opened is not None else None)


def contacts(tmp_path):
    c = Contacts(Database(tmp_path / "db.sqlite"))
    c.add("Rahul Sharma", phone="98765 43210")
    c.add("Rahul Verma", phone="+44 7700 900123")
    c.add("Priya", phone="9123456789")
    c.add("Rahul Email Only", email="r@example.com")
    return c


# --- dictation -------------------------------------------------------------------------------------
def test_dictation_cleans_fillers_and_spots_send():
    assert dictation.clean("um kal kal 5 baje milte hain , bhej do") == ("Kal 5 baje milte hain", True)
    assert dictation.clean("uh I I will be late you know") == ("I will be late", False)
    assert dictation.clean("send it") == ("", True)
    assert dictation.is_cancel("rehne do") and dictation.is_cancel("Cancel.") and not dictation.is_cancel("cancel the meeting")


# --- contacts --------------------------------------------------------------------------------------
def test_contacts_search_and_vcf(tmp_path):
    assert clean_phone("98765 43210") == "+919876543210"
    assert clean_phone("0044 7700 900123") == "+447700900123"
    c = contacts(tmp_path)
    found = c.search("rahul")
    assert [p["name"] for p in found] == ["Rahul Verma", "Rahul Sharma"] or \
        sorted(p["name"] for p in found) == ["Rahul Sharma", "Rahul Verma"]
    assert all(p["masked"].startswith("••••") for p in found)
    assert "Rahul Email Only" in [p["name"] for p in c.search("rahul", need="email")]
    assert [p["name"] for p in c.search("rah sha")] == ["Rahul Sharma"]
    vcf = "BEGIN:VCARD\nVERSION:3.0\nFN:Asha Rao\nTEL;TYPE=CELL:+91 99887 76655\nEND:VCARD\n"
    assert parse_vcf(vcf)[0]["name"] == "Asha Rao"
    assert c.import_vcf(vcf) == 1 and c.search("asha")[0]["phone"] == "+919988776655"
    cid = c.search("asha")[0]["id"]
    assert c.delete(cid) and not c.delete(cid)


# --- app resolver ----------------------------------------------------------------------------------
def test_resolver_prefers_shortcuts_and_falls_back_to_web(tmp_path):
    items = compact(APPS)
    chrome = [e for e in items if e["n"] == "Google Chrome"]
    assert len(chrome) == 1 and chrome[0]["k"] == "lnk"
    big = [{"n": f"App number {i}", "k": "exe", "t": "C:\\x\\" + "y" * 200} for i in range(400)]
    assert len(json.dumps(compact(big), separators=(",", ":")).encode()) <= 30 * 1024
    r = resolver(tmp_path)
    assert r.rebuild()["apps"] == 4 and (tmp_path / "app_index.json").stat().st_size < 30 * 1024
    assert r.resolve("chrome").label == "Google Chrome"
    assert r.resolve("vs code").label == "Visual Studio Code"
    web = r.resolve("youtube", query="lofi beats")
    assert web.kind == "web" and web.target.endswith("search_query=lofi+beats")
    assert r.resolve("netflix").target == "https://www.netflix.com/"
    assert r.resolve("zzqx unknown").kind == "none"
    assert r.youtube("lofi").target.startswith("https://www.youtube.com/results")   # no yt-dlp here


# --- router: tier 0 --------------------------------------------------------------------------------
class NoLocal:
    def local_llm_allowed(self):
        return False, "Lite profile"


def router(tmp_path, **kw):
    return CommandRouter(resolver=resolver(tmp_path), contacts=contacts(tmp_path), governor=NoLocal(), **kw)


@pytest.mark.parametrize("text,intent", [
    ("open chrome", {"intent": "open", "app": "chrome"}),
    ("spotify kholo", {"intent": "open", "app": "spotify"}),
    ("whatsapp kholo", {"intent": "open", "app": "whatsapp"}),
    ("play arijit singh songs on youtube", {"intent": "play", "query": "arijit singh songs"}),
    ("youtube pe lofi chalao", {"intent": "play", "query": "lofi"}),
    ("search mechanical keyboards on amazon", {"intent": "search", "app": "amazon", "query": "mechanical keyboards"}),
    ("google weather in pune", {"intent": "search", "app": "google", "query": "weather in pune"}),
    ("Rahul ko WhatsApp pe message bhejo", {"intent": "message", "contact": "Rahul", "text": ""}),
    ("message Priya on whatsapp saying running late", {"intent": "message", "contact": "Priya", "text": "running late"}),
])
def test_tier0_grammar(tmp_path, text, intent):
    assert router(tmp_path).tier0(text) == intent


def test_tier0_leaves_real_work_alone(tmp_path):
    r = router(tmp_path)
    assert r.tier0("summarise the pdfs in my downloads folder and email me the key points") is None
    assert r.tier0("why does my build fail") is None


def test_pick_index():
    assert pick_index("2 number wala", 3) == 1
    assert pick_index("2 number wala Rahul", 3) == 1
    assert pick_index("doosra", 3) == 1 and pick_index("last one", 3) == 2 and pick_index("first", 3) == 0
    assert pick_index("7", 3) is None and pick_index("kal milte hain", 3) is None


def test_whatsapp_links():
    app, web = whatsapp_links("+91 98765 43210", "kal milte hain")
    assert app == "whatsapp://send?phone=919876543210&text=kal%20milte%20hain"
    assert web.startswith("https://web.whatsapp.com/send?phone=919876543210")


def test_whatsapp_flow_chips_silence_pill_and_send(tmp_path):
    r = router(tmp_path)
    first = run(r.route("Rahul ko WhatsApp pe message bhejo"))
    assert first["state"] == "choose" and [c["id"] for c in first["chips"]] == ["1", "2"]
    assert all("+91" not in c["sub"] and "+44" not in c["sub"] for c in first["chips"])
    sid = first["session"]
    names = [c["label"] for c in first["chips"]]
    picked = run(r.route("2 number wala", session=sid))
    assert picked["state"] == "listening" and picked["listen_ms"] == 2500 and picked["title"].endswith(names[1])
    assert picked["actions"][0]["do"] == "open" and picked["actions"][0]["target"].startswith("whatsapp://send?phone=")
    quiet = run(r.event(sid, "silence"))
    assert quiet["state"] == "needs_input" and quiet["banner"] == "Please type or speak your message" and quiet["input"]
    pill = run(r.route("um kal 5 baje milte hain", session=sid))
    assert pill["state"] == "confirm" and pill["pill"]["seconds"] == 2
    assert pill["actions"] == [{"do": "paste", "text": "Kal 5 baje milte hain", "delay_ms": 0}]
    sent = run(r.event(sid, "pill_done"))
    assert sent["state"] == "success" and sent["actions"] == [{"do": "press", "key": "enter"}]
    assert sid not in r.sessions


def test_whatsapp_bhej_do_skips_the_pill_and_cancel_stops(tmp_path):
    r = router(tmp_path)
    one = run(r.route("Priya ko whatsapp pe message bhejo"))          # one match: no chips
    assert one["state"] == "listening"
    sent = run(r.route("main pahunch gaya bhej do", session=one["session"]))
    assert sent["state"] == "success" and [a["do"] for a in sent["actions"]] == ["paste", "press"]
    again = run(r.route("Rahul ko whatsapp pe message bhejo"))
    stopped = run(r.route("rehne do", session=again["session"]))
    assert stopped["state"] == "idle" and again["session"] not in r.sessions
    missing = run(r.route("Zorawar ko whatsapp pe message bhejo"))
    assert missing["state"] == "needs_input" and "contacts" in missing["title"]


def test_open_and_play_return_actions(tmp_path):
    r = router(tmp_path)
    out = run(r.route("open chrome"))
    assert out["state"] == "success" and out["actions"][0]["launch"] == "lnk" and out["tier"] == 0
    out = run(r.route("youtube pe lofi chalao"))
    assert "youtube.com" in out["actions"][0]["target"]


# --- router: tier 1 / tier 2 -----------------------------------------------------------------------
class FakeLocal:
    def __init__(self):
        self.calls = 0

    async def chat_json(self, system, user, max_tokens=200):
        self.calls += 1
        return {"intent": "open", "app": "spotify"}, {}


class Allowed:
    def local_llm_allowed(self):
        return True, "ok"


def test_tier1_only_when_governor_allows(tmp_path):
    llm = FakeLocal()
    r = CommandRouter(resolver=resolver(tmp_path), contacts=contacts(tmp_path), governor=Allowed(), llm=llm)
    out = run(r.route("mujhe kuch gaane sunne hain"))
    assert out["tier"] == 1 and out["actions"][0]["label"] == "Spotify" and llm.calls == 1
    lite = router(tmp_path, llm=llm)
    blocked = run(lite.route("mujhe kuch gaane sunne hain"))
    assert blocked["tier"] == 2 and blocked["state"] == "blocked" and llm.calls == 1


@dataclass
class Slot:
    id: str
    enabled: bool = True


@dataclass
class Reply:
    text: str


class FakePool:
    def __init__(self, script):
        self.script = list(script)
        self.seen = []

    def slots(self):
        return [Slot("guider"), Slot("gemini"), Slot("sonnet")]

    async def call(self, slot_id, messages, **kw):
        self.seen.append((slot_id, messages))
        item = self.script.pop(0)
        return Reply(item if isinstance(item, str) else json.dumps(item))


class FakeGuide:
    def guides(self):
        return "guider", None


SETTINGS = {"worker_fast_slot": "gemini", "worker_deep_slot": "sonnet"}


def make_tools(paths, project, *, git=None):
    box = Sandbox(project, quarantine=Quarantine(paths.quarantine), approvals=auto_broker(True),
                  ask_before_delete=lambda: True, protected=[paths.data], project_id="p1")

    async def web(query, limit):
        return [{"title": "Result", "url": "https://example.com", "snippet": f"about {query}"}]
    return WorkspaceTools(box, git=git, web_search=web)


def test_dispatcher_routes_to_deep_worker_masks_and_reports(paths, project):
    (project / ".env").write_text("OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz123456\n")
    pool = FakePool([
        {"role": "deep", "brief": "Fix the greeting in src/main.py", "spoken_brief": "Fixing the greeting."},
        {"tool": "read_file_lines", "args": {"path": ".env"}},
        {"tool": "apply_patch", "args": {"path": "src/main.py", "old": "print('hi')", "new": "print('hello')"}},
        {"final": "Maine greeting badal di hai."},
    ])
    events = []

    async def emit(e):
        events.append(e)
    d = GuiderDispatcher(pool=pool, guide=FakeGuide(), settings=lambda: SETTINGS, emit=emit)
    report = run(d.dispatch("main.py mein greeting fix karo na, code mein hai", tools=make_tools(paths, project)))
    assert report["status"] == "done" and report["role"] == "deep" and report["changed"] == ["src/main.py"]
    assert report["language"].startswith("Hinglish") and report["summary"] == "Maine greeting badal di hai."
    assert (project / "src" / "main.py").read_text() == "print('hello')\n"
    assert [s for s, _ in pool.seen] == ["guider", "sonnet", "sonnet", "sonnet"]
    sent = json.dumps([m for _, msgs in pool.seen for m in msgs])
    assert "abcdefghijklmnopqrstuvwxyz" not in sent and "{{SECRET_1}}" in sent
    texts = [e["text"] for e in events]
    assert "Reading .env" in texts and "Editing main.py" in texts and texts[-1] == "Done"


def test_dispatcher_auto_heals_twice_then_stops(paths, project):
    fail = {"tool": "verify_build", "args": {"command": "python -c \"import sys; sys.exit(3)\""}}
    pool = FakePool([{"role": "deep", "brief": "x"}, fail, fail, fail])
    d = GuiderDispatcher(pool=pool, guide=FakeGuide(), settings=lambda: SETTINGS)
    report = run(d.dispatch("fix the build", tools=make_tools(paths, project)))
    assert report["status"] == "blocked" and "two repair attempts" in report["summary"]
    heal_notes = [m["content"] for _, msgs in pool.seen for m in msgs if "repair attempt" in m["content"]]
    assert any("1 of 2" in n for n in heal_notes) and any("2 of 2" in n for n in heal_notes)


def test_dispatcher_needs_a_model():
    class Empty(FakePool):
        def slots(self):
            return []
    d = GuiderDispatcher(pool=Empty([]), guide=type("G", (), {"guides": lambda self: (None, None)})(),
                         settings=lambda: {})
    assert run(d.dispatch("anything"))["status"] == "blocked"
    assert pick_role("refactor this python function") == "deep" and pick_role("summarise my notes") == "fast"
    assert detect_language("मुझे मदद चाहिए").startswith("Hindi") and detect_language("open the file") == "English"


def test_router_hands_real_work_to_the_dispatcher(tmp_path):
    pool = FakePool([{"role": "fast", "brief": "q"}, {"final": "Two results found."}])
    results = []

    async def emit(e):
        results.append(e)
    d = GuiderDispatcher(pool=pool, guide=FakeGuide(), settings=lambda: SETTINGS)

    async def go():
        r = router(tmp_path, dispatcher=d, emit=emit)
        first = await r.route("summarise what changed in the tax rules this year")
        assert first["state"] == "processing" and first["tier"] == 2
        await r.tasks[first["session"]]
    run(go())
    card = results[-1]["result"]
    assert results[-1]["type"] == "aurora.result" and card["bullets"] == ["Two results found."]
    assert card["badge"] == {"text": "Done", "tone": "success"} and card["spoken_brief"] == "Two results found."
    assert pool.seen[1][0] == "gemini"


# --- Thin Local Executor ---------------------------------------------------------------------------
def test_workspace_tools_jail_patch_and_create(paths, project):
    t = make_tools(paths, project)
    assert not run(t.call("read_file_lines", {"path": "../outside.txt"}))["ok"]
    assert not run(t.call("read_file_lines", {"path": str(paths.data / "x")}))["ok"]
    assert not run(t.call("rm_rf", {}))["ok"]
    tree = run(t.call("list_tree", {}))
    assert tree["ok"] and "main.py" in tree["output"]
    assert "print('hi')" in run(t.call("search_code", {"pattern": "print"}))["output"]
    fuzzy = run(t.call("apply_patch", {"path": "src/main.py", "old": "print( 'hi' )", "new": "print('hey')"}))
    assert fuzzy["ok"] and (project / "src" / "main.py").read_text() == "print('hey')\n"
    assert run(t.call("create_file", {"path": "docs/new.md", "content": "# new\n"}))["ok"]
    assert not run(t.call("create_file", {"path": "docs/new.md", "content": "again"}))["ok"]
    moved = run(t.call("move_or_rename_batch", {"moves": [{"from": "docs/new.md", "to": "docs/notes.md"}]}))
    assert moved["ok"] and (project / "docs" / "notes.md").exists()
    assert "example.com" in run(t.call("web_search", {"query": "x"}))["output"]
    assert fuzzy_find("alpha\nbeta\ngamma\n", "beta \n") is not None


def test_workspace_secret_round_trip(paths, project):
    t = make_tools(paths, project)
    key = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
    (project / "config.py").write_text(f"KEY = '{key}'\nDEBUG = True\n")
    out = run(t.call("read_file_lines", {"path": "config.py"}))["output"]
    assert key not in out and "{{SECRET_1}}" in out
    run(t.call("apply_patch", {"path": "config.py", "old": "DEBUG = True", "new": "DEBUG = False"}))
    run(t.call("create_file", {"path": "copy.py", "content": "KEY = '{{SECRET_1}}'\n"}))
    assert key in (project / "copy.py").read_text() and key in (project / "config.py").read_text()


@pytest.mark.skipif(GIT is None, reason="git not installed")
def test_workspace_undo_rolls_back_the_run(tmp_path, paths, project):
    git = Git(lambda: GIT, worktree_root=tmp_path / "wt")
    t = make_tools(paths, project, git=git)
    run(t.call("apply_patch", {"path": "src/main.py", "old": "print('hi')", "new": "print('bye')"}))
    run(t.call("create_file", {"path": "notes.txt", "content": "one\ntwo\n"}))
    assert t.baseline
    changes = {c["path"]: c for c in run(t.changes())}
    assert changes["src/main.py"]["added"] == 1 and changes["src/main.py"]["removed"] == 1
    assert "+print('bye')" in changes["src/main.py"]["patch"]
    assert changes["notes.txt"]["new"] and "+two" in changes["notes.txt"]["patch"]
    run(t.undo())
    assert (project / "src" / "main.py").read_text() == "print('hi')\n"


@pytest.mark.skipif(GIT is None, reason="git not installed")
def test_router_report_carries_diffs_and_reverts(tmp_path, paths, project):
    git = Git(lambda: GIT, worktree_root=tmp_path / "wt")
    tools = make_tools(paths, project, git=git)
    events = []

    class Dispatcher:
        def ready(self):
            return True, ""

        async def dispatch(self, text, tools=None, web_only=None):
            await tools.call("apply_patch", {"path": "src/main.py", "old": "print('hi')", "new": "print('bye')"})
            return {"status": "done", "summary": "Changed the greeting.", "changed": ["src/main.py"], "undo": True}

    async def emit(e):
        events.append(e)

    r = CommandRouter(resolver=resolver(tmp_path), contacts=contacts(tmp_path), dispatcher=Dispatcher(), emit=emit,
                      tools_for=lambda: tools)

    async def go():
        r.tier2("change the greeting")
        await asyncio.gather(*r.tasks.values())
        card = events[-1]["result"]
        assert card["details"]["sections"][0]["type"] == "diff"
        assert card["details"]["sections"][0]["files"][0]["path"] == "src/main.py"
        await r.revert(card["id"])
        with pytest.raises(KeyError):
            await r.revert(card["id"])

    run(go())
    assert (project / "src" / "main.py").read_text() == "print('hi')\n"


# --- web search ------------------------------------------------------------------------------------
DDG = ('<div class="result"><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg='
       'https%3A%2F%2Fexample.org%2Fpage&amp;rut=1">Example <b>Page</b></a>'
       '<a class="result__snippet" href="x">A short <b>snippet</b></a></div></div>')


def test_parse_duckduckgo():
    assert parse_duckduckgo(DDG, 5) == [{"title": "Example Page", "url": "https://example.org/page",
                                         "snippet": "A short snippet"}]


def test_web_search_falls_back_to_duckduckgo():
    def handler(request: httpx.Request):
        if "tavily" in request.url.host:
            return httpx.Response(500)
        return httpx.Response(200, text=DDG)
    ws = WebSearch(secret=lambda name: "tv-key" if name == "TAVILY_API_KEY" else None, settings=lambda: {},
                   client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert ws.provider() == "tavily"
    assert run(ws("pune weather"))[0]["url"] == "https://example.org/page"
