# Simmy

**An open-source, strictly ₹0, Gemini-only Windows desktop AI assistant built on [Open Skydive](LICENSE).**

Simmy lives as a lightweight, always-on-top floating command bar and Windows system tray companion. Its primary real-time audiovisual conversational & computer-use engine is **Google Gemini 3.8 Live (`gemini-3.8-live`)**, watching your screen (or one app window you choose) at 1 FPS, talking and listening live over native Win32 audio, and driving Windows via typed UI Automation tools — with **`gemini:gemini-3.5-flash-lite`** retained strictly for visual pixel grounding when Windows UIA misses and as a zero-cost Gemini-only fallback planner. Simmy draws native transparent click-through guidance overlays across multi-monitor DPI setups, validates every action through a deterministic local safety gate, and executes safely on Windows using native Win32/WinRT and UI Automation APIs.

> **Upstream attribution & license:** Simmy is built on **Open Skydive** (MIT License), which grew from **Freefall** (`https://github.com/walidboulanouar/freefall`). Both upstream copyright notices are preserved verbatim in [LICENSE](LICENSE).

---

## Core Design Principles

### 1. Strict ₹0 / Google Gemini Free Tier Policy

Simmy is intentionally locked to **Google Gemini Free Tier** (`gemini_only = True` by default):

- **Primary real-time audiovisual & computer-use engine:** `gemini-live:gemini-3.8-live` via Google Gemini Live API (`BLOCKING` typed Windows desktop tools with post-action frame feedback, 1 FPS video, bidirectional native Win32 voice, `550 ms` VAD end-of-speech silence). Permitted Live allow-list: `gemini-3.8-live` *(default)*, `gemini-4-live`, `gemini-live-1`, `gemini-3.1-flash-live-preview`, `gemini-2.5-flash-native-audio-latest`.
- **Visual pixel grounder & zero-cost fallback planner:** `gemini:gemini-3.5-flash-lite` via Google's official HTTPS endpoint (`https://generativelanguage.googleapis.com/v1beta`), retained strictly for visual pixel grounding when Windows UI Automation misses and as the automatic Gemini-only fallback planner if Live disconnects or is unavailable.
- **Default safety decider:** `local` (deterministic offline safety rules — zero paid LLM judge calls)
- **Default speech-to-text (CLI):** `gemini:gemini-3.5-flash-lite` (Gemini inline audio transcription over HTTPS — zero local speech weights)
- **No paid fallbacks or gateways:** Non-Gemini cloud providers (OpenAI, Anthropic, OpenRouter, DeepSeek, third-party proxies) and local LLM servers are refused by policy. Settings sanitize saved model names back to the permitted Gemini allow-list. Only `fake:demo` is additionally allowed for offline dry-runs and automated tests.
- **Honest quota behavior:** On a short transient HTTP 429 (`Retry-After <= 8s`), Simmy retries at most once. If your Google AI Studio Free Tier quota is exhausted (`RESOURCE_EXHAUSTED` or longer 429), Simmy **stops immediately** instead of silently switching providers.

### 2. Hardware & Storage Constraints (Zero Local AI Models)

Simmy is engineered for thin-and-light Windows laptops with limited SSD space, limited RAM, and no dedicated GPU:

- **Zero local AI weights or inference engines:** No Ollama, no LM Studio, no vLLM, no Whisper / `faster-whisper` / `ctranslate2`, no Parakeet / Canary, no `onnxruntime`, no `onnx-asr`, no `numpy`, and no PyTorch.
- **Minimal install footprint:** Only the pinned pure-Python core brain dependencies plus compact native Rust Windows binaries (`simmy-desktop.exe`, `openskydive-windows.exe`).
- **Native Win32 audio:** Real-time desktop voice uses built-in Windows `winmm.dll` directly — no PortAudio, no extra Python audio packages, and zero local speech model downloads (`openskydive-speech-model.cmd` refuses downloads and points to Gemini).

### 3. Free Tier Data-Usage & Privacy Disclosure

Read this before running Simmy on real screens:

