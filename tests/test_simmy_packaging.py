"""Offline verification of Simmy's standalone Windows installers, packaging,
manifests, and GitHub Pages download site."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_pyproject_is_standalone_simmy_with_no_local_ai_or_macos_deps():
    raw = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    data = tomllib.loads(raw)
    proj = data["project"]
    assert proj["name"] == "simmy"
    assert "simmy" in proj["scripts"]
    assert "openskydive" not in proj["scripts"]

    raw_lower = raw.lower()
    assert "pillow" not in raw_lower, "pillow must not appear anywhere in pyproject.toml"
    assert "msgpack" not in raw_lower, "msgpack must not appear anywhere in pyproject.toml"

    core_deps = list(proj.get("dependencies", []))
    core_names = {re.split(r"[=<>!~;\[\s]", dep, maxsplit=1)[0].lower().replace("_", "-") for dep in core_deps}
    for forbidden_core in ("mcp", "cryptography", "cffi", "pydantic-core", "rpds-py"):
        assert forbidden_core not in core_names, (
            f"optional/native dep must not be in core dependencies: {forbidden_core}"
        )

    extras = proj.get("optional-dependencies", {})
    assert "server" in extras
    assert "mcp" in extras

    all_deps = list(core_deps)
    for extra in extras.values():
        all_deps.extend(extra)
    joined = "\n".join(all_deps).lower()
    for forbidden in (
        "pyobjc",
        "onnxruntime",
        "onnx-asr",
        "faster-whisper",
        "ctranslate2",
        "numpy",
        "torch",
        "pillow",
        "msgpack",
    ):
        assert forbidden not in joined, f"forbidden dependency in pyproject.toml: {forbidden}"


def test_stage_simmy_ps1_enforces_sac_authenticode_gate_and_blocks_native_bloat():
    text = (ROOT / "packaging" / "windows" / "stage-simmy.ps1").read_text(encoding="utf-8")
    assert text.isascii(), "stage-simmy.ps1 must stay pure ASCII for Windows PowerShell 5.1 compatibility"
    # Strips optional websockets C accelerator so pure-Python fallback is used.
    assert "websockets" in text and "speedups*.pyd" in text
    # Blocks Pillow alongside local AI runtimes.
    assert "'PIL'" in text and "'pillow'" in text
    # Enforces zero .pyd/.dll in site-packages and Authenticode signatures on all *.exe, *.dll, *.pyd.
    assert "*.exe" in text and "*.dll" in text and "*.pyd" in text
    assert "Get-AuthenticodeSignature" in text
    assert "Python Software Foundation" in text
    assert "Microsoft Corporation" in text
    assert "SignerCertificate.Subject" in text
    assert r"'(?i)(?:^|,\s*)O=(?:Python Software Foundation|Microsoft Corporation)(?:,|$)'" in text
    assert 'Status -ne "Valid"' in text or 'Status -eq "Valid"' in text
    # Smoke-tests pure-Python websockets.frames after stripping speedups*.pyd and uses -LiteralPath consistently.
    assert "import simmy, simmy.win_host, simmy.cli, websockets.frames" in text
    assert "Get-ChildItem -Path " not in text
    assert "Test-Path -Path " not in text


def test_python_embed_pin_is_valid_psf_https_with_sha256():
    spec = json.loads((ROOT / "packaging" / "windows" / "python-embed.json").read_text(encoding="utf-8"))
    assert spec["url"].startswith("https://www.python.org/ftp/python/")
    assert spec["url"].endswith("-embed-amd64.zip")
    assert re.fullmatch(r"[0-9a-f]{64}", spec["sha256"])
    assert "Python Software Foundation" in spec["signer"]


def test_wix_manifest_is_per_user_psf_signed_and_preserves_upgrade_code():
    wxs = (ROOT / "packaging" / "windows" / "Simmy.wxs").read_text(encoding="utf-8")
    assert 'Scope="perUser"' in wxs
    assert 'UpgradeCode="8CE23E8A-4ACA-422D-93C7-FC73103F1D20"' in wxs
    assert 'Target="[INSTALLFOLDER]brain\\python\\pythonw.exe"' in wxs
    assert 'Arguments="-I -B -m simmy.win_host"' in wxs
    assert "openskydive" not in wxs.lower()


def test_install_ps1_verifies_sha256_and_executes_only_at_end():
    text = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert text.isascii(), "install.ps1 must stay pure ASCII for Windows PowerShell 5.1 compatibility"
    code_lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert code_lines[-1] == "Install-Simmy"
    assert "SHA256SUMS.txt" in text
    assert "Get-FileHash -Algorithm SHA256" in text
    assert "HimanshuPathak2725/simmy" in text
    assert "simmy.win_host" in text
    assert "openskydive" not in text.lower()


def test_uninstall_ps1_cleans_up_without_touching_data_by_default():
    text = (ROOT / "uninstall.ps1").read_text(encoding="utf-8")
    code_lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert code_lines[-1] == "Uninstall-Simmy"
    assert "SIMMY_PURGE_DATA" in text
    assert "/delete:LegacyGeneric:target=Simmy:GEMINI_API_KEY" in text
    assert "/delete:Simmy:GEMINI_API_KEY" in text
    assert "openskydive" not in text.lower()


def test_scoop_manifest_is_valid_json_and_targets_simmy_releases():
    data = json.loads((ROOT / "bucket" / "simmy.json").read_text(encoding="utf-8"))
    assert data["license"] == "MIT"
    assert data["homepage"] == "https://himanshupathak2725.github.io/simmy/"
    assert "HimanshuPathak2725/simmy" in data["architecture"]["64bit"]["url"]
    assert data["bin"] == "bin\\simmy.cmd"
    assert data["shortcuts"][0][0] == "brain\\python\\pythonw.exe"
    assert "-m simmy.win_host" in data["shortcuts"][0][2]


def test_download_website_has_direct_links_and_one_command_installer():
    html = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    assert "irm https://raw.githubusercontent.com/HimanshuPathak2725/simmy/main/install.ps1 | iex" in html
    assert "https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64.msi" in html
    assert "https://github.com/HimanshuPathak2725/simmy/releases/latest/download/Simmy-x64-portable.zip" in html
    assert "https://github.com/HimanshuPathak2725/simmy/releases/latest/download/SHA256SUMS.txt" in html
    assert 'name="twitter:card" content="summary_large_image"' in html
    assert (ROOT / "site" / "og-card.png").is_file()
    assert "openskydive" not in html.lower()
