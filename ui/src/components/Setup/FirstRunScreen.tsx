import { AnimatePresence, motion } from "framer-motion";
import { useEffect, useRef, useState } from "react";

import sutraIcon from "../../assets/sutra-icon.png";
import { desktop } from "../../lib/desktop";
import type { DependencyStatus, DepsProgress } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";
import { cx } from "../ui";

type Phase = "idle" | "installing" | "error" | "done";

/** The animated Sutra AI mark: a slow breathing glow behind the logo. */
export function SutraLogo({ size = 112 }: { size?: number }) {
  return (
    <div className="relative grid place-items-center" style={{ width: size * 1.8, height: size * 1.8 }}>
      <motion.div
        aria-hidden
        className="absolute rounded-full"
        style={{ width: size * 1.5, height: size * 1.5, background: "radial-gradient(circle, color-mix(in srgb, var(--color-accent) 34%, transparent) 0%, transparent 68%)" }}
        animate={{ opacity: [0.35, 0.8, 0.35], scale: [0.92, 1.06, 0.92] }}
        transition={{ duration: 3.6, repeat: Infinity, ease: "easeInOut" }}
      />
      <motion.img
        src={sutraIcon}
        alt="Sutra AI"
        draggable={false}
        className="relative select-none"
        style={{ width: size, height: size }}
        animate={{ scale: [1, 1.035, 1], y: [0, -2, 0] }}
        transition={{ duration: 3.6, repeat: Infinity, ease: "easeInOut" }}
      />
    </div>
  );
}

/**
 * First launch, or whenever a required part of Sutra AI is missing: the logo and two buttons.
 * Install Dependencies fetches the manifest, downloads, checks and places every file, and shows one
 * thin progress bar with the current step. When it finishes, onReady fades into the app.
 */
export function FirstRunScreen({ status, onReady }: { status: DependencyStatus | null; onReady: () => void }) {
  const { client, subscribe } = useEngine();
  const [phase, setPhase] = useState<Phase>(status?.running ? "installing" : "idle");
  const [progress, setProgress] = useState<DepsProgress | null>(status?.progress ?? null);
  const [error, setError] = useState<string | null>(null);
  const ready = useRef(onReady);
  ready.current = onReady;

  useEffect(
    () =>
      subscribe((m) => {
        if (m.type === "deps.progress") {
          setPhase("installing");
          setProgress(m);
        } else if (m.type === "deps.done") {
          if (m.ok) {
            setProgress({ type: "deps.progress", step: "Ready", file: "", percent: 100, status: "ok" });
            setPhase("done");
            setTimeout(() => ready.current(), 650);
          } else {
            setPhase(m.cancelled ? "idle" : "error");
            setError(m.cancelled ? null : m.error || "The install did not finish.");
          }
        }
      }),
    [subscribe],
  );

  const install = async () => {
    setError(null);
    setProgress({ type: "deps.progress", step: "Preparing", file: "", percent: 0, status: "starting" });
    setPhase("installing");
    try {
      await client.installDependencies(false);
    } catch (e) {
      setPhase("error");
      setError(e instanceof Error ? e.message : "The install could not start.");
    }
  };

  const busy = phase === "installing" || phase === "done";
  const pct = Math.round(progress?.percent ?? 0);

  return (
    <motion.div
      data-testid="first-run"
      className="sutra-obsidian fixed inset-0 z-50 flex flex-col items-center justify-center"
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      transition={{ duration: 0.35 }}
    >
      <SutraLogo />
      <div className="mt-1 text-[15px] font-semibold tracking-wide text-fg">Sutra AI</div>

      <div className="mt-8 h-[92px] w-[320px]">
        <AnimatePresence mode="wait" initial={false}>
          {busy ? (
            <motion.div key="progress" initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }} className="space-y-2.5">
              <div className="flex items-baseline justify-between text-[12.5px]">
                <span data-testid="first-run-step" className="truncate text-muted">
                  {progress?.step ?? "Preparing"}
                  {phase === "done" ? "" : "…"}
                </span>
                <span className="font-mono text-[11.5px] text-faint">{pct}%</span>
              </div>
              <div
                role="progressbar"
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={pct}
                aria-label="Install progress"
                className="h-1 w-full overflow-hidden rounded-full bg-white/[0.06]"
              >
                <motion.div className="h-full rounded-full bg-accent" animate={{ width: `${pct}%` }} transition={{ duration: 0.4, ease: "easeOut" }} />
              </div>
            </motion.div>
          ) : (
            <motion.div key="actions" initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }} className="flex flex-col items-center gap-2.5">
              <button
                type="button"
                onClick={() => void install()}
                className="h-10 w-[220px] rounded-xl bg-accent text-[13.5px] font-medium text-[#17120a] transition-colors hover:bg-accent-soft"
              >
                {phase === "error" ? "Try again" : "Install Dependencies"}
              </button>
              <button
                type="button"
                onClick={() => void desktop.quit()}
                className="h-9 w-[220px] rounded-xl text-[13px] text-muted transition-colors hover:bg-white/[0.05] hover:text-fg"
              >
                Quit
              </button>
            </motion.div>
          )}
        </AnimatePresence>
      </div>

      <div className={cx("mt-3 min-h-10 max-w-[440px] px-6 text-center text-[12px]", error ? "text-danger" : "text-transparent")} role={error ? "alert" : undefined}>
        {error}
      </div>
    </motion.div>
  );
}
