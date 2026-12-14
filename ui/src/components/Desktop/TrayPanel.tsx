import { Command, ExternalLink, Loader2, OctagonX, ShieldAlert } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { currentWindow, desktop, onDesktopEvent } from "../../lib/desktop";
import type { DesktopStatus } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";
import { useDesktopStatus } from "./useDesktopStatus";

const HEALTH: Record<DesktopStatus["slots"][number]["health"], { dot: string; label: string }> = {
  ok: { dot: "bg-ok", label: "Healthy" },
  cooling: { dot: "bg-warn", label: "Rate-limited, cooling" },
  down: { dot: "bg-danger", label: "Key rejected" },
  capped: { dot: "bg-warn", label: "Budget reached" },
  off: { dot: "bg-faint", label: "Turned off" },
};

function uptime(s: number): string {
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min`;
  return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
}

/** Two presses within four seconds: the first arms it, the second stops everything. */
export function PanicButton({ onDone }: { onDone?: (text: string) => void }) {
  const { client } = useEngine();
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => {
    if (timer.current) clearTimeout(timer.current);
  }, []);

  const press = async () => {
    if (!armed) {
      setArmed(true);
      timer.current = setTimeout(() => setArmed(false), 4000);
      return;
    }
    if (timer.current) clearTimeout(timer.current);
    setArmed(false);
    setBusy(true);
    try {
      const r = await client.panic();
      onDone?.(
        `Stopped ${r.tasks} task${r.tasks === 1 ? "" : "s"} and ${r.jobs} job${r.jobs === 1 ? "" : "s"}` +
          (r.approvals_denied ? `, denied ${r.approvals_denied} waiting approval${r.approvals_denied === 1 ? "" : "s"}` : "") +
          ". Paid calls are paused until you resume them on the Dashboard.",
      );
    } catch (e) {
      // The engine may be too busy to answer over HTTP; the shell has its own route to it.
      const r = await desktop.panic();
      onDone?.(r.ok ? "Everything is stopped. Paid calls are paused." : `Panic stop failed: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <button
      type="button"
      onClick={() => void press()}
      disabled={busy}
      className={cx(
        "flex h-10 w-full items-center justify-center gap-2 rounded-xl text-[13px] font-semibold transition-colors",
        armed ? "bg-danger text-white" : "bg-danger/12 text-danger ring-1 ring-inset ring-danger/30 hover:bg-danger/20",
      )}
    >
      {busy ? <Loader2 className="size-4 animate-spin" /> : <OctagonX className="size-4" />}
      {armed ? "Press again to stop everything" : "Panic stop"}
    </button>
  );
}

