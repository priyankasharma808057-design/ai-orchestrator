# Building Sutra on Windows

This guide takes a fresh Windows 10 or 11 (x64) PC from `git clone` to a working `Sutra.exe`, a compiled `engine.exe`, and a portable `.zip`.

Sutra has two halves:

| Part | Folder | Built with | Output |
|---|---|---|---|
| Desktop shell and UI | `src-tauri/`, `ui/` | Rust + Tauri v2, React + Vite | `src-tauri\target\release\Sutra.exe` (the UI is embedded) |
| Local engine | `engine/` | Python 3.12 + FastAPI, compiled by Nuitka | `bin\engine.exe` and its files |

At launch `Sutra.exe` looks for `bin\engine.exe` next to itself, and falls back to running `engine\main.py` with Python. So you can run Sutra from source first and compile the engine later.

---

## 1. Install the tools (once)

Run these in **PowerShell**. `winget` ships with Windows 10 21H2+ and Windows 11.

```powershell
winget install --id Git.Git -e
winget install --id OpenJS.NodeJS.LTS -e
winget install --id Python.Python.3.12 -e
winget install --id Rustlang.Rustup -e
winget install --id Microsoft.VisualStudio.2022.BuildTools -e --override "--quiet --wait --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
```

Then close and reopen PowerShell so the new `PATH` applies, and check:

```powershell
git --version; node --version; py -3.12 --version; rustc --version; cargo --version
rustup default stable-x86_64-pc-windows-msvc
```

| Tool | Version used and tested | Why |
|---|---|---|
| Rust (MSVC toolchain) | latest stable | Tauri v2 shell |
| Visual Studio Build Tools, "Desktop development with C++" | 2022 | MSVC linker for Rust; C compiler for Nuitka |
| Node.js | 20 or 22 LTS | Vite, React, the Tauri CLI |
| Python | 3.12 (3.11 also works) | the engine. Nuitka supports 3.12 best |
| WebView2 runtime | any | built into Windows 11. On Windows 10 the setup wizard installs it, or run `winget install Microsoft.EdgeWebView2Runtime` |

---

## 2. Get the code and its dependencies

```powershell
git clone https://github.com/priyankasharma808057-design/ai-orchestrator.git Sutra
cd Sutra

# Engine: a venv in .venv (Sutra's dev build finds it there automatically)
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\pip install -r engine\requirements-dev.txt

# UI and the Tauri CLI (postinstall also installs ui\node_modules)
npm install
```

`engine\requirements.txt` installs FastAPI, uvicorn, httpx, psutil, tree-sitter parsers, PyMuPDF, RapidOCR on ONNX Runtime, openpyxl, Pillow and the `winrt-*` packages for Windows OCR. Nothing in it pulls PyTorch, TensorFlow, EasyOCR or PaddlePaddle.

---

## 3. Run the tests

```powershell
# Engine (pytest): 279 pass and 1 skip on Linux. On Windows the POSIX-shell tests skip and the DPAPI vault test runs instead
cd engine; ..\.venv\Scripts\python -m pytest -q; cd ..

# UI (Vitest + jsdom): 43 tests
npm --prefix ui test
npm run typecheck

# Desktop shell (Rust)
cd src-tauri; cargo test; cd ..
```

---

## 4. Run Sutra from source (development)

```powershell
npm run tauri dev
```

This starts Vite on port 1420, builds the Rust shell in debug mode and opens the **Sutra** window. In a debug build the shell treats the repository as the app folder and runs `engine\main.py` with `.venv\Scripts\python.exe`. To use another Python, set `SUTRA_PYTHON` to its path first.

---

## 5. Build the release `Sutra.exe`

```powershell
npm run tauri build
```

The first build takes a few minutes. The result is `src-tauri\target\release\Sutra.exe`. It is a single file with the UI, icons and Monaco editor embedded, so it works fully offline. Installers are switched off (`bundle.active: false`) because Sutra ships as a portable folder.

