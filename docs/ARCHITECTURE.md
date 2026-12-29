# Simmy Architecture, Packaging & Operations Guide

This guide documents how **Simmy v0.3.3** works end-to-end on Windows 10/11 (x64), how its 100% signed runtime passes Windows 11 Smart App Control (Enforce mode), where state lives on disk, and how releases and installers are built and verified.

---

## 1. Core Design Guarantees

1. **Strictly ₹0 (Google Gemini Free Tier only):**
   - `Config.gemini_only` defaults to `True`.
   - **Dual-Track Brain (`brain/dual_track.py`):**
     - **Track A (Silent Typed REST):** Typed prompts with the mic off use `generateContent` (`gemini-3.8-flash` with automatic `gemini-3.5-flash-lite` fallback on transient 503/504) so text interactions stay silent and fast.
     - **Track B (Live Voice + Vision WebSocket):** Active microphone / voice turns use `gemini-live:gemini-3.8-live` (`live_silence_ms = 550`, `tool_behavior = "BLOCKING"`) with proactive ~45k-token rollover at quiescence barriers.
   - Visual pixel grounder, fallback planner, and CLI STT: `gemini:gemini-3.5-flash-lite`; safety decider: `local`.
   - `ensure_gemini_base_url()` enforces `https://generativelanguage.googleapis.com` exclusively — third-party proxies, local LLM servers, and non-Gemini paid vendors are rejected by default.
   - `fake:demo` remains permitted strictly for offline dry-runs and automated tests.

2. **Zero Local AI Weights, Zero Pillow & 31/31 Signed Binaries (12.8 MB MSI):**
   - No Ollama, LM Studio, Whisper / `faster-whisper`, `ctranslate2`, `onnxruntime`, `onnx-asr`, `numpy`, PyTorch, or Pillow (`PIL`).
   - All image encode/decode/resize/diff operations run through `win_wic.py` (Microsoft-signed Windows Imaging Component `windowscodecs.dll` COM backend + pure-Python PNG/JPEG fallback).
   - Every executable and native library in a release install (31/31 binaries) is cryptographically signed by a trusted vendor:
     - `pythonw.exe` / `python.exe` and CPython stdlib DLLs/PYDs: signed by the **Python Software Foundation (PSF)** (official embeddable CPython 3.13.9 archive, SHA-256 pinned in `packaging/windows/python-embed.json`).
     - `WebView2Loader.dll`: signed by **Microsoft Corporation** (NuGet `Microsoft.Web.WebView2` `1.0.4443.33`, SHA-256 pinned in `packaging/windows/webview2-loader.json`), loaded strictly via `LoadLibraryExW` with `LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32`.
   - `packaging/windows/stage-simmy.ps1` strips optional C accelerators (`websockets/speedups*.pyd`), compiles path-neutral unchecked-hash bytecode, rejects forbidden packages (`PIL`/`pillow`, `starlette`, `uvicorn`, `mcp`, local AI runtimes), and enforces an Authenticode Smart App Control gate on every staged `.exe`, `.dll`, and `.pyd`.

3. **Privacy, Credential Hygiene & Deterministic Safety:**
   - Screenshots, foreground accessibility trees (excluding sensitive/password fields), task prompts, and optional voice audio go exclusively to `generativelanguage.googleapis.com`.
   - Both Simmy's floating UI window and click-through DirectComposition overlay set `WDA_EXCLUDEFROMCAPTURE` (gated on Windows build >= 19041 via `RtlGetVersion`) so Simmy never recursively captures itself.
   - **Windows DPAPI Credential Manager (`win_cred.py`):** 1-screen in-app onboarding writes your API key encrypted at rest to Windows Credential Manager under target **`Simmy:GEMINI_API_KEY`** via `advapi32.dll` (`CredWriteW` / `CredReadW` / `CredDeleteW`). Resolution order is:
     1. Process environment (`GEMINI_API_KEY`, then `GOOGLE_API_KEY`)
     2. Windows DPAPI Credential Manager (`Simmy:GEMINI_API_KEY`)
     3. One-time automatic migration of legacy plaintext `HKCU\Environment` keys into DPAPI Credential Manager, followed by immediate deletion from the registry
     - Plaintext API keys are **never** written to `%APPDATA%\Simmy\settings.json`, the registry, crash logs, or telemetry, and `redact.py` scrubs known secret patterns from logs and errors.
   - **4-Layer Password Exclusion (`win_uia.py`):** Inspects `IsPassword`, control types, and sensitive heuristics before reading `Value` or `TextPattern`; password fields are never read, cached, or transmitted.
   - **Deterministic Local `SafetyGate`:** Hard-denies destructive shell commands (`del`, `rd`, `diskpart`, `format`, `reg delete`, `vssadmin delete`, `powershell -enc`, `iex`, `shutdown`, `rm -rf`, `sudo`, etc.) and confirms irreversible actions.
   - **Emergency Stop (`F12` or `Esc ×2`) & Physical Takeover (`win_audio.py`):** Active-only low-level hooks (`WH_KEYBOARD_LL` + `WH_MOUSE_LL`) stop active tasks, flush audio output, restore ducked volumes, clear overlays, and release held keys/buttons on **`F12`**, **`Esc ×2`**, or deliberate human mouse/keyboard input (with a `>= 12 px` / `>= 80 ms` optical-jitter deadband and cooperative self-input filtering). *(Note: due to Windows UIPI, click a non-elevated window first if an Administrator window has focus.)*

