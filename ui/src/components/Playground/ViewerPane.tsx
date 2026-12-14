import { Code2, GitCompare, MonitorPlay } from "lucide-react";

import { EmptyState, PaneHeader, cx, formatBytes } from "../ui";
import { DiffView } from "./DiffView";
import { PreviewPane } from "./PreviewPane";
import type { OpenedFile } from "./ThreadPane";

export type ViewerTab = "file" | "preview" | "diff";

export interface OpenedDiff {
  title: string;
  diff: string;
}

export function ViewerPane({
  file,
  diff,
  tab,
  setTab,
}: {
  file: OpenedFile | null;
  diff: OpenedDiff | null;
  tab: ViewerTab;
  setTab: (t: ViewerTab) => void;
}) {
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
        {tab === "diff" && diff && <span className="truncate text-[11px] text-faint">{diff.title}</span>}
        {tab === "file" && file && (
          <span className="truncate font-mono text-[11px] text-faint">
            {file.path} · {formatBytes(file.size)}
            {file.truncated && " · truncated"}
          </span>
        )}
      </PaneHeader>

      <div className={cx("min-h-0 flex-1", tab === "file" ? "overflow-auto" : "overflow-hidden")}>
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
        {tab === "preview" && <PreviewPane />}
        {tab === "diff" &&
          (diff ? (
            <DiffView diff={diff.diff} title={diff.title} />
          ) : (
            <EmptyState
              icon={<GitCompare className="size-5" />}
              title="No changes to compare yet"
              body="When an agent edits files, its changes show here side by side, red for removed lines and green for added ones."
            />
          ))}
      </div>
    </>
  );
}
