# Changelog

All notable changes to **Simmy** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [0.3.3] - 2026-12-29

### Added
- **Adaptive Noise-Floor Gate & 240 ms Pre-Roll (`win_host.py`):** Dynamically tracks ambient room noise on quiet frames and buffers 240 ms (12 × 20 ms) of speech-onset pre-roll so quiet rooms never trigger phantom transcripts and initial syllables are never clipped.
- **Cooperative Self-Input Accounting (`win_audio.py`, `win_native.py`):** Added `record_own_send_input()` and jitter-anchor resets on Simmy's own cursor moves so Simmy's `SendInput` events never trigger false physical user takeover.
- **Live Theme Sync for WebView2 Glass (`win_webview2.py`, `win_host.py`):** Added `WebView2GlassHost.set_theme()` to update Win11 `DWMWA_USE_IMMERSIVE_DARK_MODE` on the STA thread without disturbing Acrylic composition styles.
- **CLI Flag Forwarding (`packaging/windows/simmy.cmd`):** Forwarded `--server` and `--edge-fallback` flags directly to `simmy.win_host`.
- **Community & Documentation Overhaul:** Added `CHANGELOG.md` and `CODE_OF_CONDUCT.md`; updated `README.md`, `docs/ARCHITECTURE.md`, `CONTRIBUTING.md`, and `SECURITY.md` with subsystem module map, state directory layout, verification/benchmark commands, and OpenSSF Scorecard / CodeQL badges.

### Changed
- **Streaming Live Audio & Transcript Fidelity (`live/agent.py`, `live/gemini.py`, `ui/simmy_glass.html`):** Synced `LiveAgent.input_audio_rate` with the active Windows mic backend (16 kHz AEC vs 24 kHz fallback), finalized spoken user turns cleanly once per utterance without gluing sentences across turn boundaries or barge-in interruptions, prevented duplicate interleaved chat bubbles, and enriched Live rollover handover context with recent conversation turns.
- **Deeper UIA Scanning & Broadened Role Matching (`win_uia.py`, `live/resolve.py`):** Increased raw node scans to 3,500–4,000 nodes so Chrome webpage links and VS Code editor/tree items are reached reliably, and expanded Windows UIA role mappings (`edit`, `document`, `splitbutton`, `tabitem`, `radiobutton`, `listitem`, `treeitem`, `dataitem`).
- **Transient 503/504 Resilience (`brain/dual_track.py`, `providers/gemini.py`, `live/tools_win.py`):** Added automatic single retry and model fallback/cooldown (`gemini-3.5-flash-lite` failover and 180 s 503/504 cooldown in `deep_reason_gemini`) for overloaded Gemini Free Tier endpoints.
- **Terminal & Browser Input Precision (`win_cua.py`, `win_native.py`):** Mapped `\n`/`\t` to `VK_RETURN`/`VK_TAB` with ConPTY-safe flushing in Unicode typing, pinned exact absolute coordinates on mouse down/up to prevent micro-drift drags, replaced bare `VK_MENU` foreground-lock pulse with unassigned `0xFF` (avoiding accidental menu bar activation), and enabled `prefer_focus_existing` for Windows Terminal.

### Fixed
- **TTS Soft-Duck Watchdog & Audio Cleanup (`win_host.py`, `win_audio.py`):** Restored TTS volume reliably on turn completion, barge-in, disconnect, and watchdog timeout; added a 150 ms audio device hot-swap wait before reopening the capture stack.
- **Window Summon, Multi-DPI & Drag Ergonomics (`win_webview2.py`, `win_host.py`, `win_native.py`, `win_dcomp.py`):** Summoning (`Ctrl+Shift+Space` or tray click) now wakes the orb or brings unfocused windows to front and focuses the command bar; fixed `WM_DPICHANGED` backdrop corner-radius rescaling, frameless drag vertical clamping & position persistence, primary display DPI scale reporting, and offscreen Ghost Cursor hiding on startup/clear.
- **WebView2 Dev Loader Discovery (`win_webview2.py`):** Added `%LOCALAPPDATA%\Programs\Simmy\brain\webview2\WebView2Loader.dll` as an automatic fallback search candidate when running from source.

---

## [0.3.2] - 2026-12-29

### Added
- **Luminous Living Orb & Minimal Frosted Glass Pill (`ui/simmy_glass.html`, `win_host.py`, `win_webview2.py`):** Redesigned floating HUD into a 56×56 luminous Living Orb and ultra-clean centered frosted Glass Pill with progressive controls and smooth view transitions.

### Changed
- Synchronized Scoop (`bucket/simmy.json`), PowerShell installer (`install.ps1`), MSI/portable build scripts, and GitHub Pages site metadata with the `v0.3.2` release.

---

## [0.3.1] - 2026-12-26

### Added
- **GPU `D2D1GaussianBlur` Acrylic (`win_webview2.py`):** Upgraded Win11 `HostBackdropBrush` with a real GPU `D2D1GaussianBlur` WinRT Composition effect brush for authentic frosted Liquid Glass behind WebView2.
- **Regression Test Suite (`tests/test_simmy_v031_regressions.py`):** Added targeted offline regression coverage for GPU blur, focus handling, and scroll scaling.

