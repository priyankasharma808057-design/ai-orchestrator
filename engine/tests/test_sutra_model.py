"""Sutra AI Core modes (A: deep planning, B: watchdog guard), think-tag handling, Indian PII redaction."""
import asyncio
import json

from core import bootstrap, llm_lifecycle
from core.config import Paths
from core.llm_lifecycle import extract_json
from core.prompts import MODE_A_SYSTEM, MODE_B_SYSTEM, split_think, think_sections
from core.watchdog import WATCHDOG_SYSTEM_PROMPT, Redactor, _verhoeff, contains_secret
from tests.test_local_ai import _lifecycle


def _valid_aadhaar(prefix="23456789012"):
    return next(prefix + str(d) for d in range(10) if _verhoeff(prefix + str(d)))


def test_split_think_variants():
    assert split_think("<think>a\nb</think>\n{\"x\": 1}") == ("a\nb", '{"x": 1}')
    assert split_think("<think></think>answer") == ("", "answer")
    assert split_think("no tags") == ("", "no tags")
    assert split_think("<think>ran out of tok") == ("ran out of tok", "")


def test_extract_json_ignores_braces_in_thinking():
    reply = '<think>the user wants {"fake": true}? no.</think>\n{"worker": "w", "status": "success"}'
    assert extract_json(reply) == {"worker": "w", "status": "success"}


def test_mode_a_sections():
    thinking = ("1. Intent: rename helper\n2. Safety & Reuse Check: no deletes; reuse utils.slug\n"
                "3. Plan: edit a.py then test\n4. Parts: one diff")
    s = think_sections(thinking)
    assert list(s) == ["Intent", "Safety & Reuse Check", "Plan", "Parts"]
    assert s["Safety & Reuse Check"].startswith("no deletes")
    assert "1. Intent" in MODE_A_SYSTEM and "4. Parts" in MODE_A_SYSTEM


def test_watchdog_uses_mode_b():
    assert WATCHDOG_SYSTEM_PROMPT is MODE_B_SYSTEM
    for key in ("worker", "status", "risk_level", "summary", "needs_guide", "[REDACTED_SECRET]", "Remove-Item"):
        assert key in MODE_B_SYSTEM


def test_lifecycle_parses_thinking_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_lifecycle, "MIN_COOLDOWN", 0.1)
    llm, model = _lifecycle(tmp_path)
    (model.parent / "reply.json").write_text(
        "<think>exit 1, pytest failure.</think>\n"
        + json.dumps({"worker": "w", "status": "error", "risk_level": "green",
                      "summary": "1 test failed", "needs_guide": True}))

    async def scenario():
        data, _ = await llm.chat_json(MODE_B_SYSTEM, "x")
        assert data["summary"] == "1 test failed"
        (model.parent / "reply.json").write_text(
            "<think>1. Intent: table\n2. Safety & Reuse Check: none\n3. Plan: parse\n4. Parts: csv</think>\nname,amount\nA,10")
        out = await llm.reason("Make a CSV")
        assert out["answer"] == "name,amount\nA,10" and out["sections"]["Parts"] == "csv"
        args = json.loads((model.parent / "args.json").read_text())
        assert "--jinja" in args and args[args.index("--reasoning-format") + 1] == "none"
        await llm.shutdown()

    asyncio.run(scenario())


def test_indian_pii_masked_as_redacted_secret():
    a = _valid_aadhaar()
    text = (f"Aadhaar: {a[:4]} {a[4:8]} {a[8:]}\nPAN ABCPE1234F\nA/c No. 50100123456789 IFSC HDFC0001234\n"
            "invoice 234567890123\npassword = hunter2hunter2")
    r = Redactor().redact(text)
    for raw in (a[:4] + " " + a[4:8], "ABCPE1234F", "50100123456789", "HDFC0001234", "hunter2hunter2"):
        assert raw not in r.text
    assert "invoice 234567890123" in r.text          # fails the Aadhaar checksum, so it is just a number
    assert r.text.count("[REDACTED_SECRET_") == 5 and r.pii_count == 4
    assert Redactor.unredact(r.text, r.mapping) == text
    assert not contains_secret("PAN ABCPE1234F")      # PII is masked for the cloud, but isn't a 'secret' in code review


def test_sutra_ai_presets_and_default(tmp_path):
    assert bootstrap.DEFAULT_LLM_URL == bootstrap.BUILTIN_MODELS["Q4_K_M"][0]
    assert bootstrap.MODEL_PRESETS["sutra-ai-high-quality"]["url"] == bootstrap.BUILTIN_MODELS["Q5_K_M"][0]
    assert all(p["label"].startswith("Sutra AI (") for p in bootstrap.MODEL_PRESETS.values())
    assert bootstrap.recommended_preset(32) == "sutra-ai-high-quality"
    assert bootstrap.recommended_preset(8) == "sutra-ai-balanced"
    paths = Paths(tmp_path)
    assert bootstrap.model_file(paths, bootstrap.DEFAULT_LLM_URL).name == bootstrap.SUTRA_MODEL_FILE
    assert bootstrap.model_file(paths, "https://h/x/my-tune.gguf").name == "my-tune.gguf"


def test_old_model_file_names_are_renamed(tmp_path):
    paths = Paths(tmp_path)
    paths.models.mkdir(parents=True)
    old = paths.models / bootstrap.downloader.filename_from_url(bootstrap.BUILTIN_MODELS["Q4_K_M"][0])
    old.write_bytes(b"GGUF")
    assert bootstrap.migrate_model_names(paths) == ["sutra-ai-q4_k_m.gguf"]
    assert not old.exists() and (paths.models / "sutra-ai-q4_k_m.gguf").read_bytes() == b"GGUF"
