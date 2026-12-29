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
  <a href="SECURITY.md">Security</a>
</p>

<p align="center">
  <a href="https://github.com/HimanshuPathak2725/simmy/releases/latest"><img src="https://img.shields.io/github/v/release/HimanshuPathak2725/simmy?style=flat-square&color=111114&labelColor=222228" alt="Latest Release"></a>
  <a href="https://github.com/HimanshuPathak2725/simmy/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/HimanshuPathak2725/simmy/ci.yml?style=flat-square&label=CI&labelColor=222228" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-111114?style=flat-square&labelColor=222228" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Windows%2011-x64%20%C2%B7%20Zero%20Admin-111114?style=flat-square&labelColor=222228" alt="Windows 11 x64">
</p>

---

## Install in One Command (Windows 11 x64)

No Python setup, no admin privileges (zero UAC), and **zero unsigned `.exe` binaries** — Simmy runs strictly on a bundled **PSF-signed Python 3.13 runtime** + **Microsoft-signed WebView2 Composition (`WebView2Loader.dll`)**, making it compatible with Windows 11 Smart App Control out of the box.

### Option 1 — PowerShell One-Liner *(Recommended)*

```powershell
irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex
```

*(Downloads the latest verified per-user MSI from GitHub Releases, validates its SHA-256 against `SHA256SUMS.txt`, installs into `%LocalAppData%\Programs\Simmy`, adds `simmy` to your PATH, creates a Start Menu shortcut, and launches Simmy.)*

Want the portable ZIP instead of MSI?

```powershell
$env:SIMMY_INSTALL_METHOD="zip"; irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex
```

### Option 2 — Direct Download

