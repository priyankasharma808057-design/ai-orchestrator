import { FileSearch, FileSpreadsheet, FileText, Loader2, ScanText } from "lucide-react";
import { useEffect, useState } from "react";

import type { BatchResult, Job, OcrResult, SearchableResult } from "../../lib/hub";
import { useEngine } from "../Shell/EngineProvider";
import { Button, cx } from "../ui";
import { PathInput } from "./PathInput";
import { Card, ErrorNote, JobLine, Toggle, errorText, useJobs, useLoad } from "./shared";

const DOC_TYPES = ["pdf", "png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp"];
const FORMAT_LABEL: Record<string, string> = {
  markdown: "Clean Markdown",
  json: "JSON fields",
  csv: "CSV table",
  xlsx: "Excel table",
  repair: "Fix OCR mistakes",
};

function OcrOutput({ job }: { job: Job }) {
  if (job.status !== "done" || !job.result) return <JobLine job={job} />;
  if (job.kind === "searchable_pdf") {
    const r = job.result as SearchableResult;
    return (
      <p className="text-[12.5px]">
        Saved <span className="font-mono">{r.file}</span>. {r.pages_with_new_text} of {r.pages} pages got a hidden text layer; the original file was not changed.
      </p>
    );
  }
  if (job.kind === "ocr_batch") {
    const r = job.result as BatchResult;
    return (
      <p className="text-[12.5px]">
        {r.files} files read into <span className="font-mono">{r.file}</span>
        {r.errors ? `, ${r.errors} could not be read` : ""}.
      </p>
    );
  }
  const r = job.result as OcrResult;
  const s = r.summary;
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11.5px] text-muted">
        <span>{s.pages} pages</span>
        <span>{s.text_layer} had text</span>
        <span>{s.ocr} read with OCR{r.backend ? ` (${r.backend})` : ""}</span>
        {s.vision > 0 && <span>{s.vision} by a vision model</span>}
        {s.confidence != null && <span>confidence {Math.round(s.confidence * 100)}%</span>}
        {s.needs_review > 0 && <span className="text-warn">{s.needs_review} need a closer look</span>}
        <span>{(r.elapsed_ms / 1000).toFixed(1)} s</span>
      </div>
      {r.notes.map((n) => (
        <p key={n} className="text-[12px] text-warn">
          {n}
        </p>
      ))}
      {r.structured?.file && (
        <p className="text-[12.5px]">
          Table saved to <span className="font-mono">{r.structured.file}</span>
        </p>
      )}
      {r.searchable && (
        <p className="text-[12.5px]">
          Searchable copy saved to <span className="font-mono">{r.searchable.file}</span>
        </p>
      )}
      <pre className="selectable max-h-72 overflow-auto rounded-lg bg-canvas/60 p-3 font-mono text-[11.5px] leading-relaxed whitespace-pre-wrap ring-1 ring-line">
        {r.structured && !r.structured.file ? r.structured.content : r.text}
      </pre>
    </div>
  );
}

