#!/usr/bin/env python3
"""Render Windows package-manager manifests (WinGet + Scoop) for a Simmy release.

Stdlib only. Validates semantic version and 64-hex SHA-256 checksums before
writing rendered manifests so bad inputs fail closed.

Usage:
    python3 scripts/ci/render_manifests.py \
        --version 0.2.0 \
        --msi-sha256 <64-hex> \
        --zip-sha256 <64-hex> \
        --out-dir assets/manifests \
        [--release-date 2026-12-20] \
        [--update-bucket]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def validate_inputs(version: str, msi_sha256: str, zip_sha256: str, release_date: str) -> tuple[str, str, str, str]:
    v = version.strip()
    if not SEMVER_RE.fullmatch(v):
        raise SystemExit(f"invalid version {version!r}: want MAJOR.MINOR.PATCH without leading 'v'")
    m_sha = msi_sha256.strip().lower()
    if not SHA256_RE.fullmatch(m_sha):
        raise SystemExit(f"invalid msi sha256 {msi_sha256!r}: want 64 hex chars")
    z_sha = zip_sha256.strip().lower()
    if not SHA256_RE.fullmatch(z_sha):
        raise SystemExit(f"invalid zip sha256 {zip_sha256!r}: want 64 hex chars")
    d = release_date.strip()
    if not DATE_RE.fullmatch(d):
        raise SystemExit(f"invalid release date {release_date!r}: want YYYY-MM-DD")
    return v, m_sha, z_sha, d


def render_winget(template_dir: Path, out_dir: Path, version: str, msi_sha256: str, release_date: str) -> list[Path]:
    written: list[Path] = []
    out_dir.mkdir(parents=True, exist_ok=True)
    replacements = {
        "__VERSION__": version,
        "__MSI_SHA256__": msi_sha256.upper(),
        "__RELEASE_DATE__": release_date,
    }
    for src in sorted(template_dir.glob("*.yaml")):
        text = src.read_text(encoding="utf-8")
        for token, val in replacements.items():
            text = text.replace(token, val)
        if "__VERSION__" in text or "__MSI_SHA256__" in text or "__RELEASE_DATE__" in text:
            raise SystemExit(f"unreplaced placeholder in {src.name}")
        dst = out_dir / src.name
        dst.write_text(text, encoding="utf-8")
        written.append(dst)
    if not written:
        raise SystemExit(f"no winget templates found in {template_dir}")
    return written


def render_scoop(bucket_file: Path, version: str, zip_sha256: str) -> str:
    data = json.loads(bucket_file.read_text(encoding="utf-8"))
    data["version"] = version
    data["architecture"]["64bit"]["url"] = (
        f"https://github.com/HimanshuPathak2725/simmy/releases/download/v{version}/Simmy-{version}-x64-portable.zip"
    )
    data["architecture"]["64bit"]["hash"] = zip_sha256.lower()
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--version", required=True, help="Release version MAJOR.MINOR.PATCH")
    ap.add_argument("--msi-sha256", required=True, help="SHA-256 of Simmy-<version>-x64.msi")
    ap.add_argument("--zip-sha256", required=True, help="SHA-256 of Simmy-<version>-x64-portable.zip")
    ap.add_argument("--out-dir", type=Path, required=True, help="Output folder for rendered manifests")
    ap.add_argument("--release-date", default=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"))
    ap.add_argument("--update-bucket", action="store_true", help="Also update bucket/simmy.json in place")
    args = ap.parse_args(argv)

    v, m_sha, z_sha, d = validate_inputs(args.version, args.msi_sha256, args.zip_sha256, args.release_date)
    winget_dir = args.out_dir / "winget" / "HimanshuPathak2725" / "Simmy" / v
    render_winget(ROOT / "packaging" / "winget", winget_dir, v, m_sha, d)

    scoop_text = render_scoop(ROOT / "bucket" / "simmy.json", v, z_sha)
    scoop_out = args.out_dir / "simmy.json"
    scoop_out.parent.mkdir(parents=True, exist_ok=True)
    scoop_out.write_text(scoop_text, encoding="utf-8")

    if args.update_bucket:
        (ROOT / "bucket" / "simmy.json").write_text(scoop_text, encoding="utf-8")

    print(f"Rendered WinGet + Scoop manifests for Simmy {v} into {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
