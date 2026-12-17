import { Download, Loader2, Plus, RefreshCw, Trash2, Upload, Volume2 } from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";

import {
  auroraApi,
  type AssetsPlan,
  type CachedTool,
  type Contact,
  type GoogleService,
  type GovernorStatus,
  type Memory,
  type VoiceOutputStatus,
  type WakeStatus,
} from "../../lib/aurora";
import { toBase64 } from "../../lib/voice";
import type { McpServer } from "../../lib/hub";
import type { Settings, SlotStatus } from "../../lib/types";
import { useSave } from "../Desktop/DesktopSettings";
import { Field, inputCls, Row, Section, Toggle } from "../Settings/controls";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";
import { WAKE_CHANGED } from "./WakeListener";

const msg = (e: unknown) => (e instanceof Error ? e.message : String(e));

function useAurora() {
  const { client } = useEngine();
  return useMemo(() => auroraApi(client), [client]);
}

// --- Sutra AI model profile -------------------------------------------------------------------
const QUALITY: Record<string, string> = { Q3_K_M: "Lite", Q4_K_M: "Balanced", Q5_K_M: "High Quality" };
const PROFILE_LABEL: Record<string, string> = { lite: "Lite", balanced: "Balanced", performance: "High Quality" };

/** Sutra AI (Balanced) and so on; the user never sees the base model or its quantization code. */
export function sutraModelLabel(quant: string): string {
  return `Sutra AI (${QUALITY[quant] ?? "Custom"})`;
}

export function PerformanceSection() {
  const { settings } = useEngine();
  const api = useAurora();
  const { save, error } = useSave();
  const [gov, setGov] = useState<GovernorStatus | null>(null);

  useEffect(() => {
    api.governor().then(setGov).catch(() => setGov(null));
  }, [api, settings?.performance_profile, settings?.skip_local_llm]);

  if (!settings) return null;
  const p = gov?.profile;
  return (
    <Section title="Sutra AI model profile" body="Picked from your RAM and graphics card. Sutra AI Core loads only while needed and unloads when idle.">
      {p && (
        <div className="grid grid-cols-4 gap-2 overflow-hidden rounded-xl border border-line bg-raised p-3 text-[12px]" data-testid="profile-card">
          <div>
            <div className="text-faint">Profile</div>
            <div className="font-semibold">{PROFILE_LABEL[p.name] ?? p.name}</div>
          </div>
          <div>
            <div className="text-faint">Model</div>
            <div>{sutraModelLabel(p.quant)}</div>
          </div>
          <div>
            <div className="text-faint">Context</div>
            <div className="font-mono">{p.ctx_size}</div>
          </div>
          <div>
            <div className="text-faint">Unloads after</div>
            <div className="font-mono">{p.unload_seconds} s idle</div>
          </div>
          <div className="col-span-4 text-[11.5px] text-muted">
            {p.reason} {gov && `${Math.round(gov.available_ram_mb / 1024 * 10) / 10} GB free now.`}{" "}
            {gov && !gov.local_llm_allowed && <span className="text-warn">Local AI is paused: {gov.local_llm_reason}</span>}
          </div>
        </div>
      )}
      <Row label="Active model profile" hint="Lite suits 8 GB laptops, Balanced 16 GB, High Quality a graphics card with 6 GB or more.">
        <select className={cx(inputCls, "w-52")} value={settings.performance_profile} aria-label="Performance profile"
          onChange={(e) => void save({ performance_profile: e.target.value as Settings["performance_profile"] })}>
          <option value="auto">Automatic{gov ? ` (${PROFILE_LABEL[gov.automatic.name] ?? gov.automatic.name})` : ""}</option>
          <option value="lite">Sutra AI (Lite)</option>
          <option value="balanced">Sutra AI (Balanced)</option>
          <option value="performance">Sutra AI (High Quality)</option>
        </select>
      </Row>
      <Row label="Skip Sutra AI Core" hint="Use only your cloud Guider AI. Saves about 2 GB of download and the memory it uses.">
        <Toggle label="Skip Sutra AI Core" checked={settings.skip_local_llm} onChange={(v) => void save({ skip_local_llm: v })} />
      </Row>
      {error && <p className="text-[12px] text-danger">{error}</p>}
    </Section>
  );
}

