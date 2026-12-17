import { GitCommitHorizontal, GitFork, History, RotateCcw, ScanSearch } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import type { AuditReport, CommitInfo, PonytailMode } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";
import { Button, EmptyState, cx } from "../ui";

const MODES: { id: PonytailMode; label: string; hint: string }[] = [
  { id: "off", label: "Off", hint: "No extra rules or review" },
  { id: "lite", label: "Lite", hint: "Rules, review notes never block" },
  { id: "full", label: "Full", hint: "Rules, risky changes go back to the worker" },
  { id: "ultra", label: "Ultra", hint: "Also blocks new packages and big rewrites" },
];

export function timeAgo(seconds: number, now = Date.now() / 1000): string {
  const d = Math.max(0, Math.round(now - seconds));
  if (d < 60) return "just now";
  if (d < 3600) return `${Math.floor(d / 60)} min ago`;
  if (d < 86400) return `${Math.floor(d / 3600)} h ago`;
  return `${Math.floor(d / 86400)} d ago`;
}

/** Phase 3 tools for the active project: Ponytail mode, quality audit, git history with restore. */
export function CodePanel() {
  const { client, project, subscribe, refreshProjects, selectProject } = useEngine();
  const [note, setNote] = useState<string | null>(null);
  const [mode, setMode] = useState<PonytailMode | null>(null);
  const [commits, setCommits] = useState<CommitInfo[]>([]);
  const [hasGit, setHasGit] = useState(true);
  const [audit, setAudit] = useState<AuditReport | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!project) return;
    try {
      const [p, h] = await Promise.all([client.ponytail(project.id), client.history(project.id)]);
      setMode(p.mode);
      setHasGit(h.git);
      setCommits(h.commits);
    } catch (e) {
      setError(String((e as Error).message ?? e));
    }
  }, [client, project]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // A finished step makes a new commit: refresh the history list.
  useEffect(
    () =>
      subscribe((msg) => {
        if (msg.type === "task.update" && (msg as { event?: string }).event === "step") void refresh();
      }),
    [subscribe, refresh],
  );

  if (!project) {
    return <EmptyState icon={<History className="size-5" />} title="No project open" body="Open a project folder to see its history." />;
  }

  const choose = async (next: PonytailMode) => {
    setMode(next);
    await client.setPonytail(project.id, next).catch((e) => setError(String(e.message ?? e)));
  };

  const runAudit = async () => {
    setBusy("audit");
    setError(null);
    try {
      setAudit(await client.audit(project.id));
    } catch (e) {
      setError(String((e as Error).message ?? e));
    } finally {
      setBusy(null);
    }
  };

  const restore = async (c: CommitInfo) => {
    setBusy(c.commit);
    setError(null);
    try {
      await client.rollback(project.id, c.commit);
      await refresh();
    } catch (e) {
      setError(String((e as Error).message ?? e));
    } finally {
      setBusy(null);
    }
  };

  const fork = async (c: CommitInfo) => {
    setBusy(c.commit);
    setError(null);
    setNote(null);
    try {
      const name = c.subject.replace(/^\[sutra\]\s*/, "").slice(0, 40) || c.short;
      const r = await client.fork(project.id, c.commit, name);
      await refreshProjects();
      setNote(`Forked into ${r.path} on branch ${r.branch}. Opened it as ${r.project.name}.`);
      selectProject(r.project.id);
    } catch (e) {
      setError(String((e as Error).message ?? e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="space-y-4 p-3 text-[12.5px]">
      <section>
        <div className="mb-1.5 text-[11px] font-semibold tracking-wide text-faint uppercase">Ponytail discipline</div>
        <div role="radiogroup" aria-label="Ponytail mode" className="grid grid-cols-4 gap-1 rounded-lg bg-raised p-1">
          {MODES.map((m) => (
            <button
              key={m.id}
              type="button"
              role="radio"
              aria-checked={mode === m.id}
              title={m.hint}
              onClick={() => void choose(m.id)}
              className={cx(
                "h-7 rounded-md text-[12px] font-medium",
                mode === m.id ? "bg-accent/20 text-accent-soft" : "text-muted hover:text-fg",
              )}
            >
              {m.label}
            </button>
          ))}
        </div>
        <p className="mt-1.5 text-[11.5px] text-faint">{MODES.find((m) => m.id === mode)?.hint ?? ""}</p>
      </section>

      <section>
        <div className="mb-1.5 flex items-center justify-between">
          <span className="text-[11px] font-semibold tracking-wide text-faint uppercase">Quality audit</span>
          <Button onClick={() => void runAudit()} disabled={busy === "audit"} className="h-7 px-2 text-[12px]">
            <ScanSearch className="size-3.5" />
            {busy === "audit" ? "Scanning…" : "Run audit"}
          </Button>
        </div>
        {audit && (
          <div className="rounded-lg border border-line p-2.5 overflow-hidden">
            <div className="flex items-baseline gap-2">
              <span
                className={cx(
                  "text-[22px] font-semibold tabular-nums",
                  audit.score >= 80 ? "text-ok" : audit.score >= 50 ? "text-warn" : "text-danger",
                )}
              >
                {audit.score}
              </span>
              <span className="text-faint">
                / 100 · {audit.files} files · {audit.test_files} test files
              </span>
            </div>
            {audit.findings.length === 0 ? (
              <p className="mt-1 text-muted">No risky patterns found.</p>
            ) : (
              <ul className="mt-2 space-y-1">
                {audit.findings.slice(0, 8).map((f, i) => (
                  <li key={i} className="flex gap-2">
                    <span
                      className={cx(
                        "mt-1.5 size-1.5 shrink-0 rounded-full",
                        f.severity === "critical" ? "bg-danger" : f.severity === "major" ? "bg-warn" : "bg-faint",
                      )}
                    />
                    <span className="min-w-0 truncate font-mono text-[11.5px]" title={f.text}>
                      {f.text}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </section>

      <section>
        <div className="mb-1.5 text-[11px] font-semibold tracking-wide text-faint uppercase">History</div>
        {!hasGit ? (
          <p className="text-muted">Git isn't installed yet. Run Setup to add it, then every AI step is saved here.</p>
        ) : commits.length === 0 ? (
          <p className="text-muted">Sutra saves a snapshot before the first AI edit and after every step.</p>
        ) : (
          <ul className="divide-y divide-line rounded-lg border border-line overflow-hidden">
            {commits.map((c, i) => (
              <li key={c.commit} className="flex items-center gap-2 px-2.5 py-2">
                <GitCommitHorizontal className={cx("size-4 shrink-0", c.by_sutra ? "text-accent" : "text-faint")} />
                <div className="min-w-0 flex-1">
                  <div className="truncate" title={c.subject}>
                    {c.subject.replace(/^\[sutra\]\s*/, "")}
                  </div>
                  <div className="font-mono text-[10.5px] text-faint">
                    {c.short} · {timeAgo(c.time)}
                    {c.stat ? ` · ${c.stat}` : ""}
                  </div>
                </div>
                <Button
                  aria-label={`Fork from ${c.short}`}
                  title="Try another path from here in a new sibling folder. This project stays as it is."
                  onClick={() => void fork(c)}
                  disabled={busy !== null}
                  className="h-7 px-2 text-[12px]"
                >
                  <GitFork className="size-3.5" />
                  Fork
                </Button>
                {i > 0 && (
                  <Button
                    aria-label={`Restore ${c.short}`}
                    onClick={() => void restore(c)}
                    disabled={busy !== null}
                    className="h-7 px-2 text-[12px]"
                  >
                    <RotateCcw className="size-3.5" />
                    {busy === c.commit ? "Waiting…" : "Restore"}
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>

      {note && <p className="selectable rounded-lg bg-raised px-2.5 py-2 break-words text-muted">{note}</p>}
      {error && <p className="rounded-lg bg-danger/10 px-2.5 py-2 text-danger">{error}</p>}
    </div>
  );
}
