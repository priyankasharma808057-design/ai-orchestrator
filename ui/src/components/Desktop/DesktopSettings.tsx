import { Check, Copy, Download, Loader2, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useState, type ReactNode } from "react";

import { desktop } from "../../lib/desktop";
import { inTauri } from "../../lib/engine";
import type { BridgeStatus, Settings, SlotStatus, VoiceStatus } from "../../lib/types";
import { Field, inputCls, Section, Toggle } from "../Settings/SettingsPage";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";

function Row({ label, hint, children }: { label: string; hint?: ReactNode; children: ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-4">
      <div className="min-w-0">
        <div className="text-[13px]">{label}</div>
        {hint && <div className="text-[11.5px] text-faint">{hint}</div>}
      </div>
      {children}
    </div>
  );
}

function useSave() {
  const { client, setSettings } = useEngine();
  const [error, setError] = useState<string | null>(null);
  const save = useCallback(
    async (patch: Partial<Settings>) => {
      try {
        setSettings(await client.updateSettings(patch));
        setError(null);
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      }
    },
    [client, setSettings],
  );
  return { save, error };
}

function CompanionSection() {
  const { settings } = useEngine();
  const { save, error } = useSave();
  const [hotkey, setHotkey] = useState<string | null>(null);
  const [menuOn, setMenuOn] = useState<boolean | null>(null);
  const [menuError, setMenuError] = useState<string | null>(null);

  useEffect(() => {
    void desktop.hotkey().then(setHotkey);
    void desktop.explorerMenu().then(setMenuOn);
  }, [settings?.quickbar_hotkey]);

  if (!settings) return null;

  const setMenu = async (on: boolean) => {
    setMenuError(null);
    try {
      setMenuOn(await desktop.setExplorerMenu(on));
      await save({ explorer_menu: on });
    } catch (e) {
      setMenuError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <Section title="Desktop companions" body="The floating companion, the quick bar and the File Explorer menu.">
      <Row label="Floating companion" hint="Shows what Sutra is doing above other windows, with Allow and Deny when an action needs you.">
        <select className={cx(inputCls, "w-36")} value={settings.hud_mode} onChange={(e) => void save({ hud_mode: e.target.value as Settings["hud_mode"] })} aria-label="Floating companion style">
          <option value="animated">Animated</option>
          <option value="pill">Minimal pill</option>
          <option value="off">Off</option>
        </select>
      </Row>
      <Row label="Let clicks pass through the companion" hint="It still takes clicks while an approval is waiting.">
        <Toggle label="Click-through companion" checked={settings.hud_click_through} onChange={(v) => void save({ hud_click_through: v })} />
      </Row>
      <Row
        label="Quick bar shortcut"
        hint={inTauri && hotkey && hotkey !== settings.quickbar_hotkey ? `${settings.quickbar_hotkey} is taken, so ${hotkey} is in use.` : "For example Alt+Space or Ctrl+Shift+K."}
      >
        <input
          key={settings.quickbar_hotkey}
          className={cx(inputCls, "w-40 font-mono")}
          defaultValue={settings.quickbar_hotkey}
          aria-label="Quick bar shortcut"
          onBlur={(e) => e.target.value.trim() && e.target.value !== settings.quickbar_hotkey && void save({ quickbar_hotkey: e.target.value.trim() })}
        />
      </Row>
      <Row
        label="File Explorer menu"
        hint='Adds "Open in Sutra" to folders and "Convert to Searchable PDF with Sutra" to PDFs and images, for your Windows account only. On Windows 11 they are under "Show more options".'
      >
        <Toggle label="File Explorer menu" checked={menuOn ?? settings.explorer_menu} onChange={(v) => void setMenu(v)} />
      </Row>
      {!inTauri && <p className="text-[11.5px] text-faint">These take effect in the desktop app.</p>}
      {(error || menuError) && <p className="text-[12px] text-danger">{error ?? menuError}</p>}
    </Section>
  );
}

function VoiceSection() {
  const { client, settings, setupProgress } = useEngine();
  const { save, error } = useSave();
  const [status, setStatus] = useState<VoiceStatus | null>(null);
  const [slots, setSlots] = useState<SlotStatus[]>([]);
  const [installing, setInstalling] = useState(false);

  const reload = useCallback(() => {
    client.voice().then(setStatus).catch(() => setStatus(null));
  }, [client]);

  useEffect(() => {
    reload();
    client.workers().then((w) => setSlots(w.slots)).catch(() => setSlots([]));
  }, [client, reload, settings?.voice_model]);

  const progress = setupProgress.voice;
  useEffect(() => {
    if (progress && (["ok", "error", "cancelled"].includes(progress.status))) {
      setInstalling(false);
      reload();
    }
  }, [progress, reload]);

  if (!settings) return null;
  return (
    <Section title="Quick bar and voice" body="Hold the mic button in the quick bar to dictate. Speech is turned into text on this PC by whisper.cpp.">
      <Row label="Quick bar answers come from" hint="Ask mode only. Task mode always uses the Guide.">
        <select className={cx(inputCls, "w-52")} value={settings.quick_slot} onChange={(e) => void save({ quick_slot: e.target.value })} aria-label="Quick bar model">
          <option value="">Same as the Guide</option>
          <option value="local">Local Watchdog AI (free)</option>
          {slots.map((s) => (
            <option key={s.id} value={s.id}>
              {s.label}
            </option>
          ))}
        </select>
      </Row>
      <Row label="Voice model" hint="Base is a good balance. Small is more accurate and slower.">
        <select className={cx(inputCls, "w-36")} value={settings.voice_model} onChange={(e) => void save({ voice_model: e.target.value as Settings["voice_model"] })} aria-label="Voice model">
          <option value="tiny">Tiny (75 MB)</option>
          <option value="base">Base (142 MB)</option>
          <option value="small">Small (466 MB)</option>
        </select>
      </Row>
      <Row label="Spoken language" hint='A two-letter code such as "en" or "hi", or "auto".'>
        <input
          key={settings.voice_language}
          className={cx(inputCls, "w-24")}
          defaultValue={settings.voice_language}
          aria-label="Spoken language"
          onBlur={(e) => e.target.value.trim() !== settings.voice_language && void save({ voice_language: e.target.value.trim() || "auto" })}
        />
      </Row>
      <div className="flex items-center justify-between gap-3 rounded-lg bg-raised px-3 py-2 ring-1 ring-inset ring-line">
        <span className="text-[12.5px]">
          {status?.ready ? (
            <span className="inline-flex items-center gap-1.5 text-ok">
              <Check className="size-3.5" /> Voice input is ready.
            </span>
          ) : (
            <span className="text-muted">{status?.reason ?? "Checking voice input…"}</span>
          )}
          {progress && installing && <span className="ml-2 text-faint">{progress.message}</span>}
        </span>
        {status && !status.ready && (
          <Button
            disabled={installing}
            onClick={() => {
              setInstalling(true);
              client.install(["voice"]).catch(() => setInstalling(false));
            }}
          >
            {installing ? <Loader2 className="size-3.5 animate-spin" /> : <Download className="size-3.5" />} Install voice
          </Button>
        )}
      </div>
      {error && <p className="text-[12px] text-danger">{error}</p>}
    </Section>
  );
}

function BridgeSection() {
  const { client, settings } = useEngine();
  const { save, error } = useSave();
  const [status, setStatus] = useState<BridgeStatus | null>(null);
  const [copied, setCopied] = useState<string | null>(null);

  const reload = useCallback(() => {
    client.bridge().then(setStatus).catch(() => setStatus(null));
  }, [client]);
  useEffect(reload, [reload, settings?.bridge_enabled, settings?.bridge_port, settings?.bridge_network_logs]);

  const copy = async (what: string, value: string) => {
    await navigator.clipboard.writeText(value);
    setCopied(what);
    setTimeout(() => setCopied(null), 1200);
  };

  if (!settings) return null;
  return (
    <Section
      title="Browser DevTools bridge"
      body="The Sutra extension for Chrome and Edge sends the element you picked, its styles and recent console errors to the quick bar. It talks only to this PC."
    >
      <Row label="Accept captures from the extension">
        <Toggle label="Browser bridge" checked={settings.bridge_enabled} onChange={(v) => void save({ bridge_enabled: v })} />
      </Row>
      <Row label="Include network requests" hint="Off by default. Query values that look like tokens are masked either way.">
        <Toggle label="Network logs" checked={settings.bridge_network_logs} onChange={(v) => void save({ bridge_network_logs: v })} />
      </Row>
      <Row label="Port">
        <input
          key={settings.bridge_port}
          type="number"
          min={1024}
          max={65535}
          className={cx(inputCls, "w-28")}
          defaultValue={settings.bridge_port}
          aria-label="Bridge port"
          onBlur={(e) => Number(e.target.value) !== settings.bridge_port && void save({ bridge_port: Number(e.target.value) })}
        />
      </Row>
      {status && (
        <>
          <Field label="Pairing key" hint="Paste this into the extension's options. A new key disconnects the old one.">
            <div className="flex gap-2">
              <input readOnly className={cx(inputCls, "font-mono")} value={status.key} aria-label="Pairing key" />
              <Button onClick={() => void copy("key", status.key)}>
                <Copy className="size-3.5" /> {copied === "key" ? "Copied" : "Copy"}
              </Button>
              <Button variant="ghost" onClick={() => client.rotateBridgeKey().then(setStatus)}>
                <RefreshCw className="size-3.5" /> New key
              </Button>
            </div>
          </Field>
          <p className="text-[11.5px] text-faint">
            Extension ID: <code className="font-mono text-muted">{status.extension_id}</code>.{" "}
            {settings.bridge_enabled
              ? status.running
                ? `Listening on 127.0.0.1:${status.port}.`
                : `Not listening${status.error ? `: ${status.error}` : "."}`
              : "Turned off."}
          </p>
        </>
      )}
      {error && <p className="text-[12px] text-danger">{error}</p>}
    </Section>
  );
}

export function DesktopSettings() {
  return (
    <>
      <CompanionSection />
      <VoiceSection />
      <BridgeSection />
    </>
  );
}
