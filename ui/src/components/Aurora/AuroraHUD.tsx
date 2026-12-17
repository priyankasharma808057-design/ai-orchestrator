import { AnimatePresence, motion } from "framer-motion";
import { Keyboard, Loader2, Mic, Send, X } from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { auroraApi, isReport, looksHinglish, STATE_STYLE, type AuroraAction, type AuroraPayload, type AuroraState, type Report } from "../../lib/aurora";
import { aurora, onDesktopEvent } from "../../lib/desktop";
import { inTauri } from "../../lib/engine";
import { startRecording, type Recording } from "../../lib/voice";
import { useEngine } from "../Shell/EngineProvider";
import { ReportCard } from "./ReportCard";

/** Level above which the microphone counts as speech. */
const SPEECH_LEVEL = 0.09;
/** Quiet this long after speech ends the utterance. */
const END_SILENCE_MS = 1100;
/** After a summon with no session, give up quietly if nothing is said. */
const SUMMON_WAIT_MS = 8000;
/** Hard cap on one utterance. */
const MAX_UTTERANCE_MS = 30000;
const HIDE_AFTER: Partial<Record<AuroraState, number>> = { success: 1800, idle: 1200, blocked: 5000 };

type ListenMode = "summon" | "window" | "keep";
type Busy = "listening" | "transcribing" | "thinking" | null;

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/**
 * Silence-gated speech capture: resolves with the utterance once the speaker pauses, or null if
 * nothing was said before `waitMs`. Polls the recorder's level meter; nothing leaves this PC.
 */
export function speechGate(levelAt: () => number, waitMs: number | null, now: () => number = Date.now) {
  const start = now();
  let spokeAt: number | null = null;
  let quietSince: number | null = null;
  return (): "wait" | "speech_done" | "no_speech" => {
    const t = now();
    const loud = levelAt() >= SPEECH_LEVEL;
    if (loud) {
      spokeAt ??= t;
      quietSince = null;
    } else if (spokeAt !== null) {
      quietSince ??= t;
      if (t - quietSince >= END_SILENCE_MS) return "speech_done";
    }
    if (spokeAt === null && waitMs !== null && t - start >= waitMs) return "no_speech";
    if (t - start >= MAX_UTTERANCE_MS) return spokeAt === null ? "no_speech" : "speech_done";
    return "wait";
  };
}

/**
 * The Aurora HUD: a ~440×58 pill at the top of the screen that never takes focus. It listens,
 * shows what Sutra understood, asks with numbered chips when a name fits several people, holds
 * a 2 s Send/Cancel pill before anything is sent, and opens a hover-board report when work ends.
 */
