# Simmy on Windows — Architecture, Desktop UX, Packaging, Safety & Operations Guide

This guide covers everything specific to running, building, packaging, and safely operating **Simmy** (built on Open Skydive) on Windows 10/11 (x64).

---

## 1. Design Constraints & Non-Negotiable Policies

1. **Strictly ₹0 (Google Gemini Free Tier only):**
   - `Config.gemini_only` defaults to `True`.
   - Default primary real-time audiovisual conversational & computer-use engine: `gemini-live:gemini-3.8-live` (`live_silence_ms = 550`, `tool_behavior = "BLOCKING"`, `media_resolution = "MEDIA_RESOLUTION_MEDIUM"`).
   - Visual pixel grounder (strictly when Windows UI Automation misses) & zero-cost Gemini-only fallback planner: `gemini:gemini-3.5-flash-lite`; safety decider: `local`; CLI speech-to-text: `gemini:gemini-3.5-flash-lite`.
   - Permitted Live allow-list: `gemini-3.8-live`, `gemini-4-live`, `gemini-live-1`, `gemini-3.1-flash-live-preview`, `gemini-2.5-flash-native-audio-latest`. Permitted visual grounder / fallback planner allow-list: `gemini-3.5-flash-lite`, `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.1-flash-lite`. Settings sanitize saved model selections back to these Gemini-only lists.
   - `ensure_gemini_base_url()` enforces HTTPS/WSS to Google's official host (`generativelanguage.googleapis.com`) only; third-party proxies, gateways, local LLM servers, and paid/non-Gemini vendors are rejected.
   - `fake:demo` remains allowed strictly for offline dry-runs and automated tests.
2. **Zero local AI models or heavy runtimes:**
   - No Ollama, LM Studio, vLLM, Whisper / `faster-whisper`, `ctranslate2`, Parakeet, Canary, `onnxruntime`, `onnx-asr`, `numpy`, or PyTorch.
   - Both `scripts/setup-simmy-windows.ps1` and `clients/windows/packaging/build-msi.ps1` install pinned core dependencies only (never `[local-stt]` or `[voice-windows]`) and fail/warn if local neural runtimes are present.
   - Desktop voice uses native Win32 `winmm.dll` directly — zero PortAudio or extra audio runtime packages.
3. **Privacy & Free Tier disclosure:**
   - Screenshots, selected-app accessibility labels/values (excluding password fields), task text, and optional voice audio are transmitted only to `generativelanguage.googleapis.com` using your `GEMINI_API_KEY`.
   - **Google may use Gemini API Free Tier inputs and outputs to improve its products.** Avoid capturing sensitive personal, financial, or proprietary windows unless you accept Google's Free Tier terms.
   - Simmy excludes its own floating command bar and transparent overlay window from capture via `SetWindowDisplayAffinity(..., WDA_EXCLUDEFROMCAPTURE)`.
   - Password controls (`IsPassword`) are never read, cached, sent, or acted upon by element commands.
   - `GEMINI_API_KEY` is read from environment variables at request time, never written to `%APPDATA%\Simmy\settings.json` or `config.toml`, and never logged or echoed by Simmy scripts.
   - No remote telemetry; optional run logs (`runs/*.jsonl`) stay local on disk.

---

## 2. Detailed Windows Architecture

Simmy runs entirely as local user-mode components talking over loopback, with only model inference crossing HTTPS/WSS to Google Gemini:

```text
+-------------------------------------------------------------------------+
| Simmy Desktop App (simmy-desktop.exe, Rust + eframe/egui + windows-rs)  |
|  - Compact always-on-top draggable floating bar (top-center,            |
|    WDA_EXCLUDEFROMCAPTURE) + Drawer, Settings & Onboarding panels       |
|  - Native System Tray icon + menu, conflict-aware global shortcut       |
|    (Ctrl+Shift+Space), single-instance guard, optional login autostart  |
|  - Windows Job Object (KILL_ON_JOB_CLOSE) supervising the local brain   |
|  - Persistent SessionWorker (in-process Windows client backends):       |
|      * Perception: Windows.Graphics.Capture + D3D11 + WIC JPEG          |
|      * Accessibility: IUIAutomation (cached subtree, no passwords)      |
|      * Execution: UIA patterns + window messages (Background)           |
|                   SendInput tagged with EVENT_TAG (Drive)               |
|      * Safety hooks: WH_KEYBOARD_LL + WH_MOUSE_LL (Esc x2, takeover)    |
|      * Native Win32 winmm audio (24 kHz mono PCM16, waveOutReset)       |
|      * Native Win32 transparent click-through multi-monitor overlay     |
|  - Also ships standalone CLI client: openskydive-windows.exe            |
+------------------------------------+------------------------------------+
                                     | ws://127.0.0.1:8765/v1/session
                                     | (loopback only, never exposed)
                                     v
+-------------------------------------------------------------------------+
| Simmy Brain (Python 3.11+, openskydive.cli serve)                       |
|  - Primary Gemini 3.8 Live agent (gemini-3.8-live): bidirectional voice |
|    + 1 FPS video + BLOCKING typed Windows UIA tools & frame feedback    |
|  - Visual pixel grounder (when Windows UIA misses) & zero-cost fallback |
|    planner (gemini:gemini-3.5-flash-lite): 0..1000 grid -> pixels       |
|  - Deterministic offline SafetyGate + LocalDecider (decider=local)      |
|  - Local JSONL telemetry in runs/ (optional, never uploaded)            |
+------------------------------------+------------------------------------+
                                     | HTTPS / WSS (x-goog-api-key)
                                     v
+-------------------------------------------------------------------------+
| Google Gemini API Free Tier (generativelanguage.googleapis.com)         |
|  - Primary Live audiovisual & computer-use: gemini-live:gemini-3.8-live |
|  - Visual grounding (UIA miss) & fallback: gemini:gemini-3.5-flash-lite |
|  - CLI voice STT (optional): gemini:gemini-3.5-flash-lite (inline WAV)  |
+-------------------------------------------------------------------------+
```

