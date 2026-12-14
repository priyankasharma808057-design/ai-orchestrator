import { useEffect, useMemo, useState } from "react";

import { ApprovalModal } from "./components/ApprovalModal/ApprovalModal";
import { Playground } from "./components/Playground/Playground";
import { AppShell } from "./components/Shell/AppShell";
import { ConnectScreen } from "./components/Shell/ConnectScreen";
import { EngineProvider } from "./components/Shell/EngineProvider";
import { EngineClient } from "./lib/api";
import { watchEngine } from "./lib/engine";
import type { EngineInfo } from "./lib/types";

export default function App() {
  const [info, setInfo] = useState<EngineInfo>({ status: "starting" });
  useEffect(() => watchEngine(setInfo), []);

  const client = useMemo(
    () => (info.status === "ready" ? new EngineClient(info.port, info.token) : null),
    [info],
  );

  if (info.status !== "ready" || !client) return <ConnectScreen info={info} onConnect={setInfo} />;

  return (
    <EngineProvider client={client} appRoot={info.app_root}>
      <AppShell warnings={info.warnings}>
        <Playground />
      </AppShell>
      <ApprovalModal />
    </EngineProvider>
  );
}