export function AuroraHUD() {
  const { client, settings, subscribe } = useEngine();
  const micId = settings?.mic_device_id || undefined;
  const api = useMemo(() => auroraApi(client), [client]);
  // In the browser preview (?window=aurora) there is no hotkey, so the pill is simply shown.
  const [visible, setVisible] = useState(!inTauri);
  const [payload, setPayload] = useState<AuroraPayload | null>(null);
  const [busy, setBusy] = useState<Busy>(null);
  const [level, setLevel] = useState(0);
  const [heard, setHeard] = useState("");
  const [typing, setTyping] = useState(false);
  const [draft, setDraft] = useState("");
  const [report, setReport] = useState<Report | null>(null);
  const [drawer, setDrawer] = useState(false);
  const [pillLeft, setPillLeft] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  const session = useRef<string | null>(null);
  const pending = useRef<string | null>(null);
  const jobs = useRef(new Set<string>());
  const rec = useRef<Recording | null>(null);
  const listenToken = useRef(0);
  const hideTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastState = useRef<AuroraState>("idle");
  const lastText = useRef("");
  const root = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  // Late-bound so the mic loop and event handlers always call the newest versions.
  const submitRef = useRef<(text: string, viaVoice: boolean) => Promise<void>>(async () => {});
  const applyRef = useRef<(p: AuroraPayload) => Promise<void>>(async () => {});

  const clearHide = () => {
    if (hideTimer.current) clearTimeout(hideTimer.current);
    hideTimer.current = null;
  };

  const stopMic = useCallback(() => {
    listenToken.current++;
    rec.current?.cancel();
    rec.current = null;
    setLevel(0);
    setBusy((b) => (b === "listening" ? null : b));
  }, []);

  const hide = useCallback(() => {
    clearHide();
    stopMic();
    session.current = null;
    setVisible(!inTauri);
    setPayload(null);
    setReport(null);
    setDrawer(false);
    setTyping(false);
    setDraft("");
    setHeard("");
    setPillLeft(null);
    setError(null);
    setBusy(null);
    lastState.current = "idle";
    void aurora.hide();
  }, [stopMic]);

  const scheduleHide = useCallback(
    (ms: number) => {
      clearHide();
      hideTimer.current = setTimeout(hide, ms);
    },
    [hide],
  );

  const interactive = useCallback(async (on: boolean) => {
    try {
      await aurora.setInteractive(on);
    } catch {
      /* the window may be closing */
    }
  }, []);

  /** Opens the microphone and turns the next utterance into a request. */
  const listen = useCallback(
    async (mode: ListenMode, windowMs: number | null) => {
      stopMic();
      const token = ++listenToken.current;
      let r: Recording;
      try {
        r = await startRecording(micId);
      } catch (e) {
        setError(e instanceof Error ? e.message : "The microphone is not available.");
        setTyping(true);
        return;
      }
      if (token !== listenToken.current) {
        r.cancel();
        return;
      }
      rec.current = r;
      setBusy("listening");
      const gate = speechGate(r.level, mode === "keep" ? null : mode === "summon" ? SUMMON_WAIT_MS : windowMs);
      for (;;) {
        await sleep(100);
        if (token !== listenToken.current) return;
        setLevel(r.level());
        const verdict = gate();
        if (verdict === "wait") continue;
        rec.current = null;
        setLevel(0);
        if (verdict === "no_speech") {
          r.cancel();
          setBusy(null);
          if (mode === "window" && session.current) {
            await applyRef.current(await api.event(session.current, "silence"));
          } else if (mode === "summon" && !session.current) {
            hide();
          }
          return;
        }
        setBusy("transcribing");
        const audio = await r.stop();
        if (token !== listenToken.current) return;
        if (!audio) {
          setBusy(null);
          return;
        }
        try {
          const out = await client.transcribe(audio.wav);
          const text = out.text.trim();
          setBusy(null);
          if (text) await submitRef.current(text, true);
          else if (mode === "window" && session.current) await applyRef.current(await api.event(session.current, "silence"));
        } catch (e) {
          setBusy(null);
          setError(e instanceof Error ? e.message : String(e));
          setTyping(true);
        }
        return;
      }
    },
    [api, client, hide, micId, stopMic],
  );

  const runActions = useCallback(
    async (actions: AuroraAction[], p: AuroraPayload) => {
      let listened = false;
      for (const a of actions) {
        try {
          if (a.do === "open") await api.open(a.id);
          else if (a.do === "paste") {
            // The pill must not hold the keyboard, so the text lands in the app in front.
            await interactive(false);
            if (a.delay_ms) await sleep(a.delay_ms);
            await aurora.paste(a.text);
          } else if (a.do === "press") await aurora.press(a.key);
          else if (a.do === "stop_listening") stopMic();
          else if (a.do === "keep_listening") {
            listened = true;
            void listen("keep", null);
          } else if (a.do === "listen") {
            listened = true;
            void listen("window", p.listen_ms ?? 2500);
          }
        } catch (e) {
          setError(e instanceof Error ? e.message : String(e));
        }
      }
      if (!listened && p.listen_ms) void listen("window", p.listen_ms);
    },
    [api, interactive, listen, stopMic],
  );

  const apply = useCallback(
    async (p: AuroraPayload) => {
      clearHide();
      setError(null);
      setPayload(p);
      const terminal = p.state === "success" || p.state === "blocked" || p.state === "idle";
      session.current = terminal ? null : p.session;
      if (p.state === "processing" && p.session) pending.current = p.session;
      const result = p.result;
      if (result && !isReport(result) && "job" in result && result.job) jobs.current.add(result.job);
      if (isReport(result)) setReport(result);
      if (p.input) setTyping(true);
      setPillLeft(p.pill ? p.pill.seconds : null);
      const chime = STATE_STYLE[p.state]?.chime;
      if (chime && p.state !== lastState.current && p.state !== "listening") void aurora.chime(chime).catch(() => {});
      lastState.current = p.state;
      await runActions(p.actions ?? [], p);
      const wait = HIDE_AFTER[p.state];
      if (terminal && wait && !isReport(result)) scheduleHide(wait);
    },
    [runActions, scheduleHide],
  );
  applyRef.current = apply;

  const submit = useCallback(
    async (text: string, viaVoice: boolean) => {
      lastText.current = text;
      setHeard(text);
      setDraft("");
      setBusy("thinking");
      try {
        const p = await api.route(text, session.current, viaVoice);
        setBusy(null);
        await apply(p);
      } catch (e) {
        setBusy(null);
        setError(e instanceof Error ? e.message : String(e));
      }
    },
    [api, apply],
  );
  submitRef.current = submit;

  // Alt+Space (or a tray click) summons the pill. A new summon also stops any reply being spoken.
  useEffect(
    () =>
      onDesktopEvent<string>("aurora://summon", (state) => {
        void aurora.stopAudio().catch(() => {});
        void api.stopVoice().catch(() => {});
        clearHide();
        setVisible(true);
        if (state === "listening") {
          setReport(null);
          setDrawer(false);
          setHeard("");
          setError(null);
          if (!session.current) setPayload(null);
          lastState.current = "listening";
          void aurora.chime("listen").catch(() => {});
          void listen(session.current ? "window" : "summon", session.current ? 2500 : null);
        }
      }),
    [api, listen],
  );

  // Results from the engine: finished Tier 2 runs, background lane reports, spoken replies.
  useEffect(
    () =>
      subscribe((m) => {
        if (m.type === "aurora.result") {
          if (!m.session || m.session !== pending.current) return;
          pending.current = null;
          const { type: _t, ...p } = m;
          setVisible(true);
          void aurora.show("report");
          void applyRef.current(p);
        } else if (m.type === "lane.report") {
          if (!jobs.current.has(m.job)) return;
          jobs.current.delete(m.job);
          clearHide();
          setVisible(true);
          void aurora.show("report");
          setBusy(null);
          setReport(m.report);
          const state: AuroraState = m.report.status === "done" ? "success" : m.report.status === "blocked" ? "blocked" : "needs_input";
          setPayload((prev) => ({ ...(prev ?? emptyPayload()), state, title: m.report.title, pill: null, chips: [], banner: null, input: false }));
          const chime = STATE_STYLE[state].chime;
          if (chime) void aurora.chime(chime).catch(() => {});
          lastState.current = state;
        } else if (m.type === "voice.play") {
          void aurora.playReply(m.path, null).catch(() => {});
        }
      }),
    [subscribe],
  );

  // The 2 s Send/Cancel pill: when it runs out, the engine sends.
  useEffect(() => {
    if (pillLeft === null) return;
    if (pillLeft <= 0) {
      setPillLeft(null);
      const s = session.current;
      if (s) void api.event(s, "pill_done").then(apply).catch((e) => setError(String(e)));
      return;
    }
    const t = setTimeout(() => setPillLeft((v) => (v === null ? null : Math.round((v - 0.1) * 10) / 10)), 100);
    return () => clearTimeout(t);
  }, [pillLeft, api, apply]);

  // Keep the window the size of what it shows, centred at the top.
  useLayoutEffect(() => {
    const el = root.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => {
      const r = el.getBoundingClientRect();
      void aurora.resize(Math.ceil(r.width) + 16, Math.ceil(r.height) + 16).catch(() => {});
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [visible]);

  const cancel = useCallback(async () => {
    const s = session.current;
    void aurora.stopAudio().catch(() => {});
    if (s) {
      try {
        await api.cancel(s);
      } catch {
        /* the session may already be gone */
      }
    }
    hide();
  }, [api, hide]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !drawer) void cancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [cancel, drawer]);

  const send = async () => {
    const s = session.current;
    setPillLeft(null);
    if (s) await apply(await api.event(s, "send"));
  };

  const pick = async (id: string) => {
    const s = session.current;
    stopMic();
    if (s) await apply(await api.event(s, "pick", id));
  };

  const laneChip = async (id: string) => {
    setReport(null);
    setDrawer(false);
    setBusy("thinking");
    try {
      const { job } = await api.laneChip(id, looksHinglish(lastText.current));
      jobs.current.add(job);
      setPayload((prev) => ({ ...(prev ?? emptyPayload()), state: "processing", title: "Working on it", chips: [], pill: null, banner: null }));
      lastState.current = "processing";
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  };

  const openTyping = async () => {
    stopMic();
    setTyping(true);
    await interactive(true);
    setTimeout(() => inputRef.current?.focus(), 30);
  };

  if (!visible) return null;

  const state: AuroraState = busy === "listening" ? "listening" : busy ? "processing" : payload?.state ?? "idle";
  const style = STATE_STYLE[state];
  const title =
    busy === "listening" ? (payload?.title && payload.state !== "idle" ? payload.title : "Listening") :
    busy === "transcribing" ? "Understanding" :
    busy === "thinking" ? "Working on it" :
    payload?.title ?? "Say or type what you need";
  const sub = busy === "listening" ? "Speak now" : heard || style.label;
  const tierLabel = payload && payload.state !== "idle" ? ["Instant", "Local AI", "Guider AI"][payload.tier] : null;
  const width = report ? 520 : 440;

  return (
    <div className="flex h-full w-full items-start justify-center p-2">
      <div ref={root} style={{ width }} className="flex flex-col gap-2">
        {/* The pill */}
        <motion.div
          layout
          className="relative flex h-[58px] items-center gap-3 overflow-hidden rounded-full border bg-[#0b0c0f]/88 pr-2 pl-3 shadow-[0_12px_40px_-10px_rgba(0,0,0,0.75)] backdrop-blur-xl"
          style={{ borderColor: style.rim, boxShadow: `0 0 0 1px ${style.rim}22, 0 0 28px -4px ${style.glow}, 0 12px 40px -10px rgba(0,0,0,0.75)` }}
          role="status"
          aria-label={`Sutra: ${style.label}`}
        >
          <Orb state={state} level={level} rim={style.rim} glow={style.glow} />
          <div className="min-w-0 flex-1">
            <div className="truncate text-[13.5px] font-semibold text-fg" data-testid="aurora-title">{title}</div>
            <div className="flex items-center gap-1.5 truncate text-[11.5px] text-muted">
              {tierLabel && <span className="rounded bg-white/[0.06] px-1 text-[10px] text-faint">{tierLabel}</span>}
              <span className="truncate">{sub}</span>
            </div>
          </div>
          {!typing && (
            <button type="button" aria-label="Type instead" onClick={() => void openTyping()} className="rounded-full p-2 text-faint hover:bg-white/5 hover:text-fg">
              <Keyboard className="size-4" />
            </button>
          )}
          {busy !== "listening" && state !== "processing" && (
            <button type="button" aria-label="Speak" onClick={() => void listen(session.current ? "window" : "summon", 2500)} className="rounded-full p-2 text-faint hover:bg-white/5 hover:text-fg">
              <Mic className="size-4" />
            </button>
          )}
          <button type="button" aria-label="Close" onClick={() => void cancel()} className="rounded-full p-2 text-faint hover:bg-white/5 hover:text-fg">
            <X className="size-4" />
          </button>
        </motion.div>

        <AnimatePresence initial={false}>
          {payload?.banner && (
            <motion.div
              key="banner"
              initial={{ opacity: 0, y: -4 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0 }}
              className="rounded-xl border border-[#FF6B6B]/40 bg-[#FF6B6B]/14 px-3 py-2 text-[12.5px] font-medium text-[#FFB3B3] backdrop-blur-xl overflow-hidden"
              role="alert"
            >
              {payload.banner}
            </motion.div>
          )}
        </AnimatePresence>

        {payload?.chips && payload.chips.length > 0 && payload.state === "choose" && (
          <div className="flex flex-col gap-1 rounded-2xl border border-white/[0.08] bg-[#0b0c0f]/88 p-1.5 backdrop-blur-xl overflow-hidden" role="listbox" aria-label="Choose one">
            {payload.chips.map((c) => (
              <button
                key={c.id}
                type="button"
                role="option"
                aria-selected={false}
                onClick={() => void pick(c.id)}
                className="flex items-center gap-2.5 rounded-xl px-2 py-1.5 text-left hover:bg-white/[0.06]"
              >
                <span className="grid size-6 shrink-0 place-items-center rounded-full bg-[#FF6B6B]/18 font-mono text-[12px] font-semibold text-[#FFB3B3]">{c.id}</span>
                <span className="min-w-0 flex-1 truncate text-[13px]">{c.label}</span>
                {c.sub && <span className="font-mono text-[11px] text-faint">{c.sub}</span>}
              </button>
            ))}
            <div className="px-2 pt-0.5 pb-1 text-[11px] text-faint">Say the number, like "2 number wala", or tap one.</div>
          </div>
        )}

        {payload?.pill && pillLeft !== null && (
          <div className="overflow-hidden rounded-2xl border border-white/[0.08] bg-[#0b0c0f]/90 backdrop-blur-xl" aria-label="Send or cancel">
            <div className="flex items-center gap-2 px-3 py-2">
              <div className="min-w-0 flex-1 truncate text-[12.5px] text-fg/90" title={payload.pill.preview}>
                "{payload.pill.preview}"
              </div>
              <button type="button" onClick={() => void cancel()} className="rounded-full px-3 py-1 text-[12px] text-muted ring-1 ring-inset ring-white/12 hover:text-fg">
                {payload.pill.cancel}
              </button>
              <button type="button" onClick={() => void send()} className="inline-flex items-center gap-1 rounded-full bg-[#E2A84B] px-3 py-1 text-[12px] font-semibold text-black hover:bg-[#ecb963]">
                <Send className="size-3" />
                {payload.pill.send}
              </button>
            </div>
            <div className="h-0.5 bg-white/5">
              <div className="h-full bg-[#E2A84B] transition-[width] duration-100 ease-linear" style={{ width: `${(pillLeft / payload.pill.seconds) * 100}%` }} />
            </div>
          </div>
        )}

        {typing && (
          <form
            className="flex items-center gap-2 rounded-2xl border border-white/[0.08] bg-[#0b0c0f]/90 px-3 py-1.5 backdrop-blur-xl overflow-hidden"
            onSubmit={(e) => {
              e.preventDefault();
              const t = draft.trim();
              if (t) void submit(t, false);
            }}
          >
            <input
              ref={inputRef}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onFocus={() => void interactive(true)}
              placeholder={payload?.state === "needs_input" ? "Type your message" : "Type what you need"}
              aria-label="Message to Sutra"
              className="h-8 min-w-0 flex-1 bg-transparent text-[13px] outline-none placeholder:text-faint"
            />
            <button type="submit" aria-label="Submit" disabled={!draft.trim() || busy === "thinking"} className="rounded-full p-1.5 text-[#E2A84B] disabled:opacity-30">
              {busy === "thinking" ? <Loader2 className="size-4 animate-spin" /> : <Send className="size-4" />}
            </button>
          </form>
        )}

        {report && (
          <ReportCard
            report={report}
            onChip={(id) => void laneChip(id)}
            onRevert={async (id) => {
              await api.revert(id);
            }}
            onDrawer={(open) => {
              setDrawer(open);
              if (open) void interactive(true);
            }}
            onClose={hide}
          />
        )}

        {error && <div className="rounded-xl bg-[#DC2643]/15 px-3 py-1.5 text-[12px] text-[#F38A9C]" role="alert">{error}</div>}
      </div>
    </div>
  );
}

function emptyPayload(): AuroraPayload {
  return { session: null, state: "idle", title: "", tier: 0, chips: [], banner: null, input: false, pill: null, listen_ms: null, actions: [], result: null };
}

/** The state orb: breathing rings while listening (scaled by the mic level), a sweep while working. */
function Orb({ state, level, rim, glow }: { state: AuroraState; level: number; rim: string; glow: string }) {
  const listening = state === "listening";
  const working = state === "processing";
  return (
    <div className="relative grid size-9 shrink-0 place-items-center">
      {listening && (
        <motion.span
          className="absolute inset-0 rounded-full"
          style={{ background: `radial-gradient(circle, ${glow} 0%, transparent 70%)` }}
          animate={{ scale: 1 + level * 0.9 }}
          transition={{ type: "spring", stiffness: 300, damping: 20 }}
        />
      )}
      {working && (
        <motion.span
          className="absolute inset-0.5 rounded-full"
          style={{ background: `conic-gradient(from 0deg, transparent 0deg, ${rim} 90deg, #5B8DEF 180deg, transparent 260deg)` }}
          animate={{ rotate: 360 }}
          transition={{ repeat: Infinity, duration: 1.4, ease: "linear" }}
        />
      )}
      <span
        className="relative size-6 rounded-full"
        style={{
          background: listening ? `radial-gradient(circle at 35% 30%, #F4D27A, ${rim} 70%)` : `radial-gradient(circle at 35% 30%, ${rim}, #0b0c0f 85%)`,
          boxShadow: `inset 0 0 0 1px rgba(255,255,255,0.18), 0 0 14px ${glow}`,
        }}
      />
    </div>
  );
}
