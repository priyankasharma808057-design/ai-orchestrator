"""Voice replies: text pipeline, prosody plan, rendering with a fake piper, reply modes, barge-in."""
import asyncio
import json
import os
import stat
import sys
import wave
from pathlib import Path

import pytest

from core import voice_output as vo

ASSETS = Path(__file__).resolve().parents[1] / "assets" / "breath"

FAKE_PIPER = r'''#!{python}
import json, math, struct, sys, time, wave
args = sys.argv[1:]
scale = float(args[args.index("--length_scale") + 1])
model = args[args.index("--model") + 1]
log = open(model + ".calls", "a", encoding="utf-8")
log.write(json.dumps({{"scale": scale}}) + "\n")
for line in sys.stdin:
    if not line.strip():
        continue
    job = json.loads(line)
    if "SLOW" in job["text"]:
        time.sleep(30)
    log.write(json.dumps({{"text": job["text"]}}, ensure_ascii=False) + "\n")
    rate = 22050
    n = int(rate * 0.05 * max(1, len(job["text"]) // 5) * scale)
    pad = [0] * 2000
    body = [int(8000 * math.sin(i / 5)) for i in range(n)]
    with wave.open(job["output_file"], "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(struct.pack("<%dh" % (len(pad) * 2 + n), *(pad + body + pad)))
'''


def make_piper(tmp: Path) -> tuple[Path, Path]:
    binary = tmp / "piper" / "piper"
    binary.parent.mkdir(parents=True)
    binary.write_text(FAKE_PIPER.format(python=sys.executable))
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    voices = tmp / "voices"
    voices.mkdir(parents=True)
    for name in vo.DEFAULT_VOICES.values():
        onnx, cfg = vo.voice_files(name)
        (voices / onnx).write_bytes(b"onnx")
        (voices / cfg).write_text(json.dumps({"audio": {"sample_rate": 22050}}))
    return binary, voices


def output(tmp: Path, settings: dict, *, profile: str = "balanced", emitted: list | None = None,
           winrt_ready: bool = False) -> vo.VoiceOutput:
    binary, voices = make_piper(tmp)

    class NoWinRt(vo.WinRtBackend):
        def ready(self) -> bool:
            return winrt_ready

    async def emit(msg):
        if emitted is not None:
            emitted.append(msg)

    return vo.VoiceOutput(piper=vo.PiperBackend(lambda: binary, voices), scratch=tmp / "cache",
                          settings=lambda: settings, breath_dir=ASSETS, winrt=NoWinRt(),
                          profile=lambda: profile, emit=emit)


def test_normalize_money_links_markdown_and_number_commas():
    t = vo.normalize("**Done!** Total ₹4,250 for 3 items, see https://x.test/a 😀\nNext line")
    assert "4250 rupaye" in t and "link" in t and "*" not in t and "😀" not in t
    assert "Next line" in t and "\n" not in t
    assert vo.normalize("Paid $1,200.50") == "Paid 1200.50 dollars"


def test_hinglish_converts_only_in_hindi_context():
    out = vo.hinglish("Aapke 3 naye mails hain, ek Rahul ka urgent hai.")
    assert "आपके" in out and "हैं" in out and "है" in out and "Rahul" in out and "mails" in out
    # Plain English keeps "is", "me", "do" as English words.
    assert vo.hinglish("This is for me to do today.") == "This is for me to do today."


def test_segments_switch_voice_only_for_long_english_runs():
    assert vo.segments("Build passed") == [("en", "Build passed")]
    short = vo.segments("आपके 3 नए mails हैं")
    assert short == [("hi", "आपके 3 नए mails हैं")]
    long = vo.segments("आपकी फ़ाइल में please review the pull request today ठीक है")
    assert [lang for lang, _ in long] == ["hi", "en", "hi"]
    assert long[1][1] == "please review the pull request today"


def test_plan_pauses_breaths_pace_gain_and_taper():
    text = "First line done. Second, with a comma. Third one here. Fourth goes on. Fifth and last."
    pieces = vo.plan(text, seed=3)
    pauses = [p.ms for p in pieces if p.kind == "pause"]
    assert vo.COMMA_PAUSE_MS in pauses and vo.SENTENCE_PAUSE_MS in pauses
    breaths = [p for p in pieces if p.kind == "breath"]
    assert 1 <= len(breaths) <= 2 and all(180 <= b.ms <= 260 for b in breaths)
    speech = [p for p in pieces if p.kind == "speech"]
    assert all(0.96 <= p.length_scale <= 1.04 for p in speech)
    assert all(abs(p.gain_db) <= 1.5 for p in speech)
    assert [p.taper for p in speech] == [False] * (len(speech) - 1) + [True]
    assert pieces[-1].kind == "speech"          # no pause after the last word
    assert vo.plan("Same text.", seed=None) == vo.plan("Same text.", seed=None)   # deterministic


def test_number_commas_do_not_split_phrases():
    pieces = vo.plan("Total is Rs 1,25,000 today.", seed=1)
    assert [p.kind for p in pieces] == ["speech"]


def test_reply_modes():
    assert vo.should_speak("auto", True) and not vo.should_speak("auto", False)
    assert vo.should_speak("always", False)
    assert not vo.should_speak("chimes", True)


def test_ssml_for_winrt_has_breaks_and_prosody():
    xml = vo.ssml(vo.plan("Hello there, friend. All done & dusted.", seed=2))
    assert "<break time=\"130ms\"/>" in xml and "<break time=\"350ms\"/>" in xml
    assert "&amp;" not in xml or "and" in xml
    assert xml.startswith("<speak") and "prosody rate=" in xml


