import { motion } from "framer-motion";
import { CheckCircle2, CircleDashed, Cpu, Download, Loader2, OctagonX, XCircle } from "lucide-react";
import { Fragment, useCallback, useEffect, useMemo, useState } from "react";

import sutraLoader from "../../assets/sutra-loader.gif";
import { auroraApi, type AssetsPlan } from "../../lib/aurora";
import type { Requirement, SetupProgress, SetupState } from "../../lib/types";
import { AssetsList } from "../Aurora/AuroraSettings";
import { Toggle } from "../Settings/controls";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx, formatBytes } from "../ui";

const ICON = {
  ok: <CheckCircle2 className="size-4 text-ok" />,
  not_needed: <CheckCircle2 className="size-4 text-faint" />,
  missing: <CircleDashed className="size-4 text-warn" />,
  error: <XCircle className="size-4 text-danger" />,
} as const;

export function percentOf(p?: SetupProgress): number | null {
  const d = p?.download;
  if (!d) return null;
  if (d.percent !== null && d.percent !== undefined) return Math.max(0, Math.min(100, d.percent));
  return null;
}

export function RequirementRow({
  req,
  progress,
  onInstall,
}: {
  req: Requirement;
  progress?: SetupProgress;
  onInstall?: (id: string) => void;
}) {
  const pct = percentOf(progress);
  const busy = progress && !["ok", "error", "cancelled"].includes(progress.status);
  return (
    <li className="rounded-lg border border-line bg-raised/50 px-3 py-2.5 overflow-hidden" data-testid={`req-${req.id}`}>
      <div className="flex items-center gap-2.5">
        {busy ? <Loader2 className="size-4 animate-spin text-accent-soft" /> : ICON[req.status]}
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 text-[13px] font-medium">
            {req.label}
            {!req.required && <span className="text-[11px] font-normal text-faint">optional</span>}
          </div>
          <div className="truncate text-[12px] text-muted">{progress?.message ?? req.detail}</div>
        </div>
        {progress?.status === "error" && <span className="text-[12px] text-danger">failed</span>}
        {onInstall && !req.required && !busy && (req.status === "missing" || req.status === "error") && (
          <button
            type="button"
            onClick={() => onInstall(req.id)}
            className="h-7 shrink-0 rounded-md px-2 text-[12px] font-medium text-accent-soft ring-1 ring-accent/30 hover:bg-accent/10"
          >
            Install
          </button>
        )}
      </div>
      {progress?.download && (
        <div className="mt-2">
          <div className="h-1.5 overflow-hidden rounded-full bg-line" role="progressbar" aria-valuenow={pct ?? undefined}>
            <motion.div
              className={cx("h-full rounded-full bg-accent", pct === null && "w-1/3 animate-pulse")}
              animate={pct === null ? undefined : { width: `${pct}%` }}
              transition={{ ease: "easeOut", duration: 0.3 }}
            />
          </div>
          <div className="mt-1 flex justify-between font-mono text-[11px] text-faint">
            <span>
              {formatBytes(progress.download.downloaded)}
              {progress.download.total ? ` of ${formatBytes(progress.download.total)}` : ""}
              {pct !== null ? ` · ${pct.toFixed(1)}%` : ""}
            </span>
            <span>{progress.download.speed_mbps > 0 ? `${progress.download.speed_mbps.toFixed(1)} MB/s` : ""}</span>
          </div>
        </div>
      )}
    </li>
  );
}

/** Sutra's looping emblem, shown centred directly above the local model's download bar. */
export function SutraLoader({ active }: { active: boolean }) {
  return (
    <li className="flex justify-center py-1" aria-hidden={!active}>
      <img
        src={sutraLoader}
        alt={active ? "Sutra is setting up" : "Sutra"}
        width={288}
        height={162}
        draggable={false}
        className="sutra-loader"
        data-testid="sutra-loader"
      />
    </li>
  );
}

/**
 * The voice and model files the Aurora HUD uses: whisper, Piper and its voices, and Sutra AI Core
 * matched to the performance profile. Downloads resume and are checked against SHA-256.
 */
