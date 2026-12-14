import { Code2, GitCompare, MonitorPlay } from "lucide-react";
import { useState } from "react";

import { EmptyState, PaneHeader, cx, formatBytes } from "../ui";
import type { OpenedFile } from "./ThreadPane";

type Tab = "file" | "preview" | "diff";

export function ViewerPane({ file }: { file: OpenedFile | null }) {
  const [tab, setTab] = useState<Tab>("file");
  const lines = file?.content.split("\n") ?? [];

  return (
    <>
      <PaneHeader
        title={
          <div className="flex items-center gap-1 normal-case">
            {(
              [
                ["file", "File", Code2],
                ["preview", "Preview", MonitorPlay],
                ["diff", "Diff", GitCompare],
              ] as const
            ).map(([id, label, Icon]) => (
              <button
                key={id}
                type="button"
                onClick={() => setTab(id)}
                className={cx(
                  "flex h-7 items-center gap-1.5 rounded-md px-2 text-[12px] font-medium tracking-normal",
                  tab === id ? "bg-raised text-fg" : "text-faint hover:text-muted",
                )}
              >
                <Icon className="size-3.5" />
                {label}
              </button>
            ))}
          </div>
        }
      >
        {tab === "file" && file && (
          <span className="truncate font-mono text-[11px] text-faint">
            {file.path} · {formatBytes(file.size)}
            {file.truncated && " · truncated"}
          </span>
        )}
      </PaneHeader>

      <div className="min-h-0 flex-1 overflow-auto">
        {tab === "file" &&
          (file ? (
            <pre className="selectable min-w-max py-2 font-mono text-[12.5px] leading-[1.6]">
              {lines.map((line, i) => (
                <div key={i} className="flex hover:bg-raised/60">
                  <span className="w-12 shrink-0 pr-3 text-right text-faint select-none">{i + 1}</span>
                  <span className="pr-6">{line || " "}</span>
                </div>
              ))}
            </pre>
          ) : (
            <EmptyState
              icon={<Code2 className="size-5" />}
              title="No file open"
              body={
                <>
                  Type <code className="font-mono text-fg">/read path</code> in the thread to open a file from your
                  project here.
                </>
              }
            />
          ))}
        {tab === "preview" && (
          <EmptyState
            icon={<MonitorPlay className="size-5" />}
            title="Live website preview"
            body="The interactive preview of your running site plugs in here in Phase 4."
          />
        )}
        {tab === "diff" && (
          <EmptyState
            icon={<GitCompare className="size-5" />}
            title="Side-by-side diff"
            body="Red and green diffs of agent edits, reviewed before they apply, arrive in Phase 4."
          />
        )}
      </div>
    </>
  );
}