export function DocumentsTab() {
  const { client, subscribe } = useEngine();
  const status = useLoad(() => client.ocrStatus(), [client]);
  const { jobs, track } = useJobs();
  const [path, setPath] = useState("");
  const [format, setFormat] = useState("");
  const [instructions, setInstructions] = useState("");
  const [escalate, setEscalate] = useState(true);
  const [offline, setOffline] = useState(false);
  const [searchable, setSearchable] = useState(false);
  const [folder, setFolder] = useState("");
  const [outFormat, setOutFormat] = useState<"xlsx" | "csv">("xlsx");
  const [recursive, setRecursive] = useState(false);
  const [stage, setStage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(
    () =>
      subscribe((m) => {
        if (m.type !== "ocr.progress") return;
        setStage(
          m.stage === "done"
            ? null
            : `${m.file}: ${m.stage === "extract" ? "reading pages" : m.stage === "vision" ? `vision model ${m.done ?? 0} of ${m.total ?? 0}` : m.stage}`,
        );
      }),
    [subscribe],
  );

  const start = async (fn: () => Promise<Job>) => {
    setError(null);
    try {
      track(await fn());
    } catch (e) {
      setError(errorText(e));
    }
  };

  const s = status.data;
  const latest = jobs[0];

  return (
    <div className="grid gap-4 lg:grid-cols-[1fr_1.2fr]">
      <div className="space-y-4">
        <Card
          title={
            <span className="flex items-center gap-1.5">
              <ScanText className="size-3.5" /> Read a document
            </span>
          }
        >
          {s && (
            <div className="mb-3 flex flex-wrap gap-1.5 text-[11px]">
              {(
                [
                  ["Windows OCR", s.backends.winrt],
                  ["RapidOCR", s.backends.rapidocr],
                  ["Local vision model", s.local_vision],
                  ["Cloud vision", Boolean(s.cloud_vision_slot)],
                ] as const
              ).map(([label, ok]) => (
                <span key={label} className={cx("rounded-md px-1.5 py-0.5 ring-1 ring-inset", ok ? "text-ok ring-ok/25" : "text-faint ring-line")}>
                  {label} {ok ? "ready" : "off"}
                </span>
              ))}
            </div>
          )}
          <div className="space-y-2.5">
            <PathInput label="PDF or image" value={path} onChange={setPath} extensions={DOC_TYPES} />
            <label className="block text-[12px]">
              <span className="mb-1 block text-muted">Then turn it into</span>
              <select value={format} onChange={(e) => setFormat(e.target.value)} className="h-8 w-full rounded-lg bg-canvas/60 px-2 text-[13px] ring-1 ring-line outline-none">
                <option value="">Plain text only (no AI)</option>
                {(s?.formats ?? Object.keys(FORMAT_LABEL)).map((f) => (
                  <option key={f} value={f}>
                    {FORMAT_LABEL[f] ?? f} (local model)
                  </option>
                ))}
              </select>
            </label>
            {format && (
              <input
                value={instructions}
                onChange={(e) => setInstructions(e.target.value)}
                placeholder="Optional: which fields or columns you want"
                aria-label="Instructions"
                className="h-8 w-full rounded-lg bg-canvas/60 px-2.5 text-[12.5px] ring-1 ring-line outline-none placeholder:text-faint focus:ring-accent/50"
              />
            )}
            <div className="flex flex-col gap-1.5">
              <Toggle label="Send unclear pages to a vision model (asks first, masks secrets)" checked={escalate} onChange={setEscalate} />
              <Toggle label="Only use models on this PC" checked={offline} onChange={setOffline} />
              <Toggle label="Also save a searchable PDF copy" checked={searchable} onChange={setSearchable} />
            </div>
            <div className="flex gap-2">
              <Button
                variant="primary"
                disabled={!path.trim()}
                onClick={() => void start(() => client.ocrRun({ path: path.trim(), format: format || null, escalate, offline, instructions, searchable }))}
              >
                <FileText className="size-3.5" /> Read it
              </Button>
              <Button disabled={!path.trim()} onClick={() => void start(() => client.makeSearchable(path.trim()))}>
                <FileSearch className="size-3.5" /> Make searchable PDF
              </Button>
            </div>
          </div>
        </Card>

        <Card
          title={
            <span className="flex items-center gap-1.5">
              <FileSpreadsheet className="size-3.5" /> Folder of scans to a table
            </span>
          }
        >
          <div className="space-y-2.5">
            <PathInput label="Folder" value={folder} onChange={setFolder} folder />
            <div className="flex flex-wrap items-center gap-3">
              <select value={outFormat} onChange={(e) => setOutFormat(e.target.value as "xlsx" | "csv")} aria-label="Table format" className="h-8 rounded-lg bg-canvas/60 px-2 text-[13px] ring-1 ring-line outline-none">
                <option value="xlsx">Excel (.xlsx)</option>
                <option value="csv">CSV</option>
              </select>
              <Toggle label="Include subfolders" checked={recursive} onChange={setRecursive} />
            </div>
            <Button disabled={!folder.trim()} onClick={() => void start(() => client.ocrBatch({ folder: folder.trim(), out_format: outFormat, recursive, searchable }))}>
              <FileSpreadsheet className="size-3.5" /> Build the table
            </Button>
          </div>
        </Card>
        <ErrorNote text={error ?? status.error} />
      </div>

      <Card title="Result">
        {stage && (
          <p className="mb-2 flex items-center gap-1.5 text-[12px] text-muted">
            <Loader2 className="size-3.5 animate-spin text-accent" /> {stage}
          </p>
        )}
        {latest ? (
          <div className="space-y-3">
            <OcrOutput job={latest} />
            {jobs.slice(1, 5).map((j) => (
              <JobLine key={j.id} job={j} />
            ))}
          </div>
        ) : (
          <p className="text-[12.5px] text-muted">
            Text PDFs are read directly. Scans go through Windows OCR or RapidOCR on this PC, and the local Qwen3-4B can turn the text into tables or fields. You can also right-click a PDF in Explorer and choose Convert to Searchable PDF with Sutra.
          </p>
        )}
      </Card>
    </div>
  );
}
