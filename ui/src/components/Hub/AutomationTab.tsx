import { Clock, FolderSearch, Loader2, Plus, Play, Trash2, Zap } from "lucide-react";
import { useState } from "react";

import type { Macro, MacroRun, MacroStep, Trigger } from "../../lib/hub";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";
import { PathInput } from "./PathInput";
import { Card, ErrorNote, Field, JobLine, Toggle, errorText, useJobs, useLoad } from "./shared";

/** The fields each step type needs. JSON fields are parsed before saving. */
const STEP_FIELDS: Record<string, { key: string; label: string; json?: boolean; number?: boolean }[]> = {
  ocr: [
    { key: "path", label: "File" },
    { key: "format", label: "Output (markdown, json, csv, xlsx, repair)" },
  ],
  searchable_pdf: [{ key: "path", label: "File" }],
  ocr_batch: [
    { key: "folder", label: "Folder" },
    { key: "out_format", label: "Table (xlsx or csv)" },
  ],
  rag_index: [{ key: "source_id", label: "Vault source number", number: true }],
  http: [
    { key: "connector", label: "Connector" },
    { key: "operation", label: "Operation" },
    { key: "params", label: "Parameters (JSON)", json: true },
    { key: "body", label: "Body (JSON)", json: true },
  ],
  mcp: [
    { key: "server", label: "Tool server" },
    { key: "tool", label: "Tool" },
    { key: "arguments", label: "Arguments (JSON)", json: true },
  ],
  command: [
    { key: "project_id", label: "Project id" },
    { key: "command", label: "Command" },
  ],
  task: [
    { key: "project_id", label: "Project id" },
    { key: "prompt", label: "What to do" },
  ],
  notify: [{ key: "text", label: "Message" }],
  wait: [{ key: "seconds", label: "Seconds (up to 300)", number: true }],
};

const STEP_LABEL: Record<string, string> = {
  ocr: "Read a document (OCR)",
  searchable_pdf: "Make a searchable PDF",
  ocr_batch: "Folder of scans to a table",
  rag_index: "Re-index a Vault source",
  http: "Call a connector",
  mcp: "Use a tool server",
  command: "Run a command",
  task: "Start an AI task",
  notify: "Show a notification",
  wait: "Wait",
};

interface DraftStep {
  type: string;
  values: Record<string, string>;
}

function MacroBuilder({ onSaved }: { onSaved: () => void }) {
  const { client } = useEngine();
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [unattended, setUnattended] = useState(false);
  const [steps, setSteps] = useState<DraftStep[]>([{ type: "searchable_pdf", values: {} }]);
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    setError(null);
    try {
      const built: MacroStep[] = steps.map((s) => {
        const step: MacroStep = { type: s.type };
        for (const f of STEP_FIELDS[s.type]) {
          const raw = s.values[f.key]?.trim();
          if (!raw) continue;
          step[f.key] = f.json ? JSON.parse(raw) : f.number ? Number(raw) : raw;
        }
        return step;
      });
      await client.saveMacro({ name: name.trim(), description, steps: built, unattended, inputs: [] });
      setName("");
      setDescription("");
      setSteps([{ type: "searchable_pdf", values: {} }]);
      onSaved();
    } catch (e) {
      setError(e instanceof SyntaxError ? "A JSON field isn't valid JSON" : errorText(e));
    }
  };

  return (
    <Card title="New macro">
      <div className="space-y-2.5">
        <Field label="Name" value={name} onChange={(e) => setName(e.target.value)} placeholder="Monthly invoices to Excel" />
        <Field label="What it does" value={description} onChange={(e) => setDescription(e.target.value)} />
        <p className="text-[11.5px] text-faint">
          Text fields can use {"{{trigger.path}}"}, {"{{date}}"} or {"{{steps.0.file}}"} to pass values along.
        </p>
        <ol className="space-y-2">
          {steps.map((s, i) => (
            <li key={i} className="rounded-lg bg-canvas/40 p-2.5 ring-1 ring-line">
              <div className="mb-1.5 flex items-center gap-2">
                <span className="font-mono text-[11px] text-faint">{i + 1}</span>
                <select
                  value={s.type}
                  aria-label={`Step ${i + 1} type`}
                  onChange={(e) => setSteps(steps.map((x, j) => (j === i ? { type: e.target.value, values: {} } : x)))}
                  className="h-7 flex-1 rounded-md bg-canvas/60 px-1.5 text-[12px] ring-1 ring-line outline-none"
                >
                  {Object.keys(STEP_FIELDS).map((t) => (
                    <option key={t} value={t}>
                      {STEP_LABEL[t]}
                    </option>
                  ))}
                </select>
                {steps.length > 1 && (
                  <button type="button" aria-label={`Remove step ${i + 1}`} onClick={() => setSteps(steps.filter((_, j) => j !== i))} className="text-faint hover:text-danger">
                    <Trash2 className="size-3.5" />
                  </button>
                )}
              </div>
              <div className="grid gap-1.5 sm:grid-cols-2">
                {STEP_FIELDS[s.type].map((f) => (
                  <input
                    key={f.key}
                    value={s.values[f.key] ?? ""}
                    placeholder={f.label}
                    aria-label={`Step ${i + 1} ${f.label}`}
                    onChange={(e) => setSteps(steps.map((x, j) => (j === i ? { ...x, values: { ...x.values, [f.key]: e.target.value } } : x)))}
                    className={cx("h-7 rounded-md bg-canvas/60 px-2 text-[12px] ring-1 ring-line outline-none placeholder:text-faint focus:ring-accent/50", f.json && "font-mono")}
                  />
                ))}
              </div>
            </li>
          ))}
        </ol>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Button className="h-7 px-2 text-[12px]" onClick={() => setSteps([...steps, { type: "notify", values: {} }])}>
            <Plus className="size-3.5" /> Add step
          </Button>
          <Toggle label="Allow unattended runs from triggers" checked={unattended} onChange={setUnattended} />
        </div>
        <Button variant="primary" disabled={!name.trim()} onClick={() => void save()}>
          Save macro
        </Button>
        <ErrorNote text={error} />
      </div>
    </Card>
  );
}

