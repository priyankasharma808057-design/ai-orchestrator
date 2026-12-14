import { ExternalLink, MonitorPlay, RotateCw } from "lucide-react";
import { useState, type FormEvent } from "react";

import { Button, EmptyState } from "../ui";

const KEY = "sutra.preview-url";

/** Only sites running on this PC can be previewed. */
export function localUrl(raw: string): string | null {
  const text = raw.trim();
  if (!text) return null;
  try {
    const url = new URL(/^https?:\/\//i.test(text) ? text : `http://${text}`);
    if (url.protocol !== "http:" && url.protocol !== "https:") return null;
    if (!["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)) return null;
    return url.toString();
  } catch {
    return null;
  }
}

/** Live, interactive preview of the project's dev server in a sandboxed frame. */
export function PreviewPane() {
  const [draft, setDraft] = useState(() => localStorage.getItem(KEY) ?? "http://localhost:5173");
  const [url, setUrl] = useState<string | null>(() => localUrl(localStorage.getItem(KEY) ?? ""));
  const [version, setVersion] = useState(0);
  const [error, setError] = useState<string | null>(null);

  const open = (e?: FormEvent) => {
    e?.preventDefault();
    const next = localUrl(draft);
    if (!next) {
      setError("The preview shows sites running on this PC, like http://localhost:3000.");
      return;
    }
    setError(null);
    localStorage.setItem(KEY, next);
    setUrl(next);
    setVersion((v) => v + 1);
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <form onSubmit={open} className="flex shrink-0 items-center gap-1.5 border-b border-line px-2 py-1.5">
        <input
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          aria-label="Preview address"
          className="h-7 min-w-0 flex-1 rounded-md bg-canvas/60 px-2 font-mono text-[12px] ring-1 ring-line outline-none focus:ring-accent/50"
        />
        <Button type="submit" className="h-7 px-2 text-[12px]">
          Open
        </Button>
        <Button variant="ghost" className="h-7 px-2" aria-label="Reload preview" disabled={!url} onClick={() => setVersion((v) => v + 1)}>
          <RotateCw className="size-3.5" />
        </Button>
        {url && (
          <a href={url} target="_blank" rel="noreferrer" aria-label="Open in your browser" className="grid size-7 place-items-center rounded-lg text-muted hover:bg-raised hover:text-fg">
            <ExternalLink className="size-3.5" />
          </a>
        )}
      </form>
      {error && <p className="bg-danger/10 px-3 py-1.5 text-[12px] text-danger">{error}</p>}
      {url ? (
        <iframe
          key={version}
          title="Live preview"
          src={url}
          sandbox="allow-scripts allow-forms allow-same-origin allow-popups allow-modals"
          className="min-h-0 w-full flex-1 bg-white"
        />
      ) : (
        <EmptyState
          icon={<MonitorPlay className="size-5" />}
          title="Live website preview"
          body="Start your project's dev server in a terminal, for example npm run dev, then open its local address here. You can click and type in it like a browser."
        />
      )}
    </div>
  );
}