export function AssetsStep() {
  const { client, subscribe, setSettings } = useEngine();
  const api = useMemo(() => auroraApi(client), [client]);
  const [plan, setPlan] = useState<AssetsPlan | null>(null);
  const [progress, setProgress] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);

  const reload = useCallback(() => {
    api.assets().then(setPlan).catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }, [api]);

  useEffect(() => {
    reload();
    return subscribe((m) => {
      if (m.type === "assets.progress") {
        const text = m.total_mb ? `${Math.round(((m.done_mb ?? 0) / m.total_mb) * 100)}%` : m.status === "ok" ? "Ready" : m.status === "error" ? "Failed" : "Working";
        setProgress((p) => ({ ...p, [m.id]: text }));
        if (m.status === "error") setError(m.message);
      } else if (m.type === "assets.done") {
        setProgress({});
        reload();
      }
    });
  }, [reload, subscribe]);

  if (!plan) return null;
  const skip = async (v: boolean) => {
    setSettings(await client.updateSettings({ skip_local_llm: v }));
    reload();
  };
  const start = async () => {
    setError(null);
    try {
      await api.installAssets();
      reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="space-y-2 rounded-lg border border-line px-3 py-3 overflow-hidden" data-testid="assets-step">
      <div className="flex items-center gap-3">
        <div className="min-w-0 flex-1">
          <div className="text-[13px] font-medium">Voice and AI files</div>
          <div className="text-[12px] text-muted">Speech to text, voice replies and Sutra AI Core, picked for this PC.</div>
        </div>
        {plan.installing ? (
          <Button variant="danger" onClick={() => void api.cancelAssets().then(reload)}>Stop</Button>
        ) : (
          <Button variant="primary" disabled={plan.recommended.length === 0} onClick={() => void start()}>
            <Download className="size-4" /> {plan.recommended.length ? `Download ${Math.round(plan.download_mb)} MB` : "All ready"}
          </Button>
        )}
      </div>
      <label className="flex items-center justify-between gap-3 rounded-lg bg-raised px-3 py-2 text-[12.5px]">
        <span>
          Skip Local LLM (Use Cloud Guider AI Only)
          <span className="block text-[11px] text-faint">Leaves out the 2 to 2.8 GB model. Requests that need AI go to your cloud Guider.</span>
        </span>
        <Toggle label="Skip Local LLM" checked={plan.skip_local_llm} onChange={(v) => void skip(v)} />
      </label>
      <AssetsList plan={plan} progress={progress} />
      {error && <p className="text-[12px] text-danger">{error}</p>}
    </div>
  );
}

