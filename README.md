<p align="center">
  <img src="site/og-card.png" alt="Simmy: open-source voice and desktop assistant for Windows" width="820">
</p>

<p align="center">
  <strong>Open-source voice and desktop assistant for Windows 10 and 11, free with Google Gemini.</strong>
</p>

<p align="center">
  <a href="https://apps.microsoft.com/detail/9N2W2K0GC3L6">Microsoft Store</a>
  &nbsp;&middot;&nbsp;
  <a href="https://getsimmy.pages.dev/">Website</a>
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

## Install

Windows 10 or 11 (64-bit), no admin rights required.

**Microsoft Store** (recommended, signed by Microsoft, automatic updates):

[Get Simmy Desktop on Microsoft Store](https://apps.microsoft.com/detail/9N2W2K0GC3L6)

**WinGet** (Windows Package Manager):

```powershell
winget install HimanshuPathak2725.Simmy
```

*(Or `winget install 9N2W2K0GC3L6` to install the Microsoft Store edition from the terminal.)*

**PowerShell:**

```powershell
irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex
```

**Command Prompt (`cmd`)** or **`Win + R`**:

```cmd
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex"
```

Other options:

- **Direct download:** [Simmy-x64.msi](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64.msi) · [Portable ZIP](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64-portable.zip) · [Checksums](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/SHA256SUMS.txt)
- **Scoop:** `scoop install https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/bucket/simmy.json`
- **Uninstall:** `irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/uninstall.ps1 | iex` (or Windows Installed Apps)

*Direct `.msi` downloads are unsigned, so Microsoft Edge or SmartScreen may warn: install from the **Microsoft Store** above for zero warnings, or choose **Keep > Show more > Keep anyway**.*

## Setup

1. Create a free API key at [aistudio.google.com/apikey](https://aistudio.google.com/apikey) (no credit card needed).
2. Open **Simmy** from the Start Menu and paste your key. It stays encrypted in Windows Credential Manager.
3. Press `Ctrl + Shift + Space` to open, `Ctrl + Alt + D` to dictate anywhere, `Ctrl + Alt + A` for selected text, and `F12` or `Esc` twice to stop.

## What it does

- **Live voice and screen help:** Talk with Google Gemini while Simmy sees your screen and helps across Windows apps, or type instead. Speak anytime to interrupt, or move your mouse to take back control.
- **Dictate and polish anywhere:** Press `Ctrl + Alt + D` in any app to speak, clean up your wording, and insert text at the cursor. Password fields are skipped automatically.
- **Act on selected text:** Highlight text in any window and press `Ctrl + Alt + A` to rewrite, summarize, explain, or translate it in place.
- **Instant `/` commands:** Type `/tile`, `/focus`, `/media`, `/clip`, `/timer`, `/darkmode`, `/dnd`, `/health`, `/undo`, or `/skills` to run common Windows actions locally, without waiting on the AI.
- **Safe documents and files:** Read PDFs and preview edits to Word, Excel, and PowerPoint files before anything is saved. Deleted files always go to the Recycle Bin, and sensitive actions ask first.
- **Lightweight and self-updating:** About 13 MB with no local AI downloads and no subscription. Non-Store builds (MSI, Portable ZIP, and Scoop) check for updates automatically and notify you when a new version is ready.

For technical details, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Privacy

Simmy collects no analytics or tracking data, and only sends what you share while using it (your prompt, optional voice audio, and screen context excluding password fields) directly to Google's Gemini API. Because Google's free tier may use inputs to improve its services, avoid using Simmy on banking or confidential windows.

## Contribute

Run from source on Windows:

```powershell
git clone https://github.com/HimanshuPathak2725/simmy.git
cd simmy
powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1 -Dev
powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1
```

Run the offline test suite (no API key needed):

```powershell
# Windows (after setup-simmy-windows.ps1 -Dev)
.\.venv\Scripts\python.exe -m pytest
```

```bash
# Linux / macOS
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev,server,mcp]"
.venv/bin/python -m pytest
```

Comment `/claim` on any open, unassigned issue to self-assign (first-come, first-served, up to 5 open issues at a time), or `/unclaim` to release it.

See [CONTRIBUTING.md](CONTRIBUTING.md) for contributor guidelines, along with [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), [SECURITY.md](SECURITY.md), and [LICENSE](LICENSE) (MIT).
