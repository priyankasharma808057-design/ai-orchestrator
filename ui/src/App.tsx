import { AnimatePresence } from "framer-motion";
import { useCallback, useEffect, useMemo, useState } from "react";

import { AuroraHUD } from "./components/Aurora/AuroraHUD";
import { WakeListener } from "./components/Aurora/WakeListener";
import { ApprovalModal } from "./components/ApprovalModal/ApprovalModal";
import { CaptureOverlay } from "./components/Desktop/CaptureOverlay";
import { DesktopSync } from "./components/Desktop/DesktopSync";
import { FloatingHUD } from "./components/Desktop/FloatingHUD";
import { QuickBar } from "./components/Desktop/QuickBar";
import { TrayPanel } from "./components/Desktop/TrayPanel";
import { ModelArena } from "./components/Arena/ModelArena";
import { TheBoard } from "./components/Board/TheBoard";
import { Dashboard } from "./components/Dashboard/Dashboard";
import { MCPHub } from "./components/Hub/MCPHub";
import { Playground } from "./components/Playground/Playground";
import { SettingsPage } from "./components/Settings/SettingsPage";
import { FirstRunScreen } from "./components/Setup/FirstRunScreen";
import { SetupWizard } from "./components/Setup/SetupWizard";
import { Appearance } from "./components/Shell/Appearance";
import { AppShell, type View } from "./components/Shell/AppShell";
import { ConnectScreen } from "./components/Shell/ConnectScreen";
import { EngineProvider, useEngine } from "./components/Shell/EngineProvider";
import { EngineClient } from "./lib/api";
import { windowKind, type WindowKind } from "./lib/desktop";
import { watchEngine } from "./lib/engine";
import type { DependencyStatus, EngineInfo } from "./lib/types";

const ENABLED: View[] = ["playground", "dashboard", "board", "arena", "mcp", "settings"];

function Workspace({ warnings }: { warnings: string[] }) {
  const { client, settings, subscribe } = useEngine();
  const [view, setView] = useState<View>("playground");
  const [wizard, setWizard] = useState<"repair" | null>(null);
  // undefined: still asking the engine; null: the engine has no dependency check (older engine).
  const [deps, setDeps] = useState<DependencyStatus | null | undefined>(undefined);

  const refreshDeps = useCallback(() => {
    client
      .dependencies()
      .then(setDeps)
      .catch(() => setDeps(null));
  }, [client]);
  useEffect(refreshDeps, [refreshDeps]);
  useEffect(
    () =>
      subscribe((m) => {
        if (m.type === "deps.done") setDeps(m.status);
      }),
    [subscribe],
  );

  // First run, or a required part of Sutra AI is missing: the minimal setup screen covers the app.
  const needsSetup = settings ? !settings.setup_complete : false;
  const firstRun =
    deps === undefined ? needsSetup : deps !== null && (deps.running || !deps.ready || needsSetup || deps.setup_complete === false);

  return (
    <>
      <AppShell warnings={warnings} view={view} enabled={ENABLED} onNavigate={setView}>
        {view === "settings" ? (
          <SettingsPage onRepair={() => setWizard("repair")} />
        ) : view === "dashboard" ? (
          <Dashboard />
        ) : view === "board" ? (
          <TheBoard />
        ) : view === "arena" ? (
          <ModelArena />
        ) : view === "mcp" ? (
          <MCPHub />
        ) : (
          <Playground />
        )}
      </AppShell>
      {wizard && <SetupWizard force onClose={() => setWizard(null)} />}
      <AnimatePresence>{firstRun && <FirstRunScreen key="first-run" status={deps ?? null} onReady={refreshDeps} />}</AnimatePresence>
      <ApprovalModal />
      <DesktopSync onOpenPlayground={() => setView("playground")} />
      <WakeListener />
    </>
  );
}

function Companion({ kind }: { kind: Exclude<WindowKind, "main" | "capture"> }) {
  if (kind === "aurora") return <AuroraHUD />;
  return kind === "hud" ? <FloatingHUD /> : kind === "quickbar" ? <QuickBar /> : <TrayPanel />;
}

export default function App({ kind = windowKind() }: { kind?: WindowKind }) {
  const [info, setInfo] = useState<EngineInfo>({ status: "starting" });
  useEffect(() => (kind === "capture" ? undefined : watchEngine(setInfo)), [kind]);

  const client = useMemo(
    () => (info.status === "ready" ? new EngineClient(info.port, info.token) : null),
    [info],
  );

  // The capture overlay only draws a box; the shell does the capture.
  if (kind === "capture") return <CaptureOverlay />;
  if (info.status !== "ready" || !client) {
    // Companion windows stay empty until the engine is up; the main window explains what is happening.
    return kind === "main" ? <ConnectScreen info={info} onConnect={setInfo} /> : null;
  }

  return (
    <EngineProvider client={client} dataDir={info.data_dir}>
      <Appearance main={kind === "main"}>
        {kind === "main" ? <Workspace warnings={info.warnings} /> : <Companion kind={kind} />}
      </Appearance>
    </EngineProvider>
  );
}