// --- Voice & Controls -------------------------------------------------------------------------
export function VoiceControlsSection() {
  const { settings, subscribe } = useEngine();
  const api = useAurora();
  const { save, error } = useSave();
  const [out, setOut] = useState<VoiceOutputStatus | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const reload = useCallback(() => {
    api.voiceOutput().then(setOut).catch(() => setOut(null));
  }, [api]);

  useEffect(reload, [reload, settings?.voice_hi, settings?.voice_en, settings?.voice_reply_mode]);
  useEffect(
    () =>
      subscribe((m) => {
        if (m.type === "assets.progress" && m.id.startsWith("voice:")) setNote(m.message);
        if (m.type === "assets.done") {
          setBusy(null);
          reload();
        }
      }),
    [subscribe, reload],
  );

  if (!settings) return null;
  const voices = Object.entries(out?.voices ?? {});

  const download = async (name: string) => {
    setBusy(name);
    setNote(null);
    try {
      await api.installAssets([`voice:${name}`]);
    } catch (e) {
      setBusy(null);
      setNote(msg(e));
    }
  };
  const remove = async (name: string) => {
    try {
      await api.removeAsset(`voice:${name}`);
      reload();
    } catch (e) {
      setNote(msg(e));
    }
  };
  const test = async () => {
    setNote(null);
    try {
      const r = await api.speak("Namaste, main Sutra hoon. Aapka kaam ho gaya.");
      if (!r.spoken) setNote(r.reason ?? "Nothing was spoken.");
    } catch (e) {
      setNote(msg(e));
    }
  };

  return (
    <Section title="Voice output" body="Sutra AI speaks replies on this PC in English and Hindi.">
      <Row label="Alt+Space opens" hint="The HUD listens for a spoken request; the quick bar is typed.">
        <select className={cx(inputCls, "w-40")} value={settings.hotkey_target} aria-label="Hotkey opens"
          onChange={(e) => void save({ hotkey_target: e.target.value as Settings["hotkey_target"] })}>
          <option value="aurora">Aurora HUD</option>
          <option value="quickbar">Quick bar</option>
        </select>
      </Row>
      <Row label="Spoken replies" hint="Auto speaks a short summary only when you asked by voice.">
        <select className={cx(inputCls, "w-48")} value={settings.voice_reply_mode} aria-label="Spoken replies"
          onChange={(e) => void save({ voice_reply_mode: e.target.value as Settings["voice_reply_mode"] })}>
          <option value="auto">Auto</option>
          <option value="always">Always speak the brief</option>
          <option value="chimes">Chimes only</option>
        </select>
      </Row>
      <div className="grid grid-cols-2 gap-3">
        <Field label="Hindi and Hinglish voice">
          <select className={inputCls} value={settings.voice_hi} aria-label="Hindi voice" onChange={(e) => void save({ voice_hi: e.target.value })}>
            {voices.filter(([, v]) => v.lang === "hi").map(([id, v]) => (
              <option key={id} value={id} disabled={!v.installed}>{v.label}{v.installed ? "" : " (download first)"}</option>
            ))}
            {voices.length === 0 && <option value={settings.voice_hi}>{settings.voice_hi}</option>}
          </select>
        </Field>
        <Field label="English voice">
          <select className={inputCls} value={settings.voice_en} aria-label="English voice" onChange={(e) => void save({ voice_en: e.target.value })}>
            {voices.filter(([, v]) => v.lang === "en").map(([id, v]) => (
              <option key={id} value={id}>{v.label}</option>
            ))}
            {voices.length === 0 && <option value={settings.voice_en}>{settings.voice_en}</option>}
          </select>
        </Field>
      </div>
      <div className="space-y-1.5">
        {voices.map(([id, v]) => (
          <div key={id} className="flex items-center gap-2 rounded-lg border border-line bg-raised px-3 py-1.5 text-[12.5px]">
            <span className="flex-1">{v.label}</span>
            <span className="font-mono text-[11px] text-faint">{v.size_mb} MB</span>
            {v.installed ? (
              v.default || id === out?.selected.hi || id === out?.selected.en ? (
                <span className="text-[11.5px] text-ok">Installed</span>
              ) : (
                <Button variant="ghost" className="h-7 px-2" onClick={() => void remove(id)} aria-label={`Remove ${v.label}`}>
                  <Trash2 className="size-3.5" />
                </Button>
              )
            ) : (
              <Button variant="ghost" className="h-7 px-2" disabled={busy !== null} onClick={() => void download(id)} aria-label={`Download ${v.label}`}>
                {busy === id ? <Loader2 className="size-3.5 animate-spin" /> : <Download className="size-3.5" />}
              </Button>
            )}
          </div>
        ))}
      </div>
      <div className="flex items-center gap-2">
        <Button onClick={() => void test()}>
          <Volume2 className="size-3.5" /> Test the voice
        </Button>
        <span className="text-[11.5px] text-faint">
          {out ? (out.backend === "piper" ? "Using Piper" : out.backend === "winrt" ? "Using the Windows voice" : "No voice engine yet") : ""}
        </span>
      </div>
      {(error || note) && <p className="text-[12px] text-muted">{error ?? note}</p>}
    </Section>
  );
}

