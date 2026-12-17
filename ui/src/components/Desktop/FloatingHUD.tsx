import { AnimatePresence, motion } from "framer-motion";
import { Check, ShieldAlert, X } from "lucide-react";
import { useEffect, useState } from "react";

import { currentWindow, desktop, dragWindow } from "../../lib/desktop";
import type { Approval, DesktopTask } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";
import { cx } from "../ui";
import { hudPhase, PHASE_LABEL, useDesktopStatus, type HudPhase } from "./useDesktopStatus";

const PHASE_COLOR: Record<HudPhase, string> = {
  idle: "bg-faint",
  planning: "bg-accent-soft",
  coding: "bg-accent",
  inspecting: "bg-ok",
  input: "bg-warn",
  approval: "bg-danger",
};

/** The companion's mark: a thread that loops while work runs and pulses red when it needs you. */
function ThreadMark({ phase }: { phase: HudPhase }) {
  const busy = phase !== "idle";
  const color = phase === "approval" ? "#f0576b" : phase === "inspecting" ? "#3ccf91" : phase === "input" ? "#f2803a" : "#e2a84b";
  return (
    <div className="relative size-11 shrink-0" aria-hidden>
      <svg viewBox="0 0 44 44" className="absolute inset-0">
        <circle cx="22" cy="22" r="17" fill="none" stroke="rgb(255 255 255 / 0.08)" strokeWidth="2" />
        <motion.circle
          cx="22"
          cy="22"
          r="17"
          fill="none"
          stroke={color}
          strokeWidth="2.2"
          strokeLinecap="round"
          strokeDasharray="28 80"
          style={{ originX: "50%", originY: "50%" }}
          animate={busy ? { rotate: 360 } : { rotate: 0 }}
          transition={busy ? { repeat: Infinity, ease: "linear", duration: phase === "planning" ? 2.6 : 1.4 } : { duration: 0.3 }}
        />
      </svg>
      <motion.span
        className="absolute left-1/2 top-1/2 size-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full"
        style={{ backgroundColor: color }}
        animate={phase === "approval" || phase === "input" ? { scale: [1, 1.6, 1], opacity: [1, 0.6, 1] } : { scale: 1 }}
        transition={{ repeat: phase === "approval" || phase === "input" ? Infinity : 0, duration: 1.1 }}
      />
    </div>
  );
}

function WorkerBadges({ task }: { task: DesktopTask }) {
  if (task.workers.length === 0) return null;
  return (
    <div className="flex flex-wrap gap-1">
      {task.workers.slice(0, 4).map((w) => (
        <span key={w} className="rounded-md bg-raised px-1.5 py-0.5 font-mono text-[10.5px] text-muted ring-1 ring-inset ring-line">
          {w}
        </span>
      ))}
      {task.workers.length > 4 && <span className="text-[10.5px] text-faint">+{task.workers.length - 4}</span>}
    </div>
  );
}

function ApprovalButtons({ approval, decide, compact }: { approval: Approval; decide: (id: string, d: "allow" | "deny") => void; compact?: boolean }) {
  return (
    <div className="flex shrink-0 items-center gap-1">
      <button
        type="button"
        onClick={() => decide(approval.id, "deny")}
        className={cx("inline-flex items-center gap-1 rounded-md bg-raised font-medium text-fg ring-1 ring-inset ring-line-strong hover:bg-line-strong", compact ? "h-6 px-2 text-[11px]" : "h-7 px-2.5 text-[12px]")}
      >
        <X className="size-3.5" /> Deny
      </button>
      <button
        type="button"
        onClick={() => decide(approval.id, "allow")}
        className={cx("inline-flex items-center gap-1 rounded-md bg-danger font-medium text-white hover:brightness-110", compact ? "h-6 px-2 text-[11px]" : "h-7 px-2.5 text-[12px]")}
      >
        <Check className="size-3.5" /> Allow
      </button>
    </div>
  );
}

function describe(approval: Approval): string {
  const d = approval.detail;
  return d.command ?? d.path ?? (d.paths ? `${d.paths.length} files` : d.why ?? approval.kind);
}

