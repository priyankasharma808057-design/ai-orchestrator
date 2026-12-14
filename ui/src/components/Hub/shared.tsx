import { Loader2 } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type InputHTMLAttributes, type ReactNode } from "react";

import type { Job } from "../../lib/hub";
import { useEngine } from "../Shell/EngineProvider";
import { cx } from "../ui";

export function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/** Loads data once (and again on `reload`), keeping the last good value while refreshing. */
export function useLoad<T>(load: () => Promise<T>, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const loader = useRef(load);
  loader.current = load;

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      setData(await loader.current());
      setError(null);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);

  useEffect(() => {
    void reload();
  }, [reload]);

  return { data, setData, error, loading, reload };
}

/** Starts background jobs and follows them through their job.done event (no polling). */
export function useJobs(onDone?: (job: Job) => void) {
  const { subscribe } = useEngine();
  const [jobs, setJobs] = useState<Record<string, Job>>({});
  const done = useRef(onDone);
  done.current = onDone;

  useEffect(
    () =>
      subscribe((m) => {
        if (m.type !== "job.done") return;
        setJobs((prev) => {
          if (!prev[m.job.id]) return prev;
          done.current?.(m.job);
          return { ...prev, [m.job.id]: m.job };
        });
      }),
    [subscribe],
  );

  const track = useCallback((job: Job) => {
    setJobs((prev) => ({ ...prev, [job.id]: job }));
    return job;
  }, []);

  const list = Object.values(jobs).sort((a, b) => b.started_at - a.started_at);
  return { jobs: list, track, running: list.some((j) => j.status === "running") };
}

export function Card({ title, actions, children, className }: { title?: ReactNode; actions?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={cx("rounded-xl bg-card ring-1 ring-line backdrop-blur-xl", className)}>
      {(title || actions) && (
        <div className="flex min-h-10 items-center justify-between gap-2 border-b border-line px-3.5 py-2">
          <div className="text-[12px] font-semibold tracking-wide text-muted uppercase">{title}</div>
          <div className="flex items-center gap-1.5">{actions}</div>
        </div>
      )}
      <div className="p-3.5">{children}</div>
    </section>
  );
}

export function Field({ label, hint, className, ...rest }: InputHTMLAttributes<HTMLInputElement> & { label: string; hint?: string }) {
  return (
    <label className={cx("block text-[12px]", className)}>
      <span className="mb-1 block text-muted">{label}</span>
      <input
        {...rest}
        className="h-8 w-full rounded-lg bg-canvas/60 px-2.5 text-[13px] text-fg ring-1 ring-line outline-none placeholder:text-faint focus:ring-accent/50"
      />
      {hint && <span className="mt-1 block text-[11px] text-faint">{hint}</span>}
    </label>
  );
}

export function Toggle({ label, checked, onChange }: { label: string; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <label className="inline-flex cursor-pointer items-center gap-2 text-[12.5px] text-muted">
      <input type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} className="accent-[var(--color-accent)]" />
      {label}
    </label>
  );
}

export function Stat({ label, value, sub }: { label: string; value: ReactNode; sub?: ReactNode }) {
  return (
    <div className="rounded-xl bg-card px-4 py-3 ring-1 ring-line">
      <div className="text-[11px] font-medium tracking-wide text-faint uppercase">{label}</div>
      <div className="mt-1 font-mono text-[22px] leading-tight font-semibold text-fg tabular-nums">{value}</div>
      {sub && <div className="mt-0.5 text-[11.5px] text-muted">{sub}</div>}
    </div>
  );
}

export function JobLine({ job, onCancel }: { job: Job; onCancel?: () => void }) {
  return (
    <div className="flex items-center gap-2 text-[12px]">
      {job.status === "running" ? (
        <Loader2 className="size-3.5 animate-spin text-accent" />
      ) : (
        <span className={cx("size-1.5 rounded-full", job.status === "done" ? "bg-ok" : job.status === "failed" ? "bg-danger" : "bg-faint")} />
      )}
      <span className="truncate">{job.label}</span>
      <span className="text-faint">{job.status === "running" ? "working" : job.status}</span>
      {job.error && <span className="truncate text-danger">{job.error}</span>}
      {job.status === "running" && onCancel && (
        <button type="button" onClick={onCancel} className="ml-auto text-faint hover:text-fg">
          Cancel
        </button>
      )}
    </div>
  );
}

export function ErrorNote({ text }: { text: string | null }) {
  if (!text) return null;
  return <p className="rounded-lg bg-danger/10 px-2.5 py-2 text-[12.5px] text-danger">{text}</p>;
}

/** Money in the user's currency. Costs are stored in USD; INR uses the rate in Settings. */
export function useMoney() {
  const { settings } = useEngine();
  const s = (settings ?? {}) as { currency?: string; usd_to_inr?: number };
  const inr = s.currency === "INR";
  const rate = s.usd_to_inr || 83;
  return useCallback(
    (usd: number | null | undefined, digits?: number) => {
      if (usd == null) return "–";
      const v = inr ? usd * rate : usd;
      const d = digits ?? (Math.abs(v) < 1 ? 4 : 2);
      return `${inr ? "₹" : "$"}${v.toFixed(d)}`;
    },
    [inr, rate],
  );
}

export function formatTokens(n: number | null | undefined): string {
  if (!n) return "0";
  if (n < 1000) return String(n);
  if (n < 1_000_000) return `${(n / 1000).toFixed(1)}k`;
  return `${(n / 1_000_000).toFixed(2)}M`;
}

export function PageShell({ title, subtitle, actions, children }: { title: string; subtitle: string; actions?: ReactNode; children: ReactNode }) {
  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto max-w-6xl space-y-4 px-6 py-5">
        <header className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h1 className="text-[18px] font-semibold tracking-tight">{title}</h1>
            <p className="mt-0.5 text-[12.5px] text-muted">{subtitle}</p>
          </div>
          <div className="flex items-center gap-2">{actions}</div>
        </header>
        {children}
      </div>
    </div>
  );
}