- **Google Gemini Free Tier data policy:** Screenshots (full screen or the selected app in Private mode), accessibility text from the selected app, task prompts, and optional voice audio are sent over HTTPS/WSS only to Google (`generativelanguage.googleapis.com`). **Google may use Gemini API Free Tier inputs and outputs to improve its products.** Do not run Simmy on confidential, medical, banking, or sensitive personal windows unless you accept Google's Free Tier terms.
- **Self-excluded from screen capture:** Simmy marks both its floating command bar and transparent overlay window with `WDA_EXCLUDEFROMCAPTURE` so it never recursively captures its own UI or annotations.
- **Password fields are never read or sent:** On Windows, UI Automation checks `IsPassword` before reading any control value. Password fields and controls underneath them are never read, cached, transmitted, or targeted by element commands.
- **API keys never hit disk or logs:** `GEMINI_API_KEY` is read from environment variables at call time, never written into `%APPDATA%\Simmy\settings.json` or `config.toml`, never printed by `simmy doctor` or setup/launch scripts, and never logged in errors or JSONL traces.
- **No remote telemetry:** Run logs (`runs/*.jsonl`) stay strictly local on your machine. Note that local JSONL logs record prompts, typed text, and planned commands — keep `runs/` private.

---

## Windows Desktop Experience

- **Luxury Monochrome macOS-Style Floating UI (Dark & Light):**
  - Pure Obsidian Dark & Alabaster Light floating command bar with native Segoe UI Variable typography, native Windows 11 DWM rounded corners (`DWMWA_WINDOW_CORNER_PREFERENCE`), and Simmy's bespoke obsidian squircle icon embedded cleanly across the EXE, System Tray, Start Menu, and Windows Installed Apps.
  - Stays capture-excluded (`WDA_EXCLUDEFROMCAPTURE`) and expands smoothly into a Conversation drawer, inset macOS-style Settings panel, or First-launch Onboarding checklist.
  - **Live Monochrome Status & Free-Tier Cooldown Pill:** Displays a pulsing monochrome action status indicator (`Opening Chrome…`, `Snapping window (left)…`, `Dragging…`) while Simmy acts, or a clean countdown pill (`Free Tier cooldown · Ns — retrying shortly`) if Google Gemini Free Tier hits HTTP 429.
- **Raycast / Spotlight `/` Quick-Action Command Palette:**
  - Type `/` in the floating bar to expand an instant monochrome command palette with live filtering, `↑↓` keyboard navigation, `Enter` to run, and `Esc` to dismiss:
    - `/tile` — Tile top two open windows side by side
    - `/screen` — Explain the current screen and best next step
    - `/clipboard` — Read, polish, and write back improved clipboard text
    - `/guide` — Highlight & teach the active app with overlays (zero clicks)
    - `/find` — Find recent files across Desktop, Documents, and Downloads
    - `/health` — Check battery, RAM, and top memory-using apps
    - `/media` — Play / Pause media playback
    - `/clear` — Instantly clear overlays and chat history
- **Native Windows Shell Integration:**
  - **Start Menu entry** (`Simmy`) and **System Tray icon** (`Shell_NotifyIconW`) with left-click toggle and right-click menu: `Open / Hide Simmy`, `Toggle Voice (Gemini Live)`, `Pause / Resume`, `Clear Overlays`, `Settings…`, and `Quit Simmy`.
  - **Configurable, conflict-aware global shortcut:** Default `Ctrl+Shift+Space` (rebindable live in Settings; reports conflicts immediately if another application already owns the hotkey).
  - **Single-instance guard:** Re-launching `simmy-desktop.exe` wakes and focuses your existing Simmy bar instead of spawning duplicate processes.
  - **Windows Job Object supervision:** The local loopback Python brain is assigned to a `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` Job Object, guaranteeing zero orphaned Python processes even after a crash or Task Manager kill.
  - **Optional Windows login autostart:** Controlled explicitly from Settings (`HKCU\...\Run\Simmy` with `--minimized`), **OFF by default**.
  - **Hide-to-tray & Focus Policy:** Hide to tray without interrupting active work, and choose **Automatic**, **Keep focus in Simmy**, or **Keep focus in target app** (`WS_EX_NOACTIVATE`) in Settings.
- **Primary Real-Time Audiovisual & Computer-Use Engine (Google Gemini 3.8 Live) + Beyond-Skydive OS Superpowers:**
  - Streams 24 kHz mono PCM16 audio via native Win32 `winmm` plus 1 FPS screen frames to **`gemini-3.8-live`** on Free Tier (zero idle screen capture, with **instant WGC yellow-border release** when idle or hidden).
  - **Continuous Drag & Smooth Kinematics:** Supports `drag_and_drop` with smooth multi-step pointer kinematics for dragging files, selecting text/spreadsheet ranges, and resizing window edges, alongside UIA `#N`-first `click_element`, `type_text`, `press_keys`, `scroll_screen`, `open_app`, `close_app`, and `annotate_screen`.
  - **Native Windows OS Superpowers:** Zero-latency deterministic tools for `list_open_windows`, `focus_window`, `arrange_window` (left/right half, quadrants, center, maximize tiling), `open_url`, `web_search`, safe `clipboard_read` / `clipboard_write`, safe local `search_files` / `read_text_file`, live `system_info` (battery, RAM, top processes), and `media_control` (play/pause, next, previous, volume/mute).
  - **Adaptive Speaker Echo Guard & Instant Barge-In:** Prevents laptop speakers from looping back into your mic while still allowing **loud-voice barge-in** (toggle off on headphones), paired with `< 50 ms` `waveOutReset` playback flush, mic-mute VAD flush (`audioStreamEnd`), seamless voice ↔ text mid-task steering, and automatic Gemini-only fallback to `gemini:gemini-3.5-flash-lite`.
