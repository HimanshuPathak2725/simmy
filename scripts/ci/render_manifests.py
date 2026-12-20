#!/usr/bin/env python3
"""Render Windows package-manager manifests (WinGet 1.28.0 + Scoop) for a Simmy release.

Stdlib only. Validates semantic version, SHA-256 checksums, and MSI GUIDs
(optionally extracting ProductCode and UpgradeCode directly from a built .msi)
before writing rendered manifests so bad inputs fail closed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
GUID_RE = re.compile(r"^\{[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}\}$")
DEFAULT_UPGRADE_CODE = "{8CE23E8A-4ACA-422D-93C7-FC73103F1D20}"
_MSI_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz._"


def read_msi_properties(msi_path: Path) -> dict[str, str]:
    """Extract the MSI Property table from an OLE2/CFBF .msi file using stdlib only."""
    data = msi_path.read_bytes()
    if data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise SystemExit(f"{msi_path} is not a valid CFBF/MSI file")

    sector_shift = struct.unpack_from("<H", data, 30)[0]
    mini_sector_shift = struct.unpack_from("<H", data, 32)[0]
    sec_size = 1 << sector_shift
    mini_sec_size = 1 << mini_sector_shift
    first_dir_sec = struct.unpack_from("<I", data, 48)[0]
    mini_cutoff = struct.unpack_from("<I", data, 56)[0]
    first_minifat_sec = struct.unpack_from("<I", data, 60)[0]
    first_difat_sec = struct.unpack_from("<I", data, 68)[0]

    def read_sec(sec: int) -> bytes:
        off = (sec + 1) * sec_size
        return data[off : off + sec_size]

    difat = list(struct.unpack_from("<109I", data, 76))
    cur = first_difat_sec
    while cur < 0xFFFFFFFA:
        s = read_sec(cur)
        cnt = sec_size // 4 - 1
        difat.extend(struct.unpack_from(f"<{cnt}I", s, 0))
        cur = struct.unpack_from("<I", s, sec_size - 4)[0]

    fat: list[int] = []
    for fsec in difat:
        if fsec >= 0xFFFFFFFA:
            break
        s = read_sec(fsec)
        fat.extend(struct.unpack(f"<{sec_size // 4}I", s))

    def read_chain(start: int, size: int | None = None) -> bytes:
        out = bytearray()
        cur_s = start
        while cur_s < 0xFFFFFFFA:
            out.extend(read_sec(cur_s))
            cur_s = fat[cur_s]
        return bytes(out[:size] if size is not None else out)

    minifat: list[int] = []
    if first_minifat_sec < 0xFFFFFFFA:
        mf_raw = read_chain(first_minifat_sec)
        minifat = list(struct.unpack(f"<{len(mf_raw) // 4}I", mf_raw))

    dir_raw = read_chain(first_dir_sec)
    entries: list[tuple[str, int, int, int]] = []
    for i in range(0, len(dir_raw), 128):
        e = dir_raw[i : i + 128]
        if len(e) < 128:
            break
        name_len = struct.unpack_from("<H", e, 64)[0]
        etype = e[66]
        if etype == 0:
            continue
        raw_name = e[: max(0, name_len - 2)].decode("utf-16-le", errors="replace")
        start_sec = struct.unpack_from("<I", e, 116)[0]
        size = struct.unpack_from("<Q", e, 120)[0] if sec_size == 4096 else struct.unpack_from("<I", e, 120)[0]
        entries.append((raw_name, etype, start_sec, size))

    def decode_name(s: str) -> str:
        out: list[str] = []
        for ch in s:
            c = ord(ch)
            if 0x3800 <= c < 0x4800:
                v = c - 0x3800
                out.append(_MSI_CHARS[v & 63])
                out.append(_MSI_CHARS[v >> 6])
            elif 0x4800 <= c < 0x4840:
                out.append(_MSI_CHARS[c - 0x4800])
            elif c == 0x4840:
                out.append("!")
            else:
                out.append(ch)
        return "".join(out)

    mini_stream = read_chain(entries[0][2], entries[0][3])

    def read_stream(start: int, size: int) -> bytes:
        if size < mini_cutoff:
            out = bytearray()
            cur_s = start
            while cur_s < 0xFFFFFFFA and len(out) < size:
                off = cur_s * mini_sec_size
                out.extend(mini_stream[off : off + mini_sec_size])
                cur_s = minifat[cur_s]
            return bytes(out[:size])
        return read_chain(start, size)

    streams = {decode_name(n): read_stream(st, sz) for n, _, st, sz in entries[1:]}
    pool, sdata = streams["!_StringPool"], streams["!_StringData"]
    strings: dict[int, str] = {0: ""}
    pos, idx, i = 0, 1, 4
    while i + 4 <= len(pool):
        slen, refcnt = struct.unpack_from("<HH", pool, i)
        i += 4
        if slen == 0 and refcnt != 0:
            slen = struct.unpack_from("<I", pool, i)[0]
            i += 4
        if slen > 0:
            strings[idx] = sdata[pos : pos + slen].decode("utf-8", errors="replace")
            pos += slen
        idx += 1

    prop = streams["!Property"]
    nrows = len(prop) // 4
    keys = struct.unpack_from(f"<{nrows}H", prop, 0)
    vals = struct.unpack_from(f"<{nrows}H", prop, nrows * 2)
    return {strings.get(k, str(k)): strings.get(v, str(v)) for k, v in zip(keys, vals)}


def validate_inputs(
    version: str,
    msi_sha256: str,
    zip_sha256: str,
    release_date: str,
    product_code: str,
    upgrade_code: str,
) -> tuple[str, str, str, str, str, str]:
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
    p_code = product_code.strip().upper()
    if not GUID_RE.fullmatch(p_code):
        raise SystemExit(f"invalid product code {product_code!r}: want {{GUID}}")
    u_code = upgrade_code.strip().upper()
    if not GUID_RE.fullmatch(u_code):
        raise SystemExit(f"invalid upgrade code {upgrade_code!r}: want {{GUID}}")
    return v, m_sha, z_sha, d, p_code, u_code


def render_winget(
    template_dir: Path,
    out_dir: Path,
    version: str,
    msi_sha256: str,
    release_date: str,
    product_code: str,
    upgrade_code: str,
) -> list[Path]:
    written: list[Path] = []
    out_dir.mkdir(parents=True, exist_ok=True)
    replacements = {
        "__VERSION__": version,
        "__MSI_SHA256__": msi_sha256.upper(),
        "__RELEASE_DATE__": release_date,
        "__PRODUCT_CODE__": product_code,
        "__UPGRADE_CODE__": upgrade_code,
    }
    for src in sorted(template_dir.glob("*.yaml")):
        text = src.read_text(encoding="utf-8")
        for token, val in replacements.items():
            text = text.replace(token, val)
        for leftover in replacements:
            if leftover in text:
                raise SystemExit(f"unreplaced placeholder {leftover} in {src.name}")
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
    ap.add_argument("--msi-path", type=Path, help="Optional .msi file to extract ProductCode and UpgradeCode from")
    ap.add_argument("--product-code", default="", help="MSI ProductCode GUID (extracted from --msi-path if omitted)")
    ap.add_argument("--upgrade-code", default="", help="MSI UpgradeCode GUID")
    ap.add_argument("--release-date", default=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"))
    ap.add_argument("--update-bucket", action="store_true", help="Also update bucket/simmy.json in place")
    args = ap.parse_args(argv)

    product_code = args.product_code
    upgrade_code = args.upgrade_code or DEFAULT_UPGRADE_CODE
    if args.msi_path:
        props = read_msi_properties(args.msi_path)
        product_code = product_code or props.get("ProductCode", "")
        upgrade_code = args.upgrade_code or props.get("UpgradeCode", DEFAULT_UPGRADE_CODE)

    v, m_sha, z_sha, d, p_code, u_code = validate_inputs(
        args.version, args.msi_sha256, args.zip_sha256, args.release_date, product_code, upgrade_code
    )
    winget_dir = args.out_dir / "winget" / "h" / "HimanshuPathak2725" / "Simmy" / v
    render_winget(ROOT / "packaging" / "winget", winget_dir, v, m_sha, d, p_code, u_code)

    scoop_text = render_scoop(ROOT / "bucket" / "simmy.json", v, z_sha)
    scoop_out = args.out_dir / "simmy.json"
    scoop_out.parent.mkdir(parents=True, exist_ok=True)
    scoop_out.write_text(scoop_text, encoding="utf-8")

    if args.update_bucket:
        (ROOT / "bucket" / "simmy.json").write_text(scoop_text, encoding="utf-8")

    print(f"Rendered WinGet 1.28.0 + Scoop manifests for Simmy {v} into {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
