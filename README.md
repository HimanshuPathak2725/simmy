<p align="center">
  <img src="assets/simmy-icon-256.png" alt="Simmy" width="112" height="112">
</p>

<h1 align="center">Simmy</h1>

<p align="center">
  <strong>Open-source, strictly ₹0, real-time Windows 11 desktop AI assistant powered by Google Gemini 3.8 Live.</strong>
</p>

<p align="center">
  <a href="https://himanshupathak2725.github.io/simmy/"><strong>Download Website</strong></a>
  &nbsp;·&nbsp;
  <a href="https://github.com/HimanshuPathak2725/simmy/releases/latest"><strong>Latest Release (.msi / .zip)</strong></a>
  &nbsp;·&nbsp;
  <a href="docs/ARCHITECTURE.md">Architecture</a>
  &nbsp;·&nbsp;
  <a href="CONTRIBUTING.md">Contributing</a>
  &nbsp;·&nbsp;
  <a href="CHANGELOG.md">Changelog</a>
  &nbsp;·&nbsp;
  <a href="SECURITY.md">Security</a>
</p>

<p align="center">
  <a href="https://github.com/HimanshuPathak2725/simmy/releases/latest"><img src="https://img.shields.io/github/v/release/HimanshuPathak2725/simmy?style=flat-square&color=111114&labelColor=222228" alt="Latest Release"></a>
  <a href="https://github.com/HimanshuPathak2725/simmy/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/HimanshuPathak2725/simmy/ci.yml?style=flat-square&label=CI&labelColor=222228" alt="CI"></a>
  <a href="https://github.com/HimanshuPathak2725/simmy/actions/workflows/codeql.yml"><img src="https://img.shields.io/github/actions/workflow/status/HimanshuPathak2725/simmy/codeql.yml?style=flat-square&label=CodeQL&labelColor=222228" alt="CodeQL"></a>
  <a href="https://scorecard.dev/viewer/?uri=github.com/HimanshuPathak2725/simmy"><img src="https://img.shields.io/ossf-scorecard/github.com/HimanshuPathak2725/simmy?style=flat-square&label=OpenSSF%20Scorecard&labelColor=222228" alt="OpenSSF Scorecard"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-111114?style=flat-square&labelColor=222228" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Windows%2011%20x64-12.8%20MB%20MSI%20%C2%B7%2031%2F31%20Signed-111114?style=flat-square&labelColor=222228" alt="Windows 11 x64 — 12.8 MB MSI · 31/31 Signed">
</p>

<p align="center">
  <img src="site/og-card.png" alt="Simmy Living Orb & Frosted Glass Pill" width="760">
</p>

---

## Install in One Command (Windows 11 x64)

No Python setup, no admin privileges (zero UAC), and **zero unsigned binaries** — Simmy ships as a **12.8 MB per-user MSI** containing **31/31 Authenticode-verified binaries** signed strictly by the **Python Software Foundation** (embeddable CPython 3.13.9) and **Microsoft Corporation** (`WebView2Loader.dll`), making it compatible with Windows 11 **Smart App Control (Enforce mode)** out of the box.

### Option 1 — PowerShell One-Liner *(Recommended)*

```powershell
irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex
```

*(Downloads the latest verified per-user MSI from GitHub Releases, validates its SHA-256 against `SHA256SUMS.txt`, installs into `%LocalAppData%\Programs\Simmy`, adds `simmy` to your PATH, creates a Start Menu shortcut, and launches Simmy.)*

Want the portable ZIP instead of the MSI?

```powershell
$env:SIMMY_INSTALL_METHOD="zip"; irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex
```

### Option 2 — Direct Download

