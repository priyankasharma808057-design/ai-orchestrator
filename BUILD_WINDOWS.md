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
# Engine (pytest): 416 pass and 1 skip on Linux. On Windows the POSIX-shell tests skip and the DPAPI vault test runs instead
cd engine; ..\.venv\Scripts\python -m pytest -q; cd ..

# UI (Vitest + jsdom): 67 tests
npm --prefix ui test
npm run typecheck

# Desktop shell (Rust): 11 tests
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
  sounds\         Aurora HUD chimes (listen, processing, needs_input, success, blocked)
  bin\engine.exe  (+ its DLLs and package folders, and assets\breath for voice replies)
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
  models\           GGUF weights (Sutra AI Core, whisper models, optional vision model)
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

## 9. Sutra AI Core, the local model

On first launch (and whenever a required part is missing) Sutra shows a minimal screen with its logo and two buttons, **Install Dependencies** and **Quit**. Install Dependencies downloads, checks and places everything Sutra AI needs (section 17). The app only ever calls the model **Sutra AI**:

| Profile in Settings | File saved as | Size | Suggested for |
|---|---|---|---|
| Sutra AI (Lite) | `sutra-ai-q3_k_m.gguf` | 2.0 GB | 8 GB laptops |
| Sutra AI (Balanced), the default | `sutra-ai-q4_k_m.gguf` | 2.4 GB | 16 GB RAM, and High Quality under 8 GB VRAM |
| Sutra AI (High Quality) | `sutra-ai-q5_k_m.gguf` | 2.8 GB | a graphics card with 8 GB+ VRAM |

With a manifest, the file named in it (normally `sutra-ai-q4_k_m.gguf`) is used. Without one, Sutra falls back to the built-in download links in `engine/core/bootstrap.py` (`BUILTIN_MODELS`). Files downloaded by older builds under their old names are renamed to these on the next start. Turn on **Skip Sutra AI Core** in **Settings → Sutra AI Engine** to leave the model out completely.

Downloads resume after an interruption and are checked against SHA-256.

Three ways to link a model:

1. **Install Dependencies** on the first-run screen, or **Settings → Dependencies & Storage → Re-install**.
2. **Custom GGUF** (for example your own fine-tune): **Settings → Dependencies & Storage → Advanced setup** opens the older setup wizard, where you can paste an `https://` link and its SHA-256.
3. **A file you already have**: copy it into `%LOCALAPPDATA%\Sutra\models\` as `sutra-ai-q4_k_m.gguf` (or the name for your profile). Sutra then shows it as installed and skips the download.

How Sutra runs it:

- llama-server is **never started at launch** and never kept loaded while idle. It starts when a job needs the local model and stops after 20 s (Lite), 45 s (Balanced) or 60 s (Performance) without a job, which frees RAM and VRAM.
- The **Resource Governor** picks the profile from your RAM and dedicated VRAM (**Settings → Sutra AI Engine → Active model profile** can override it): Lite runs Q3_K_M with a 2048 context and a q8_0 KV cache on the CPU; Balanced runs Q4_K_M with 3072; Performance runs Q4/Q5 with 4096, `-ngl 99` and flash attention. Threads are physical cores minus 2, and llama-server runs at below-normal priority. When free RAM drops under 1.5 GB, Sutra skips the local model and sends the request to your cloud Guider.
- **Mode A** (deep planning and structuring) lets Sutra AI Core think, then answers. **Mode B** (fast routing and checks) asks for one JSON object with at most a short thought.
- An optional **local vision model** for offline OCR of handwriting and charts: put a vision GGUF and its `mmproj` file in `models\` and type their file names in **Settings → Documents and OCR**. llama-server is then started with `--mmproj`, only for the pages that need it.

Once the `.gguf` is present the core works fully offline. Cloud models are optional, are added in **Settings → Worker models**, and only ever receive text after secrets and personal data have been masked.

---

## 10. Smart OCR and Searchable PDFs

The 3-stage pipeline (`engine\tools\ocr_pipeline.py`):

1. **Local OCR, no model.** PDF pages with real text are read by PyMuPDF. Scanned pages and images are read by **Windows OCR** (built into Windows 10/11) or **RapidOCR** on ONNX Runtime (CPU). Pages that read poorly are flagged.
2. **Structuring, local.** Sutra AI Core (Mode A) turns the text into Markdown, JSON, CSV or Excel, or repairs noisy OCR.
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

## 11. Voice input and voice replies

Speech is turned into text on your PC by whisper.cpp, with a Hinglish prompt so mixed Hindi and English comes out right. The voice model follows your profile: `base-q5_1` (57 MB) on Lite, `small-q5_1` (181 MB) otherwise. You can still pick `tiny`, `base` or `small` in **Settings → Quick bar and voice**. With `-BundleTools` the whisper program is already in the zip.

Voice replies use **Piper** (`hi_IN-pratham-medium` for Hindi and Hinglish, `en_US-ryan-medium` for English). The Windows voice (en-IN) is used on Lite and until Piper is downloaded. **Settings → Voice & Controls** sets the mode: **Auto** speaks a short summary only when you asked by voice, **Always speak the brief**, or **Chimes only**. Extra Hindi voices (Rohan, Priyamvada) can be downloaded and removed there.

The earlier rule "Strictly No TTS Voice Output" is replaced by the Aurora specification. Only the one or two sentence summary is ever spoken, and **Chimes only** turns speech off.

---

## 12. Desktop companions

| Feature | How to use it | Notes |
|---|---|---|
| **Aurora HUD** | `Alt+Space` anywhere | A pill at the top of the screen that listens, then opens apps, messages contacts on WhatsApp, answers mail and calendar questions in the background, or hands real work to your Guider AI. It never takes focus from the app you are typing in. See section 16. |
| **Quick bar** | Set **Settings → Voice & Controls → Alt+Space opens** to *Quick bar* | If another app holds Alt+Space (PowerToys Run does by default), Sutra uses `Ctrl+Alt+Space` and says so. Change it in **Settings → Desktop companions**. Ask, start a task, or read text from a screen region (the crop button) offline. Drag it by its edge or any empty spot; it reopens where you left it. Double-click the edge to put it back at the top centre. |
| **Floating companion (HUD)** | On by default, bottom-right | Shows Planning, Coding, Inspecting and Awaiting approval, worker badges and inline Allow/Deny. Switch between *Animated* and *Minimal pill*, or turn on *click-through*. Drag it anywhere (it stays there next time, unless that spot is now off-screen); double-click opens Sutra. |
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
| A window shows an error card instead of the app | Something in that window crashed, often because a model or voice file isn't downloaded yet. Press **Try again**, or fetch the files in **Setup**. The rest of Sutra keeps running |
| "Hey Sutra" does nothing | Open **Settings → Wake word**: the box under the switches says which engine listens or what is missing. Windows must allow microphone access for desktop apps (Settings → Privacy & security → Microphone) |
| The quick bar or companion is off-screen after unplugging a monitor | Open it again: Sutra moves a window back to the top centre (quick bar) or bottom-right (companion) when its last spot isn't on any screen |

---

## 16. Aurora HUD, connectors and voice files

**First run.** The setup wizard now has a **Voice and AI files** step. It lists whisper, the voice model, Piper and its two default voices, and Sutra AI Core for your profile, with the total download size. Downloads resume after an interruption and are checked against SHA-256. Piper's Windows build comes from the archived `rhasspy/piper` releases, the last that ship `piper_windows_amd64.zip`.

**Using the HUD.**

1. Press `Alt+Space` and speak, for example "WhatsApp kholo", "lofi YouTube pe chalao", "aaj ke emails dikhao" or "Rahul ko WhatsApp pe message bhejo".
2. If a name fits several contacts, numbered chips appear: say "2 number wala" or tap one.
3. Sutra opens the chat and listens for 2.5 seconds. If you say nothing, a light-red banner asks you to type or speak the message.
4. The message is pasted into WhatsApp and a 2-second Send/Cancel pill counts down. Say "bhej do" at the end to send at once.
5. When longer work finishes, a summary card shows 2 to 3 points. **Details** opens the drawer with emails, file changes (with **Revert**), sources and raw results. Esc closes it.

Add contacts in **Settings → Contacts** (by hand or from a `.vcf` export).

**Google (Gmail, Calendar, Drive).** Sutra has no Google client of its own, so you create one:

1. In Google Cloud Console, create a project and enable the Gmail, Calendar, Drive and People APIs.
2. Set up the OAuth consent screen (External, add yourself as a test user).
3. Create an OAuth client ID of type **Desktop app**.
4. Paste the client ID and secret in **Settings → Connectors & MCP**, then press **Connect** for each service. Your browser opens Google's sign-in, and the token is kept in Windows Credential Manager.

**MCP servers.** Paste a `{"mcpServers": {...}}` block (the Claude Desktop format) in **Settings → Connectors & MCP**. Keys in `env` go to Credential Manager. Each server waits for your approval in the MCP Hub, starts only when a request needs it and stops after 45 seconds idle. Press **Discover** once to cache its tools. Reading tools run on their own; anything that writes waits for Send on the HUD.

**Secrets.** API keys and tokens are kept in Windows Credential Manager as `Sutra/<name>` (Control Panel → Credential Manager → Windows Credentials). A `vault.enc` from an older build is moved there on first start.

**Wake word "Hey Sutra".** Off by default. Turn it on in **Settings → Wake word**. While it is on, the main window streams the microphone to the local engine, which listens for the phrase and opens the HUD, listening. Nothing is recorded or sent off the PC. There are three ways to listen:

| Engine | What it needs | Notes |
|---|---|---|
| **Your `hey_sutra.onnx`** | An openWakeWord model trained on "Hey Sutra", plus the wake-word feature models (**Download** in the same section, about 2.4 MB) | Choose the file with **Choose .onnx file**, or copy it to `%LOCALAPPDATA%\Sutra\models\wakeword\hey_sutra.onnx` and switch the wake word off and on. Sutra checks that it is an openWakeWord classifier (input `[1, N, 96]`) before using it |
| **Built-in "Hey Sutra"** | Voice input (whisper.cpp), installed in Setup | Works now, with no extra model. A light energy gate finds short phrases with a pause after them and asks whisper whether they say "Hey Sutra" or "हे सूत्र". Uses a little CPU each time you speak a short phrase |
| **Test word "Hey Jarvis"** | The openWakeWord "Hey Jarvis" model and the feature models (**Download**, about 3.7 MB with the feature models) | Only for trying the wake word pipeline before your own model exists |

**Automatic** (the default) uses your `hey_sutra.onnx` when it is installed and usable, and the built-in "Hey Sutra" until then. **Sensitivity** moves the score threshold; raise it if Sutra misses you, lower it if it wakes by mistake. To train your own model, use openWakeWord's automatic training notebook with the phrase "hey sutra" and export the ONNX file.

**Not built yet.** Echo from other apps' audio is not cancelled: the microphone uses WebView2's own echo cancellation, and a new `Alt+Space` stops Sutra's own reply.

---

## 17. Install Dependencies and the manifest.json

**Where the link lives.** `MANIFEST_URL` in `engine/core/app_config.py`. It is set to your Google Drive manifest:

```python
MANIFEST_URL = os.getenv(
    "SUTRA_MANIFEST_URL",
    "https://drive.google.com/uc?export=download&id=1WdgeECLOJQfwccyXBODCTAarqI7x2SOw",
)
```

The file must stay shared as **Anyone with the link**; Sutra turns Drive links into direct downloads. Setting the environment variable `SUTRA_MANIFEST_URL` overrides it without editing the file, and setting it to an empty string makes Install Dependencies use the built-in download links instead.

**The manifest.** Version 1, a list of files. Each one names its kind, the file name to save, an `https://` link (Drive links work), its SHA-256 and, optionally, its size in bytes:

```json
{
  "version": 1,
  "files": [
    {"kind": "llm", "name": "sutra-ai-q4_k_m.gguf", "url": "https://drive.google.com/file/d/.../view", "sha256": "…", "size": 2497276416},
    {"kind": "stt_model", "name": "ggml-small-q5_1.bin", "url": "…", "sha256": "…"},
    {"kind": "tts_runtime", "name": "piper_windows_amd64.zip", "url": "…", "sha256": "…"},
    {"kind": "tts_voice", "name": "hi_IN-pratham-medium.onnx", "url": "…", "sha256": "…"},
    {"kind": "tts_voice", "name": "hi_IN-pratham-medium.onnx.json", "url": "…", "sha256": "…"},
    {"kind": "tts_voice", "name": "en_US-ryan-medium.onnx", "url": "…", "sha256": "…"},
    {"kind": "tts_voice", "name": "en_US-ryan-medium.onnx.json", "url": "…", "sha256": "…"},
    {"kind": "wake", "name": "hey_jarvis.onnx", "url": "…", "sha256": "…"},
    {"kind": "wake", "name": "melspectrogram.onnx", "url": "…", "sha256": "…"},
    {"kind": "wake", "name": "embedding_model.onnx", "url": "…", "sha256": "…"}
  ]
}
```

| kind | Goes to (under the data folder) | Allowed files | Unzipped |
|---|---|---|---|
| `llm` | `models\` | `.gguf` (at most one) | no |
| `llm_runtime` | `bin\llama\` | `.zip` | yes |
| `stt_runtime` | `bin\whisper\` | `.zip` | yes |
| `stt_model` | `models\whisper\` | `.bin` | no |
| `tts_runtime` | `bin\piper\` | `.zip`, `.tar.gz` | yes |
| `tts_voice` | `models\piper\` | `.onnx`, `.onnx.json` | no |
| `wake` | `models\wakeword\` | `.onnx` | no |

Every file is checked against its SHA-256 before it is used, archives are unpacked safely and then deleted, and a second run only downloads what is missing or damaged. **Settings → Dependencies & Storage** shows each component, where it is stored and its size, and has **Re-verify** (re-hash everything) and **Re-install** (repair anything damaged).

---

## What was verified on Linux, and what needs your Windows PC

Built and tested in a Linux VM: all engine tests (pytest), all UI tests (Vitest), the TypeScript build, the Vite production build, `cargo test`, and `cargo check` for both Linux and `x86_64-pc-windows-msvc` (so the Windows-only Rust code compiles). The engine was also compiled with Nuitka on Linux to check that the build options work.

On Linux, the Nuitka-compiled engine needed RapidOCR's and ONNX Runtime's `*.libs` folders copied next to `engine` by hand (a patchelf quirk). Windows builds do not have this problem.

Only a Windows PC can confirm: the Aurora HUD window (no-activate, transparency, resizing), its chimes and voice replies (PlaySound, WASAPI ducking, barge-in), pasting into WhatsApp (SendInput), Credential Manager, Windows voices (WinRT), the VRAM reading from the registry, Piper and whisper.cpp on Windows, Google sign-in in a real browser, the wake word listening to a real microphone, the tray, transparent click-through overlays, the global shortcut, screen-region capture (GDI), the Explorer menu (registry), Windows OCR (WinRT), the DPAPI vault, whisper.cpp voice input, the Nuitka MSVC build of `engine.exe`, and the extension in a real browser.
