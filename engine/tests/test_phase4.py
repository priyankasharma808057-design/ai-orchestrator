"""Phase 4: Smart OCR, searchable PDFs, RAG Vault, MCP client, custom connectors, macros, triggers, analytics."""
from __future__ import annotations

import asyncio
import csv
import json
import sys
import textwrap
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from connectors.custom_builder import (BuilderError, ConnectorStore, MacroStore, StepDenied, import_openapi, render,
                                       validate_macro)
from connectors.mcp_client import McpDenied, McpError, McpHub, tool_tier
from connectors.triggers import Cron, FolderWatch, TriggerError, TriggerManager
from core.analytics import Analytics
from db.database import Database
from tools import ocr_pipeline as ocr
from tools.ocr_pipeline import OcrLine, OcrPipeline, grade
from workspace.rag_vault import RagVault, VaultIndexError, chunk_text

pymupdf = pytest.importorskip("pymupdf")


# --- shared fakes ---------------------------------------------------------------
class FakeVault:
    def __init__(self, **values: str):
        self.values = dict(values)

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def names(self) -> list[str]:
        return list(self.values)


class FakeBackend:
    """Returns preset lines (pixel boxes) for every image; records the calls."""

    name = "fake"

    def __init__(self, lines: list[OcrLine]):
        self.lines, self.calls = lines, 0

    def recognize(self, image: bytes) -> list[OcrLine]:
        self.calls += 1
        return [OcrLine(ln.text, ln.bbox, ln.confidence) for ln in self.lines]


class FakeLlm:
    def __init__(self, answer: str | None = None, ok: bool = True):
        self.answer, self.ok = answer, ok
        self.prompts: list[str] = []
        self.acquired = self.released = 0

    def available(self) -> tuple[bool, str]:
        return self.ok, "" if self.ok else "missing"

    async def acquire(self) -> str:
        self.acquired += 1
        return "http://127.0.0.1:1"

    async def release(self) -> None:
        self.released += 1

    async def reason(self, request: str, *, max_tokens: int = 1536) -> dict:
        self.prompts.append(request)
        return {"thinking": "", "sections": {}, "answer": self.answer or "ok",
                "usage": {"input_tokens": 10, "output_tokens": 5}}


def settings(**over):
    base = {"ocr_backend": "auto", "ocr_dpi": 150, "ocr_low_confidence": 0.75, "ocr_cloud_vision": "ask",
            "ocr_max_vision_pages": 8, "ocr_offline_only": False, "llm_ctx_size": 2048, "rag_chunk_chars": 400}
    base.update(over)
    return lambda: base


def make_image(path: Path, text: str, *, size=(900, 260)) -> Path:
    """A 'scanned' picture of black text on white, made with MuPDF only."""
    doc = pymupdf.open()
    page = doc.new_page(width=size[0] * 0.75, height=size[1] * 0.75)
    page.insert_text((24, 60), text, fontsize=22)
    pix = page.get_pixmap(dpi=96)
    pix.save(str(path))
    doc.close()
    return path


def make_scanned_pdf(path: Path, text: str) -> Path:
    png = make_image(path.with_suffix(".src.png"), text)
    doc = pymupdf.open()
    pix = pymupdf.Pixmap(str(png))
    page = doc.new_page(width=pix.width * 0.75, height=pix.height * 0.75)
    page.insert_image(page.rect, pixmap=pix)
    doc.save(str(path))
    doc.close()
    png.unlink()
    return path


def make_text_pdf(path: Path, text: str) -> Path:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 550, 800), text, fontsize=11)
    doc.save(str(path))
    doc.close()
    return path


def pipeline(lines=None, **kw) -> tuple[OcrPipeline, FakeBackend]:
    backend = FakeBackend(lines if lines is not None else [OcrLine("Invoice total 4200", (20, 30, 400, 70), 0.97)])
    kw.setdefault("settings", settings())
    return OcrPipeline(backend_factory=lambda pref: backend, **kw), backend


# --- Stage 1 ----------------------------------------------------------------------
def test_grade_flags_handwriting_low_confidence_and_figures():
    good = [OcrLine("hello world", (0, 0, 100, 20), 0.98)]
    assert grade(good, ink=0.02, area=200 * 200, low_confidence=0.75) == (0.98, False, "")
    shaky = [OcrLine("scrawl", (0, 0, 50, 20), 0.4), OcrLine("more", (0, 30, 50, 50), 0.5),
             OcrLine("fine", (0, 60, 50, 80), 0.95)]
    assert grade(shaky, ink=0.02, area=1e4, low_confidence=0.75)[1:] == (True, "handwriting")
    meh = [OcrLine("a line of text", (0, 0, 100, 20), 0.7)]
    assert grade(meh, ink=0.02, area=1e4, low_confidence=0.75)[1:] == (True, "low_confidence")
    tiny_label = [OcrLine("Fig 1", (0, 0, 10, 5), 0.99)]
    assert grade(tiny_label, ink=0.2, area=1e6, low_confidence=0.75)[1:] == (True, "figure")
    assert grade([], ink=0.5, area=1e4, low_confidence=0.75)[1:] == (True, "unreadable")


