import { Background, Handle, Position, ReactFlow, type Edge, type Node, type NodeProps } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { Bot, Eye, GitFork, Network, Sparkles } from "lucide-react";
import { useMemo, useState } from "react";

import type { StepStatus, TaskStep } from "../../lib/types";
import { errorText } from "../Hub/shared";
import { useEngine } from "../Shell/EngineProvider";
import { Button, EmptyState, cx } from "../ui";
import type { FocusTask } from "./useFocusTask";

type AgentData = { title: string; sub: string; kind: "guide" | "watchdog" | "worker"; state: "idle" | "busy" | "done" | "failed"; steps?: string[] };

const ICON = { guide: Sparkles, watchdog: Eye, worker: Bot };

function AgentNode({ data }: NodeProps<Node<AgentData>>) {
  const Icon = ICON[data.kind];
  return (
    <div
      className={cx(
        "w-[188px] rounded-xl bg-[#14161b]/95 px-3 py-2 ring-1 backdrop-blur-xl",
        data.state === "busy" ? "ring-accent/60 shadow-[0_0_18px_rgba(226,168,75,0.18)]" : data.state === "failed" ? "ring-danger/50" : data.state === "done" ? "ring-ok/40" : "ring-line-strong",
      )}
    >
      <Handle type="target" position={Position.Top} className="!size-1.5 !border-0 !bg-faint" />
      <div className="flex items-center gap-1.5">
        <Icon className={cx("size-3.5", data.state === "busy" ? "animate-pulse text-accent" : "text-muted")} />
        <span className="truncate text-[12px] font-medium text-fg">{data.title}</span>
      </div>
      <div className="truncate font-mono text-[10px] text-faint">{data.sub}</div>
      {data.steps && data.steps.length > 0 && (
        <ul className="mt-1 space-y-0.5">
          {data.steps.slice(0, 3).map((s) => (
            <li key={s} className="truncate text-[10.5px] text-muted">
              {s}
            </li>
          ))}
          {data.steps.length > 3 && <li className="text-[10px] text-faint">+{data.steps.length - 3} more</li>}
        </ul>
      )}
      <Handle type="source" position={Position.Bottom} className="!size-1.5 !border-0 !bg-faint" />
    </div>
  );
}

const nodeTypes = { agent: AgentNode };

function stepState(s: TaskStep, live: Record<string, StepStatus>): StepStatus {
  return live[s.step_id] ?? s.status;
}

/** Guiding AI → Local Watchdog → parallel workers, live from task events. */
export function buildTree(focus: FocusTask): { nodes: Node<AgentData>[]; edges: Edge[] } {
  const d = focus.detail;
  if (!d) return { nodes: [], edges: [] };
  const steps = d.steps;
  const states = steps.map((s) => stepState(s, focus.live));
  const anyRunning = states.includes("running");
  const planning = d.task.status === "planning";
  const workers = new Map<string, TaskStep[]>();
  for (const s of steps) workers.set(s.worker_slot || "worker", [...(workers.get(s.worker_slot || "worker") ?? []), s]);

  const nodes: Node<AgentData>[] = [
    {
      id: "guide",
      type: "agent",
      position: { x: 0, y: 0 },
      data: { title: "Guiding AI", sub: d.task.primary_guide + (d.task.secondary_guide ? ` + ${d.task.secondary_guide}` : ""), kind: "guide", state: planning ? "busy" : d.task.status === "completed" ? "done" : "idle" },
    },
    {
      id: "watchdog",
      type: "agent",
      position: { x: 0, y: 96 },
      data: { title: "Sutra AI Watchdog", sub: "Sutra AI Core on this PC", kind: "watchdog", state: anyRunning ? "busy" : steps.length && states.every((s) => s === "completed") ? "done" : "idle" },
    },
  ];
  const edges: Edge[] = [{ id: "g-w", source: "guide", target: "watchdog", animated: planning || anyRunning, style: { stroke: "rgb(255 255 255 / 0.25)" } }];
  const list = [...workers.entries()];
  const spread = 208;
  list.forEach(([slot, ss], i) => {
    const st = ss.map((s) => stepState(s, focus.live));
    const id = `w-${slot}`;
    nodes.push({
      id,
      type: "agent",
      position: { x: (i - (list.length - 1) / 2) * spread, y: 200 },
      data: {
        title: slot,
        sub: `${st.filter((s) => s === "completed").length} of ${ss.length} steps done`,
        kind: "worker",
        state: st.includes("running") ? "busy" : st.includes("failed") ? "failed" : st.every((s) => s === "completed") ? "done" : "idle",
        steps: ss.map((s) => s.title),
      },
    });
    edges.push({ id: `wd-${id}`, source: "watchdog", target: id, animated: st.includes("running"), style: { stroke: st.includes("running") ? "#e2a84b" : "rgb(255 255 255 / 0.2)" } });
  });
  return { nodes, edges };
}

/** Timeline of saved steps with a fork from any of them. */
function Timeline({ focus }: { focus: FocusTask }) {
  const { client, project, refreshProjects, selectProject } = useEngine();
  const [busy, setBusy] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const steps = (focus.detail?.steps ?? []).filter((s) => s.result?.commit);
  if (!project || steps.length === 0) return null;

  const fork = async (s: TaskStep) => {
    const commit = s.result?.commit;
    if (!commit) return;
    setBusy(commit);
    setNote(null);
    try {
      const r = await client.fork(project.id, commit, `after ${s.title}`.slice(0, 40));
      await refreshProjects();
      setNote(`Forked into ${r.path}. It's in the project list as ${r.project.name}.`);
      selectProject(r.project.id);
    } catch (e) {
      setNote(errorText(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="border-t border-line p-3">
      <div className="mb-1.5 text-[11px] font-semibold tracking-wide text-faint uppercase">Timeline</div>
      <ol className="relative space-y-1.5 border-l border-line pl-3">
        {steps.map((s) => (
          <li key={s.step_id} className="flex items-center gap-2">
            <span className="absolute -left-[3.5px] size-1.5 rounded-full bg-accent" />
            <div className="min-w-0 flex-1">
              <div className="truncate text-[12px]">{s.title}</div>
              <div className="font-mono text-[10px] text-faint">{s.result?.commit?.slice(0, 8)}</div>
            </div>
            <Button
              className="h-6 px-1.5 text-[11px]"
              disabled={busy !== null}
              aria-label={`Fork from ${s.title}`}
              title="Try a different path from this point in a new folder. The current project is left as it is."
              onClick={() => void fork(s)}
            >
              <GitFork className="size-3" /> Fork
            </Button>
          </li>
        ))}
      </ol>
      {note && <p className="mt-2 text-[11.5px] text-muted">{note}</p>}
    </div>
  );
}

export function AgentTree({ focus }: { focus: FocusTask }) {
  const { nodes, edges } = useMemo(() => buildTree(focus), [focus]);
  if (nodes.length === 0) {
    return <EmptyState icon={<Network className="size-5" />} title="No task yet" body="Start a task in the thread and its Guiding AI, Watchdog and workers appear here live." />;
  }
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-[300px] flex-1" data-testid="agent-tree">
        <ReactFlow
          nodes={nodes}
          edges={edges}
          nodeTypes={nodeTypes}
          fitView
          fitViewOptions={{ padding: 0.25 }}
          nodesDraggable={false}
          nodesConnectable={false}
          elementsSelectable={false}
          proOptions={{ hideAttribution: true }}
          colorMode="dark"
        >
          <Background color="rgb(255 255 255 / 0.05)" gap={18} />
        </ReactFlow>
      </div>
      <Timeline focus={focus} />
    </div>
  );
}
