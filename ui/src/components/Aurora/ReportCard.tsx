import { AnimatePresence, motion } from "framer-motion";
import { CalendarDays, ChevronDown, ExternalLink, FileText, Loader2, Mail, RotateCcw, X } from "lucide-react";
import { useEffect, useState } from "react";

import type { DiffFile, Report, ReportSection, Tone } from "../../lib/aurora";
import { cx } from "../ui";

const TONE: Record<Tone, string> = {
  success: "bg-[#34D399]/15 text-[#6EE7B7] ring-[#34D399]/30",
  info: "bg-[#5B8DEF]/15 text-[#9DB9F5] ring-[#5B8DEF]/30",
  warning: "bg-[#E2A84B]/15 text-[#F0C77F] ring-[#E2A84B]/30",
  danger: "bg-[#DC2643]/15 text-[#F38A9C] ring-[#DC2643]/35",
};

function when(iso?: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit", day: "numeric", month: "short" });
}

/** One unified-diff file, coloured line by line. */
export function DiffBlock({ file }: { file: DiffFile }) {
  const [open, setOpen] = useState(true);
  return (
    <div className="overflow-hidden rounded-lg border border-white/8 bg-black/30">
      <button type="button" onClick={() => setOpen(!open)} className="flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-[11.5px]">
        <ChevronDown className={cx("size-3 text-faint transition-transform", !open && "-rotate-90")} />
        <span className="min-w-0 flex-1 truncate font-mono">{file.path}</span>
        {file.new && <span className="text-[10.5px] text-[#6EE7B7]">new</span>}
        <span className="font-mono text-[10.5px] text-[#6EE7B7]">+{file.added}</span>
        <span className="font-mono text-[10.5px] text-[#F38A9C]">-{file.removed}</span>
      </button>
      {open && (
        <pre className="max-h-56 overflow-auto border-t border-white/6 px-2.5 py-1.5 font-mono text-[10.5px] leading-[1.5]">
          {file.patch.split("\n").map((line, i) => (
            <div
              key={i}
              className={cx(
                line.startsWith("+") && !line.startsWith("+++") && "bg-[#34D399]/10 text-[#A7F3D0]",
                line.startsWith("-") && !line.startsWith("---") && "bg-[#DC2643]/12 text-[#FBB6C1]",
                line.startsWith("@@") && "text-[#9DB9F5]",
                !/^[+\-@]/.test(line) && "text-muted",
              )}
            >
              {line || " "}
            </div>
          ))}
          {file.cut && <div className="text-faint">… cut here to keep the drawer light</div>}
        </pre>
      )}
    </div>
  );
}

function Section({ s, onRevert, reverting, reverted }: { s: ReportSection; onRevert?: () => void; reverting: boolean; reverted: boolean }) {
  switch (s.type) {
    case "emails":
      return (
        <div className="space-y-1.5">
          {s.items.map((m, i) => (
            <div key={m.id ?? i} className="rounded-lg border border-white/8 bg-white/[0.03] px-2.5 py-2 overflow-hidden">
              <div className="flex items-center gap-1.5 text-[11.5px]">
                <Mail className="size-3 text-faint" />
                <span className={cx("min-w-0 flex-1 truncate", m.unread && "font-semibold")}>{m.from}</span>
                <span className="text-[10.5px] text-faint">{m.date}</span>
              </div>
              <div className={cx("mt-0.5 truncate text-[12px]", m.unread ? "text-fg" : "text-muted")}>{m.subject}</div>
              {m.preview && <div className="mt-0.5 line-clamp-2 text-[11px] text-faint">{m.preview}</div>}
            </div>
          ))}
        </div>
      );
    case "events":
      return (
        <div className="space-y-1.5">
          {s.items.map((e, i) => (
            <div key={i} className="flex items-start gap-2 rounded-lg border border-white/8 bg-white/[0.03] px-2.5 py-2 text-[12px] overflow-hidden">
              <CalendarDays className="mt-0.5 size-3.5 text-faint" />
              <div className="min-w-0">
                <div className="truncate">{e.summary || "Untitled event"}</div>
                <div className="text-[11px] text-faint">
                  {when(e.start)}
                  {e.location ? ` · ${e.location}` : ""}
                </div>
              </div>
            </div>
          ))}
        </div>
      );
    case "files":
      return (
        <div className="flex flex-wrap gap-1.5">
          {s.items.map((f) => (
            <span key={f} className="inline-flex items-center gap-1 rounded-md bg-white/[0.05] px-2 py-0.5 font-mono text-[11px] text-muted">
              <FileText className="size-3" />
              {f}
            </span>
          ))}
        </div>
      );
    case "diff":
      return (
        <div className="space-y-1.5">
          {s.revert && onRevert && (
            <div className="flex items-center justify-between rounded-lg bg-white/[0.03] px-2.5 py-1.5 text-[11.5px]">
              <span className="text-muted">{reverted ? "The files are back as they were before this run." : "Changed in your project"}</span>
              {!reverted && (
                <button
                  type="button"
                  onClick={onRevert}
                  disabled={reverting}
                  className="inline-flex items-center gap-1 rounded-md bg-[#DC2643]/15 px-2 py-0.5 text-[11.5px] font-medium text-[#F38A9C] ring-1 ring-inset ring-[#DC2643]/30 hover:bg-[#DC2643]/25 disabled:opacity-50"
                >
                  {reverting ? <Loader2 className="size-3 animate-spin" /> : <RotateCcw className="size-3" />}
                  Revert
                </button>
              )}
            </div>
          )}
          {s.files.map((f) => (
            <DiffBlock key={f.path} file={f} />
          ))}
        </div>
      );
    case "citations":
      return (
        <ol className="space-y-1.5">
          {s.items.map((c, i) => (
            <li key={c.url} className="rounded-lg border border-white/8 bg-white/[0.03] px-2.5 py-2 overflow-hidden">
              <div className="flex items-center gap-1.5 text-[12px]">
                <span className="font-mono text-[10.5px] text-faint">[{i + 1}]</span>
                <span className="min-w-0 flex-1 truncate">{c.title}</span>
                <ExternalLink className="size-3 text-faint" />
              </div>
              <div className="truncate font-mono text-[10.5px] text-[#9DB9F5]">{c.url}</div>
              {c.snippet && <div className="mt-0.5 line-clamp-2 text-[11px] text-faint">{c.snippet}</div>}
            </li>
          ))}
        </ol>
      );
    case "raw":
      return <pre className="max-h-60 overflow-auto whitespace-pre-wrap rounded-lg bg-black/30 p-2.5 font-mono text-[10.5px] text-muted">{s.text}</pre>;
  }
}