---

## 2. Runtime Architecture

```text
+-----------------------------------------------------------------------------+
| Simmy Host Process — PSF-signed pythonw.exe -I -B -m simmy.win_host         |
| (Single process · Zero TCP ports in default desktop mode)                   |
|                                                                             |
|  1. Native Win32 Core (`win_native.py`, `win_wic.py`, `win_uia.py`,         |
|     `win_capture.py`, `win_cua.py`, `win_audio.py`, `win_dcomp.py`,         |
|     `win_cred.py`)                                                          |
|     - SingleInstanceGuard (named Win32 mutex wakes existing orb/pill)       |
|     - Per-Monitor DPI v2 + dual-GPU capture + UIPI check + zero-Pillow WIC  |
|     - Batched MTA `CUIAutomation8` + MSAA fallback (4-layer password mask)  |
|     - 4-Rung Background-First CUA (`win_cua.py`):                           |
|         R1: Gated `IUIAutomation2` (`AutoSetFocus = False`, zero theft)     |
|         R2: Background `PostMessageW` + inactive Chrome toolbar/popups      |
|         R3: Strictly opt-in sterile zero-cookie CDP (`127.0.0.1` only)      |
|         R4: Polite foreground fallback (`KEYEVENTF_UNICODE` + touch,        |
|             yields immediately to human input within 250 ms)                |
|     - Full-duplex `CLSID_CWMAudioAEC` + 40 ms silent WASAPI keepalive +     |
|       WASAPI failover + adaptive noise-floor gate + 240 ms pre-roll +       |
|       backchannel soft-ducking + crash-safe per-PID volume ducking          |
|     - 144 FPS DirectComposition Ghost Cursor (`win_dcomp.py`) + sparse      |
|       virtual surface + frame-diffed GDI fallback                           |
|     - WinTrayHost + global Ctrl+Shift+Space hotkey + F12 / Esc x2 kill hook |
|                                                                             |
|  2. Zero-Port In-Process Brain (`server/transport.py` InProcessTransport)   |
|     - Zero-copy `asyncio.Queue` <-> Protocol v1 `Hub.websocket`             |
|       (Optional `--server` / `--edge-fallback` ASGI mode via `simmy[server]`)
|     - Dual-Track Gemini Brain: Track A silent REST vs Track B Live WS       |
|     - Deterministic local `SafetyGate` + `NegationLock` + DPAPI CredMan     |
|     - 11 <20 ms 0-token `/slash` commands + 0-LLM LIFO `/undo` +            |
|       compiled 0-token UIA `/skills` + jailed Markdown VFS memory           |
|     - Zero-RCE stdlib OOXML/PDF/IFileOperation Recycle Bin + zero-Pillow    |
|       Excalidraw/draw.io/PNG diagrams                                       |
|                                                                             |
|  3. Native WebView2 Composition UI (`win_webview2.py` -> simmy_glass.html)  |
|     - Direct `window.chrome.webview.postMessage` bridge (zero TCP port)     |
|     - GPU `D2D1GaussianBlur` Acrylic (`HostBackdropBrush`) + Living Orb     |
|     - Automatic degradation to `Win32PillFallback` if WebView2 is absent    |
+--------------------------------------+--------------------------------------+
                                       | HTTPS / WSS (x-goog-api-key)
                                       v
+-----------------------------------------------------------------------------+
| Google Gemini API Free Tier (generativelanguage.googleapis.com)             |
|   - Track B Real-Time Voice + Vision: gemini-live:gemini-3.8-live           |
|   - Track A Silent Typed Planner:     gemini:gemini-3.8-flash -> flash-lite |
|   - Visual Grounder & CLI STT:        gemini:gemini-3.5-flash-lite          |
+-----------------------------------------------------------------------------+
```

---

## 3. Subsystem Module Map

