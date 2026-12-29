<p align="center">
  <img src="site/og-card.png" alt="Simmy — Your desktop, at your voice." width="820">
</p>

<p align="center">
  <strong>An open-source voice and desktop AI assistant for Windows, built for Google Gemini's free tier.</strong>
</p>

<p align="center">
  <a href="https://himanshupathak2725.github.io/simmy/">Website</a>
  &nbsp;&middot;&nbsp;
  <a href="https://github.com/HimanshuPathak2725/simmy/releases/latest">Releases</a>
  &nbsp;&middot;&nbsp;
  <a href="docs/ARCHITECTURE.md">Architecture</a>
  &nbsp;&middot;&nbsp;
  <a href="CONTRIBUTING.md">Contributing</a>
  &nbsp;&middot;&nbsp;
  <a href="CHANGELOG.md">Changelog</a>
  &nbsp;&middot;&nbsp;
  <a href="SECURITY.md">Security</a>
</p>

---

## Install

Run in PowerShell on Windows 10/11 (x64) — no admin prompt and no Python setup required:

```powershell
irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex
```

Other ways to install:

- **Direct download:** [Simmy-x64.msi](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64.msi) · [Portable ZIP](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64-portable.zip) · [SHA256SUMS.txt](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/SHA256SUMS.txt)
- **Portable one-liner:** `$env:SIMMY_INSTALL_METHOD="zip"; irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex`
- **Scoop:** `scoop install https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/bucket/simmy.json`
- **Uninstall:** `irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/uninstall.ps1 | iex` *(or Windows Installed Apps)*

### Setup

1. Create a free API key at [aistudio.google.com/apikey](https://aistudio.google.com/apikey) (no credit card required).
2. Open **Simmy** from the Start Menu and paste your key in the onboarding prompt. It is stored encrypted in Windows Credential Manager (never in plaintext files or logs), or you can pass `GEMINI_API_KEY` via your environment.
3. Press **`Ctrl + Shift + Space`** anywhere on Windows to summon Simmy. Press **`F12`** or **`Esc` twice** to stop everything immediately.

---

## What Simmy Does

- **Talk or type naturally:** Speak live with Gemini while Simmy watches your screen, or type silent commands from the floating glass pill.
- **Act across your Windows apps:** Clicks, types, scrolls, tiles windows, searches and organizes files (deleting only to Recycle Bin), reads/edits Office and PDF files, and draws click-through visual guides on screen.
- **Instant local slash commands:** `/tile`, `/focus`, `/media`, `/health`, `/clip`, `/timer`, `/darkmode`, `/dnd`, `/undo`, and `/skills` run locally without spending API calls.
- **Small footprint, zero local AI bloat:** ~13 MB per-user install running on signed Python and WebView2 — no Ollama, Whisper, PyTorch, or GPU required, and locked to Google Gemini's free tier.
- **Private & safe by default:** Excludes its own window from screenshots, never reads password fields, asks before irreversible actions (sending, deleting, paying), and yields immediately when you move the mouse or type.

> **Privacy note:** Screenshots, active window labels (excluding password fields), prompts, and optional voice audio are sent only to Google (`generativelanguage.googleapis.com`). Google may use Gemini Free Tier data to improve its products, so avoid using Simmy on sensitive banking, medical, or confidential windows unless you accept Google's terms.

For the full technical breakdown (WebView2 Acrylic host, DirectComposition overlay, 4-rung UI Automation ladder, AEC audio pipeline, DPAPI storage, and packaging gates), see **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

---

## Develop & Contribute

The offline test suite and 30-task evaluation benchmark run on **Linux, macOS, and Windows** with no API key required:

```bash
git clone https://github.com/HimanshuPathak2725/simmy.git
cd simmy
uv venv --python ">=3.11" .venv
uv pip install --python .venv/bin/python -e ".[dev,server,mcp]"
.venv/bin/python -m pytest
```

*(Or with standard `pip`: `python -m venv .venv && pip install -e ".[dev,server,mcp]" && pytest`.)*

### Run & Build on Windows

```powershell
# Setup .venv and stage signed WebView2Loader.dll
powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1 -Dev

# Launch Simmy from source
powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1

# Run offline benchmark & Windows OS/COM smoke suite
.\.venv\Scripts\python.exe -m bench.win_eval --mode offline
.\.venv\Scripts\python.exe -I -B scripts\ci\windows_smoke.py

# Build the per-user MSI and portable ZIP locally
pwsh packaging\windows\build-msi.ps1
pwsh packaging\windows\build-portable.ps1 -ReuseStageDir packaging\windows\out\stage
```

See **[CONTRIBUTING.md](CONTRIBUTING.md)** for full setup details, pre-PR checks, and starter issues, plus **[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)** and **[SECURITY.md](SECURITY.md)**.

---

## License

MIT — see [LICENSE](LICENSE).

Created by **Himanshu Pathak**. Early brain architecture drew inspiration from **Open Skydive** and **Freefall**; all upstream MIT copyright notices are preserved in [LICENSE](LICENSE).