- **Native Transparent Click-Through Desktop Overlays:**
  - Dedicated multi-monitor, per-monitor DPI v2 Win32 layered window (`UpdateLayeredWindow`, `WS_EX_TRANSPARENT`, `WDA_EXCLUDEFROMCAPTURE`) that never steals focus or intercepts clicks.
  - Supports `box`, `circle`, `ellipse`, `arrow`, `line`, `step`, `point`, `label`, `card`, `answer`, `pen`, `marker`, and `clear`, with configurable auto-fade TTL and a Settings **Test** / **Clear** control.
- **First-Launch Onboarding & Persistent Settings:**
  - Guided first-launch check for `GEMINI_API_KEY`, Free Tier privacy disclosure, hotkey status, audio devices, and loopback brain health (re-openable anytime with `--onboarding`).
  - Preferences persist in `%APPDATA%\Simmy\settings.json` (never storing API keys); per-app Private mode notes persist in `%APPDATA%\OpenSkydive\app-notes.json`.

---

## Architecture Separation

Simmy separates responsibilities into four explicit layers:

| Layer | Where | What it does |
|---|---|---|
| **Perception & Shell** | `clients/windows/src/win/`, `clients/desktop/` (Rust + Win32/WinRT) | Captures full screen or one bound app's windows (PID + process creation time) via `Windows.Graphics.Capture` + D3D11 + WIC JPEG (change-gated and downscaled). Reads non-password UI controls via `IUIAutomation`. Hosts the floating bar, system tray, global hotkey, native `winmm` audio, and transparent multi-monitor overlay. |
| **Cognition** | `src/openskydive/brain/`, `src/openskydive/live/gemini.py`, `src/openskydive/providers/gemini.py` (Python) | Loopback-only WebSocket brain (`ws://127.0.0.1:8765/v1/session`). Streams real-time audio + 1 FPS video to **Gemini 3.8 Live (`gemini-3.8-live`)** as the primary audiovisual conversational & computer-use engine (`BLOCKING` typed Windows tools + post-action frame feedback), retaining **Gemini (`gemini:gemini-3.5-flash-lite`)** strictly for visual pixel grounding when Windows UIA misses and as zero-cost Gemini-only fallback over HTTPS. |
| **Safety** | `src/openskydive/safety/`, `src/openskydive/decide/local.py`, `clients/core/` | Every command passes deterministic local checks before execution: hard-denies destructive Windows/Unix shell commands (`del`, `rd`, `diskpart`, `format`, `reg delete`, `vssadmin delete`, `powershell -enc`, `iex`, `shutdown`, `rm -rf`, `sudo`, etc.) and flags irreversible/high-risk actions (sending, deleting, paying, credentials, `Shift+Delete`, line breaks). Low-level hooks (`WH_KEYBOARD_LL`/`WH_MOUSE_LL`) enforce **Esc ×2** stop and **user takeover**. |
| **Execution** | `clients/windows/src/` (`uia.rs`, `background.rs`, `keys.rs`, `win/overlay.rs`), `src/openskydive/act/` | Executes strictly according to the selected mode: Dry-run (injects nothing), Guide (transparent click-through overlays & spoken/text explanations only), Background (UIA patterns + targeted window messages without moving your pointer), or Drive (`SendInput` with `EVENT_TAG`, modifier guard, and guaranteed key release). |

For the deep-dive Windows architecture, mode/safety matrix, per-user MSI build guide, and known Windows limitations (including UIPI), see **[docs/WINDOWS_SIMMY.md](docs/WINDOWS_SIMMY.md)**.

---

## Quick Start on Windows

### Option A: Verified Per-User Windows MSI Installer (Zero Admin Elevation)

