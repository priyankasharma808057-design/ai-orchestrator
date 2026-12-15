"""Regenerates Sutra's small audio cues (run once; the WAVs are committed).

    python scripts/make_sounds.py

Writes:
  src-tauri/sounds/{listen,processing,needs_input,success,blocked}.wav   HUD chimes, each under 40 KB
  engine/assets/breath/inhale{1,2,3}.wav                                  soft inhales, under 20 KB together

Everything is synthesized from sine partials and filtered noise, so there is no
third-party audio and no licence question.
"""
from __future__ import annotations

import math
import random
import struct
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHIME_RATE = 22050
BREATH_RATE = 11025


def write(path: Path, samples: list[float], rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    peak = max(1e-9, max(abs(s) for s in samples))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1, min(1, s)) * 32767)) for s in samples))
    print(f"{path.relative_to(ROOT)}  {path.stat().st_size} bytes  peak {peak:.2f}")


def bell(freq: float, start: float, dur: float, total: float, level: float, rate: int) -> list[float]:
    """A soft glass-bell tone: fundamental plus two inharmonic partials, fast attack, exponential decay."""
    out = [0.0] * int(total * rate)
    s0 = int(start * rate)
    for i in range(int(dur * rate)):
        t = i / rate
        if s0 + i >= len(out):
            break
        env = min(1.0, t / 0.006) * math.exp(-t * 7.0)
        v = (math.sin(2 * math.pi * freq * t) + 0.35 * math.sin(2 * math.pi * freq * 2.76 * t) * math.exp(-t * 12)
             + 0.12 * math.sin(2 * math.pi * freq * 5.4 * t) * math.exp(-t * 20))
        out[s0 + i] += level * env * v
    return out


def mix(*tracks: list[float]) -> list[float]:
    n = max(len(t) for t in tracks)
    return [sum(t[i] for t in tracks if i < len(t)) for i in range(n)]


def fade_out(samples: list[float], ms: int, rate: int) -> list[float]:
    n = int(ms * rate / 1000)
    for i in range(1, n + 1):
        samples[-i] *= (i - 1) / n
    return samples


def chimes() -> None:
    r = CHIME_RATE
    d = ROOT / "src-tauri" / "sounds"
    # listen: a single rising pair, quiet (the mic just opened)
    write(d / "listen.wav", fade_out(mix(bell(880, 0, .3, .32, .28, r), bell(1318.5, .07, .25, .32, .22, r)), 30, r), r)
    # processing: one low soft tick
    write(d / "processing.wav", fade_out(bell(659.3, 0, .22, .24, .22, r), 25, r), r)
    # needs input: two equal notes, gently insistent
    write(d / "needs_input.wav", fade_out(mix(bell(784, 0, .25, .45, .3, r), bell(784, .18, .25, .45, .3, r)), 40, r), r)
    # success: major arpeggio C6-E6-G6
    write(d / "success.wav", fade_out(mix(bell(1046.5, 0, .4, .62, .3, r), bell(1318.5, .09, .4, .62, .27, r),
                                          bell(1568, .18, .42, .62, .25, r)), 50, r), r)
    # blocked: falling minor third, lower
    write(d / "blocked.wav", fade_out(mix(bell(587.3, 0, .35, .55, .34, r), bell(493.9, .16, .38, .55, .34, r)), 50, r), r)


def breath(ms: int, seed: int) -> list[float]:
    rng = random.Random(seed)
    n = int(BREATH_RATE * ms / 1000)
    peak = 10 ** (-28 / 20)
    out, lp, hp, prev = [], 0.0, 0.0, 0.0
    for i in range(n):
        x = rng.uniform(-1, 1)
        lp += 0.22 * (x - lp)
        hp = 0.96 * (hp + lp - prev)
        prev = lp
        t = i / max(1, n - 1)
        out.append(hp * math.sin(math.pi * t ** 0.65) ** 2)
    top = max(abs(v) for v in out) or 1
    return [v / top * peak for v in out]


def breaths() -> None:
    d = ROOT / "engine" / "assets" / "breath"
    for i, (ms, seed) in enumerate([(190, 11), (225, 23), (255, 37)], 1):
        write(d / f"inhale{i}.wav", breath(ms, seed), BREATH_RATE)


if __name__ == "__main__":
    chimes()
    breaths()
