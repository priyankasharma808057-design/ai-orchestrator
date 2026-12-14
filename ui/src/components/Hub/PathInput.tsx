import { FolderOpen } from "lucide-react";

import { inTauri, pickAnyFolder, pickFile } from "../../lib/engine";
import { Button } from "../ui";

/** A full-path box with a Browse button in the desktop app. */
export function PathInput({
  label,
  value,
  onChange,
  folder = false,
  extensions,
  placeholder,
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  folder?: boolean;
  extensions?: string[];
  placeholder?: string;
}) {
  return (
    <label className="block text-[12px]">
      <span className="mb-1 block text-muted">{label}</span>
      <div className="flex gap-1.5">
        <input
          value={value}
          onChange={(e) => onChange(e.target.value)}
          placeholder={placeholder ?? (folder ? "C:\\Users\\you\\Documents\\Scans" : "C:\\Users\\you\\Documents\\invoice.pdf")}
          className="h-8 min-w-0 flex-1 rounded-lg bg-canvas/60 px-2.5 font-mono text-[12px] ring-1 ring-line outline-none placeholder:text-faint focus:ring-accent/50"
        />
        {inTauri && (
          <Button
            className="h-8"
            onClick={async () => {
              const p = folder ? await pickAnyFolder(label) : await pickFile(label, extensions);
              if (p) onChange(p);
            }}
          >
            <FolderOpen className="size-3.5" /> Browse
          </Button>
        )}
      </div>
    </label>
  );
}
