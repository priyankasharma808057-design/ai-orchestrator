import { FilePlus2, FileMinus2, FileDiff as FileDiffIcon } from "lucide-react";
import { Component, Suspense, lazy, useMemo, useState, type ReactNode } from "react";

import { parseUnifiedDiff, type FileDiff } from "../../lib/diff";
import { cx } from "../ui";

const MonacoDiff = lazy(() => import("./MonacoDiff"));

class Fallback extends Component<{ fallback: ReactNode; children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

/** Built-in side-by-side red/green view; also shown while Monaco loads or if it can't start. */
export function SideBySide({ file }: { file: FileDiff }) {
  return (
    <table className="selectable w-full table-fixed border-collapse font-mono text-[12px] leading-[1.55]" data-testid="diff-table">
      <tbody>
        {file.rows.map((r, i) =>
          r.kind === "gap" ? (
            <tr key={i}>
              <td colSpan={4} className="bg-raised/40 py-0.5 text-center text-[11px] text-faint">
                ⋯
              </td>
            </tr>
          ) : (
            <tr key={i}>
              <td className="w-10 pr-2 text-right align-top text-faint select-none">{r.left?.n}</td>
              <td className={cx("border-r border-line pr-3 align-top break-all whitespace-pre-wrap", r.left && r.kind !== "context" && "bg-danger/12 text-[#ffb3bd]")}>
                {r.left?.text ?? ""}
              </td>
              <td className="w-10 pr-2 text-right align-top text-faint select-none">{r.right?.n}</td>
              <td className={cx("pr-3 align-top break-all whitespace-pre-wrap", r.right && r.kind !== "context" && "bg-ok/12 text-[#a9f0cc]")}>
                {r.right?.text ?? ""}
              </td>
            </tr>
          ),
        )}
      </tbody>
    </table>
  );
}

export function DiffView({ diff, title }: { diff: string; title?: string }) {
  const files = useMemo(() => parseUnifiedDiff(diff), [diff]);
  const [index, setIndex] = useState(0);
  const file = files[Math.min(index, files.length - 1)];
  if (!file) return <p className="p-4 text-[12.5px] text-muted">This change has no line edits to show.</p>;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex shrink-0 items-center gap-1 overflow-x-auto border-b border-line px-2 py-1.5">
        {title && <span className="mr-1 shrink-0 text-[11.5px] text-faint">{title}</span>}
        {files.map((f, i) => {
          const Icon = f.isNew ? FilePlus2 : f.isDeleted ? FileMinus2 : FileDiffIcon;
          return (
            <button
              key={`${f.path}-${i}`}
              type="button"
              onClick={() => setIndex(i)}
              className={cx("flex h-7 shrink-0 items-center gap-1.5 rounded-md px-2 font-mono text-[11.5px]", i === index ? "bg-raised text-fg" : "text-faint hover:text-muted")}
            >
              <Icon className="size-3.5" />
              {f.path}
              <span className="text-ok">+{f.added}</span>
              <span className="text-danger">−{f.removed}</span>
            </button>
          );
        })}
      </div>
      <div className="min-h-0 flex-1 overflow-auto">
        <Fallback key={file.path + index} fallback={<SideBySide file={file} />}>
          <Suspense fallback={<SideBySide file={file} />}>
            <MonacoDiff file={file} />
          </Suspense>
        </Fallback>
      </div>
    </div>
  );
}