- **Download page:** **[himanshupathak2725.github.io/simmy](https://himanshupathak2725.github.io/simmy/)**
- **Per-user MSI Installer:** [Simmy-x64.msi](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64.msi) *(12.8 MB, zero UAC, Start Menu + clean Windows Installed Apps uninstall)*
- **Portable ZIP:** [Simmy-x64-portable.zip](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64-portable.zip) *(extract anywhere & double-click `Simmy.cmd`)*
- **Checksums:** [SHA256SUMS.txt](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/SHA256SUMS.txt)

### Option 3 — Scoop

```powershell
scoop install https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/bucket/simmy.json
```

### Connect Your Free Google AI Studio Key (Once, Strictly ₹0)

1. Get a free API key at **[aistudio.google.com/apikey](https://aistudio.google.com/apikey)** (no credit card or billing required).
2. **In-App 1-Screen Onboarding *(Recommended)*:** Launch **Start Menu → Simmy** (or run `simmy`) and paste your key directly into Simmy's onboarding card. Simmy validates and stores it encrypted at rest in **Windows DPAPI Credential Manager (`Simmy:GEMINI_API_KEY`)** via `advapi32.dll` — **zero plaintext** is ever written to `settings.json`, the Windows Registry, or logs.
3. **Or via Environment Variable (CI / CLI / shell workflows):**

```powershell
$env:GEMINI_API_KEY = "<your-key>"
```

*(At runtime Simmy checks `GEMINI_API_KEY` / `GOOGLE_API_KEY` in the process environment first, then Windows DPAPI Credential Manager `Simmy:GEMINI_API_KEY`. Legacy plaintext `HKCU\Environment` keys from older releases are automatically migrated into DPAPI Credential Manager and deleted from the registry.)*

4. Summon Simmy anywhere on Windows with **`Ctrl + Shift + Space`** — or hit **`F12`** / **`Esc ×2`** to halt everything instantly.

### Uninstall in One Command

```powershell
irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/uninstall.ps1 | iex
```

*(Or uninstall via Windows **Settings → Apps → Installed apps → Simmy**. Your preferences and VFS memory in `%APPDATA%\Simmy` are preserved unless `$env:SIMMY_PURGE_DATA="1"` is set.)*

---

## Why Simmy? (v0.3.3 Architecture)

- **12.8 MB MSI · 31/31 Signed Binaries · Zero Unsigned Code:** Runs strictly under PSF-signed `pythonw.exe -I -B -m simmy.win_host` with Microsoft-signed `WebView2Loader.dll` and 9 pinned pure-Python core wheels. Zero Pillow, zero Ollama, zero Whisper/ONNX/PyTorch/NumPy bloat, and zero unsigned `.exe`/`.dll`/`.pyd` files — verified on every build by an Authenticode Smart App Control gate.
- **Native WebView2 Composition + GPU `D2D1GaussianBlur` Acrylic:** Hosts `simmy_glass.html` over `ICoreWebView2CompositionController` + Win11 `HostBackdropBrush` GPU Gaussian blur (`win_webview2.py`) with smoked graphite dark & crystal alabaster light themes, a 56×56 **Living Orb**, minimal frosted **Glass Pill**, and automatic degradation to native **`Win32PillFallback`** if Evergreen WebView2 is absent (legacy `--edge-fallback` remains opt-in only).
- **Zero-Port `InProcessTransport` & Dual-Track Gemini Brain:** Default desktop mode opens **zero TCP ports** — the host communicates with Protocol v1 `Hub.websocket` over zero-copy in-process `asyncio.Queue` channels (`server/transport.py`). Typed prompts with mic off run silently on **Track A** REST (`gemini-3.8-flash` / `gemini-3.5-flash-lite`); live voice turns run on **Track B** WebSocket (`gemini-live:gemini-3.8-live`) with proactive ~45k-token context rollover, dual-brain `deep_reason`, and SSRF-protected zero-quota `web_research`. Strictly ₹0 Google Gemini Free Tier only (`generativelanguage.googleapis.com`).
- **144 FPS DirectComposition Ghost Cursor (`win_dcomp.py`):** Sparse `IDCompositionVirtualSurface` overlay with ease-out cubic kinematics (`SetOffsetX`/`SetOffsetY` + `Commit`, zero redraws mid-glide), 72×72 click ripples, idle VRAM `Trim()`, and automatic frame-diffed GDI fallback that never dismisses Windows tooltips.
- **4-Rung Background-First Computer-Use Ladder (`win_cua.py`):**
  1. **Rung 1:** Gated `IUIAutomation2` (`AutoSetFocus = False`) invoke / set-value / toggle / select / scroll with zero focus theft.
  2. **Rung 2:** Background `PostMessageW` + inactive Chromium toolbar & obstructing popup handling (never calls `AttachThreadInput`).
  3. **Rung 3:** Strictly opt-in sterile zero-cookie CDP (`127.0.0.1` temporary incognito profile, destroyed on close).
  4. **Rung 4:** Polite foreground fallback (`KEYEVENTF_UNICODE` + synthetic touch) that yields immediately if human input occurred within 250 ms.
- **Full-Duplex Hardware AEC Audio + Adaptive Gate (`win_audio.py`):** Dedicated MTA `CLSID_CWMAudioAEC` capture with 40 ms silent WASAPI keepalive, automatic shared-mode WASAPI failover, an **adaptive ambient noise-floor gate with 240 ms pre-roll** (so speech onset is never clipped and quiet rooms never trigger phantom transcripts), backchannel soft-ducking & barge-in, and crash-safe reversible per-PID volume ducking.
- **11 Instant `<20 ms` 0-Token Slash Commands, LIFO `/undo` & Compiled `/skills`:**
  - `/tile`, `/focus`, `/media`, `/health`, `/clip`, `/timer`, `/darkmode`, `/dnd`, `/undo`, `/skills`, `/help` — deterministic O(1) local execution using **0 Gemini tokens**.
  - **0-LLM LIFO `/undo`** (bounded 50-entry stack across 7 inverse action kinds) and **compiled `/skills`** (`simmy.skill.v1` declarative UIA replay at 0 tokens with unconditional per-step safety checks), plus 1-hotkey **Selection Actions** (`rewrite`, `summarize`, `explain`, `translate`).
- **Safe Stdlib OOXML, PDF, Diagrams & Explorer Recycle Bin (`docs_and_files.py`, `diagram_paste.py`):**
  - Pure-stdlib `.docx`/`.xlsx`/`.pptx` read & two-phase preview-gated edits (blocks ZIP bombs, ZipSlip, XXE, and macros) and pure-Python PDF text extraction (`/FlateDecode` + `/ToUnicode` CMap).
  - File deletion runs strictly through STA COM `IFileOperation` to the **Windows Recycle Bin** (never hard-delete), paired with zero-Pillow Excalidraw / draw.io / PNG diagram & chart generation.
- **Human-Editable Markdown VFS Memory (`vfs_memory.py`):** Jailed allowlist (`preferences.md`, `workflows.md`, `notes.md` in `%APPDATA%\Simmy\vfs\`, <= 16 KB each) with secret refusal, symlink/junction rejection, and untrusted prompt fencing.
- **Defense-in-Depth Safety & Privacy:**
  - Deterministic local `SafetyGate` hard-denies destructive shell commands and confirms irreversible actions.
  - Self-excluded from screen capture (`WDA_EXCLUDEFROMCAPTURE`), 4-layer `IsPassword` UIA hard-masking, DPAPI-encrypted Credential Manager API key storage (`Simmy:GEMINI_API_KEY` — zero plaintext in `settings.json`, registry, or logs), active-only physical user takeover hook, and instant **`F12`** or **`Esc ×2`** emergency stop.

> **Free Tier Privacy Disclosure:** Screenshots, active-app accessibility labels (excluding password fields), prompts, and optional voice audio are sent over HTTPS/WSS exclusively to Google (`generativelanguage.googleapis.com`). Google may use Gemini API Free Tier inputs/outputs to improve its products — avoid running Simmy on confidential banking, medical, or sensitive windows unless you accept Google's Free Tier terms.

---

## Run or Build from Source

### Prerequisites

- Windows 10/11 (x64) for desktop runtime *(cross-platform tests and offline benchmarks run on Linux, macOS, and Windows)*
- Python 3.11+ (or `uv`)
- Free Google AI Studio key (`GEMINI_API_KEY`) for live sessions *(not required for tests or offline benchmarks)*

### Setup & Launch on Windows

```powershell
git clone https://github.com/HimanshuPathak2725/simmy.git
cd simmy
powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1
# Optional: stage Microsoft-signed WebView2Loader.dll for the native WebView2 Glass UI
pwsh packaging\windows\stage-simmy.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1
```

*(Running from source without staging `WebView2Loader.dll` reuses an existing `%LocalAppData%\Programs\Simmy` install if present, or gracefully falls back to `Win32PillFallback`.)*

### Useful CLI Commands

```powershell
simmy doctor                                               # Verify displays, key presence, policy, brain
simmy run --provider fake:demo --text "hello"              # Offline dry-run, zero API calls
simmy run --dry-run --text "describe what is on screen"    # Plan only, injects nothing
simmy serve                                                # Optional loopback brain on ws://127.0.0.1:8765
simmy replay runs\                                         # Inspect local timing logs
```

### Build the MSI & Portable ZIP Locally (Windows)

```powershell
pwsh packaging\windows\build-msi.ps1
pwsh packaging\windows\build-portable.ps1 -ReuseStageDir packaging\windows\out\stage
```

Outputs land in `packaging\windows\out\`. `packaging/windows/python-embed.json` and `packaging/windows/webview2-loader.json` pin the official PSF-signed embeddable CPython 3.13.9 archive and Microsoft-signed `WebView2Loader.dll` with SHA-256 verification.

---

## Verification & Benchmarks

Every claim in Simmy is backed by automated, deterministic verification suites that require **zero API keys**:

```bash
# 1. Full cross-platform offline unit & regression test suite (Linux, macOS, Windows)
python -m pytest

# 2. 30-task deterministic external-ground-truth benchmark (0 API keys, no LLM self-grading)
python -m bench.win_eval --mode offline

# 3. 10-probe live Windows OS/COM smoke suite (on Windows)
python -I -B scripts/ci/windows_smoke.py

#    Cross-platform ABI & pure-Python dry-check mode (on Linux / macOS)
python -I -B scripts/ci/windows_smoke.py --allow-non-windows
```

---

## Repository Layout

| Path | Description |
| --- | --- |
| `src/simmy/` | Core Python package: `win_host.py`, `win_webview2.py`, `win_dcomp.py`, `win_cua.py`, `win_uia.py`, `win_capture.py`, `win_audio.py`, `win_wic.py`, `win_cred.py`, `slash_commands.py`, `skills_and_undo.py`, `vfs_memory.py`, `docs_and_files.py`, `diagram_paste.py`, `ui/simmy_glass.html`, Dual-Track Gemini brain & Live agent, local `SafetyGate`, CLI |
| `bench/win_eval.py` | 30-task deterministic external-ground-truth Windows benchmark harness |
| `scripts/ci/` | Live 10-probe Windows OS/COM smoke suite (`windows_smoke.py`), CI policy/pin/leak gate (`gate.py`), manifest renderer |
| `packaging/windows/` | Per-user WiX 5 MSI (`Simmy.wxs`, `build-msi.ps1`), Portable ZIP (`build-portable.ps1`), SAC-enforcing `stage-simmy.ps1`, pinned PSF Python & WebView2 specs |
| `packaging/winget/` | WinGet 1.28.0 manifest templates rendered automatically on every release |
| `bucket/simmy.json` | Scoop manifest for one-command Scoop installs & updates |
| `site/` | Monochrome Liquid-Glass download website (`index.html`) & social preview (`og-card.png`) deployed to GitHub Pages |
| `install.ps1` / `uninstall.ps1` | Zero-admin PowerShell one-command installer & uninstaller with SHA-256 verification |
| `protocol/` | Wire protocol v1 JSON Schema (`simmy-protocol.v1.json`) |
| `docs/ARCHITECTURE.md` | Full Windows architecture, subsystem module map, state layout, and packaging guide |
| `tests/` | Offline cross-platform `pytest` test suite |

---

## Contributing

Contributor installs include the `dev`, `server`, and `mcp` extras so the entire offline test suite runs cleanly on Linux, macOS, and Windows:

```bash
uv venv --python ">=3.11" .venv
uv pip install --python .venv/bin/python -e ".[dev,server,mcp]"
.venv/bin/python -m pytest
```

Or with standard `pip`:

```bash
python -m venv .venv
pip install -e ".[dev,server,mcp]"
python -m pytest
```

- **[CONTRIBUTING.md](CONTRIBUTING.md)** — dev setup, `WebView2Loader.dll` staging, Windows & Linux pre-PR checks, and good first contribution paths
- **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** — subsystem module map, state directory layout, and runtime design
- **[CHANGELOG.md](CHANGELOG.md)** — version history from `v0.2.0` through `v0.3.3`
- **[SECURITY.md](SECURITY.md)** — security guarantees and private vulnerability reporting
- **[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)** — Contributor Covenant v2.1 community guidelines

---

## License & Attribution

MIT License — see [LICENSE](LICENSE).

Simmy is an independent, standalone open-source Windows 11 desktop AI assistant created by **Himanshu Pathak**. Its early brain architecture originally drew inspiration from **Open Skydive** and **Freefall** (`https://github.com/walidboulanouar/freefall`); all upstream MIT copyright and permission notices are preserved in [LICENSE](LICENSE).
