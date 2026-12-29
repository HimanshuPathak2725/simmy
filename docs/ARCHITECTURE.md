# Simmy Architecture, Packaging & Operations Guide

This guide documents how **Simmy** works end-to-end on Windows 10/11 (x64), how its 100% PSF-signed runtime avoids Smart App Control blocks, and how releases and one-command installers are built and verified.

---

## 1. Core Design Guarantees

1. **Strictly ₹0 (Google Gemini Free Tier only):**
   - `Config.gemini_only` defaults to `True`.
   - Primary real-time audiovisual & computer-use engine: `gemini-live:gemini-3.8-live` (`live_silence_ms = 550`, `tool_behavior = "BLOCKING"`).
   - Visual pixel grounder & zero-cost fallback planner: `gemini:gemini-3.5-flash-lite`; safety decider: `local`; CLI STT: `gemini:gemini-3.5-flash-lite`.
   - `ensure_gemini_base_url()` enforces `https://generativelanguage.googleapis.com` exclusively — third-party proxies, local LLM servers, and non-Gemini paid vendors are rejected by default.
   - `fake:demo` remains permitted strictly for offline dry-runs and automated tests.

2. **Zero Local AI Weights or Unsigned Native Binaries:**
   - No Ollama, LM Studio, Whisper / `faster-whisper`, `ctranslate2`, `onnxruntime`, `onnx-asr`, `numpy`, or PyTorch.
   - Every executable run in a release install is cryptographically signed by a trusted vendor:
     - `pythonw.exe` / `python.exe`: signed by the **Python Software Foundation (PSF)** (official embeddable CPython 3.13.9 archive, SHA-256 pinned in `packaging/windows/python-embed.json`).
     - `WebView2Loader.dll`: signed by **Microsoft Corporation** (SHA-256 pinned in `packaging/windows/webview2-loader.json`), hosting `src/simmy/ui/simmy_glass.html` via `ICoreWebView2CompositionController` over GPU `D2D1GaussianBlur` Acrylic (`HostBackdropBrush`).
   - `packaging/windows/stage-simmy.ps1` explicitly enforces the Smart App Control Authenticode gate on every staged `.exe`, `.dll`, and `.pyd` and fails any build if an unsigned binary or forbidden package (local AI runtimes, Pillow, server-only wheels) is detected.

3. **Privacy & Safety First:**
   - Screenshots, foreground accessibility trees (excluding `IsPassword` fields), task prompts, and optional voice audio go only to `generativelanguage.googleapis.com`.
   - Both Simmy's floating UI window and click-through desktop overlay set `WDA_EXCLUDEFROMCAPTURE` so Simmy never recursively captures itself.
   - `GEMINI_API_KEY` is read from process/user environment variables at call time, never written to `%APPDATA%\Simmy\settings.json`, never printed, and scrubbed from logs.
   - Deterministic offline `SafetyGate` blocks destructive shell commands (`del`, `rd`, `diskpart`, `format`, `reg delete`, `vssadmin delete`, `powershell -enc`, `iex`, `shutdown`, `rm -rf`, `sudo`, etc.) and asks before irreversible actions.
   - **Emergency Stop (`Esc ×2`):** Low-level keyboard hook stops active tasks, flushes audio output, clears overlays, and releases held keys/buttons. *(Note: due to Windows UIPI, click a non-elevated window first if an Administrator window has focus.)*

---

## 2. Runtime Architecture

