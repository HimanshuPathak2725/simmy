# Contributing to Simmy

Welcome, and thanks for contributing! Simmy is built to stay ultra-lightweight (~12.8 MB MSI), 100% Smart-App-Control-signed, privacy-first, and strictly ₹0 on Google Gemini Free Tier for everyday Windows 11 laptops.

Please review our [Code of Conduct](CODE_OF_CONDUCT.md) and [Architecture Guide](docs/ARCHITECTURE.md) before getting started.

---

## Development Setup (Linux, macOS & Windows)

Always install the **`[dev,server,mcp]`** extras so the full cross-platform test suite (including Protocol v1 server, ASGI fallback, and MCP tests) passes out of the box:

### Linux / macOS / WSL2

```bash
uv venv --python ">=3.11" .venv
uv pip install --python .venv/bin/python -e ".[dev,server,mcp]"
.venv/bin/python -m pytest
```

*(Without `uv`: `python3 -m venv .venv && .venv/bin/pip install -e ".[dev,server,mcp]"`.)*

### Native Windows (PowerShell)

```powershell
# 1. Clone the repository
git clone https://github.com/HimanshuPathak2725/simmy.git
cd simmy

# 2. Create .venv with contributor extras ([dev,server,mcp]), verify Python 3.11+, check zero local AI bloat, and run `simmy doctor`
powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1 -Dev

# 3. Launch Simmy from source
powershell -ExecutionPolicy Bypass -File .\scripts\launch-simmy.ps1

# 4. Run the offline test suite (no API key needed)
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider --tb=short -ra
```

Keep all Win32 `ctypes` / COM calls behind `sys.platform == "win32"` guards and use fixed-width ctypes (`c_int32`, `c_uint32`, `c_int64`, `c_void_p`, never `_pack_ = 1` or `c_long`) so ABI, mock-COM, and logic tests pass identically on Linux, macOS, and Windows.

---

## Staging `WebView2Loader.dll` for Source Runs on Windows

The per-user MSI and Portable ZIP bundle Microsoft-signed `WebView2Loader.dll` automatically. When running Simmy directly from a git checkout (`.\scripts\launch-simmy.ps1`), `simmy.win_webview2.find_webview2_loader()` searches in this exact order:

1. Explicit `install_root\brain\webview2\WebView2Loader.dll` (when provided programmatically)
2. `<python_exe>\..\..\webview2\WebView2Loader.dll` and `<python_exe>\..\..\..\brain\webview2\WebView2Loader.dll` (installed MSI / portable ZIP layout)
3. `<repo_root>\packaging\windows\out\stage\brain\webview2\WebView2Loader.dll` *(recommended dev staging path)*
4. `<repo_root>\brain\webview2\WebView2Loader.dll` *(repo-local drop-in path)*
5. `%LOCALAPPDATA%\Programs\Simmy\brain\webview2\WebView2Loader.dll` *(existing per-user MSI install, if present)*

To download and SHA-256-verify the pinned Microsoft-signed `WebView2Loader.dll` (defined in `packaging/windows/webview2-loader.json`) into location #3:

```powershell
# Run setup first for .venv, then stage the signed runtime & WebView2Loader.dll
powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1
pwsh packaging\windows\stage-simmy.ps1
```

If `WebView2Loader.dll` or the Evergreen WebView2 Runtime is absent, Simmy degrades gracefully to its native **`Win32PillFallback`** UI (or you can explicitly opt into legacy `--edge-fallback` with `[server]` installed).

---

## Pre-PR Verification Checks

### Linux / WSL2 / macOS (`make ci`)

`make ci` is designed for POSIX shells (Linux, WSL2, macOS) and mirrors GitHub Actions CI:

```bash
make fmt        # Format Python with ruff and apply safe lint fixes
make ci         # Full merge gate: lint, schema, tests + coverage, security
```

| Check | Target | What it verifies |
| --- | --- | --- |
| Lint | `make ci-lint` | `ruff check`, `ruff format --check`, and `mypy` report |
| Schema | `make ci-schema` | `protocol/simmy-protocol.v1.json` validity and brain wire frames |
| Python tests | `make ci-python` | Full offline `pytest` suite with line coverage |
| Security | `make ci-security` | `gitleaks`, `pip-audit` on every exact pin, `actionlint` + `zizmor` + workflow policy, `gate.py leaks` |

### Native Windows (PowerShell)

Because `Makefile` targets invoke POSIX tooling, run these native PowerShell checks before opening a PR on Windows:

```powershell
# 1. Full offline unit & regression test suite
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider --tb=short -ra

# 2. 30-task deterministic external-ground-truth benchmark (0 API keys)
.\.venv\Scripts\python.exe -m bench.win_eval --mode offline

# 3. 10-probe live Windows OS/COM smoke suite
.\.venv\Scripts\python.exe -I -B scripts\ci\windows_smoke.py

# 4. Stdlib-only CI policy gates (exact dependency pins, leak scan, workflow rules)
.\.venv\Scripts\python.exe scripts\ci\gate.py pins
.\.venv\Scripts\python.exe scripts\ci\gate.py leaks
.\.venv\Scripts\python.exe scripts\ci\gate.py workflows

# 5. Stage the 100% signed Windows runtime (runs Smart App Control Authenticode gate)
pwsh packaging\windows\stage-simmy.ps1

# 6. Optional: verify the isolated staged portable runtime against all 10 live OS/COM probes
.\packaging\windows\out\stage\brain\python\python.exe -I -B scripts\ci\windows_smoke.py --stage-dir packaging\windows\out\stage --require-isolated
```

---

## Claiming an Issue (`/claim` & `/unclaim`)

You don't need to wait for a maintainer to assign an issue before getting started:

- **Self-assign:** Comment `/claim` on its own line on any open, unassigned issue. Assignments are **first-come, first-served**, and each contributor can hold up to **5 open issues** at a time.
- **Release an issue:** If your plans change, comment `/unclaim` (or `/unassign` / `/release`) so another contributor can pick it up.
- **Keep claims moving:** Claimed issues with no linked PR or update for **7 days** receive a friendly check-in, and after **14 days** of inactivity are automatically unassigned (unless labeled `keep-claimed`).
- **Link your PR:** Add `Closes #<issue-number>` in your PR description so the issue closes automatically when merged.
- **Commands help:** Comment `/help` on any issue or PR to see the command list.

Browse open unassigned tasks: **[All unclaimed issues](https://github.com/HimanshuPathak2725/simmy/issues?q=is%3Aissue+is%3Aopen+no%3Aassignee)** · **[WoC 2027 starter issues](https://github.com/HimanshuPathak2725/simmy/issues?q=is%3Aissue+is%3Aopen+label%3Awoc-2027+no%3Aassignee)**.

---

## First Contribution Path

New to Simmy? Browse open **[`good first issue`](https://github.com/HimanshuPathak2725/simmy/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)** items or pick a well-scoped starter area:

- **Instant `<20 ms` 0-token `/slash` commands (`src/simmy/slash_commands.py`):** Add deterministic, zero-LLM desktop commands alongside `/tile`, `/focus`, `/media`, `/health`, `/clip`, `/timer`, `/darkmode`, `/dnd`, `/undo`, and `/skills` (with unit tests in `tests/test_wave3_skills_vfs_slash.py`).
- **Deterministic benchmark tasks (`bench/win_eval.py`):** Expand external-ground-truth coverage for UIA matching, safety refusals, Win32 ABI contracts, audio/VAD behavior, or zero-token commands (verified via `python -m bench.win_eval --mode offline` and `tests/test_win_eval.py`).
- **Zero-Pillow diagram & chart layouts (`src/simmy/diagram_paste.py`):** Improve layout heuristics, chart series styles, or Excalidraw / draw.io / PNG export fidelity using pure Python + `win_wic.RawImage` (tested in `tests/test_wave3_docs_and_diagrams.py`).
- **Liquid-Glass UI & accessibility polish (`src/simmy/ui/simmy_glass.html`):** Refine keyboard navigation, ARIA labels, high-DPI scaling, or dark/light frosted Acrylic aesthetics.
- **Documentation & developer experience:** Clarify guides in `docs/ARCHITECTURE.md`, `README.md`, or troubleshooting notes for Windows 11 edge cases.

Check [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the complete subsystem module map and state directory layout before diving in.

---

## Engineering Rules

1. **Tests stay offline.** No live network calls, no real desktop input injection, and no API keys required. Use `providers/fake.py`, `decide/fake.py`, `live/fake.py`, `httpx.MockTransport`, mock COM vtables, and synthetic frames.
2. **Gemini Free Tier & zero local AI bloat.** Never bundle local neural weights or heavy native runtimes (`onnxruntime`, `faster-whisper`, `ctranslate2`, `torch`, `numpy`, or `Pillow`).
3. **100% signed Windows runtime.** Never add unsigned `.exe`, `.dll`, or `.pyd` binaries to the Windows release payload — every staged binary must pass Authenticode validation signed by the Python Software Foundation or Microsoft Corporation.
4. **No remote telemetry or analytics.** Local logs stay strictly on the user's machine (`%LOCALAPPDATA%\Simmy\logs\` / `runs/`).
5. **Pin exact versions.** Every runtime, build, and optional dependency in `pyproject.toml` must use `name==version` (enforced by `scripts/ci/gate.py pins` and audited with `pip-audit`).
6. **Zero secrets or personal paths.** Never commit API keys, personal email addresses, or local home-directory paths (enforced by `gitleaks` and `scripts/ci/gate.py leaks`).
7. **Workflow security policy:** No `pull_request_target`, every GitHub Action pinned by full 40-character commit SHA, read-only top-level permissions, `timeout-minutes` on every job, and no `continue-on-error`.
