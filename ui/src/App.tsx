import { useEffect, useMemo, useState } from "react";

import { AuroraHUD } from "./components/Aurora/AuroraHUD";
import { AuroraSettings } from "./components/Aurora/AuroraSettings";
import { WakeListener } from "./components/Aurora/WakeListener";
import { ApprovalModal } from "./components/ApprovalModal/ApprovalModal";
import { CaptureOverlay } from "./components/Desktop/CaptureOverlay";
import { DesktopSettings } from "./components/Desktop/DesktopSettings";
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
import { SetupWizard } from "./components/Setup/SetupWizard";
import { AppShell, type View } from "./components/Shell/AppShell";
import { ConnectScreen } from "./components/Shell/ConnectScreen";
import { EngineProvider, useEngine } from "./components/Shell/EngineProvider";
import { EngineClient } from "./lib/api";
import { windowKind, type WindowKind } from "./lib/desktop";
import { watchEngine } from "./lib/engine";
import type { EngineInfo } from "./lib/types";

const ENABLED: View[] = ["playground", "dashboard", "board", "arena", "mcp", "settings"];

function Workspace({ warnings }: { warnings: string[] }) {
  const { settings } = useEngine();
  const [view, setView] = useState<View>("playground");
  const [wizard, setWizard] = useState<"auto" | "repair" | null>(null);

  // First run: open the setup wizard until the user finishes or skips it.
  useEffect(() => {
    if (settings && !settings.setup_complete) setWizard((w) => w ?? "auto");
  }, [settings]);

  return (
    <>
      <AppShell warnings={warnings} view={view} enabled={ENABLED} onNavigate={setView}>
        {view === "settings" ? (
          <SettingsPage onRepair={() => setWizard("repair")} extra={<><AuroraSettings /><DesktopSettings /></>} />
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
      {wizard && <SetupWizard force={wizard === "repair"} onClose={() => setWizard(null)} />}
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
      {kind === "main" ? <Workspace warnings={info.warnings} /> : <Companion kind={kind} />}
    </EngineProvider>
  );
}
