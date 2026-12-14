import { CheckCircle2, CircleSlash, KeyRound, Loader2, Play, Plug, RefreshCw, Send, Square, Trash2 } from "lucide-react";
import { useState } from "react";

import type { ConnectorPreset, McpCatalogItem, McpServer } from "../../lib/hub";
import { useEngine } from "../Shell/EngineProvider";
import { Button, TierBadge, cx } from "../ui";
import { Card, ErrorNote, errorText, useLoad } from "./shared";

/** Stores a missing secret in the encrypted vault without leaving the card. */
function SecretInput({ name, onSaved }: { name: string; onSaved: () => void }) {
  const { client } = useEngine();
  const [value, setValue] = useState("");
  return (
    <form
      className="flex gap-1.5"
      onSubmit={async (e) => {
        e.preventDefault();
        if (!value.trim()) return;
        await client.setSecret(name, value.trim());
        setValue("");
        onSaved();
      }}
    >
      <input
        type="password"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        placeholder={name}
        aria-label={`Value for ${name}`}
        autoComplete="off"
        className="h-7 min-w-0 flex-1 rounded-md bg-canvas/60 px-2 font-mono text-[11.5px] ring-1 ring-line outline-none placeholder:text-faint focus:ring-accent/50"
      />
      <Button type="submit" className="h-7 px-2 text-[12px]">
        <KeyRound className="size-3.5" /> Save
      </Button>
    </form>
  );
}

function CatalogCard({ item, onChanged }: { item: McpCatalogItem; onChanged: () => void }) {
  const { client } = useEngine();
  const [params, setParams] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <div className="flex flex-col rounded-xl bg-card p-3.5 ring-1 ring-line">
      <div className="flex items-center justify-between gap-2">
        <div className="text-[13.5px] font-medium">{item.label}</div>
        {item.installed ? (
          <span className="inline-flex items-center gap-1 text-[11px] text-ok">
            <CheckCircle2 className="size-3.5" /> Added
          </span>
        ) : (
          <span className="font-mono text-[10.5px] text-faint">{item.transport === "http" ? "remote" : "local"}</span>
        )}
      </div>
      <p className="mt-1 flex-1 text-[12px] leading-relaxed text-muted">{item.about}</p>
      <div className="mt-3 space-y-1.5">
        {item.missing.map((m) => (
          <SecretInput key={m} name={m} onSaved={onChanged} />
        ))}
        {!item.installed &&
          (item.params ?? []).map((p) => (
            <input
              key={p}
              value={params[p] ?? ""}
              onChange={(e) => setParams({ ...params, [p]: e.target.value })}
              placeholder={p === "FOLDER" ? "Full folder path" : p}
              aria-label={p}
              className="h-7 w-full rounded-md bg-canvas/60 px-2 font-mono text-[11.5px] ring-1 ring-line outline-none placeholder:text-faint focus:ring-accent/50"
            />
          ))}
        {!item.installed && (
          <Button
            variant="primary"
            className="h-7 w-full text-[12px]"
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              setError(null);
              try {
                await client.mcpInstall(item.name, params);
                onChanged();
              } catch (e) {
                setError(errorText(e));
              } finally {
                setBusy(false);
              }
            }}
          >
            <Plug className="size-3.5" /> Add {item.label}
          </Button>
        )}
        <ErrorNote text={error} />
      </div>
    </div>
  );
}

function PresetCard({ preset, onChanged }: { preset: ConnectorPreset; onChanged: () => void }) {
  const { client } = useEngine();
  const [error, setError] = useState<string | null>(null);
  return (
    <div className="flex flex-col rounded-xl bg-card p-3.5 ring-1 ring-line">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-[13.5px] font-medium">
          <Send className="size-3.5 text-[var(--series-1)]" /> {preset.label}
        </div>
        {preset.installed ? (
          <span className="inline-flex items-center gap-1 text-[11px] text-ok">
            <CheckCircle2 className="size-3.5" /> Added
          </span>
        ) : (
          <span className="font-mono text-[10.5px] text-faint">connector</span>
        )}
      </div>
      <p className="mt-1 flex-1 text-[12px] leading-relaxed text-muted">{preset.description} Sending a message asks you first.</p>
      <div className="mt-3 space-y-1.5">
        {preset.missing.map((m) => (
          <SecretInput key={m} name={m} onSaved={onChanged} />
        ))}
        {!preset.installed && (
          <Button
            variant="primary"
            className="h-7 w-full text-[12px]"
            onClick={async () => {
              setError(null);
              try {
                await client.installPreset(preset.name);
                onChanged();
              } catch (e) {
                setError(errorText(e));
              }
            }}
          >
            <Plug className="size-3.5" /> Add {preset.label}
          </Button>
        )}
        <ErrorNote text={error} />
      </div>
    </div>
  );
}

