import {
  CheckCircle2,
  CircleDashed,
  HardDrive,
  Loader2,
  RefreshCw,
  ShieldCheck,
  Wrench,
} from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import type {
  DependencyStatus,
  DepsProgress,
  LlmStatus,
} from "../../lib/types";
import { useSave } from "../Desktop/DesktopSettings";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";
import { inputCls, Row, Section, Segmented, Slider } from "./controls";

const msg = (e: unknown) => (e instanceof Error ? e.message : String(e));

// --- Appearance ---------------------------------------------------------------------------------
export const ACCENTS: { value: string; label: string }[] = [
  { value: "#e2a84b", label: "Saffron" },
  { value: "#3fb8af", label: "Teal" },
  { value: "#4f8ff7", label: "Blue" },
  { value: "#3ccf91", label: "Green" },
  { value: "#f0576b", label: "Rose" },
  { value: "#9aa4b2", label: "Slate" },
];

export function AppearanceSection() {
  const { settings } = useEngine();
  const { save, error } = useSave();
  if (!settings) return null;
  const accent = settings.accent_color.toLowerCase();
  return (
    <>
      <Section title="Theme and colour" body="How Sutra AI looks on this PC.">
        <Row label="Theme" hint="System follows Windows light or dark mode.">
          <Segmented
            label="Theme"
            value={settings.theme}
            options={[
              { value: "system", label: "System" },
              { value: "dark", label: "Dark" },
              { value: "light", label: "Light" },
            ]}
            onChange={(v) => void save({ theme: v })}
          />
        </Row>
        <Row
          label="Accent colour"
          hint="Used for buttons, highlights and progress."
        >
          <div
            className="flex items-center gap-1.5"
            role="radiogroup"
            aria-label="Accent colour"
          >
            {ACCENTS.map((a) => (
              <button
                key={a.value}
                type="button"
                role="radio"
                aria-checked={accent === a.value}
                aria-label={a.label}
                title={a.label}
                onClick={() => void save({ accent_color: a.value })}
                className={cx(
                  "size-6 rounded-full transition-transform hover:scale-110",
                  accent === a.value &&
                    "ring-1 ring-fg ring-offset-2 ring-offset-[var(--color-canvas)]",
                )}
                style={{ background: a.value }}
              />
            ))}
            <label
              className="relative ml-1 grid size-6 cursor-pointer place-items-center overflow-hidden rounded-full border border-line"
              title="Custom colour"
            >
              <span className="text-[11px] text-muted">+</span>
              <input
                type="color"
                aria-label="Custom accent colour"
                value={accent}
                className="absolute inset-0 cursor-pointer opacity-0"
                onChange={(e) => void save({ accent_color: e.target.value })}
              />
            </label>
          </div>
        </Row>
      </Section>
      <Section title="Layout" body="Text size, spacing and motion.">
        <Row label="Font size" hint="Scales all text and controls.">
          <Slider
            label="Font size"
            value={settings.font_scale}
            min={0.85}
            max={1.25}
            step={0.05}
            format={(v) => `${Math.round(v * 100)}%`}
            onCommit={(v) => void save({ font_scale: v })}
          />
        </Row>
        <Row label="UI density" hint="How much space sits around controls.">
          <Segmented
            label="UI density"
            value={settings.ui_density}
            options={[
              { value: "compact", label: "Compact" },
              { value: "comfortable", label: "Comfortable" },
              { value: "spacious", label: "Spacious" },
            ]}
            onChange={(v) => void save({ ui_density: v })}
          />
        </Row>
        <Row
          label="Animations"
          hint="Reduced keeps short fades. Off stops all motion."
        >
          <Segmented
            label="Animations"
            value={settings.animations}
            options={[
              { value: "full", label: "Full" },
              { value: "reduced", label: "Reduced" },
              { value: "off", label: "Off" },
            ]}
            onChange={(v) => void save({ animations: v })}
          />
        </Row>
        {error && <p className="text-[12px] text-danger">{error}</p>}
      </Section>
    </>
  );
}

