import { useCallback, useEffect, useRef, useState } from "react";

import type { DesktopStatus, DesktopTask, TaskUpdate } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";

export type HudPhase = "idle" | "planning" | "coding" | "inspecting" | "input" | "approval";

export const PHASE_LABEL: Record<HudPhase, string> = {
  idle: "Idle",
  planning: "Planning",
  coding: "Coding",
  inspecting: "Inspecting",
  input: "Waiting for you",
  approval: "Awaiting approval",
};

const INSPECT_WORDS = /\b(test|tests|review|inspect|verify|check|audit|lint)\b/i;
const INSPECT_EVENTS = new Set(["review", "tests", "council"]);
/** How long a review or test event keeps the companion in "Inspecting". */
export const INSPECT_WINDOW_MS = 15000;

export interface LastEvent {
  taskId: string;
  event: TaskUpdate["event"];
  question?: string | null;
  at: number;
}

/** What the companion shows. Approvals win, because they block work until someone answers. */
export function hudPhase(task: DesktopTask | null, approvals: number, last: LastEvent | null, now = Date.now()): HudPhase {
  if (approvals > 0) return "approval";
  if (!task) return "idle";
  const recent = last && last.taskId === task.id ? last : null;
  if (recent?.question) return "input";
  if (task.status === "pending" || task.steps === 0) return "planning";
  if (recent && INSPECT_EVENTS.has(recent.event) && now - recent.at < INSPECT_WINDOW_MS) return "inspecting";
  if (task.current && INSPECT_WORDS.test(task.current)) return "inspecting";
  return "coding";
}

/** Live tray/companion status: polls every few seconds and refreshes at once on task events. */
export function useDesktopStatus(intervalMs = 4000) {
  const { client, subscribe } = useEngine();
  const [status, setStatus] = useState<DesktopStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [last, setLast] = useState<LastEvent | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const refresh = useCallback(async () => {
    try {
      setStatus(await client.status());
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, [client]);

  useEffect(() => {
    void refresh();
    const id = setInterval(() => void refresh(), intervalMs);
    const off = subscribe((m) => {
      if (m.type === "task.update") {
        setLast({ taskId: m.task_id, event: m.event, question: m.question, at: Date.now() });
      }
      if (["task.update", "approval.request", "approval.resolved", "panic", "budgets", "job.done"].includes(m.type)) {
        // Several events arrive together; refresh once after the burst.
        if (timer.current) clearTimeout(timer.current);
        timer.current = setTimeout(() => void refresh(), 250);
      }
    });
    return () => {
      clearInterval(id);
      off();
      if (timer.current) clearTimeout(timer.current);
    };
  }, [refresh, subscribe, intervalMs]);

  return { status, error, last, refresh };
}
