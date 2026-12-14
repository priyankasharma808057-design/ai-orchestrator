import { CheckCircle2, Clock, Coins, Cpu, Recycle, XCircle } from "lucide-react";
import { useEffect, useState } from "react";

import { reuseShare } from "../../lib/diff";
import { formatTokens } from "../Hub/shared";
import { useEngine } from "../Shell/EngineProvider";
import { cx } from "../ui";
import { parseDbTime, type FocusTask } from "./useFocusTask";

const ACTIVE = new Set(["planning", "running", "awaiting_input"]);

function elapsed(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
}

function Cell({ icon, label, children, title }: { icon: React.ReactNode; label: string; children: React.ReactNode; title?: string }) {
  return (
    <div className="flex items-center gap-2 px-3" title={title}>
      <span className="text-faint">{icon}</span>
      <span className="text-[10.5px] font-medium tracking-wide text-faint uppercase">{label}</span>
      <span className="font-mono text-[12.5px] text-fg tabular-nums">{children}</span>
    </div>
  );
}

/** Telemetry strip docked at the top of the Playground: cost, tokens, time, reuse and tests for the live task. */
export function TheBand({ focus }: { focus: FocusTask }) {
  const { settings } = useEngine();
  const [now, setNow] = useState(() => Date.now());
  const task = focus.detail?.task;
  const active = task ? ACTIVE.has(task.status) : false;

  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [active]);

  const rate = settings?.usd_to_inr || 83;
  const inr = settings?.currency === "INR";
  const usd = task?.total_cost_usd ?? 0;
  const started = task ? parseDbTime(task.created_at) : 0;
  const ended = task && !active ? parseDbTime(task.updated_at) : now;
  const reuse = reuseShare(Object.values(focus.diffs));
  const tests = Object.values(focus.tests).reduce((a, t) => ({ passed: a.passed + t.passed, failed: a.failed + t.failed }), { passed: 0, failed: 0 });
  const hasTests = Object.keys(focus.tests).length > 0;

  return (
    <div
      data-testid="the-band"
      className="flex h-9 shrink-0 items-center divide-x divide-line overflow-x-auto border-b border-line bg-card/60 backdrop-blur-xl"
    >
      <div className="flex min-w-0 items-center gap-2 pr-3 pl-3.5">
        <span className={cx("size-2 shrink-0 rounded-full", !task ? "bg-faint" : active ? "animate-pulse bg-accent" : task.status === "completed" ? "bg-ok" : task.status === "failed" ? "bg-danger" : "bg-warn")} />
        <span className="max-w-56 truncate text-[12px] text-muted" title={task?.prompt}>
          {task ? task.prompt : "No task yet"}
        </span>
      </div>
      <Cell icon={<Coins className="size-3.5" />} label="Cost" title="Spent on this task so far">
        {inr ? `₹${(usd * rate).toFixed(2)}` : `$${usd.toFixed(usd < 1 ? 4 : 2)}`}
        <span className="ml-1.5 text-[11px] text-faint">{inr ? `$${usd.toFixed(3)}` : `₹${(usd * rate).toFixed(2)}`}</span>
      </Cell>
      <Cell icon={<Cpu className="size-3.5" />} label="Tokens">
        {formatTokens(task?.total_tokens ?? 0)}
      </Cell>
      <Cell icon={<Clock className="size-3.5" />} label="Time">
        {task ? elapsed(ended - started) : "0:00"}
      </Cell>
      <Cell
        icon={<Recycle className="size-3.5" />}
        label="Reuse"
        title="Ponytail reuse: the share of new lines written into files that already existed, rather than new files"
      >
        {reuse == null ? "–" : `${Math.round(reuse * 100)}%`}
      </Cell>
      <div className="flex items-center gap-1.5 px-3">
        <span className="text-[10.5px] font-medium tracking-wide text-faint uppercase">Tests</span>
        {hasTests ? (
          <>
            <span className="inline-flex items-center gap-1 rounded-md bg-ok/10 px-1.5 py-0.5 font-mono text-[11px] text-ok ring-1 ring-ok/25 ring-inset">
              <CheckCircle2 className="size-3" /> {tests.passed} passed
            </span>
            <span
              className={cx(
                "inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 font-mono text-[11px] ring-1 ring-inset",
                tests.failed ? "bg-danger/10 text-danger ring-danger/30" : "text-faint ring-line",
              )}
            >
              <XCircle className="size-3" /> {tests.failed} failed
            </span>
          </>
        ) : (
          <span className="text-[11.5px] text-faint">not run</span>
        )}
      </div>
    </div>
  );
}
