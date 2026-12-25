"""Cross-platform tests for scripts/ci/windows_smoke.py and ci.yml windows-package wiring."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
SMOKE_PATH = ROOT / "scripts" / "ci" / "windows_smoke.py"
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"

EXPECTED_PROBES: tuple[str, ...] = (
    "staged_isolation",
    "rtl_get_version",
    "wic_roundtrip",
    "credman_dpapi_roundtrip",
    "uia_mta_probe",
    "capture_and_uipi_probe",
    "webview2_loader_probe",
    "dcomp_overlay_probe",
    "ifileoperation_sta_probe",
    "audio_and_takeover_probe",
)


@pytest.fixture(scope="module")
def smoke():
    spec = importlib.util.spec_from_file_location("ci_windows_smoke", SMOKE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ci_windows_smoke"] = mod
    spec.loader.exec_module(mod)
    return mod


# ===========================================================================
# CLI & End-to-End Dry-Check Execution
# ===========================================================================


def test_cli_allow_non_windows_json_subprocess():
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(SMOKE_PATH), "--allow-non-windows", "--dry-check", "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["total"] == 10
    assert payload["passed"] == 10
    assert payload["failed"] == 0
    assert payload["mode"] == "dry_check"
    names = tuple(c["name"] for c in payload["checks"])
    assert names == EXPECTED_PROBES
    for check in payload["checks"]:
        assert check["passed"] is True
        assert isinstance(check["duration_ms"], (int, float))
        assert check["duration_ms"] >= 0
        assert isinstance(check["detail"], str) and check["detail"]
        assert isinstance(check["data"], dict)


def test_cli_rejects_non_windows_without_flag(smoke, monkeypatch, capsys):
    monkeypatch.setattr(smoke.sys, "platform", "linux")
    rc = smoke.main(["--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["mode"] == "rejected_non_windows"
    assert out["checks"] == []


def test_cli_table_output_formats_cleanly(smoke, capsys):
    rc = smoke.main(["--allow-non-windows", "--dry-check"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "RESULT: PASS (10/10 passed" in out
    for name in EXPECTED_PROBES:
        assert name in out


def test_run_all_probes_catches_unhandled_exception(smoke, monkeypatch):
    def _boom(**_kwargs):
        raise RuntimeError("synthetic probe crash")

    monkeypatch.setattr(smoke, "probe_rtl_get_version", _boom)
    report = smoke.run_all_probes(is_windows=False)
    assert report["ok"] is False
    assert report["total"] == 10
    assert report["failed"] == 1
    assert report["passed"] == 9
    rtl = next(c for c in report["checks"] if c["name"] == "rtl_get_version")
    assert rtl["passed"] is False
    assert "RuntimeError: synthetic probe crash" in rtl["detail"]


# ===========================================================================
# Probe 1: staged_isolation
# ===========================================================================


def test_probe_staged_isolation_success_and_errors(smoke, monkeypatch):
    # Success when isolation enforced and no forbidden packages are found
    monkeypatch.setattr(smoke, "_is_package_importable", lambda _pkg: False)
    res_ok = smoke.probe_staged_isolation(require_isolated=True, is_windows=True)
    assert res_ok.passed is True
    assert res_ok.data["forbidden_found"] == []
    assert res_ok.data["failed_imports"] == {}

    # Error when a forbidden package is importable under --require-isolated
    monkeypatch.setattr(smoke, "_is_package_importable", lambda pkg: pkg in ("starlette", "PIL"))
    res_forbid = smoke.probe_staged_isolation(require_isolated=True, is_windows=True)
    assert res_forbid.passed is False
    assert set(res_forbid.data["forbidden_found"]) == {"starlette", "PIL"}

    # Error when a required module fails to import
    real_import = smoke.importlib.import_module

    def _fail_one(name: str, *args: Any, **kwargs: Any):
        if name == "simmy.win_wic":
            raise ImportError("missing simmy.win_wic")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(smoke, "_is_package_importable", lambda _pkg: False)
    monkeypatch.setattr(smoke.importlib, "import_module", _fail_one)
    res_imp = smoke.probe_staged_isolation(require_isolated=True, is_windows=True)
    assert res_imp.passed is False
    assert "simmy.win_wic" in res_imp.data["failed_imports"]


# ===========================================================================
# Probe 2: rtl_get_version
# ===========================================================================


def test_probe_rtl_get_version_success_and_error(smoke, monkeypatch):
    from simmy import win_dcomp

    monkeypatch.setattr(win_dcomp, "get_windows_version", lambda: win_dcomp.WindowsVersion(10, 0, 22631))
    res_ok = smoke.probe_rtl_get_version(is_windows=True)
    assert res_ok.passed is True
    assert res_ok.data["major"] == 10
    assert res_ok.data["build"] == 22631
    assert res_ok.data["host_backdrop_brush"] is True

    # Old Windows 10 build < 19041 fails
    monkeypatch.setattr(win_dcomp, "get_windows_version", lambda: win_dcomp.WindowsVersion(10, 0, 18362))
    res_old = smoke.probe_rtl_get_version(is_windows=True)
    assert res_old.passed is False
    assert "18362" in res_old.detail

    # Zero version (RtlGetVersion failed) fails
    monkeypatch.setattr(win_dcomp, "get_windows_version", lambda: win_dcomp.WindowsVersion(0, 0, 0))
    res_zero = smoke.probe_rtl_get_version(is_windows=True)
    assert res_zero.passed is False


# ===========================================================================
# Probe 3: wic_roundtrip
# ===========================================================================


def test_probe_wic_roundtrip_success_and_errors(smoke, monkeypatch):
    from simmy import win_wic

    # Baseline roundtrip passes
    res_ok = smoke.probe_wic_roundtrip(is_windows=False)
    assert res_ok.passed is True
    assert set(res_ok.data["modes"]) == {"L", "RGB", "RGBA"}
    assert all(m["jpg_eoi_exact"] for m in res_ok.data["modes"].values())

    # Trailing heap bytes after JPEG EOI fail
    real_jpg = win_wic.wic_encode_jpeg
    monkeypatch.setattr(
        win_wic, "wic_encode_jpeg", lambda img, quality=75: real_jpg(img, quality=quality) + b"\x00\x00"
    )
    res_tail = smoke.probe_wic_roundtrip(is_windows=False)
    assert res_tail.passed is False
    assert any("EOI" in err for err in res_tail.data["errors"])
    monkeypatch.setattr(win_wic, "wic_encode_jpeg", real_jpg)

    # Wrong resize dimensions fail
    monkeypatch.setattr(win_wic, "wic_resize", lambda img, _sz: win_wic.RawImage.new(img.mode, (10, 10), 0))
    res_resize = smoke.probe_wic_roundtrip(is_windows=False)
    assert res_resize.passed is False
    assert any("resize size" in err for err in res_resize.data["errors"])


# ===========================================================================
# Probe 4: credman_dpapi_roundtrip
# ===========================================================================


def test_probe_credman_dpapi_roundtrip_success_and_errors(smoke, monkeypatch):
    from simmy import win_cred

    vault: dict[str, str] = {}
    deletes: list[str] = []

    def _write(target: str, secret: str, **_kw: Any) -> bool:
        vault[target] = secret
        return True

    def _read(target: str) -> str | None:
        return vault.get(target)

    def _delete(target: str) -> bool:
        deletes.append(target)
        vault.pop(target, None)
        return True

    monkeypatch.setattr(win_cred, "cred_write", _write)
    monkeypatch.setattr(win_cred, "cred_read", _read)
    monkeypatch.setattr(win_cred, "cred_delete", _delete)

    res_ok = smoke.probe_credman_dpapi_roundtrip(is_windows=True)
    assert res_ok.passed is True
    assert vault == {}
    assert smoke.SMOKE_CRED_TARGET in deletes

    # Error path: cred_write returns False (finally still calls cred_delete)
    deletes.clear()
    monkeypatch.setattr(win_cred, "cred_write", lambda *_a, **_kw: False)
    res_wfail = smoke.probe_credman_dpapi_roundtrip(is_windows=True)
    assert res_wfail.passed is False
    assert "cred_write" in res_wfail.detail
    assert smoke.SMOKE_CRED_TARGET in deletes

    # Error path: readback mismatch (finally still calls cred_delete)
    deletes.clear()
    monkeypatch.setattr(win_cred, "cred_write", _write)
    monkeypatch.setattr(win_cred, "cred_read", lambda _t: "corrupted-value")
    res_mismatch = smoke.probe_credman_dpapi_roundtrip(is_windows=True)
    assert res_mismatch.passed is False
    assert "match" in res_mismatch.detail
    assert smoke.SMOKE_CRED_TARGET in deletes

    # Error path: credential persists after delete
    monkeypatch.setattr(win_cred, "cred_read", lambda target: vault.get(target, "lingering"))
    monkeypatch.setattr(win_cred, "cred_delete", lambda _t: True)
    res_linger = smoke.probe_credman_dpapi_roundtrip(is_windows=True)
    assert res_linger.passed is False
    assert "non-None" in res_linger.detail


# ===========================================================================
# Probe 5: uia_mta_probe
# ===========================================================================


def test_probe_uia_mta_probe_success_and_errors(smoke, monkeypatch):
    from simmy import win_uia

    good_snap = win_uia.UIASnapshot(
        label="notepad — Untitled",
        hwnd=42,
        elements=[{"role": "button", "title": "OK"}],
        context={"hwnd": 42, "app": "notepad"},
        summary="Window: notepad",
        source="uia",
    )
    monkeypatch.setattr(win_uia, "query_foreground_ax_rich", lambda: good_snap)
    res_ok = smoke.probe_uia_mta_probe(is_windows=True)
    assert res_ok.passed is True
    assert res_ok.data["source"] == "uia"

    # Error path: exceeds 3.0 s budget
    ticks = iter([100.0, 103.5])
    monkeypatch.setattr(smoke.time, "monotonic", lambda: next(ticks, 103.5))
    res_slow = smoke.probe_uia_mta_probe(is_windows=True)
    assert res_slow.passed is False
    assert "3.0s" in res_slow.detail

    # Error path: invalid snapshot source
    bad_snap = win_uia.UIASnapshot(label=None, hwnd=42, elements=[], context={}, summary="", source="invalid_source")
    monkeypatch.setattr(win_uia, "query_foreground_ax_rich", lambda: bad_snap)
    ticks2 = iter([200.0, 200.1])
    monkeypatch.setattr(smoke.time, "monotonic", lambda: next(ticks2, 200.1))
    res_bad = smoke.probe_uia_mta_probe(is_windows=True)
    assert res_bad.passed is False


# ===========================================================================
# Probe 6: capture_and_uipi_probe
# ===========================================================================


def test_probe_capture_and_uipi_probe_success_and_errors(smoke, monkeypatch):
    from simmy import win_capture, win_wic

    mon = win_capture.MonitorInfo(
        index=0,
        hmonitor=1,
        device="DISPLAY1",
        left=0,
        top=0,
        width=64,
        height=48,
        work_rect=(0, 0, 64, 48),
        dpi_x=96,
        dpi_y=96,
        scale=1.0,
        is_primary=True,
    )

    class _FakeCapturer:
        def __init__(self) -> None:
            self.failover_events = ["dxgi:E_ACCESSDENIED"]

        def capture_monitor(self, _idx: int = 0):
            img = smoke._make_probe_image(win_wic.RawImage, "RGB", 64, 48)
            return win_capture.CaptureResult(image=img, rect=(0, 0, 64, 48), backend="gdi_bitblt", monitor_index=0)

        def close(self) -> None:
            return None

    monkeypatch.setattr(win_capture, "enum_monitors", lambda: [mon])
    monkeypatch.setattr(win_capture, "MultiMonitorCapturer", _FakeCapturer)
    monkeypatch.setattr(win_capture, "_get_kernel32", lambda: object())
    monkeypatch.setattr(win_capture, "_get_advapi32", lambda: object())
    monkeypatch.setattr(
        win_capture,
        "_query_token_security",
        lambda _k, _a, _pid: (win_capture.SECURITY_MANDATORY_MEDIUM_RID, False, False, False),
    )

    res_ok = smoke.probe_capture_and_uipi_probe(is_windows=True)
    assert res_ok.passed is True
    assert res_ok.data["monitor_count"] == 1
    assert res_ok.data["backend"] == "gdi_bitblt"
    assert res_ok.data["self_integrity_rid"] == win_capture.SECURITY_MANDATORY_MEDIUM_RID

    # Error path: zero monitors on Windows
    monkeypatch.setattr(win_capture, "enum_monitors", lambda: [])
    res_nomon = smoke.probe_capture_and_uipi_probe(is_windows=True)
    assert res_nomon.passed is False
    assert "need >= 1" in res_nomon.detail

    # Error path: integrity token query access denied
    monkeypatch.setattr(win_capture, "enum_monitors", lambda: [mon])
    monkeypatch.setattr(
        win_capture,
        "_query_token_security",
        lambda _k, _a, _pid: (win_capture.SECURITY_MANDATORY_HIGH_RID, False, True, True),
    )
    res_denied = smoke.probe_capture_and_uipi_probe(is_windows=True)
    assert res_denied.passed is False
    assert "integrity" in res_denied.detail.lower()


# ===========================================================================
# Probe 7: webview2_loader_probe
# ===========================================================================


def test_probe_webview2_loader_probe_success_and_errors(smoke, tmp_path, monkeypatch):
    from simmy import win_webview2

    dll = tmp_path / "brain" / "webview2" / "WebView2Loader.dll"
    dll.parent.mkdir(parents=True)
    dll.write_bytes(b"MZ-fake-dll")

    freed_handles: list[int] = []
    queried_exports: list[bytes] = []

    class _FakeKernel32:
        def __init__(self, proc_addr: int = 0x7FF00100, free_ok: int = 1) -> None:
            self._proc_addr = proc_addr
            self._free_ok = free_ok

        def GetProcAddress(self, _handle: Any, name: bytes) -> int:
            queried_exports.append(name)
            return self._proc_addr

        def FreeLibrary(self, handle: Any) -> int:
            freed_handles.append(int(handle.value))
            return self._free_ok

    monkeypatch.setattr(win_webview2, "load_webview2_loader", lambda _p, **_kw: 0x10002000)
    monkeypatch.setattr(win_webview2, "is_webview2_runtime_installed", lambda: True)

    res_ok = smoke.probe_webview2_loader_probe(stage_dir=tmp_path, is_windows=True, kernel32=_FakeKernel32())
    assert res_ok.passed is True
    assert queried_exports == [b"CreateCoreWebView2EnvironmentWithOptions"]
    assert freed_handles == [0x10002000]
    assert res_ok.data["export_resolved"] is True
    assert res_ok.data["freed"] is True

    # Error path: missing export still calls FreeLibrary in finally
    freed_handles.clear()
    res_no_exp = smoke.probe_webview2_loader_probe(stage_dir=tmp_path, is_windows=True, kernel32=_FakeKernel32(0, 1))
    assert res_no_exp.passed is False
    assert "GetProcAddress" in res_no_exp.detail
    assert freed_handles == [0x10002000]

    # Error path: DLL missing
    empty_stage = tmp_path / "empty_stage"
    empty_stage.mkdir()
    monkeypatch.setattr(win_webview2, "find_webview2_loader", lambda **_kw: None)
    res_missing = smoke.probe_webview2_loader_probe(stage_dir=empty_stage, is_windows=True)
    assert res_missing.passed is False
    assert "not found" in res_missing.detail


# ===========================================================================
# Probe 8: dcomp_overlay_probe
# ===========================================================================


@pytest.mark.parametrize("backend_value, want_pass", [("dcomp", True), ("gdi_fallback", True), ("headless", False)])
def test_probe_dcomp_overlay_probe_backends(smoke, monkeypatch, backend_value, want_pass):
    from simmy import win_dcomp

    calls: list[str] = []

    class _FakeOverlay:
        def __init__(self) -> None:
            self._n = 0

        def start(self) -> str:
            calls.append("start")
            return backend_value

        def move_cursor(self, x: float, y: float, label: str = "") -> None:
            calls.append(f"move:{x},{y},{label}")

        def click_ripple(self, x: float, y: float):
            calls.append(f"ripple:{x},{y}")
            return SimpleNamespace(x=x, y=y)

        def add_annotation(self, kind: str, rect: tuple[int, int, int, int], **_kw: Any):
            calls.append(f"ann:{kind}:{rect}")
            self._n += 1
            return SimpleNamespace(kind=kind, rect=rect)

        def count(self) -> int:
            return self._n

        def clear(self) -> None:
            calls.append("clear")
            self._n = 0

        def close(self) -> None:
            calls.append("close")

    monkeypatch.setattr(win_dcomp, "DirectCompositionOverlay", _FakeOverlay)
    monkeypatch.setattr(smoke.time, "sleep", lambda _s: None)

    res = smoke.probe_dcomp_overlay_probe(is_windows=True)
    assert res.passed is want_pass
    assert res.data["backend"] == backend_value
    assert calls[0] == "start"
    assert calls[-1] == "close"
    assert "clear" in calls


# ===========================================================================
# Probe 9: ifileoperation_sta_probe
# ===========================================================================


def test_probe_ifileoperation_sta_probe_success_policy_and_error(smoke, monkeypatch):
    from simmy import docs_and_files

    seen_paths: list[Path] = []

    # 1. Clean recycle success
    def _recycle_ok(p: Path) -> tuple[bool, str]:
        seen_paths.append(p)
        p.unlink(missing_ok=True)
        return (True, "recycled")

    monkeypatch.setattr(docs_and_files, "recycle_via_ifileoperation", _recycle_ok)
    res_ok = smoke.probe_ifileoperation_sta_probe(is_windows=True)
    assert res_ok.passed is True
    assert res_ok.data["recycle_ok"] is True
    assert seen_paths and not seen_paths[-1].exists()

    # 2. Expected headless Recycle-Bin policy abort still passes and cleans up temp file
    def _recycle_policy(p: Path) -> tuple[bool, str]:
        seen_paths.append(p)
        return (False, "IFileOperation recycle aborted")

    monkeypatch.setattr(docs_and_files, "recycle_via_ifileoperation", _recycle_policy)
    res_policy = smoke.probe_ifileoperation_sta_probe(is_windows=True)
    assert res_policy.passed is True
    assert not seen_paths[-1].exists()

    # 3. COM setup / CoCreateInstance failure fails probe and cleans up temp file
    def _recycle_com_err(p: Path) -> tuple[bool, str]:
        seen_paths.append(p)
        return (False, "CoCreateInstance(CLSID_FileOperation) failed: 0x80040154")

    monkeypatch.setattr(docs_and_files, "recycle_via_ifileoperation", _recycle_com_err)
    res_err = smoke.probe_ifileoperation_sta_probe(is_windows=True)
    assert res_err.passed is False
    assert not seen_paths[-1].exists()


# ===========================================================================
# Probe 10: audio_and_takeover_probe
# ===========================================================================


def test_probe_audio_and_takeover_probe_success_and_errors(smoke, monkeypatch):
    from simmy import win_audio

    # Headless VM with 0 audio endpoints passes cleanly
    monkeypatch.setattr(win_audio, "enumerate_audio_devices", lambda: {"inputs": [], "outputs": []})
    monkeypatch.setattr(win_audio, "idle_ms_since_last_input", lambda: 42)
    res_ok = smoke.probe_audio_and_takeover_probe(is_windows=True)
    assert res_ok.passed is True
    assert res_ok.data["input_count"] == 0
    assert res_ok.data["output_count"] == 0
    assert res_ok.data["idle_ms"] == 42
    assert res_ok.data["takeover_hook_ok"] is True

    # Error path: invalid device enumeration shape
    monkeypatch.setattr(win_audio, "enumerate_audio_devices", lambda: None)
    res_bad_dev = smoke.probe_audio_and_takeover_probe(is_windows=True)
    assert res_bad_dev.passed is False

    # Error path: negative idle_ms
    monkeypatch.setattr(win_audio, "enumerate_audio_devices", lambda: {"inputs": [], "outputs": []})
    monkeypatch.setattr(win_audio, "idle_ms_since_last_input", lambda: -1)
    res_bad_idle = smoke.probe_audio_and_takeover_probe(is_windows=True)
    assert res_bad_idle.passed is False


# ===========================================================================
# CI Workflow Wiring Verification
# ===========================================================================


def test_ci_workflow_windows_package_invokes_smoke_eval_and_size_gate():
    text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")

    # All existing CI jobs remain intact
    for job_name in (
        "lint",
        "schema",
        "python",
        "windows-package",
        "gitleaks",
        "audit",
        "workflows",
        "leak-scan",
        "dependency-review",
    ):
        assert re.search(rf"^  {re.escape(job_name)}:\s*$", text, flags=re.MULTILINE), f"missing job {job_name}"

    m = re.search(r"^  windows-package:\s*\n(.*?)(?=^  [A-Za-z_][\w-]*:\s*$|\Z)", text, flags=re.MULTILINE | re.DOTALL)
    assert m is not None, "windows-package job section not found"
    win_pkg = m.group(1)

    assert "windows_smoke.py" in win_pkg
    assert "--stage-dir" in win_pkg
    assert "--require-isolated" in win_pkg
    assert "bench.win_eval" in win_pkg
    assert "offline" in win_pkg
    assert "18.0" in win_pkg
    assert "MSI size" in win_pkg
    assert "Portable ZIP size" in win_pkg