Use the verified per-user **PSF-signed embeddable Python MSI** (`clients/windows/packaging/out/Simmy-0.1.5-x64.msi`, built with `clients/windows/packaging/build-msi.ps1`). It bundles an official Python Software Foundation (PSF)-signed Windows embeddable CPython 3.11+ archive (`python-*-embed-amd64.zip`, Smart-App-Control-friendly) with pinned pure-Python core wheels only and zero local AI runtimes, and installs directly as a normal Windows user — **no UAC administrator elevation is required**:

```powershell
# Set your Google AI Studio Free Tier key once (User environment):
[Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "<your-key>", "User")

# Install per-user into %LocalAppData%\Programs\Simmy:
msiexec /i Simmy-0.1.5-x64.msi
```

- Opens from **Start Menu → Simmy** or by typing `simmy` in a new terminal (`simmy` launches the floating desktop app; `simmy doctor` / `simmy run ...` runs the bundled CLI).
- Uninstall cleanly via Windows **Settings → Apps → Installed apps → Simmy** or `msiexec /x Simmy-0.1.5-x64.msi`. Uninstall removes `%LocalAppData%\Programs\Simmy` cleanly **without touching** `%APPDATA%\Simmy\settings.json` or `%APPDATA%\OpenSkydive\app-notes.json`.

### Option B: Run or Build from Source

#### Prerequisites

- **Windows 10/11 (x64)**
- **Python 3.11+** (or `uv`)
- **A free Google AI Studio API key** (`GEMINI_API_KEY`, strictly ₹0 — no billing required)
- **Rust 1.85+** (only needed if building the native desktop/client binaries from source)

#### 1. Set your `GEMINI_API_KEY` (once, User environment)

In PowerShell (replace `<your-key>` with your Google AI Studio Free Tier key; never commit keys to git or `.env` files):

```powershell
[Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "<your-key>", "User")
```

#### 2. Run reproducible Windows setup

From the repository root in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1
```

This verifies Python 3.11+, creates `.venv`, installs **only** the minimal core dependencies (`-e .`, zero local AI runtimes), checks `GEMINI_API_KEY` presence without printing it, runs `doctor`, and reports disk usage for `.venv\` and `dist\`.

#### 3. Build native Windows binaries into `dist\` (from source)

Use Smart-App-Control-friendly release flags (`OPT_LEVEL=s`, `LTO=false`, `STRIP=debuginfo`) for unsigned local Windows 11 builds:

```powershell
$env:CARGO_PROFILE_RELEASE_OPT_LEVEL = "s"
$env:CARGO_PROFILE_RELEASE_LTO = "false"
$env:CARGO_PROFILE_RELEASE_STRIP = "debuginfo"
cargo build --locked --release --manifest-path clients\Cargo.toml `
  -p openskydive-windows --bin openskydive-windows --bin openskydive-fixture `
  -p openskydive-desktop --bin openskydive-desktop

New-Item -ItemType Directory -Force dist | Out-Null
Copy-Item clients\target\release\openskydive-desktop.exe dist\simmy-desktop.exe
Copy-Item clients\target\release\openskydive-windows.exe dist\openskydive-windows.exe
Copy-Item clients\target\release\openskydive-fixture.exe dist\openskydive-fixture.exe
```

#### 4. Launch the Simmy Windows Desktop App

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1
```

`launch-simmy.ps1` loads `GEMINI_API_KEY` from your Windows User/Machine environment (without printing it), verifies `dist\simmy-desktop.exe` exists, and starts the Simmy floating bar and system tray icon. Simmy automatically starts and supervises the local Gemini-only brain inside a Windows Job Object and terminates it cleanly when you quit.

### Modes & Emergency Controls

| Mode | What it does |
|---|---|
| **Dry-run** *(default)* | Captures and plans steps, prints what Simmy would do, and injects **nothing**. |
| **Guide** | Explains and draws click-through transparent overlays (`box`, `circle`, `ellipse`, `arrow`, `line`, `step`, `point`, `label`, `card`, `answer`, `pen`, `marker`) on screen without clicking or typing. |
| **Background** *(one app)* | Operates inside one selected app (pick from the running-apps dropdown) via UI Automation and window messages while your mouse pointer stays untouched. |
| **Drive** | Uses real mouse and keyboard (`SendInput`) with modifier guards and held-key release. In the Simmy GUI, requires checking the explicit **Drive consent** checkbox before starting (`--drive-consent`); sensitive/irreversible actions pause for an interactive **Approve once / Deny (Safe default)** dialog with automatic timeout-to-deny. Standalone headless CLI runs refuse `--mode drive` without `--drive-consent` and deny unconfirmed risky steps. |

