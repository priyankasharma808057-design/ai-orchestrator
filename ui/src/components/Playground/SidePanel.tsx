import { Activity, ArchiveRestore, GitBranch, KeyRound, Network, ShieldCheck, Trash2 } from "lucide-react";
import { useCallback, useEffect, useState, type FormEvent } from "react";

import type { QuarantineEntry } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";
import { Button, EmptyState, PaneHeader, TierBadge, cx, formatBytes } from "../ui";
import { AgentTree } from "./AgentTree";
import { CodePanel } from "./CodePanel";
import type { FocusTask } from "./useFocusTask";

type Tab = "agents" | "activity" | "code" | "quarantine" | "safety";

export function SidePanel({ focus }: { focus: FocusTask }) {
  const [tab, setTab] = useState<Tab>("agents");
  const tabs = [
    ["agents", "Agents", Network],
    ["activity", "Activity", Activity],
    ["code", "Code", GitBranch],
    ["quarantine", "Quarantine", ArchiveRestore],
    ["safety", "Safety", ShieldCheck],
  ] as const;

  return (
    <>
      <PaneHeader
        title={
          <div className="flex items-center gap-1 normal-case">
            {tabs.map(([id, label, Icon]) => (
              <button
                key={id}
                type="button"
                onClick={() => setTab(id)}
                title={label}
                aria-label={label}
                className={cx(
                  "flex h-7 items-center gap-1.5 rounded-md px-1.5 text-[12px] font-medium tracking-normal",
                  tab === id ? "bg-raised text-fg" : "text-faint hover:text-muted",
                )}
              >
                <Icon className="size-3.5" />
                {tab === id && label}
              </button>
            ))}
          </div>
        }
      />
      <div className="min-h-0 flex-1 overflow-y-auto">
        {tab === "agents" && <AgentTree focus={focus} />}
        {tab === "activity" && <ActivityList />}
        {tab === "code" && <CodePanel />}
        {tab === "quarantine" && <QuarantineList />}
        {tab === "safety" && <SafetyPanel />}
      </div>
    </>
  );
}

function ActivityList() {
  const { activity } = useEngine();
  if (activity.length === 0) {
    return (
      <EmptyState
        icon={<Activity className="size-5" />}
        title="No activity yet"
        body="Logged edits, approvals and denials appear here as they happen."
      />
    );
  }
  return (
    <ul className="divide-y divide-line">
      {activity.map((a) => (
        <li key={a.id} className="flex gap-2.5 px-3 py-2.5">
          <span
            className={cx(
              "mt-1.5 size-1.5 shrink-0 rounded-full",
              a.tier === "red" ? "bg-danger" : a.tier === "yellow" ? "bg-warn" : a.tier === "green" ? "bg-ok" : "bg-faint",
            )}
          />
          <div className="min-w-0 flex-1">
            <div className="truncate text-[12.5px]" title={a.title}>
              {a.title}
            </div>
            <div className="mt-0.5 flex gap-2 font-mono text-[10.5px] text-faint">
              <span>{new Date(a.at).toLocaleTimeString()}</span>
              {a.decision && <span className={a.decision === "denied" || a.decision === "timed out" ? "text-danger" : ""}>{a.decision}</span>}
            </div>
          </div>
        </li>
      ))}
    </ul>
  );
}

function QuarantineList() {
  const { client, quarantineVersion } = useEngine();
  const [entries, setEntries] = useState<QuarantineEntry[] | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const load = useCallback(() => client.quarantine().then(setEntries).catch((e: Error) => setMessage(e.message)), [client]);
  useEffect(() => {
    void load();
  }, [load, quarantineVersion]);

  const restore = async (id: string) => {
    try {
      const res = await client.restore(id);
      const moved = res.restored.filter((r) => r.restored_to);
      setMessage(moved.length ? `Restored to ${moved.map((r) => r.restored_to).join(", ")}` : "Nothing left to restore.");
      await load();
    } catch (e) {
      setMessage(e instanceof Error ? e.message : String(e));
    }
  };

  if (entries && entries.length === 0) {
    return (
      <EmptyState
        icon={<ArchiveRestore className="size-5" />}
        title="Quarantine is empty"
        body="Deleted items wait here for 7 days so you can restore them, then they are purged."
      />
    );
  }

  return (
    <div className="space-y-2 p-3">
      {message && <div className="selectable rounded-lg bg-raised px-3 py-2 text-[12px] break-words text-muted">{message}</div>}
      {entries?.map((q) => {
        const daysLeft = Math.max(0, Math.ceil((q.expires_at * 1000 - Date.now()) / 86_400_000));
        const live = q.items.filter((i) => i.moved && !i.restored);
        return (
          <div key={q.id} className="rounded-xl border border-line bg-card p-3 overflow-hidden">
            <div className="flex items-center gap-2">
              <Trash2 className="size-3.5 text-faint" />
              <span className="text-[12.5px] font-medium">{new Date(q.created_at * 1000).toLocaleString()}</span>
              <span className="ml-auto text-[11px] text-faint">purges in {daysLeft} day{daysLeft === 1 ? "" : "s"}</span>
            </div>
            <ul className="mt-2 space-y-1">
              {live.map((i) => (
                <li key={i.stored_path} className="truncate font-mono text-[11.5px] text-muted" title={i.original_path}>
                  {i.type === "dir" ? `${i.stored_path}/ (${i.file_count ?? 0} files, ${formatBytes(i.size)})` : `${i.stored_path} (${formatBytes(i.size)})`}
                </li>
              ))}
            </ul>
            <Button className="mt-2.5 w-full" onClick={() => void restore(q.id)}>
              <ArchiveRestore className="size-3.5" /> Restore
            </Button>
          </div>
        );
      })}
    </div>
  );
}

