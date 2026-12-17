import { Copy, Crop, ExternalLink, Globe, ImagePlus, Loader2, Mic, Send, X } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";

import { currentWindow, desktop, dragWindow, hideOnBlur, hideSelf, onDesktopEvent } from "../../lib/desktop";
import { pickFile } from "../../lib/engine";
import type { BridgeCapture, QuickMode, QuickResult } from "../../lib/types";
import { startRecording, type Recording } from "../../lib/voice";
import { useEngine } from "../Shell/EngineProvider";
import { cx } from "../ui";

const MODES: { id: QuickMode; label: string; hint: string }[] = [
  { id: "ask", label: "Ask", hint: "Quick answer from your quick-bar model" },
  { id: "task", label: "Task", hint: "Start a task in the open project" },
  { id: "read", label: "Read", hint: "Read the text in a screen region or image, offline" },
];

/** A DevTools capture counts as fresh for ten minutes. */
const FRESH_CAPTURE_S = 600;

function fileName(path: string): string {
  return path.split(/[\\/]/).pop() ?? path;
}

export function QuickBar() {
  const { client, project, settings, subscribe } = useEngine();
  const [mode, setMode] = useState<QuickMode>("ask");
  const [text, setText] = useState("");
  const [image, setImage] = useState<string | null>(null);
  const [browser, setBrowser] = useState<BridgeCapture | null>(null);
  const [useBrowser, setUseBrowser] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<QuickResult | null>(null);
  const [recording, setRecording] = useState<Recording | null>(null);
  const [level, setLevel] = useState(0);
  const [transcribing, setTranscribing] = useState(false);
  const [copied, setCopied] = useState(false);
  const input = useRef<HTMLTextAreaElement>(null);
  const holding = useRef(false);

  const reset = useCallback(() => {
    setText("");
    setImage(null);
    setResult(null);
    setError(null);
    setUseBrowser(false);
  }, []);

  const close = useCallback(() => {
    recording?.cancel();
    setRecording(null);
    void hideSelf();
  }, [recording]);

  // Focus the box each time the bar opens; offer the newest DevTools capture if it is fresh.
  useEffect(() => {
    const onShown = () => {
      setTimeout(() => input.current?.focus(), 30);
      client
        .bridgeCaptures()
        .then((list) => setBrowser(list[0] && Date.now() / 1000 - list[0].at < FRESH_CAPTURE_S ? list[0] : null))
        .catch(() => setBrowser(null));
    };
    onShown();
    return onDesktopEvent("quickbar://shown", onShown);
  }, [client]);

  useEffect(
    () =>
      subscribe((m) => {
        if (m.type === "bridge.capture") {
          setBrowser(m.capture);
          setUseBrowser(true);
        }
      }),
    [subscribe],
  );

  useEffect(
    () =>
      onDesktopEvent<{ path: string }>("capture://done", ({ path }) => {
        setImage(path);
        setMode((m) => (m === "task" ? m : text.trim() ? "ask" : "read"));
        setTimeout(() => input.current?.focus(), 30);
      }),
    [text],
  );

  // Hide when focus moves to another app, unless the mic or a request is in flight.
  // The first half second after it opens is ignored, so closing the tray menu cannot hide it.
  useEffect(() => hideOnBlur("quickbar://shown", () => holding.current), []);

  useEffect(() => {
    if (!recording) return;
    const t = setInterval(() => setLevel(recording.level()), 80);
    return () => clearInterval(t);
  }, [recording]);

  const submit = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const r = await client.quick({
        text,
        mode,
        project_id: mode === "task" ? project?.id ?? null : null,
        image_path: image,
        capture_id: useBrowser && browser ? browser.id : null,
      });
      setResult(r);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const onKey = (e: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void submit();
    }
  };

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        if (result || error) {
          setResult(null);
          setError(null);
        } else close();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [close, result, error]);

  const startMic = async () => {
    setError(null);
    holding.current = true;
    try {
      setRecording(await startRecording(settings?.mic_device_id || undefined));
    } catch (e) {
      holding.current = false;
      setError(e instanceof Error ? `Microphone: ${e.message}` : "The microphone could not start.");
    }
  };

  const stopMic = async () => {
    const rec = recording;
    setRecording(null);
    setLevel(0);
    if (!rec) {
      holding.current = false;
      return;
    }
    setTranscribing(true);
    try {
      const audio = await rec.stop();
      if (!audio) return;
      const lang = settings?.voice_language && settings.voice_language !== "auto" ? settings.voice_language : undefined;
      const out = await client.transcribe(audio.wav, lang);
      setText((t) => (t.trim() ? `${t.trimEnd()} ${out.text}` : out.text));
      input.current?.focus();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      holding.current = false;
      setTranscribing(false);
    }
  };

  const attach = async () => {
    holding.current = true;
    try {
      const picked = await pickFile("Choose an image or PDF", ["png", "jpg", "jpeg", "bmp", "tif", "tiff", "webp", "pdf"]);
      if (picked) setImage(picked);
    } finally {
      holding.current = false;
      void currentWindow().then((w) => w?.setFocus());
    }
  };

  const output = result && result.mode !== "task" ? result.text : null;
  const copy = async () => {
    if (!output) return;
    await navigator.clipboard.writeText(output);
    setCopied(true);
    setTimeout(() => setCopied(false), 1200);
  };

  return (
    <div className="flex h-full flex-col p-2" data-testid="quickbar">
      <div
        data-tauri-drag-region
        data-testid="quickbar-drag"
        title="Drag to move. Double-click the edge to put it back at the top."
        onMouseDown={dragWindow}
        onDoubleClick={(e) => {
          if (e.target === e.currentTarget) void desktop.resetQuickbarPosition();
        }}
        className="flex max-h-full cursor-grab flex-col overflow-hidden rounded-2xl border border-line bg-[#121316]/96 shadow-[0_24px_60px_rgb(0_0_0/0.55)] backdrop-blur-xl active:cursor-grabbing"
      >
        <div className="flex items-center gap-1 border-b border-line px-3 pt-2.5 pb-2" role="tablist" aria-label="Quick bar mode">
          {MODES.map((m) => (
            <button
              key={m.id}
              type="button"
              role="tab"
              aria-selected={mode === m.id}
              title={m.hint}
              onClick={() => setMode(m.id)}
              className={cx(
                "h-7 rounded-lg px-2.5 text-[12.5px] font-medium transition-colors",
                mode === m.id ? "bg-raised text-fg ring-1 ring-inset ring-line-strong" : "text-muted hover:text-fg",
              )}
            >
              {m.label}
            </button>
          ))}
          <span className="ml-auto truncate pl-2 text-[11.5px] text-faint">
            {mode === "task" ? (project ? `Project: ${project.name}` : "Open a project first") : MODES.find((m) => m.id === mode)?.hint}
          </span>
        </div>

        <div className="flex items-start gap-2 px-3 py-2.5">
          <textarea
            ref={input}
            rows={2}
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={onKey}
            aria-label="Ask Sutra"
            placeholder={
              recording ? "Listening… release the mic to stop" : mode === "read" ? "Capture a region or attach an image, then press Enter" : mode === "task" ? "Describe the change you want" : "Ask anything"
            }
            className="min-h-[44px] flex-1 resize-none bg-transparent text-[15px] leading-snug outline-none placeholder:text-faint"
          />
          <div className="flex items-center gap-1 pt-0.5">
            <button
              type="button"
              aria-label="Capture a screen region"
              title="Capture a screen region"
              onClick={() => {
                holding.current = true;
                void desktop.startCapture().catch((e) => setError(String(e))).finally(() => (holding.current = false));
              }}
              className="grid size-8 place-items-center rounded-lg text-muted hover:bg-raised hover:text-fg"
            >
              <Crop className="size-4" />
            </button>
            <button type="button" aria-label="Attach an image" title="Attach an image or PDF" onClick={() => void attach()} className="grid size-8 place-items-center rounded-lg text-muted hover:bg-raised hover:text-fg">
              <ImagePlus className="size-4" />
            </button>
            <button
              type="button"
              aria-label={recording ? "Release to stop recording" : "Hold to talk"}
              title="Hold to talk (whisper.cpp, offline)"
              onPointerDown={(e) => {
                e.preventDefault();
                void startMic();
              }}
              onPointerUp={() => void stopMic()}
              onPointerLeave={() => recording && void stopMic()}
              className={cx("relative grid size-8 place-items-center rounded-lg", recording ? "bg-danger text-white" : "text-muted hover:bg-raised hover:text-fg")}
            >
              {transcribing ? <Loader2 className="size-4 animate-spin" /> : <Mic className="size-4" />}
              {recording && <span className="absolute inset-0 rounded-lg ring-1 ring-danger" style={{ opacity: 0.3 + level * 0.7, transform: `scale(${1 + level * 0.25})` }} />}
            </button>
            <button
              type="button"
              aria-label="Send"
              onClick={() => void submit()}
              disabled={busy}
              className="grid size-8 place-items-center rounded-lg bg-accent text-[#17120a] hover:bg-accent-soft disabled:opacity-40"
            >
              {busy ? <Loader2 className="size-4 animate-spin" /> : <Send className="size-4" />}
            </button>
          </div>
        </div>

        {(image || browser) && (
          <div className="flex flex-wrap gap-1.5 px-3 pb-2.5">
            {image && (
              <span className="inline-flex max-w-[60%] items-center gap-1.5 rounded-md bg-raised px-2 py-1 text-[11.5px] ring-1 ring-inset ring-line">
                <Crop className="size-3 text-accent" />
                <span className="truncate">{fileName(image)}</span>
                <button type="button" aria-label="Remove the image" onClick={() => setImage(null)} className="text-faint hover:text-fg">
                  <X className="size-3" />
                </button>
              </span>
            )}
            {browser && (
              <button
                type="button"
                onClick={() => setUseBrowser((v) => !v)}
                aria-pressed={useBrowser}
                className={cx(
                  "inline-flex max-w-[60%] items-center gap-1.5 rounded-md px-2 py-1 text-[11.5px] ring-1 ring-inset",
                  useBrowser ? "bg-accent/15 text-accent-soft ring-accent/40" : "bg-raised text-muted ring-line",
                )}
              >
                <Globe className="size-3" />
                <span className="truncate">{useBrowser ? "Using" : "Use"} DevTools capture: {browser.title || browser.page_url}</span>
              </button>
            )}
          </div>
        )}

        {error && <div className="border-t border-line px-3 py-2 text-[12.5px] text-danger">{error}</div>}

        {result && (
          <div data-no-drag className="min-h-0 cursor-auto overflow-y-auto border-t border-line px-3 py-2.5" data-testid="quick-result">
            {result.mode === "task" ? (
              <div className="flex items-center justify-between gap-3">
                <span className="text-[13px]">Task started. You can follow it in the Playground.</span>
                <button
                  type="button"
                  onClick={() => {
                    void desktop.showMain();
                    reset();
                    close();
                  }}
                  className="inline-flex items-center gap-1 text-[12.5px] text-accent hover:text-accent-soft"
                >
                  <ExternalLink className="size-3.5" /> Open
                </button>
              </div>
            ) : (
              <>
                <div className="mb-1 flex items-center justify-between text-[11px] text-faint">
                  <span>{result.mode === "ask" ? `Answer from ${result.label}` : "Text read offline"}</span>
                  <button type="button" onClick={() => void copy()} className="inline-flex items-center gap-1 hover:text-fg">
                    <Copy className="size-3" /> {copied ? "Copied" : "Copy"}
                  </button>
                </div>
                <div className="text-[13px] leading-relaxed whitespace-pre-wrap select-text">{result.text || "No text found in that region."}</div>
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