function ServerRow({ s, onChanged }: { s: McpServer; onChanged: () => void }) {
  const { client } = useEngine();
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const act = (name: string, fn: () => Promise<unknown>) => async () => {
    setBusy(name);
    setError(null);
    try {
      await fn();
      onChanged();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(null);
    }
  };
  return (
    <li className="px-3.5 py-3">
      <div className="flex items-center gap-2">
        <span className={cx("size-2 rounded-full", s.running ? "bg-ok" : "bg-faint")} aria-hidden />
        <div className="min-w-0 flex-1">
          <div className="text-[13px] font-medium">{s.label}</div>
          <div className="truncate font-mono text-[10.5px] text-faint">{s.url ?? [s.command, ...s.args].join(" ")}</div>
        </div>
        <span className="text-[11px] text-faint">{s.running ? "running" : "stopped"}</span>
        {s.running ? (
          <Button className="h-7 px-2 text-[12px]" disabled={busy !== null} onClick={act("stop", () => client.mcpStop(s.name))}>
            <Square className="size-3.5" /> Stop
          </Button>
        ) : (
          <Button className="h-7 px-2 text-[12px]" disabled={busy !== null} onClick={act("start", () => client.mcpStart(s.name))}>
            {busy === "start" ? <Loader2 className="size-3.5 animate-spin" /> : <Play className="size-3.5" />} Start
          </Button>
        )}
        <Button variant="ghost" className="h-7 px-2" aria-label={`Find ${s.label} tools again`} disabled={busy !== null} onClick={act("refresh", () => client.mcpRefresh(s.name))}>
          <RefreshCw className={cx("size-3.5", busy === "refresh" && "animate-spin")} />
        </Button>
        <Button variant="ghost" className="h-7 px-2 hover:text-danger" aria-label={`Remove ${s.label}`} disabled={busy !== null} onClick={act("remove", () => client.mcpRemove(s.name))}>
          <Trash2 className="size-3.5" />
        </Button>
      </div>
      <ErrorNote text={error} />
      {s.tools.length > 0 ? (
        <ul className="mt-2 flex flex-wrap gap-1.5">
          {s.tools.map((t) => (
            <li key={t.name} title={t.description} className="flex items-center gap-1.5 rounded-md bg-raised px-2 py-1 font-mono text-[11px]">
              {t.name}
              <TierBadge tier={t.tier} />
            </li>
          ))}
        </ul>
      ) : (
        <p className="mt-1.5 flex items-center gap-1.5 text-[11.5px] text-faint">
          <CircleSlash className="size-3" /> Start it once and Sutra lists its tools. Workers only see the few that fit each step.
        </p>
      )}
    </li>
  );
}

export function IntegrationsTab() {
  const { client } = useEngine();
  const catalog = useLoad(() => client.mcpCatalog(), [client]);
  const presets = useLoad(() => client.connectorPresets(), [client]);
  const servers = useLoad(() => client.mcpServers(), [client]);
  const reload = () => {
    void catalog.reload();
    void presets.reload();
    void servers.reload();
  };

  return (
    <div className="space-y-4">
      <ErrorNote text={catalog.error ?? servers.error ?? presets.error} />
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3" data-testid="hub-catalog">
        {catalog.data?.map((c) => <CatalogCard key={c.name} item={c} onChanged={reload} />)}
        {presets.data?.map((p) => <PresetCard key={p.name} preset={p} onChanged={reload} />)}
      </div>
      <Card title="Added tool servers">
        {servers.data && servers.data.length > 0 ? (
          <ul className="-m-3.5 divide-y divide-line">
            {servers.data.map((s) => (
              <ServerRow key={s.name} s={s} onChanged={() => void servers.reload()} />
            ))}
          </ul>
        ) : (
          <p className="text-[12.5px] text-muted">Add one from the cards above. Green tools run freely, yellow ones are logged, red ones ask you first.</p>
        )}
      </Card>
    </div>
  );
}