function SafetyPanel() {
  const { client, settings, setSettings } = useEngine();
  const [vault, setVault] = useState<{ backend: string; names: string[] } | null>(null);
  const [name, setName] = useState("");
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);

  const loadVault = useCallback(() => client.vault().then(setVault).catch((e: Error) => setError(e.message)), [client]);
  useEffect(() => {
    void loadVault();
  }, [loadVault]);

  const toggleAsk = async () => {
    if (!settings) return;
    setSettings(await client.updateSettings({ ask_before_delete: !settings.ask_before_delete }));
  };

  const saveSecret = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    try {
      await client.setSecret(name.trim(), value);
      setName("");
      setValue("");
      await loadVault();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <div className="space-y-5 p-3">
      <section className="rounded-xl border border-line bg-card p-3 overflow-hidden">
        <div className="flex items-center gap-3">
          <div className="flex-1">
            <div className="text-[13px] font-medium">Ask before delete</div>
            <div className="mt-0.5 text-[12px] text-muted">
              {settings?.ask_before_delete
                ? "Every delete waits for your Allow. Deleted items always go to quarantine."
                : "Deletes inside the project run without asking, but still go to quarantine."}
            </div>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={settings?.ask_before_delete ?? true}
            aria-label="Ask before delete"
            onClick={() => void toggleAsk()}
            className={cx(
              "relative h-5 w-9 shrink-0 rounded-full transition-colors",
              settings?.ask_before_delete ? "bg-accent" : "bg-line-strong",
            )}
          >
            <span className={cx("absolute top-0.5 size-4 rounded-full bg-white transition-all", settings?.ask_before_delete ? "left-[18px]" : "left-0.5")} />
          </button>
        </div>
      </section>

      <section>
        <div className="mb-2 text-[11px] font-semibold tracking-wide text-faint uppercase">Permission tiers</div>
        <div className="space-y-2 text-[12px] text-muted">
          <div className="flex gap-2"><TierBadge tier="green" /> Reads, listings, git status. Runs on its own.</div>
          <div className="flex gap-2"><TierBadge tier="yellow" /> Edits inside the project. Runs and is logged.</div>
          <div className="flex gap-2"><TierBadge tier="red" /> Deletes, outside the folder, admin, git push, webhooks. Always asks.</div>
        </div>
      </section>

      <section className="rounded-xl border border-line bg-card p-3 overflow-hidden">
        <div className="flex items-center gap-2">
          <KeyRound className="size-4 text-faint" />
          <div className="text-[13px] font-medium">Key vault</div>
          {vault && <span className="ml-auto font-mono text-[10.5px] text-faint">{vault.backend}</span>}
        </div>
        <p className="mt-1 text-[12px] text-muted">Keys are encrypted for your Windows account and never shown again.</p>
        <ul className="mt-2 space-y-1">
          {vault?.names.map((n) => (
            <li key={n} className="flex items-center gap-2 rounded-md bg-raised px-2 py-1">
              <span className="flex-1 truncate font-mono text-[12px]">{n}</span>
              <span className="font-mono text-[11px] text-faint">••••••</span>
              <button
                type="button"
                aria-label={`Remove ${n}`}
                className="text-faint hover:text-danger"
                onClick={() => void client.deleteSecret(n).then(loadVault)}
              >
                <Trash2 className="size-3.5" />
              </button>
            </li>
          ))}
        </ul>
        <form onSubmit={saveSecret} className="mt-2 space-y-2">
          <input
            className="h-8 w-full rounded-lg border border-line bg-raised px-2 font-mono text-[12px] outline-none focus:border-accent"
            placeholder="Name, e.g. OPENAI_API_KEY"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
          <input
            className="h-8 w-full rounded-lg border border-line bg-raised px-2 font-mono text-[12px] outline-none focus:border-accent"
            placeholder="Secret value"
            type="password"
            autoComplete="off"
            value={value}
            onChange={(e) => setValue(e.target.value)}
          />
          <Button variant="primary" type="submit" className="w-full" disabled={!name.trim() || !value}>
            Save to vault
          </Button>
          {error && <div className="text-[12px] text-danger">{error}</div>}
        </form>
      </section>
    </div>
  );
}
