import { AnimatePresence, motion } from "framer-motion";
import {
  AlertTriangle,
  BarChart3,
  Boxes,
  FlaskConical,
  Gauge,
  LayoutPanelLeft,
  Settings as SettingsIcon,
  X,
} from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";

import { cx } from "../ui";
import { useEngine } from "./EngineProvider";

const NAV = [
  { label: "Playground", icon: LayoutPanelLeft, phase: null },
  { label: "Dashboard", icon: Gauge, phase: 4 },
  { label: "The Board", icon: BarChart3, phase: 4 },
  { label: "Model Arena", icon: FlaskConical, phase: 4 },
  { label: "MCP Hub", icon: Boxes, phase: 4 },
  { label: "Settings", icon: SettingsIcon, phase: 4 },
] as const;

export function AppShell({ warnings, children }: { warnings: string[]; children: ReactNode }) {
  const { client, socket, appRoot, project } = useEngine();
  const [engineWarnings, setEngineWarnings] = useState<string[]>([]);
  const [dismissed, setDismissed] = useState(false);

  useEffect(() => {
    client
      .system()
      .then((s) => setEngineWarnings(s.startup.warnings.map((w) => w.message)))
      .catch(() => {});
  }, [client]);

  const allWarnings = [...new Set([...warnings, ...engineWarnings])];

  return (
    <div className="flex h-full">
      <nav className="flex w-14 shrink-0 flex-col items-center gap-1 border-r border-line bg-card py-3">
        <div className="mb-3 grid size-8 place-items-center rounded-lg bg-gradient-to-br from-accent to-ok text-[13px] font-bold text-white">
          AI
        </div>
        {NAV.map(({ label, icon: Icon, phase }) => (
          <button
            key={label}
            type="button"
            disabled={phase !== null}
            title={phase ? `${label} arrives in Phase ${phase}` : label}
            aria-label={label}
            className={cx(
              "grid size-9 place-items-center rounded-lg transition-colors",
              phase === null ? "bg-accent/15 text-accent-soft" : "text-faint hover:text-muted disabled:cursor-default",
            )}
          >
            <Icon className="size-[18px]" />
          </button>
        ))}
      </nav>

      <div className="flex min-w-0 flex-1 flex-col">
        <AnimatePresence>
          {allWarnings.length > 0 && !dismissed && (
            <motion.div
              initial={{ height: 0, opacity: 0 }}
              animate={{ height: "auto", opacity: 1 }}
              exit={{ height: 0, opacity: 0 }}
              className="overflow-hidden border-b border-warn/25 bg-warn/10"
            >
              <div className="flex items-start gap-2 px-4 py-2 text-[12.5px] text-warn">
                <AlertTriangle className="mt-0.5 size-4 shrink-0" />
                <div className="flex-1 space-y-0.5">
                  {allWarnings.map((w) => (
                    <div key={w}>{w}</div>
                  ))}
                </div>
                <button type="button" aria-label="Dismiss" onClick={() => setDismissed(true)} className="opacity-70 hover:opacity-100">
                  <X className="size-4" />
                </button>
              </div>
            </motion.div>
          )}
        </AnimatePresence>

        <main className="min-h-0 flex-1">{children}</main>

        <footer className="flex h-7 shrink-0 items-center gap-4 border-t border-line bg-card px-3 font-mono text-[11px] text-faint">
          <span className="flex items-center gap-1.5">
            <span
              className={cx(
                "size-1.5 rounded-full",
                socket === "open" ? "bg-ok" : socket === "connecting" ? "animate-pulse bg-warn" : "bg-danger",
              )}
            />
            engine {socket === "open" ? "connected" : socket}
          </span>
          <span>127.0.0.1:{client.port}</span>
          {project && <span className="truncate">project: {project.root_path}</span>}
          <span className="ml-auto truncate" title={appRoot}>
            {appRoot}
          </span>
        </footer>
      </div>
    </div>
  );
}