### Windows Subsystem Mapping

| Capability | Windows API | Implementation Module |
|---|---|---|
| Single-instance guard | `CreateMutexW` (`Local\SimmyDesktopSingleInstance_v1`), `RegisterWindowMessageW`, `FindWindowW`, `PostMessageW` | `clients/windows/src/win/shell.rs` |
| System tray icon & menu | `Shell_NotifyIconW`, `CreatePopupMenu`, `TrackPopupMenu`, procedural 32×32 icon via `CreateDIBSection` + `CreateIconIndirect` | `clients/windows/src/win/shell.rs` |
| Global keyboard shortcut | `RegisterHotKey` / `UnregisterHotKey` (`MOD_NOREPEAT`, conflict detection, live rebinding) | `clients/windows/src/win/shell.rs` |
| Capture self-exclusion | `SetWindowDisplayAffinity(..., WDA_EXCLUDEFROMCAPTURE)` on both floating bar and overlay HWND | `clients/windows/src/win/shell.rs`, `overlay.rs` |
| Focus policy & restoration | `GetForegroundWindow`, `SetForegroundWindow`, `ShowWindow(SW_SHOWNOACTIVATE)`, `WS_EX_NOACTIVATE` | `clients/windows/src/win/shell.rs`, `clients/desktop/src/main.rs` |
| Brain process supervision | `CreateJobObjectW`, `SetInformationJobObject(JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)`, `AssignProcessToJobObject` | `clients/windows/src/win/shell.rs` |
| Optional login autostart | `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\Simmy` (`"<exe>" --minimized`, OFF by default) | `clients/windows/src/win/shell.rs` |
| Bidirectional streaming audio | `winmm.dll` (`waveInOpen`/`waveInStart` & `waveOutOpen`/`waveOutWrite`/`waveOutReset`, 24 kHz mono PCM16, 40 ms frames) | `clients/windows/src/win/audio.rs` |
| Transparent desktop overlays | Layered topmost click-through window (`WS_EX_LAYERED \| WS_EX_TRANSPARENT \| WS_EX_TOPMOST \| WS_EX_NOACTIVATE \| WS_EX_TOOLWINDOW`), `UpdateLayeredWindow`, `SM_XVIRTUALSCREEN..SM_CYVIRTUALSCREEN` | `clients/windows/src/win/overlay.rs`, `clients/core/src/draw.rs` |
| Process binding & window enumeration | `OpenProcess`, `GetProcessTimes` (PID + creation time prevents PID reuse), `EnumWindows`, `IsWindowVisible`, `IsIconic`, `DWMWA_CLOAKED`, `DWMWA_EXTENDED_FRAME_BOUNDS` | `clients/windows/src/winlist.rs` |
| Full-screen & Private capture | `Windows.Graphics.Capture` monitor or per-window items composited onto black, D3D11 staging readback, WIC JPEG | `clients/windows/src/frame.rs`, `win/capture.rs` |
| UI Accessibility & password exclusion | `IUIAutomation::ElementFromHandleBuildCache`; `IsPassword` cached, `ValuePattern` never cached and omitted for password controls | `clients/windows/src/uia.rs`, `win/ax.rs` |
| Background execution | `InvokePattern`, `TogglePattern`, `SelectionItemPattern`, `ExpandCollapsePattern`, `ValuePattern.SetValue`, `SetFocus`; fallback posted messages to target windows only | `clients/windows/src/uia.rs`, `background.rs` |
| Drive execution | `SendInput` tagged with `EVENT_TAG` in `dwExtraInfo`; modifier guard + guaranteed held-key release | `clients/windows/src/keys.rs`, `clients/core/src/plan.rs` |
| Kill switch & user takeover | Listen-only `WH_KEYBOARD_LL` & `WH_MOUSE_LL` on a dedicated thread; polled continuously; hook failure triggers immediate stop | `clients/windows/src/hooks.rs`, `clients/core/src/safety.rs` |
| DPI & coordinates | Per-monitor DPI aware (v2); global coordinates in physical pixels, Display 1 = primary monitor | `clients/windows/src/win/` |