All Win32 `ctypes` and COM calls are guarded behind `sys.platform == "win32"` with fixed-width x64-aligned structs (never `_pack_ = 1` or platform-dependent `c_long`) so Linux/macOS CI executes ABI, mock-COM, and logic tests with zero skips.

| Subsystem | Paths | Responsibility |
| --- | --- | --- |
| **Host & UI** | `src/simmy/win_host.py`, `win_webview2.py`, `win_dcomp.py`, `ui/simmy_glass.html`, `cli.py` | Single-process desktop host, WebView2 Composition + GPU `D2D1GaussianBlur` Acrylic + `Win32PillFallback`, 144 FPS DirectComposition Ghost Cursor, Living Orb / Minimal Pill / 1-screen onboarding HTML UI, CLI entry points (`simmy`, `simmy-app`) |
| **Win32 Core** | `src/simmy/_win32.py`, `win_native.py`, `win_capture.py`, `win_uia.py`, `win_cua.py`, `win_audio.py`, `win_wic.py`, `win_cred.py`, `capture/`, `act/` | Per-Monitor DPI v2, dual-GPU capture + UIPI integrity check, zero-Pillow WIC imaging, batched MTA `CUIAutomation8` + MSAA fallback, 4-rung background-first CUA, full-duplex `CLSID_CWMAudioAEC` + active-only `PhysicalTakeoverHook`, DPAPI Credential Manager & unified state paths, tray/hotkeys/overlays |
| **Brain & Live Agent** | `src/simmy/brain/` (`dual_track.py`, `guards.py`, `loop.py`, `prompt.py`), `live/` (`agent.py`, `gemini.py`, `tools_consolidated.py`, `tools_win.py`, `resolve.py`, `fake.py`), `providers/` (`gemini.py`, `gemini_live.py`, `gemini_computer_use.py`, `fake.py`), `audio/`, `config.py`, `commands.py`, `elements.py`, `draw.py`, `instant.py` | Track A / Track B routing, ~45k-token Live rollover, `NegationLock` & `ApprovalStabilityGuard`, 12 consolidated tools, dual-brain `deep_reason`, SSRF-safe `web_research`, visual pixel grounder, command grammar, freehand drawing, Gemini-only policy enforcement |
| **Safety & Productivity** | `src/simmy/safety/` (`gate.py`, `killswitch.py`), `decide/` (`local.py`, `fake.py`), `redact.py`, `privacy.py`, `slash_commands.py`, `skills_and_undo.py`, `vfs_memory.py`, `docs_and_files.py`, `diagram_paste.py`, `tasks/`, `update.py`, `telemetry.py` | Deterministic `SafetyGate`, secret redaction, 11 `<20 ms` 0-token `/slash` commands + Selection Actions, 0-LLM LIFO `/undo` + compiled `simmy.skill.v1` UIA `/skills`, jailed Markdown VFS memory, zero-RCE OOXML/PDF/STA `IFileOperation` Recycle Bin, zero-Pillow Excalidraw/draw.io/PNG diagrams |
| **Transport & Protocol** | `src/simmy/server/` (`transport.py`, `session.py`, `dispatch.py`, `__init__.py`), `mcp/`, `protocol/simmy-protocol.v1.json` | Zero-copy `InProcessTransport`, Protocol v1 session & frame dispatcher, optional `--server` / `--edge-fallback` ASGI hub, MCP bridge, wire protocol JSON Schema |
| **Verification** | `bench/win_eval.py`, `scripts/ci/windows_smoke.py`, `scripts/ci/gate.py`, `tests/` | 30-task deterministic external-ground-truth benchmark (`--mode offline`), 10-probe live Windows OS/COM smoke suite, exact-pin / leak / workflow policy gates, full cross-platform offline `pytest` suite |

---

## 4. State Directory Layout

Simmy separates roaming user preferences from machine-local runtime artifacts via `win_cred.roaming_dir()` and `win_cred.local_dir()`. API keys are **never** stored in either directory.

