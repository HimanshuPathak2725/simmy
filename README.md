<p align="center">
  <img src="site/og-card.png" alt="Simmy — Your desktop, at your voice." width="820">
</p>

<p align="center">
  <strong>A quiet, open-source voice and desktop AI companion for Windows 11, free with Google Gemini.</strong>
</p>

<p align="center">
  <a href="https://getsimmy.pages.dev/">Website</a>
  &nbsp;&middot;&nbsp;
  <a href="https://github.com/HimanshuPathak2725/simmy/releases/latest">Download</a>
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

Run in PowerShell on Windows 10 or 11 (64-bit) — installs in seconds with no admin prompt and no Python setup:

```powershell
irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex
```

Other ways to install:

- **Direct download:** [Simmy-x64.msi](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64.msi) · [Portable ZIP](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64-portable.zip) · [Checksums](https://github.com/HimanshuPathak2725/simmy/releases/latest/download/SHA256SUMS.txt)
- **Portable one-liner:** `$env:SIMMY_INSTALL_METHOD="zip"; irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex`
- **Scoop:** `scoop install https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/bucket/simmy.json`
- **Uninstall:** `irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/uninstall.ps1 | iex` *(or Windows Installed Apps)*

### First-Time Setup

1. Create a free API key at [aistudio.google.com/apikey](https://aistudio.google.com/apikey) (no credit card required).
2. Open **Simmy** from the Start Menu and paste your key when prompted. It stays encrypted in Windows Credential Manager on your PC.
3. Press **`Ctrl + Shift + Space`** anywhere on Windows to summon Simmy. Press **`F12`** or **`Esc` twice** to stop everything immediately.

---

## What Simmy Does

- **Natural voice conversation:** Talk live with Google Gemini while Simmy sees what's on your screen, or type silently from the floating glass pill. Interrupt anytime — Simmy pauses the moment you speak.
- **Helps across your Windows apps:** Organizes and tiles windows, fills forms, searches files, reads and previews edits to Word, Excel, PowerPoint, and PDF documents, and guides you visually right on screen.
- **Instant `/` commands:** Type `/tile`, `/focus`, `/media`, `/clip`, `/timer`, `/darkmode`, `/dnd`, `/health`, `/undo`, or `/skills` to run common actions right away on your PC.
- **Lightweight and free:** A ~13 MB installer with no bulky local downloads, no subscriptions, and no special graphics card required — built around Google Gemini's free tier.
- **Private and under your control:** Ignores password fields automatically, asks before sensitive actions, sends deleted files only to your Recycle Bin, and steps aside the instant you move your mouse or type.

> **Privacy note:** Only what you share while using Simmy (your prompt, optional voice audio, and screen context excluding password fields) is sent directly to Google's Gemini API. Simmy collects no analytics or tracking data. Because Google's free tier may use inputs to improve its services, avoid using Simmy on banking or confidential windows.

Want the technical deep dive? See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

---

## Develop & Contribute

The test suite runs offline on **Linux, macOS, and Windows** with no API key required:

```bash
git clone https://github.com/HimanshuPathak2725/simmy.git
cd simmy
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS / Linux: source .venv/bin/activate
pip install -e ".[dev,server,mcp]"
pytest
```

To run Simmy from source on Windows:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1 -Dev
powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1
```

See **[CONTRIBUTING.md](CONTRIBUTING.md)** for development guidelines, local build scripts, and starter issues, plus **[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)** and **[SECURITY.md](SECURITY.md)**.

---

## License

MIT — see [LICENSE](LICENSE).
