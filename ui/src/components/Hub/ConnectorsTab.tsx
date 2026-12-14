import { FileCode2, Globe, Play, Trash2, Upload } from "lucide-react";
import { useState } from "react";

import type { Connector } from "../../lib/hub";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";
import { PathInput } from "./PathInput";
import { Card, ErrorNote, Field, errorText, useLoad } from "./shared";

function TryIt({ c }: { c: Connector }) {
  const { client } = useEngine();
  const [op, setOp] = useState(c.operations?.[0]?.id ?? "");
  const [params, setParams] = useState("{}");
  const [body, setBody] = useState("");
  const [out, setOut] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const run = async () => {
    setError(null);
    setOut(null);
    try {
      const r = await client.callConnector(c.name, c.kind === "http" ? op : null, JSON.parse(params || "{}"), body ? JSON.parse(body) : undefined);
      setOut(`${r.status} ${r.ok ? "OK" : "error"}\n${r.json !== undefined && r.json !== null ? JSON.stringify(r.json, null, 2) : (r.text ?? "")}`);
    } catch (e) {
      setError(e instanceof SyntaxError ? "Parameters and body must be JSON" : errorText(e));
    }
  };
  return (
    <div className="mt-2 space-y-1.5 rounded-lg bg-canvas/40 p-2.5 ring-1 ring-line">
      {c.kind === "http" && (
        <select
          value={op}
          onChange={(e) => setOp(e.target.value)}
          aria-label="Operation"
          className="h-7 w-full rounded-md bg-canvas/60 px-1.5 text-[12px] ring-1 ring-line outline-none"
        >
          {c.operations?.map((o) => (
            <option key={o.id} value={o.id}>
              {o.method} {o.path} {o.summary ? `· ${o.summary}` : ""}
            </option>
          ))}
        </select>
      )}
      <div className="grid grid-cols-2 gap-1.5">
        <textarea value={params} onChange={(e) => setParams(e.target.value)} rows={2} aria-label="Parameters (JSON)" className="rounded-md bg-canvas/60 p-1.5 font-mono text-[11px] ring-1 ring-line outline-none" />
        <textarea value={body} onChange={(e) => setBody(e.target.value)} rows={2} placeholder="Body (JSON)" aria-label="Body (JSON)" className="rounded-md bg-canvas/60 p-1.5 font-mono text-[11px] ring-1 ring-line outline-none placeholder:text-faint" />
      </div>
      <Button className="h-7 px-2 text-[12px]" onClick={() => void run()}>
        <Play className="size-3.5" /> Run
      </Button>
      <ErrorNote text={error} />
      {out && <pre className="selectable max-h-48 overflow-auto rounded-md bg-canvas/60 p-2 font-mono text-[11px] whitespace-pre-wrap">{out}</pre>}
    </div>
  );
}

export function ConnectorsTab() {
  const { client } = useEngine();
  const list = useLoad(() => client.connectors(), [client]);
  const [mode, setMode] = useState<"openapi" | "script">("openapi");
  const [name, setName] = useState("");
  const [doc, setDoc] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [command, setCommand] = useState("python");
  const [script, setScript] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const create = async () => {
    setError(null);
    try {
      if (mode === "openapi") await client.importOpenApi(name.trim(), doc, baseUrl.trim() || undefined);
      else await client.saveConnector({ name: name.trim(), label: name.trim(), kind: "script", command, script: script.trim() });
      setName("");
      setDoc("");
      setScript("");
      void list.reload();
    } catch (e) {
      setError(errorText(e));
    }
  };

  return (
    <div className="grid gap-4 lg:grid-cols-[1fr_1.1fr]">
      <Card title="Build a connector">
        <div className="mb-3 flex rounded-lg bg-raised p-0.5 ring-1 ring-line" role="group">
          {(
            [
              ["openapi", "From an OpenAPI file", Globe],
              ["script", "From a local script", FileCode2],
            ] as const
          ).map(([id, label, Icon]) => (
            <button
              key={id}
              type="button"
              aria-pressed={mode === id}
              onClick={() => setMode(id)}
              className={cx("flex h-7 flex-1 items-center justify-center gap-1.5 rounded-md text-[12px]", mode === id ? "bg-card text-fg ring-1 ring-line" : "text-faint hover:text-fg")}
            >
              <Icon className="size-3.5" /> {label}
            </button>
          ))}
        </div>
        <div className="space-y-2.5">
          <Field label="Name" value={name} onChange={(e) => setName(e.target.value)} placeholder="crm" hint="Lowercase letters, digits, - or _" />
          {mode === "openapi" ? (
            <>
              <label className="block text-[12px]">
                <span className="mb-1 block text-muted">OpenAPI or Swagger document (JSON)</span>
                <textarea
                  value={doc}
                  onChange={(e) => setDoc(e.target.value)}
                  rows={8}
                  placeholder='{"openapi": "3.0.0", "paths": { ... }}'
                  className="w-full rounded-lg bg-canvas/60 p-2 font-mono text-[11.5px] ring-1 ring-line outline-none placeholder:text-faint focus:ring-accent/50"
                />
              </label>
              <Field label="Base address (optional)" value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} placeholder="Taken from the document when empty" />
            </>
          ) : (
            <>
              <label className="block text-[12px]">
                <span className="mb-1 block text-muted">Run with</span>
                <select value={command} onChange={(e) => setCommand(e.target.value)} className="h-8 w-full rounded-lg bg-canvas/60 px-2 text-[13px] ring-1 ring-line outline-none">
                  {["python", "node", "powershell", "pwsh", "bash"].map((c) => (
                    <option key={c}>{c}</option>
                  ))}
                </select>
              </label>
              <PathInput label="Script file" value={script} onChange={setScript} extensions={["py", "js", "mjs", "ps1", "sh"]} />
              <p className="text-[11.5px] text-faint">The script gets the call's parameters as JSON on stdin and prints its answer. Every run asks you first.</p>
            </>
          )}
          <Button variant="primary" disabled={!name.trim() || (mode === "openapi" ? !doc.trim() : !script.trim())} onClick={() => void create()}>
            <Upload className="size-3.5" /> Create connector
          </Button>
          <ErrorNote text={error} />
        </div>
      </Card>

      <Card title="Your connectors">
        <ErrorNote text={list.error} />
        {list.data && list.data.length > 0 ? (
          <ul className="-m-3.5 divide-y divide-line">
            {list.data.map((c) => (
              <li key={c.name} className="px-3.5 py-3">
                <div className="flex items-center gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="text-[13px] font-medium">{c.label}</div>
                    <div className="truncate font-mono text-[10.5px] text-faint">
                      {c.kind === "http" ? `${c.operations?.length ?? 0} operations · ${c.base_url?.replace("{secret}", "•••")}` : `${c.command} script`}
                    </div>
                  </div>
                  <Button className="h-7 px-2 text-[12px]" onClick={() => setOpen(open === c.name ? null : c.name)}>
                    <Play className="size-3.5" /> Try
                  </Button>
                  <Button
                    variant="ghost"
                    className="h-7 px-2 hover:text-danger"
                    aria-label={`Remove ${c.label}`}
                    onClick={async () => {
                      await client.removeConnector(c.name);
                      void list.reload();
                    }}
                  >
                    <Trash2 className="size-3.5" />
                  </Button>
                </div>
                {open === c.name && <TryIt c={c} />}
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-[12.5px] text-muted">Import any REST API from its OpenAPI file, or wrap a script you already use. Workers and macros can then call it.</p>
        )}
      </Card>
    </div>
  );
}
