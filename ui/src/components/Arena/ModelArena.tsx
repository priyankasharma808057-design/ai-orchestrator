import { Download, FlaskConical, Loader2, Play, ShieldCheck, Star } from "lucide-react";
import { useEffect, useState } from "react";

import type { ArenaResult, ArenaRun } from "../../lib/hub";
import type { WorkersState } from "../../lib/types";
import { Card, ErrorNote, PageShell, errorText, formatTokens, useLoad, useMoney } from "../Hub/shared";
import { useEngine } from "../Shell/EngineProvider";
import { Button, EmptyState, cx } from "../ui";

const LOCAL = { id: "local", label: "Local Qwen3-4B", model: "on this PC" };

function Stars({ value, onRate }: { value?: number; onRate: (n: number) => void }) {
  return (
    <div className="flex items-center gap-0.5" role="radiogroup" aria-label="Rate this answer">
      {[1, 2, 3, 4, 5].map((n) => (
        <button
          key={n}
          type="button"
          role="radio"
          aria-checked={value === n}
          aria-label={`${n} star${n > 1 ? "s" : ""}`}
          onClick={() => onRate(n)}
          className={cx("rounded p-0.5", (value ?? 0) >= n ? "text-accent" : "text-faint hover:text-muted")}
        >
          <Star className="size-3.5" fill={(value ?? 0) >= n ? "currentColor" : "none"} />
        </button>
      ))}
    </div>
  );
}

function ResultColumn({ r, fastest, cheapest, onRate }: { r: ArenaResult; fastest: boolean; cheapest: boolean; onRate: (n: number) => void }) {
  const money = useMoney();
  return (
    <div className="flex min-w-0 flex-1 flex-col rounded-xl bg-card ring-1 ring-line">
      <div className="border-b border-line px-3.5 py-2.5">
        <div className="flex items-center justify-between gap-2">
          <div className="truncate text-[13px] font-medium">{r.label}</div>
          {r.ok && <Stars value={r.score} onRate={onRate} />}
        </div>
        <div className="truncate font-mono text-[11px] text-faint">{r.model ?? r.slot}</div>
      </div>
      {r.ok ? (
        <>
          <div className="grid grid-cols-3 gap-2 border-b border-line px-3.5 py-2 text-[11.5px]">
            <div>
              <div className="text-faint">Latency</div>
              <div className={cx("font-mono tabular-nums", fastest && "text-ok")}>{r.latency_ms ?? 0} ms</div>
            </div>
            <div>
              <div className="text-faint">Tokens</div>
              <div className="font-mono tabular-nums">
                {formatTokens(r.input_tokens)} / {formatTokens(r.output_tokens)}
              </div>
            </div>
            <div>
              <div className="text-faint">Exact cost</div>
              <div className={cx("font-mono tabular-nums", cheapest && "text-ok")}>{money(r.cost_usd ?? 0, 5)}</div>
            </div>
          </div>
          {Boolean(r.masked_values) && (
            <div className="flex items-center gap-1.5 border-b border-line px-3.5 py-1.5 text-[11px] text-muted">
              <ShieldCheck className="size-3.5 text-ok" /> {r.masked_values} secret or ID values were masked before sending
            </div>
          )}
          <pre className="selectable min-h-40 flex-1 overflow-auto px-3.5 py-3 font-sans text-[12.5px] leading-relaxed whitespace-pre-wrap">{r.text}</pre>
        </>
      ) : (
        <p className="px-3.5 py-4 text-[12.5px] text-danger">{r.error}</p>
      )}
    </div>
  );
}

