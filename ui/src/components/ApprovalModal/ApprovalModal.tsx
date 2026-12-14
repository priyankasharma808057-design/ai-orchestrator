import { AnimatePresence, motion } from "framer-motion";
import { ShieldAlert, Terminal, Trash2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { useEngine } from "../Shell/EngineProvider";
import { Button, TierBadge } from "../ui";

function useCountdown(expiresAt: number | undefined): string {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!expiresAt) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [expiresAt]);
  if (!expiresAt) return "";
  const left = Math.max(0, Math.round(expiresAt - now / 1000));
  return `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
}

/** Blocking Allow / Deny gate for RED-tier actions. The engine stays paused until a decision. */
export function ApprovalModal() {
  const { approvals, decide } = useEngine();
  const current = approvals[0];
  const denyRef = useRef<HTMLButtonElement>(null);
  const countdown = useCountdown(current?.expires_at);

  useEffect(() => {
    if (!current) return;
    denyRef.current?.focus(); // the safe choice has focus; Enter never allows by accident
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        void decide(current.id, "deny");
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [current, decide]);

  const d = current?.detail;
  const Icon = current?.kind === "delete" ? Trash2 : current?.kind === "command" ? Terminal : ShieldAlert;

  return (
    <AnimatePresence>
      {current && d && (
        <motion.div
          className="fixed inset-0 z-50 grid place-items-center bg-black/55 p-6 backdrop-blur-sm"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          role="alertdialog"
          aria-modal="true"
          aria-labelledby="approval-title"
        >
          <motion.div
            key={current.id}
            initial={{ opacity: 0, scale: 0.97, y: 6 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.98 }}
            transition={{ type: "spring", stiffness: 420, damping: 32 }}
            className="w-full max-w-lg overflow-hidden rounded-2xl border border-line-strong bg-card/95 shadow-2xl shadow-black/50"
          >
            <div className="flex items-start gap-3 border-b border-line p-5">
              <div className="grid size-10 shrink-0 place-items-center rounded-xl bg-danger/12 text-danger ring-1 ring-danger/25">
                <Icon className="size-5" />
              </div>
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <TierBadge tier={current.tier} label="Needs your approval" />
                  {approvals.length > 1 && <span className="text-[11px] text-faint">1 of {approvals.length}</span>}
                </div>
                <h2 id="approval-title" className="mt-2 text-[15px] leading-snug font-semibold break-words">
                  {current.title}
                </h2>
                {d.why && <p className="mt-1 text-[12.5px] text-muted">{d.why}</p>}
              </div>
            </div>

            <div className="max-h-[45vh] space-y-3 overflow-y-auto p-5">
              {d.command && (
                <pre className="selectable rounded-lg border border-line bg-canvas p-3 font-mono text-[12px] leading-relaxed break-all whitespace-pre-wrap">
                  {d.command}
                </pre>
              )}
              {(d.paths ?? (d.path ? [d.path] : [])).map((p) => (
                <div key={p} className="selectable truncate rounded-md bg-raised px-2.5 py-1.5 font-mono text-[12px]" title={p}>
                  {p}
                </div>
              ))}
              {d.findings && d.findings.length > 0 && (
                <ul className="space-y-1.5">
                  {d.findings.map((f, i) => (
                    <li key={i} className="flex gap-2 text-[12px]">
                      <span className="shrink-0 rounded bg-danger/10 px-1.5 py-0.5 font-mono text-[10.5px] text-danger">
                        {f.category}
                      </span>
                      <span className="text-muted">
                        {f.rule}
                        {f.source !== "command" && <span className="text-faint"> in {f.source}</span>}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
              {d.note && <p className="text-[12px] text-muted">{d.note}</p>}
            </div>

            <div className="flex items-center gap-2 border-t border-line bg-raised/50 px-5 py-3">
              <span className="text-[11px] text-faint">Auto-denies in {countdown} · Esc to deny</span>
              <div className="ml-auto flex gap-2">
                <Button ref={denyRef} onClick={() => void decide(current.id, "deny")}>
                  Deny
                </Button>
                <Button variant="danger" onClick={() => void decide(current.id, "allow")}>
                  Allow
                </Button>
              </div>
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