```text
+-----------------------------------------------------------------------------+
| Simmy Host Process — PSF-signed pythonw.exe -I -B -m simmy.win_host         |
|                                                                             |
|  1. Native Win32 Engine (src/simmy/win_native.py, win_wic.py, win_uia.py)   |
|     - SingleInstanceGuard (named Win32 mutex wakes existing bar)            |
|     - Per-Monitor DPI v2 + dual-GPU capture + zero-Pillow WIC imaging       |
|     - Batched foreground UIA snapshot (password fields excluded) + 4-rung   |
|       CUA executor (`win_cua.py`)                                           |
|     - Tagged SendInput (EVENT_TAG) + smooth drag_and_drop + drag_path       |
|     - Native OS tools: window tiling, clipboard scrubber, file search,      |
|       safe OOXML/PDF/Files, telemetry, browser/URL, media keys              |
|     - Full-duplex AEC audio (`win_audio.py`) + 24 kHz winmm + barge-in      |
|     - 144 FPS DirectComposition Ghost Cursor (`win_dcomp.py`) + overlays    |
|     - WinTrayHost + global Ctrl+Shift+Space hotkey + Esc x2 kill hook       |
|                                                                             |
|  2. Zero-Port In-Process Brain (`InProcessTransport`, optional `--server`)  |
|     - Protocol v1 (`protocol/simmy-protocol.v1.json`)                       |
|     - Gemini 3.8 Live + Dual-Track Flash + live web_research                |
|     - Deterministic local SafetyGate + DPAPI CredMan (`win_cred.py`)        |
|     - 0-token skills/undo/slash fast-path + VFS memory (%APPDATA%\Simmy)    |
|                                                                             |
|  3. Native WebView2 Composition UI (`win_webview2.py` -> simmy_glass.html)  |
|     - Direct `window.chrome.webview.postMessage` bridge (zero TCP port)     |
|     - GPU D2D1GaussianBlur Acrylic (`HostBackdropBrush`) + Living Orb       |
|     - Automatic fallback to native Win32PillFallback if WebView2 is absent  |
+--------------------------------------+--------------------------------------+
                                       | HTTPS / WSS (x-goog-api-key)
                                       v
+-----------------------------------------------------------------------------+
| Google Gemini API Free Tier (generativelanguage.googleapis.com)             |
|   - Primary real-time agent: gemini-live:gemini-3.8-live                    |
|   - Visual grounder & fallback: gemini:gemini-3.5-flash-lite                |
|   - Deep reasoning tool: gemini:gemini-3.8-flash -> gemini-3.5-flash-lite   |
+-----------------------------------------------------------------------------+
```

---

## 3. Distribution & Packaging

### Per-User Windows MSI (`packaging/windows/build-msi.ps1`)
- WiX Toolset 5 (`Simmy.wxs`) with `Scope="perUser"` into `%LocalAppData%\Programs\Simmy` — **zero UAC admin elevation required**.
- Registers **Start Menu → Simmy**, adds `%LocalAppData%\Programs\Simmy\bin` to the user's `PATH`, and registers cleanly in Windows **Settings → Apps → Installed apps**.
- Preserves `%APPDATA%\Simmy\settings.json` and `%APPDATA%\Simmy\memory.json` across upgrades and uninstalls.

### Portable ZIP (`packaging/windows/build-portable.ps1`)
- Bundles the exact same PSF-signed Python 3.13.9 runtime + pinned wheels + `Simmy.cmd` launcher + `bin\simmy.cmd` CLI into `Simmy-<version>-x64-portable.zip`.

### One-Command Installers & Package Managers
- **PowerShell:** `irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex` — verifies `SHA256SUMS.txt` before executing `msiexec /i ... /qn` (or extracting portable ZIP with `$env:SIMMY_INSTALL_METHOD="zip"`).
- **Scoop:** `bucket/simmy.json` enables `scoop install https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/bucket/simmy.json`.
- **WinGet:** `packaging/winget/` templates are rendered with exact version and SHA-256 on every tagged release via `scripts/ci/render_manifests.py`.

### Automated Releases (`.github/workflows/release.yml`)
Pushing a `vMAJOR.MINOR.PATCH` tag automatically:
1. Builds `Simmy-<ver>-x64.msi`, `Simmy-x64.msi`, `Simmy-<ver>-x64-portable.zip`, and `Simmy-x64-portable.zip` on `windows-latest`.
2. Renders WinGet & Scoop manifests, generates an SPDX SBOM, computes `SHA256SUMS.txt`, signs GitHub build provenance attestations, and publishes the GitHub Release.
3. Triggers `.github/workflows/pages.yml` to refresh the download website at `https://himanshupathak2725.github.io/simmy/`.
