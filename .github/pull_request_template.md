## Summary

<!-- Describe what this PR changes and why. -->

## Related Issue

<!-- Link the issue it addresses, e.g. Closes #123 -->

## Testing Performed

- [ ] **Linux / WSL2:** `make ci` passes (`ruff`, protocol schema, `pytest`, `gitleaks`, `pip-audit`, workflows, leak scan)
- [ ] **Windows:** offline verification passes:
  - `pytest`
  - `python -m bench.win_eval --mode offline`
  - `python -I -B scripts/ci/windows_smoke.py` (or `--allow-non-windows` on Linux/macOS)
- [ ] New or updated tests run 100% offline (fake provider, synthetic frames, no network, no real desktop input)

## UI Screenshots (if applicable)

<!-- Attach before/after screenshots or short clips for WebView2 / Glass UI / overlay changes. -->

## Safety & Policy Checklist

- [ ] **Strictly Gemini Free Tier (₹0):** default runtime stays on `generativelanguage.googleapis.com`; no paid APIs, third-party proxies, or remote telemetry.
- [ ] **Zero unsigned binaries & zero local AI bloat:** no unsigned `.exe`/`.dll`/`.pyd` in Windows payloads and no local AI weights/runtimes (`onnxruntime`, `faster-whisper`, `torch`, `numpy`, Pillow).
- [ ] **Exact pins:** no new dependencies, or every new dependency is pinned to an exact version (`name==version`) with rationale in this PR.
- [ ] **Safety invariants hold:** dry-run by default in CLI, `Esc ×2` emergency stop works, `IsPassword` fields are never read, destructive actions still confirm, and loopback servers bind only to `127.0.0.1`.
- [ ] **Zero secrets:** no API keys, personal emails, or local machine paths in code, tests, fixtures, or screenshots.
- [ ] **Docs updated** for any user-visible or contributor-visible behavior change.
