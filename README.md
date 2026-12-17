# Sutra

**Sutra** is a local-first AI orchestrator for Windows: one desktop app that plans work with a guiding model, hands it to cheaper worker models, checks it with a small model running on your own PC, and asks you before anything risky happens.

- **Local first.** Sutra AI Core runs on your PC through llama.cpp, only while it is needed. With its `.gguf` present, the core works fully offline.
- **Safe by default.** Deletes, registry edits and paths that escape the project are blocked until you approve them. Deleted files go to a 7-day quarantine. Secrets and personal data are masked before any text reaches a cloud model. API keys are kept in Windows Credential Manager.
- **One app.** A dark, glassy desktop UI (Tauri v2 + React), with the `Alt+Space` Aurora HUD (voice in, short spoken replies), a tray panel, a floating companion, a quick bar, an Explorer menu and a browser DevTools bridge.

## What's inside

| Phase | What it adds |
|---|---|
| 1. Foundation | Tauri shell with a Job Object so nothing outlives the app, the engine handshake and token auth, SQLite in WAL mode, the DPAPI key vault, the risk gate (green, yellow, red) and the 7-day quarantine |
| 2. Workers | Setup wizard, the on-demand local Watchdog AI (Sutra AI Core, Mode A and Mode B), worker model slots with key rotation and budgets, the Guide, and the task board |
| 3. Code | Project playground with Monaco, git worktrees for parallel workers, tree-sitter repo maps, sandboxed commands, auto-review and git snapshots |
| 4. Hub | MCP Hub, custom connectors and 1-click macros, triggers, the RAG Vault, a model Arena, analytics, and the 3-stage Smart OCR pipeline with Searchable PDFs and batch folder OCR to `.xlsx` or `.csv` |
| 5. Desktop | Tray mini-dashboard with Panic stop, the floating companion (HUD), the `Alt+Space` quick bar with screen-region capture and whisper.cpp push-to-talk, the Explorer right-click menu, the MV3 DevTools extension, the Nuitka engine build and the portable zip |
| 5+. Aurora | The Aurora HUD with a 3-tier command router (instant grammar, Sutra AI Core, cloud Guider AI), WhatsApp messaging with numbered chips and a Send/Cancel pill, a background lane for mail, calendar and web questions, hover-board reports with Revert, Piper voice replies with ducking and barge-in, Lite/Balanced/Performance profiles, Settings > Memory, Google and MCP connectors with Credential Manager, and the wizard's voice and model downloads |

## Repository layout

```
src-tauri/          Rust shell: windows, tray, hotkey, region capture, Explorer menu, engine sidecar
ui/                 React 19 + TypeScript + Tailwind v4 UI (one bundle for every window)
engine/             Python FastAPI engine: orchestrator, workers, local LLM, OCR, RAG, connectors
  tools/ocr_pipeline.py   3-stage Smart OCR (no PyTorch, TensorFlow, EasyOCR or PaddlePaddle)
browser-extension/  Chrome and Edge DevTools bridge (Manifest V3)
scripts/            build_engine.ps1 (Nuitka) and package_portable.ps1 (portable zip)
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for how the pieces fit together.

## Build it

**Read [BUILD_WINDOWS.md](BUILD_WINDOWS.md).** In short, on Windows with Rust (MSVC), Node 20+, Python 3.12 and the VS C++ Build Tools:

```powershell
git clone https://github.com/priyankasharma808057-design/ai-orchestrator.git Sutra
cd Sutra
py -3.12 -m venv .venv
.venv\Scripts\pip install -r engine\requirements-dev.txt
npm install
npm run tauri dev                                                     # run from source
powershell -ExecutionPolicy Bypass -File scripts\package_portable.ps1   # Sutra.exe + engine.exe + zip
```

## Your data

Everything Sutra stores lives in `%LOCALAPPDATA%\Sutra\` (`sutra.db`, `models\`, `quarantine\`, `macros\`, logs). Set `SUTRA_DATA_DIR` to keep it elsewhere.

## Tests

```powershell
cd engine; ..\.venv\Scripts\python -m pytest -q; cd ..   # engine
npm --prefix ui test                                      # UI
cd src-tauri; cargo test; cd ..                           # shell
```