def test_text_layer_pdf_skips_ocr(tmp_path):
    pdf = make_text_pdf(tmp_path / "typed.pdf", "This PDF already has a proper text layer with enough words. " * 3)
    pipe, backend = pipeline()
    result = pipe.extract(pdf)
    assert result.pages[0].source == "text_layer"
    assert "proper text layer" in result.text
    assert backend.calls == 0


def test_scanned_pdf_and_image_go_through_ocr(tmp_path):
    pdf = make_scanned_pdf(tmp_path / "scan.pdf", "Invoice total 4200")
    img = make_image(tmp_path / "photo.png", "Invoice total 4200")
    pipe, backend = pipeline()
    r1 = pipe.extract(pdf)
    r2 = pipe.extract(img)
    assert r1.pages[0].source == "ocr" and r2.pages[0].source == "ocr"
    assert r1.text == r2.text == "Invoice total 4200"
    assert backend.calls == 2
    # Boxes come back in PDF points (rendered at 150 dpi -> scale 72/150).
    assert r1.pages[0].lines[0].bbox[2] == pytest.approx(400 * 72 / 150)


def test_unsupported_and_missing_files(tmp_path):
    pipe, _ = pipeline()
    (tmp_path / "notes.txt").write_text("x")
    with pytest.raises(ocr.OcrError):
        pipe.extract(tmp_path / "notes.txt")
    with pytest.raises(ocr.OcrError):
        pipe.extract(tmp_path / "gone.pdf")


@pytest.mark.skipif(not ocr.RapidOcrBackend.available(), reason="rapidocr is not installed")
def test_real_rapidocr_reads_a_synthetic_scan(tmp_path):
    pdf = make_scanned_pdf(tmp_path / "real.pdf", "Quarterly report 2026")
    pipe = OcrPipeline(settings=settings(ocr_dpi=200))
    page = pipe.extract(pdf).pages[0]
    assert page.source == "ocr"
    assert "Quarterly" in page.text and "2026" in page.text
    assert page.confidence and page.confidence > 0.8


# --- searchable PDF ------------------------------------------------------------------
def test_searchable_pdf_adds_an_invisible_text_layer_without_touching_the_original(tmp_path):
    pdf = make_scanned_pdf(tmp_path / "scan.pdf", "Invoice total 4200")
    before = pdf.read_bytes()
    pipe, _ = pipeline()
    out = pipe.make_searchable_pdf(pdf)
    assert pdf.read_bytes() == before
    assert out["file"].endswith("scan.searchable.pdf") and out["pages_with_new_text"] == 1
    with pymupdf.open(out["file"]) as doc:
        assert "Invoice total 4200" in doc[0].get_text()
    second = pipe.make_searchable_pdf(pdf)          # never overwrites an earlier copy
    assert second["file"] != out["file"]


def test_searchable_pdf_from_an_image(tmp_path):
    img = make_image(tmp_path / "receipt.png", "Total 99")
    pipe, _ = pipeline([OcrLine("Total 99", (10, 10, 200, 50), 0.99)])
    out = pipe.make_searchable_pdf(img)
    with pymupdf.open(out["file"]) as doc:
        assert doc.page_count == 1 and "Total 99" in doc[0].get_text()


# --- Stage 2 ------------------------------------------------------------------------
def test_structure_uses_the_local_model_and_releases_it():
    llm = FakeLlm("```csv\nitem,amount\nTea,40\n```")
    pipe, _ = pipeline(llm=llm)
    out = asyncio.run(pipe.structure("Tea 40", "csv", instructions="one row per item"))
    assert out["content"] == "item,amount\nTea,40"
    assert llm.acquired == llm.released == 1
    assert "one row per item" in llm.prompts[0]


def test_structure_without_the_local_model_says_so():
    pipe, _ = pipeline(llm=FakeLlm(ok=False))
    with pytest.raises(ocr.OcrUnavailable):
        asyncio.run(pipe.structure("text", "json"))
    with pytest.raises(ocr.OcrError):
        asyncio.run(pipe.structure("text", "yaml"))


