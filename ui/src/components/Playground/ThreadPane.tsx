import { motion } from "framer-motion";
import { ArrowUp, FolderOpen, FolderPlus, Sparkles } from "lucide-react";
import { useEffect, useRef, useState, type KeyboardEvent } from "react";

import { EngineError } from "../../lib/api";
import { inTauri, pickFolder } from "../../lib/engine";
import type { Tier } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";
import { Button, PaneHeader, TierBadge, cx, formatBytes } from "../ui";
import { TaskCard } from "./TaskCard";

export interface OpenedFile {
  path: string;
  content: string;
  size: number;
  truncated: boolean;
}

interface Entry {
  id: string;
  role: "user" | "result" | "error" | "info" | "task";
  taskId?: string;
  text: string;
  mono?: boolean;
  tier?: Tier;
  meta?: string;
}

const HELP = [
  "<plain text>     plan and do it with the Guiding AI and workers",
  "$ <command>      run a terminal command in the project (scanned first)",
  "/ls [path]       list a folder",
  "/read <path>     open a file in the viewer",
  "/write <path>    then the content on the next lines",
  "/rm <path> ...   delete (asks first, then quarantines for 7 days)",
].join("\n");

const MAX_SHOWN_LINES = 400;

function tail(text: string): string {
  const lines = text.split("\n");
  return lines.length > MAX_SHOWN_LINES ? `… ${lines.length - MAX_SHOWN_LINES} earlier lines hidden\n${lines.slice(-MAX_SHOWN_LINES).join("\n")}` : text;
}

function ProjectPicker() {
  const { client, projects, project, selectProject, refreshProjects } = useEngine();
  const [adding, setAdding] = useState(false);
  const [path, setPath] = useState("");
  const [error, setError] = useState<string | null>(null);

  const add = async (folder: string) => {
    setError(null);
    try {
      const name = folder.split(/[\\/]/).filter(Boolean).pop() ?? folder;
      const created = await client.addProject(name, folder);
      await refreshProjects();
      selectProject(created.id);
      setAdding(false);
      setPath("");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  const browse = async () => {
    const folder = await pickFolder();
    if (folder) await add(folder);
  };

  return (
    <div className="border-b border-line p-3">
      <div className="flex items-center gap-2">
        <FolderOpen className="size-4 shrink-0 text-faint" />
        <select
          aria-label="Project folder"
          className="h-8 min-w-0 flex-1 rounded-lg border border-line bg-raised px-2 text-[13px] outline-none focus:border-accent"
          value={project?.id ?? ""}
          onChange={(e) => selectProject(e.target.value)}
        >
          {projects.length === 0 && <option value="">No project folder yet</option>}
          {projects.map((p) => (
            <option key={p.id} value={p.id}>
              {p.name}
            </option>
          ))}
        </select>
        <Button variant="ghost" className="px-2" title="Add a project folder" onClick={() => (inTauri ? void browse() : setAdding((v) => !v))}>
          <FolderPlus className="size-4" />
        </Button>
      </div>
      {project && <div className="mt-1.5 truncate pl-6 font-mono text-[11px] text-faint" title={project.root_path}>{project.root_path}</div>}
      {adding && (
        <form
          className="mt-2 flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            if (path.trim()) void add(path.trim());
          }}
        >
          <input
            autoFocus
            className="h-8 min-w-0 flex-1 rounded-lg border border-line bg-raised px-2 font-mono text-[12px] outline-none focus:border-accent"
            placeholder="C:\Projects\my-site"
            value={path}
            onChange={(e) => setPath(e.target.value)}
          />
          <Button variant="primary" type="submit">Add</Button>
        </form>
      )}
      {error && <div className="mt-2 text-[12px] text-danger">{error}</div>}
    </div>
  );
}