function TriggerBuilder({ macros, sources, onSaved }: { macros: Macro[]; sources: { id: number; path: string }[]; onSaved: () => void }) {
  const { client } = useEngine();
  const [name, setName] = useState("");
  const [kind, setKind] = useState<"cron" | "folder">("folder");
  const [cron, setCron] = useState("0 9 * * 1-5");
  const [path, setPath] = useState("");
  const [patterns, setPatterns] = useState("*.pdf");
  const [action, setAction] = useState("");
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    setError(null);
    try {
      const [type, id] = action.split(":");
      await client.addTrigger({
        name: name.trim(),
        kind,
        spec: kind === "cron" ? { cron } : { path, patterns: patterns.split(",").map((p) => p.trim()).filter(Boolean), events: ["created", "modified"] },
        action: type === "macro" ? { macro_id: id } : { rag_source_id: Number(id) },
        enabled: true,
      });
      setName("");
      onSaved();
    } catch (e) {
      setError(errorText(e));
    }
  };

  return (
    <Card title="New trigger">
      <div className="space-y-2.5">
        <Field label="Name" value={name} onChange={(e) => setName(e.target.value)} placeholder="New scans" />
        <div className="flex rounded-lg bg-raised p-0.5 ring-1 ring-line" role="group">
          {(
            [
              ["folder", "When files change in a folder", FolderSearch],
              ["cron", "On a schedule", Clock],
            ] as const
          ).map(([id, label, Icon]) => (
            <button
              key={id}
              type="button"
              aria-pressed={kind === id}
              onClick={() => setKind(id)}
              className={cx("flex h-7 flex-1 items-center justify-center gap-1.5 rounded-md text-[12px]", kind === id ? "bg-card text-fg ring-1 ring-line" : "text-faint hover:text-fg")}
            >
              <Icon className="size-3.5" /> {label}
            </button>
          ))}
        </div>
        {kind === "cron" ? (
          <Field label="Schedule (cron: minute hour day month weekday)" value={cron} onChange={(e) => setCron(e.target.value)} hint="0 9 * * 1-5 runs at 9:00 on weekdays" />
        ) : (
          <>
            <PathInput label="Folder to watch" value={path} onChange={setPath} folder />
            <Field label="File patterns" value={patterns} onChange={(e) => setPatterns(e.target.value)} hint="Comma separated, for example *.pdf, *.png" />
          </>
        )}
        <label className="block text-[12px]">
          <span className="mb-1 block text-muted">Then</span>
          <select value={action} onChange={(e) => setAction(e.target.value)} className="h-8 w-full rounded-lg bg-canvas/60 px-2 text-[13px] ring-1 ring-line outline-none">
            <option value="">Choose what runs</option>
            {macros.map((m) => (
              <option key={m.id} value={`macro:${m.id}`}>
                Run macro: {m.name}
              </option>
            ))}
            {sources.map((s) => (
              <option key={s.id} value={`rag:${s.id}`}>
                Re-index Vault: {s.path}
              </option>
            ))}
          </select>
        </label>
        <Button variant="primary" disabled={!name.trim() || !action} onClick={() => void save()}>
          Save trigger
        </Button>
        <ErrorNote text={error} />
      </div>
    </Card>
  );
}