// --- Sutra AI Engine ----------------------------------------------------------------------------
export function EngineSection() {
  const { client, settings, llm } = useEngine();
  const { save, error } = useSave();
  const [status, setStatus] = useState<LlmStatus | null>(llm);
  const [result, setResult] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    client
      .llm()
      .then(setStatus)
      .catch(() => {});
  }, [client, llm]);

  const test = async () => {
    setBusy(true);
    setResult(null);
    try {
      const r = await client.testLlm();
      setResult(`Sutra AI Core answered in ${r.usage.latency_ms} ms.`);
      setStatus(r.status);
    } catch (e) {
      setResult(msg(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <Section
        title="Sutra AI Core"
        body="Runs on this PC and reads logs and diffs so paid models get a short report. It loads only when needed."
      >
        <div className="flex items-center gap-2 text-[12.5px]">
          <span
            className={cx(
              "size-2 shrink-0 rounded-full",
              status?.running
                ? "bg-ok"
                : status?.available
                  ? "bg-faint"
                  : "bg-warn",
            )}
          />
          <span className="min-w-0 truncate">
            {status?.running
              ? `Running, ${status.plan?.threads} threads, ${status.plan?.gpu_layers} GPU layers`
              : status?.available
                ? "Ready, not loaded"
                : (status?.reason ?? "Checking…")}
          </span>
          <div className="ml-auto flex shrink-0 gap-1">
            <Button
              variant="ghost"
              onClick={() => void test()}
              disabled={busy || !status?.available}
            >
              {busy && <Loader2 className="size-4 animate-spin" />} Test
            </Button>
            <Button
              variant="ghost"
              disabled={!status?.running}
              onClick={async () => setStatus(await client.unloadLlm())}
            >
              Unload now
            </Button>
          </div>
        </div>
        {result && (
          <div className="rounded-lg border border-line bg-raised px-3 py-2 text-[12px] break-words text-muted">
            {result}
          </div>
        )}
      </Section>
      {settings && (
        <>
          <Section title="Responses" body="How Sutra AI Core answers.">
            <Row
              label="Response style"
              hint="Concise answers in a few lines; detailed explains more."
            >
              <Segmented
                label="Response style"
                value={settings.response_style}
                options={[
                  { value: "concise", label: "Concise" },
                  { value: "balanced", label: "Balanced" },
                  { value: "detailed", label: "Detailed" },
                ]}
                onChange={(v) => void save({ response_style: v })}
              />
            </Row>
            <Row
              label="Temperature"
              hint="Lower is steadier and more exact, higher is more varied."
            >
              <Slider
                label="Temperature"
                value={settings.llm_temperature}
                min={0}
                max={1.2}
                step={0.05}
                format={(v) => v.toFixed(2)}
                onCommit={(v) => void save({ llm_temperature: v })}
              />
            </Row>
            <Row
              label="Context length"
              hint="How much text it reads at once. Auto follows the model profile."
            >
              <select
                className={cx(inputCls, "w-36")}
                aria-label="Context length"
                value={settings.llm_ctx_size}
                onChange={(e) =>
                  void save({ llm_ctx_size: Number(e.target.value) })
                }
              >
                <option value={0}>Auto</option>
                {[1024, 2048, 3072, 4096].map((n) => (
                  <option key={n} value={n}>
                    {n.toLocaleString("en-US")} tokens
                  </option>
                ))}
              </select>
            </Row>
          </Section>
          <Section
            title="Memory and speed"
            body="When Sutra AI Core unloads and how much of it runs on the graphics card."
          >
            <Row
              label="Unload after idle"
              hint="Auto follows the model profile."
            >
              <select
                className={cx(inputCls, "w-36")}
                aria-label="Unload after idle"
                value={settings.llm_cooldown_seconds}
                onChange={(e) =>
                  void save({ llm_cooldown_seconds: Number(e.target.value) })
                }
              >
                <option value={0}>Auto</option>
                {[15, 20, 30, 45, 60].map((n) => (
                  <option key={n} value={n}>
                    {n} seconds
                  </option>
                ))}
              </select>
            </Row>
            <Row
              label="GPU layers"
              hint="Leave blank to size it from free graphics memory."
            >
              <input
                key={String(settings.llm_gpu_layers)}
                className={cx(inputCls, "w-36")}
                type="number"
                min={0}
                aria-label="GPU layers"
                placeholder="Auto"
                defaultValue={
                  typeof settings.llm_gpu_layers === "number"
                    ? settings.llm_gpu_layers
                    : ""
                }
                onBlur={(e) => {
                  const next =
                    e.target.value === "" ? "auto" : Number(e.target.value);
                  if (next !== (settings.llm_gpu_layers ?? "auto"))
                    void save({ llm_gpu_layers: next });
                }}
              />
            </Row>
            {error && <p className="text-[12px] text-danger">{error}</p>}
          </Section>
        </>
      )}
    </>
  );
}

// --- Voice & Speech: speed and devices ----------------------------------------------------------
interface Mic {
  id: string;
  label: string;
}

async function listMicrophones(): Promise<Mic[]> {
  if (!navigator.mediaDevices?.enumerateDevices) return [];
  const all = await navigator.mediaDevices.enumerateDevices();
  return all
    .filter(
      (d) =>
        d.kind === "audioinput" &&
        d.deviceId &&
        d.deviceId !== "default" &&
        d.deviceId !== "communications",
    )
    .map((d, i) => ({
      id: d.deviceId,
      label: d.label || `Microphone ${i + 1}`,
    }));
}

export function SpeechSection() {
  const { settings } = useEngine();
  const { save, error } = useSave();
  const [mics, setMics] = useState<Mic[] | null>(null);

  const reload = useCallback(() => {
    listMicrophones()
      .then(setMics)
      .catch(() => setMics([]));
  }, []);
  useEffect(() => {
    reload();
    const md = navigator.mediaDevices;
    md?.addEventListener?.("devicechange", reload);
    return () => md?.removeEventListener?.("devicechange", reload);
  }, [reload]);

  if (!settings) return null;
  const saved = settings.mic_device_id;
  const missing = saved && mics && !mics.some((m) => m.id === saved);
  return (
    <Section
      title="Speech and devices"
      body="How fast Sutra AI speaks, and which microphone it listens to."
    >
      <Row label="Speech speed" hint="Applies to every spoken reply.">
        <Slider
          label="Speech speed"
          value={settings.speech_rate}
          min={0.75}
          max={1.5}
          step={0.05}
          format={(v) => `${v.toFixed(2)}×`}
          onCommit={(v) => void save({ speech_rate: v })}
        />
      </Row>
      <Row
        label="Microphone"
        hint={
          mics && mics.length === 0
            ? "No microphone found."
            : "Used for voice input and the wake word."
        }
      >
        <select
          className={cx(inputCls, "w-56")}
          aria-label="Microphone"
          value={saved}
          onChange={(e) => void save({ mic_device_id: e.target.value })}
        >
          <option value="">System default</option>
          {(mics ?? []).map((m) => (
            <option key={m.id} value={m.id}>
              {m.label}
            </option>
          ))}
          {missing && (
            <option value={saved}>Saved microphone (not connected)</option>
          )}
        </select>
      </Row>
      <Row
        label="Speaker"
        hint="Spoken replies play on the Windows default output. Change it in Windows sound settings."
      >
        <span className="text-[12.5px] text-muted">Windows default</span>
      </Row>
      {error && <p className="text-[12px] text-danger">{error}</p>}
    </Section>
  );
}

// --- Dependencies & Storage ---------------------------------------------------------------------
function mb(n: number): string {
  return n >= 1024 ? `${(n / 1024).toFixed(1)} GB` : `${Math.round(n)} MB`;
}

export function DependenciesSection({
  onAdvanced,
}: {
  onAdvanced: () => void;
}) {
  const { client, subscribe } = useEngine();
  const [status, setStatus] = useState<DependencyStatus | null>(null);
  const [progress, setProgress] = useState<DepsProgress | null>(null);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState<"verify" | null>(null);

  const reload = useCallback(() => {
    client
      .dependencies()
      .then((s) => {
        setStatus(s);
        setProgress(s.running ? s.progress : null);
      })
      .catch((e) => setNote({ ok: false, text: msg(e) }));
  }, [client]);
  useEffect(reload, [reload]);
  useEffect(
    () =>
      subscribe((m) => {
        if (m.type === "deps.progress") setProgress(m);
        if (m.type === "deps.done") {
          setProgress(null);
          setStatus(m.status);
          setNote(
            m.ok
              ? { ok: true, text: "Every component is installed and checked." }
              : m.cancelled
                ? null
                : { ok: false, text: m.error ?? "The install did not finish." },
          );
        }
      }),
    [subscribe],
  );

  const verify = async () => {
    setBusy("verify");
    setNote(null);
    try {
      const r = await client.verifyDependencies();
      setStatus(r.status);
      setNote(
        r.ok
          ? { ok: true, text: "All files check out." }
          : { ok: false, text: r.problems.join(" ") },
      );
    } catch (e) {
      setNote({ ok: false, text: msg(e) });
    } finally {
      setBusy(null);
    }
  };
  const reinstall = async () => {
    setNote(null);
    setProgress({
      type: "deps.progress",
      step: "Preparing",
      file: "",
      percent: 0,
      status: "starting",
    });
    try {
      await client.installDependencies(true);
    } catch (e) {
      setProgress(null);
      setNote({ ok: false, text: msg(e) });
    }
  };
  const cancel = async () => {
    try {
      await client.cancelDependencies();
    } catch (e) {
      setNote({ ok: false, text: msg(e) });
    }
  };

  const running = progress !== null;
  return (
    <>
      <Section
        title="Installed components"
        body="What Sutra AI needs on this PC, and whether each part is in place."
      >
        {status ? (
          <ul className="space-y-1.5" data-testid="deps-components">
            {status.components.map((c) => (
              <li
                key={c.id}
                className="flex items-center gap-2.5 rounded-xl border border-line bg-raised/60 px-3 py-2"
              >
                {c.installed ? (
                  <CheckCircle2 className="size-4 shrink-0 text-ok" />
                ) : (
                  <CircleDashed
                    className={cx(
                      "size-4 shrink-0",
                      c.required ? "text-warn" : "text-faint",
                    )}
                  />
                )}
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 text-[13px]">
                    {c.label}
                    {!c.required && (
                      <span className="text-[11px] text-faint">optional</span>
                    )}
                  </div>
                  <div className="truncate text-[11.5px] text-muted">
                    {c.detail}
                  </div>
                </div>
                <span
                  className={cx(
                    "text-[11.5px]",
                    c.installed
                      ? "text-ok"
                      : c.required
                        ? "text-warn"
                        : "text-faint",
                  )}
                >
                  {c.installed ? "Installed" : "Missing"}
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <div className="flex items-center gap-2 text-[12.5px] text-muted">
            <Loader2 className="size-4 animate-spin" /> Checking…
          </div>
        )}
        {running && (
          <div className="space-y-1.5" data-testid="deps-progress">
            <div className="flex justify-between text-[12px]">
              <span className="text-muted">{progress.step}…</span>
              <span className="font-mono text-[11.5px] text-faint">
                {Math.round(progress.percent)}%
              </span>
            </div>
            <div className="h-1 overflow-hidden rounded-full bg-white/[0.06]">
              <div
                className="h-full rounded-full bg-accent transition-[width] duration-300"
                style={{ width: `${progress.percent}%` }}
              />
            </div>
          </div>
        )}
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="subtle"
            disabled={running || busy !== null}
            onClick={() => void verify()}
          >
            {busy === "verify" ? (
              <Loader2 className="size-3.5 animate-spin" />
            ) : (
              <ShieldCheck className="size-3.5" />
            )}{" "}
            Re-verify
          </Button>
          <Button
            variant="subtle"
            disabled={running || busy !== null}
            onClick={() => void reinstall()}
          >
            <RefreshCw className="size-3.5" /> Re-install
          </Button>
          {running && (
            <Button variant="ghost" onClick={() => void cancel()}>
              Cancel
            </Button>
          )}
          <Button
            variant="ghost"
            className="ml-auto"
            onClick={onAdvanced}
            disabled={running}
          >
            <Wrench className="size-3.5" /> Advanced setup
          </Button>
        </div>
        {note && (
          <p
            role={note.ok ? undefined : "alert"}
            className={cx("text-[12px]", note.ok ? "text-ok" : "text-danger")}
          >
            {note.text}
          </p>
        )}
      </Section>
      {status && (
        <Section title="Storage" body="Where the downloaded files live.">
          <Row
            label="Data folder"
            hint={
              <span className="font-mono break-all select-text">
                {status.data_dir}
              </span>
            }
          >
            <HardDrive className="size-4 text-faint" />
          </Row>
          {status.storage.map((s) => (
            <Row
              key={s.id}
              label={s.label}
              hint={
                <span className="font-mono break-all select-text">
                  {s.path}
                </span>
              }
            >
              <span className="font-mono text-[12px] text-muted">
                {mb(s.mb)}
              </span>
            </Row>
          ))}
          <Row
            label="Download source"
            hint={
              status.manifest_configured
                ? "Your manifest.json."
                : `Built-in sources. To use your own manifest.json, set ${status.manifest_key} in ${status.manifest_file}.`
            }
          >
            <span className="text-[12.5px] text-muted">
              {status.manifest_configured ? "Manifest" : "Built-in"}
            </span>
          </Row>
          {status.verified_at && (
            <p className="text-[11.5px] text-faint">
              Last checked{" "}
              {new Date(status.verified_at * 1000).toLocaleString()}.
            </p>
          )}
        </Section>
      )}
    </>
  );
}
