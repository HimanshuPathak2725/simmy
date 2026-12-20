# Contributing to Simmy

Thanks for helping! A few strict rules keep Simmy lightweight, safe, and free to run on everyday Windows 11 laptops.

## Setup

```bash
uv venv --python ">=3.11" .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/python -m pytest
```

### Windows Development

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup-simmy-windows.ps1
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest
```

Keep Win32 `ctypes` calls behind `sys.platform == "win32"` guards so cross-platform unit tests run cleanly on both Windows and Linux.

## The Merge Gate (`make ci`)

CI enforces the same checks on every pull request and push to `main`:

| Check | Target | What it verifies |
| --- | --- | --- |
| Lint | `make ci-lint` | `ruff check`, `ruff format --check`, and `mypy` report |
| Schema | `make ci-schema` | `protocol/simmy-protocol.v1.json` validity and brain wire frames |
| Python tests | `make ci-python` | Full offline `pytest` suite on Ubuntu & Windows |
| Windows packaging | `windows-package` job | Builds MSI + Portable ZIP with pinned PSF-signed Python and smoke-tests CLI |
| Security | `make ci-security` | `gitleaks`, `pip-audit` on every exact pin, `actionlint` + `zizmor` + workflow policy, leak scan |

## Engineering Rules

1. **Tests stay offline.** No network, no real input injection. Use `providers/fake.py`, `decide/fake.py`, `httpx.MockTransport`, and synthetic frames.
2. **Gemini Free Tier & zero local AI bloat.** Never bundle local neural weights or heavy runtimes (`onnxruntime`, `faster-whisper`, `torch`, `numpy`).
3. **100% signed Windows runtime.** Never add unsigned `.exe` binaries to the Windows release payload.
4. **No remote telemetry or analytics.** Local JSONL logs in `runs/` only.
5. **Pin exact versions.** Every runtime/dev dependency in `pyproject.toml` must use `name==version`.
6. **No secrets in code, tests, fixtures, or git history.**
7. **Workflow security policy:** No `pull_request_target`, every action pinned by full commit SHA, read-only top-level permissions, `timeout-minutes` on every job, no `continue-on-error`.