export function AutomationTab() {
  const { client } = useEngine();
  const macros = useLoad(() => client.macros(), [client]);
  const triggers = useLoad(() => client.triggers(), [client]);
  const rag = useLoad(() => client.rag(), [client]);
  const [lastRun, setLastRun] = useState<Record<string, MacroRun>>({});
  const { jobs, track } = useJobs((job) => {
    const result = job.result as MacroRun | null;
    if (result) setLastRun((prev) => ({ ...prev, [job.label]: result }));
    void macros.reload();
  });
  const [error, setError] = useState<string | null>(null);

  const toggleTrigger = async (t: Trigger) => {
    const { id, ...rest } = t;
    try {
      await client.updateTrigger(id, { name: rest.name, kind: rest.kind, spec: rest.spec, action: rest.action, enabled: !t.enabled });
      void triggers.reload();
    } catch (e) {
      setError(errorText(e));
    }
  };

  return (
    <div className="space-y-4">
      <ErrorNote text={error ?? macros.error ?? triggers.error} />
      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Macros">
          {macros.data && macros.data.length > 0 ? (
            <ul className="-m-3.5 divide-y divide-line">
              {macros.data.map((m) => {
                const job = jobs.find((j) => j.label === m.name && j.status === "running");
                const run = lastRun[m.name];
                return (
                  <li key={m.id} className="px-3.5 py-3">
                    <div className="flex items-center gap-2">
                      <Zap className="size-4 shrink-0 text-accent" />
                      <div className="min-w-0 flex-1">
                        <div className="text-[13px] font-medium">{m.name}</div>
                        <div className="truncate text-[11.5px] text-faint">
                          {m.steps.length} step{m.steps.length === 1 ? "" : "s"}
                          {m.unattended ? " · runs unattended" : ""}
                          {m.last_run ? ` · last ${m.last_run.status}` : ""}
                        </div>
                      </div>
                      <Button
                        variant="primary"
                        className="h-7 px-2.5 text-[12px]"
                        disabled={Boolean(job)}
                        onClick={async () => {
                          setError(null);
                          try {
                            const j = await client.runMacro(m.id);
                            track({ ...j, label: m.name });
                          } catch (e) {
                            setError(errorText(e));
                          }
                        }}
                      >
                        {job ? <Loader2 className="size-3.5 animate-spin" /> : <Play className="size-3.5" />} Run
                      </Button>
                      <Button
                        variant="ghost"
                        className="h-7 px-2 hover:text-danger"
                        aria-label={`Delete ${m.name}`}
                        onClick={async () => {
                          await client.removeMacro(m.id);
                          void macros.reload();
                        }}
                      >
                        <Trash2 className="size-3.5" />
                      </Button>
                    </div>
                    {run && (
                      <ul className="mt-2 space-y-0.5 text-[11.5px]">
                        <li className={run.status === "completed" ? "text-ok" : "text-warn"}>Last run {run.status}</li>
                        {run.log.map((l, i) => (
                          <li key={i} className={cx(l.ok === false ? "text-danger" : "text-muted")}>
                            {l.note ?? `${(l.step ?? 0) + 1}. ${l.label} ${l.ok ? `done in ${l.ms} ms` : `failed: ${l.error}`}`}
                          </li>
                        ))}
                      </ul>
                    )}
                  </li>
                );
              })}
            </ul>
          ) : (
            <p className="text-[12.5px] text-muted">A macro is a saved list of steps that runs without spending AI tokens, unless a step starts an AI task.</p>
          )}
          {jobs.filter((j) => j.status !== "running").slice(0, 3).map((j) => (
            <div key={j.id} className="mt-2">
              <JobLine job={j} />
            </div>
          ))}
        </Card>

        <Card title="Triggers">
          {triggers.data && triggers.data.length > 0 ? (
            <ul className="-m-3.5 divide-y divide-line">
              {triggers.data.map((t) => (
                <li key={t.id} className="flex items-center gap-2 px-3.5 py-3">
                  {t.kind === "cron" ? <Clock className="size-4 shrink-0 text-faint" /> : <FolderSearch className="size-4 shrink-0 text-faint" />}
                  <div className="min-w-0 flex-1">
                    <div className="text-[13px] font-medium">{t.name}</div>
                    <div className="truncate font-mono text-[10.5px] text-faint">
                      {t.kind === "cron" ? `${t.spec.cron}${t.next_fire ? ` · next ${t.next_fire.replace("T", " ")}` : ""}` : `${t.spec.path} ${t.spec.patterns?.join(", ") ?? ""}`}
                    </div>
                  </div>
                  <Toggle label={t.enabled ? "On" : "Off"} checked={t.enabled} onChange={() => void toggleTrigger(t)} />
                  <Button
                    variant="ghost"
                    className="h-7 px-2 hover:text-danger"
                    aria-label={`Delete ${t.name}`}
                    onClick={async () => {
                      await client.removeTrigger(t.id);
                      void triggers.reload();
                    }}
                  >
                    <Trash2 className="size-3.5" />
                  </Button>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-[12.5px] text-muted">Watch a folder or set a schedule, then run a macro or re-index the Vault. Triggers run while Sutra is open.</p>
          )}
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <MacroBuilder onSaved={() => void macros.reload()} />
        <TriggerBuilder macros={macros.data ?? []} sources={rag.data?.sources ?? []} onSaved={() => void triggers.reload()} />
      </div>
    </div>
  );
}