| Location | Helper (Windows / POSIX) | Contents & Persistence |
| --- | --- | --- |
| **Windows Credential Manager** | `win_cred.py` (`advapi32.dll`) | Target **`Simmy:GEMINI_API_KEY`** — DPAPI-encrypted at rest per user. Never written to JSON, registry, or logs. |
| **`%APPDATA%\Simmy\`** | `roaming_dir()` *(POSIX: `$XDG_CONFIG_HOME/simmy` or `~/.config/simmy`)* | User-facing state preserved across upgrades & standard uninstalls:<br>• `settings.json` — theme, panel/hotkey preferences, onboarding status (no secrets)<br>• `chat_history.json` — local chat drawer transcript history<br>• `memory.json` — persistent cross-session key-value memory<br>• `config.toml` — optional user TOML overrides<br>• `vfs/` — human-editable jailed Markdown memory (`preferences.md`, `workflows.md`, `notes.md`, <= 16 KB each)<br>• `skills/` — declarative `simmy.skill.v1` compiled 0-token UIA skills (`*.json`)<br>• `.cred_migrated` — marker for one-time legacy registry-to-DPAPI key migration |
| **`%LOCALAPPDATA%\Simmy\`** | `local_dir()` *(POSIX: `$XDG_DATA_HOME/simmy` or `~/.local/share/simmy`)* | Machine-local runtime caches & logs (safe to clear):<br>• `logs/` — `simmy.log` and `faulthandler` `crash.log` (auto-rotated at 2 MB)<br>• `webview2-profile/` — Evergreen WebView2 user-data directory<br>• `ui-profile/` — legacy `--edge-fallback` browser profile (only if opted in)<br>• `audio_duck_restore.json` — atomic crash-recovery journal for per-PID audio ducking<br>• `runs/` — optional local JSONL timing traces<br>• `tasks.sqlite`, `model-benchmarks.json`, `cache/`, `catalog/`, `control-<port>.json` — local runtime state & optional `--server` control token |
| **`%LOCALAPPDATA%\Programs\Simmy\`** | Per-user MSI install root | Immutable signed installation: `brain\python\` (PSF-signed CPython 3.13.9), `brain\webview2\WebView2Loader.dll` (Microsoft-signed), `bin\simmy.cmd`, `simmy-brain.cmd`, `simmy.ico`, `LICENSE.txt` |

*(On startup, `win_cred.migrate_legacy_paths()` non-destructively copies legacy `~/.simmy/tasks.sqlite` and `model-benchmarks.json` into `local_dir()` if absent.)*

---

## 5. Distribution & Packaging

### Per-User Windows MSI (`packaging/windows/build-msi.ps1`)
- WiX Toolset 5 (`Simmy.wxs`) with `Scope="perUser"` into `%LocalAppData%\Programs\Simmy` — **zero UAC admin elevation required** (~12.8 MB, hard CI budget < 18 MB).
- Registers **Start Menu → Simmy**, adds `%LocalAppData%\Programs\Simmy\bin` to the user's `PATH`, and registers cleanly in Windows **Settings → Apps → Installed apps**.
- Preserves `%APPDATA%\Simmy\` across upgrades and standard uninstalls.

### Portable ZIP (`packaging/windows/build-portable.ps1`)
- Bundles the exact same PSF-signed Python 3.13.9 runtime + Microsoft-signed `WebView2Loader.dll` + 9 pinned pure-Python wheels + `Simmy.cmd` launcher + `bin\simmy.cmd` CLI into `Simmy-<version>-x64-portable.zip`.

### One-Command Installers & Package Managers
- **PowerShell:** `irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex` — verifies `SHA256SUMS.txt` before executing `msiexec /i ... /qn` (or extracting portable ZIP with `$env:SIMMY_INSTALL_METHOD="zip"`).
- **Scoop:** `bucket/simmy.json` enables `scoop install https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/bucket/simmy.json`.
- **WinGet:** `packaging/winget/` (WinGet 1.28.0 templates) are rendered with exact version, MSI ProductCode, and SHA-256 on every tagged release via `scripts/ci/render_manifests.py`.

### Automated CI & Releases (`.github/workflows/`)
- **`ci.yml`** runs lint (`ruff`, `mypy` report), Protocol v1 schema validation, Linux & Windows `pytest`, Windows MSI/ZIP staging + SAC Authenticode gate + 10-probe live Windows OS/COM smoke suite (`scripts/ci/windows_smoke.py --require-isolated`) + 30-task `bench.win_eval --mode offline`, `gitleaks`, `pip-audit`, `actionlint`/`zizmor`/workflow policy, leak scan, and PR dependency review.
- **`codeql.yml`** and **`scorecard.yml`** run static security analysis (Python & Actions) and OpenSSF Scorecard checks.
- **`release.yml`** on a `vMAJOR.MINOR.PATCH` tag builds `Simmy-<ver>-x64.msi`, `Simmy-x64.msi`, `Simmy-<ver>-x64-portable.zip`, and `Simmy-x64-portable.zip`, renders WinGet & Scoop manifests, generates an SPDX SBOM, computes `SHA256SUMS.txt`, signs GitHub build provenance attestations, publishes the GitHub Release, and triggers **`pages.yml`** to update `https://himanshupathak2725.github.io/simmy/`.
