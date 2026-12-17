import { AnimatePresence, motion } from "framer-motion";
import { X } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";

import { desktop, onDesktopEvent, type LaunchRequest } from "../../lib/desktop";
import type { Job } from "../../lib/hub";
import type { Project } from "../../lib/types";
import { useEngine } from "../Shell/EngineProvider";

interface Notice {
  id: string;
  text: string;
  tone: "info" | "ok" | "danger";
}

function baseName(path: string): string {
  return path.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || path;
}

function samePath(a: string, b: string): boolean {
  const norm = (p: string) => p.replace(/[\\/]+$/, "").replace(/\\/g, "/").toLowerCase();
  return norm(a) === norm(b);
}

/** Finds or adds the project for a folder opened from File Explorer. */
export async function projectForFolder(
  path: string,
  projects: Project[],
  add: (name: string, root: string) => Promise<Project>,
): Promise<Project> {
  return projects.find((p) => samePath(p.root_path, path)) ?? (await add(baseName(path), path));
}

/**
 * Main-window glue for the desktop companions: keeps the floating companion and the quick bar
 * hotkey in step with Settings, and carries out requests from the Explorer menu.
 */
export function DesktopSync({ onOpenPlayground }: { onOpenPlayground: () => void }) {
  const { client, settings, setSettings, refreshProjects, selectProject, subscribe } = useEngine();
  const [notices, setNotices] = useState<Notice[]>([]);
  const searchJobs = useRef(new Map<string, string>());

  const notify = useCallback((text: string, tone: Notice["tone"] = "info") => {
    const id = crypto.randomUUID();
    setNotices((n) => [...n.slice(-3), { id, text, tone }]);
    setTimeout(() => setNotices((n) => n.filter((x) => x.id !== id)), tone === "danger" ? 15000 : 9000);
  }, []);

  const hudMode = settings?.hud_mode;
  const hotkey = settings?.quickbar_hotkey;
  const hotkeyTarget = settings?.hotkey_target;

  useEffect(() => {
    if (hudMode) void desktop.setHudVisible(hudMode !== "off");
  }, [hudMode]);

  useEffect(() => {
    if (!hotkey) return;
    desktop
      .setHotkey(hotkey)
      .then((actual) => {
        if (actual && actual !== hotkey) notify(`${hotkey} is taken by another app, so the quick bar uses ${actual}.`);
      })
      .catch((e) => notify(`Quick bar shortcut: ${e instanceof Error ? e.message : String(e)}`, "danger"));
  }, [hotkey, notify]);

  useEffect(() => {
    if (hotkeyTarget) void desktop.setHotkeyTarget(hotkeyTarget).catch(() => {});
  }, [hotkeyTarget]);

  // The tray menu can switch the companion on or off; remember that choice.
  useEffect(
    () =>
      onDesktopEvent<boolean>("hud://visibility", (visible) => {
        void client.updateSettings({ hud_mode: visible ? "animated" : "off" }).then(setSettings);
      }),
    [client, setSettings],
  );

  const handle = useCallback(
    async (req: LaunchRequest) => {
      try {
        if (req.kind === "open") {
          const project = await projectForFolder(req.path, await refreshProjects(), client.addProject);
          await refreshProjects();
          selectProject(project.id);
          onOpenPlayground();
          notify(`Opened ${project.name}.`, "ok");
        } else {
          const job = await client.makeSearchable(req.path);
          searchJobs.current.set(job.id, baseName(req.path));
          notify(`Making ${baseName(req.path)} searchable. The new PDF is saved next to it.`);
        }
      } catch (e) {
        notify(`${req.kind === "open" ? "Could not open" : "Could not convert"} ${baseName(req.path)}: ${e instanceof Error ? e.message : String(e)}`, "danger");
      }
    },
    [client, refreshProjects, selectProject, onOpenPlayground, notify],
  );

  useEffect(() => {
    const drain = () => void desktop.takeLaunchRequests().then((list) => list.forEach((r) => void handle(r)));
    drain();
    return onDesktopEvent("launch://request", drain);
  }, [handle]);

  useEffect(
    () =>
      subscribe((m) => {
        if (m.type === "panic") {
          notify(`Panic stop: ${m.tasks} task${m.tasks === 1 ? "" : "s"} and ${m.jobs} job${m.jobs === 1 ? "" : "s"} stopped. Paid calls are paused until you resume them on the Dashboard.`, "danger");
        } else if (m.type === "bridge.capture") {
          notify(`Browser capture received from ${m.capture.title || m.capture.page_url}. It's ready in the quick bar.`);
        } else if (m.type === "job.done") {
          const job = m.job as Job<{ file?: string; pages?: number }>;
          const name = searchJobs.current.get(job.id);
          if (!name) return;
          searchJobs.current.delete(job.id);
          if (job.status === "done" && job.result?.file) notify(`${name} is searchable now: ${baseName(job.result.file)}.`, "ok");
          else notify(`Could not make ${name} searchable: ${job.error ?? job.status}.`, "danger");
        }
      }),
    [subscribe, notify],
  );

  return (
    <div className="pointer-events-none fixed right-4 bottom-4 z-40 flex w-[360px] flex-col gap-2" aria-live="polite">
      <AnimatePresence>
        {notices.map((n) => (
          <motion.div
            key={n.id}
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 4 }}
            className="pointer-events-auto flex items-start gap-2 rounded-xl border border-line bg-[#121316]/95 px-3 py-2.5 text-[12.5px] shadow-xl backdrop-blur overflow-hidden"
          >
            <span className={n.tone === "danger" ? "mt-1 size-2 shrink-0 rounded-full bg-danger" : n.tone === "ok" ? "mt-1 size-2 shrink-0 rounded-full bg-ok" : "mt-1 size-2 shrink-0 rounded-full bg-accent"} />
            <span className="flex-1">{n.text}</span>
            <button type="button" aria-label="Dismiss" onClick={() => setNotices((x) => x.filter((y) => y.id !== n.id))} className="text-faint hover:text-fg">
              <X className="size-3.5" />
            </button>
          </motion.div>
        ))}
      </AnimatePresence>
    </div>
  );
}