// --- Wake word --------------------------------------------------------------------------------
const WAKE_ENGINES: { value: WakeStatus["engine"]; label: string }[] = [
  { value: "auto", label: "Automatic" },
  { value: "custom", label: "My hey_sutra.onnx" },
  { value: "phrase", label: 'Built-in "Hey Sutra"' },
  { value: "hey_jarvis", label: 'Test word "Hey Jarvis"' },
];

const ACTIVE_LABEL: Record<NonNullable<WakeStatus["active"]>, string> = {
  custom: "your hey_sutra.onnx",
  phrase: 'the built-in "Hey Sutra" (voice input checks short phrases)',
  hey_jarvis: 'the test word "Hey Jarvis"',
};

export function WakeWordSection() {
  const { settings, subscribe } = useEngine();
  const api = useAurora();
  const { save, error } = useSave();
  const [wake, setWake] = useState<WakeStatus | null>(null);
  const [sens, setSens] = useState<number | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const reload = useCallback(() => {
    api.wake().then(setWake).catch(() => setWake(null));
  }, [api]);
  useEffect(reload, [reload, settings?.wake_word, settings?.wake_engine, settings?.wake_sensitivity]);
  useEffect(
    () =>
      subscribe((m) => {
        if (m.type === "assets.progress" && m.id.startsWith("wake-")) setNote(m.message);
        if (m.type === "assets.done") {
          setBusy(null);
          reload();
        }
      }),
    [subscribe, reload],
  );

  if (!settings) return null;
  const changed = (w: WakeStatus) => {
    setWake(w);
    window.dispatchEvent(new Event(WAKE_CHANGED));
  };

  const upload = async (file: File) => {
    setNote(null);
    setBusy("upload");
    try {
      changed(await api.installWakeModel(toBase64(new Uint8Array(await file.arrayBuffer()))));
      setNote(`${file.name} is installed as hey_sutra.onnx.`);
    } catch (e) {
      setNote(msg(e));
    } finally {
      setBusy(null);
    }
  };
  const removeModel = async () => {
    setNote(null);
    try {
      changed(await api.removeWakeModel());
    } catch (e) {
      setNote(msg(e));
    }
  };
  const download = async (ids: string[]) => {
    setNote(null);
    setBusy(ids.join(","));
    try {
      await api.installAssets(ids);
    } catch (e) {
      setBusy(null);
      setNote(msg(e));
    }
  };

  const value = sens ?? settings.wake_sensitivity ?? 0.5;
  const commitSens = () => {
    if (sens !== null && sens !== settings.wake_sensitivity) void save({ wake_sensitivity: sens });
    setSens(null);
  };

  return (
    <Section title="Wake word" body='Say "Hey Sutra" to open the HUD without Alt+Space. While it is on, Sutra listens to the microphone on this PC; the audio is never recorded or sent anywhere.'>
      <Row label="Listen for the wake word" hint="Off by default. Alt+Space works either way.">
        <Toggle label="Wake word" checked={settings.wake_word} onChange={(v) => void save({ wake_word: v })} />
      </Row>
      <Row label="Wake word engine" hint="Automatic uses your hey_sutra.onnx when it is installed, and the built-in Hey Sutra until then.">
        <select className={cx(inputCls, "w-52")} value={settings.wake_engine ?? "auto"} aria-label="Wake word engine"
          onChange={(e) => void save({ wake_engine: e.target.value as WakeStatus["engine"] })}>
          {WAKE_ENGINES.map((o) => (
            <option key={o.value} value={o.value}>{o.label}</option>
          ))}
        </select>
      </Row>
      <Row label="Sensitivity" hint="Higher wakes from further away but more often by mistake.">
        <div className="flex items-center gap-2">
          <input type="range" min={0.1} max={0.9} step={0.1} value={value} aria-label="Wake sensitivity" className="w-36 accent-[var(--color-accent)]"
            onChange={(e) => setSens(Number(e.target.value))} onPointerUp={commitSens} onKeyUp={commitSens} onBlur={commitSens} />
          <span className="w-8 font-mono text-[11.5px] text-faint">{value.toFixed(1)}</span>
        </div>
      </Row>

      {wake && (
        <div className="rounded-lg bg-raised p-3 text-[12px]" data-testid="wake-status">
          {wake.active ? (
            <p>
              <span className={settings.wake_word ? "text-ok" : "text-muted"}>{settings.wake_word ? "Listening with " : "Will listen with "}</span>
              {ACTIVE_LABEL[wake.active]}.
            </p>
          ) : (
            <p className="text-warn">{wake.reason}</p>
          )}
          {wake.note && <p className="mt-1 text-muted">{wake.note}</p>}
        </div>
      )}

      <div className="space-y-2 rounded-lg bg-raised p-3">
        <div className="text-[12.5px] font-medium">Your hey_sutra.onnx</div>
        <p className="text-[11.5px] text-faint">
          An openWakeWord model trained on "Hey Sutra". Choose the file here, or copy it into{" "}
          <span className="font-mono">{wake?.folder ?? "models\\wakeword"}</span> and switch the wake word off and on again.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <label className={cx("inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-lg px-3 text-[13px] text-muted ring-1 ring-inset ring-line hover:text-fg", busy === "upload" && "pointer-events-none opacity-60")}>
            {busy === "upload" ? <Loader2 className="size-3.5 animate-spin" /> : <Upload className="size-3.5" />} Choose .onnx file
            <input type="file" accept=".onnx" className="hidden" aria-label="Wake word model file"
              onChange={(e) => {
                const f = e.target.files?.[0];
                e.target.value = "";
                if (f) void upload(f);
              }} />
          </label>
          {wake?.custom_present && (
            <>
              <span className={cx("text-[11.5px]", wake.custom_frames ? "text-ok" : "text-warn")}>
                {wake.custom_frames ? "Installed" : "Installed, but not usable"}
              </span>
              <Button variant="ghost" className="h-7 px-2" onClick={() => void removeModel()} aria-label="Remove hey_sutra.onnx">
                <Trash2 className="size-3.5" />
              </Button>
            </>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 pt-1 text-[12px]">
          <span className="flex-1">Feature models (needed by any .onnx wake word)</span>
          {wake?.features_present ? (
            <span className="text-[11.5px] text-ok">Ready</span>
          ) : (
            <Button className="h-7" disabled={busy !== null} onClick={() => void download(["wake-features"])}>
              {busy === "wake-features" ? <Loader2 className="size-3.5 animate-spin" /> : <Download className="size-3.5" />} Download
            </Button>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 text-[12px]">
          <span className="flex-1">Test word "Hey Jarvis", to try the wake word now</span>
          {wake?.jarvis_present ? (
            <span className="text-[11.5px] text-ok">Ready</span>
          ) : (
            <Button className="h-7" disabled={busy !== null} onClick={() => void download(wake?.features_present ? ["wake-jarvis"] : ["wake-features", "wake-jarvis"])}>
              {busy?.includes("wake-jarvis") ? <Loader2 className="size-3.5 animate-spin" /> : <Download className="size-3.5" />} Download
            </Button>
          )}
        </div>
      </div>
      {(error || note) && <p className="text-[12px] text-muted">{error ?? note}</p>}
    </Section>
  );
}

// --- Guider AI & Models -----------------------------------------------------------------------
export function GuiderSection() {
  const { client, settings, projects } = useEngine();
  const api = useAurora();
  const { save, error } = useSave();
  const [slots, setSlots] = useState<SlotStatus[]>([]);
  const [apps, setApps] = useState<number | null>(null);
  const [rebuilding, setRebuilding] = useState(false);

  useEffect(() => {
    client.workers().then((w) => setSlots(w.slots)).catch(() => setSlots([]));
    api.apps().then((a) => setApps(a.apps)).catch(() => setApps(null));
  }, [client, api]);

  if (!settings) return null;
  const slotSelect = (key: "guider_slot" | "worker_fast_slot" | "worker_deep_slot" | "worker_fallback_slot", label: string, auto: string) => (
    <Field label={label}>
      <select className={inputCls} value={settings[key]} aria-label={label} onChange={(e) => void save({ [key]: e.target.value } as Partial<Settings>)}>
        <option value="">{auto}</option>
        {slots.map((s) => (
          <option key={s.id} value={s.id}>{s.label}</option>
        ))}
      </select>
    </Field>
  );

  const rebuild = async () => {
    setRebuilding(true);
    try {
      setApps((await api.rebuildApps()).apps);
    } finally {
      setRebuilding(false);
    }
  };

  return (
    <Section title="Guider AI & Models" body="Requests the HUD can't settle on this PC go to the Guider AI, which hands parts to faster or deeper workers.">
      <div className="grid grid-cols-2 gap-3">
        {slotSelect("guider_slot", "Guider AI", "Your primary Guide")}
        {slotSelect("worker_fast_slot", "Fast worker", "Pick automatically")}
        {slotSelect("worker_deep_slot", "Deep worker", "Pick automatically")}
        {slotSelect("worker_fallback_slot", "Fallback worker", "Pick automatically")}
      </div>
      <Row label="Web search" hint="Auto uses Tavily or Brave when you stored a key, and DuckDuckGo otherwise.">
        <select className={cx(inputCls, "w-40")} value={settings.search_provider} aria-label="Web search"
          onChange={(e) => void save({ search_provider: e.target.value as Settings["search_provider"] })}>
          <option value="auto">Auto</option>
          <option value="tavily">Tavily</option>
          <option value="brave">Brave</option>
          <option value="duckduckgo">DuckDuckGo</option>
        </select>
      </Row>
      <Row label="Project for HUD code requests" hint="Edits asked from the HUD happen here, with Revert in the report.">
        <select className={cx(inputCls, "w-48")} value={settings.aurora_project} aria-label="HUD project" onChange={(e) => void save({ aurora_project: e.target.value })}>
          <option value="">The one you used last</option>
          {projects.map((p) => (
            <option key={p.id} value={p.id}>{p.name}</option>
          ))}
        </select>
      </Row>
      <Row label="Installed apps Sutra can open" hint={apps === null ? "Not indexed yet" : `${apps} apps in the index`}>
        <Button onClick={() => void rebuild()} disabled={rebuilding}>
          {rebuilding ? <Loader2 className="size-3.5 animate-spin" /> : <RefreshCw className="size-3.5" />} Rescan
        </Button>
      </Row>
      {error && <p className="text-[12px] text-danger">{error}</p>}
    </Section>
  );
}

// --- Memory -----------------------------------------------------------------------------------
export function MemorySection() {
  const api = useAurora();
  const [text, setText] = useState("");
  const [items, setItems] = useState<Memory[]>([]);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .memories()
      .then((m) => {
        setText(m.text);
        setItems(m.memories);
      })
      .catch((e) => setError(msg(e)));
  }, [api]);

  const saveText = async () => {
    setSaving(true);
    setError(null);
    try {
      setItems((await api.saveMemoryText(text)).memories);
    } catch (e) {
      setError(msg(e));
    } finally {
      setSaving(false);
    }
  };

  const patch = async (id: string, p: Partial<Pick<Memory, "rule_text" | "enabled">>) => {
    try {
      const m = await api.updateMemory(id, p);
      setItems((list) => list.map((x) => (x.id === id ? m : x)));
    } catch (e) {
      setError(msg(e));
    }
  };

  const remove = async (id: string) => {
    try {
      await api.deleteMemory(id);
      setItems((list) => list.filter((x) => x.id !== id));
    } catch (e) {
      setError(msg(e));
    }
  };

  const add = async () => {
    try {
      const m = await api.addMemory("New note about how you like things done");
      setItems((list) => [...list, m]);
    } catch (e) {
      setError(msg(e));
    }
  };

  return (
    <Section title="Memory" body="Write about yourself and how you like things done. Sutra splits it into short notes and adds the relevant ones to its prompts.">
      <textarea
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={5}
        aria-label="About you"
        placeholder={"I'm Rishi. I reply in Hinglish to friends and in English at work.\nMy main project uses React and FastAPI.\nNever send anything without asking me."}
        className="w-full rounded-lg border border-line bg-raised p-2.5 text-[13px] outline-none focus:border-accent"
      />
      <div className="flex items-center gap-2">
        <Button variant="primary" onClick={() => void saveText()} disabled={saving}>
          {saving && <Loader2 className="size-3.5 animate-spin" />} Save and extract
        </Button>
        <Button variant="ghost" onClick={() => void add()}>
          <Plus className="size-3.5" /> Add a note
        </Button>
      </div>
      <div className="grid grid-cols-2 gap-2">
        {items.map((m) => (
          <div key={m.id} className={cx("rounded-lg border border-line bg-raised p-2.5", !m.enabled && "opacity-50")} data-testid="memory-card">
            <div className="mb-1 flex items-center gap-2">
              <span className="rounded bg-card px-1.5 py-0.5 text-[10.5px] text-muted">{m.category || "note"}</span>
              <span className="flex-1" />
              <Toggle label={`Use: ${m.rule_text}`} checked={m.enabled} onChange={(v) => void patch(m.id, { enabled: v })} />
              <button type="button" aria-label={`Delete: ${m.rule_text}`} onClick={() => void remove(m.id)} className="text-faint hover:text-danger">
                <Trash2 className="size-3.5" />
              </button>
            </div>
            <textarea
              key={m.updated_at + m.rule_text}
              defaultValue={m.rule_text}
              rows={2}
              aria-label="Memory text"
              onBlur={(e) => e.target.value.trim() && e.target.value.trim() !== m.rule_text && void patch(m.id, { rule_text: e.target.value.trim() })}
              className="w-full resize-none bg-transparent text-[12.5px] outline-none"
            />
          </div>
        ))}
      </div>
      {error && <p className="text-[12px] text-danger">{error}</p>}
    </Section>
  );
}

// --- Contacts ---------------------------------------------------------------------------------
export function ContactsSection() {
  const api = useAurora();
  const [list, setList] = useState<Contact[]>([]);
  const [name, setName] = useState("");
  const [phone, setPhone] = useState("");
  const [error, setError] = useState<string | null>(null);

  const reload = useCallback(() => {
    api.contacts().then(setList).catch((e) => setError(msg(e)));
  }, [api]);
  useEffect(reload, [reload]);

  const add = async () => {
    setError(null);
    try {
      await api.addContact({ name: name.trim(), phone: phone.trim() });
      setName("");
      setPhone("");
      reload();
    } catch (e) {
      setError(msg(e));
    }
  };

  const importVcf = async (file: File) => {
    setError(null);
    try {
      const r = await api.importContacts(await file.text());
      setError(`Imported ${r.imported} contact${r.imported === 1 ? "" : "s"}.`);
      reload();
    } catch (e) {
      setError(msg(e));
    }
  };

  return (
    <Section title="Contacts" body='Used for "Rahul ko WhatsApp karo". Stored only on this PC; numbers show masked.'>
      <div className="flex gap-2">
        <input className={inputCls} placeholder="Name" value={name} onChange={(e) => setName(e.target.value)} aria-label="Contact name" />
        <input className={cx(inputCls, "w-48")} placeholder="+91 98765 43210" value={phone} onChange={(e) => setPhone(e.target.value)} aria-label="Contact phone" />
        <Button onClick={() => void add()} disabled={!name.trim() || !phone.trim()}>Add</Button>
        <label className="inline-flex h-8 cursor-pointer items-center rounded-lg px-3 text-[13px] text-muted ring-1 ring-inset ring-line hover:text-fg">
          Import .vcf
          <input type="file" accept=".vcf,text/vcard" className="hidden" onChange={(e) => e.target.files?.[0] && void importVcf(e.target.files[0])} />
        </label>
      </div>
      <div className="max-h-48 space-y-1 overflow-y-auto">
        {list.map((c) => (
          <div key={c.id} className="flex items-center gap-2 rounded-lg bg-raised px-3 py-1.5 text-[12.5px]">
            <span className="flex-1">{c.name}</span>
            <span className="font-mono text-[11.5px] text-faint">{c.masked}</span>
            <button type="button" aria-label={`Delete ${c.name}`} onClick={() => void api.deleteContact(c.id).then(reload)} className="text-faint hover:text-danger">
              <Trash2 className="size-3.5" />
            </button>
          </div>
        ))}
      </div>
      {error && <p className="text-[12px] text-muted">{error}</p>}
    </Section>
  );
}

// --- Connectors & MCP -------------------------------------------------------------------------
export function ConnectorsSection() {
  const { client, settings } = useEngine();
  const api = useAurora();
  const { save } = useSave();
  const [google, setGoogle] = useState<{ configured: boolean; services: GoogleService[] } | null>(null);
  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const [servers, setServers] = useState<McpServer[]>([]);
  const [cached, setCached] = useState<CachedTool[]>([]);
  const [json, setJson] = useState("");
  const [hook, setHook] = useState({ name: "", url: "", secret: "", secret_header: "" });
  const [note, setNote] = useState<string | null>(null);

  const reload = useCallback(() => {
    api.google().then(setGoogle).catch(() => setGoogle(null));
    client.mcpServers().then(setServers).catch(() => setServers([]));
    api.cachedTools().then(setCached).catch(() => setCached([]));
  }, [api, client]);
  useEffect(reload, [reload]);

  const run = async (fn: () => Promise<unknown>, done?: string) => {
    setNote(null);
    try {
      await fn();
      if (done) setNote(done);
      reload();
    } catch (e) {
      setNote(msg(e));
    }
  };

  if (!settings) return null;
  return (
    <Section title="Connectors & MCP" body="Reading runs on its own. Anything that writes, like sending mail or creating an event, waits for your Send in the HUD. Keys are kept in Windows Credential Manager.">
      <div className="space-y-2 rounded-lg bg-raised p-3">
        <div className="text-[12.5px] font-medium">Google: Gmail, Calendar and Drive</div>
        {!google?.configured && (
          <>
            <p className="text-[11.5px] text-faint">Google needs your own OAuth client (Desktop app type) from Google Cloud Console. Sutra stores it in the vault.</p>
            <div className="flex gap-2">
              <input className={inputCls} placeholder="Client ID" value={clientId} onChange={(e) => setClientId(e.target.value)} aria-label="Google client ID" />
              <input className={inputCls} type="password" placeholder="Client secret" value={clientSecret} onChange={(e) => setClientSecret(e.target.value)} aria-label="Google client secret" />
              <Button disabled={!clientId.trim()} onClick={() => void run(() => api.setGoogleClient(clientId.trim(), clientSecret.trim()), "Saved. Connect a service below.")}>
                Save
              </Button>
            </div>
          </>
        )}
        {google?.services.map((s) => (
          <div key={s.service} className="flex items-center gap-2 text-[12.5px]">
            <span className="flex-1">{s.label}</span>
            <span className={cx("text-[11.5px]", s.connected ? "text-ok" : "text-faint")}>{s.connected ? "Connected" : s.pending ? "Waiting for the browser" : "Not connected"}</span>
            {s.connected ? (
              <Button variant="ghost" className="h-7" onClick={() => void run(() => api.disconnectGoogle(s.service))}>Disconnect</Button>
            ) : (
              <Button className="h-7" disabled={!s.client_set || s.pending} onClick={() => void run(() => api.connectGoogle(s.service), "Your browser opened Google's sign-in. Come back here when it says you can close it.")}>
                Connect
              </Button>
            )}
          </div>
        ))}
      </div>

      <Field label="Import MCP servers" hint='Paste a Claude Desktop style {"mcpServers": {...}} block. Keys in "env" go to the vault, not the database. New servers wait for your approval in the MCP Hub before they run.'>
        <textarea value={json} onChange={(e) => setJson(e.target.value)} rows={4} aria-label="MCP JSON"
          className="w-full rounded-lg border border-line bg-raised p-2 font-mono text-[11.5px] outline-none focus:border-accent" />
      </Field>
      <Button disabled={!json.trim()} onClick={() => void run(async () => {
        const r = await api.importMcp(json);
        setJson("");
        setNote(`Imported ${r.imported.map((i) => i.label).join(", ") || "nothing"}.`);
      })}>
        Import
      </Button>

      {servers.length > 0 && (
        <div className="space-y-1">
          {servers.map((s) => {
            const tools = cached.filter((t) => t.server === s.name);
            return (
              <div key={s.name} className="flex items-center gap-2 rounded-lg bg-raised px-3 py-1.5 text-[12.5px]">
                <span className="flex-1">{s.label}</span>
                <span className="text-[11px] text-faint">{tools.length ? `${tools.length} tools cached` : "Not discovered"}</span>
                <Button variant="ghost" className="h-7" disabled={!s.approved} onClick={() => void run(() => api.discoverMcp(s.name))}>Discover</Button>
              </div>
            );
          })}
        </div>
      )}

      <div className="space-y-2 rounded-lg bg-raised p-3">
        <div className="text-[12.5px] font-medium">Custom webhook</div>
        <div className="grid grid-cols-2 gap-2">
          <input className={inputCls} placeholder="Name, e.g. home_lights" value={hook.name} onChange={(e) => setHook({ ...hook, name: e.target.value })} aria-label="Webhook name" />
          <input className={inputCls} placeholder="https://example.com/hook" value={hook.url} onChange={(e) => setHook({ ...hook, url: e.target.value })} aria-label="Webhook URL" />
          <input className={inputCls} type="password" placeholder="Secret (optional)" value={hook.secret} onChange={(e) => setHook({ ...hook, secret: e.target.value })} aria-label="Webhook secret" />
          <input className={inputCls} placeholder="Header for the secret (default: Bearer)" value={hook.secret_header} onChange={(e) => setHook({ ...hook, secret_header: e.target.value })} aria-label="Secret header" />
        </div>
        <Button disabled={!hook.name.trim() || !hook.url.trim()} onClick={() => void run(async () => {
          await api.addWebhook({ name: hook.name.trim(), url: hook.url.trim(), secret: hook.secret || undefined, secret_header: hook.secret_header || undefined });
          setHook({ name: "", url: "", secret: "", secret_header: "" });
        }, "Webhook added. Calls to it wait for your Send.")}>
          Add webhook
        </Button>
      </div>

      <Row label="Stop idle MCP servers after" hint="Servers start when a request needs them.">
        <input key={settings.mcp_idle_seconds} type="number" min={10} max={600} className={cx(inputCls, "w-24")} defaultValue={settings.mcp_idle_seconds} aria-label="MCP idle seconds"
          onBlur={(e) => Number(e.target.value) !== settings.mcp_idle_seconds && void save({ mcp_idle_seconds: Number(e.target.value) })} />
      </Row>
      {note && <p className="text-[12px] text-muted">{note}</p>}
    </Section>
  );
}

// --- Downloads --------------------------------------------------------------------------------
export function AssetsList({ plan, progress }: { plan: AssetsPlan; progress: Record<string, string> }) {
  return (
    <div className="space-y-1">
      {plan.assets.map((a) => (
        <div key={a.id} className="flex items-center gap-2 rounded-lg bg-raised px-3 py-1.5 text-[12.5px]">
          <span className="min-w-0 flex-1 truncate">{a.label}</span>
          {a.note && <span className="hidden truncate text-[11px] text-faint md:inline">{a.note}</span>}
          <span className="font-mono text-[11px] text-faint">{a.size_mb ? `${a.size_mb} MB` : ""}</span>
          <span className={cx("w-28 text-right text-[11.5px]", a.installed ? "text-ok" : "text-muted")}>
            {a.installed ? "Ready" : progress[a.id] ?? (a.partial_mb ? `${a.partial_mb} MB so far` : plan.recommended.includes(a.id) ? "To download" : "Optional")}
          </span>
        </div>
      ))}
    </div>
  );
}

export function AuroraSettings() {
  return (
    <>
      <PerformanceSection />
      <VoiceControlsSection />
      <WakeWordSection />
      <GuiderSection />
      <MemorySection />
      <ContactsSection />
      <ConnectorsSection />
    </>
  );
}
