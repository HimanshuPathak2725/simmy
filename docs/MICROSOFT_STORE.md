# Microsoft Store Submission Guide for Simmy

This guide walks through submitting **Simmy** to the Microsoft Store via **Microsoft Partner Center** using the MSIX package built by `packaging/windows/build-msix.ps1`.

---

## Step 1: Reserve the App Name & Copy Product Identity

1. Sign in to **[Microsoft Partner Center](https://partner.microsoft.com/dashboard)** and open **Apps and games**.
2. Click **New product** → **MSIX or PWA app**.
3. Reserve the app name:
   ```text
   Simmy
   ```
   *(If `Simmy` is already taken in your region, reserve a close variant and pass that exact name to `-DisplayName` in Step 2.)*
4. In your new product's left sidebar, open **Product management** → **Product Identity** and copy these three exact values:

| Partner Center field | Example format | `build-msix.ps1` parameter |
| :--- | :--- | :--- |
| `Package/Identity/Name` | `12345HimanshuPathak.Simmy` | `-IdentityName` |
| `Package/Identity/Publisher` | `CN=XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX` | `-Publisher` |
| `Package/Properties/PublisherDisplayName` | `Himanshu Pathak` | `-PublisherDisplayName` |

> All three values must match Partner Center character-for-character, or package validation will fail on upload.

---

## Step 2: Build the Final Store `.msix` Package

Run this command in **PowerShell** from the repository root on Windows 10 or 11 (x64), replacing the three placeholders with the exact values copied from Step 1:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\windows\build-msix.ps1 `
  -IdentityName "<Package/Identity/Name>" `
  -Publisher "<Package/Identity/Publisher>" `
  -PublisherDisplayName "<Package/Properties/PublisherDisplayName>" `
  -DisplayName "Simmy"
```

What this produces:
- Output package: `packaging\windows\out\Simmy-<Version>-x64.msix` (for example, `Simmy-0.3.3-x64.msix`).
- **Leave it unsigned (do NOT pass `-SelfSign`):** Microsoft Store signs uploaded MSIX packages automatically for free during certification, which also eliminates Windows SmartScreen warnings for users.
- The script automatically verifies all bundled runtime binaries, generates a single clean `resources.pri` for Store icons, and packs the MSIX with Microsoft `makeappx.exe`.

Upload the resulting `.msix` under **Submission** → **Packages** in Partner Center (Architecture: **x64**, Device family: **Windows Desktop**).

> **For future updates:** Bump `version` in `pyproject.toml` before rebuilding so the 4-part MSIX version (`Major.Minor.Patch.0`) strictly increases for each new Store submission.

---

## Step 3: Store Listing, Assets & Certification Notes

### Basic Settings

- **Category:** Productivity *(or Utilities & tools)*
- **Pricing:** Free
- **Privacy Policy URL:**
  ```text
  https://getsimmy.pages.dev/privacy.html
  ```
- **Website URL:**
  ```text
  https://getsimmy.pages.dev/
  ```
- **Support URL:**
  ```text
  https://github.com/HimanshuPathak2725/simmy/issues
  ```
- **Store Listing App Icon (1:1 Box Art / App Tile, 300 × 300 PNG):**
  ```text
  packaging/windows/msix-assets/StoreAppIcon-300x300.png
  ```
  *(In-package Start Menu, Taskbar, and splash icons are already bundled in `Assets\` inside the `.msix`.)*
- **Screenshots:** Upload at least one Windows 11 desktop screenshot (`1920 × 1080` or `1366 × 768` PNG) showing Simmy's floating glass pill or orb in action.

### Short Description (Copy-Paste)

```text
Your desktop, at your voice. A fast, free, open-source voice and desktop AI companion for Windows 11 powered by Google Gemini.
```

### Full Description (Copy-Paste)

```text
Simmy is a quiet, lightweight AI companion built for Windows 10 and Windows 11. Talk naturally, share what is on your screen, and get everyday desktop tasks done faster — completely free using Google Gemini's free tier.

Summon Simmy anytime from anywhere on Windows with Ctrl+Shift+Space or by clicking the floating orb. Have a natural, back-and-forth voice conversation where you can interrupt anytime, or type quietly in the floating glass pill.

What Simmy helps you do:
• Talk naturally with live voice: Have a real conversation while Simmy sees what you are working on. Simmy hears you clearly and pauses the moment you start speaking.
• Get things done across your apps: Arrange and snap open windows side by side, switch apps, fill forms, search files, and walk through what is on screen without breaking your flow.
• Run instant / commands: Type /tile, /focus, /media, /clip, /timer, /darkmode, /dnd, /health, /undo, or /skills to trigger fast built-in actions right away.
• Work safely with documents and files: Read and preview edits to Word, Excel, PowerPoint, and PDF documents before saving. Any deleted file goes safely to your Recycle Bin.
• Stay private and in full control: Simmy automatically skips password fields, asks for your approval before sensitive actions, and pauses the instant you move your mouse or type. Press F12 or Esc twice at any time to stop immediately.

Lightweight, open-source, and free:
• Small download with no massive local model downloads and no special graphics card required.
• No subscriptions, no ads, and zero developer tracking or telemetry.
• Bring your own free Google Gemini API key from aistudio.google.com/apikey (no credit card required). Your key stays encrypted on your PC in Windows Credential Manager, and requests connect directly to Google's Gemini API.
```

### Product Features (Copy-Paste, one per row)

```text
Natural live voice conversations with Google Gemini — interrupt anytime
Sees your active screen while automatically skipping password fields
Organizes windows, switches apps, and assists across your Windows desktop
Instant / commands including /tile, /focus, /media, /clip, /undo, and /skills
Previews edits to Word, Excel, PowerPoint, and PDF files before saving
Instant stop anytime with F12 or Esc twice, plus prompts before sensitive actions
Lightweight, open-source, and free with no subscriptions or developer tracking
```

### Search Terms / Keywords (Up to 7)

```text
voice assistant
desktop AI
Google Gemini
screen assistant
window manager
hands-free PC
open source AI
```

### Notes for Certification (`runFullTrust` & Reviewer Instructions)

Paste this into **Submission options** → **Notes for certification**:

```text
Why Simmy declares runFullTrust:
Simmy is a Windows desktop productivity assistant that helps users organize windows, switch applications, interact with visible UI controls, preview local document edits, and move deleted files safely to the Windows Recycle Bin. These cross-application desktop capabilities require full-trust desktop execution and cannot run inside a restricted AppContainer sandbox.

Capability breakdown:
1. Desktop automation & global shortcuts (runFullTrust):
   - Registers the global summon hotkey Ctrl+Shift+Space so users can open Simmy from any application.
   - Registers active-only stop shortcuts (F12 or pressing Esc twice) and physical-takeover detection so Simmy immediately yields whenever the user moves the mouse or types.
   - Uses Windows Accessibility APIs to understand visible controls and assist across user windows, while explicitly excluding password fields.
2. Microphone (microphone):
   - Used strictly when the user clicks "Voice" to hold a live spoken conversation with Google Gemini. The microphone is never accessed while idle.
3. Screen capture:
   - Captures visible screen context only during active assistance so Gemini can see what the user asks about. Simmy excludes its own floating overlay from captures and skips password fields.
4. Network (internetClient):
   - Connects directly from the user's PC over HTTPS/WSS to Google's official Gemini API (generativelanguage.googleapis.com) using the user's own free Gemini API key. Simmy has no developer backend and collects zero telemetry.

How to test Simmy during review:
1. Launch Simmy from the Start Menu.
2. On first run, Simmy prompts for a free Google Gemini API key (available free with no credit card at https://aistudio.google.com/apikey). The key is stored encrypted in Windows Credential Manager (target: Simmy:GEMINI_API_KEY).
3. Press Ctrl+Shift+Space (or click the floating orb) to open the glass pill.
4. Type "/" to test instant built-in commands such as /tile, /focus, /clip, or /health, or type a question / click Voice to test live assistance.
5. Press F12 or Esc twice at any time to verify instant stop.
```

> **Tip:** To speed up manual Store certification, you may optionally include a temporary Gemini API key in the private Partner Center **Notes for certification** field for the reviewer to paste during testing, and revoke it in Google AI Studio once the app is published. Never commit an API key to this repository.

---

## Step 4: View Total Installs & Active Users in Partner Center Analytics

Simmy intentionally sends **zero developer telemetry**. Once Simmy is live on the Microsoft Store, Microsoft Partner Center gives you built-in install and usage metrics automatically:

1. Sign in to **[Microsoft Partner Center](https://partner.microsoft.com/dashboard)** → **Apps and games** → **Simmy**.
2. In the left navigation under **Analyze**, open:
   - **Acquisitions** — view **Total installs (acquisitions)**, daily/monthly download trends, country/region breakdown, and Store listing conversion rates (page views vs. installs).
   - **Usage** — view **Daily Active Users (DAU)**, **Monthly Active Users (MAU)**, total sessions, and average session length.
   - **Health** — monitor crash-free sessions, hangs, and failure reports across Windows 10 and Windows 11 versions.
   - **Reviews** — read and reply to Microsoft Store ratings and reviews.
3. Use the date-range picker (`7d`, `30d`, `90d`, `1y`, or `Lifetime`) at the top of each dashboard, or click **Download** to export raw CSV reports.

> Partner Center analytics typically begin populating **24–48 hours** after your first submission goes live in the Store.