---

## 3. Windows Desktop Experience

### Shell Integration, Tray & Lifecycle

- **Start Menu:** Installed per-user MSI registers **Start Menu → Simmy** targeting `[INSTALLFOLDER]bin\simmy-desktop.exe`.
- **System Tray Icon & Menu:** Left-click (or double-click) the tray icon to toggle the floating bar. Right-click opens the native tray context menu:
  - `Open / Hide Simmy`
  - `Toggle Voice (Gemini Live)`
  - `Pause / Resume`
  - `Clear Overlays`
  - `Settings…`
  - `Quit Simmy`
- **Conflict-Aware Global Shortcut:** Default `Ctrl+Shift+Space` toggles Simmy from anywhere on Windows. In **Settings**, you can rebind to any modifier + key combination (for example `Alt+Space`, `Ctrl+Alt+S`, `Ctrl+Shift+F9`). If another application already owns the shortcut, Simmy reports the conflict immediately instead of failing silently.
- **Single-Instance Guard:** Launching `simmy-desktop.exe` (or `simmy` from a terminal) while Simmy is already running wakes and summons the existing floating bar and exits the second process cleanly.
- **Job Object Brain Supervision:** Simmy spawns the local loopback brain (`ws://127.0.0.1:8765/v1/session`) and attaches it to a Windows Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`. Even if Simmy crashes or is terminated from Task Manager, Windows automatically terminates the Python brain so no orphaned processes remain.
- **Optional Login Autostart (OFF by default):** Controlled strictly by the **Start Simmy minimized at Windows login** checkbox in Settings, which writes or removes `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\Simmy` (`"<path>\simmy-desktop.exe" --minimized`). Never enabled automatically during install.

### Floating Command Bar, `/` Command Palette & Focus Policy

- **Luxury Monochrome macOS-Style Floating Bar (Dark & Light):** Pure Obsidian Dark and Alabaster Light themes with native Segoe UI Variable typography, native Windows 11 DWM rounded corners (`DWMWA_WINDOW_CORNER_PREFERENCE`), and Simmy's bespoke obsidian squircle icon embedded in the EXE, System Tray, Start Menu, and Windows Installed Apps. Always-on-top, frameless, draggable bar positioned near the top-center of your primary display (remembers dragged position in `settings.json`), and excluded from screen capture via `WDA_EXCLUDEFROMCAPTURE`.
- **Raycast / Spotlight `/` Quick-Action Command Palette:** Typing `/` at the start of the compact bar dynamically expands an inset monochrome quick-action palette with live filtering, `↑↓` arrow navigation, `Enter` (or click) execution, and `Esc` dismissal:
  - `/tile` — List open windows and snap the top two side by side (`left` and `right`).
  - `/screen` — Summarize the current screen and suggest the most helpful next step.
  - `/clipboard` — Read clipboard text, polish clarity/grammar, and write the improved text back.
  - `/guide` — Highlight main app controls with transparent overlays (`annotate_screen`) without clicking.
  - `/find` — Search Desktop, Documents, and Downloads for your most recent files.
  - `/health` — Inspect battery, RAM usage, and top memory-using apps for lag diagnosis.
  - `/media` — Toggle play/pause on system media playback.
  - `/clear` — Instant local action clearing active overlays and chat history.
- **Live Action Status & Free-Tier Cooldown Pill:** Below the floating bar, a conditional 1-line monochrome strip shows either a pulsing monochrome dot with live action progress (e.g., `Snapping window (left)…`, `Opening Chrome…`, `Dragging…`) or an automatic countdown pill (`Free Tier cooldown · 12s — retrying shortly`) whenever Google Gemini Free Tier hits HTTP 429.
- **Hide-to-Tray Without Interrupting Work:** Clicking Hide, pressing your global shortcut, or closing the bar (`Alt+F4` / OS close) hides the floating bar to the system tray **without** stopping an active task or voice session, and immediately releases WGC screen capture so Windows drops the yellow capture border. Use **Quit Simmy** in the tray menu to stop the session and exit.
- **Focus Policy (Settings):**
  - **Automatic (return focus after Enter)** *(default)*: Click Simmy to type; pressing Enter sends the instruction and restores focus to the app you were working in.
  - **Keep focus in Simmy (type while acting)**: Keeps focus inside Simmy's command bar so you can continuously type follow-ups and mid-task corrections while Simmy operates apps in Background mode.
  - **Keep focus in target app**: Applies `WS_EX_NOACTIVATE` so Simmy never steals focus from your active application unless explicitly summoned with the global shortcut.
- **Action Speed & Takeover Recovery:** Choose `Deliberate`, `Balanced` *(default)*, or `Fast` in Settings, and optionally enable **Auto-Resume After Takeover** (3 s idle recovery).

### Primary Real-Time Audiovisual & Computer-Use Engine (Google Gemini 3.8 Live) + Beyond-Skydive OS Superpowers

- **Gemini 3.8 Live (`gemini-3.8-live`):** Primary real-time audiovisual conversational & computer-use engine (`gemini-live:gemini-3.8-live` by default, `live_primary = true`, `live_silence_ms = 550`; `gemini-4-live`, `gemini-live-1`, `gemini-3.1-flash-live-preview`, and `gemini-2.5-flash-native-audio-latest` are also selectable in Settings). On `gemini-3.8-live`, setup omits unsupported `thinkingConfig` and `proactivity.proactiveVideo` fields and declares synchronous `BLOCKING` tools so the model observes the updated screen before speaking or taking the next step.
- **Typed Desktop Tools, UIA `#N` Preference & Continuous Drag Kinematics:** Exposes structured tools (`click_element`, `drag_and_drop`, `type_text`, `press_keys`, `scroll_screen`, `open_app`, `close_app`, `annotate_screen`) alongside low-level `act`/`find`/`draw`/`say`/`task`. `drag_and_drop` uses smooth multi-step pointer kinematics for continuous file drag-and-drop, text/cell range selection, and window edge resizing. When targeting a Private-mode app with a live Windows UI Automation element table, matching controls resolve directly to UIA `#N` actions (`press #N`, `type #N "..."`) with zero cursor movement and zero grounding tokens. After every action, Simmy waits briefly for the new frame and pushes it into Gemini Live (alongside non-password UIA `app_state`) before returning `toolResponse`.
- **Native Windows OS Superpowers:** Direct deterministic tools eliminate slow multi-turn clicking for common desktop workflows:
  - **Window Management:** `list_open_windows`, `focus_window`, and `arrange_window` (left/right half, quadrants, center, and maximize tiling).
  - **Web & Navigation:** `open_url` and `web_search` using your default browser.
  - **Safe Clipboard & Local Files:** Safe `clipboard_read` / `clipboard_write` and scoped local `search_files` / `read_text_file` (never exposing secrets or password fields).
  - **System & Media:** Live `system_info` (battery, RAM usage, top memory processes) and `media_control` (play/pause, next, previous, volume/mute).