- **Emergency Stop (`Esc` twice):** Pressing **Esc** twice within 1 second outside Simmy's text box (or clicking **Stop** in the bar) stops tasks, flushes voice playback, clears overlays, and releases all held keys and buttons. *(Note: due to Windows UIPI, click a non-administrator window first if an elevated admin window has focus.)*
- **User Takeover:** Moving the mouse or pressing keys while Simmy is actively driving interrupts the run and releases held input (optional Settings toggle safely resumes readiness after 3 s idle).

### Useful CLI Commands

> **Windows 11 Smart App Control tip:** If Windows blocks unsigned `.venv\Scripts\simmy.exe` console-script shims, invoke the signed Python interpreter directly with `.\.venv\Scripts\python.exe -B -m openskydive.cli <command>` (or use `simmy <command>` from an MSI install, which delegates through `bin\simmy.cmd` to the bundled `python.exe -I -B -m openskydive.cli`).

```powershell
.\.venv\Scripts\python.exe -B -m openskydive.cli doctor                                  # Check displays, key presence, policy, brain
.\.venv\Scripts\python.exe -B -m openskydive.cli run --dry-run --text "describe what is on screen"
.\.venv\Scripts\python.exe -B -m openskydive.cli run --provider fake:demo --text "hello" # Offline dry-run, zero API calls
.\.venv\Scripts\python.exe -B -m openskydive.cli run --live --text "scroll down"         # Real input; prompts for confirmation first
.\.venv\Scripts\python.exe -B -m openskydive.cli serve                                   # Run loopback brain on ws://127.0.0.1:8765
.\.venv\Scripts\python.exe -B -m openskydive.cli replay runs\                            # Inspect timing table of the latest run
```

---

## Test Safely First with `openskydive-fixture.exe`

Before letting Simmy touch your personal apps, verify capture, Private mode, password-field exclusion, UI Automation, and `Esc` ×2 against the built-in controlled Win32 fixture app (`clients/windows/src/bin/fixture.rs`):

1. Start the fixture app (a borderless Win32 window with a **Name** field, a **Password** field containing a sentinel secret, and a **Press me** button; it auto-exits after 2 minutes):
   ```powershell
   .\dist\openskydive-fixture.exe
   ```
2. Run Simmy in **Dry-run** or **Background** mode targeting only `openskydive-fixture`:
   - In the Simmy floating bar: open the Drawer, select **Dry run** (first) or **Background · one app**, pick `openskydive-fixture` as the target app, and ask it to type a name and click **Press me**.
   - Or from PowerShell (with `simmy serve` running):
     ```powershell
     .\dist\openskydive-windows.exe --mode dry-run --private openskydive-fixture --text "type Ada in Name and click Press me"
     ```
3. Confirm that:
   - Windows draws its yellow capture border strictly around the fixture window,
   - The fixture's password secret never appears in output or `runs/*.jsonl`,
   - Pressing **Esc twice** aborts cleanly.

---

## Repository Layout

| Path | What is there |
|---|---|
| `src/openskydive/` | Python brain: Gemini 3.8 Live (`gemini-3.8-live`) primary real-time audiovisual & computer-use agent, Gemini (`gemini:gemini-3.5-flash-lite`) visual pixel grounder & fallback planner, local safety gate, capture, voice, MCP server |
| `clients/core/` | Shared Rust protocol, session, overlay draw parser, safety, and privacy state machine |
| `clients/windows/` | Native Windows Rust client (`openskydive-windows`), Win32 shell/tray/overlay/audio modules (`clients/windows/src/win/`), Win32 fixture (`openskydive-fixture`), and per-user WiX 5 MSI packaging (`clients/windows/packaging/`) |
| `clients/desktop/` | Native floating Windows desktop assistant (`simmy-desktop.exe` / `openskydive-desktop`), persistent settings, and session worker |
| `scripts/` | Windows setup & launch scripts (`setup-simmy-windows.ps1`, `launch-simmy.ps1`) plus upstream helpers |
| `docs/WINDOWS_SIMMY.md` | Full Windows guide: desktop UX, Gemini Live voice/video, overlays, per-user MSI build, mode/safety matrix, rate limits, and UIPI limitations |
| `protocol/` | Wire protocol between the loopback brain and native clients |
| `tests/` | Offline Python test suite (`pytest`) |

---

## Contributing

Run the offline Python test suite before opening a pull request:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md) for engineering rules and vulnerability disclosure.

---

## License & Attribution

MIT License — see [LICENSE](LICENSE).

Simmy is an open-source Windows assistant built on **Open Skydive**, which itself builds upon **Freefall** (`https://github.com/walidboulanouar/freefall`). All upstream MIT copyright and permission notices are preserved in [LICENSE](LICENSE).