`Sutra.exe` on its own still needs the engine. Either keep the `engine\` folder and `.venv` next to it, or compile the engine (next step).

---

## 6. Compile the engine with Nuitka

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_engine.ps1
```

The script:

1. installs Nuitka into `.venv`;
2. compiles `engine\main.py` in standalone mode with MSVC. All options live in the `# nuitka-project:` lines at the top of `engine\main.py`, including `db\schema.sql`, RapidOCR's ONNX models, uvicorn, websockets and the `winrt` packages;
3. starts the new `engine.exe` against a throwaway data folder and checks that it prints `SUTRA_READY`;
4. copies the result into `bin\`, so `bin\engine.exe` sits next to its DLLs.

The first compile takes 10 to 30 minutes. Antivirus software sometimes slows Nuitka a lot. Excluding the `build\` folder for the duration helps.

Options: `-Python <path>` for another interpreter, `-Dest <folder>` for another output folder, `-SkipInstall` to skip the pip step.

---

## 7. Make the portable `.zip`

```powershell
powershell -ExecutionPolicy Bypass -File scripts\package_portable.ps1
```

This runs steps 5 and 6 and assembles:

```
dist\Sutra\
  Sutra.exe
  bin\engine.exe  (+ its DLLs and package folders)
  bin\llama\      (only with -BundleTools)
  bin\whisper\    (only with -BundleTools)
  bin\mingit\     (only with -BundleTools)
  browser-extension\
  README.md, BUILD_WINDOWS.md, READ ME FIRST.txt
```

and zips it as `dist\Sutra-0.1.0-win-x64-portable.zip`.

| Option | Effect |
|---|---|
| `-BundleTools` | Downloads the latest llama.cpp, whisper.cpp and MinGit release zips from GitHub into `bin\`, so a new PC needs no download for them |
| `-LlamaVariant vulkan` | Bundles the Vulkan build of llama.cpp (AMD, Intel and NVIDIA GPUs) instead of the CPU build |
| `-SkipTauri`, `-SkipEngine` | Reuse the last `Sutra.exe` or `bin\engine.exe` |
| `-OutDir <folder>` | Where the folder and zip go (default `dist\`) |

Models are never put in the zip. They are 2.4 GB and more, and the setup wizard downloads and checks them.

---

## 8. Where Sutra keeps your data (changed)

The original plan kept everything in a portable `APP_ROOT\data` folder beside the exe. **Sutra now keeps your data in `%LOCALAPPDATA%\Sutra\`**, so the app folder can be read-only, updated by replacing it, or kept in `Program Files`:

```
%LOCALAPPDATA%\Sutra\
  sutra.db          SQLite in WAL mode (projects, tasks, settings, analytics)
  models\           GGUF weights (Qwen3-4B, whisper models, optional vision model)
  quarantine\       soft-deleted files, purged after 7 days
  macros\           saved 1-click workflows
  bin\              tools the setup wizard downloads (llama.cpp, MinGit, whisper.cpp)
  worktrees\  logs\  cache\  captures\  venv\