export function ThreadPane({
  onOpen,
  onOpenDiff,
}: {
  onOpen: (file: OpenedFile) => void;
  onOpenDiff?: (title: string, diff: string) => void;
}) {
  const { client, project } = useEngine();
  const [entries, setEntries] = useState<Entry[]>([
    { id: "welcome", role: "info", text: `Describe what you want built or changed, or use the tools below.\n\n${HELP}`, mono: true },
  ]);
  const [tag, setTag] = useState(() => localStorage.getItem("sutra.billing-tag") ?? "Personal");
  const [council, setCouncil] = useState(false);
  const [review, setReview] = useState<boolean | null>(null);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<{ tier: Tier; reason: string } | null>(null);
  const bottom = useRef<HTMLDivElement>(null);

  // Braces matter: WebView2's scrollIntoView returns a Promise, and an effect must return a cleanup function or nothing.
  useEffect(() => {
    bottom.current?.scrollIntoView({ behavior: "smooth" });
  }, [entries]);

  // Live permission preview while typing a terminal command (debounced, no polling).
  useEffect(() => {
    const cmd = draft.startsWith("$") ? draft.slice(1).trim() : "";
    if (!cmd || !project) {
      setPreview(null);
      return;
    }
    const t = setTimeout(() => {
      client.scan(project.id, cmd).then((s) => setPreview({ tier: s.tier, reason: s.reason }), () => setPreview(null));
    }, 250);
    return () => clearTimeout(t);
  }, [draft, project, client]);

  const push = (e: Omit<Entry, "id">) => setEntries((prev) => [...prev, { ...e, id: crypto.randomUUID() }]);

  const execute = async (input: string) => {
    if (!project) {
      push({ role: "error", text: "Add a project folder first. Every file and terminal tool is locked to it." });
      return;
    }
    const pid = project.id;
    const [head, ...rest] = input.split("\n");
    const args = head.trim().split(/\s+/).slice(1);

    if (input.startsWith("$")) {
      const res = await client.run(pid, input.slice(1).trim());
      const status = res.timed_out ? "timed out" : `exit ${res.exit_code}`;
      push({
        role: res.exit_code === 0 ? "result" : "error",
        tier: res.scan.tier,
        meta: `${status} · ${res.duration_ms} ms${res.truncated ? " · output truncated" : ""}`,
        text: tail(res.output.trimEnd()) || "(no output)",
        mono: true,
      });
    } else if (head.startsWith("/ls")) {
      const res = await client.list(pid, args[0] ?? ".");
      const rows = res.entries.map((e) => (e.type === "dir" ? `${e.name}/` : `${e.name.padEnd(36)} ${formatBytes(e.size)}`));
      push({ role: "result", tier: "green", meta: res.path, text: rows.join("\n") || "(empty folder)", mono: true });
    } else if (head.startsWith("/read")) {
      if (!args[0]) throw new EngineError("Usage: /read <path>", 400);
      const res = await client.read(pid, args.join(" "));
      onOpen(res);
      push({ role: "result", tier: res.tier as Tier, text: `Opened ${res.path} (${formatBytes(res.size)}) in the viewer.` });
    } else if (head.startsWith("/write")) {
      if (!args[0]) throw new EngineError("Usage: /write <path>, then the content on the next lines", 400);
      const res = await client.write(pid, args.join(" "), rest.join("\n"));
      push({ role: "result", tier: res.tier as Tier, text: `${res.created ? "Created" : "Saved"} ${res.path} (${formatBytes(res.bytes)}), written atomically.` });
    } else if (head.startsWith("/rm")) {
      if (args.length === 0) throw new EngineError("Usage: /rm <path> [more paths]", 400);
      const res = await client.remove(pid, args);
      push({
        role: "result",
        tier: "red",
        text: `Moved ${res.items.length} item${res.items.length === 1 ? "" : "s"} to quarantine. You can restore ${res.items.length === 1 ? "it" : "them"} from the Quarantine tab for 7 days.`,
      });
    } else if (head.startsWith("/help")) {
      push({ role: "info", text: HELP, mono: true });
    } else if (head.startsWith("/")) {
      push({ role: "error", text: `Unknown tool ${head.split(/\s+/)[0]}. Type /help for the list.` });
    } else {
      const task = await client.startTask(pid, input, { project_tag: tag.trim() || "Personal", council, maker_checker: review });
      push({ role: "task", taskId: task.id, text: "" });
    }
  };

  const submit = async () => {
    const input = draft.trim();
    if (!input || busy) return;
    setDraft("");
    push({ role: "user", text: input, mono: input.startsWith("$") || input.startsWith("/") });
    setBusy(true);
    try {
      await execute(input);
    } catch (e) {
      const denied = e instanceof EngineError && e.denied;
      push({ role: "error", tier: denied ? "red" : undefined, text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy(false);
    }
  };

  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !draft.startsWith("/write")) {
      e.preventDefault();
      void submit();
    } else if (e.key === "Enter" && e.ctrlKey) {
      e.preventDefault();
      void submit();
    }
  };

  return (
    <>
      <PaneHeader title="Thread" />
      <ProjectPicker />
      <div className="min-h-0 flex-1 space-y-2.5 overflow-y-auto p-3">
        {entries.map((e) => (
          <motion.div
            key={e.id}
            initial={{ opacity: 0, y: 4 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.15 }}
            className={cx(
              "rounded-xl px-3 py-2.5 text-[13px] leading-relaxed",
              e.role === "user" && "ml-6 bg-accent/12 ring-1 ring-accent/20",
              (e.role === "result" || e.role === "task") && "bg-card ring-1 ring-line",
              e.role === "error" && "bg-danger/8 text-danger ring-1 ring-danger/20",
              e.role === "info" && "text-muted",
            )}
          >
            {(e.tier || e.meta) && (
              <div className="mb-1.5 flex items-center gap-2">
                {e.tier && <TierBadge tier={e.tier} />}
                {e.meta && <span className="truncate font-mono text-[11px] text-faint">{e.meta}</span>}
              </div>
            )}
            {e.role === "task" && e.taskId ? (
              <TaskCard taskId={e.taskId} onOpenDiff={(path, diff) => (onOpenDiff ? onOpenDiff(path.replace(/\.diff$/, ""), diff) : onOpen({ path, content: diff, size: diff.length, truncated: false }))} />
            ) : (
              <div className={cx("selectable break-words whitespace-pre-wrap", e.mono && "font-mono text-[12px]")}>{e.text}</div>
            )}
          </motion.div>
        ))}
        {busy && (
          <div className="flex items-center gap-2 px-1 text-[12px] text-faint">
            <Sparkles className="size-3.5 animate-pulse text-accent" /> Working…
          </div>
        )}
        <div ref={bottom} />
      </div>
      <div className="border-t border-line p-3">
        <div className="mb-2 flex items-center gap-3 text-[11.5px] text-faint">
          <label className="flex items-center gap-1">
            Tag
            <input
              aria-label="Billing tag"
              className="h-6 w-24 rounded-md border border-line bg-raised px-1.5 text-[11.5px] text-fg outline-none focus:border-accent"
              value={tag}
              onChange={(e) => {
                setTag(e.target.value);
                localStorage.setItem("sutra.billing-tag", e.target.value);
              }}
            />
          </label>
          <label className="flex items-center gap-1">
            <input type="checkbox" checked={council} onChange={(e) => setCouncil(e.target.checked)} /> Council
          </label>
          <label className="flex items-center gap-1" title="Independent review by a model from another provider">
            <input
              type="checkbox"
              checked={review ?? false}
              ref={(el) => {
                if (el) el.indeterminate = review === null;
              }}
              onChange={(e) => setReview(e.target.checked)}
            />
            Review
          </label>
        </div>
        <div className="rounded-xl border border-line bg-raised focus-within:border-accent overflow-hidden">
          <textarea
            rows={draft.includes("\n") ? 5 : 2}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={onKey}
            placeholder="Add a dark mode toggle   ·   $ git status   ·   /help"
            className="block w-full resize-none bg-transparent px-3 pt-2.5 font-mono text-[12.5px] outline-none placeholder:text-faint"
          />
          <div className="flex items-center gap-2 px-2 pb-2">
            {preview ? (
              <span className="flex min-w-0 items-center gap-2">
                <TierBadge tier={preview.tier} />
                <span className="truncate text-[11.5px] text-faint">{preview.reason}</span>
              </span>
            ) : (
              <span className="text-[11.5px] text-faint">{draft.startsWith("/write") ? "Ctrl+Enter to save" : "Enter to send"}</span>
            )}
            <Button variant="primary" className="ml-auto size-7 px-0" disabled={!draft.trim() || busy} onClick={() => void submit()} aria-label="Send">
              <ArrowUp className="size-4" />
            </Button>
          </div>
        </div>
      </div>
    </>
  );
}
