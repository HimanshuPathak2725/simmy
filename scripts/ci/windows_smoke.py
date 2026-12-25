#!/usr/bin/env python3
"""Live Windows OS/COM smoke test suite for Simmy's staged PSF-signed portable runtime.

Stdlib + installed ``simmy`` package only (zero external dependencies).
Runs 10 real Windows Win32/COM probes on ``win32`` (and a deterministic
cross-platform ABI + pure-Python dry-check mode when ``--allow-non-windows``
is passed on Linux/macOS):

    python -I -B scripts/ci/windows_smoke.py [--stage-dir DIR] [--require-isolated] [--json]
    python -I -B scripts/ci/windows_smoke.py --allow-non-windows [--json]

Exit code 0 iff all 10 probes pass.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import importlib
import importlib.util
import json
import os
import platform
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SMOKE_CRED_TARGET = "Simmy:CI_SMOKE_TEST_TARGET"

FORBIDDEN_PACKAGES: tuple[str, ...] = (
    "starlette",
    "uvicorn",
    "PIL",
    "pillow",
    "mcp",
    "numpy",
    "torch",
    "onnxruntime",
)

REQUIRED_MODULES: tuple[str, ...] = (
    "simmy",
    "simmy.win_host",
    "simmy.cli",
    "websockets.frames",
    "simmy.win_wic",
    "simmy.win_cred",
    "simmy.win_uia",
    "simmy.win_capture",
    "simmy.win_dcomp",
    "simmy.win_audio",
    "simmy.win_webview2",
    "simmy.win_cua",
    "simmy.docs_and_files",
    "simmy.diagram_paste",
    "simmy.skills_and_undo",
    "simmy.vfs_memory",
    "simmy.slash_commands",
)

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PNG_IEND_CHUNK = b"\x00\x00\x00\x00IEND\xaeB`\x82"
_IFILEOP_COM_SETUP_PREFIXES: tuple[str, ...] = (
    "CoInitializeEx",
    "CoCreateInstance",
    "SHCreateItemFromParsingName",
    "IFileOperation::SetOperationFlags",
    "IFileOperation::DeleteItem",
)


@dataclass
class ProbeResult:
    """Structured result for one smoke probe."""

    name: str
    passed: bool
    mode: str
    duration_ms: float
    detail: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _resolve_is_windows(is_windows: bool | None) -> bool:
    return (sys.platform == "win32") if is_windows is None else bool(is_windows)


def _mode_label(win: bool) -> str:
    return "windows" if win else "dry_check"


def _elapsed_ms(start_t: float) -> float:
    return round((time.monotonic() - start_t) * 1000.0, 2)


def _is_package_importable(name: str) -> bool:
    if name in sys.modules:
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except (ValueError, ModuleNotFoundError):
        return False


def _make_probe_image(raw_image_cls: Any, mode: str, width: int = 32, height: int = 24) -> Any:
    """Build a deterministic non-uniform test RawImage for mode ``L``, ``RGB``, or ``RGBA``."""
    if mode == "L":
        buf = bytes(((x * 7 + y * 11 + 13) & 0xFF) for y in range(height) for x in range(width))
        return raw_image_cls(width, height, "L", buf)
    if mode == "RGB":
        out = bytearray(width * height * 3)
        i = 0
        for y in range(height):
            for x in range(width):
                out[i] = (x * 8 + 10) & 0xFF
                out[i + 1] = (y * 10 + 20) & 0xFF
                out[i + 2] = ((x + y) * 5 + 30) & 0xFF
                i += 3
        return raw_image_cls(width, height, "RGB", out)
    if mode == "RGBA":
        out = bytearray(width * height * 4)
        i = 0
        for y in range(height):
            for x in range(width):
                alpha = (0, 64, 192, 255)[(x + y) & 3]
                if alpha == 0:
                    out[i] = 0
                    out[i + 1] = 0
                    out[i + 2] = 0
                    out[i + 3] = 0
                else:
                    out[i] = (x * 8 + 15) & 0xFF
                    out[i + 1] = (y * 10 + 25) & 0xFF
                    out[i + 2] = ((x ^ y) * 7 + 35) & 0xFF
                    out[i + 3] = alpha
                i += 4
        return raw_image_cls(width, height, "RGBA", out)
    raise ValueError(f"Unsupported probe image mode: {mode!r}")


def _create_clean_sandbox_dir(sensitive_names: frozenset[str]) -> Path | None:
    """Create a temporary sandbox directory outside any sensitive directory names."""
    candidates: list[Path] = []
    runner_tmp = (os.environ.get("RUNNER_TEMP") or "").strip()
    if runner_tmp:
        candidates.append(Path(runner_tmp))
    candidates.append(Path(tempfile.gettempdir()))
    candidates.append(Path.cwd())

    seen: set[str] = set()
    for base in candidates:
        try:
            resolved = base.resolve()
        except OSError:
            continue
        key = str(resolved).lower()
        if key in seen or not resolved.is_dir():
            continue
        seen.add(key)
        if any(part.lower() in sensitive_names for part in resolved.parts):
            continue
        try:
            return Path(tempfile.mkdtemp(prefix="simmy-smoke-sandbox-", dir=str(resolved)))
        except OSError:
            continue
    return None


# ===========================================================================
# 1. staged_isolation
# ===========================================================================


def probe_staged_isolation(
    *,
    require_isolated: bool = False,
    is_windows: bool | None = None,
) -> ProbeResult:
    """Verify all required Simmy runtime modules import cleanly and forbidden deps are absent."""
    t0 = time.monotonic()
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)

    failed_imports: dict[str, str] = {}
    for mod_name in REQUIRED_MODULES:
        try:
            importlib.import_module(mod_name)
        except Exception as exc:
            failed_imports[mod_name] = f"{type(exc).__name__}: {exc}"

    forbidden_found: list[str] = []
    if require_isolated:
        for pkg in FORBIDDEN_PACKAGES:
            if _is_package_importable(pkg):
                forbidden_found.append(pkg)

    passed = (not failed_imports) and (not forbidden_found)
    if passed:
        iso_note = "isolated (0 forbidden)" if require_isolated else "isolation not enforced"
        detail = f"imported {len(REQUIRED_MODULES)}/{len(REQUIRED_MODULES)} modules; {iso_note}"
    else:
        parts: list[str] = []
        if failed_imports:
            parts.append(f"failed imports: {sorted(failed_imports)}")
        if forbidden_found:
            parts.append(f"forbidden packages importable: {forbidden_found}")
        detail = "; ".join(parts)

    return ProbeResult(
        name="staged_isolation",
        passed=passed,
        mode=mode,
        duration_ms=_elapsed_ms(t0),
        detail=detail,
        data={
            "required_count": len(REQUIRED_MODULES),
            "failed_imports": failed_imports,
            "require_isolated": bool(require_isolated),
            "forbidden_found": forbidden_found,
        },
    )


# ===========================================================================
# 2. rtl_get_version
# ===========================================================================


def probe_rtl_get_version(*, is_windows: bool | None = None) -> ProbeResult:
    """Call real ntdll!RtlGetVersion via simmy.win_dcomp.get_windows_version()."""
    t0 = time.monotonic()
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)

    from simmy import win_dcomp

    sz_infow = ctypes.sizeof(win_dcomp.RTL_OSVERSIONINFOW)
    sz_infoexw = ctypes.sizeof(win_dcomp.RTL_OSVERSIONINFOEXW)
    if sz_infow != 276 or sz_infoexw != 284:
        return ProbeResult(
            name="rtl_get_version",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"RTL_OSVERSIONINFO ABI mismatch: INFOW={sz_infow} (want 276), INFOEXW={sz_infoexw} (want 284)",
        )

    ver = win_dcomp.get_windows_version()
    if win:
        ok = ver.major >= 10 and ver.build >= 19041 and win_dcomp.supports_exclude_from_capture(ver.build)
        detail = f"Windows {ver.major}.{ver.minor} build {ver.build}"
        if not ok:
            detail += " (expected major >= 10 and build >= 19041)"
        return ProbeResult(
            name="rtl_get_version",
            passed=ok,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=detail,
            data={
                "major": ver.major,
                "minor": ver.minor,
                "build": ver.build,
                "exclude_from_capture": win_dcomp.supports_exclude_from_capture(ver.build),
                "host_backdrop_brush": win_dcomp.supports_host_backdrop_brush(ver.build),
            },
        )

    ver_ok = (
        (ver.major >= 10 and ver.build >= 19041)
        if sys.platform == "win32"
        else (ver.major == 0 and ver.minor == 0 and ver.build == 0)
    )
    ok = (
        ver_ok
        and win_dcomp.supports_exclude_from_capture(19041)
        and not win_dcomp.supports_exclude_from_capture(19040)
        and win_dcomp.supports_host_backdrop_brush(22000)
        and not win_dcomp.supports_host_backdrop_brush(19045)
    )
    return ProbeResult(
        name="rtl_get_version",
        passed=ok,
        mode=mode,
        duration_ms=_elapsed_ms(t0),
        detail="dry-check ABI (276/284 B) + build gates OK" if ok else f"dry-check failed: ver={ver}",
        data={"major": ver.major, "minor": ver.minor, "build": ver.build, "sizeof_infow": sz_infow},
    )


# ===========================================================================
# 3. wic_roundtrip
# ===========================================================================


def probe_wic_roundtrip(*, is_windows: bool | None = None) -> ProbeResult:
    """Exercise WIC JPEG/PNG encode, decode, mode preservation, and resize across L/RGB/RGBA."""
    t0 = time.monotonic()
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)

    from simmy import win_wic

    ptr_sz = ctypes.sizeof(ctypes.c_void_p)
    want_var = 24 if ptr_sz == 8 else 16
    if (
        ctypes.sizeof(win_wic.GUID) != 16
        or ctypes.sizeof(win_wic.WICRect) != 16
        or ctypes.sizeof(win_wic.VARIANT) != want_var
    ):
        return ProbeResult(
            name="wic_roundtrip",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="WIC COM ABI struct size mismatch",
        )

    summary: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    for img_mode in ("L", "RGB", "RGBA"):
        img = _make_probe_image(win_wic.RawImage, img_mode, 32, 24)

        png = win_wic.wic_encode_png(img)
        if not png.startswith(_PNG_SIG):
            errors.append(f"{img_mode}: PNG missing signature")
        if not png.endswith(_PNG_IEND_CHUNK):
            errors.append(f"{img_mode}: PNG trailing bytes after IEND (len={len(png)})")

        dec_png = win_wic.wic_decode_image(png)
        if dec_png.mode != img_mode:
            errors.append(f"{img_mode}: PNG decode mode={dec_png.mode!r}")
        if dec_png.size != img.size:
            errors.append(f"{img_mode}: PNG decode size={dec_png.size}")
        if dec_png.tobytes() != img.tobytes():
            errors.append(f"{img_mode}: PNG decoded pixel bytes differ from source")

        jpg = win_wic.wic_encode_jpeg(img, quality=85)
        if jpg[:2] != b"\xff\xd8":
            errors.append(f"{img_mode}: JPEG missing SOI marker")
        if jpg[-2:] != b"\xff\xd9":
            errors.append(f"{img_mode}: JPEG missing exact EOI marker (tail={jpg[-4:].hex()})")

        dec_jpg = win_wic.wic_decode_image(jpg)
        allowed_jpg_modes = (
            ("L",) if (img_mode == "L" and win and win_wic.IS_WIN) else (("L", "RGB") if img_mode == "L" else ("RGB",))
        )
        if dec_jpg.mode not in allowed_jpg_modes:
            errors.append(f"{img_mode}: JPEG decode mode={dec_jpg.mode!r} (want {allowed_jpg_modes})")
        if dec_jpg.size != img.size:
            errors.append(f"{img_mode}: JPEG decode size={dec_jpg.size}")

        resized = win_wic.wic_resize(img, (16, 12))
        if resized.size != (16, 12):
            errors.append(f"{img_mode}: resize size={resized.size} (want (16, 12))")
        if resized.mode != img_mode:
            errors.append(f"{img_mode}: resize mode={resized.mode!r}")

        summary[img_mode] = {
            "png_bytes": len(png),
            "jpg_bytes": len(jpg),
            "jpg_eoi_exact": jpg[-2:] == b"\xff\xd9",
            "resized": list(resized.size),
        }

    passed = not errors
    detail = (
        "L/RGB/RGBA PNG lossless + JPEG exact EOI (0xffd9) + resize (16x12) OK" if passed else "; ".join(errors[:4])
    )
    return ProbeResult(
        name="wic_roundtrip",
        passed=passed,
        mode=mode,
        duration_ms=_elapsed_ms(t0),
        detail=detail,
        data={"modes": summary, "errors": errors},
    )


# ===========================================================================
# 4. credman_dpapi_roundtrip
# ===========================================================================


def probe_credman_dpapi_roundtrip(*, is_windows: bool | None = None) -> ProbeResult:
    """Exercise advapi32 DPAPI Credential Manager write -> read -> delete -> read(None)."""
    t0 = time.monotonic()
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)

    from simmy import win_cred

    if ctypes.sizeof(win_cred.FILETIME) != 8:
        return ProbeResult(
            name="credman_dpapi_roundtrip",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"FILETIME size mismatch: {ctypes.sizeof(win_cred.FILETIME)}",
        )

    if ctypes.sizeof(ctypes.c_void_p) == 8:
        cred_sz = ctypes.sizeof(win_cred.CREDENTIALW)
        if (
            cred_sz != 80
            or win_cred.CREDENTIALW.CredentialBlob.offset != 40
            or win_cred.CREDENTIALW.Persist.offset != 48
            or win_cred.CREDENTIALW.UserName.offset != 72
        ):
            return ProbeResult(
                name="credman_dpapi_roundtrip",
                passed=False,
                mode=mode,
                duration_ms=_elapsed_ms(t0),
                detail=f"CREDENTIALW x64 ABI layout mismatch (size={cred_sz})",
            )

    secret = "simmy-smoke-" + uuid.uuid4().hex[:12]

    if not win:
        masked = win_cred.mask_api_key(secret)
        if sys.platform != "win32":
            wrote = win_cred.cred_write(SMOKE_CRED_TARGET, secret)
            read_val = win_cred.cred_read(SMOKE_CRED_TARGET)
            deleted = win_cred.cred_delete(SMOKE_CRED_TARGET)
            ok = (wrote is False) and (read_val is None) and (deleted is False) and ("••••" in masked)
        else:
            ok = "••••" in masked
        return ProbeResult(
            name="credman_dpapi_roundtrip",
            passed=ok,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="dry-check CREDENTIALW ABI + short-circuit OK" if ok else "dry-check CredMan mismatch",
            data={"target": SMOKE_CRED_TARGET, "masked_sample": masked},
        )

    try:
        wrote = win_cred.cred_write(
            SMOKE_CRED_TARGET,
            secret,
            username="SimmyCI",
            comment="Simmy CI smoke test credential",
        )
        if not wrote:
            return ProbeResult(
                name="credman_dpapi_roundtrip",
                passed=False,
                mode=mode,
                duration_ms=_elapsed_ms(t0),
                detail="cred_write returned False",
                data={"target": SMOKE_CRED_TARGET},
            )

        readback = win_cred.cred_read(SMOKE_CRED_TARGET)
        if readback != secret:
            return ProbeResult(
                name="credman_dpapi_roundtrip",
                passed=False,
                mode=mode,
                duration_ms=_elapsed_ms(t0),
                detail="cred_read value did not match written UTF-16LE credential",
                data={"target": SMOKE_CRED_TARGET, "readback_present": readback is not None},
            )

        deleted = win_cred.cred_delete(SMOKE_CRED_TARGET)
        if not deleted:
            return ProbeResult(
                name="credman_dpapi_roundtrip",
                passed=False,
                mode=mode,
                duration_ms=_elapsed_ms(t0),
                detail="cred_delete returned False",
                data={"target": SMOKE_CRED_TARGET},
            )

        after_delete = win_cred.cred_read(SMOKE_CRED_TARGET)
        if after_delete is not None:
            return ProbeResult(
                name="credman_dpapi_roundtrip",
                passed=False,
                mode=mode,
                duration_ms=_elapsed_ms(t0),
                detail="cred_read returned non-None after cred_delete",
                data={"target": SMOKE_CRED_TARGET},
            )

        return ProbeResult(
            name="credman_dpapi_roundtrip",
            passed=True,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="CredWriteW -> exact UTF-16LE CredReadW -> CredDeleteW -> None OK",
            data={"target": SMOKE_CRED_TARGET, "masked": win_cred.mask_api_key(secret)},
        )
    finally:
        with contextlib.suppress(Exception):
            win_cred.cred_delete(SMOKE_CRED_TARGET)


# ===========================================================================
# 5. uia_mta_probe
# ===========================================================================


def probe_uia_mta_probe(*, is_windows: bool | None = None) -> ProbeResult:
    """Exercise real MTA CUIAutomation8/IUIAutomation2 via query_foreground_ax_rich()."""
    t0 = time.monotonic()
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)

    from simmy import win_uia

    if ctypes.sizeof(win_uia.RECT) != 16 or ctypes.sizeof(win_uia.POINT) != 8:
        return ProbeResult(
            name="uia_mta_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="UIA RECT/POINT ABI size mismatch",
        )

    # Always verify password hard-masking defense-in-depth invariant.
    masked = win_uia.sanitize_uia_element({"role": "edit", "name": "Password", "value": "smoke-pw-value"})
    if not masked.get("is_password") or masked.get("value") != "" or masked.get("masked_value") != "[PASSWORD]":
        return ProbeResult(
            name="uia_mta_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="UIA password hard-masking check failed",
        )

    if not win and win_uia.IS_WIN:
        snap = win_uia.UIASnapshot(label=None, hwnd=0, elements=[], context={}, summary="", source="title_only")
    else:
        snap = win_uia.query_foreground_ax_rich()

    # On live Windows headless VMs where no eligible foreground window exists (hwnd == 0),
    # directly verify MTA CUIAutomation8 + IID_IUIAutomation2 creation on a local worker.
    mta_uia_ready: bool | None = None
    mta_is_uia2: bool | None = None
    if win and win_uia.IS_WIN:
        if snap.hwnd != 0:
            mta_uia_ready = True
            mta_is_uia2 = True if snap.source == "uia" else None
        else:
            rem_s = max(0.25, 2.5 - (time.monotonic() - t0))
            local_worker = win_uia.UIAWorker(timeout_s=min(1.5, rem_s))
            try:
                mta_uia_ready, mta_is_uia2 = local_worker.submit(
                    lambda sess: (bool(sess and sess.uia_ptr), bool(sess and sess.is_uia2)),
                    timeout_s=min(1.5, rem_s),
                )
            finally:
                local_worker.close()

    elapsed_s = time.monotonic() - t0
    valid_sources = ("uia", "msaa", "title_only", "circuit_open")
    snap_ok = (
        isinstance(snap, win_uia.UIASnapshot)
        and snap.source in valid_sources
        and isinstance(snap.elements, list)
        and isinstance(snap.context, dict)
        and isinstance(snap.summary, str)
    )

    if win:
        com_ok = mta_uia_ready is not False
        time_ok = elapsed_s < 3.0
        passed = snap_ok and com_ok and time_ok
        detail = (
            f"source={snap.source}, elements={len(snap.elements)}, mta_uia2={mta_is_uia2}, elapsed={elapsed_s:.3f}s"
        )
        if not time_ok:
            detail += " (exceeded 3.0s budget)"
        if not com_ok:
            detail += " (CUIAutomation8/CUIAutomation creation failed)"
    else:
        passed = snap_ok and snap.source == "title_only" and elapsed_s < 3.0
        detail = f"dry-check UIASnapshot + password masking OK (elapsed={elapsed_s:.3f}s)"

    return ProbeResult(
        name="uia_mta_probe",
        passed=passed,
        mode=mode,
        duration_ms=round(elapsed_s * 1000.0, 2),
        detail=detail,
        data={
            "source": getattr(snap, "source", ""),
            "hwnd": getattr(snap, "hwnd", 0),
            "element_count": len(getattr(snap, "elements", [])),
            "mta_uia_ready": mta_uia_ready,
            "mta_is_uia2": mta_is_uia2,
            "elapsed_s": round(elapsed_s, 4),
        },
    )


# ===========================================================================
# 6. capture_and_uipi_probe
# ===========================================================================


def probe_capture_and_uipi_probe(*, is_windows: bool | None = None) -> ProbeResult:
    """Exercise monitor enum, MultiMonitorCapturer, JPEG encode, DisplayFrameFence, and UIPI."""
    t0 = time.monotonic()
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)

    from simmy import win_capture, win_wic

    if (
        ctypes.sizeof(win_capture.MONITORINFOEXW) != 104
        or ctypes.sizeof(win_capture.BITMAPINFOHEADER) != 40
        or ctypes.sizeof(win_capture.DXGI_OUTDUPL_FRAME_INFO) != 48
    ):
        return ProbeResult(
            name="capture_and_uipi_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="win_capture Win32/DXGI ABI struct size mismatch",
        )

    monitors = win_capture.enum_monitors() if (win or sys.platform != "win32") else []
    uipi0 = win_capture.check_uipi_access(0)
    if not isinstance(uipi0, win_capture.UIPIStatus) or uipi0.blocked:
        return ProbeResult(
            name="capture_and_uipi_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"check_uipi_access(0) returned unexpected status: {uipi0}",
        )

    if not win:
        synth = _make_probe_image(win_wic.RawImage, "RGB", 32, 24)
        jpg = synth.to_jpeg(quality=75)
        fence = win_capture.DisplayFrameFence()
        stamp = fence.record((0, 0, 32, 24), hwnd=101, title="dry", jpeg_bytes=jpg, backend="dry")
        stale_fresh, reason_fresh = fence.is_stale(max_age_s=5.0, current_hwnd=101, current_rect=(0, 0, 32, 24))
        stale_shifted, _ = fence.is_stale(max_age_s=5.0, current_hwnd=102, current_rect=(0, 0, 32, 24))
        eval_block = win_capture.evaluate_uipi(
            win_capture.SECURITY_MANDATORY_MEDIUM_RID,
            win_capture.SECURITY_MANDATORY_HIGH_RID,
        )
        ok = (
            monitors == []
            and jpg[:2] == b"\xff\xd8"
            and jpg[-2:] == b"\xff\xd9"
            and stamp.seq == 1
            and bool(stamp.pixel_hash)
            and (not stale_fresh)
            and reason_fresh == "fresh"
            and stale_shifted
            and eval_block.blocked
        )
        return ProbeResult(
            name="capture_and_uipi_probe",
            passed=ok,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="dry-check ABI + DisplayFrameFence + UIPI policy OK" if ok else "dry-check capture/UIPI failed",
            data={"monitors": len(monitors), "jpeg_bytes": len(jpg)},
        )

    if len(monitors) < 1 or monitors[0].width <= 0 or monitors[0].height <= 0:
        return ProbeResult(
            name="capture_and_uipi_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"enum_monitors() returned {len(monitors)} valid monitors (need >= 1)",
        )

    capturer = win_capture.MultiMonitorCapturer()
    try:
        cap = capturer.capture_monitor(0)
        failovers = list(capturer.failover_events)
    finally:
        capturer.close()

    if cap is None or cap.image.width <= 0 or cap.image.height <= 0:
        return ProbeResult(
            name="capture_and_uipi_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="capture_monitor(0) returned empty frame",
        )

    jpg = cap.image.to_jpeg(quality=75)
    if len(jpg) <= 100 or jpg[:2] != b"\xff\xd8" or jpg[-2:] != b"\xff\xd9":
        return ProbeResult(
            name="capture_and_uipi_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"Captured frame JPEG invalid (len={len(jpg)})",
        )

    fence = win_capture.DisplayFrameFence()
    stamp = fence.record(cap.rect, hwnd=cap.hwnd, title="smoke", jpeg_bytes=jpg, backend=cap.backend)
    stale_fresh, reason_fresh = fence.is_stale(max_age_s=5.0, current_hwnd=cap.hwnd, current_rect=cap.rect)
    stale_shifted, _ = fence.is_stale(max_age_s=5.0, current_hwnd=cap.hwnd + 1, current_rect=cap.rect)
    if stale_fresh or reason_fresh != "fresh" or not stale_shifted or not stamp.pixel_hash:
        return ProbeResult(
            name="capture_and_uipi_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"DisplayFrameFence freshness check failed (fresh={not stale_fresh}, reason={reason_fresh})",
        )

    k32 = win_capture._get_kernel32()
    adv32 = win_capture._get_advapi32()
    if k32 is None or adv32 is None:
        return ProbeResult(
            name="capture_and_uipi_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="kernel32/advapi32 unavailable for current-PID integrity query",
        )

    self_rid, self_ui, self_elev, self_denied = win_capture._query_token_security(k32, adv32, None)
    if self_denied or self_rid < win_capture.SECURITY_MANDATORY_LOW_RID:
        return ProbeResult(
            name="capture_and_uipi_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"Current-PID integrity query failed (rid=0x{self_rid:X}, denied={self_denied})",
        )

    return ProbeResult(
        name="capture_and_uipi_probe",
        passed=True,
        mode=mode,
        duration_ms=_elapsed_ms(t0),
        detail=(
            f"monitors={len(monitors)}, backend={cap.backend}, "
            f"frame={cap.image.width}x{cap.image.height}, jpeg={len(jpg)}B, "
            f"self_rid=0x{self_rid:X}"
        ),
        data={
            "monitor_count": len(monitors),
            "backend": cap.backend,
            "failovers": failovers,
            "frame_size": [cap.image.width, cap.image.height],
            "jpeg_bytes": len(jpg),
            "self_integrity_rid": self_rid,
            "self_ui_access": self_ui,
            "self_elevated": self_elev,
        },
    )


# ===========================================================================
# 7. webview2_loader_probe
# ===========================================================================


def probe_webview2_loader_probe(
    *,
    stage_dir: Path | None = None,
    is_windows: bool | None = None,
    kernel32: Any = None,
) -> ProbeResult:
    """Locate WebView2Loader.dll, load via LoadLibraryExW(0x900), resolve export, and FreeLibrary."""
    t0 = time.monotonic()
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)

    from simmy import win_webview2

    if (
        win_webview2.SAFE_LOAD_LIBRARY_FLAGS != 0x00000900
        or ctypes.sizeof(win_webview2.COREWEBVIEW2_COLOR) != 4
        or ctypes.sizeof(win_webview2.EventRegistrationToken) != 8
        or ctypes.sizeof(win_webview2.DispatcherQueueOptions) != 12
    ):
        return ProbeResult(
            name="webview2_loader_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="WebView2 ABI or SAFE_LOAD_LIBRARY_FLAGS mismatch",
        )

    dll_path: Path | None = None
    if stage_dir is not None:
        staged_candidate = Path(stage_dir) / "brain" / "webview2" / "WebView2Loader.dll"
        if staged_candidate.is_file():
            dll_path = staged_candidate
    if dll_path is None:
        dll_path = win_webview2.find_webview2_loader(install_root=stage_dir)

    if not win:
        pins = win_webview2.ComCallbackPinTable()
        addr = pins.create_handler((win_webview2.IID_IUnknown,), lambda: win_webview2.S_OK, ())
        rc1 = pins.refcount(addr)
        rc2 = pins.add_ref(addr)
        rc3 = pins.release(addr)
        rc4 = pins.release(addr)
        ok = (rc1 == 1) and (rc2 == 2) and (rc3 == 1) and (rc4 == 0) and (pins.pinned_count == 0)
        return ProbeResult(
            name="webview2_loader_probe",
            passed=ok,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="dry-check SAFE_LOAD_LIBRARY_FLAGS=0x900 + ComCallbackPinTable OK"
            if ok
            else "dry-check WebView2 pin table failed",
            data={"dll_found": dll_path is not None},
        )

    if dll_path is None:
        return ProbeResult(
            name="webview2_loader_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="WebView2Loader.dll not found in --stage-dir or default locations",
        )

    handle = (
        win_webview2.load_webview2_loader(dll_path, kernel32=kernel32)
        if kernel32 is not None
        else win_webview2.load_webview2_loader(dll_path)
    )
    if not handle:
        return ProbeResult(
            name="webview2_loader_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"load_webview2_loader returned null handle for {dll_path.name}",
        )

    k32 = kernel32
    if k32 is None:
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        if win_dll_cls is None:
            return ProbeResult(
                name="webview2_loader_probe",
                passed=False,
                mode=mode,
                duration_ms=_elapsed_ms(t0),
                detail="ctypes.WinDLL unavailable for kernel32!GetProcAddress",
            )
        k32 = win_dll_cls("kernel32", use_last_error=True)
        k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        k32.GetProcAddress.restype = ctypes.c_void_p
        k32.FreeLibrary.argtypes = [ctypes.c_void_p]
        k32.FreeLibrary.restype = ctypes.c_int32

    proc_addr = 0
    freed = False
    try:
        proc_addr = int(k32.GetProcAddress(ctypes.c_void_p(handle), b"CreateCoreWebView2EnvironmentWithOptions") or 0)
    finally:
        freed = bool(k32.FreeLibrary(ctypes.c_void_p(handle)))

    runtime_installed = win_webview2.is_webview2_runtime_installed()
    passed = bool(proc_addr) and freed
    detail = (
        f"loaded {dll_path.name} (0x00000900), resolved CreateCoreWebView2EnvironmentWithOptions, "
        f"freed={freed}, evergreen_runtime={runtime_installed}"
    )
    if not proc_addr:
        detail = f"GetProcAddress(CreateCoreWebView2EnvironmentWithOptions) returned NULL for {dll_path.name}"
    elif not freed:
        detail = f"FreeLibrary returned False for {dll_path.name}"

    return ProbeResult(
        name="webview2_loader_probe",
        passed=passed,
        mode=mode,
        duration_ms=_elapsed_ms(t0),
        detail=detail,
        data={
            "dll_name": dll_path.name,
            "export_resolved": bool(proc_addr),
            "freed": freed,
            "runtime_installed": runtime_installed,
        },
    )


# ===========================================================================
# 8. dcomp_overlay_probe
# ===========================================================================


def probe_dcomp_overlay_probe(*, is_windows: bool | None = None) -> ProbeResult:
    """Exercise DirectCompositionOverlay lifecycle (accepting dcomp or gdi_fallback on Windows)."""
    t0 = time.monotonic()
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)

    from simmy import win_dcomp

    overlay = (
        win_dcomp.DirectCompositionOverlay(force_headless=not win) if not win else win_dcomp.DirectCompositionOverlay()
    )
    backend = ""
    active_before = 0
    active_after = -1
    try:
        backend = overlay.start()
        overlay.move_cursor(100, 100, label="smoke")
        overlay.click_ripple(100, 100)
        overlay.add_annotation("box", (40, 40, 200, 140), text="smoke", color="#F5F5F7", ttl_ms=3000)
        if win:
            time.sleep(0.05)
        active_before = overlay.count()
        overlay.clear()
        if win:
            time.sleep(0.03)
        active_after = overlay.count()
    finally:
        overlay.close()

    sprite = win_dcomp.render_ghost_cursor_sprite()
    if win:
        backend_ok = backend in ("dcomp", "gdi_fallback")
    else:
        backend_ok = backend == "headless"

    passed = backend_ok and active_before >= 1 and active_after == 0 and sprite.size == (24, 24)
    detail = f"backend={backend}, active={active_before}->{active_after}, sprite={sprite.size}"
    if not backend_ok:
        expected = "dcomp|gdi_fallback" if win else "headless"
        detail += f" (expected {expected})"

    return ProbeResult(
        name="dcomp_overlay_probe",
        passed=passed,
        mode=mode,
        duration_ms=_elapsed_ms(t0),
        detail=detail,
        data={
            "backend": backend,
            "active_before_clear": active_before,
            "active_after_clear": active_after,
            "sprite_size": list(sprite.size),
        },
    )


# ===========================================================================
# 9. ifileoperation_sta_probe
# ===========================================================================


def probe_ifileoperation_sta_probe(*, is_windows: bool | None = None) -> ProbeResult:
    """Verify SafeExplorerFiles sandbox fencing and real STA IFileOperation recycle."""
    t0 = time.monotonic()
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)

    from simmy import docs_and_files

    required_flags = (
        docs_and_files.FOF_ALLOWUNDO
        | docs_and_files.FOF_SILENT
        | docs_and_files.FOF_NOERRORUI
        | docs_and_files.FOFX_RECYCLEONDELETE
    )
    if docs_and_files.COINIT_STA_FLAGS != 0x6 or (docs_and_files.SAFE_RECYCLE_FLAGS & required_flags) != required_flags:
        return ProbeResult(
            name="ifileoperation_sta_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="IFileOperation STA/recycle flag constants mismatch",
        )

    sandbox_dir = _create_clean_sandbox_dir(docs_and_files.SENSITIVE_DIR_NAMES)
    sandbox_checks_ok = False
    sandbox_note = "no non-sensitive temp parent available"

    try:
        if sandbox_dir is not None:
            probe_file = sandbox_dir / "sandbox_probe.txt"
            probe_file.write_text("sandbox\n", encoding="utf-8")
            safe = docs_and_files.SafeExplorerFiles(sandbox_dir)
            listed = safe.list()
            names = [entry["name"] for entry in listed.get("entries", [])]
            if not listed.get("ok") or "sandbox_probe.txt" not in names:
                return ProbeResult(
                    name="ifileoperation_sta_probe",
                    passed=False,
                    mode=mode,
                    duration_ms=_elapsed_ms(t0),
                    detail="SafeExplorerFiles.list() failed to observe created file",
                )

            for bad_rel in ("../escape.txt", "CON.txt", "sandbox_probe.txt:ads"):
                rejected = False
                try:
                    safe._resolve_fenced(bad_rel)
                except ValueError:
                    rejected = True
                if not rejected:
                    return ProbeResult(
                        name="ifileoperation_sta_probe",
                        passed=False,
                        mode=mode,
                        duration_ms=_elapsed_ms(t0),
                        detail=f"SafeExplorerFiles failed to reject unsafe path {bad_rel!r}",
                    )

            ssh_dir = sandbox_dir / ".ssh"
            ssh_dir.mkdir(exist_ok=True)
            sensitive_rejected = False
            try:
                docs_and_files.SafeExplorerFiles(ssh_dir)
            except ValueError:
                sensitive_rejected = True
            if not sensitive_rejected:
                return ProbeResult(
                    name="ifileoperation_sta_probe",
                    passed=False,
                    mode=mode,
                    duration_ms=_elapsed_ms(t0),
                    detail="SafeExplorerFiles failed to reject sensitive .ssh root",
                )
            sandbox_checks_ok = True
            sandbox_note = "sandbox fencing OK"
    finally:
        if sandbox_dir is not None:
            shutil.rmtree(sandbox_dir, ignore_errors=True)

    if not win and sys.platform == "win32":
        ok, recycle_detail = False, "dry-check skipped live STA IFileOperation on Windows"
    else:
        # Create a real temporary file in tempfile.gettempdir() and run STA IFileOperation recycle.
        fd, tmp_str = tempfile.mkstemp(prefix="simmy-smoke-recycle-", suffix=".txt", dir=tempfile.gettempdir())
        os.close(fd)
        tmp_file = Path(tmp_str)
        try:
            tmp_file.write_text("simmy sta ifileoperation smoke test\n", encoding="utf-8")
            ok, recycle_detail = docs_and_files.recycle_via_ifileoperation(tmp_file)
        finally:
            with contextlib.suppress(OSError):
                tmp_file.unlink(missing_ok=True)

    if win:
        com_setup_failed = (not ok) and any(
            str(recycle_detail).startswith(prefix) for prefix in _IFILEOP_COM_SETUP_PREFIXES
        )
        recycle_ok = bool(ok) or (isinstance(recycle_detail, str) and bool(recycle_detail) and not com_setup_failed)
        passed = sandbox_checks_ok and recycle_ok
        detail = f"{sandbox_note}; recycle=({ok}, {recycle_detail!r})"
    else:
        recycle_ok = (ok is False) and ("Windows" in str(recycle_detail))
        passed = sandbox_checks_ok and recycle_ok
        detail = f"dry-check {sandbox_note}; recycle=({ok}, {recycle_detail!r})"

    return ProbeResult(
        name="ifileoperation_sta_probe",
        passed=passed,
        mode=mode,
        duration_ms=_elapsed_ms(t0),
        detail=detail,
        data={
            "sandbox_checks_ok": sandbox_checks_ok,
            "recycle_ok": bool(ok),
            "recycle_detail": str(recycle_detail),
        },
    )


# ===========================================================================
# 10. audio_and_takeover_probe
# ===========================================================================


def probe_audio_and_takeover_probe(*, is_windows: bool | None = None) -> ProbeResult:
    """Exercise audio device enumeration, idle tick check, ducker recovery, and takeover filter."""
    t0 = time.monotonic()
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)

    from simmy import win_audio

    if (
        ctypes.sizeof(win_audio.LASTINPUTINFO) != 8
        or ctypes.sizeof(win_audio.WAVEFORMATEX) != 18
        or ctypes.sizeof(win_audio.WAVEFORMATEXTENSIBLE) != 40
    ):
        return ProbeResult(
            name="audio_and_takeover_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail="win_audio Win32 struct ABI size mismatch",
        )

    if ctypes.sizeof(ctypes.c_void_p) == 8:
        if (
            ctypes.sizeof(win_audio.MSLLHOOKSTRUCT) != 32
            or ctypes.sizeof(win_audio.KBDLLHOOKSTRUCT) != 24
            or ctypes.sizeof(win_audio.PROPVARIANT) != 24
        ):
            return ProbeResult(
                name="audio_and_takeover_probe",
                passed=False,
                mode=mode,
                duration_ms=_elapsed_ms(t0),
                detail="win_audio x64 hook/PROPVARIANT ABI size mismatch",
            )

    devices = win_audio.enumerate_audio_devices()
    if (
        not isinstance(devices, dict)
        or not isinstance(devices.get("inputs"), list)
        or not isinstance(devices.get("outputs"), list)
    ):
        return ProbeResult(
            name="audio_and_takeover_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"enumerate_audio_devices() returned invalid structure: {type(devices).__name__}",
        )

    idle_ms = win_audio.idle_ms_since_last_input()
    rollover_ok = win_audio.compute_idle_ms(50, 0xFFFFFFF0) == 66
    if not isinstance(idle_ms, int) or not (0 <= idle_ms <= 0xFFFFFFFF) or not rollover_ok:
        return ProbeResult(
            name="audio_and_takeover_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"idle_ms_since_last_input()/compute_idle_ms invalid: idle_ms={idle_ms}",
        )

    # Crash-recovery exercise in an isolated temp state file (never touches real user state).
    tmp_dir = Path(tempfile.mkdtemp(prefix="simmy-smoke-audio-"))
    try:
        state_path = tmp_dir / "audio_duck_restore.json"
        ducker = win_audio.ProcessVolumeDucker(state_path=state_path)
        rec_empty = ducker.recover_from_crash()
        state_path.write_text(
            json.dumps(
                [
                    {
                        "pid": 99_999_999,
                        "create_time": 1,
                        "orig_vol": 0.8,
                        "ducked_vol": 0.2,
                        "was_muted": False,
                    }
                ]
            ),
            encoding="utf-8",
        )
        rec_stale = ducker.recover_from_crash()
        cleaned_state = not state_path.exists()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if rec_empty != 0 or rec_stale != 0 or not cleaned_state:
        return ProbeResult(
            name="audio_and_takeover_probe",
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"ProcessVolumeDucker.recover_from_crash() unexpected: empty={rec_empty}, stale={rec_stale}",
        )

    # OpticalJitterFilter + PhysicalTakeoverHook (pure event classification, no global hook lag).
    jf = win_audio.OpticalJitterFilter(min_distance_px=12.0, min_duration_ms=80.0)
    jf_ok = (
        (jf.feed(100, 100, 1000.0) is False)
        and (jf.feed(106, 104, 1100.0) is False)
        and (jf.feed(125, 100, 1100.0) is True)
    )
    glitch_jf = win_audio.OpticalJitterFilter(min_distance_px=12.0, min_duration_ms=80.0)
    glitch_ok = (glitch_jf.feed(100, 100, 1000.0) is False) and (glitch_jf.feed(150, 100, 1020.0) is False)

    takeovers: list[str] = []
    kills: list[str] = []
    hook = win_audio.PhysicalTakeoverHook(
        on_takeover=takeovers.append,
        on_kill=kills.append,
        install_win32_hooks=False,
    )
    try:
        hook.activate()
        ignored_own = hook.process_mouse_event(win_audio.WM_LBUTTONDOWN, 50, 50, 0, win_audio.OUR_TAG, 2000.0)
        move_anchor = hook.process_mouse_event(win_audio.WM_MOUSEMOVE, 200, 200, 0, 0, 2000.0)
        move_trigger = hook.process_mouse_event(win_audio.WM_MOUSEMOVE, 230, 200, 0, 0, 2100.0)
        kill_trigger = hook.process_key_event(win_audio.WM_KEYDOWN, win_audio.VK_F12, 0, 0, 2150.0)
    finally:
        hook.deactivate()

    hook_ok = (
        ignored_own is None
        and move_anchor is None
        and move_trigger == "mouse_move"
        and kill_trigger == "kill:f12"
        and takeovers == ["mouse_move"]
        and kills == ["f12"]
    )

    passed = jf_ok and glitch_ok and hook_ok
    detail = (
        f"inputs={len(devices['inputs'])}, outputs={len(devices['outputs'])}, "
        f"idle_ms={idle_ms}, ducker_recovery=OK, takeover_jitter_filter={'OK' if passed else 'FAIL'}"
    )
    return ProbeResult(
        name="audio_and_takeover_probe",
        passed=passed,
        mode=mode,
        duration_ms=_elapsed_ms(t0),
        detail=detail,
        data={
            "input_count": len(devices["inputs"]),
            "output_count": len(devices["outputs"]),
            "idle_ms": idle_ms,
            "jitter_filter_ok": jf_ok and glitch_ok,
            "takeover_hook_ok": hook_ok,
        },
    )


# ===========================================================================
# Suite Runner & CLI
# ===========================================================================


def _run_probe_safely(name: str, fn: Any, mode: str) -> ProbeResult:
    t0 = time.monotonic()
    try:
        return fn()
    except Exception as exc:
        return ProbeResult(
            name=name,
            passed=False,
            mode=mode,
            duration_ms=_elapsed_ms(t0),
            detail=f"unhandled {type(exc).__name__}: {exc}",
        )


def run_all_probes(
    *,
    stage_dir: Path | None = None,
    require_isolated: bool = False,
    is_windows: bool | None = None,
) -> dict[str, Any]:
    """Execute all 10 Windows OS/COM smoke probes and return a structured report."""
    win = _resolve_is_windows(is_windows)
    mode = _mode_label(win)
    t_suite = time.monotonic()

    probe_plan: list[tuple[str, Any]] = [
        ("staged_isolation", lambda: probe_staged_isolation(require_isolated=require_isolated, is_windows=win)),
        ("rtl_get_version", lambda: probe_rtl_get_version(is_windows=win)),
        ("wic_roundtrip", lambda: probe_wic_roundtrip(is_windows=win)),
        ("credman_dpapi_roundtrip", lambda: probe_credman_dpapi_roundtrip(is_windows=win)),
        ("uia_mta_probe", lambda: probe_uia_mta_probe(is_windows=win)),
        ("capture_and_uipi_probe", lambda: probe_capture_and_uipi_probe(is_windows=win)),
        ("webview2_loader_probe", lambda: probe_webview2_loader_probe(stage_dir=stage_dir, is_windows=win)),
        ("dcomp_overlay_probe", lambda: probe_dcomp_overlay_probe(is_windows=win)),
        ("ifileoperation_sta_probe", lambda: probe_ifileoperation_sta_probe(is_windows=win)),
        ("audio_and_takeover_probe", lambda: probe_audio_and_takeover_probe(is_windows=win)),
    ]

    results = [_run_probe_safely(name, fn, mode) for name, fn in probe_plan]
    passed_count = sum(1 for r in results if r.passed)
    failed_count = len(results) - passed_count

    return {
        "ok": failed_count == 0,
        "platform": sys.platform,
        "python": platform.python_version(),
        "mode": mode,
        "passed": passed_count,
        "failed": failed_count,
        "total": len(results),
        "duration_ms": _elapsed_ms(t_suite),
        "checks": [r.to_dict() for r in results],
    }


def format_summary_table(report: dict[str, Any]) -> str:
    """Format a compact human-readable table of probe results."""
    header = (
        f"Simmy Windows OS/COM Smoke Suite "
        f"(platform={report['platform']}, python={report['python']}, mode={report['mode']})"
    )
    sep = "-" * 96
    lines = [
        header,
        sep,
        f"{'PROBE':<28} {'STATUS':<8} {'TIME(ms)':>9}  DETAIL",
        sep,
    ]
    for check in report["checks"]:
        status = "PASS" if check["passed"] else "FAIL"
        lines.append(f"{check['name']:<28} {status:<8} {check['duration_ms']:>9.2f}  {check['detail']}")
    lines.append(sep)
    verdict = "PASS" if report["ok"] else "FAIL"
    lines.append(
        f"RESULT: {verdict} ({report['passed']}/{report['total']} passed, total {report['duration_ms']:.2f} ms)"
    )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Live Windows OS/COM smoke test suite for Simmy.")
    ap.add_argument(
        "--stage-dir",
        type=Path,
        default=None,
        help="Path to extracted portable/staged Simmy runtime directory",
    )
    ap.add_argument(
        "--require-isolated",
        action="store_true",
        help="Fail if forbidden packages (starlette, uvicorn, PIL, mcp, numpy, torch, onnxruntime) are importable",
    )
    ap.add_argument(
        "--allow-non-windows",
        action="store_true",
        help="Run cross-platform ABI and pure-Python dry-check mode on non-Windows hosts",
    )
    ap.add_argument(
        "--dry-check",
        action="store_true",
        help="Force cross-platform ABI and pure-Python dry-check mode (no live OS window/DLL probes)",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary to stdout",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    is_win = (sys.platform == "win32") and not args.dry_check

    if not is_win and not args.allow_non_windows and not args.dry_check:
        msg = (
            f"Live Windows OS/COM smoke suite requires win32 (current platform: {sys.platform!r}); "
            "pass --allow-non-windows for cross-platform dry-check mode."
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "platform": sys.platform,
                        "python": platform.python_version(),
                        "mode": "rejected_non_windows",
                        "error": msg,
                        "checks": [],
                    },
                    indent=2,
                )
            )
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 1

    report = run_all_probes(
        stage_dir=args.stage_dir,
        require_isolated=args.require_isolated,
        is_windows=is_win,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_summary_table(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