```

To keep the data somewhere else, for example on a USB drive for a truly portable install, set `SUTRA_DATA_DIR` before starting Sutra:

```powershell
setx SUTRA_DATA_DIR "E:\SutraData"
```

Sutra finds llama.cpp, whisper.cpp and MinGit in either the data folder's `bin\` (where the wizard downloads them) or the app folder's `bin\` (where `-BundleTools` puts them).

---

## 9. Linking the local model (Qwen3-4B)

On first launch the **setup wizard** checks WebView2, the VC++ runtime, Git, llama.cpp and the model, and installs what is missing. For the model it offers:

| Preset | File | Size | Suggested for |
|---|---|---|---|
| Qwen3-4B Q4_K_M (default) | `Qwen3-4B-Q4_K_M.gguf` | 2.4 GB | 8 GB RAM |
| Qwen3-4B Q5_K_M | `Qwen3-4B-Q5_K_M.gguf` | 2.8 GB | 16 GB RAM |

Downloads resume after an interruption and are checked against the SHA-256 that Hugging Face publishes.

Three ways to link a model:

1. **Preset**: pick it in the wizard and press Install.
2. **Custom GGUF** (for example your own fine-tune): paste its `https://` link and, if you have it, its SHA-256 in the wizard. To get back to the wizard later, open **Settings → Local Watchdog AI → Verify and repair**.
3. **A file you already have**: copy it into `%LOCALAPPDATA%\Sutra\models\` under the same file name that the chosen link ends with (for the default, `Qwen3-4B-Q4_K_M.gguf`). The wizard then shows the model as installed and skips the download.

How Sutra runs it:

- llama-server is **never started at launch** and never kept loaded while idle. It starts when a job needs the local model and stops 15 to 30 seconds after the last job (**Settings → Local Watchdog AI → Unload after idle**), which frees RAM and VRAM.
- Threads are capped at half your physical cores; context is 2048 tokens by default (4096 max, used for long OCR structuring); GPU layers are sized to the VRAM that is free at that moment.
- **Mode A** (deep planning and structuring) lets Qwen3 think, then answers. **Mode B** (fast routing and checks) asks for one JSON object with at most a short thought.
- An optional **local vision model** for offline OCR of handwriting and charts: put a vision GGUF and its `mmproj` file in `models\` and type their file names in **Settings → Documents and OCR**. llama-server is then started with `--mmproj`, only for the pages that need it.

Once the `.gguf` is present the core works fully offline. Cloud models are optional, are added in **Settings → Worker models**, and only ever receive text after secrets and personal data have been masked.

---

## 10. Smart OCR and Searchable PDFs

The 3-stage pipeline (`engine\tools\ocr_pipeline.py`):

1. **Local OCR, no model.** PDF pages with real text are read by PyMuPDF. Scanned pages and images are read by **Windows OCR** (built into Windows 10/11) or **RapidOCR** on ONNX Runtime (CPU). Pages that read poorly are flagged.
2. **Structuring, local.** Qwen3-4B (Mode A) turns the text into Markdown, JSON, CSV or Excel, or repairs noisy OCR.
3. **Vision, only for flagged pages.** A cloud vision model gets the page with secrets and personal data blacked out, or, with **offline only** on, the local vision model from section 9.

Windows OCR uses the OCR language packs installed in Windows. To add one (here Hindi), in an **administrator** PowerShell:

```powershell
Get-WindowsCapability -Online | Where-Object Name -like 'Language.OCR*'   # list what's available
Add-WindowsCapability -Online -Name "Language.OCR~~~hi-IN~0.0.1.0"
```

or use **Settings → Time & language → Language & region → Add a language**. RapidOCR needs no language packs: its ONNX models ship inside the Python package. Choose the engine in Sutra's **Settings → Documents and OCR**.

Where to use it:

- **Make Searchable PDF**: in **MCP Hub → Documents and OCR**, or from Explorer (section 12). Sutra writes `<name>.searchable.pdf` next to the original with an invisible text layer, so you can search and copy text.
- **RAG Vault auto-OCR**: scanned PDFs and images added to a project's vault are OCR'd automatically before they are indexed.
- **Batch folder OCR**: in the same tab, pick a folder and get one `.xlsx` or `.csv` that covers every document in it (optionally with subfolders, and a searchable PDF for each).

---

## 11. Voice input (optional)

The quick bar has a hold-to-talk microphone that transcribes on your PC with whisper.cpp. In **Settings → Quick bar and voice**, press **Install voice**: it downloads `whisper-bin-x64.zip` from the whisper.cpp releases and the model you chose (`tiny` 75 MB, `base` 142 MB, `small` 466 MB) into `models\`. With `-BundleTools` the program part is already in the zip.

---

## 12. Desktop companions

| Feature | How to use it | Notes |
|---|---|---|
| **Quick bar** | `Alt+Space` anywhere | If another app holds Alt+Space (PowerToys Run does by default), Sutra uses `Ctrl+Alt+Space` and says so. Change it in **Settings → Desktop companions**. Ask, start a task, or read text from a screen region (the crop button) offline. |
| **Floating companion (HUD)** | On by default, bottom-right | Shows Planning, Coding, Inspecting and Awaiting approval, worker badges and inline Allow/Deny. Switch between *Animated* and *Minimal pill*, or turn on *click-through*. Double-click opens Sutra. |
| **Tray** | The Sutra icon by the clock | Left-click for API health, active workers and the two-press **Panic stop**. Right-click for the menu. Closing the main window quits Sutra. |
| **Explorer menu** | Off by default. Turn on in **Settings → Desktop companions** | Adds **Open in Sutra** to folders and folder backgrounds, and **Convert to Searchable PDF with Sutra** to PDF, PNG, JPG, TIFF and BMP files. It writes only under `HKEY_CURRENT_USER\Software\Classes` (no admin needed) and turning it off removes exactly those keys. On Windows 11 the entries are under **Show more options** (Shift+F10). |

---

## 13. Browser DevTools bridge

See `browser-extension\README.md`. In short: turn on **Settings → Browser DevTools bridge** and copy the pairing key, load the `browser-extension` folder with **Load unpacked** in `chrome://extensions` or `edge://extensions`, and paste the key in the extension's options. The bridge listens only on `127.0.0.1:47821`, accepts only this extension's ID (`bdhefkhmdmkckabdfckhdiholhlddikd`) and the pairing key, and masks secrets before a capture can reach a model. Network logs are off unless you turn them on.

