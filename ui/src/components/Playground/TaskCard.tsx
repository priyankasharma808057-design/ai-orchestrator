import { AnimatePresence, motion } from "framer-motion";
import { CheckCircle2, CircleDashed, CircleSlash, FileDiff, Loader2, MessageCircleQuestion, Pause, Play, Square, XCircle } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import type { StepStatus, TaskDetail, TaskStatus } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";

const STEP_ICON: Record<StepStatus, React.ReactNode> = {
  pending: <CircleDashed className="size-3.5 text-faint" />,
  running: <Loader2 className="size-3.5 animate-spin text-accent-soft" />,
  escalated: <Loader2 className="size-3.5 animate-spin text-warn" />,
  completed: <CheckCircle2 className="size-3.5 text-ok" />,
  failed: <XCircle className="size-3.5 text-danger" />,
  awaiting_input: <MessageCircleQuestion className="size-3.5 text-warn" />,
  skipped: <CircleSlash className="size-3.5 text-faint" />,
};

const STATUS_LABEL: Record<TaskStatus, string> = {
  planning: "Planning",
  running: "Working",
  paused: "Paused",
  awaiting_input: "Needs your answer",
  completed: "Done",
  failed: "Failed",
  cancelled: "Cancelled",
};

export function formatCost(usd: number, currency: string | undefined, rate: number | undefined): string {
  if (currency === "INR") return `₹${(usd * (rate || 83)).toFixed(2)}`;
  return usd < 0.01 && usd > 0 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`;
}

/** One AI task in the thread: live plan, step states, cost, and the answer box when it needs the user. */
export function TaskCard({ taskId, onOpenDiff }: { taskId: string; onOpenDiff: (path: string, diff: string) => void }) {
  const { client, subscribe, settings } = useEngine();
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [live, setLive] = useState<Record<string, StepStatus>>({});
  const [question, setQuestion] = useState<string | null>(null);
  const [reason, setReason] = useState<string | null>(null);
  const [answer, setAnswer] = useState("");
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      setDetail(await client.task(taskId));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, [client, taskId]);

  useEffect(() => {
    refresh();
    return subscribe((m) => {
      if (m.type === "usage" && m.task_id === taskId) {
        setDetail((d) =>
          d
            ? {
                ...d,
                task: {
                  ...d.task,
                  total_cost_usd: d.task.total_cost_usd + m.cost_usd,
                  total_tokens: d.task.total_tokens + m.input_tokens + m.output_tokens,
                },
              }
            : d,
        );
      }
      if (m.type !== "task.update" || m.task_id !== taskId) return;
      if (m.event === "step" && m.step_id && m.status) {
        const id = m.step_id;
        const status = m.status as StepStatus;
        setLive((prev) => ({ ...prev, [id]: status }));
        if (status === "completed" || status === "failed") refresh();
      } else if (m.event === "status") {
        setQuestion(m.question ?? null);
        setReason(m.reason ?? null);
        refresh();
      } else if (m.event === "plan") {
        refresh();
      }
    });
  }, [refresh, subscribe, taskId]);

  if (!detail) {
    return (
      <div className="flex items-center gap-2 text-[12px] text-faint">
        <Loader2 className="size-3.5 animate-spin" /> {error ?? "Loading task…"}
      </div>
    );
  }

  const { task, steps, plan } = detail;
  const waiting = steps.find((s) => s.status === "awaiting_input");
  const active = task.status === "planning" || task.status === "running";
  const finished = task.status === "completed" || task.status === "cancelled";

  const send = async () => {
    if (!waiting || !answer.trim()) return;
    setError(null);
    try {
      await client.answerTask(task.id, waiting.step_id, answer.trim());
      setAnswer("");
      setQuestion(null);
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="space-y-2" data-testid="task-card">
      <div className="flex items-center gap-2">
        <span
          className={cx(
            "rounded-md px-1.5 py-0.5 text-[11px] font-medium ring-1 ring-inset",
            task.status === "completed" && "bg-ok/10 text-ok ring-ok/25",
            task.status === "failed" && "bg-danger/10 text-danger ring-danger/25",
            (active || task.status === "awaiting_input" || task.status === "paused") && "bg-accent/10 text-accent-soft ring-accent/25",
            task.status === "cancelled" && "bg-raised text-faint ring-line",
          )}
        >
          {active && <Loader2 className="mr-1 inline size-3 animate-spin" />}
          {STATUS_LABEL[task.status]}
        </span>
        <span className="font-mono text-[11px] text-faint">
          {task.project_tag} · {task.total_tokens.toLocaleString()} tokens · {formatCost(task.total_cost_usd, settings?.currency, settings?.usd_to_inr)}
        </span>
        <div className="ml-auto flex gap-1">
          {active && (
            <Button variant="ghost" className="h-6 px-2 text-[12px]" onClick={() => client.cancelTask(task.id)}>
              <Square className="size-3" /> Stop
            </Button>
          )}
          {(task.status === "paused" || task.status === "failed") && (
            <Button variant="ghost" className="h-6 px-2 text-[12px]" onClick={() => client.resumeTask(task.id).then(refresh)}>
              <Play className="size-3" /> Resume
            </Button>
          )}
        </div>
      </div>

      {plan?.summary && <div className="text-[12.5px] text-muted">{plan.summary}</div>}

      {steps.length > 0 && (
        <ol className="space-y-1">
          {steps.map((s) => {
            const settled = s.status === "completed" || s.status === "awaiting_input" || finished;
            const status: StepStatus = !settled && live[s.step_id] ? live[s.step_id] : s.status;
            const diff = s.result?.diff;
            return (
              <li key={s.step_id} className="flex items-start gap-2 text-[12.5px]">
                <span className="mt-0.5">{STEP_ICON[status]}</span>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className={cx(s.status === "completed" && "text-muted")}>{s.title}</span>
                    <span className="font-mono text-[10.5px] text-faint">
                      {s.worker_slot} · {s.complexity}
                      {s.attempts > 1 ? ` · try ${s.attempts}` : ""}
                    </span>
                  </div>
                  {s.result?.summary && <div className="text-[11.5px] text-faint">{s.result.summary}</div>}
                </div>
                {diff && (
                  <button
                    type="button"
                    className="flex items-center gap-1 text-[11px] text-accent-soft hover:underline"
                    onClick={() => onOpenDiff(`${s.title}.diff`, diff)}
                  >
                    <FileDiff className="size-3" /> diff
                  </button>
                )}
              </li>
            );
          })}
        </ol>
      )}

      <AnimatePresence>
        {(task.status === "awaiting_input" || task.status === "paused" || task.status === "failed") && (question || reason) && (
          <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} className="rounded-lg bg-warn/8 px-3 py-2 text-[12.5px] text-warn ring-1 ring-warn/20">
            {task.status === "paused" ? <Pause className="mr-1 inline size-3.5" /> : null}
            {question ?? reason}
          </motion.div>
        )}
      </AnimatePresence>

      {waiting && task.status === "awaiting_input" && (
        <form
          className="flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void send();
          }}
        >
          <input
            aria-label="Your answer"
            className="h-8 min-w-0 flex-1 rounded-lg border border-line bg-raised px-2 text-[12.5px] outline-none focus:border-accent"
            placeholder="Your answer for this step"
            value={answer}
            onChange={(e) => setAnswer(e.target.value)}
          />
          <Button variant="primary" type="submit" disabled={!answer.trim()}>
            Continue
          </Button>
        </form>
      )}
      {error && <div className="text-[12px] text-danger">{error}</div>}
    </div>
  );
}
