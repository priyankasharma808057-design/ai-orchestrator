/** Unified-diff parsing for the side-by-side viewer and The Band's reuse figure. */

export interface DiffRow {
  kind: "context" | "add" | "del" | "change" | "gap";
  left?: { n: number; text: string };
  right?: { n: number; text: string };
}

export interface FileDiff {
  path: string;
  isNew: boolean;
  isDeleted: boolean;
  added: number;
  removed: number;
  rows: DiffRow[];
  /** Text of the old and new sides (hunks only, gaps marked) for Monaco's diff editor. */
  original: string;
  modified: string;
}

const GAP = "⋯";

export function parseUnifiedDiff(diff: string): FileDiff[] {
  const files: FileDiff[] = [];
  let cur: FileDiff | null = null;
  let left = 0;
  let right = 0;
  let dels: { n: number; text: string }[] = [];
  let adds: { n: number; text: string }[] = [];
  const orig: string[] = [];
  const mod: string[] = [];

  const flush = () => {
    if (!cur) return;
    const n = Math.max(dels.length, adds.length);
    for (let i = 0; i < n; i++) {
      const l = dels[i];
      const r = adds[i];
      cur.rows.push({ kind: l && r ? "change" : l ? "del" : "add", left: l, right: r });
    }
    dels = [];
    adds = [];
  };
  const finish = () => {
    flush();
    if (cur) {
      cur.original = orig.join("\n");
      cur.modified = mod.join("\n");
      files.push(cur);
    }
    orig.length = 0;
    mod.length = 0;
  };

  for (const line of diff.split("\n")) {
    if (line.startsWith("diff --git ")) {
      finish();
      const m = /^diff --git a\/(.+?) b\/(.+)$/.exec(line);
      cur = { path: m ? m[2] : line.slice(11), isNew: false, isDeleted: false, added: 0, removed: 0, rows: [], original: "", modified: "" };
      continue;
    }
    if (!cur && (line.startsWith("--- ") || line.startsWith("@@"))) {
      cur = { path: "changes", isNew: false, isDeleted: false, added: 0, removed: 0, rows: [], original: "", modified: "" };
    }
    if (!cur) continue;
    if (line.startsWith("new file mode")) cur.isNew = true;
    else if (line.startsWith("deleted file mode")) cur.isDeleted = true;
    else if (line.startsWith("--- ")) {
      if (line === "--- /dev/null") cur.isNew = true;
    } else if (line.startsWith("+++ ")) {
      if (line === "+++ /dev/null") cur.isDeleted = true;
      else if (cur.path === "changes") cur.path = line.slice(4).replace(/^b\//, "");
    } else if (line.startsWith("@@")) {
      flush();
      const m = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
      left = m ? Number(m[1]) : 1;
      right = m ? Number(m[2]) : 1;
      if (cur.rows.length > 0) {
        cur.rows.push({ kind: "gap" });
        orig.push(GAP);
        mod.push(GAP);
      }
    } else if (line.startsWith("+")) {
      adds.push({ n: right++, text: line.slice(1) });
      mod.push(line.slice(1));
      cur.added++;
    } else if (line.startsWith("-")) {
      dels.push({ n: left++, text: line.slice(1) });
      orig.push(line.slice(1));
      cur.removed++;
    } else if (line.startsWith(" ")) {
      flush();
      const text = line.slice(1);
      cur.rows.push({ kind: "context", left: { n: left++, text }, right: { n: right++, text } });
      orig.push(text);
      mod.push(text);
    }
  }
  finish();
  return files;
}

/**
 * Ponytail reuse: the share of added lines that went into files that already existed,
 * as opposed to brand-new files. Null when nothing was added.
 */
export function reuseShare(diffs: string[]): number | null {
  let existing = 0;
  let total = 0;
  for (const d of diffs) {
    for (const f of parseUnifiedDiff(d)) {
      total += f.added;
      if (!f.isNew) existing += f.added;
    }
  }
  return total === 0 ? null : existing / total;
}
