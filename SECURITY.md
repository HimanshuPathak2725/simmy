# Security Policy

Simmy can see your screen and control your mouse and keyboard on Windows. Treat it with the same care as any automation tool with desktop access.

## Reporting a Vulnerability

Please report security issues privately via a GitHub Security Advisory on `https://github.com/HimanshuPathak2725/simmy/security/advisories/new`. Do not open a public issue for unpatched vulnerabilities.

## Security Guarantees

- **100% Signed Execution:** Release installs run strictly under Python Software Foundation (PSF)-signed embeddable CPython (`pythonw.exe` / `python.exe`) and Microsoft-signed Edge `--app` mode — zero unsigned executables.
- **Checksum-Verified One-Command Install:** `install.ps1` downloads `SHA256SUMS.txt` from the same GitHub Release and aborts before installing anything if the SHA-256 does not match.
- **Emergency Kill Switch:** Pressing **Esc twice** within 1 second immediately stops tasks, flushes audio output, clears overlays, and releases held keys and mouse buttons.
- **Deterministic Local Safety Gate:** Destructive Windows and Unix shell commands are hard-denied locally; irreversible actions (sending, deleting, paying, credentials) require confirmation.
- **Password Field Exclusion:** UI Automation inspects `IsPassword` before reading values; password fields are never read, cached, or transmitted.
- **Capture Self-Exclusion:** Simmy marks its floating bar and overlays with `WDA_EXCLUDEFROMCAPTURE`.
- **No API Keys on Disk or in Logs:** `GEMINI_API_KEY` is read from environment variables at call time, never saved into `%APPDATA%\Simmy\settings.json`, and scrubbed from error strings and logs.
- **No Remote Telemetry:** Run logs (`runs/*.jsonl`) stay strictly local on your machine.
- **Pinned & Audited Dependencies:** Every runtime dependency in `pyproject.toml` is pinned to an exact version and audited with `pip-audit` in CI.

## What You Should Know

- Screenshots, active-app accessibility labels (excluding password fields), prompts, and optional voice audio are sent over HTTPS/WSS to Google (`https://generativelanguage.googleapis.com`). Google may use Gemini API Free Tier data to improve its products; avoid capturing confidential banking, medical, or sensitive windows unless you accept Google's Free Tier terms.
- Local `runs/*.jsonl` logs record prompts and planned actions — keep `runs/` private.
- Due to Windows UIPI, global hooks cannot intercept input while an Administrator window has focus; click a normal window first if you need to use `Esc ×2`.