- **Native Win32 `winmm` Audio:** Captures 24 kHz mono 16-bit PCM in 40 ms chunks via `MicStream` and plays Gemini's 24 kHz mono PCM16 voice responses via `SpeakerStream` with live RMS level metering and zero external audio drivers.
- **1 FPS Screen-Video Streaming & Instant WGC Yellow-Border Release:** While Live is active, Simmy sends 1 FPS frames of the desktop (or bound Private-mode app) at `MEDIA_RESOLUTION_MEDIUM` so Gemini sees what you are referring to in real time. When idle, mic-off after replying, or hidden to tray, Simmy releases the WGC capture session immediately so Windows drops the yellow capture border and captures **zero** idle frames.
- **Adaptive Speaker Echo Guard & Loud-Voice Barge-In:** Suppresses laptop speaker self-echo into your microphone while still letting loud user speech break through for natural barge-in (toggle off in Settings → Voice when wearing headphones). When you interrupt or Gemini reports `LiveActivity`, Simmy calls `waveOutReset` (`SpeakerStream::flush`) to clear buffered playback in under 50 ms.
- **Independent Mic Mute vs Stop (VAD Flush):** Muting the microphone sends `input.audio.end` -> `realtimeInput.audioStreamEnd` so Gemini Live flushes server VAD immediately without closing the Live session or aborting an in-progress task; **Stop** pauses/aborts the active task and flushes playback.
- **Seamless Voice ↔ Text Mid-Task Steering:** Type a correction or follow-up in the command bar while voice or a task is running, or speak a correction during a typed task.
- **Visual Grounding & Zero-Cost Gemini-Only Fallback (`gemini:gemini-3.5-flash-lite`):** `gemini:gemini-3.5-flash-lite` is retained strictly for (1) visual pixel grounding when Windows UI Automation misses a target control and (2) automatic zero-cost Gemini-only fallback planning if Gemini Live disconnects or cannot start — never switching to paid or non-Gemini providers.

### Native Win32 Transparent Click-Through Desktop Overlays

- **Multi-Monitor, Per-Monitor DPI v2:** Rendered on a dedicated Win32 layered window spanning the entire virtual desktop (`SM_XVIRTUALSCREEN..SM_CYVIRTUALSCREEN`), composited with per-pixel premultiplied alpha via `UpdateLayeredWindow`, marked `WS_EX_TRANSPARENT | WS_EX_NOACTIVATE` (fully click-through, never steals focus), and excluded from screen capture via `WDA_EXCLUDEFROMCAPTURE`.
- **Supported Overlay Commands / Primitives:**
  - `box` *(aliases: `highlight`, `rect`, `rectangle`)*
  - `circle`
  - `ellipse` *(alias: `oval`)*
  - `arrow`
  - `line`
  - `step` *(numbered badge; alias: `badge`)*
  - `point`
  - `label`
  - `card` *(callout card; aliases: `callout`, `text`)*
  - `answer`
  - `pen` *(freehand stroke; aliases: `stroke`, `polyline`)*
  - `marker` *(translucent highlighter; alias: `highlighter`)*
  - `erase` *(alias: `eraser`)* and `clear`
