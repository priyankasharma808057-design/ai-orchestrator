import { KeyRound, PauseCircle, PlayCircle, RefreshCw, Tag, Wallet } from "lucide-react";
import { useState } from "react";

import type { DashboardData, OpenRouterBalance } from "../../lib/hub";
import type { Budgets, Slot } from "../../lib/types";
import { Card, ErrorNote, PageShell, Stat, errorText, formatTokens, useLoad, useMoney } from "../Hub/shared";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";

const PERIODS = [7, 30, 90] as const;

function slotFields(s: Slot): Slot {
  const { id, label, provider, model, base_url, key_names, tier, budget_usd, enabled } = s;
  return { id, label, provider, model, base_url, key_names, tier, budget_usd, enabled };
}

/** A budget cap: slider plus exact number. Empty means no cap. */
function CapControl({ label, value, spent, onSave }: { label: string; value: number | null; spent: number; onSave: (v: number | null) => Promise<void> }) {
  const money = useMoney();
  const [draft, setDraft] = useState<string>(value == null ? "" : String(value));
  const [saving, setSaving] = useState(false);
  const cap = draft === "" ? null : Math.max(0, Number(draft));
  const sliderMax = Math.max(50, Math.ceil(((value ?? 0) * 2) / 10) * 10, Math.ceil(spent * 1.5));
  const used = cap ? Math.min(1, spent / cap) : 0;
  const changed = (cap ?? null) !== (value ?? null);

  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between text-[12px]">
        <span className="text-muted">{label}</span>
        <span className="font-mono text-faint tabular-nums">
          {money(spent)} of {cap == null ? "no cap" : money(cap, 2)}
        </span>
      </div>
      {cap != null && (
        <div className="h-1.5 overflow-hidden rounded-full bg-raised" aria-hidden>
          <div className={cx("h-full rounded-full", used >= 1 ? "bg-danger" : used > 0.8 ? "bg-warn" : "bg-accent")} style={{ width: `${used * 100}%` }} />
        </div>
      )}
      <div className="flex items-center gap-2">
        <input
          type="range"
          min={0}
          max={sliderMax}
          step={1}
          value={cap ?? 0}
          aria-label={`${label} cap in US dollars`}
          onChange={(e) => setDraft(e.target.value)}
          className="min-w-0 flex-1 accent-[var(--color-accent)]"
        />
        <input
          type="number"
          min={0}
          step="0.5"
          value={draft}
          placeholder="No cap"
          aria-label={`${label} cap exact`}
          onChange={(e) => setDraft(e.target.value)}
          className="h-7 w-20 rounded-md bg-canvas/60 px-2 text-right font-mono text-[12px] ring-1 ring-line outline-none focus:ring-accent/50"
        />
        <span className="text-[11px] text-faint">USD</span>
        {changed && (
          <Button
            className="h-7 px-2 text-[12px]"
            disabled={saving}
            onClick={async () => {
              setSaving(true);
              try {
                await onSave(cap);
              } finally {
                setSaving(false);
              }
            }}
          >
            Save
          </Button>
        )}
      </div>
    </div>
  );
}