---

## 14. Icons and branding

Icons are generated from one 2048×2048 source, the Sutra mark without its watermark:

```powershell
npx tauri icon src-tauri\icons\sutra-icon-clean.png
```

The window title is **Sutra**, the tray tooltip is **Sutra — Local AI Orchestrator**, and the bundle identifier is `app.sutra.desktop`.

---

## 15. Troubleshooting

| Symptom | Fix |
|---|---|
| `link.exe not found` or `cl.exe not found` | Install the VS Build Tools C++ workload (section 1) and open a new terminal |
| `npm run tauri build` fails in `beforeBuildCommand` | Run `npm install` again, then `npm run build` to see the UI error |
| Sutra shows "Engine not found" | Build `bin\engine.exe` (section 6) or keep `engine\` and `.venv` beside `Sutra.exe` |
| Engine exits with `not_writable` | `%LOCALAPPDATA%\Sutra` is not writable. Set `SUTRA_DATA_DIR` to a folder you own |
| Engine exits with `already_running` | Another Sutra is open. Sutra is single-instance, so use the tray icon |
| Nuitka: "Python from Microsoft Store is not supported" | Use the python.org or winget Python 3.12, not the Store one |
| Windows OCR says it has no language pack | Add one as in section 10, or set **Settings → Documents and OCR → OCR engine** to RapidOCR |
| `Alt+Space` does nothing | Another app has it. Sutra falls back to `Ctrl+Alt+Space`, or pick a shortcut in Settings |
| Explorer entries don't show | On Windows 11 look under **Show more options**. Restart Explorer if needed |

---

## What was verified on Linux, and what needs your Windows PC

Built and tested in a Linux VM: all engine tests (pytest), all UI tests (Vitest), the TypeScript build, the Vite production build, `cargo test`, and `cargo check` for both Linux and `x86_64-pc-windows-msvc` (so the Windows-only Rust code compiles). The engine was also compiled with Nuitka on Linux to check that the build options work.

Only a Windows PC can confirm: the tray, transparent click-through overlays, the global shortcut, screen-region capture (GDI), the Explorer menu (registry), Windows OCR (WinRT), the DPAPI vault, whisper.cpp voice input, the Nuitka MSVC build of `engine.exe`, and the extension in a real browser.
