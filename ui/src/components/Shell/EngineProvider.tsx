import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";

import { useSocket, type SocketStatus } from "../../hooks/useSocket";
import type { EngineClient } from "../../lib/api";
import type { Approval, Project, ServerMessage, Settings, Tier } from "../../lib/types";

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
  appRoot: string;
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
}

const EngineContext = createContext<EngineState | null>(null);
const ACTIVE_PROJECT_KEY = "orchestrator.active-project";
const MAX_ACTIVITY = 300;

export function useEngine(): EngineState {
  const ctx = useContext(EngineContext);
  if (!ctx) throw new Error("useEngine outside EngineProvider");
  return ctx;
}

const DECISION_LABEL: Record<string, string> = { auto: "auto", allow: "allowed", deny: "denied", timeout: "timed out" };

export function EngineProvider({ client, appRoot, children }: { client: EngineClient; appRoot: string; children: ReactNode }) {
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [activity, setActivity] = useState<ActivityItem[]>([]);
  const [settings, setSettings] = useState<Settings | null>(null);
  const [quarantineVersion, setQuarantineVersion] = useState(0);
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setProjectId] = useState<string | null>(() => localStorage.getItem(ACTIVE_PROJECT_KEY));

  const log = useCallback((item: Omit<ActivityItem, "id" | "at">) => {
    setActivity((prev) => [{ ...item, id: crypto.randomUUID(), at: Date.now() }, ...prev].slice(0, MAX_ACTIVITY));
  }, []);

  const onMessage = useCallback(
    (msg: ServerMessage) => {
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

  const selectProject = useCallback((id: string) => {
    localStorage.setItem(ACTIVE_PROJECT_KEY, id);
    setProjectId(id);
  }, []);

  const project = projects.find((p) => p.id === projectId) ?? projects[0] ?? null;

  const value = useMemo<EngineState>(
    () => ({
      client,
      appRoot,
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
    }),
    [client, appRoot, socket, approvals, decide, activity, settings, quarantineVersion, projects, project, selectProject, refreshProjects],
  );

  return <EngineContext.Provider value={value}>{children}</EngineContext.Provider>;
}