- **Download page:** **[himanshupathak2725.github.io/simmy](https://himanshupathak2725.github.io/simmy/)**
- **Per-user MSI Installer:** [Simmy-x64.msi](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64.msi) *(zero UAC, Start Menu + clean Windows Installed Apps uninstall)*
- **Portable ZIP:** [Simmy-x64-portable.zip](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64-portable.zip) *(extract anywhere & double-click `Simmy.cmd`)*
- **Checksums:** [SHA256SUMS.txt](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/SHA256SUMS.txt)

### Option 3 — Scoop

```powershell
scoop install https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/bucket/simmy.json
```

### Set Your Free Google AI Studio Key (Once, Strictly ₹0)

1. Get a free API key at **[aistudio.google.com/apikey](https://aistudio.google.com/apikey)** (no credit card or billing required).
2. Save it once to your Windows User environment (Simmy never writes API keys to disk or logs):

```powershell
[Environment]::SetEnvironmentVariable("GEMINI_API_KEY", "<your-key>", "User")
```

3. Open **Start Menu → Simmy**, run `simmy`, or press **`Ctrl + Shift + Space`** anywhere on Windows!

### Uninstall in One Command

```powershell
irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/uninstall.ps1 | iex
```

*(Or uninstall via Windows **Settings → Apps → Installed apps → Simmy**. Your preferences in `%APPDATA%\Simmy` are preserved unless `$env:SIMMY_PURGE_DATA="1"` is set.)*

---

## Why Simmy?

- **100% Signed Pure-Python Windows Engine:** Runs strictly under PSF-signed `pythonw.exe -I -B -m simmy.win_host` with a zero-port in-process brain and Microsoft-signed WebView2 Composition (`WebView2Loader.dll`) over GPU `D2D1GaussianBlur` Acrylic — zero unsigned native `.exe` executables, zero Smart App Control blocks, single-process footprint.
- **Strictly ₹0 / Google Gemini Free Tier Policy:**
  - Primary real-time voice + 1 FPS vision + computer-use engine: **`gemini-live:gemini-3.8-live`** (bidirectional native Win32 `winmm.dll` 24 kHz audio, adaptive speaker echo guard & barge-in, synchronous `BLOCKING` typed Windows tools).
  - Visual pixel grounder & fallback planner: **`gemini:gemini-3.5-flash-lite`** over Google's official HTTPS endpoint (`https://generativelanguage.googleapis.com/v1beta`).
  - Dual-brain `deep_reason` (`gemini-3.8-flash` → `gemini-3.5-flash-lite`), zero-quota live `web_research` with SSRF protection, and persistent local cross-session memory (`%APPDATA%\Simmy\memory.json`).
  - Non-Gemini paid providers and third-party gateways are refused by default. Stops honestly on Free Tier quota exhaustion instead of silently switching providers.
- **Zero Local AI Bloat:** No Ollama, LM Studio, Whisper, `faster-whisper`, `ctranslate2`, `onnxruntime`, `numpy`, or PyTorch. Engineered for thin-and-light laptops with no dedicated GPU.
- **Liquid-Glass Living Orb, Minimal Pill & Expanded Workspace:**
  - Smoked Graphite Dark & Crystal Alabaster Light frosted Acrylic themes, luminous 3D glass **Living Orb** (`56×56` floating dot with mood-driven halos and DirectComposition Ghost Cursor), ultra-clean Minimal Glass Pill (`Ctrl+Shift+Space`) with progressive `⋯` controls, and Expanded Glass Chat & Settings workspace.
  - **Raycast / Spotlight `/` Quick-Action Palette:** `/tile`, `/screen`, `/clipboard`, `/focus`, `/find`, `/health`, `/media`, `/clear`.
- **Native Windows OS Superpowers:**
  - Instant multi-window workspace tiling (`list_open_windows`, `focus_window`, 12-layout DPI-aware `arrange_window`), browser navigation (`open_url`, `web_search`), secret-scrubbed `clipboard_read` / `clipboard_write`, safe local `search_files` / `read_text_file`, live PC telemetry (`system_info`), background `media_control`, smooth continuous `drag_and_drop`, and freehand multi-vertex `drag_path` / `draw_on_canvas`.
- **Deterministic Local Safety & Privacy:**
  - Every action passes deterministic local `SafetyGate` checks (hard-denies destructive shell commands, confirms irreversible actions).
  - Self-excluded from screen capture (`WDA_EXCLUDEFROMCAPTURE`), password fields (`IsPassword`) are never read or sent, `GEMINI_API_KEY` never touches disk or logs, and **`Esc ×2`** stops everything immediately.

> **Free Tier Privacy Disclosure:** Screenshots, active-app accessibility labels (excluding password fields), prompts, and optional voice audio are sent over HTTPS/WSS exclusively to Google (`generativelanguage.googleapis.com`). Google may use Gemini API Free Tier inputs/outputs to improve its products — avoid running Simmy on confidential banking, medical, or sensitive windows unless you accept Google's Free Tier terms.

---

## Run or Build from Source

### Prerequisites
- Windows 10/11 (x64)
- Python 3.11+ (or `uv`)
- Free Google AI Studio key (`GEMINI_API_KEY`)

### Setup & Launch

```powershell
git clone https://github.com/HimanshuPathak2725/simmy.git
cd simmy
powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1
```

### Useful CLI Commands

```powershell
simmy doctor                                               # Verify displays, key presence, policy, brain
simmy run --provider fake:demo --text "hello"              # Offline dry-run, zero API calls
simmy run --dry-run --text "describe what is on screen"    # Plan only, injects nothing
simmy serve                                                # Run loopback brain on ws://127.0.0.1:8765
simmy replay runs\                                         # Inspect local timing logs
```

### Build the MSI & Portable ZIP Locally (Windows)

```powershell
pwsh packaging\windows\build-msi.ps1
pwsh packaging\windows\build-portable.ps1 -ReuseStageDir packaging\windows\out\stage
```

Outputs land in `packaging\windows\out\`. No manual Python download arguments are needed — `packaging/windows/python-embed.json` pins the official PSF-signed embeddable CPython 3.13.9 archive and verifies its SHA-256 automatically.

---

## Repository Layout

| Path | Description |
| --- | --- |
| `src/simmy/` | Core Python package: `win_host.py` (single-process signed Windows launcher & loopback bridge), `win_native.py` (pure-Python Win32 capture, SendInput, UIA, `winmm` audio, tray, hotkeys, overlays), `ui/simmy_glass.html`, Gemini 3.8 Live agent & Windows tools, local safety gate, CLI |
| `packaging/windows/` | Per-user WiX 5 MSI (`Simmy.wxs`, `build-msi.ps1`), Portable ZIP (`build-portable.ps1`), shared staging script, and pinned PSF embeddable Python spec (`python-embed.json`) |
| `packaging/winget/` | WinGet manifest templates rendered automatically on every release |
| `bucket/simmy.json` | Scoop manifest for one-command Scoop installs & autoupdates |
| `site/index.html` | Monochrome Liquid-Glass download website deployed to GitHub Pages |
| `install.ps1` / `uninstall.ps1` | Zero-admin PowerShell one-command installer & uninstaller with SHA-256 verification |
| `protocol/` | Wire protocol v1 JSON Schema (`simmy-protocol.v1.json`) |
| `docs/ARCHITECTURE.md` | Full Windows architecture, packaging, safety, and operations guide |
| `tests/` | Offline unit test suite (`pytest`) |

---

## Contributing

Run the offline test suite and linters before opening a pull request:

```bash
uv venv --python ">=3.11" .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/python -m pytest
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md) for engineering rules and security reporting.

---

## License & Attribution

MIT License — see [LICENSE](LICENSE).

Simmy is an independent, standalone open-source Windows 11 desktop AI assistant created by **Himanshu Pathak**. Its early brain architecture originally drew inspiration from **Open Skydive** and **Freefall** (`https://github.com/walidboulanouar/freefall`); all upstream MIT copyright and permission notices are preserved in [LICENSE](LICENSE).