export function FloatingHUD() {
  const { settings, approvals, decide } = useEngine();
  const { status, last } = useDesktopStatus(3000);
  const [, tick] = useState(0);
  const mode = settings?.hud_mode ?? "animated";
  const clickThrough = settings?.hud_click_through ?? true;
  const task = status?.tasks[0] ?? null;
  const approval = approvals[0] ?? null;
  const phase = hudPhase(task, approvals.length, last);

  // Re-evaluate the phase when an "Inspecting" window runs out.
  useEffect(() => {
    const t = setInterval(() => tick((n) => n + 1), 2000);
    return () => clearInterval(t);
  }, []);

  // Clicks pass through to the windows below, except while an approval needs a button press.
  useEffect(() => {
    let cancelled = false;
    void currentWindow().then((w) => {
      if (!cancelled) void w?.setIgnoreCursorEvents(clickThrough && !approval);
    });
    return () => {
      cancelled = true;
    };
  }, [clickThrough, approval]);

  if (mode === "off") return null;
  const label = PHASE_LABEL[phase];
  const progress = task && task.steps > 0 ? `${task.steps_done}/${task.steps}` : null;
  const more = (status?.tasks.length ?? 0) - 1;

  if (mode === "pill") {
    return (
      <div className="flex h-full items-end justify-end p-2" data-testid="hud-pill">
        <motion.div
          layout
          data-tauri-drag-region
          onMouseDown={dragWindow}
          onDoubleClick={() => void desktop.showMain()}
          title="Drag to move. Double-click to open Sutra."
          className={cx(
            "flex max-w-full items-center gap-2 rounded-full border border-line bg-[#121316]/92 py-1.5 pl-3 shadow-[0_8px_30px_rgb(0_0_0/0.45)] backdrop-blur-xl",
            approval ? "pr-1.5" : "pr-3.5",
            phase === "idle" && "opacity-60",
          )}
        >
          <span className={cx("size-2 shrink-0 rounded-full", PHASE_COLOR[phase], phase !== "idle" && "animate-pulse")} />
          <span className="whitespace-nowrap text-[12px] font-medium">{label}</span>
          {progress && !approval && <span className="font-mono text-[11px] text-muted">{progress}</span>}
          {approval && <ApprovalButtons approval={approval} decide={decide} compact />}
        </motion.div>
      </div>
    );
  }

  return (
    <div className="flex h-full items-end justify-end p-2" data-testid="hud-animated">
      <motion.div
        layout
        data-tauri-drag-region
          onMouseDown={dragWindow}
          onDoubleClick={() => void desktop.showMain()}
          title="Drag to move. Double-click to open Sutra."
        initial={{ opacity: 0, y: 8 }}
        animate={{ opacity: phase === "idle" ? 0.7 : 1, y: 0 }}
        className="w-full cursor-grab rounded-2xl border border-line bg-[#121316]/92 p-3 shadow-[0_12px_40px_rgb(0_0_0/0.5)] backdrop-blur-xl overflow-hidden"
      >
        <div className="flex items-center gap-3">
          <ThreadMark phase={phase} />
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <AnimatePresence mode="wait">
                <motion.span
                  key={phase}
                  initial={{ opacity: 0, y: 4 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0, y: -4 }}
                  className={cx("text-[13px] font-semibold", phase === "approval" && "text-danger")}
                >
                  {label}
                </motion.span>
              </AnimatePresence>
              {progress && <span className="font-mono text-[11px] text-muted">{progress} steps</span>}
              {more > 0 && <span className="text-[11px] text-faint">+{more} more</span>}
            </div>
            <div className="truncate text-[11.5px] text-muted">
              {approval ? (
                <span className="inline-flex items-center gap-1">
                  <ShieldAlert className="size-3 text-danger" />
                  {approval.title}
                </span>
              ) : task ? (
                task.current ?? task.prompt
              ) : (
                "Nothing running. Alt+Space opens the quick bar."
              )}
            </div>
          </div>
        </div>
        {approval ? (
          <div className="mt-2 flex items-center gap-2">
            <code className="min-w-0 flex-1 truncate rounded-md bg-black/30 px-2 py-1 font-mono text-[11px] text-fg/90">{describe(approval)}</code>
            <ApprovalButtons approval={approval} decide={decide} />
          </div>
        ) : (
          task && (
            <div className="mt-2">
              <WorkerBadges task={task} />
            </div>
          )
        )}
      </motion.div>
    </div>
  );
}