export function ModelArena() {
  const { client } = useEngine();
  const workers = useLoad<WorkersState>(() => client.workers(), [client]);
  const runs = useLoad<ArenaRun[]>(() => client.arenaRuns(), [client]);
  const [picked, setPicked] = useState<string[]>([]);
  const [prompt, setPrompt] = useState("");
  const [system, setSystem] = useState("");
  const [run, setRun] = useState<ArenaRun | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const options = [LOCAL, ...(workers.data?.slots.filter((s) => s.enabled).map((s) => ({ id: s.id, label: s.label, model: s.model })) ?? [])];

  useEffect(() => {
    if (picked.length === 0 && options.length >= 2) setPicked(options.slice(0, Math.min(3, options.length)).map((o) => o.id));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workers.data]);

  const toggle = (id: string) =>
    setPicked((p) => (p.includes(id) ? p.filter((x) => x !== id) : p.length >= 3 ? p : [...p, id]));

  const go = async () => {
    setBusy(true);
    setError(null);
    try {
      const r = await client.arena(prompt, picked, system.trim() || undefined);
      setRun(r);
      void runs.reload();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const rate = async (slot: string, score: number) => {
    if (!run) return;
    setRun({ ...run, results: run.results.map((r) => (r.slot === slot ? { ...r, score } : r)) });
    try {
      await client.rateArena(run.id, slot, score);
    } catch (e) {
      setError(errorText(e));
    }
  };

  const ok = run?.results.filter((r) => r.ok) ?? [];
  const minLatency = Math.min(...ok.map((r) => r.latency_ms ?? Infinity));
  const minCost = Math.min(...ok.map((r) => r.cost_usd ?? Infinity));

  return (
    <PageShell
      title="Model Arena"
      subtitle="Ask two or three models the same thing and compare quality, speed and exact cost."
      actions={
        <Button
          onClick={async () => {
            try {
              const r = await client.exportArena();
              setNote(`${r.runs} runs with your ratings saved to ${r.file}.`);
            } catch (e) {
              setError(errorText(e));
            }
          }}
        >
          <Download className="size-3.5" /> Export ratings (JSONL)
        </Button>
      }
    >
      <ErrorNote text={error ?? workers.error} />
      {note && <p className="rounded-lg bg-ok/10 px-3 py-2 text-[12.5px] text-ok">{note}</p>}

      <Card>
        <div className="mb-3 flex flex-wrap gap-1.5" role="group" aria-label="Models to compare">
          {options.map((o) => (
            <button
              key={o.id}
              type="button"
              aria-pressed={picked.includes(o.id)}
              onClick={() => toggle(o.id)}
              className={cx(
                "rounded-lg px-2.5 py-1.5 text-left text-[12px] ring-1",
                picked.includes(o.id) ? "bg-accent/12 text-fg ring-accent/40" : "text-muted ring-line hover:text-fg",
              )}
            >
              <div className="font-medium">{o.label}</div>
              <div className="font-mono text-[10.5px] text-faint">{o.model}</div>
            </button>
          ))}
        </div>
        <textarea
          value={system}
          onChange={(e) => setSystem(e.target.value)}
          rows={1}
          placeholder="Optional system prompt"
          aria-label="System prompt"
          className="mb-2 w-full resize-y rounded-lg bg-canvas/60 px-3 py-2 text-[12.5px] ring-1 ring-line outline-none placeholder:text-faint focus:ring-accent/50"
        />
        <textarea
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          rows={4}
          placeholder="The prompt every model gets"
          aria-label="Prompt"
          className="w-full resize-y rounded-lg bg-canvas/60 px-3 py-2 text-[13px] ring-1 ring-line outline-none placeholder:text-faint focus:ring-accent/50"
        />
        <div className="mt-2 flex items-center justify-between gap-3">
          <p className="text-[11.5px] text-faint">Secrets and ID numbers are masked before a cloud model sees the prompt. Paid models cost money per run.</p>
          <Button variant="primary" disabled={busy || picked.length < 2 || !prompt.trim()} onClick={() => void go()}>
            {busy ? <Loader2 className="size-3.5 animate-spin" /> : <Play className="size-3.5" />}
            Compare {picked.length}
          </Button>
        </div>
      </Card>

      {run ? (
        <div className="flex gap-3" data-testid="arena-results">
          {run.results.map((r) => (
            <ResultColumn
              key={r.slot}
              r={r}
              fastest={ok.length > 1 && r.latency_ms === minLatency}
              cheapest={ok.length > 1 && r.cost_usd === minCost}
              onRate={(n) => void rate(r.slot, n)}
            />
          ))}
        </div>
      ) : (
        <div className="rounded-xl ring-1 ring-line">
          <EmptyState icon={<FlaskConical className="size-5" />} title="No comparison yet" body="Pick the models above, write a prompt and press Compare." />
        </div>
      )}

      {runs.data && runs.data.length > 0 && (
        <Card title="Earlier runs">
          <ul className="divide-y divide-line">
            {runs.data.slice(0, 10).map((r) => (
              <li key={r.id}>
                <button type="button" onClick={() => setRun(r)} className="flex w-full items-center gap-3 py-2 text-left text-[12.5px] hover:text-fg">
                  <span className="min-w-0 flex-1 truncate text-muted">{r.prompt}</span>
                  <span className="shrink-0 font-mono text-[11px] text-faint">{r.results.map((x) => x.label).join(" · ")}</span>
                </button>
              </li>
            ))}
          </ul>
        </Card>
      )}
    </PageShell>
  );
}
