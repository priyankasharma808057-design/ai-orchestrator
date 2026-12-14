import { KeyRound, Loader2, Plus, Power, RefreshCw, Trash2, Wrench } from "lucide-react";
import { useCallback, useEffect, useState, type ReactNode } from "react";

import type { Budgets, ProviderInfo, Settings, Slot, SlotStatus, SlotTier, WorkersState } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";

const TIERS: { id: SlotTier; label: string; hint: string }[] = [
  { id: "frontier", label: "Frontier", hint: "architecture, security, multi-file refactors" },
  { id: "fast", label: "Fast", hint: "UI edits, boilerplate, file operations" },
  { id: "local", label: "Local", hint: "free, on this PC (Ollama)" },
];

export const inputCls =
  "h-8 w-full rounded-lg border border-line bg-raised px-2 text-[13px] outline-none focus:border-accent disabled:opacity-50";

export function Section({ title, body, children }: { title: string; body?: ReactNode; children: ReactNode }) {
  return (
    <section className="rounded-xl border border-line bg-card">
      <div className="border-b border-line px-4 py-3">
        <h2 className="text-[13.5px] font-semibold">{title}</h2>
        {body && <p className="mt-0.5 text-[12px] text-muted">{body}</p>}
      </div>
      <div className="space-y-3 p-4">{children}</div>
    </section>
  );
}

export function Field({ label, children, hint }: { label: string; children: ReactNode; hint?: string }) {
  return (
    <label className="block">
      <span className="text-[11.5px] font-medium text-muted">{label}</span>
      <div className="mt-1">{children}</div>
      {hint && <span className="mt-0.5 block text-[11px] text-faint">{hint}</span>}
    </label>
  );
}

export function Toggle({ checked, onChange, label }: { checked: boolean; onChange: (v: boolean) => void; label: string }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      onClick={() => onChange(!checked)}
      className={cx("relative h-5 w-9 rounded-full transition-colors", checked ? "bg-accent" : "bg-line-strong")}
    >
      <span className={cx("absolute top-0.5 size-4 rounded-full bg-white transition-all", checked ? "left-[18px]" : "left-0.5")} />
    </button>
  );
}

/** A secret name derived from the slot: OPENAI_KEY_1, OPENAI_KEY_2, ... */
export function nextKeyName(provider: string, taken: string[]): string {
  const base = `${provider.toUpperCase().replace(/[^A-Z0-9]/g, "_")}_KEY`;
  let i = 1;
  while (taken.includes(`${base}_${i}`)) i++;
  return `${base}_${i}`;
}

