import { useMemo, useState } from "react";

import { Columns } from "./Columns";
import { SidePanel } from "./SidePanel";
import { TheBand } from "./TheBand";
import { ThreadPane, type OpenedFile } from "./ThreadPane";
import { useFocusTask } from "./useFocusTask";
import { ViewerPane, type OpenedDiff, type ViewerTab } from "./ViewerPane";

/** Unified Playground: The Band on top; thread (left), viewer (center), agents and safety (right). */
export function Playground() {
  const focus = useFocusTask();
  const [opened, setOpened] = useState<OpenedFile | null>(null);
  const [picked, setPicked] = useState<OpenedDiff | null>(null);
  const [tab, setTab] = useState<ViewerTab>("file");

  // With no diff picked, the Diff tab shows every change of the task in focus.
  const combined = useMemo<OpenedDiff | null>(() => {
    const steps = focus.detail?.steps ?? [];
    const parts = steps.map((s) => focus.diffs[s.step_id]).filter((d): d is string => !!d);
    return parts.length ? { title: "All changes in the latest task", diff: parts.join("\n") } : null;
  }, [focus.detail, focus.diffs]);

  const openFile = (f: OpenedFile) => {
    setOpened(f);
    setTab("file");
  };
  const openDiff = (title: string, diff: string) => {
    setPicked({ title, diff });
    setTab("diff");
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <TheBand focus={focus} />
      <div className="min-h-0 flex-1">
        <Columns
          left={<ThreadPane onOpen={openFile} onOpenDiff={openDiff} />}
          center={<ViewerPane file={opened} diff={picked ?? combined} tab={tab} setTab={setTab} />}
          right={<SidePanel focus={focus} />}
        />
      </div>
    </div>
  );
}
