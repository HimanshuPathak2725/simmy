## Summary

<!-- Briefly explain what this PR changes and why. -->

## Related Issue

<!-- Replace <issue-number> with the real issue number (e.g. Closes #7) so it closes automatically on merge. -->
Closes #<issue-number>

## Testing Performed

Check what you ran (see [CONTRIBUTING.md](CONTRIBUTING.md) for setup):

- [ ] Offline test suite passes (`pytest` — works on Windows, macOS, and Linux with no API key)
- [ ] Code formatting & lint checks pass (`make ci` on Linux/macOS/WSL2, or `ruff` / `scripts/ci/gate.py` on Windows)
- [ ] Any new tests stay 100% offline (no live network calls, no API keys, no real desktop clicks)
- [ ] Docs-only or website-only change (verified visually / links checked)

## Screenshots or Screen Recording (if UI / website changed)

<!-- Attach before/after screenshots or a short clip if this changes the app UI or website. -->

## Quick Checklist

- [ ] Stays on Google Gemini's free tier (no paid APIs, local AI model bloat, or hidden telemetry)
- [ ] Keeps safety controls intact (`F12` / `Esc` twice instant stop, password fields skipped, Recycle Bin only)
- [ ] No API keys, personal emails, or local machine paths committed
- [ ] Any new dependencies in `pyproject.toml` are pinned to exact versions (`name==version`)
- [ ] Updated docs if user-facing or contributor-facing behavior changed