export function Dashboard() {
  const { client } = useEngine();
  const money = useMoney();
  const [days, setDays] = useState<number>(30);
  const { data, error, reload, loading } = useLoad<DashboardData>(() => client.dashboard(days), [client, days]);
  const [balances, setBalances] = useState<OpenRouterBalance[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const budgets: Budgets = { total_usd: data?.budgets.total_usd ?? null, paused: Boolean(data?.budgets.paused), tags: data?.budgets.tags ?? {} };
  const totalSpent = data ? data.slots.reduce((s, x) => s + (x.spent_usd ?? 0), 0) : 0;

  const saveBudgets = async (b: Budgets) => {
    setActionError(null);
    try {
      await client.saveBudgets(b);
      await reload();
    } catch (e) {
      setActionError(errorText(e));
    }
  };

  const saveSlotCap = async (id: string, cap: number | null) => {
    if (!data) return;
    setActionError(null);
    try {
      await client.saveWorkers(data.slots.map((s) => ({ ...slotFields(s), budget_usd: s.id === id ? cap : s.budget_usd })));
      await reload();
    } catch (e) {
      setActionError(errorText(e));
    }
  };

  const checkBalances = async () => {
    setBusy(true);
    try {
      setBalances(await client.openRouter());
    } catch (e) {
      setActionError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <PageShell
      title="Token Dashboard"
      subtitle="Every key's tokens and cost, live OpenRouter credit, and the caps that pause spending."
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
          <Button variant="ghost" onClick={() => void reload()} aria-label="Refresh">
            <RefreshCw className={cx("size-3.5", loading && "animate-spin")} />
          </Button>
        </>
      }
    >
      <ErrorNote text={error ?? actionError} />

      {budgets.paused && (
        <div className="flex items-center gap-3 rounded-xl bg-warn/10 px-4 py-3 text-[13px] ring-1 ring-warn/30">
          <PauseCircle className="size-5 text-warn" />
          <div className="flex-1">
            <div className="font-medium text-fg">Cloud spending is paused</div>
            <div className="text-muted">Workers and guides stop before their next paid call. Local work carries on.</div>
          </div>
          <Button variant="primary" onClick={() => void saveBudgets({ ...budgets, paused: false })}>
            <PlayCircle className="size-4" /> Resume spending
          </Button>
        </div>
      )}

      {data && (
        <>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <Stat label={`Spent, ${days} days`} value={money(data.totals.cost_usd, 2)} sub={`${data.totals.calls} calls`} />
            <Stat label="Today" value={money(data.today_usd, 2)} />
            <Stat label="Input tokens" value={formatTokens(data.totals.input_tokens)} />
            <Stat label="Output tokens" value={formatTokens(data.totals.output_tokens)} />
          </div>

          <Card
            title={
              <span className="flex items-center gap-1.5">
                <Wallet className="size-3.5" /> Spending caps
              </span>
            }
            actions={
              <Button
                variant={budgets.paused ? "subtle" : "danger"}
                className="h-7 px-2.5 text-[12px]"
                onClick={() => void saveBudgets({ ...budgets, paused: !budgets.paused })}
              >
                {budgets.paused ? <PlayCircle className="size-3.5" /> : <PauseCircle className="size-3.5" />}
                {budgets.paused ? "Resume" : "Pause all spending"}
              </Button>
            }
          >
            <p className="mb-3 text-[12px] text-muted">
              When a cap is reached Sutra pauses the task and asks before spending more. The kill switch stops every paid call at once.
            </p>
            <CapControl label="All workers and guides" value={budgets.total_usd} spent={totalSpent} onSave={(v) => saveBudgets({ ...budgets, total_usd: v })} />
          </Card>

          <div className="grid gap-3 md:grid-cols-2">
            {data.slots.map((s) => {
              const balance = balances?.filter((b) => b.slot === s.id) ?? [];
              return (
                <Card
                  key={s.id}
                  title={
                    <span className="flex items-center gap-2 normal-case">
                      <span className="text-fg">{s.label}</span>
                      <span className="font-mono text-[11px] font-normal tracking-normal text-faint">{s.model}</span>
                    </span>
                  }
                  actions={<span className={cx("text-[11px]", s.enabled ? "text-ok" : "text-faint")}>{s.enabled ? "on" : "off"}</span>}
                >
                  <div className="mb-3 grid grid-cols-3 gap-2 text-[12px]">
                    <div>
                      <div className="text-faint">Input</div>
                      <div className="font-mono tabular-nums">{formatTokens(s.period.input_tokens)}</div>
                    </div>
                    <div>
                      <div className="text-faint">Output</div>
                      <div className="font-mono tabular-nums">{formatTokens(s.period.output_tokens)}</div>
                    </div>
                    <div>
                      <div className="text-faint">Cost</div>
                      <div className="font-mono tabular-nums">{money(s.period.cost_usd)}</div>
                    </div>
                  </div>
                  <div className="mb-3 flex flex-wrap gap-1.5">
                    {s.keys.map((k) => (
                      <span
                        key={k.name}
                        title={k.rejected ?? (k.cooling_for > 0 ? `cooling for ${Math.round(k.cooling_for)}s` : k.stored ? "ready" : "not stored")}
                        className={cx(
                          "inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 font-mono text-[10.5px] ring-1 ring-inset",
                          k.rejected ? "text-danger ring-danger/30" : k.cooling_for > 0 ? "text-warn ring-warn/30" : k.stored ? "text-muted ring-line" : "text-faint ring-line",
                        )}
                      >
                        <KeyRound className="size-3" />
                        {k.name}
                      </span>
                    ))}
                    {s.keys.length === 0 && <span className="text-[11.5px] text-faint">No API key needed</span>}
                  </div>
                  {balance.map((b) => (
                    <div key={b.key} className="mb-2 text-[12px] text-muted">
                      OpenRouter credit on {b.key}:{" "}
                      {b.error ? <span className="text-danger">unavailable</span> : <span className="font-mono text-fg">{money(b.remaining_usd ?? 0, 2)} left</span>}
                    </div>
                  ))}
                  <CapControl label="Cap for this slot" value={s.budget_usd} spent={s.spent_usd} onSave={(v) => saveSlotCap(s.id, v)} />
                </Card>
              );
            })}
          </div>

          <div className="grid gap-3 md:grid-cols-2">
            <Card
              title="OpenRouter credit"
              actions={
                <Button className="h-7 px-2 text-[12px]" onClick={() => void checkBalances()} disabled={busy}>
                  <RefreshCw className={cx("size-3.5", busy && "animate-spin")} /> Check now
                </Button>
              }
            >
              {balances === null ? (
                <p className="text-[12.5px] text-muted">Checks each OpenRouter key's remaining credit with OpenRouter. Nothing else is sent.</p>
              ) : balances.length === 0 ? (
                <p className="text-[12.5px] text-muted">No OpenRouter keys are set up.</p>
              ) : (
                <ul className="space-y-1 text-[12.5px]">
                  {balances.map((b) => (
                    <li key={`${b.slot}-${b.key}`} className="flex justify-between">
                      <span className="font-mono text-muted">{b.key}</span>
                      {b.error ? <span className="text-danger">unavailable</span> : <span className="font-mono">{money(b.remaining_usd ?? 0, 2)} of {money(b.total_usd ?? 0, 2)}</span>}
                    </li>
                  ))}
                </ul>
              )}
            </Card>

            <Card
              title={
                <span className="flex items-center gap-1.5">
                  <Tag className="size-3.5" /> Billing tags
                </span>
              }
            >
              {data.by_tag.length === 0 ? (
                <p className="text-[12.5px] text-muted">Tag a task with a project or client name and its cost is totalled here for invoicing.</p>
              ) : (
                <table className="w-full text-[12.5px]">
                  <thead>
                    <tr className="text-left text-[11px] text-faint">
                      <th className="pb-1 font-medium">Tag</th>
                      <th className="pb-1 text-right font-medium">Tasks</th>
                      <th className="pb-1 text-right font-medium">Tokens</th>
                      <th className="pb-1 text-right font-medium">Cost</th>
                      <th className="pb-1 text-right font-medium">Cap</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-line">
                    {data.by_tag.map((t) => (
                      <tr key={t.tag}>
                        <td className="py-1.5">{t.tag}</td>
                        <td className="py-1.5 text-right font-mono tabular-nums">{t.tasks}</td>
                        <td className="py-1.5 text-right font-mono tabular-nums">{formatTokens(t.tokens)}</td>
                        <td className="py-1.5 text-right font-mono tabular-nums">{money(t.cost_usd)}</td>
                        <td className="py-1.5 text-right">
                          <input
                            type="number"
                            min={0}
                            step="1"
                            aria-label={`Cap for ${t.tag}`}
                            defaultValue={budgets.tags[t.tag] ?? ""}
                            placeholder="–"
                            onBlur={(e) => {
                              const v = e.target.value === "" ? undefined : Number(e.target.value);
                              if (v === budgets.tags[t.tag]) return;
                              const tags = { ...budgets.tags };
                              if (v === undefined) delete tags[t.tag];
                              else tags[t.tag] = v;
                              void saveBudgets({ ...budgets, tags });
                            }}
                            className="h-6 w-16 rounded bg-canvas/60 px-1.5 text-right font-mono text-[11.5px] ring-1 ring-line outline-none focus:ring-accent/50"
                          />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Card>
          </div>
        </>
      )}
    </PageShell>
  );
}
