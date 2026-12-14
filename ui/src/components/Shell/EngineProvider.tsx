import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { useSocket, type SocketStatus } from "../../hooks/useSocket";
import type { EngineClient } from "../../lib/api";
import type { Approval, LlmStatus, Project, ServerMessage, SetupProgress, Settings, Tier } from "../../lib/types";

export interface ActivityItem {
  id: string;
  at: number;
  tier?: Tier;
  title: string;
  decision?: string;
  detail?: string;
}

interface EngineState {
  client: EngineClient;
  dataDir: string;
  socket: SocketStatus;
  approvals: Approval[];
  decide: (id: string, decision: "allow" | "deny") => Promise<void>;
  activity: ActivityItem[];
  settings: Settings | null;
  setSettings: (s: Settings) => void;
  quarantineVersion: number;
  projects: Project[];
  project: Project | null;
  selectProject: (id: string) => void;
  refreshProjects: () => Promise<Project[]>;
  /** Live install/download progress by requirement id, from setup.progress events. */
  setupProgress: Record<string, SetupProgress>;
  llm: LlmStatus | null;
  /** Subscribe to every engine event (task updates, usage, budgets...). Returns an unsubscribe function. */
  subscribe: (fn: (msg: ServerMessage) => void) => () => void;
}

const EngineContext = createContext<EngineState | null>(null);
const ACTIVE_PROJECT_KEY = "sutra.active-project";
const MAX_ACTIVITY = 300;

export function useEngine(): EngineState {
  const ctx = useContext(EngineContext);
  if (!ctx) throw new Error("useEngine outside EngineProvider");
  return ctx;
}

const DECISION_LABEL: Record<string, string> = { auto: "auto", allow: "allowed", deny: "denied", timeout: "timed out" };

export function EngineProvider({ client, dataDir, children }: { client: EngineClient; dataDir: string; children: ReactNode }) {
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [activity, setActivity] = useState<ActivityItem[]>([]);
  const [settings, setSettings] = useState<Settings | null>(null);
  const [quarantineVersion, setQuarantineVersion] = useState(0);
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setProjectId] = useState<string | null>(() => localStorage.getItem(ACTIVE_PROJECT_KEY));
  const [setupProgress, setSetupProgress] = useState<Record<string, SetupProgress>>({});
  const [llm, setLlm] = useState<LlmStatus | null>(null);
  const listeners = useRef(new Set<(msg: ServerMessage) => void>());

  const subscribe = useCallback((fn: (msg: ServerMessage) => void) => {
    listeners.current.add(fn);
    return () => {
      listeners.current.delete(fn);
    };
  }, []);

  const log = useCallback((item: Omit<ActivityItem, "id" | "at">) => {
    setActivity((prev) => [{ ...item, id: crypto.randomUUID(), at: Date.now() }, ...prev].slice(0, MAX_ACTIVITY));
  }, []);

  const onMessage = useCallback(
    (msg: ServerMessage) => {
      for (const fn of listeners.current) {
        try {
          fn(msg);
        } catch {
          /* a broken listener must not break the socket */
        }
      }
      switch (msg.type) {
        case "hello":
          setApprovals(msg.approvals);
          setSettings(msg.settings);
          break;
        case "approval.request":
          setApprovals((prev) => (prev.some((a) => a.id === msg.approval.id) ? prev : [...prev, msg.approval]));
          log({ tier: msg.approval.tier, title: `Waiting for approval: ${msg.approval.title}` });
          break;
        case "approval.resolved":
          setApprovals((prev) => prev.filter((a) => a.id !== msg.id));
          break;
        case "audit": {
          const e = msg.entry;
          log({ tier: e.tier, title: `${e.action} ${e.target ?? ""}`.trim(), decision: DECISION_LABEL[e.decision] ?? e.decision });
          break;
        }
        case "settings":
          setSettings(msg.settings);
          break;
        case "quarantine.changed":
          setQuarantineVersion((v) => v + 1);
          break;
        case "setup.progress": {
          const { type: _t, ...progress } = msg;
          setSetupProgress((prev) => ({ ...prev, [progress.id]: progress }));
          break;
        }
        case "llm.state":
          setLlm(msg.status);
          break;
        case "budget.paused":
          log({ tier: "yellow", title: "Spending paused", detail: msg.reason });
          break;
        case "worker.key":
          log({ tier: "yellow", title: `Key ${msg.key} on ${msg.slot} is ${msg.state === "cooling" ? `cooling for ${Math.round(msg.seconds ?? 0)}s` : "rejected"}` });
          break;
        case "task.update":
          if (msg.event === "status" && msg.status)
            log({ tier: msg.status === "failed" ? "red" : msg.status === "completed" ? "green" : "yellow", title: `Task ${msg.status}`, detail: msg.reason });
          break;
      }
    },
    [log],
  );

  const { status: socket, send } = useSocket(client, onMessage);

  const decide = useCallback(
    async (id: string, decision: "allow" | "deny") => {
      setApprovals((prev) => prev.filter((a) => a.id !== id));
      if (!send({ type: "approval.response", id, decision })) await client.decide(id, decision);
    },
    [client, send],
  );

  const refreshProjects = useCallback(async () => {
    const list = await client.projects();
    setProjects(list);
    return list;
  }, [client]);

  useEffect(() => {
    refreshProjects().catch(() => {});
  }, [refreshProjects]);

  // Other Sutra windows (the quick bar) follow the project picked in the main window.
  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.key === ACTIVE_PROJECT_KEY && e.newValue) {
        setProjectId(e.newValue);
        refreshProjects().catch(() => {});
      }
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [refreshProjects]);

  const selectProject = useCallback((id: string) => {
    localStorage.setItem(ACTIVE_PROJECT_KEY, id);
    setProjectId(id);
  }, []);

  const project = projects.find((p) => p.id === projectId) ?? projects[0] ?? null;

  const value = useMemo<EngineState>(
    () => ({
      client,
      dataDir,
      socket,
      approvals,
      decide,
      activity,
      settings,
      setSettings,
      quarantineVersion,
      projects,
      project,
      selectProject,
      refreshProjects,
      setupProgress,
      llm,
      subscribe,
    }),
    [client, dataDir, socket, approvals, decide, activity, settings, quarantineVersion, projects, project, selectProject, refreshProjects, setupProgress, llm, subscribe],
  );

  return <EngineContext.Provider value={value}>{children}</EngineContext.Provider>;
}