### Fixed
- Improved File Manager focus detection, DPI-aware mouse wheel scroll detent scaling, and external browser window focus restoration after safety confirmations (`win_native.py`, `live/agent.py`, `server/dispatch.py`).

---

## [0.3.0] - 2026-12-25

### Added
- **Zero-Pillow WIC Imaging & DPAPI Credential Manager (`win_wic.py`, `win_cred.py`):** Replaced Pillow with a pure-Python + Windows Imaging Component COM backend, moved Gemini API keys into Windows DPAPI Credential Manager (`Simmy:GEMINI_API_KEY`) with 1-screen onboarding and automatic legacy HKCU registry migration, and unified `%APPDATA%\Simmy\` vs `%LOCALAPPDATA%\Simmy\` state paths.
- **100% Signed Smart App Control Packaging Gate (`packaging/windows/stage-simmy.ps1`):** Enforced Authenticode verification across all 31/31 staged PSF/Microsoft-signed binaries, pinned `WebView2Loader.dll` (`webview2-loader.json`), stripped optional `.pyd` accelerators, and rejected Pillow/local-AI/server-only wheels.
- **Batched MTA UIA, Multi-Monitor Capture & Dual-Track Brain (`win_uia.py`, `win_capture.py`, `server/transport.py`, `brain/dual_track.py`, `live/tools_consolidated.py`):** Added pure-ctypes `CUIAutomation8` + MSAA fallback with 4-layer password masking, dual-GPU capture + UIPI integrity check, zero-port `InProcessTransport`, 12 consolidated tools, and silent Track A vs Live Track B routing.
- **WebView2 Composition HUD, 144 FPS Ghost Cursor & Full-Duplex AEC Audio (`win_webview2.py`, `win_dcomp.py`, `win_audio.py`):** Built native `ICoreWebView2CompositionController` + `Win32PillFallback`, sparse `IDCompositionVirtualSurface` Ghost Cursor with frame-diffed GDI fallback, and `CLSID_CWMAudioAEC` + WASAPI failover + active-only `PhysicalTakeoverHook` (`F12` / `Esc ×2`).
- **4-Rung CUA, Safe OOXML/PDF/Recycle Bin & 0-Token Productivity (`win_cua.py`, `docs_and_files.py`, `diagram_paste.py`, `slash_commands.py`, `skills_and_undo.py`, `vfs_memory.py`):** Added background-first 4-rung CUA ladder, zero-RCE stdlib `.docx`/`.xlsx`/`.pptx`/PDF + STA `IFileOperation` Recycle Bin, zero-Pillow Excalidraw/draw.io/PNG diagrams, 11 `<20 ms` 0-token slash commands, compiled 0-token UIA `/skills`, 0-LLM LIFO `/undo`, and jailed Markdown VFS memory.
- **Empirical Verification Gates (`bench/win_eval.py`, `scripts/ci/windows_smoke.py`):** Added 30-task deterministic external-ground-truth benchmark harness and 10-probe live Windows OS/COM CI smoke test suite.
- **Website, OG Card & WinGet 1.28.0 (`site/`, `packaging/winget/`):** Redesigned GitHub Pages download site with 1200×630 social card, pure-ASCII `install.ps1` for PowerShell 5.1/7, and WinGet 1.28.0 manifest templates.

### Fixed
- Preserved 56×56 Living Dot physical sizing and scaled WebView2 glass windows cleanly on High-DPI Windows 11 laptops.
- Eliminated Win32 `RegisterClassW` WNDPROC GC/UAF hazards, premature `WM_QUIT` on DComp-to-GDI fallback swaps, and oversized/truncated JPEG decode issues before WIC.

---

## [0.2.0] - 2026-12-20

### Added
- **Standalone Windows 11 Release & Distribution:** Decoupled Simmy into a standalone Windows 11 x64 repository with per-user WiX 5 MSI, Portable ZIP, one-command SHA-256-verified `install.ps1` / `uninstall.ps1`, Scoop manifest (`bucket/simmy.json`), GitHub Pages download website, and automated GitHub Releases with SPDX SBOM & provenance attestations.
- **Liquid-Glass UI & Dual-Brain Capabilities:** Shipped frosted DWM Acrylic UI with segmented settings, native 120 FPS window drag, Dual-Brain `deep_reason`, zero-quota SSRF-protected `web_research`, and persistent cross-session memory (`%APPDATA%\Simmy\memory.json`).

### Changed
- Removed Guide mode from the desktop app in favor of direct desktop control.
- Stripped unused third-party helper `.exe` files from `site-packages` for a 100% PSF-signed runtime bundle and added pinned-pyproject fallback for SPDX SBOM generation.

[0.3.3]: https://github.com/HimanshuPathak2725/simmy/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/HimanshuPathak2725/simmy/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/HimanshuPathak2725/simmy/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/HimanshuPathak2725/simmy/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/HimanshuPathak2725/simmy/releases/tag/v0.2.0