/** First-run wizard: checks runtimes, the local model and tools; downloads what's missing with live progress. */
export function SetupWizard({ onClose, force = false }: { onClose: () => void; force?: boolean }) {
  const { client, setupProgress, subscribe, settings } = useEngine();
  const [state, setState] = useState<SetupState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [url, setUrl] = useState("");
  const [sha, setSha] = useState("");

  const refresh = useCallback(async () => {
    try {
      const s = await client.setup();
      setState(s);
      setUrl((u) => u || s.llm_url);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, [client]);

  useEffect(() => {
    refresh();
    return subscribe((msg) => {
      if (msg.type === "setup.done") refresh();
    });
  }, [refresh, subscribe]);

  useEffect(() => {
    if (settings?.llm_sha256) setSha((v) => v || String(settings.llm_sha256));
  }, [settings]);

  const install = async (ids?: string[]) => {
    setError(null);
    try {
      if (url && state && url !== state.llm_url) {
        await client.updateSettings({ llm_url: url.trim(), llm_sha256: sha.trim() });
      } else if (sha.trim() !== String(settings?.llm_sha256 ?? "")) {
        await client.updateSettings({ llm_sha256: sha.trim() });
      }
      await client.install(ids);
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  const finish = async () => {
    await client.completeSetup().catch(() => {});
    onClose();
  };

  if (!state) {
    return (
      <Backdrop>
        <div className="flex items-center gap-2 text-[13px] text-muted">
          <Loader2 className="size-4 animate-spin" /> Checking this PC…
        </div>
      </Backdrop>
    );
  }

  const hw = state.hardware;
  const installing = state.installing;
  // Voice input is opt-in: it has its own Install button and isn't part of "Install missing".
  const missing = state.requirements.filter((r) => (r.status === "missing" || r.status === "error") && r.id !== "voice");

  return (
    <Backdrop>
      <motion.div
        initial={{ opacity: 0, y: 12, scale: 0.98 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        className="sutra-obsidian flex max-h-[90vh] w-[620px] flex-col overflow-hidden rounded-2xl"
        role="dialog"
        aria-label="Setup"
      >
        <div className="border-b border-line px-5 py-4">
          <div className="text-[16px] font-semibold">{force ? "Verify and repair" : "Set up Sutra"}</div>
          <div className="mt-1 text-[12.5px] text-muted">
            Everything is kept in Sutra's data folder on this PC. Downloads resume if the connection drops.
          </div>
          <div className="mt-3 flex flex-wrap gap-3 font-mono text-[11px] text-faint">
            <span className="flex items-center gap-1">
              <Cpu className="size-3.5" /> {hw.physical_cores} cores
            </span>
            <span>{formatBytes(hw.total_ram_mb * 1024 * 1024)} RAM</span>
            <span>{hw.gpus.length ? `${hw.gpus[0].name} · ${formatBytes(hw.free_vram_mb * 1024 * 1024)} free VRAM` : "no NVIDIA GPU found, CPU mode"}</span>
          </div>
        </div>

        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-5 py-4">
          <ul className="space-y-2">
            {state.requirements.map((r) => (
              <Fragment key={r.id}>
                {r.id === "model" && <SutraLoader active={Boolean(setupProgress.model) || installing} />}
                <RequirementRow req={r} progress={setupProgress[r.id]} onInstall={installing ? undefined : (id) => void install([id])} />
              </Fragment>
            ))}
          </ul>

          <AssetsStep />

          {state.model_presets?.length ? (
            <label className="block text-[12.5px]">
              <span className="text-[11.5px] text-faint">Sutra AI Core (runs only while Sutra needs it)</span>
              <select
                aria-label="Local model"
                value={state.model_presets?.find((p) => p.url === url)?.id ?? "custom"}
                onChange={(e) => {
                  const preset = state.model_presets?.find((p) => p.id === e.target.value);
                  if (preset) {
                    setUrl(preset.url);
                    setSha("");
                  }
                }}
                className="mt-1 h-8 w-full rounded-lg border border-line bg-raised px-2 text-[12.5px] outline-none focus:border-accent"
              >
                {state.model_presets.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.label}
                    {p.id === state.recommended_preset ? " (recommended for this PC)" : ""}
                  </option>
                ))}
                <option value="custom" disabled>
                  Your own GGUF (set below)
                </option>
              </select>
            </label>
          ) : null}

          <details className="rounded-lg border border-line px-3 py-2 text-[12.5px] overflow-hidden">
            <summary className="cursor-pointer text-muted">Use your own fine-tuned GGUF</summary>
            <div className="mt-2 space-y-2">
              <label className="block">
                <span className="text-[11.5px] text-faint">GGUF download link</span>
                <input
                  value={url}
                  onChange={(e) => setUrl(e.target.value)}
                  className="mt-1 h-8 w-full rounded-lg border border-line bg-raised px-2 font-mono text-[12px] outline-none focus:border-accent"
                />
              </label>
              <label className="block">
                <span className="text-[11.5px] text-faint">SHA-256 (optional; Hugging Face files are checked automatically)</span>
                <input
                  value={sha}
                  onChange={(e) => setSha(e.target.value)}
                  className="mt-1 h-8 w-full rounded-lg border border-line bg-raised px-2 font-mono text-[12px] outline-none focus:border-accent"
                />
              </label>
            </div>
          </details>

          {error && (
            <div className="flex items-start gap-2 rounded-lg bg-danger/10 px-3 py-2 text-[12.5px] text-danger">
              <OctagonX className="mt-0.5 size-4 shrink-0" />
              {error}
            </div>
          )}
        </div>

        <div className="flex items-center gap-2 border-t border-line px-5 py-3">
          {installing ? (
            <Button variant="danger" onClick={() => client.cancelInstall().then(refresh)}>
              Cancel
            </Button>
          ) : (
            <Button variant="primary" disabled={missing.length === 0} onClick={() => install()}>
              <Download className="size-4" /> {missing.length ? `Install ${missing.length} missing` : "Nothing to install"}
            </Button>
          )}
          <Button variant="ghost" onClick={refresh} disabled={installing}>
            Check again
          </Button>
          <div className="ml-auto" />
          <Button variant={state.ready ? "primary" : "ghost"} disabled={installing} onClick={finish}>
            {state.ready ? "Finish" : "Skip for now"}
          </Button>
        </div>
      </motion.div>
    </Backdrop>
  );
}

function Backdrop({ children }: { children: React.ReactNode }) {
  return <div className="fixed inset-0 z-40 grid place-items-center bg-black/60 backdrop-blur-sm">{children}</div>;
}