const TITLES: Record<ReportSection["type"], string> = {
  emails: "Emails",
  events: "Events",
  files: "Files",
  diff: "Changes",
  citations: "Sources",
  raw: "Raw result",
};

/**
 * The hover-board card: a short summary with a badge and follow-up chips, and a Detailed Report
 * Drawer underneath. Esc collapses the drawer.
 */
export function ReportCard({
  report,
  onChip,
  onRevert,
  onClose,
  onDrawer,
}: {
  report: Report;
  onChip: (id: string) => void;
  onRevert?: (reportId: string) => Promise<void>;
  onClose: () => void;
  onDrawer?: (open: boolean) => void;
}) {
  const [open, setOpen] = useState(false);
  const [reverting, setReverting] = useState(false);
  const [reverted, setReverted] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const sections = report.details?.sections ?? [];

  const toggle = (next: boolean) => {
    setOpen(next);
    onDrawer?.(next);
  };

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        setOpen(false);
        onDrawer?.(false);
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [open, onDrawer]);

  const revert = async () => {
    if (!onRevert) return;
    setReverting(true);
    setError(null);
    try {
      await onRevert(report.id);
      setReverted(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setReverting(false);
    }
  };

  return (
    <div className="rounded-2xl border border-white/[0.08] bg-[#0d0e11]/90 p-3 shadow-[0_18px_50px_-12px_rgba(0,0,0,0.7)] backdrop-blur-xl overflow-hidden" role="region" aria-label="Report">
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className={cx("rounded-md px-1.5 py-0.5 text-[10.5px] font-semibold ring-1 ring-inset", TONE[report.badge.tone])}>{report.badge.text}</span>
            <span className="min-w-0 truncate text-[13px] font-semibold">{report.title}</span>
          </div>
          <ul className="mt-2 space-y-1">
            {report.bullets.map((b, i) => (
              <li key={i} className="flex gap-2 text-[12.5px] leading-snug text-fg/90">
                <span className="mt-[7px] size-1 shrink-0 rounded-full bg-[#E2A84B]" />
                <span>{b}</span>
              </li>
            ))}
          </ul>
        </div>
        <button type="button" aria-label="Close report" onClick={onClose} className="rounded-md p-1 text-faint hover:bg-white/5 hover:text-fg">
          <X className="size-3.5" />
        </button>
      </div>

      <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
        {report.chips.map((c) => (
          <button
            key={c.id}
            type="button"
            onClick={() => onChip(c.id)}
            className="rounded-full bg-white/[0.06] px-2.5 py-1 text-[11.5px] text-fg/90 ring-1 ring-inset ring-white/10 hover:bg-white/10"
          >
            {c.label}
          </button>
        ))}
        {sections.length > 0 && (
          <button
            type="button"
            onClick={() => toggle(!open)}
            aria-expanded={open}
            className="ml-auto inline-flex items-center gap-1 rounded-full px-2 py-1 text-[11.5px] text-muted hover:text-fg"
          >
            {open ? "Hide details" : "Details"}
            <ChevronDown className={cx("size-3 transition-transform", open && "rotate-180")} />
          </button>
        )}
      </div>

      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: "auto", opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.18 }}
            className="overflow-hidden"
          >
            <div className="mt-3 max-h-[380px] space-y-3 overflow-y-auto border-t border-white/8 pt-3 pr-1" data-testid="report-drawer">
              {sections.map((s, i) => (
                <div key={i}>
                  <div className="mb-1.5 text-[10.5px] font-semibold tracking-wider text-faint uppercase">{TITLES[s.type]}</div>
                  <Section s={s} onRevert={onRevert ? () => void revert() : undefined} reverting={reverting} reverted={reverted} />
                </div>
              ))}
              {error && <p className="text-[11.5px] text-[#F38A9C]">{error}</p>}
              <p className="text-[10.5px] text-faint">Press Esc to collapse.</p>
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}
