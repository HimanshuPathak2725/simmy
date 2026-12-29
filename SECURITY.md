# Security Policy

Simmy can see your screen and control your mouse and keyboard on Windows. Treat it with the same care as any automation tool with desktop access.

## Reporting a Vulnerability

Please report security issues privately via a GitHub Security Advisory on `https://github.com/HimanshuPathak2725/simmy/security/advisories/new`. Do not open a public issue for unpatched vulnerabilities.

## Security Guarantees

- **100% Signed Execution (31/31 Binaries):** Release installs run strictly under Python Software Foundation (PSF)-signed embeddable CPython (`pythonw.exe` / `python.exe`) and Microsoft-signed WebView2 Composition (`WebView2Loader.dll`), with `--edge-fallback` available only as a legacy opt-in — zero unsigned `.exe`, `.dll`, or `.pyd` binaries, passing Windows 11 Smart App Control Enforce mode.
- **Checksum-Verified One-Command Install:** `install.ps1` downloads `SHA256SUMS.txt` from the same GitHub Release and aborts before installing anything if the SHA-256 does not match.
- **Emergency Kill Switch (`F12` or `Esc ×2`) & Physical Takeover:** Pressing **`F12`** or **`Esc` twice** within 1 second immediately stops tasks, flushes audio output, restores ducked volumes, clears overlays, and releases held keys and mouse buttons. Active-only low-level hooks also yield automatically to deliberate human mouse/keyboard takeover.
- **Deterministic Local Safety Gate:** Destructive Windows and Unix shell commands are hard-denied locally; irreversible actions (sending, deleting, paying, credentials) require confirmation. File deletion uses STA COM `IFileOperation` to the Windows Recycle Bin (never hard-delete).
- **4-Layer Password Field Exclusion:** UI Automation inspects `IsPassword` and sensitive control heuristics before reading `Value` or `TextPattern`; password fields are never read, cached, or transmitted.
- **Capture Self-Exclusion:** Simmy marks its floating UI window and DirectComposition overlays with `WDA_EXCLUDEFROMCAPTURE`.
- **Encrypted API Key Storage (Zero Plaintext on Disk or in Logs):** In-app onboarding stores your Gemini API key encrypted at rest in **Windows DPAPI Credential Manager (`Simmy:GEMINI_API_KEY`)** via `advapi32.dll` (and process environment variables `GEMINI_API_KEY` / `GOOGLE_API_KEY` are supported for CLI/CI). Legacy plaintext `HKCU\Environment` keys are automatically migrated into DPAPI Credential Manager and deleted from the registry. Keys are never written to `%APPDATA%\Simmy\settings.json`, the registry, or crash dumps, and are scrubbed from error strings and logs.
- **Zero-Port Default Desktop Runtime & Sandboxed Tools:** Default desktop mode communicates in-process with zero open TCP ports. OOXML/PDF parsers enforce ZIP-bomb, ZipSlip, XXE, and macro limits; Markdown VFS memory rejects secrets, symlinks, and NTFS junctions; sterile CDP (Rung 3) is strictly opt-in and refuses user browser profiles.
- **No Remote Telemetry:** Run logs (`runs/*.jsonl` and `%LOCALAPPDATA%\Simmy\logs\`) stay strictly local on your machine.
- **Pinned & Audited Dependencies:** Every dependency in `pyproject.toml` is pinned to an exact version, audited with `pip-audit` in CI, and monitored continuously via CodeQL and OpenSSF Scorecard.

## What You Should Know

- Screenshots, active-app accessibility labels (excluding password fields), prompts, and optional voice audio are sent over HTTPS/WSS exclusively to Google (`https://generativelanguage.googleapis.com`). Google may use Gemini API Free Tier data to improve its products; avoid capturing confidential banking, medical, or sensitive windows unless you accept Google's Free Tier terms.
- Local `runs/*.jsonl` logs record prompts and planned actions — keep `runs/` private.
- Due to Windows UIPI, global hooks cannot intercept input while an Administrator window has focus; click a normal window first if you need to trigger `F12` or `Esc ×2`.