export function TrayPanel() {
  const { approvals } = useEngine();
  const { status, error, refresh } = useDesktopStatus(3000);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => onDesktopEvent("tray://shown", () => void refresh()), [refresh]);
  useEffect(() => onDesktopEvent<{ ok: boolean; detail: string }>("panic://result", (r) =>
    setNotice(r.ok ? "Everything is stopped. Paid calls are paused." : r.detail)), []);

  // Clicking anywhere else closes the panel, like other tray popovers.
  useEffect(() => {
    let off: (() => void) | undefined;
    void currentWindow().then(async (w) => {
      off = await w?.onFocusChanged(({ payload: focused }) => {
        if (!focused) void w.hide();
      });
    });
    return () => off?.();
  }, []);

  const open = () => {
    void desktop.showMain();
    void currentWindow().then((w) => w?.hide());
  };

  return (
    <div className="flex h-full flex-col gap-3 overflow-hidden rounded-2xl border border-line-strong bg-[#121316]/95 p-3.5 backdrop-blur-xl" data-testid="tray-panel">
      <div className="flex items-center justify-between">
        <div>
          <div className="text-[14px] font-semibold">Sutra</div>
          <div className="text-[11.5px] text-muted">
            {status ? `Engine running for ${uptime(status.uptime_s)}` : error ? "The engine is not answering" : "Checking…"}
          </div>
        </div>
        <span className={cx("size-2.5 rounded-full", status ? "bg-ok" : error ? "bg-danger" : "bg-faint")} aria-label={status ? "Engine healthy" : "Engine unreachable"} />
      </div>

      {approvals.length > 0 && (
        <button type="button" onClick={open} className="flex items-center gap-2 rounded-xl bg-danger/10 px-3 py-2 text-left text-[12.5px] text-danger ring-1 ring-inset ring-danger/25">
          <ShieldAlert className="size-4 shrink-0" />
          <span className="flex-1">{approvals.length === 1 ? "1 action is waiting for your approval" : `${approvals.length} actions are waiting for your approval`}</span>
        </button>
      )}

      <section className="min-h-0 flex-1 space-y-3 overflow-y-auto">
        <div>
          <h3 className="mb-1.5 text-[11px] font-semibold tracking-wide text-faint uppercase">Active work</h3>
          {status && status.tasks.length === 0 && status.jobs.length === 0 && <p className="text-[12px] text-muted">Nothing is running.</p>}
          <ul className="space-y-1.5">
            {status?.tasks.map((t) => (
              <li key={t.id} className="rounded-lg bg-raised px-2.5 py-2 ring-1 ring-inset ring-line">
                <div className="truncate text-[12.5px]">{t.prompt}</div>
                <div className="mt-0.5 flex items-center gap-2 text-[11px] text-muted">
                  <span>{t.steps ? `${t.steps_done}/${t.steps} steps` : "Planning"}</span>
                  {t.workers.length > 0 && <span className="truncate font-mono">{t.workers.join(", ")}</span>}
                </div>
              </li>
            ))}
            {status?.jobs.map((j) => (
              <li key={j.id} className="flex items-center gap-2 rounded-lg px-2.5 py-1.5 text-[12px] text-muted">
                <Loader2 className="size-3.5 animate-spin" /> {j.label}
              </li>
            ))}
          </ul>
        </div>

        <div>
          <h3 className="mb-1.5 text-[11px] font-semibold tracking-wide text-faint uppercase">API health</h3>
          {status && status.slots.length === 0 && <p className="text-[12px] text-muted">No cloud models are set up.</p>}
          <ul className="space-y-1">
            {status?.slots.map((s) => (
              <li key={s.id} className="flex items-center gap-2 text-[12px]" title={HEALTH[s.health].label}>
                <span className={cx("size-2 shrink-0 rounded-full", HEALTH[s.health].dot)} />
                <span className="min-w-0 flex-1 truncate">{s.label}</span>
                <span className="text-[11px] text-muted">{HEALTH[s.health].label}</span>
              </li>
            ))}
            {status && (
              <li className="flex items-center gap-2 text-[12px]">
                <span className={cx("size-2 shrink-0 rounded-full", status.llm.running ? "bg-ok" : status.llm.available ? "bg-faint" : "bg-warn")} />
                <span className="flex-1">Local Watchdog AI</span>
                <span className="text-[11px] text-muted">{status.llm.running ? "Loaded" : status.llm.available ? "Unloaded until needed" : "Not installed"}</span>
              </li>
            )}
          </ul>
        </div>
        {status?.paused && <p className="rounded-lg bg-warn/10 px-2.5 py-1.5 text-[11.5px] text-warn">Paid calls are paused. Resume them on the Dashboard.</p>}
      </section>

      {notice && <p className="rounded-lg bg-raised px-2.5 py-1.5 text-[11.5px] text-fg ring-1 ring-inset ring-line">{notice}</p>}
      <PanicButton onDone={setNotice} />
      <div className="grid grid-cols-2 gap-2">
        <Button onClick={open}>
          <ExternalLink className="size-3.5" /> Open Sutra
        </Button>
        <Button
          onClick={() => {
            void currentWindow().then((w) => w?.hide());
            void desktop.showQuickbar();
          }}
        >
          <Command className="size-3.5" /> Quick bar
        </Button>
      </div>
    </div>
  );
}