def test_breath_assets_are_small_and_quiet():
    files = sorted(ASSETS.glob("inhale*.wav"))
    assert len(files) == 3 and sum(f.stat().st_size for f in files) < 20_000
    for f in files:
        samples, rate = vo.read_wav(f)
        assert 0.17 <= len(samples) / rate <= 0.27
        peak_db = 20 * __import__("math").log10(max(abs(s) for s in samples) / 32767)
        assert -30 <= peak_db <= -26


def test_chimes_are_under_40kb():
    sounds = Path(__file__).resolve().parents[2] / "src-tauri" / "sounds"
    files = list(sounds.glob("*.wav"))
    assert {f.stem for f in files} >= {"listen", "processing", "needs_input", "success", "blocked"}
    assert all(f.stat().st_size < 40_000 for f in files)


@pytest.mark.skipif(os.name == "nt", reason="fake piper is a shebang script")
def test_speak_renders_one_wav_with_both_voices(tmp_path):
    emitted: list = []
    out = output(tmp_path, {"voice_reply_mode": "auto"}, emitted=emitted)
    text = ("Aapke 3 naye mails hain, ek Rahul ka urgent hai. Please review the pull request today. "
            "Baaki sab theek hai.")
    reply = asyncio.run(out.speak(text, via_voice=True))
    assert reply.spoken and reply.backend == "piper" and reply.chime == "success"
    wav = Path(reply.wav)
    with wave.open(str(wav)) as w:
        assert w.getframerate() == 22050 and w.getnchannels() == 1
        seconds = w.getnframes() / w.getframerate()
    assert seconds > 1.0
    calls_hi = (tmp_path / "voices" / "hi_IN-pratham-medium.onnx.calls").read_text(encoding="utf-8")
    calls_en = (tmp_path / "voices" / "en_US-ryan-medium.onnx.calls").read_text(encoding="utf-8")
    assert "आपके" in calls_hi and "Please review the pull request today." in calls_en
    assert emitted and emitted[0]["type"] == "voice.play" and emitted[0]["duck"] is True
    assert not list((tmp_path / "cache").glob("tts-*"))      # scratch folder cleaned


@pytest.mark.skipif(os.name == "nt", reason="fake piper is a shebang script")
def test_typed_request_in_auto_mode_plays_only_the_chime(tmp_path):
    out = output(tmp_path, {})
    reply = asyncio.run(out.speak("All done.", via_voice=False))
    assert not reply.spoken and reply.chime == "success" and reply.reason == "typed request"
    always = output(tmp_path / "b", {"voice_reply_mode": "always"})
    assert asyncio.run(always.speak("All done.", via_voice=False)).spoken
    chimes = vo.VoiceOutput(piper=always.piper, scratch=tmp_path / "c", settings=lambda: {"voice_reply_mode": "chimes"})
    blocked = asyncio.run(chimes.speak("Could not finish.", via_voice=True, outcome="blocked"))
    assert not blocked.spoken and blocked.chime == "blocked"


@pytest.mark.skipif(os.name == "nt", reason="fake piper is a shebang script")
def test_lite_profile_prefers_winrt_and_missing_voices_fall_back(tmp_path):
    out = output(tmp_path, {}, profile="lite", winrt_ready=True)
    assert out.backend({"hi", "en"}) == "winrt"
    out2 = output(tmp_path / "x", {}, winrt_ready=True)
    for f in (tmp_path / "x" / "voices").glob("hi_IN*"):
        f.unlink()
    assert out2.backend({"hi"}) == "winrt"            # Piper voice still downloading
    out3 = output(tmp_path / "y", {}, winrt_ready=False)
    for f in (tmp_path / "y" / "voices").glob("*"):
        f.unlink()
    reply = asyncio.run(out3.speak("Hi.", via_voice=True))
    assert not reply.spoken and "Setup" in reply.reason


@pytest.mark.skipif(os.name == "nt", reason="fake piper is a shebang script")
def test_barge_in_kills_synthesis(tmp_path):
    out = output(tmp_path, {"voice_reply_mode": "always"})

    async def scenario():
        task = asyncio.create_task(out.speak("SLOW reply that takes a while."))
        await asyncio.sleep(0.8)
        assert out.cancel() is True
        return await asyncio.wait_for(task, 5)

    reply = asyncio.run(scenario())
    assert not reply.spoken and reply.reason == "stopped"


def test_gain_taper_resample_and_trim():
    s = [10000] * 100
    assert vo.apply_gain(s, -6)[0] == pytest.approx(5011, abs=2)
    t = vo.apply_taper(s)
    assert t[0] == 10000 and t[-1] == pytest.approx(7943, abs=2)
    assert len(vo.resample(s, 11025, 22050)) == 200
    trimmed = vo.trim_silence([0] * 1000 + [5000] * 10 + [0] * 1000, 22050)
    assert 10 < len(trimmed) < 700


def test_speech_rate_setting_scales_every_spoken_piece(tmp_path):
    normal = asyncio.run(output(tmp_path / "a", {"voice_reply_mode": "always"}).speak("All done. Next step is ready."))
    fast = asyncio.run(output(tmp_path / "b", {"voice_reply_mode": "always", "speech_rate": 1.25})
                       .speak("All done. Next step is ready."))
    base = [p["length_scale"] for p in normal.pieces if p["kind"] == "speech"]
    quick = [p["length_scale"] for p in fast.pieces if p["kind"] == "speech"]
    assert base and quick == [round(b / 1.25, 3) for b in base]