- **Controls:** Toggle overlays on/off, adjust auto-fade TTL (`1.5–30.0 s`, default `6.0 s`), click **Test overlay** or **Clear** in Settings, or choose **Clear Overlays** from the system tray menu. Pressing **Esc ×2** also clears all overlays immediately.

### First-Launch Onboarding & Persistent Settings

- **First-Launch Onboarding:** Shown automatically on first run (or anytime via `simmy-desktop.exe --onboarding`). Walks through:
  1. `GEMINI_API_KEY` environment detection (value never logged or saved to disk),
  2. Google Gemini Free Tier privacy disclosure,
  3. Windows capture / UIA / Drive consent / Esc×2 / UIPI notes, global shortcut status, detected mic/speaker devices, optional voice toggle, and loopback brain health.
- **Persistent Settings (`%APPDATA%\Simmy\settings.json`):** Stores `onboarding_complete`, `theme`, `hotkey`, `custom_instructions`, `action_speed`, `focus_policy`, `overlays_enabled`, `overlay_ttl_s`, `voice_enabled`, `echo_guard`, `live_primary`, `planner_model`, `live_model`, `default_mode`, `private_scope`, `target_app`, `auto_resume_on_idle`, `autostart_on_login`, and `window_pos`. Never stores API keys.
- **Per-App Notes (`%APPDATA%\OpenSkydive\app-notes.json`):** Managed from the Settings panel or CLI (`openskydive-windows notes`); sent to the brain **only** in Private mode for the matching executable.

---

## 4. Mode & Safety Matrix

