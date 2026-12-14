/**
 * Monaco's side-by-side diff editor, bundled with the app (no CDN), so it works offline.
 * Loaded lazily: the editor is only downloaded into memory the first time a diff is opened.
 */
import { DiffEditor, loader } from "@monaco-editor/react";
import * as monaco from "monaco-editor";
import EditorWorker from "monaco-editor/esm/vs/editor/editor.worker?worker";

import type { FileDiff } from "../../lib/diff";

self.MonacoEnvironment = { getWorker: () => new EditorWorker() };
loader.config({ monaco });

monaco.editor.defineTheme("sutra-obsidian", {
  base: "vs-dark",
  inherit: true,
  rules: [],
  colors: {
    "editor.background": "#0d0e11",
    "editorGutter.background": "#0d0e11",
    "editor.lineHighlightBackground": "#ffffff08",
    "editorLineNumber.foreground": "#4b4a46",
    "diffEditor.insertedTextBackground": "#3ccf9130",
    "diffEditor.removedTextBackground": "#f0576b30",
    "diffEditor.insertedLineBackground": "#3ccf9118",
    "diffEditor.removedLineBackground": "#f0576b18",
    "diffEditor.diagonalFill": "#ffffff0a",
    "scrollbarSlider.background": "#ffffff14",
  },
});

const LANG: Record<string, string> = {
  ts: "typescript", tsx: "typescript", js: "javascript", jsx: "javascript", mjs: "javascript", cjs: "javascript",
  py: "python", rs: "rust", go: "go", java: "java", cs: "csharp", cpp: "cpp", cc: "cpp", c: "c", h: "cpp",
  json: "json", md: "markdown", css: "css", scss: "scss", html: "html", vue: "html", yml: "yaml", yaml: "yaml",
  toml: "ini", sql: "sql", sh: "shell", ps1: "powershell", rb: "ruby", php: "php", kt: "kotlin", swift: "swift",
};

export default function MonacoDiff({ file }: { file: FileDiff }) {
  const ext = file.path.split(".").pop()?.toLowerCase() ?? "";
  return (
    <DiffEditor
      height="100%"
      theme="sutra-obsidian"
      language={LANG[ext] ?? "plaintext"}
      original={file.original}
      modified={file.modified}
      options={{
        readOnly: true,
        renderSideBySide: true,
        minimap: { enabled: false },
        fontFamily: "JetBrains Mono Variable, Cascadia Code, Consolas, monospace",
        fontSize: 12.5,
        scrollBeyondLastLine: false,
        renderOverviewRuler: false,
        automaticLayout: true,
      }}
    />
  );
}
