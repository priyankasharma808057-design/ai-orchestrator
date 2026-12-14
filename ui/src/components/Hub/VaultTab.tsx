import { BookOpenText, FolderPlus, Loader2, RefreshCw, Search, Sparkles, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";

import type { RagAnswer, RagHit } from "../../lib/hub";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";
import { PathInput } from "./PathInput";
import { Card, ErrorNote, JobLine, Toggle, errorText, useJobs, useLoad } from "./shared";

function Passage({ h }: { h: RagHit }) {
  return (
    <li className="rounded-lg bg-canvas/40 px-3 py-2 ring-1 ring-line">
      <div className="flex items-center justify-between gap-2 text-[11.5px]">
        <span className="truncate font-medium" title={h.path}>
          {h.name}
          {h.page ? ` · page ${h.page}` : ""}
        </span>
        <span className="shrink-0 font-mono text-faint">{h.method}</span>
      </div>
      <p className="selectable mt-1 text-[12px] leading-relaxed text-muted">{h.snippet}</p>
    </li>
  );
}

export function VaultTab() {
  const { client, subscribe } = useEngine();
  const overview = useLoad(() => client.rag(), [client]);
  const { jobs, track } = useJobs(() => void overview.reload());
  const [path, setPath] = useState("");
  const [watch, setWatch] = useState(true);
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<RagHit[] | null>(null);
  const [answer, setAnswer] = useState<RagAnswer | null>(null);
  const [busy, setBusy] = useState<"search" | "ask" | null>(null);
  const [progress, setProgress] = useState<Record<number, { done: number; total: number; file?: string }>>({});
  const [error, setError] = useState<string | null>(null);

  useEffect(
    () =>
      subscribe((m) => {
        if (m.type === "rag.progress") setProgress((p) => ({ ...p, [m.source_id]: { done: m.done, total: m.total, file: m.file } }));
        if (m.type === "rag.indexed") {
          setProgress((p) => {
            const { [m.source_id]: _gone, ...rest } = p;
            return rest;
          });
          void overview.reload();
        }
      }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [subscribe],
  );

  const add = async () => {
    setError(null);
    try {
      const src = await client.addRagSource(path.trim(), true, watch);
      setPath("");
      track(await client.indexRagSource(src.id));
      void overview.reload();
    } catch (e) {
      setError(errorText(e));
    }
  };

  const search = async (mode: "search" | "ask") => {
    setBusy(mode);
    setError(null);
    try {
      if (mode === "search") {
        setAnswer(null);
        setHits(await client.ragSearch(query));
      } else {
        setHits(null);
        setAnswer(await client.ragAsk(query));
      }
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(null);
    }
  };

  const stats = overview.data?.stats;

  return (
    <div className="grid gap-4 lg:grid-cols-[1fr_1.2fr]">
      <div className="space-y-4">
        <Card title="Folders in the Vault">
          <p className="mb-3 text-[12px] text-muted">
            Indexed on this PC only. Scanned PDFs and images are read with OCR first. {stats ? `${stats.docs} documents, ${stats.chunks} passages.` : ""}
          </p>
          <div className="space-y-2">
            <PathInput label="Add a folder or file" value={path} onChange={setPath} folder />
            <div className="flex items-center justify-between">
              <Toggle label="Keep it up to date as files change" checked={watch} onChange={setWatch} />
              <Button variant="primary" disabled={!path.trim()} onClick={() => void add()}>
                <FolderPlus className="size-3.5" /> Add and index
              </Button>
            </div>
          </div>
          <ErrorNote text={error ?? overview.error} />
          <ul className="mt-3 divide-y divide-line">
            {overview.data?.sources.map((s) => {
              const p = progress[s.id];
              return (
                <li key={s.id} className="py-2.5">
                  <div className="flex items-center gap-2">
                    <BookOpenText className={cx("size-4 shrink-0", s.exists ? "text-faint" : "text-danger")} />
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-mono text-[11.5px]" title={s.path}>
                        {s.path}
                      </div>
                      <div className="text-[11px] text-faint">
                        {s.exists ? `${s.documents} documents · ${s.chunks} passages${s.watch ? " · watched" : ""}` : "folder is missing"}
                        {s.needs_review ? ` · ${s.needs_review} pages need a closer look` : ""}
                      </div>
                    </div>
                    <Button
                      variant="ghost"
                      className="h-7 px-2"
                      aria-label="Index again"
                      onClick={async () => track(await client.indexRagSource(s.id))}
                    >
                      <RefreshCw className={cx("size-3.5", p && "animate-spin")} />
                    </Button>
                    <Button
                      variant="ghost"
                      className="h-7 px-2 hover:text-danger"
                      aria-label="Remove from the Vault"
                      onClick={async () => {
                        await client.removeRagSource(s.id);
                        void overview.reload();
                      }}
                    >
                      <Trash2 className="size-3.5" />
                    </Button>
                  </div>
                  {p && (
                    <div className="mt-1.5">
                      <div className="h-1 rounded-full bg-raised">
                        <div className="h-full rounded-full bg-accent" style={{ width: `${(p.done / Math.max(1, p.total)) * 100}%` }} />
                      </div>
                      <div className="mt-0.5 truncate text-[10.5px] text-faint">
                        {p.done} of {p.total} {p.file ? `· ${p.file}` : ""}
                      </div>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
          {jobs.filter((j) => j.status === "failed").map((j) => (
            <JobLine key={j.id} job={j} />
          ))}
        </Card>
      </div>

      <Card title="Search and ask">
        <form
          className="flex gap-1.5"
          onSubmit={(e) => {
            e.preventDefault();
            if (query.trim()) void search("search");
          }}
        >
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="What did the lease say about the deposit?"
            aria-label="Vault question"
            className="h-8 min-w-0 flex-1 rounded-lg bg-canvas/60 px-2.5 text-[13px] ring-1 ring-line outline-none placeholder:text-faint focus:ring-accent/50"
          />
          <Button type="submit" disabled={!query.trim() || busy !== null}>
            {busy === "search" ? <Loader2 className="size-3.5 animate-spin" /> : <Search className="size-3.5" />} Search
          </Button>
          <Button variant="primary" disabled={!query.trim() || busy !== null} onClick={() => void search("ask")}>
            {busy === "ask" ? <Loader2 className="size-3.5 animate-spin" /> : <Sparkles className="size-3.5" />} Ask
          </Button>
        </form>
        <p className="mt-1.5 text-[11px] text-faint">Ask answers with the local model only, citing the passages. Nothing leaves this PC.</p>
        {answer && (
          <div className="mt-3 space-y-2">
            {answer.answer ? (
              <div className="selectable rounded-lg bg-accent/8 px-3 py-2.5 text-[13px] leading-relaxed whitespace-pre-wrap ring-1 ring-accent/20">{answer.answer}</div>
            ) : (
              <p className="text-[12.5px] text-muted">{answer.note}</p>
            )}
            <ul className="space-y-1.5">{answer.passages.map((h) => <Passage key={h.id} h={h} />)}</ul>
          </div>
        )}
        {hits && (
          <ul className="mt-3 space-y-1.5" data-testid="vault-hits">
            {hits.length === 0 ? <p className="text-[12.5px] text-muted">Nothing in the Vault matches.</p> : hits.map((h) => <Passage key={h.id} h={h} />)}
          </ul>
        )}
      </Card>
    </div>
  );
}