| Mode | Screen / AX Scope | Moves Mouse Cursor? | Input Mechanism | Irreversible / Risky Steps | Esc ×2 Stop | User Takeover | Where Available |
|---|---|---|---|---|---|---|---|
| **Dry-run** *(default)* | Full screen or `--private APP` | No | None (plans and prints commands only) | Reported as "would ask" / "denied", never executed | Yes | N/A (not driving) | Simmy GUI, `openskydive-windows`, `simmy run` |
| **Guide** | Full screen or `--private APP` | No | Native click-through transparent overlays & spoken/text explanations only | No mutating input injected | Yes (clears overlays) | No (non-mutating) | Simmy GUI, `openskydive-windows` |
| **Background** *(one app)* | `--private APP` required (single app's windows + AX) | No | UIA patterns (`Invoke`, `Value`, `Toggle`, etc.) + targeted window messages | Interactive **Approve once / Deny (Safe default)** modal in Simmy GUI (auto-denies on timeout); **denied outright** in headless CLI runs | Yes | No (pointer stays free for you) | Simmy GUI, `openskydive-windows` |
| **Drive** | Full screen or `--private APP` | Yes | Real OS input (`SendInput`, tagged `EVENT_TAG`, modifier-guarded) | Explicit **Drive consent** checkbox required (`--drive-consent`) + interactive approval modal per sensitive action in Simmy GUI; interactive terminal prompt in `simmy run --live`; **refused** in headless `openskydive-windows` without `--drive-consent` | Yes (releases all held keys) | Yes (stops remaining batch & releases held keys) | Simmy GUI (with consent checkbox), `simmy run --live` |

### Deterministic Safety Gate Rules (`decider = "local"`)

Every command passes through `SafetyGate` before execution:

1. **Hard-denied shell/destructive patterns (never allowed, even with `--no-confirm`):**
   - Windows destructive commands in command positions: `del`, `erase`, `rd`, `rmdir`, `deltree`, `diskpart`, `format <drive>:`, `shutdown`, `stop-computer`, `restart-computer`, `taskkill`, `stop-process`, `bcdedit`, `cipher /w`, `remove-item`, `clear-disk`, `initialize-disk`, `format-volume`, `remove-partition`, `remove-volume`, `sc delete`, `reg delete|import|restore`, `vssadmin delete`, `invoke-expression`/`iex`, `powershell -enc`/`-encodedcommand`.
   - Unix destructive commands: `rm -rf`, `sudo`, `mkfs`, `dd if=`, fork bombs, `curl|sh`, `wget|sh`.
   - Obfuscation normalization strips `$IFS` and backslash-escaped command letters before matching.
2. **Always-confirm actions:**
   - `Shift+Delete` (permanent deletion bypassing Recycle Bin).
   - Typed text containing line breaks (which could prematurely submit/send a message or shell command).
3. **High-risk heuristic & element-name floor:**
   - Actions targeting irreversible operations (sending emails/messages, deleting, purchasing/paying, entering credentials) or UI controls labeled with risky verbs (`Delete`, `Send`, `Submit`, `Pay`, etc.) require explicit confirmation.
   - Safe Windows navigation combos (`Ctrl+L`, `Ctrl+T`, `Ctrl+F`, `Ctrl+C`, `Ctrl+A`, `Ctrl+Z`, `Ctrl+R`, `Ctrl+Tab`, `Alt+Tab`, arrow keys, etc.) skip extra risk prompts.

---

## 5. Rate-Limit & Quota Behavior

Simmy is built to respect Google Gemini Free Tier limits cleanly and predictably:

- **Transient per-minute HTTP 429 (`Retry-After <= 8s`):** If Gemini returns HTTP 429 before streaming any tokens and reports a short retry window (`<= 8` seconds) without quota exhaustion, Simmy waits the requested interval and retries **at most once**.
- **Exhausted Free Tier quota (`RESOURCE_EXHAUSTED`) or long HTTP 429:** Both Gemini 3.8 Live (`gemini-3.8-live`) and the `gemini:gemini-3.5-flash-lite` visual grounder / fallback planner stop immediately with an explicit error explaining that Google Gemini Free Tier quota/rate limit was reached and that Simmy will **not** switch to a paid provider.
- **Voice transcription HTTP 429:** Stops immediately with the same strict no-fallback message.
- **Reducing quota usage:**
  - Prefer **Private mode** (`--private <app>`) and concise tasks.
  - Keep `max_turns` reasonable (default `6`).
  - Turn off Live voice when idle (Simmy sends zero frames while idle).
  - Use **Dry-run** or `--provider fake:demo` when testing wiring/scripts.

---

## 6. Reproducible Build & Setup from Source

### Step 1: Set `GEMINI_API_KEY`

Store your Google AI Studio Free Tier key in your Windows User environment (never in tracked files):

```powershell
[Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "<your-key>", "User")
```

### Step 2: Run the Windows setup script

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1
```

Options:
- `-RecreateVenv`: deletes and recreates `.venv` cleanly (useful if an older `.venv` had optional local AI packages installed).
- `-Python <path>`: specify an explicit Python 3.11+ interpreter.

What it verifies:
- Python `>= 3.11` (via `uv` if installed, or `py`/`python`)
- Minimal `-e .` editable install (no `[local-stt]`, no `[voice-windows]`)
- Zero forbidden local AI packages (`onnxruntime`, `onnx_asr`, `faster_whisper`, `ctranslate2`, `numpy`, `torch`)
- `GEMINI_API_KEY` presence without echoing its value
- `.venv\Scripts\python.exe -B -m openskydive.cli doctor`
- Disk footprint summary of `.venv\` and `dist\`

### Step 3: Build native Rust binaries into `dist\`

Requires Rust `1.85+` (pinned toolchain in `CONTRIBUTING.md`) with the `x86_64-pc-windows-msvc` target. Set `CARGO_PROFILE_RELEASE_OPT_LEVEL=s`, `LTO=false`, and `STRIP=debuginfo` so Windows 11 Smart App Control does not block unsigned stripped LTO GUI executables:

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

> **Keep `openskydive-windows.exe` beside `simmy-desktop.exe`:** Both binaries ship together in `dist\` and MSI `bin\`.

### Step 4: Launch Simmy cleanly

```powershell
# Launch floating desktop app & tray icon (auto-starts and Job-Object supervises the .venv brain):
powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1

# Optional: have launch-simmy.ps1 pre-start and supervise the loopback brain itself:
powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1 -StartBrain
```

---

## 7. Reproducible Per-User Windows MSI Installer Build

`clients/windows/packaging/build-msi.ps1` builds a self-contained, **per-user** Windows x64 MSI — verified as **`clients/windows/packaging/out/Simmy-0.1.5-x64.msi`** using **WiX Toolset 5** (`Scope="perUser"`) and the official **PSF-signed Windows embeddable Python** archive. Normal Windows 11 users install directly into `%LocalAppData%\Programs\Simmy` with **zero UAC administrator elevation required**.

### Prerequisites for MSI Builds

- **Native binaries:** Either Rust `1.85+` (`cargo` on `PATH`) to build from source, **or** pass `-PrebuiltDistDir dist` to package already-built binaries from `dist\`.
- **.NET Runtime or SDK:**
  - If `wix.exe` (`5.0.2`) is already installed or a `.NET SDK` (`dotnet --list-sdks`) is present, `build-msi.ps1` uses `dotnet tool install`.
  - If only a **.NET 6+/8+/10+ Runtime** is installed (no `.NET SDK`), `build-msi.ps1` automatically downloads pinned `wix.5.0.2.nupkg` directly from NuGet, extracts it into `clients/windows/packaging/out/tools/wix-5.0.2\`, and invokes `dotnet --roll-forward Major <wix.dll> build ...`.
- **Standalone Python 3.11+ archive & SHA-256 hash:**
  - **Recommended (verified for `Simmy-0.1.5-x64.msi`):** Official **Python Software Foundation (PSF)-signed Windows embeddable `.zip`** (`https://www.python.org/ftp/python/<ver>/python-<ver>-embed-amd64.zip`). Because `python.exe` and `python3XX.dll` carry official PSF Authenticode signatures, Windows 11 Smart App Control allows the bundled brain to run without unsigned-binary blocks. Requires `uv` or a host `python` with `pip` on the build machine to populate `Lib\site-packages` strictly from binary wheels.
  - **Alternative:** A `python-build-standalone` **install_only** `.tar.gz` archive for `x86_64-pc-windows-msvc` (Python 3.11+).

### Build Commands

Using the recommended PSF-signed embeddable Python `.zip` and prebuilt binaries from `dist\` (produces verified `clients/windows/packaging/out/Simmy-0.1.5-x64.msi`):

```powershell
powershell -ExecutionPolicy Bypass -File .\clients\windows\packaging\build-msi.ps1 `
  -PythonUrl "https://www.python.org/ftp/python/<ver>/python-<ver>-embed-amd64.zip" `
  -PythonSha256 "<64-hex-char-sha256>" `
  -Version "0.1.5" `
  -PrebuiltDistDir dist
```

From source (builds Rust binaries automatically; also accepts a `python-build-standalone` `.tar.gz` URL):

```powershell
powershell -ExecutionPolicy Bypass -File .\clients\windows\packaging\build-msi.ps1 `
  -PythonUrl "https://www.python.org/ftp/python/<ver>/python-<ver>-embed-amd64.zip" `
  -PythonSha256 "<64-hex-char-sha256>" `
  -Version "0.1.5"
```

### What the Per-User MSI Stages & Verifies

1. **Release Rust binaries** (copied from `-PrebuiltDistDir`, or built with `--locked --release`, `--remap-path-prefix`, `OPT_LEVEL=s`, `LTO=false`, `STRIP=false`/`debuginfo`):
   - `%LocalAppData%\Programs\Simmy\bin\simmy-desktop.exe`
   - `%LocalAppData%\Programs\Simmy\bin\openskydive-windows.exe`
2. **Launchers added to user `PATH`** (`%LocalAppData%\Programs\Simmy\bin\`, `<Environment ... System="no" />`):
   - `simmy.cmd`: launches `simmy-desktop.exe` when invoked with no arguments, or delegates to the bundled Simmy CLI (`..\brain\python\python.exe -I -B -m openskydive.cli %*`) when arguments are passed.
   - `openskydive-run.cmd`: runs the bundled CLI with `--provider gemini:gemini-3.5-flash-lite --decider local --stt gemini:gemini-3.5-flash-lite`.
   - `openskydive-speech-model.cmd`: refuses local speech model downloads, explains Gemini STT usage, and exits with code `2`.
3. **Bundled brain** (`%LocalAppData%\Programs\Simmy\brain\python\` and `openskydive-brain.cmd`):
   - Verified against `-PythonSha256` (Python `>= 3.11`). For PSF-signed embeddable `.zip` archives, enables `Lib\site-packages` + `import site` in `python*._pth`, installs pinned `[project].dependencies` from `pyproject.toml` strictly as binary wheels (`--only-binary=:all:` via `uv` or host `pip`), and stages the pure-Python `openskydive` package directly without spawning unsigned build-isolation shims. For `.tar.gz` archives, installs binary wheels and builds + installs the local `openskydive` wheel with `--no-deps` — **never** `[local-stt]` or `[voice-windows]`.
   - Automated check fails the build if `onnxruntime`, `onnx_asr`, `faster_whisper`, `ctranslate2`, `numpy`, or `torch` is present.
   - Strips `direct_url.json`, `Scripts\`, and build-machine bytecode paths; fails the build if any staged file leaks checkout, staging, or cargo paths.
4. **Per-User Start Menu, ICE Compliance & License:**
   - `Scope="perUser"` with `HKCU` `KeyPath="yes"` registry entries (`Software\Simmy`) and `RemoveFolder` entries (clean WiX 5 ICE38 / ICE64 / ICE91 validation).
   - Start Menu folder `Simmy` with shortcut **Simmy** (`Description="Simmy — Gemini Free Tier Windows Desktop AI Assistant"`) targeting `[INSTALLFOLDER]bin\simmy-desktop.exe`.
   - Preserves upstream MIT `LICENSE.txt` in `%LocalAppData%\Programs\Simmy\`.
5. **Verified Install & Clean Uninstall (Zero Admin Elevation):**
   - Install: `msiexec /i "clients\windows\packaging\out\Simmy-0.1.5-x64.msi"` (built cleanly and verified per-user without admin UAC; not signed or published automatically).
   - Uninstall: Windows **Settings → Apps → Installed apps → Simmy** or `msiexec /x "clients\windows\packaging\out\Simmy-0.1.5-x64.msi"`.
   - Uninstall removes `[INSTALLFOLDER]` (`%LocalAppData%\Programs\Simmy`), the Start Menu shortcut, and the user `PATH` entry cleanly **without touching** user data in `%APPDATA%\Simmy\settings.json` or `%APPDATA%\OpenSkydive\app-notes.json`.

---

## 8. Testing Against the Controlled Win32 Fixture App

Always validate new builds against `openskydive-fixture.exe` before personal apps:

1. Start the local brain (use `fake:demo` first for an offline smoke test, then Gemini):
   ```powershell
   .\.venv\Scripts\python.exe -B -m openskydive.cli serve --provider fake:demo --decider local
   ```
2. Launch `.\dist\openskydive-fixture.exe` in a second terminal (prints `ready pid=<N>` and displays a **Name** field, a **Password** field with sentinel `fixture-secret-7f3a`, and a **Press me** button).
3. Run the Windows client in Private mode against the fixture:
   ```powershell
   .\dist\openskydive-windows.exe --mode dry-run --private openskydive-fixture --text "type Ada in Name and click Press me"
   ```
4. Verify:
   - Yellow capture border frames only the fixture window.
   - Password sentinel never appears in stdout, stderr, or `runs/*.jsonl`.
   - Pressing **Esc twice** terminates the session cleanly.

---

## 9. App-Only Notes (Private Mode)

You can store short per-app instructions in `%APPDATA%\OpenSkydive\app-notes.json` (either from Simmy's **Settings** panel or from the CLI). Notes are sent to the brain **only** when `--private <app>` (or Private mode in the GUI) targets that exact executable name:

```powershell
.\dist\openskydive-windows.exe notes set notepad "Keep edits concise."
.\dist\openskydive-windows.exe notes list
.\dist\openskydive-windows.exe notes remove notepad
```

---

## 10. Known Windows Limitations

1. **UIPI (User Interface Privilege Isolation) with Elevated Admin Windows:**
   - Windows blocks a non-elevated process from receiving low-level hook events (`WH_KEYBOARD_LL` / `WH_MOUSE_LL`) or injecting `SendInput` / window messages into an elevated (**Run as Administrator**) window.
   - **Impact:** While an elevated window (e.g., an Administrator Command Prompt, Task Manager, or UAC-elevated installer) has focus, **Esc twice will not reach Simmy**, and Simmy cannot control that window.
   - **Workaround:** Click any normal (non-elevated) window first and press **Esc twice**, or click **Stop** in the Simmy bar / use the System Tray menu.
2. **Windows Capture Border:**
   - `Windows.Graphics.Capture` draws a yellow border around the captured monitor or Private-mode window while a run or Live voice session is active. This is an OS-level privacy indicator and cannot (and should not) be bypassed.
3. **Background Mode Limitations:**
   - Background mode relies on UI Automation patterns and targeted window messages without moving your mouse. Apps with custom owner-drawn canvases (some games, remote-desktop canvases, or Electron views with limited UIA exposure) may not expose every control, and keyboard shortcuts with modifiers (`Ctrl+...`, `Alt+...`) require Drive mode.
   - In standalone headless CLI runs (`openskydive-windows` without `--interactive-ipc`), actions requiring confirmation are denied outright; use the Simmy desktop app for interactive Approve/Deny modals.
4. **Private Mode Requires a Visible Window:**
   - `--private <app>` binds to an already-running, non-minimized top-level window of `<app>`. Launch the app first (or open it in full-screen mode), then start a Private-mode run.
5. **Voice Input (Desktop vs CLI):**
   - The **Simmy desktop app (`simmy-desktop.exe`)** uses native Win32 `winmm.dll` directly for its primary real-time **Gemini 3.8 Live (`gemini-3.8-live`)** engine with zero extra Python packages.
   - The standalone **Python CLI (`simmy run --voice`)** requires the optional lightweight `sounddevice` extra (`pip install -e ".[voice]"`) and transcribes audio via Google Gemini (`gemini:gemini-3.5-flash-lite`) over HTTPS — no local speech model is downloaded or supported in Simmy.
6. **Offline Use:**
   - Because Simmy uses zero local AI weights, real tasks and Gemini Live voice require an internet connection to `generativelanguage.googleapis.com`. Offline verification is supported via `--provider fake:demo`.
7. **Windows 11 Smart App Control (Unsigned Local Builds):**
   - Windows 11 Smart App Control may block unsigned Python console-script shims (`.venv\Scripts\simmy.exe`) or stripped LTO unsigned GUI executables. Simmy avoids this by running the brain via signed `python.exe -B -m openskydive.cli ...`, bundling an official PSF-signed Windows embeddable Python runtime in the verified per-user MSI (`Simmy-0.1.5-x64.msi`), and building unsigned local binaries with `OPT_LEVEL=s`, `LTO=false`, `STRIP=debuginfo`; signed MSI releases avoid Smart App Control prompts entirely.
8. **Lightweight Runtime Tuning:**
   - Default capture settings are tuned for low RAM, CPU, and Free Tier token consumption (`MAX_WIDTH = 1280`, `fps = 2.0`, `jpeg_quality = 65`, `ring_size = 4`, 1 FPS video during active Live voice, zero idle capture when inactive).