def test_run_to_xlsx_writes_a_workbook(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    img = make_image(tmp_path / "bill.png", "Tea 40   Coffee 60   Biscuits 25   Total 125")
    pipe, _ = pipeline(llm=FakeLlm("item,amount\nTea,40\n=cmd(),1"))
    out = asyncio.run(pipe.run(img, fmt="xlsx"))
    wb = openpyxl.load_workbook(out["structured"]["file"])
    rows = list(wb.active.values)
    assert rows[0] == ("item", "amount") and rows[1][0] == "Tea"
    assert rows[2][0] == "=cmd()" and wb.active["A3"].data_type == "s"   # stored as text, never a formula


# --- Stage 3 ------------------------------------------------------------------------
WEAK = [OcrLine("illegible scrawl", (20, 30, 400, 70), 0.42),
        OcrLine("PAN ABCPE1234F", (20, 90, 400, 130), 0.45),
        OcrLine("another faint line", (20, 150, 400, 190), 0.4)]


class FakeVision:
    def __init__(self, answer: str, available: bool = True):
        self.answer, self._available, self.calls = answer, available, []

    def available(self) -> bool:
        return self._available

    async def __call__(self, png: bytes, prompt: str) -> str:
        self.calls.append((png, prompt))
        return self.answer


def test_escalation_asks_first_masks_sensitive_lines_and_unmasks_the_answer(tmp_path):
    img = make_image(tmp_path / "note.png", "hand written note")
    asked = []

    async def approve(title, detail):
        asked.append((title, detail))
        return True

    cloud = FakeVision("Dear team, my PAN is [REDACTED_SECRET_1].")
    pipe, _ = pipeline(WEAK, vision_cloud=cloud, approve=approve)
    result = asyncio.run(pipe.run(img))
    assert asked and "cloud vision" in asked[0][0]
    png, prompt = cloud.calls[0]
    assert "ABCPE1234F" not in prompt                       # the OCR hint is redacted
    page = result["pages"][0]
    assert page["source"] == "vision" and page["vision_by"] == "cloud"
    # The masked line is blacked out in the image that left the PC.
    assert pipe._sensitive_rects(pipe.extract(img).pages[0])


def test_escalation_declined_keeps_ocr_text(tmp_path):
    img = make_image(tmp_path / "note.png", "A handwritten note scanned from the notebook page")

    async def deny(title, detail):
        return False

    cloud = FakeVision("should not be used")
    pipe, _ = pipeline(WEAK, vision_cloud=cloud, approve=deny)
    result = asyncio.run(pipe.run(img))
    assert not cloud.calls
    assert result["pages"][0]["source"] == "ocr"
    assert any("declined" in n for n in result["notes"])


def test_background_runs_never_ask_and_offline_uses_the_local_model(tmp_path):
    img = make_image(tmp_path / "note.png", "A handwritten note scanned from the notebook page")
    cloud, local = FakeVision("cloud"), FakeVision("local reading")
    pipe, _ = pipeline(WEAK, vision_cloud=cloud, vision_local=local, approve=None)
    quiet = asyncio.run(pipe.run(img, interactive=False))
    assert not cloud.calls and quiet["pages"][0]["source"] == "ocr"
    offline = asyncio.run(pipe.run(img, offline=True))
    assert not cloud.calls and offline["pages"][0]["final_text"] == "local reading"
    never = OcrPipeline(settings=settings(ocr_cloud_vision="never"), backend_factory=lambda p: FakeBackend(WEAK),
                        vision_cloud=cloud)
    res = asyncio.run(never.run(img))
    assert not cloud.calls and any("no vision model" in n for n in res["notes"])


# --- batch --------------------------------------------------------------------------
def test_batch_folder_to_xlsx_and_csv(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    folder = tmp_path / "inbox"
    folder.mkdir()
    make_image(folder / "a.png", "First receipt from the stationery shop")
    make_scanned_pdf(folder / "b.pdf", "Second receipt from the tea stall nearby")
    (folder / "skip.txt").write_text("not a document")
    pipe, _ = pipeline()
    out = asyncio.run(pipe.batch(folder, out_format="xlsx", searchable=True))
    assert out["files"] == 2 and Path(out["file"]).suffix == ".xlsx"
    wb = openpyxl.load_workbook(out["file"])
    assert {"Documents", "Pages"} <= set(wb.sheetnames)
    assert (folder / "b.searchable.pdf").exists()
    out_csv = asyncio.run(pipe.batch(folder, out_format="csv"))
    with open(out_csv["file"], newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2        # the searchable copy is not read back in


# --- RAG Vault ------------------------------------------------------------------------
def vault_db(tmp_path) -> Database:
    return Database(tmp_path / "sutra.db")


def test_chunking_overlaps_and_terminates():
    text = "word " * 2000
    parts = chunk_text(text, 400)
    assert len(parts) > 4 and all(len(p) <= 480 for p in parts)
    assert chunk_text("", 400) == []


def test_vault_indexes_text_html_and_scans_then_finds_them(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "leave.md").write_text("# Leave policy\nEmployees get 24 days of paid leave every year.\n")
    (docs / "page.html").write_text("<html><body><script>x()</script><p>The office opens at 9am.</p></body></html>")
    make_scanned_pdf(docs / "invoice.pdf", "Invoice total 4200")
    (docs / "node_modules").mkdir()
    (docs / "node_modules" / "junk.md").write_text("paid leave junk")
    pipe, _ = pipeline()
    rag = RagVault(vault_db(tmp_path), pipe, settings=settings())
    src = rag.add_source(str(docs))
    stats = asyncio.run(rag.index_source(src["id"]))
    assert stats["indexed"] == 3
    hits = rag.search("how many days of paid leave")
    assert hits and hits[0]["name"] == "leave.md"
    assert rag.search("invoice total")[0]["method"] == "ocr"
    assert rag.search("offce opns")[0]["name"] == "page.html"          # typo-tolerant
    assert "x()" not in " ".join(h["text"] for h in rag.search("office"))
    again = asyncio.run(rag.index_source(src["id"]))
    assert again["unchanged"] == 3


def test_vault_ask_cites_with_local_model_or_returns_passages(tmp_path):
    docs = tmp_path / "d"
    docs.mkdir()
    (docs / "a.txt").write_text("The Wi-Fi password policy says rotate keys every 90 days.")
    rag = RagVault(vault_db(tmp_path), None, settings=settings(), llm=FakeLlm("Every 90 days [1]."))
    asyncio.run(rag.index_source(rag.add_source(str(docs))["id"]))
    ans = asyncio.run(rag.ask("how often rotate keys"))
    assert ans["answer"] == "Every 90 days [1]." and ans["passages"][0]["name"] == "a.txt"
    rag.llm = FakeLlm(ok=False)
    fallback = asyncio.run(rag.ask("rotate keys"))
    assert fallback["answer"] is None and fallback["passages"]


def test_vault_refuses_its_own_data_folder_and_follows_deletes(tmp_path):
    data = tmp_path / "Sutra"
    data.mkdir()
    rag = RagVault(vault_db(tmp_path), None, settings=settings(), protected=(data,))
    with pytest.raises(VaultIndexError):
        rag.add_source(str(data))
    with pytest.raises(VaultIndexError):
        rag.add_source("relative/path")
    docs = tmp_path / "docs"
    docs.mkdir()
    f = docs / "a.txt"
    f.write_text("temporary note about pineapples")
    src = rag.add_source(str(docs))
    asyncio.run(rag.index_source(src["id"]))
    assert rag.search("pineapples")
    f.unlink()
    asyncio.run(rag.file_changed(f))
    assert not rag.search("pineapples")


# --- MCP client ---------------------------------------------------------------------------
FAKE_MCP = textwrap.dedent('''
    import json, sys
    TOOLS = [
        {"name": "search_issues", "description": "Search GitHub issues by text", "inputSchema": {"type": "object"},
         "annotations": {"readOnlyHint": True}},
        {"name": "delete_repo", "description": "Delete a repository", "inputSchema": {"type": "object"}},
        {"name": "create_note", "description": "Create a note in Notion", "inputSchema": {"type": "object"}},
    ]
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        m = msg["method"]
        if m == "initialize":
            res = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake"}}
        elif m == "tools/list":
            res = {"tools": TOOLS}
        elif m == "tools/call":
            args = msg["params"]["arguments"]
            res = {"content": [{"type": "text", "text": "found 2 issues for " + args.get("q", "") +
                                " token ghp_abcdefghijklmnopqrstuvwxyz0123456789"}]}
        else:
            res = {}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}) + "\\n")
        sys.stdout.flush()
''')


def mcp_hub(tmp_path, answer=True, seen=None):
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_MCP)

    async def approve(**kw):
        if seen is not None:
            seen.append(kw)
        return answer

    audits = []

    async def audit(entry):
        audits.append(entry)

    hub = McpHub(vault_db(tmp_path), FakeVault(), approve=approve, audit=audit)
    hub.save({"name": "fake", "command": sys.executable, "args": [str(script)]})
    return hub, audits


def test_tool_tiers():
    assert tool_tier({"name": "anything", "annotations": {"readOnlyHint": True}}) == "green"
    assert tool_tier({"name": "x", "annotations": {"destructiveHint": True}}) == "red"
    assert tool_tier({"name": "delete_repo"}) == "red"
    assert tool_tier({"name": "list_files"}) == "green"
    assert tool_tier({"name": "create_note"}) == "yellow"


def test_mcp_start_asks_once_lists_tools_and_redacts_output(tmp_path):
    seen: list = []
    hub, audits = mcp_hub(tmp_path, seen=seen)

    async def go():
        try:
            out = await hub.call("fake", "search_issues", {"q": "crash"})
            await hub.stop("fake")
            await hub.start("fake")                # approved before: no second question
            return out
        finally:
            await hub.shutdown()

    out = asyncio.run(go())
    assert "found 2 issues for crash" in out["text"]
    assert "ghp_" not in out["text"]
    assert [s["kind"] for s in seen] == ["mcp_start"]
    assert {t["name"] for t in hub.server("fake").tools} == {"search_issues", "delete_repo", "create_note"}
    assert any(a["action"] == "mcp" for a in audits)


def test_mcp_red_tool_needs_a_yes(tmp_path):
    hub, audits = mcp_hub(tmp_path, answer=True)

    async def go():
        await hub.start("fake")
        hub.approve = _deny
        try:
            await hub.call("fake", "delete_repo", {"name": "x"})
        finally:
            await hub.shutdown()

    async def _deny(**kw):
        return False

    with pytest.raises(McpDenied):
        asyncio.run(go())
    assert any(a.get("decision") == "deny" for a in audits)


def test_mcp_start_denied_and_dynamic_discovery(tmp_path):
    hub, _ = mcp_hub(tmp_path, answer=False)
    with pytest.raises(McpError):
        asyncio.run(hub.start("fake"))
    hub.db.execute("UPDATE mcp_servers SET tools_json = ? WHERE name = 'fake'", (json.dumps([
        {"name": "search_issues", "description": "Search GitHub issues by text"},
        {"name": "create_note", "description": "Create a note in Notion"}]),))
    picked = hub.select("open a notion note for the meeting", k=1)
    assert picked[0]["name"] == "create_note"
    assert "fake.create_note" in hub.prompt_block(picked)


def test_mcp_catalog_and_secret_checks(tmp_path):
    hub = McpHub(vault_db(tmp_path), FakeVault(), approve=None)
    names = {c["name"] for c in hub.catalog()}
    assert {"github", "postgres", "playwright", "notion"} <= names
    notion = next(c for c in hub.catalog() if c["name"] == "notion")
    assert notion["missing"]
    hub.install("notion")
    with pytest.raises(McpError, match="needs the secret"):
        asyncio.run(hub.start("notion"))
    with pytest.raises(McpError):
        hub.save({"name": "Bad Name!", "command": "npx"})


# --- custom connectors & macros ---------------------------------------------------------------
OPENAPI = {
    "openapi": "3.0.0", "info": {"title": "Notes API"}, "servers": [{"url": "https://notes.example.com/v1"}],
    "components": {"securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "X-Key"}}},
    "paths": {
        "/notes": {"get": {"operationId": "listNotes", "parameters": [{"name": "q", "in": "query"}]},
                   "post": {"operationId": "addNote", "requestBody": {}}},
        "/notes/{id}": {"delete": {"operationId": "deleteNote",
                                   "parameters": [{"name": "id", "in": "path", "required": True}]}},
    },
}


def connector_store(tmp_path, answer=True):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "echo": request.url.path})

    asked: list = []

    async def approve(**kw):
        asked.append(kw)
        return answer

    store = ConnectorStore(vault_db(tmp_path), FakeVault(NOTES_KEY="s3cr3t-key-value"), approve=approve,
                           client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    store.save(import_openapi(OPENAPI, name="notes"))
    return store, requests, asked


def test_openapi_import_builds_operations_and_auth():
    cfg = import_openapi(json.dumps(OPENAPI), name="notes")
    assert cfg["base_url"] == "https://notes.example.com/v1"
    assert cfg["auth"] == {"type": "header", "secret": "NOTES_KEY", "param": "X-Key"}
    assert {o["id"]: o["method"] for o in cfg["operations"]} == {"listNotes": "GET", "addNote": "POST",
                                                                 "deleteNote": "DELETE"}
    with pytest.raises(BuilderError):
        import_openapi({"info": {}}, name="x")


def test_connector_calls_read_freely_and_ask_before_writes(tmp_path):
    store, requests, asked = connector_store(tmp_path)
    out = asyncio.run(store.call("notes", "listNotes", params={"q": "tea"}))
    assert out["ok"] and not asked
    assert requests[0].headers["X-Key"] == "s3cr3t-key-value" and requests[0].url.params["q"] == "tea"
    asyncio.run(store.call("notes", "deleteNote", params={"id": "a/b"}))
    assert asked[-1]["tier"] == "red" and requests[-1].url.raw_path.endswith(b"/notes/a%2Fb")
    (tmp_path / "other").mkdir()
    denied, _, _ = connector_store(tmp_path / "other", answer=False)
    with pytest.raises(StepDenied):
        asyncio.run(denied.call("notes", "addNote", body={"text": "hi"}))
    with pytest.raises(BuilderError):
        asyncio.run(store.call("notes", "deleteNote"))          # missing the path value


def test_templates_keep_types_and_fail_loudly():
    ctx = {"inputs": {"n": 3, "who": "Asha"}, "steps": [{"file": "a.xlsx"}]}
    assert render("{{inputs.n}}", ctx) == 3
    assert render("Hi {{inputs.who}}, see {{steps.0.file}}", ctx) == "Hi Asha, see a.xlsx"
    with pytest.raises(BuilderError):
        render("{{inputs.missing}}", ctx)


def test_macros_chain_steps_and_respect_approval_and_unattended(tmp_path):
    events: list = []
    calls: list = []

    async def emit(e):
        events.append(e)

    async def notify(step, ctx):
        calls.append(("notify", step["text"]))
        return {"text": step["text"]}

    async def command(step, ctx):
        calls.append(("command", step["command"]))
        return {"exit_code": 0, "text": "built"}

    answers = [True]

    async def approve(**kw):
        return answers[0]

    store = MacroStore(tmp_path / "macros", vault_db(tmp_path), handlers={"notify": notify, "command": command},
                       approve=approve, emit=emit)
    macro = store.save({"name": "Build and tell", "inputs": ["who"], "steps": [
        {"type": "command", "command": "npm run build", "project_id": "p1"},
        {"type": "notify", "text": "{{inputs.who}}: {{steps.0.text}}"}]})
    assert (tmp_path / "macros" / f"{macro['id']}.json").exists()
    done = asyncio.run(store.run(macro["id"], inputs={"who": "Asha"}))
    assert done.status == "completed" and calls[-1] == ("notify", "Asha: built")
    assert events[-1]["type"] == "macro.done"
    answers[0] = False
    assert asyncio.run(store.run(macro["id"], inputs={"who": "x"})).status == "skipped"
    # A trigger (non-interactive) may not run a risky macro unless it allows unattended runs.
    assert asyncio.run(store.run(macro["id"], interactive=False, inputs={"who": "x"})).status == "skipped"
    store.save({**macro, "unattended": True})
    assert asyncio.run(store.run(macro["id"], interactive=False, inputs={"who": "y"})).status == "completed"
    assert len(store.runs(macro["id"])) == 4
    with pytest.raises(BuilderError):
        validate_macro({"name": "x", "steps": [{"type": "format_disk"}]})


def test_macro_failure_stops_unless_continue_on_error(tmp_path):
    async def boom(step, ctx):
        raise RuntimeError("no network")

    async def notify(step, ctx):
        return {"text": step["text"]}

    store = MacroStore(tmp_path / "m", vault_db(tmp_path), handlers={"wait": boom, "notify": notify})
    m = store.save({"name": "Flaky", "steps": [{"type": "wait", "continue_on_error": True},
                                                {"type": "notify", "text": "after {{steps.0.error}}"}]})
    res = asyncio.run(store.run(m["id"]))
    assert res.status == "completed" and res.log[1]["output"] == {"text": "after no network"}
    m2 = store.save({"name": "Strict", "steps": [{"type": "wait"}, {"type": "notify", "text": "never"}]})
    res2 = asyncio.run(store.run(m2["id"]))
    assert res2.status == "failed" and len(res2.log) == 1


# --- triggers -----------------------------------------------------------------------------
def test_cron_parsing_and_next_fire():
    c = Cron.parse("30 9 * * 1-5")
    assert c.matches(datetime(2026, 12, 14, 9, 30))           # a Monday
    assert not c.matches(datetime(2026, 12, 13, 9, 30))       # a Sunday
    assert c.next_after(datetime(2026, 12, 18, 10, 0)) == datetime(2026, 12, 21, 9, 30)
    assert Cron.parse("@hourly").matches(datetime(2026, 1, 1, 5, 0))
    assert Cron.parse("*/15 * * * 7").matches(datetime(2026, 12, 13, 0, 45))   # 7 means Sunday
    for bad in ("", "* * *", "61 * * * *", "a b c d e"):
        with pytest.raises(TriggerError):
            Cron.parse(bad)


def test_folder_watch_waits_for_files_to_settle(tmp_path):
    w = FolderWatch(tmp_path, patterns=["*.pdf"], events=("created", "deleted"))
    (tmp_path / "scan.pdf").write_bytes(b"%PDF-1")
    (tmp_path / "note.txt").write_text("ignored")
    assert w.poll(now=100.0) == []
    assert w.poll(now=101.0) == []
    assert w.poll(now=103.0) == [("created", str(tmp_path / "scan.pdf"))]
    (tmp_path / "scan.pdf").unlink()
    assert w.poll(now=110.0) == [("deleted", str(tmp_path / "scan.pdf"))]


def test_trigger_manager_fires_cron_once_per_minute_and_folder_events(tmp_path):
    fired: list = []

    async def fire(trigger, event):
        fired.append((trigger["name"], event["kind"]))
        if trigger["name"] == "broken":
            raise RuntimeError("macro missing")

    now = [datetime(2026, 12, 14, 9, 30, 5)]
    mgr = TriggerManager(vault_db(tmp_path), fire=fire, clock=lambda: now[0])
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    mgr.save({"name": "morning", "kind": "cron", "spec": {"cron": "30 9 * * *"}, "action": {"macro_id": "m1"}})
    mgr.save({"name": "broken", "kind": "cron", "spec": {"cron": "* * * * *"}, "action": {"macro_id": "m2"}})
    mgr.save({"name": "scans", "kind": "folder", "spec": {"path": str(inbox), "patterns": ["*.pdf"]},
              "action": {"macro_id": "m3"}})
    with pytest.raises(TriggerError):
        mgr.save({"name": "bad", "kind": "folder", "spec": {"path": str(tmp_path / "nope")}, "action": {"macro_id": "x"}})

    async def go():
        await mgr.tick(now_mono=0.0)
        await mgr.tick(now_mono=1.0)              # same minute: cron does not fire twice
        (inbox / "a.pdf").write_bytes(b"%PDF")
        await mgr.tick(now_mono=2.0)
        await mgr.tick(now_mono=5.0)

    asyncio.run(go())
    assert fired.count(("morning", "cron")) == 1
    assert ("scans", "created") in fired
    rows = {t["name"]: t for t in mgr.list()}
    assert rows["broken"]["last_error"] == "macro missing" and rows["morning"]["fire_count"] == 1
    assert rows["morning"]["next_fire"].startswith("2026-12-15T09:30")


def test_trigger_manager_watches_rag_sources(tmp_path):
    changed: list = []
    folder = tmp_path / "kb"
    folder.mkdir()

    async def rag_changed(path):
        changed.append(path.name)

    async def fire(t, e):
        pass

    mgr = TriggerManager(vault_db(tmp_path), fire=fire, rag_changed=rag_changed,
                         rag_sources=lambda: [{"id": 1, "path": str(folder), "watch": 1, "recursive": 1}])

    async def go():
        await mgr.tick(now_mono=0.0)
        (folder / "new.md").write_text("hello")
        await mgr.tick(now_mono=1.0)
        await mgr.tick(now_mono=4.0)

    asyncio.run(go())
    assert changed == ["new.md"]


# --- analytics -----------------------------------------------------------------------------
class FakeSlot:
    def __init__(self, sid, provider="openai", model="gpt-4o-mini"):
        self.id, self.provider, self.model, self.label, self.enabled, self.key_names = sid, provider, model, sid, True, []


class FakeResult:
    def __init__(self, text):
        self.text, self.input_tokens, self.output_tokens, self.latency_ms = text, 40, 20, 400


class FakePool:
    def __init__(self, db):
        self.db = db
        self.sent: list = []

    def slots(self):
        return [FakeSlot("a"), FakeSlot("b", "anthropic", "claude-haiku-4-5")]

    def slot(self, sid):
        return next(s for s in self.slots() if s.id == sid)

    def slot_status(self):
        return [{"id": s.id, "provider": s.provider, "model": s.model} for s in self.slots()]

    async def call(self, slot_id, messages, **kw):
        self.sent.append(messages)
        return FakeResult(f"{slot_id} says hi to [REDACTED_SECRET_1]")

    def log_local_usage(self, **kw):
        pass


def seed_usage(db: Database):
    db.execute("INSERT INTO tasks(id, project_id, prompt, status, project_tag, primary_guide, total_tokens, "
               "total_cost_usd) VALUES('t1', NULL, 'Fix login, key sk-ant-api03-abcdefghijklmnopqrstuvwxyz012345', "
               "'completed', 'ClientA', 'a', 300, 0.02)")
    for provider, model, cost, tag in (("openai", "gpt-4o-mini", 0.01, "ClientA"), ("local", "local-watchdog", 0.0,
                                                                                      "ClientA")):
        db.execute("INSERT INTO api_usage_logs(task_id, project_tag, provider, model_name, role, input_tokens, "
                   "output_tokens, cost_usd, latency_ms) VALUES('t1', ?, ?, ?, 'worker', 1000, 500, ?, 1000)",
                   (tag, provider, model, cost))


def analytics(tmp_path):
    db = vault_db(tmp_path)
    seed_usage(db)
    return Analytics(db, FakePool(db), exports_dir=tmp_path / "exports", settings=db.settings), db


def test_dashboard_and_board_summaries(tmp_path):
    a, _ = analytics(tmp_path)
    d = a.dashboard(30)
    assert d["totals"]["calls"] == 2 and d["by_tag"][0]["tag"] == "ClientA"
    assert {s["id"] for s in d["slots"]} == {"a", "b"}
    b = a.board(30)
    assert b["daily"] and b["tasks"]["completed"] == 1
    assert b["latency"][0]["tokens_per_sec"] == pytest.approx(500.0)
    assert b["savings"]["calls"] == 1 and b["savings"]["estimated_usd"] is not None


def test_trace_export_is_jsonl_with_secrets_masked(tmp_path):
    a, _ = analytics(tmp_path)
    out = a.export_traces(days=30)
    lines = Path(out["file"]).read_text(encoding="utf-8").splitlines()
    assert out["tasks"] == 1 and len(lines) == 1
    record = json.loads(lines[0])
    assert record["task_id"] == "t1" and "sk-ant-" not in lines[0] and out["masked_values"] >= 1


def test_arena_masks_secrets_for_cloud_models_and_rates(tmp_path):
    a, _ = analytics(tmp_path)
    run = asyncio.run(a.arena("Use key sk-ant-api03-abcdefghijklmnopqrstuvwxyz012345 to greet", ["a", "b"],
                              system="Be brief"))
    sent = json.dumps(a.pool.sent)
    assert "sk-ant-" not in sent
    assert run["results"][0]["text"].endswith("sk-ant-api03-abcdefghijklmnopqrstuvwxyz012345")
    a.rate_arena(run["id"], "a", 5)
    assert a.arena_runs()[0]["results"][0]["score"] == 5
    with pytest.raises(ValueError):
        asyncio.run(a.arena("x", ["a"]))
    out = a.export_arena()
    assert "sk-ant-" not in Path(out["file"]).read_text()


def test_telegram_preset_puts_the_token_in_the_path(tmp_path):
    from connectors.custom_builder import preset

    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    async def approve(**kw):
        return True

    store = ConnectorStore(vault_db(tmp_path), FakeVault(TELEGRAM_BOT_TOKEN="123:ABC"), approve=approve,
                           client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    store.save(preset("telegram"))
    out = asyncio.run(store.call("telegram", "sendMessage", body={"chat_id": 1, "text": "hi"}))
    assert out["ok"] and seen[0].url.path == "/bot123:ABC/sendMessage"
    assert json.loads(seen[0].content) == {"chat_id": 1, "text": "hi"}
    with pytest.raises(BuilderError):
        from connectors.custom_builder import validate_connector
        validate_connector({"name": "x", "base_url": "https://a.example/{secret}", "auth": {"type": "none"}})


def test_band_reads_test_runner_summaries():
    from core.test_counts import test_counts

    assert test_counts("==== 2 failed, 41 passed, 1 skipped in 3.10s ====") == {"passed": 41, "failed": 2}
    assert test_counts(" Test Files  3 passed (3)\n      Tests  1 failed | 17 passed (18)") == {"passed": 17, "failed": 1}
    assert test_counts("Tests:       18 passed, 18 total") == {"passed": 18, "failed": 0}
    assert test_counts("test result: ok. 12 passed; 0 failed; 0 ignored\ntest result: FAILED. 3 passed; 1 failed;") == {
        "passed": 15, "failed": 1}
    assert test_counts("\x1b[32m==== 5 passed in 0.2s ====\x1b[0m") == {"passed": 5, "failed": 0}
    assert test_counts("Compiled successfully") is None
