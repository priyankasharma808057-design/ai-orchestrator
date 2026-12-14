import { useEffect, useMemo, useState } from "react";

import { ApprovalModal } from "./components/ApprovalModal/ApprovalModal";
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
      {wizard && <SetupWizard force={wizard === "repair"} onClose={() => setWizard(null)} />}
      <ApprovalModal />
    </>
  );
}

export default function App() {
  const [info, setInfo] = useState<EngineInfo>({ status: "starting" });
  useEffect(() => watchEngine(setInfo), []);

  const client = useMemo(
    () => (info.status === "ready" ? new EngineClient(info.port, info.token) : null),
    [info],
  );

  if (info.status !== "ready" || !client) return <ConnectScreen info={info} onConnect={setInfo} />;

  return (
    <EngineProvider client={client} dataDir={info.data_dir}>
      <Workspace warnings={info.warnings} />
    </EngineProvider>
  );
}
