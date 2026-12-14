import { Download, Gauge, Leaf, RefreshCw } from "lucide-react";
import { useState } from "react";

import type { BoardData } from "../../lib/hub";
import { BarChart } from "../Charts/BarChart";
import { Card, ErrorNote, PageShell, Stat, errorText, formatTokens, useLoad, useMoney } from "../Hub/shared";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";

const PERIODS = [7, 30, 90] as const;

function shortDay(day: string): string {
  const d = new Date(`${day}T00:00:00`);
  return Number.isNaN(d.getTime()) ? day : d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

/** Fills days with no calls so the daily chart has an honest time axis. */
function fillDays(rows: BoardData["daily"], days: number): BoardData["daily"] {
  const byDay = new Map(rows.map((r) => [r.day, r]));
  const out: BoardData["daily"] = [];
  const today = new Date();
  for (let i = days - 1; i >= 0; i--) {
    const d = new Date(today);
    d.setDate(today.getDate() - i);
    const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    out.push(byDay.get(key) ?? { day: key, cost_usd: 0, tokens: 0, calls: 0 });
  }
  return out;
}

export function TheBoard() {
  const { client } = useEngine();
  const money = useMoney();
  const [days, setDays] = useState<number>(30);
  const [grain, setGrain] = useState<"daily" | "weekly">("daily");
  const { data, error, loading, reload } = useLoad<BoardData>(() => client.board(days), [client, days]);
  const [exported, setExported] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const doExport = async () => {
    setActionError(null);
    try {
      const r = await client.exportTraces(days);
      setExported(`${r.tasks} task traces saved to ${r.file}${r.masked_values ? `, with ${r.masked_values} secret or ID values masked` : ""}.`);
    } catch (e) {
      setActionError(errorText(e));
    }
  };

  const spend =
    data == null
      ? []
      : grain === "daily"
        ? fillDays(data.daily, days).map((d) => ({ key: d.day, label: shortDay(d.day), value: d.cost_usd }))
        : data.weekly.map((w) => ({ key: w.week, label: w.week.replace(/^\d{4}-/, ""), value: w.cost_usd }));
  const fastest = Math.max(1, ...(data?.latency.map((l) => l.tokens_per_sec ?? 0) ?? [0]));

  return (
    <PageShell
      title="The Board"
      subtitle="Spend over time, how fast each model answers, and what local work saved."
      actions={
        <>
          <div className="flex rounded-lg bg-raised p-0.5 ring-1 ring-line" role="group" aria-label="Period">
            {PERIODS.map((p) => (
              <button
                key={p}
                type="button"
                aria-pressed={days === p}
                onClick={() => setDays(p)}
                className={cx("h-7 rounded-md px-2.5 text-[12px]", days === p ? "bg-card text-fg ring-1 ring-line" : "text-faint hover:text-fg")}
              >
                {p} days
              </button>
            ))}
          </div>
          <Button onClick={() => void doExport()}>
            <Download className="size-3.5" /> Export traces (JSONL)
          </Button>
          <Button variant="ghost" onClick={() => void reload()} aria-label="Refresh">
            <RefreshCw className={cx("size-3.5", loading && "animate-spin")} />
          </Button>
        </>
      }
    >
      <ErrorNote text={error ?? actionError} />
      {exported && <p className="rounded-lg bg-ok/10 px-3 py-2 text-[12.5px] text-ok">{exported}</p>}

      {data && (
        <>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <Stat label="Tasks" value={data.tasks.tasks} sub={`${data.tasks.completed ?? 0} done, ${data.tasks.failed ?? 0} failed`} />
            <Stat label="Task cost" value={money(data.tasks.cost_usd, 2)} />
            <Stat
              label="Saved by local work"
              value={data.savings.estimated_usd == null ? "–" : money(data.savings.estimated_usd, 2)}
              sub={data.savings.priced_as ? `estimate, priced as ${data.savings.priced_as}` : "add a paid worker to estimate"}
            />
            <Stat label="Local tokens" value={formatTokens(data.savings.input_tokens + data.savings.output_tokens)} sub={`${data.savings.calls} local calls`} />
          </div>

          <Card
            title={grain === "daily" ? "Daily spend" : "Weekly spend"}
            actions={
              <div className="flex rounded-md bg-raised p-0.5 ring-1 ring-line" role="group" aria-label="Grouping">
                {(["daily", "weekly"] as const).map((g) => (
                  <button
                    key={g}
                    type="button"
                    aria-pressed={grain === g}
                    onClick={() => setGrain(g)}
                    className={cx("h-6 rounded px-2 text-[11.5px] capitalize", grain === g ? "bg-card text-fg" : "text-faint hover:text-fg")}
                  >
                    {g}
                  </button>
                ))}
              </div>
            }
          >
            <div className="pt-8">
              <BarChart data={spend} valueLabel="Spend" format={(v) => money(v, v > 0 && v < 1 ? 3 : 2)} emptyText="No paid calls in this period." />
            </div>
          </Card>

          <div className="grid gap-3 md:grid-cols-2">
            <Card
              title={
                <span className="flex items-center gap-1.5">
                  <Gauge className="size-3.5" /> Speed by model
                </span>
              }
            >
              {data.latency.length === 0 ? (
                <p className="text-[12.5px] text-muted">Speeds appear after the first model calls.</p>
              ) : (
                <ul className="space-y-2.5">
                  {data.latency.map((l) => (
                    <li key={`${l.provider}-${l.model_name}`}>
                      <div className="flex justify-between gap-2 text-[12px]">
                        <span className="truncate" title={`${l.provider} · ${l.model_name}`}>
                          {l.model_name}
                        </span>
                        <span className="shrink-0 font-mono text-muted tabular-nums">
                          {l.tokens_per_sec == null ? "–" : `${l.tokens_per_sec.toFixed(1)} tok/s`} · {Math.round(l.avg_latency_ms)} ms
                        </span>
                      </div>
                      <div className="mt-1 h-1.5 rounded-full bg-raised">
                        <div className="h-full rounded-full bg-[var(--series-1)]" style={{ width: `${((l.tokens_per_sec ?? 0) / fastest) * 100}%` }} />
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </Card>
            <Card
              title={
                <span className="flex items-center gap-1.5">
                  <Leaf className="size-3.5" /> Reuse savings
                </span>
              }
            >
              <p className="text-[12.5px] leading-relaxed text-muted">
                The local Watchdog, OCR structuring and Vault answers ran {data.savings.calls} times on this PC, using{" "}
                {formatTokens(data.savings.input_tokens)} input and {formatTokens(data.savings.output_tokens)} output tokens.
                {data.savings.estimated_usd != null && (
                  <>
                    {" "}
                    Sent to {data.savings.priced_as}, that would have cost about <span className="font-mono text-fg">{money(data.savings.estimated_usd, 2)}</span>.
                  </>
                )}
              </p>
              <p className="mt-2 text-[11.5px] text-faint">
                Exports mask keys, ID numbers and long numbers before writing. Files go to the exports folder in Sutra's data folder.
              </p>
            </Card>
          </div>
        </>
      )}
    </PageShell>
  );
}
