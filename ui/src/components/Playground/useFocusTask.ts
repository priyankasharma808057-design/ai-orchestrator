import { useCallback, useEffect, useRef, useState } from "react";

import type { StepStatus, TaskDetail } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";

export interface FocusTask {
  detail: TaskDetail | null;
  /** Live step status from events, ahead of the saved detail. */
  live: Record<string, StepStatus>;
  /** Latest test counts per step, from the runner's own summary. */
  tests: Record<string, { passed: number; failed: number }>;
  /** Step diffs as they arrive, keyed by step id. */
  diffs: Record<string, string>;
}

export function parseDbTime(s: string): number {
  // SQLite timestamps are UTC without a zone marker.
  return Date.parse(/[zZ]|[+-]\d\d:?\d\d$/.test(s) ? s : `${s.replace(" ", "T")}Z`);
}

/** Follows the newest task of the open project for The Band, the agent tree and the diff view. */
export function useFocusTask(): FocusTask & { refresh: () => void } {
  const { client, project, subscribe } = useEngine();
  const [taskId, setTaskId] = useState<string | null>(null);
  const [state, setState] = useState<FocusTask>({ detail: null, live: {}, tests: {}, diffs: {} });
  const current = useRef<string | null>(null);
  current.current = taskId;

  const load = useCallback(
    async (id: string) => {
      try {
        const detail = await client.task(id);
        if (current.current !== id) return;
        const diffs: Record<string, string> = {};
        for (const s of detail.steps) if (s.result?.diff) diffs[s.step_id] = s.result.diff;
        setState((prev) => ({ ...prev, detail, diffs: { ...diffs, ...prev.diffs } }));
      } catch {
        /* the task list may be stale; the next event retries */
      }
    },
    [client],
  );

  useEffect(() => {
    setTaskId(null);
    setState({ detail: null, live: {}, tests: {}, diffs: {} });
    if (!project) return;
    let stale = false;
    client
      .tasks(project.id)
      .then((list) => {
        if (stale || list.length === 0) return;
        const newest = [...list].sort((a, b) => parseDbTime(b.created_at) - parseDbTime(a.created_at))[0];
        setTaskId((t) => t ?? newest.id);
      })
      .catch(() => {});
    return () => {
      stale = true;
    };
  }, [client, project]);

  useEffect(() => {
    if (taskId) void load(taskId);
  }, [taskId, load]);

  useEffect(
    () =>
      subscribe((m) => {
        if (m.type === "task.update") {
          if (m.event === "created" && m.task && (!project || m.task.project_id === project.id)) {
            setState({ detail: null, live: {}, tests: {}, diffs: {} });
            setTaskId(m.task_id);
            return;
          }
          if (m.task_id !== current.current) return;
          if (m.event === "step" && m.step_id && m.status) {
            const id = m.step_id;
            setState((prev) => ({
              ...prev,
              live: { ...prev.live, [id]: m.status as StepStatus },
              diffs: m.diff ? { ...prev.diffs, [id]: m.diff } : prev.diffs,
            }));
            if (m.status === "completed" || m.status === "failed") void load(m.task_id);
          } else if (m.event === "tests" && m.step_id && m.tests) {
            const id = m.step_id;
            const counts = m.tests;
            setState((prev) => ({ ...prev, tests: { ...prev.tests, [id]: counts } }));
          } else if (m.event === "plan" || m.event === "status") {
            void load(m.task_id);
          }
        } else if (m.type === "usage" && m.task_id && m.task_id === current.current) {
          setState((prev) =>
            prev.detail
              ? {
                  ...prev,
                  detail: {
                    ...prev.detail,
                    task: {
                      ...prev.detail.task,
                      total_cost_usd: prev.detail.task.total_cost_usd + m.cost_usd,
                      total_tokens: prev.detail.task.total_tokens + m.input_tokens + m.output_tokens,
                    },
                  },
                }
              : prev,
          );
        }
      }),
    [subscribe, project, load],
  );

  return { ...state, refresh: () => taskId && void load(taskId) };
}