function SlotEditor({
  providers,
  vaultNames,
  onSave,
  onCancel,
  initial,
}: {
  providers: ProviderInfo;
  vaultNames: string[];
  onSave: (slot: Partial<Slot>, newKeys: Record<string, string>) => Promise<void>;
  onCancel: () => void;
  initial?: SlotStatus;
}) {
  const [slot, setSlot] = useState<Partial<Slot>>(
    initial ?? { provider: "openai", model: "", tier: "fast", key_names: [], enabled: true },
  );
  const [keyValue, setKeyValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [models, setModels] = useState<string[]>([]);
  const spec = providers[slot.provider ?? "openai"];

  useEffect(() => {
    if (slot.provider !== "ollama") return;
    // Detect locally installed Ollama models (best effort; Ollama is optional).
    fetch(`${(slot.base_url || "http://127.0.0.1:11434/v1").replace(/\/v1\/?$/, "")}/api/tags`)
      .then((r) => r.json())
      .then((d: { models?: { name: string }[] }) => setModels((d.models ?? []).map((m) => m.name)))
      .catch(() => setModels([]));
  }, [slot.provider, slot.base_url]);

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      const keys: Record<string, string> = {};
      let names = slot.key_names ?? [];
      if (keyValue.trim()) {
        const name = nextKeyName(slot.provider ?? "key", [...vaultNames, ...names]);
        keys[name] = keyValue.trim();
        names = [...names, name];
      }
      await onSave({ ...slot, key_names: names }, keys);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-3 rounded-lg border border-accent/30 bg-raised/40 p-3">
      <div className="grid grid-cols-2 gap-3">
        <Field label="Provider">
          <select
            className={inputCls}
            value={slot.provider}
            onChange={(e) =>
              setSlot((s) => ({ ...s, provider: e.target.value, tier: e.target.value === "ollama" ? "local" : s.tier }))
            }
          >
            {Object.entries(providers).map(([id, p]) => (
              <option key={id} value={id}>
                {p.label}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Model">
          <input
            className={inputCls}
            list="model-suggestions"
            value={slot.model ?? ""}
            placeholder={slot.provider === "anthropic" ? "claude-…" : slot.provider === "ollama" ? "qwen2.5-coder:7b" : "model name"}
            onChange={(e) => setSlot((s) => ({ ...s, model: e.target.value }))}
          />
          <datalist id="model-suggestions">
            {models.map((m) => (
              <option key={m} value={m} />
            ))}
          </datalist>
        </Field>
        <Field label="Label">
          <input className={inputCls} value={slot.label ?? ""} placeholder="shown in plans" onChange={(e) => setSlot((s) => ({ ...s, label: e.target.value }))} />
        </Field>
        <Field label="Tier" hint={TIERS.find((t) => t.id === slot.tier)?.hint}>
          <select className={inputCls} value={slot.tier} onChange={(e) => setSlot((s) => ({ ...s, tier: e.target.value as SlotTier }))}>
            {TIERS.map((t) => (
              <option key={t.id} value={t.id}>
                {t.label}
              </option>
            ))}
          </select>
        </Field>
        {(slot.provider === "custom" || slot.provider === "ollama") && (
          <Field label="Base URL">
            <input
              className={inputCls}
              value={slot.base_url ?? ""}
              placeholder={spec?.base_url || "http://127.0.0.1:8000/v1"}
              onChange={(e) => setSlot((s) => ({ ...s, base_url: e.target.value || null }))}
            />
          </Field>
        )}
        <Field label="Spending cap (USD)" hint="leave blank for no cap">
          <input
            className={inputCls}
            type="number"
            min={0}
            step="0.5"
            value={slot.budget_usd ?? ""}
            onChange={(e) => setSlot((s) => ({ ...s, budget_usd: e.target.value === "" ? null : Number(e.target.value) }))}
          />
        </Field>
      </div>
      {spec?.needs_key !== false && (
        <Field
          label={slot.key_names?.length ? `Add another API key (${slot.key_names.length} stored)` : "API key"}
          hint="Stored encrypted on this PC. Several keys rotate automatically when one hits a rate limit."
        >
          <input
            className={cx(inputCls, "font-mono")}
            type="password"
            autoComplete="off"
            value={keyValue}
            onChange={(e) => setKeyValue(e.target.value)}
          />
        </Field>
      )}
      {error && <div className="text-[12px] text-danger">{error}</div>}
      <div className="flex gap-2">
        <Button variant="primary" disabled={busy || !slot.model?.trim()} onClick={save}>
          {busy && <Loader2 className="size-4 animate-spin" />} Save worker
        </Button>
        <Button variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
        {initial && <span className="ml-auto self-center font-mono text-[11px] text-faint">{initial.id}</span>}
      </div>
    </div>
  );
}

function WorkersSection({ state, reload }: { state: WorkersState; reload: () => Promise<void> }) {
  const { client } = useEngine();
  const [providers, setProviders] = useState<ProviderInfo>({});
  const [vaultNames, setVaultNames] = useState<string[]>([]);
  const [editing, setEditing] = useState<string | "new" | null>(null);
  const [tests, setTests] = useState<Record<string, string>>({});

  useEffect(() => {
    client.providers().then(setProviders).catch(() => {});
    client.vault().then((v) => setVaultNames(v.names)).catch(() => {});
  }, [client]);

  const strip = (s: SlotStatus): Partial<Slot> => {
    const { keys: _k, spent_usd: _s, ...rest } = s;
    return rest;
  };

  const save = async (slot: Partial<Slot>, newKeys: Record<string, string>) => {
    for (const [name, value] of Object.entries(newKeys)) await client.setSecret(name, value);
    const others = state.slots.filter((s) => s.id !== slot.id).map(strip);
    await client.saveWorkers(editing === "new" ? [...others, slot] : state.slots.map((s) => (s.id === slot.id ? slot : strip(s))));
    setEditing(null);
    setVaultNames((await client.vault()).names);
    await reload();
  };

  const remove = async (id: string) => {
    await client.saveWorkers(state.slots.filter((s) => s.id !== id).map(strip));
    await reload();
  };

  const toggle = async (id: string, enabled: boolean) => {
    await client.saveWorkers(state.slots.map((s) => ({ ...strip(s), enabled: s.id === id ? enabled : s.enabled })));
    await reload();
  };

  const test = async (id: string) => {
    setTests((t) => ({ ...t, [id]: "testing…" }));
    const r = await client.testSlot(id).catch((e: Error) => ({ ok: false, error: e.message, reply: undefined, latency_ms: undefined }));
    setTests((t) => ({ ...t, [id]: r.ok ? `ok · ${r.latency_ms} ms · "${r.reply}"` : `failed: ${r.error}` }));
  };

  return (
    <Section title="Worker models" body="Every model the Guide can hand work to. Frontier for hard work, Fast for routine edits, Local for free.">
      {state.slots.length === 0 && editing === null && (
        <div className="rounded-lg border border-dashed border-line px-3 py-4 text-center text-[12.5px] text-muted">
          No workers yet. Add at least one, then pick it as the Primary Guide below.
        </div>
      )}
      <ul className="space-y-2">
        {state.slots.map((s) =>
          editing === s.id ? (
            <li key={s.id}>
              <SlotEditor providers={providers} vaultNames={vaultNames} initial={s} onSave={save} onCancel={() => setEditing(null)} />
            </li>
          ) : (
            <li key={s.id} className="flex items-center gap-3 rounded-lg border border-line px-3 py-2" data-testid={`slot-${s.id}`}>
              <Toggle checked={s.enabled} label={`Turn ${s.label} on or off`} onChange={(v) => toggle(s.id, v)} />
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2 text-[13px] font-medium">
                  {s.label}
                  <span className="rounded bg-raised px-1.5 py-px text-[10.5px] text-faint uppercase">{s.tier}</span>
                </div>
                <div className="truncate font-mono text-[11px] text-faint">
                  {s.provider} · {s.model} · ${s.spent_usd.toFixed(4)}
                  {s.budget_usd !== null ? ` of $${s.budget_usd}` : ""}
                  {s.keys.map((k) => (
                    <span key={k.name} className={cx("ml-2", !k.stored || k.rejected ? "text-danger" : k.cooling_for ? "text-warn" : "")}>
                      <KeyRound className="inline size-3" /> {k.name}
                      {!k.stored ? " (missing)" : k.rejected ? " (rejected)" : k.cooling_for ? ` (${k.cooling_for}s)` : ""}
                    </span>
                  ))}
                </div>
                {tests[s.id] && <div className="mt-0.5 text-[11.5px] text-muted">{tests[s.id]}</div>}
              </div>
              <Button variant="ghost" onClick={() => test(s.id)}>
                Test
              </Button>
              <Button variant="ghost" onClick={() => setEditing(s.id)}>
                Edit
              </Button>
              <Button variant="ghost" aria-label={`Remove ${s.label}`} onClick={() => remove(s.id)}>
                <Trash2 className="size-4" />
              </Button>
            </li>
          ),
        )}
      </ul>
      {editing === "new" ? (
        <SlotEditor providers={providers} vaultNames={vaultNames} onSave={save} onCancel={() => setEditing(null)} />
      ) : (
        <Button onClick={() => setEditing("new")}>
          <Plus className="size-4" /> Add worker
        </Button>
      )}
    </Section>
  );
}

function GuidesSection({ state, reload }: { state: WorkersState; reload: () => Promise<void> }) {
  const { client, settings, setSettings } = useEngine();
  const [error, setError] = useState<string | null>(null);
  const set = async (primary: string | null, secondary: string | null) => {
    setError(null);
    try {
      await client.saveGuides(primary, secondary);
      await reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };
  const options = state.slots.filter((s) => s.enabled);
  return (
    <Section
      title="Guiding AI"
      body="The Primary Guide plans each task and assigns workers. The Secondary Guide takes over if the Primary fails, and handles stuck steps."
    >
      <div className="grid grid-cols-2 gap-3">
        <Field label="Primary Guide">
          <select className={inputCls} value={state.guides.primary ?? ""} onChange={(e) => set(e.target.value || null, state.guides.secondary)}>
            <option value="">Not set</option>
            {options.map((s) => (
              <option key={s.id} value={s.id}>
                {s.label}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Secondary Guide (optional)">
          <select className={inputCls} value={state.guides.secondary ?? ""} onChange={(e) => set(state.guides.primary, e.target.value || null)}>
            <option value="">None</option>
            {options.map((s) => (
              <option key={s.id} value={s.id}>
                {s.label}
              </option>
            ))}
          </select>
        </Field>
      </div>
      {error && <div className="text-[12px] text-danger">{error}</div>}
      <div className="flex items-center justify-between gap-3">
        <div>
          <div className="text-[13px]">Independent review (Maker-Checker)</div>
          <div className="text-[11.5px] text-faint">A model from a different provider reviews each diff before it is applied.</div>
        </div>
        <Toggle
          label="Independent review"
          checked={Boolean(settings?.maker_checker)}
          onChange={async (v) => setSettings(await client.updateSettings({ maker_checker: v }))}
        />
      </div>
    </Section>
  );
}

function BudgetsSection({ state, reload }: { state: WorkersState; reload: () => Promise<void> }) {
  const { client } = useEngine();
  const [b, setB] = useState<Budgets>(state.budgets);
  const [tag, setTag] = useState("");
  const [cap, setCap] = useState("");
  useEffect(() => setB(state.budgets), [state.budgets]);

  const save = async (next: Budgets) => {
    setB(next);
    await client.saveBudgets(next);
    await reload();
  };

  return (
    <Section title="Budgets" body="Spending stops before a cap is crossed. The kill switch pauses every paid call at once.">
      <div className="flex items-center justify-between rounded-lg border border-line px-3 py-2">
        <div className="flex items-center gap-2 text-[13px]">
          <Power className={cx("size-4", b.paused ? "text-danger" : "text-ok")} />
          {b.paused ? "Paid calls are paused" : "Paid calls are allowed"}
        </div>
        <Button variant={b.paused ? "primary" : "danger"} onClick={() => save({ ...b, paused: !b.paused })}>
          {b.paused ? "Resume spending" : "Pause all spending"}
        </Button>
      </div>
      <Field label="Overall cap (USD)" hint="blank for no cap">
        <input
          className={inputCls}
          type="number"
          min={0}
          defaultValue={b.total_usd ?? ""}
          onBlur={(e) => save({ ...b, total_usd: e.target.value === "" ? null : Number(e.target.value) })}
        />
      </Field>
      <div>
        <div className="text-[11.5px] font-medium text-muted">Caps per billing tag</div>
        <ul className="mt-1 space-y-1">
          {Object.entries(b.tags).map(([t, v]) => (
            <li key={t} className="flex items-center gap-2 text-[12.5px]">
              <span className="flex-1">{t}</span>
              <span className="font-mono">${v}</span>
              <Button
                variant="ghost"
                aria-label={`Remove cap for ${t}`}
                onClick={() => {
                  const tags = { ...b.tags };
                  delete tags[t];
                  save({ ...b, tags });
                }}
              >
                <Trash2 className="size-3.5" />
              </Button>
            </li>
          ))}
        </ul>
        <div className="mt-2 flex gap-2">
          <input className={inputCls} placeholder="Tag, e.g. Client A" value={tag} onChange={(e) => setTag(e.target.value)} />
          <input className={cx(inputCls, "w-28")} placeholder="USD" type="number" min={0} value={cap} onChange={(e) => setCap(e.target.value)} />
          <Button
            disabled={!tag.trim() || cap === ""}
            onClick={() => {
              save({ ...b, tags: { ...b.tags, [tag.trim()]: Number(cap) } });
              setTag("");
              setCap("");
            }}
          >
            Add
          </Button>
        </div>
      </div>
    </Section>
  );
}

function LocalAiSection({ onRepair }: { onRepair: () => void }) {
  const { client, settings, setSettings, llm } = useEngine();
  const [status, setStatus] = useState(llm);
  const [result, setResult] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    client.llm().then(setStatus).catch(() => {});
  }, [client, llm]);

  const update = async (patch: Partial<Settings>) => setSettings(await client.updateSettings(patch));

  const test = async () => {
    setBusy(true);
    setResult(null);
    try {
      const r = await client.testLlm();
      setResult(`Answered in ${r.usage.latency_ms} ms: ${JSON.stringify(r.reply)}`);
      setStatus(r.status);
    } catch (e) {
      setResult(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Section title="Local Watchdog AI" body="A small model on this PC reads logs and diffs so paid models get a short report. It starts only when needed and unloads after a short idle time.">
      <div className="flex items-center gap-2 text-[12.5px]">
        <span className={cx("size-2 rounded-full", status?.running ? "bg-ok" : status?.available ? "bg-faint" : "bg-warn")} />
        {status?.running
          ? `Running (pid ${status.pid}, ${status.plan?.threads} threads, ${status.plan?.gpu_layers} GPU layers)`
          : status?.available
            ? "Ready, not loaded"
            : status?.reason ?? "Checking…"}
        <div className="ml-auto flex gap-1">
          <Button variant="ghost" onClick={test} disabled={busy || !status?.available}>
            {busy && <Loader2 className="size-4 animate-spin" />} Test
          </Button>
          <Button variant="ghost" disabled={!status?.running} onClick={async () => setStatus(await client.unloadLlm())}>
            Unload now
          </Button>
          <Button variant="ghost" onClick={onRepair}>
            <Wrench className="size-4" /> Verify and repair
          </Button>
        </div>
      </div>
      {result && <div className="rounded-lg bg-raised px-3 py-2 font-mono text-[11.5px] break-words text-muted">{result}</div>}
      {settings && (
        <div className="grid grid-cols-3 gap-3">
          <Field label="Context size" hint="2048 default, 4096 max">
            <select className={inputCls} value={settings.llm_ctx_size} onChange={(e) => update({ llm_ctx_size: Number(e.target.value) })}>
              {[1024, 2048, 3072, 4096].map((n) => (
                <option key={n}>{n}</option>
              ))}
            </select>
          </Field>
          <Field label="Unload after idle (s)" hint="15 to 30">
            <input
              className={inputCls}
              type="number"
              min={15}
              max={30}
              defaultValue={settings.llm_cooldown_seconds}
              onBlur={(e) => update({ llm_cooldown_seconds: Number(e.target.value) })}
            />
          </Field>
          <Field label="GPU layers" hint="blank = sized from free VRAM">
            <input
              className={inputCls}
              type="number"
              min={0}
              defaultValue={settings.llm_gpu_layers ?? ""}
              onBlur={(e) => update({ llm_gpu_layers: e.target.value === "" ? null : Number(e.target.value) })}
            />
          </Field>
        </div>
      )}
    </Section>
  );
}

function GeneralSection() {
  const { client, settings, setSettings } = useEngine();
  if (!settings) return null;
  const update = async (patch: Partial<Settings>) => setSettings(await client.updateSettings(patch));
  return (
    <Section title="General">
      <Row label="Ask before deleting files" hint="Deleted files always go to a 7-day quarantine first.">
        <Toggle label="Ask before deleting" checked={settings.ask_before_delete} onChange={(v) => update({ ask_before_delete: v })} />
      </Row>
      <Row label="Show costs in" hint="Rupee amounts use the rate below.">
        <select className={cx(inputCls, "w-24")} value={settings.currency} onChange={(e) => update({ currency: e.target.value as Settings["currency"] })}>
          <option>USD</option>
          <option>INR</option>
        </select>
      </Row>
      {settings.currency === "INR" && (
        <Row label="USD to INR rate">
          <input
            className={cx(inputCls, "w-24")}
            type="number"
            min={1}
            defaultValue={settings.usd_to_inr}
            onBlur={(e) => update({ usd_to_inr: Number(e.target.value) })}
          />
        </Row>
      )}
      <Row label="Command time limit (s)">
        <input
          className={cx(inputCls, "w-24")}
          type="number"
          min={10}
          defaultValue={settings.command_timeout}
          onBlur={(e) => update({ command_timeout: Number(e.target.value) })}
        />
      </Row>
    </Section>
  );
}

function Row({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-4">
      <div>
        <div className="text-[13px]">{label}</div>
        {hint && <div className="text-[11.5px] text-faint">{hint}</div>}
      </div>
      {children}
    </div>
  );
}

export function SettingsPage({ onRepair, extra }: { onRepair: () => void; extra?: ReactNode }) {
  const { client, subscribe } = useEngine();
  const [state, setState] = useState<WorkersState | null>(null);
  const [error, setError] = useState<string | null>(null);

  const reload = useCallback(async () => {
    try {
      setState(await client.workers());
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, [client]);

  useEffect(() => {
    reload();
    return subscribe((m) => {
      if (m.type === "workers.changed" || m.type === "budgets" || m.type === "worker.key") reload();
    });
  }, [reload, subscribe]);

  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto max-w-3xl space-y-4 p-6">
        <div className="flex items-center justify-between">
          <h1 className="text-[18px] font-semibold">Settings</h1>
          <Button variant="ghost" onClick={reload}>
            <RefreshCw className="size-4" /> Refresh
          </Button>
        </div>
        {error && <div className="rounded-lg bg-danger/10 px-3 py-2 text-[12.5px] text-danger">{error}</div>}
        {state ? (
          <>
            <WorkersSection state={state} reload={reload} />
            <GuidesSection state={state} reload={reload} />
            <BudgetsSection state={state} reload={reload} />
          </>
        ) : (
          <div className="flex items-center gap-2 text-[13px] text-muted">
            <Loader2 className="size-4 animate-spin" /> Loading…
          </div>
        )}
        <LocalAiSection onRepair={onRepair} />
        <GeneralSection />
        {extra}
      </div>
    </div>
  );
}
