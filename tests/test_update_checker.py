"""Offline unit tests for Simmy's update checker, channel detector, and verified MSI handoff."""

from __future__ import annotations

import ast
import asyncio
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from simmy import update_checker as uc
from simmy.update_checker import (
    ALLOWED_UPDATE_HOSTS,
    APPMODEL_ERROR_NO_PACKAGE,
    CDN_REDIRECT_HOSTS,
    CREATE_NEW_PROCESS_GROUP,
    DETACHED_PROCESS,
    ERROR_INSUFFICIENT_BUFFER,
    ERROR_SUCCESS,
    FALLBACK_FEED_URL,
    INITIAL_RELEASE_HOSTS,
    MAX_FEED_BYTES,
    MAX_MSI_BYTES,
    MIN_FREE_DISK_BYTES,
    MSI_CFBF_MAGIC,
    PRIMARY_FEED_URL,
    UPDATE_USER_AGENT,
    InstallChannelInfo,
    UpdateChecker,
    UpdateCheckError,
    UpdateState,
    UpdateStateStore,
    build_msi_handoff_script,
    cleanup_stale_updates,
    detect_install_channel,
    download_verified_msi,
    is_newer_version,
    is_running_in_msix,
    parse_release_feed,
    parse_sha256sums,
    parse_stable_semver,
    spawn_msi_upgrade_handoff,
    updates_dir,
    validate_update_url,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _sample_feed(
    tag: str = "v0.4.0",
    *,
    html_url: str | None = None,
    msi_url: str | None = None,
    msi_sha: str = "a" * 64,
    msi_size: int = 18_500_000,
    zip_url: str | None = None,
    zip_sha: str = "b" * 64,
    zip_size: int = 18_400_000,
    checksums_url: str | None = None,
) -> dict[str, Any]:
    ver = tag.lstrip("v")
    return {
        "tag_name": tag,
        "html_url": html_url or f"https://github.com/HimanshuPathak2725/simmy/releases/tag/{tag}",
        "published_at": "2026-06-01T12:00:00Z",
        "msi": {
            "name": f"Simmy-{ver}-x64.msi",
            "size": msi_size,
            "browser_download_url": msi_url
            or f"https://github.com/HimanshuPathak2725/simmy/releases/download/{tag}/Simmy-{ver}-x64.msi",
            "sha256": msi_sha,
        },
        "zip": {
            "name": f"Simmy-{ver}-x64-portable.zip",
            "size": zip_size,
            "browser_download_url": zip_url
            or f"https://github.com/HimanshuPathak2725/simmy/releases/download/{tag}/Simmy-{ver}-x64-portable.zip",
            "sha256": zip_sha,
        },
        "checksums": {
            "name": "SHA256SUMS.txt",
            "browser_download_url": checksums_url
            or f"https://github.com/HimanshuPathak2725/simmy/releases/download/{tag}/SHA256SUMS.txt",
        },
    }


def _make_channel(channel: str) -> InstallChannelInfo:
    if channel == "msix":
        return InstallChannelInfo(channel="msix", store_managed=True, can_self_check=False, can_auto_install=False)
    if channel == "scoop":
        return InstallChannelInfo(
            channel="scoop",
            store_managed=False,
            can_self_check=True,
            can_auto_install=False,
            upgrade_command="scoop update simmy",
        )
    if channel == "source":
        return InstallChannelInfo(channel="source", store_managed=False, can_self_check=False, can_auto_install=False)
    if channel == "msi":
        return InstallChannelInfo(channel="msi", store_managed=False, can_self_check=True, can_auto_install=True)
    return InstallChannelInfo(channel="portable", store_managed=False, can_self_check=True, can_auto_install=False)


# -------------------------------------------- 1. Install channel & MSIX ctypes
def test_kernel32_ctypes_signature_and_is_running_in_msix(monkeypatch: pytest.MonkeyPatch):
    class DummyFn:
        argtypes: Any = None
        restype: Any = None

        def __init__(self, rc: int) -> None:
            self.rc = rc
            self.calls: int = 0

        def __call__(self, length_ptr: Any, buf: Any) -> int:
            self.calls += 1
            assert buf is None
            return self.rc

    class DummyKernel32:
        def __init__(self, rc: int) -> None:
            self.GetCurrentPackageFullName = DummyFn(rc)

    dll = uc._configure_kernel32(DummyKernel32(ERROR_INSUFFICIENT_BUFFER))
    assert dll.GetCurrentPackageFullName.argtypes == [ctypes.POINTER(ctypes.c_uint32), ctypes.c_wchar_p]
    assert dll.GetCurrentPackageFullName.restype is ctypes.c_int32

    monkeypatch.setattr(uc.sys, "platform", "win32")

    # 0 (ERROR_SUCCESS) -> True
    monkeypatch.setattr(uc, "_get_kernel32", lambda: uc._configure_kernel32(DummyKernel32(ERROR_SUCCESS)))
    assert is_running_in_msix() is True

    # 122 (ERROR_INSUFFICIENT_BUFFER) -> True
    monkeypatch.setattr(uc, "_get_kernel32", lambda: uc._configure_kernel32(DummyKernel32(ERROR_INSUFFICIENT_BUFFER)))
    assert is_running_in_msix() is True

    # 15700 (APPMODEL_ERROR_NO_PACKAGE) -> False
    monkeypatch.setattr(uc, "_get_kernel32", lambda: uc._configure_kernel32(DummyKernel32(APPMODEL_ERROR_NO_PACKAGE)))
    assert is_running_in_msix() is False

    # Other unexpected Win32 error code -> False
    monkeypatch.setattr(uc, "_get_kernel32", lambda: uc._configure_kernel32(DummyKernel32(87)))
    assert is_running_in_msix() is False

    # Missing symbol -> False
    class NoSymbolKernel32:
        pass

    monkeypatch.setattr(uc, "_get_kernel32", lambda: NoSymbolKernel32())
    assert is_running_in_msix() is False

    # Non-Windows platform -> False without calling kernel32
    monkeypatch.setattr(uc.sys, "platform", "linux")
    monkeypatch.setattr(uc, "_get_kernel32", lambda: (_ for _ in ()).throw(AssertionError("should not be called")))
    assert is_running_in_msix() is False


@pytest.mark.skipif(sys.platform != "win32", reason="Real kernel32 GetCurrentPackageFullName runs on Windows")
def test_live_win32_is_running_in_msix_unpackaged_returns_false():
    assert is_running_in_msix() is False


def test_detect_all_five_install_channels_and_precedence(tmp_path: Path):
    # Prepare synthetic repo with .git and synthetic portable layout with Simmy.cmd.
    git_repo = tmp_path / "repo"
    (git_repo / ".git").mkdir(parents=True)
    non_git = tmp_path / "no-git"
    non_git.mkdir(parents=True)

    portable_root = tmp_path / "SimmyPortable"
    portable_exe = portable_root / "brain" / "python" / "pythonw.exe"
    portable_exe.parent.mkdir(parents=True)
    portable_exe.write_bytes(b"")
    (portable_root / "Simmy.cmd").write_text("@echo off\n", encoding="ascii")

    # 1. MSIX overrides everything (even scoop path + git repo + msi registry)
    info_msix = detect_install_channel(
        executable=r"C:\Work\Alice\scoop\apps\simmy\current\brain\python\pythonw.exe",
        repo_root=git_repo,
        msix_checker=lambda: True,
        has_msi_uninstall=lambda: True,
    )
    assert info_msix.channel == "msix"
    assert info_msix.store_managed is True
    assert info_msix.can_self_check is False
    assert info_msix.can_auto_install is False

    # 2. Scoop (backslash and forward-slash forms)
    for scoop_exe in (
        r"C:\Work\Alice\scoop\apps\simmy\current\brain\python\pythonw.exe",
        "/c/Work/Alice/scoop/apps/simmy/0.3.3/brain/python/pythonw.exe",
    ):
        info_scoop = detect_install_channel(
            executable=scoop_exe,
            repo_root=git_repo,
            msix_checker=lambda: False,
            has_msi_uninstall=lambda: True,
        )
        assert info_scoop.channel == "scoop"
        assert info_scoop.store_managed is False
        assert info_scoop.can_self_check is True
        assert info_scoop.can_auto_install is False
        assert info_scoop.upgrade_command == "scoop update simmy"

    # 3. Source checkout (.git exists + .venv or outside brain/python)
    info_src_venv = detect_install_channel(
        executable=git_repo / ".venv" / "Scripts" / "python.exe",
        repo_root=git_repo,
        msix_checker=lambda: False,
        has_msi_uninstall=lambda: True,
    )
    assert info_src_venv.channel == "source"
    assert info_src_venv.can_self_check is False
    assert info_src_venv.can_auto_install is False

    info_src_sys = detect_install_channel(
        executable=r"C:\Python313\python.exe",
        repo_root=git_repo,
        msix_checker=lambda: False,
        has_msi_uninstall=lambda: False,
    )
    assert info_src_sys.channel == "source"

    # Installed brain/python is NOT misclassified as source even when repo_root has .git
    info_msi_reg = detect_install_channel(
        executable=r"C:\Work\Alice\AppData\Local\Programs\Simmy\brain\python\pythonw.exe",
        repo_root=git_repo,
        msix_checker=lambda: False,
        has_msi_uninstall=lambda: True,
    )
    assert info_msi_reg.channel == "msi"
    assert info_msi_reg.can_self_check is True
    assert info_msi_reg.can_auto_install is True

    # 5. Portable ZIP (Simmy.cmd next to brain/)
    info_portable = detect_install_channel(
        executable=portable_exe,
        repo_root=git_repo,
        msix_checker=lambda: False,
        has_msi_uninstall=lambda: False,
    )
    assert info_portable.channel == "portable"
    assert info_portable.can_self_check is True
    assert info_portable.can_auto_install is False

    # 6a. Fallback under Programs\Simmy -> msi
    info_fallback_msi = detect_install_channel(
        executable=r"C:\Work\Alice\AppData\Local\Programs\Simmy\brain\python\pythonw.exe",
        repo_root=non_git,
        msix_checker=lambda: False,
        has_msi_uninstall=lambda: False,
    )
    assert info_fallback_msi.channel == "msi"
    assert info_fallback_msi.can_auto_install is True

    # 6b. Fallback elsewhere -> portable
    info_fallback_portable = detect_install_channel(
        executable=r"D:\Tools\MySimmy\brain\python\pythonw.exe",
        repo_root=non_git,
        msix_checker=lambda: False,
        has_msi_uninstall=lambda: False,
    )
    assert info_fallback_portable.channel == "portable"
    assert info_fallback_portable.can_auto_install is False


def test_msix_makes_zero_http_calls_even_on_manual_check(tmp_path: Path):
    requests_seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        return httpx.Response(200, json=_sample_feed("v0.9.9"))

    async def run() -> None:
        store = UpdateStateStore(tmp_path / "update_state.json")
        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("msix"),
            state_store=store,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            auto_res = await checker.check(manual=False, http_client=client, now=10_000.0)
            manual_res = await checker.check(manual=True, http_client=client, now=10_000.0)
        assert auto_res.status == "store_managed"
        assert manual_res.status == "store_managed"
        assert auto_res.channel_info.store_managed is True
        assert manual_res.channel_info.store_managed is True
        assert requests_seen == []
        assert not store.path.exists()

    asyncio.run(run())


def test_source_channel_silent_on_auto_and_allowed_on_manual(tmp_path: Path):
    requests_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(str(request.url))
        return httpx.Response(200, json=_sample_feed("v0.4.0"))

    async def run() -> None:
        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("source"),
            state_store=UpdateStateStore(tmp_path / "state.json"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            auto_res = await checker.check(manual=False, http_client=client, now=1_000.0)
            assert auto_res.status == "dev_source"
            assert requests_seen == []

            manual_res = await checker.check(manual=True, http_client=client, now=1_000.0)
            assert manual_res.status == "available"
            assert manual_res.latest_version == "0.4.0"
            assert requests_seen == [PRIMARY_FEED_URL]

    asyncio.run(run())


# -------------------------------------------- 2. SemVer & host allowlist tests
def test_semver_parsing_and_comparison():
    assert parse_stable_semver("0.4.0") == (0, 4, 0)
    assert parse_stable_semver("v0.4.0") == (0, 4, 0)
    assert parse_stable_semver("1.20.300") == (1, 20, 300)
    assert parse_stable_semver("0.0.0") == (0, 0, 0)

    # Pre-releases, build metadata, and invalid forms strictly rejected
    for bad in (
        "",
        "v",
        "0.4",
        "0.4.0.1",
        "01.2.3",
        "0.4.0-rc1",
        "v0.4.0-beta.1",
        "0.4.0a1",
        "0.4.0+meta",
        "0.4.0+20260101",
        "latest",
        "0.4.0\n0.5.0",
        "V0.4.0",
    ):
        assert parse_stable_semver(bad) is None, f"expected None for {bad!r}"

    # Newer, equal, downgrade, prerelease
    assert is_newer_version("0.4.0", "0.3.3") is True
    assert is_newer_version("v0.4.0", "0.3.3") is True
    assert is_newer_version("0.3.10", "0.3.9") is True
    assert is_newer_version("1.0.0", "0.99.99") is True
    assert is_newer_version("0.3.3", "0.3.3") is False
    assert is_newer_version("v0.3.3", "0.3.3") is False
    assert is_newer_version("0.3.2", "0.3.3") is False
    assert is_newer_version("0.2.9", "0.3.3") is False
    assert is_newer_version("0.4.0-rc1", "0.3.3") is False
    assert is_newer_version("0.4.0a1", "0.3.3") is False
    assert is_newer_version("0.4.0+meta", "0.3.3") is False


def test_update_checker_semver_equal_downgrade_and_prerelease(tmp_path: Path):
    async def check_tag(tag: str) -> uc.UpdateCheckResult:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_sample_feed(tag))

        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("msi"),
            state_store=UpdateStateStore(tmp_path / f"state-{tag}.json"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await checker.check(manual=True, http_client=client, now=5_000.0)

    res_newer = asyncio.run(check_tag("v0.4.0"))
    assert res_newer.status == "available"
    assert res_newer.latest_version == "0.4.0"

    res_equal = asyncio.run(check_tag("v0.3.3"))
    assert res_equal.status == "up_to_date"

    res_downgrade = asyncio.run(check_tag("v0.3.2"))
    assert res_downgrade.status == "up_to_date"

    res_prerelease = asyncio.run(check_tag("v0.4.0-rc1"))
    assert res_prerelease.status == "up_to_date"


def test_validate_update_url_enforces_https_allowlist_and_no_creds():
    assert ALLOWED_UPDATE_HOSTS == (INITIAL_RELEASE_HOSTS | CDN_REDIRECT_HOSTS)
    for host in ALLOWED_UPDATE_HOSTS:
        path = "/HimanshuPathak2725/simmy/releases/tag/v0.4.0" if host == "github.com" else "/simmy/release.json"
        ok_url = f"https://{host}{path}"
        assert validate_update_url(ok_url) == ok_url
        upper_url = f"https://{host.upper()}{path}"
        assert validate_update_url(upper_url) == upper_url

    # Direct CDN hosts rejected when allow_cdn=False
    for cdn_host in CDN_REDIRECT_HOSTS:
        with pytest.raises(UpdateCheckError, match="disallowed host"):
            validate_update_url(f"https://{cdn_host}/asset/Simmy-0.4.0-x64.msi", allow_cdn=False)

    # require_repo_path pins github.io under /simmy/
    assert validate_update_url(FALLBACK_FEED_URL, require_repo_path=True) == FALLBACK_FEED_URL
    with pytest.raises(UpdateCheckError):
        validate_update_url("https://himanshupathak2725.github.io/other/release.json", require_repo_path=True)

    bad_urls = [
        "",
        "http://getsimmy.pages.dev/release.json",
        "https://evil.com/release.json",
        "https://getsimmy.pages.dev.evil.com/release.json",
        "https://getsimmy.pages.dev./release.json",
        "https://user:pass" + "@" + "github.com/HimanshuPathak2725/simmy/releases/tag/v0.4.0",
        "https://user" + "@" + "github.com/HimanshuPathak2725/simmy/releases/tag/v0.4.0",
        "https://evil.com" + "@" + "getsimmy.pages.dev/release.json",
        "https://github.com:8443/HimanshuPathak2725/simmy/releases/tag/v0.4.0",
        "https://evil.com\\@github.com/HimanshuPathak2725/simmy/releases/tag/v0.4.0",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "https://github.com/HimanshuPathak2725/simmy/releases/tag/v0.4.0\r\nX-Injected: 1",
        "https://getsimmy.pages.dev/release.json\x07",
        "https://getsimmy.pages.dev/release.json\x7f",
        "https://getsimmy.pages.dev/release .json",
        "https://getsimmy.pages.dev/foo/../release.json",
        "https://github.com/evil/repo/releases/download/v0.4.0/Simmy-0.4.0-x64.msi",
        "https://github.com/HimanshuPathak2725/other/releases/tag/v0.4.0",
        "https://github.com/path/release.json",
        "https://github.com/HimanshuPathak2725/simmy/releases/../../evil/repo/releases/tag/v1",
        "https://github.com/HimanshuPathak2725/simmy/releases/%2e%2e/%2e%2e/evil/repo/releases/tag/v1",
    ]
    for bad in bad_urls:
        with pytest.raises(UpdateCheckError):
            validate_update_url(bad)


def test_cross_host_and_downgrade_redirects_refused_without_touching_target(tmp_path: Path):
    def check_redirect(target: str) -> tuple[uc.UpdateCheckResult, list[str]]:
        visited_hosts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            visited_hosts.append(request.url.host)
            return httpx.Response(302, headers={"Location": target})

        async def run() -> uc.UpdateCheckResult:
            checker = UpdateChecker(
                current_version="0.3.3",
                channel_info=_make_channel("msi"),
                state_store=UpdateStateStore(tmp_path / "redir-state.json"),
            )
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await checker.check(manual=True, http_client=client, now=2_000.0)

        return asyncio.run(run()), visited_hosts

    for redirect_target in (
        "https://evil.com/release.json",
        "//evil.com/release.json",
        "http://getsimmy.pages.dev/release.json",
        "https://user:secret" + "@" + "github.com/release.json",
    ):
        res, visited = check_redirect(redirect_target)
        assert res.status == "error"
        assert "evil.com" not in visited
        assert visited == ["getsimmy.pages.dev"]

    # Exceeding max redirect hops (> 5) is also refused cleanly
    hops = {"count": 0}

    def loop_handler(_request: httpx.Request) -> httpx.Response:
        hops["count"] += 1
        return httpx.Response(302, headers={"Location": PRIMARY_FEED_URL})

    async def run_loop() -> uc.UpdateCheckResult:
        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("msi"),
            state_store=UpdateStateStore(tmp_path / "loop-state.json"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(loop_handler)) as client:
            return await checker.check(manual=True, http_client=client, now=2_000.0)

    loop_res = asyncio.run(run_loop())
    assert loop_res.status == "error"
    assert "Too many redirects" in loop_res.error
    assert hops["count"] == 6


def test_allowed_redirect_followed_and_disallowed_feed_urls_rejected(tmp_path: Path):
    # 1. Valid redirect within allowlist succeeds and sends privacy-clean headers
    seen_requests: list[httpx.Request] = []

    def ok_redirect(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if str(request.url) == PRIMARY_FEED_URL:
            return httpx.Response(302, headers={"Location": FALLBACK_FEED_URL})
        return httpx.Response(200, json=_sample_feed("v0.4.0"))

    async def run_ok() -> uc.UpdateCheckResult:
        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("msi"),
            state_store=UpdateStateStore(tmp_path / "ok-redir.json"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok_redirect)) as client:
            return await checker.check(manual=True, http_client=client, now=3_000.0)

    res = asyncio.run(run_ok())
    assert res.status == "available"
    assert res.latest_version == "0.4.0"
    assert len(seen_requests) == 2
    for req in seen_requests:
        assert req.headers.get("user-agent") == UPDATE_USER_AGENT
        assert req.headers.get("accept") == "application/json"
        assert "cookie" not in req.headers
        assert "authorization" not in req.headers

    # 2. Poisoned URL inside feed payload is rejected
    for field_override in (
        {"html_url": "https://evil.com/releases/v0.4.0"},
        {"msi_url": "http://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-0.4.0-x64.msi"},
        {"zip_url": "https://evil.com/Simmy-0.4.0-x64-portable.zip"},
        {"checksums_url": "https://user:pw" + "@" + "github.com/SHA256SUMS.txt"},
    ):
        bad_payload = _sample_feed("v0.4.0", **field_override)  # type: ignore[arg-type]

        def bad_handler(_req: httpx.Request, body: dict[str, Any] = bad_payload) -> httpx.Response:
            return httpx.Response(200, json=body)

        async def run_bad(h: Any = bad_handler) -> uc.UpdateCheckResult:
            checker = UpdateChecker(
                current_version="0.3.3",
                channel_info=_make_channel("msi"),
                state_store=UpdateStateStore(tmp_path / "bad-feed.json"),
            )
            async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as client:
                return await checker.check(manual=True, http_client=client, now=3_000.0)

        bad_res = asyncio.run(run_bad())
        assert bad_res.status == "error"


# ----------------------- 3. ETag 304, throttle, clock skew, skip, corrupt state
def test_etag_304_auto_throttle_clock_skew_manual_cooldown_and_dismiss(tmp_path: Path):
    calls: list[httpx.Request] = []
    mode = {"response": "200"}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if mode["response"] == "304":
            assert request.headers.get("if-none-match") == '"v040-etag"'
            return httpx.Response(304, headers={"ETag": '"v040-etag"'})
        return httpx.Response(200, json=_sample_feed("v0.4.0"), headers={"ETag": '"v040-etag"'})

    async def run() -> None:
        store = UpdateStateStore(tmp_path / "update_state.json")
        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("msi"),
            state_store=store,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # Initial auto check at t=10000 -> 200 OK
            r1 = await checker.check(manual=False, http_client=client, now=10_000.0)
            assert r1.status == "available"
            assert r1.latest_version == "0.4.0"
            assert r1.dismissed is False
            assert len(calls) == 1
            saved = store.load()
            assert saved.etag == '"v040-etag"'
            assert saved.last_checked_at == 10_000.0
            assert saved.last_available_version == "0.4.0"

            # Auto check 12h later -> throttled (zero network calls)
            r2 = await checker.check(manual=False, http_client=client, now=10_000.0 + 43_200.0)
            assert r2.status == "throttled"
            assert r2.from_cache is True
            assert r2.latest_version == "0.4.0"
            assert len(calls) == 1

            # Manual check 10s later -> within 30s cooldown, throttled (zero network calls)
            r3 = await checker.check(manual=True, http_client=client, now=10_010.0)
            assert r3.status == "throttled"
            assert len(calls) == 1

            # Manual check 31s later -> sends If-None-Match, gets 304 Not Modified
            mode["response"] = "304"
            r4 = await checker.check(manual=True, http_client=client, now=10_031.0)
            assert r4.status == "available"
            assert r4.not_modified is True
            assert r4.from_cache is True
            assert r4.latest_version == "0.4.0"
            assert len(calls) == 2
            assert store.load().last_checked_at == 10_031.0

            # Dismiss version 0.4.0 -> persists and marks dismissed=True on next check
            checker.dismiss_version("v0.4.0")
            assert UpdateStateStore(store.path).load().dismissed_version == "0.4.0"
            r5 = await checker.check(manual=False, http_client=client, now=10_031.0 + 86_400.0)
            assert r5.status == "available"
            assert r5.not_modified is True
            assert r5.dismissed is True
            assert len(calls) == 3

            # Backward clock skew (now < last_checked_at) treated as stale -> triggers check!
            mode["response"] = "200"
            r6 = await checker.check(manual=False, http_client=client, now=5_000.0)
            assert r6.status == "available"
            assert r6.dismissed is True
            assert len(calls) == 4
            assert store.load().last_checked_at == 5_000.0

            # Post-upgrade 304 Not Modified returns up_to_date cleanly
            upgraded_checker = UpdateChecker(
                current_version="0.4.0",
                channel_info=_make_channel("msi"),
                state_store=store,
            )
            mode["response"] = "304"
            r7 = await upgraded_checker.check(manual=True, http_client=client, now=5_031.0)
            assert r7.status == "up_to_date"
            assert r7.not_modified is True
            assert r7.from_cache is True
            assert json.loads(json.dumps(r7.to_dict()))["status"] == "up_to_date"

    asyncio.run(run())


def test_corrupt_update_state_json_recovers_cleanly(tmp_path: Path):
    state_file = tmp_path / "update_state.json"
    store = UpdateStateStore(state_file)

    for corrupt in (
        "",
        "{truncated json",
        "[]",
        '{"last_checked_at": "bad", "etag": 123, "dismissed_version": null}',
        '{"last_checked_at": NaN}',
    ):
        state_file.write_text(corrupt, encoding="utf-8")
        loaded = store.load()
        assert loaded.last_checked_at == 0.0
        assert loaded.etag == ""
        assert loaded.dismissed_version == ""
        assert store.should_auto_check(now=1_000.0) is True
        assert store.can_manual_check(now=1_000.0) is True

    # Atomic save overwrites cleanly and preserves exact 10-key schema
    store.save(
        UpdateState(
            last_checked_at=1234.5,
            etag='"abc"',
            dismissed_version="0.4.0",
            last_available_version="0.4.0",
            last_release_url="https://github.com/HimanshuPathak2725/simmy/releases/tag/v0.4.0",
            last_msi_url="https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-0.4.0-x64.msi",
            last_checksums_url="https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/SHA256SUMS.txt",
            last_msi_sha256="a" * 64,
            last_msi_size=18_500_000,
            last_etag_url=PRIMARY_FEED_URL,
        )
    )
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert set(raw.keys()) == {
        "last_checked_at",
        "etag",
        "dismissed_version",
        "last_available_version",
        "last_release_url",
        "last_msi_url",
        "last_checksums_url",
        "last_msi_sha256",
        "last_msi_size",
        "last_etag_url",
    }

    # Tampered/disallowed cached URLs on disk are re-validated and stripped on load
    state_file.write_text(
        json.dumps(
            {
                "last_checked_at": 1234.5,
                "etag": '"abc"',
                "dismissed_version": "",
                "last_available_version": "0.4.0",
                "last_release_url": "https://github.com/evil/repo/releases/tag/v0.4.0",
                "last_msi_url": "https://objects.githubusercontent.com/direct/Simmy-0.4.0-x64.msi",
                "last_checksums_url": "https://evil.com/SHA256SUMS.txt",
                "last_msi_sha256": "not-a-sha",
                "last_msi_size": -5,
                "last_etag_url": "http://getsimmy.pages.dev/release.json",
            }
        ),
        encoding="utf-8",
    )
    sanitized = store.load()
    assert sanitized.last_release_url == ""
    assert sanitized.last_msi_url == ""
    assert sanitized.last_checksums_url == ""
    assert sanitized.last_msi_sha256 == ""
    assert sanitized.last_msi_size == 0
    assert sanitized.last_etag_url == ""


# ------------------------------------ 4. Captive portal, size cap, & fallback
def test_captive_portal_html_and_oversized_feed_rejected(tmp_path: Path):
    async def run_case(resp_factory: Any) -> uc.UpdateCheckResult:
        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("msi"),
            state_store=UpdateStateStore(tmp_path / "portal.json"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(resp_factory)) as client:
            return await checker.check(manual=True, http_client=client, now=1_000.0)

    # Captive portal HTML page
    res_html = asyncio.run(
        run_case(lambda _req: httpx.Response(200, text="<html><body>Hotel Wi-Fi Login</body></html>"))
    )
    assert res_html.status == "error"
    assert "non-JSON" in res_html.error

    # Invalid JSON despite application/json Content-Type
    res_bad_json = asyncio.run(
        run_case(
            lambda _req: httpx.Response(
                200,
                content=b"<html>not json</html>",
                headers={"Content-Type": "application/json"},
            )
        )
    )
    assert res_bad_json.status == "error"

    # Oversized body (> 65,536 bytes)
    huge = json.dumps({"tag_name": "v0.4.0", "pad": "x" * (MAX_FEED_BYTES + 1024)}).encode("utf-8")
    res_huge = asyncio.run(
        run_case(
            lambda _req: httpx.Response(
                200,
                content=huge,
                headers={"Content-Type": "application/json"},
            )
        )
    )
    assert res_huge.status == "error"
    assert "size cap" in res_huge.error


def test_fallback_from_cloudflare_pages_to_github_pages_on_5xx_and_connect_error(tmp_path: Path):
    def check_fallback(mode: str) -> tuple[uc.UpdateCheckResult, list[str]]:
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            seen_urls.append(url)
            if url == PRIMARY_FEED_URL:
                if mode == "503":
                    return httpx.Response(503, text="Service Unavailable")
                raise httpx.ConnectError("DNS resolution failed")
            assert url == FALLBACK_FEED_URL
            return httpx.Response(200, json=_sample_feed("v0.4.0"))

        async def run() -> uc.UpdateCheckResult:
            checker = UpdateChecker(
                current_version="0.3.3",
                channel_info=_make_channel("msi"),
                state_store=UpdateStateStore(tmp_path / f"fb-{mode}.json"),
            )
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await checker.check(manual=True, http_client=client, now=2_000.0)

        return asyncio.run(run()), seen_urls

    for failure_mode in ("503", "connect_error"):
        res, urls = check_fallback(failure_mode)
        assert res.status == "available"
        assert res.latest_version == "0.4.0"
        assert res.feed_url == FALLBACK_FEED_URL
        assert urls == [PRIMARY_FEED_URL, FALLBACK_FEED_URL]


# -------------------------------------------- 5. Verified MSI downloader tests
class _ChunkedByteStream(httpx.AsyncByteStream):
    """Streaming helper to test oversized (>50 MB) aborts without allocating 50 MB in RAM."""

    def __init__(self, first_chunk: bytes, repeat_chunk: bytes, total_chunks: int) -> None:
        self._first = first_chunk
        self._repeat = repeat_chunk
        self._total = total_chunks
        self.chunks_yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for idx in range(self._total):
            self.chunks_yielded += 1
            yield self._first if idx == 0 else self._repeat

    async def aclose(self) -> None:
        return None


def test_parse_sha256sums_handles_standard_and_asterisk_formats():
    h1 = "a" * 64
    h2 = "b" * 64
    text = f"{h1}  Simmy-0.4.0-x64.msi\n{h2} *Simmy-0.4.0-x64-portable.zip\n"
    assert parse_sha256sums(text, "Simmy-0.4.0-x64.msi") == h1
    assert parse_sha256sums(text, "Simmy-0.4.0-x64-portable.zip") == h2
    assert parse_sha256sums(text, "missing.msi") is None

    conflict = f"{h1}  Simmy-0.4.0-x64.msi\n{h2}  Simmy-0.4.0-x64.msi\n"
    with pytest.raises(UpdateCheckError, match="Conflicting"):
        parse_sha256sums(conflict, "Simmy-0.4.0-x64.msi")


def test_download_verified_msi_success_and_redirect_validation(tmp_path: Path):
    msi_bytes = MSI_CFBF_MAGIC + b"\x00" * 4096 + b"SIMMY-MSI-PAYLOAD"
    msi_sha = hashlib.sha256(msi_bytes).hexdigest()
    sums_text = f"{msi_sha}  Simmy-0.4.0-x64.msi\n"

    msi_url = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-0.4.0-x64.msi"
    cdn_url = "https://release-assets.githubusercontent.com/github-production-release-asset/Simmy-0.4.0-x64.msi"
    sums_url = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/SHA256SUMS.txt"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == sums_url:
            return httpx.Response(200, text=sums_text, headers={"Content-Type": "text/plain"})
        if url == msi_url:
            return httpx.Response(302, headers={"Location": cdn_url})
        if url == cdn_url:
            return httpx.Response(200, content=msi_bytes, headers={"Content-Length": str(len(msi_bytes))})
        return httpx.Response(404)

    async def run() -> Path:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await download_verified_msi(
                msi_url,
                sums_url,
                "v0.4.0",
                dest_dir=tmp_path,
                http_client=client,
                disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                channel_info=_make_channel("msi"),
            )

    out = asyncio.run(run())
    assert out == tmp_path / "Simmy-0.4.0-x64.msi"
    assert out.read_bytes() == msi_bytes
    assert list(tmp_path.glob("*.part")) == []


def test_download_verified_msi_rejects_msix_low_disk_bad_sha_bad_magic_and_oversized(tmp_path: Path):
    msi_url = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-0.4.0-x64.msi"
    sums_url = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/SHA256SUMS.txt"

    # 1. MSIX refused with zero HTTP calls
    called: list[str] = []

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        called.append(str(request.url))
        return httpx.Response(200)

    async def run_msix() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_if_called)) as client:
            with pytest.raises(UpdateCheckError, match="MSIX"):
                await download_verified_msi(
                    msi_url,
                    sums_url,
                    "0.4.0",
                    dest_dir=tmp_path / "msix",
                    http_client=client,
                    disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                    channel_info=_make_channel("msix"),
                )

    asyncio.run(run_msix())
    assert called == []

    # 2. Low free disk (< 120 MB) refused with zero HTTP calls
    async def run_low_disk() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_if_called)) as client:
            with pytest.raises(UpdateCheckError, match="disk space"):
                await download_verified_msi(
                    msi_url,
                    sums_url,
                    "0.4.0",
                    dest_dir=tmp_path / "lowdisk",
                    http_client=client,
                    disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES - 1,
                    channel_info=_make_channel("msi"),
                )

    asyncio.run(run_low_disk())
    assert called == []

    # 3. SHA-256 mismatch deletes .part and leaves no final file
    good_magic_bytes = MSI_CFBF_MAGIC + b"tampered-msi-payload"
    wrong_sha = "0" * 64
    sha_dir = tmp_path / "badsha"

    def bad_sha_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == sums_url:
            return httpx.Response(200, text=f"{wrong_sha}  Simmy-0.4.0-x64.msi\n")
        return httpx.Response(200, content=good_magic_bytes)

    async def run_bad_sha() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(bad_sha_handler)) as client:
            with pytest.raises(UpdateCheckError, match="SHA-256 mismatch"):
                await download_verified_msi(
                    msi_url,
                    sums_url,
                    "0.4.0",
                    dest_dir=sha_dir,
                    http_client=client,
                    disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                    channel_info=_make_channel("msi"),
                )

    asyncio.run(run_bad_sha())
    assert list(sha_dir.iterdir()) == []

    # 4. Bad magic header (even when SHA-256 matches!) rejected and deletes .part
    bad_magic_bytes = b"MZ\x90\x00not-an-msi-compound-file"
    bad_magic_sha = hashlib.sha256(bad_magic_bytes).hexdigest()
    magic_dir = tmp_path / "badmagic"

    def bad_magic_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == sums_url:
            return httpx.Response(200, text=f"{bad_magic_sha}  Simmy-0.4.0-x64.msi\n")
        return httpx.Response(200, content=bad_magic_bytes)

    async def run_bad_magic() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(bad_magic_handler)) as client:
            with pytest.raises(UpdateCheckError, match="CFBF"):
                await download_verified_msi(
                    msi_url,
                    sums_url,
                    "0.4.0",
                    dest_dir=magic_dir,
                    http_client=client,
                    disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                    channel_info=_make_channel("msi"),
                )

    asyncio.run(run_bad_magic())
    assert list(magic_dir.iterdir()) == []

    # 5. Stream > 50 MB aborted mid-stream and deletes .part
    one_mb = 1024 * 1024
    first_chunk = MSI_CFBF_MAGIC + b"\x00" * (one_mb - len(MSI_CFBF_MAGIC))
    repeat_chunk = b"\x00" * one_mb
    stream = _ChunkedByteStream(first_chunk, repeat_chunk, total_chunks=60)
    big_dir = tmp_path / "oversized"

    def oversized_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == sums_url:
            return httpx.Response(200, text=f"{'c' * 64}  Simmy-0.4.0-x64.msi\n")
        return httpx.Response(200, stream=stream)

    async def run_oversized() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(oversized_handler)) as client:
            with pytest.raises(UpdateCheckError, match="hard cap"):
                await download_verified_msi(
                    msi_url,
                    sums_url,
                    "0.4.0",
                    dest_dir=big_dir,
                    http_client=client,
                    disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                    channel_info=_make_channel("msi"),
                )

    asyncio.run(run_oversized())
    assert stream.chunks_yielded == (MAX_MSI_BYTES // one_mb) + 1
    assert list(big_dir.iterdir()) == []

    # 6. Redirect to disallowed host during MSI download refused and deletes .part
    evil_dir = tmp_path / "evilredir"
    evil_visited: list[str] = []

    def evil_redir_handler(request: httpx.Request) -> httpx.Response:
        evil_visited.append(request.url.host)
        if str(request.url) == sums_url:
            return httpx.Response(200, text=f"{'d' * 64}  Simmy-0.4.0-x64.msi\n")
        return httpx.Response(302, headers={"Location": "https://evil.com/Simmy-0.4.0-x64.msi"})

    async def run_evil_redir() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(evil_redir_handler)) as client:
            with pytest.raises(UpdateCheckError, match="disallowed host"):
                await download_verified_msi(
                    msi_url,
                    sums_url,
                    "0.4.0",
                    dest_dir=evil_dir,
                    http_client=client,
                    disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                    channel_info=_make_channel("msi"),
                )

    asyncio.run(run_evil_redir())
    assert "evil.com" not in evil_visited
    assert list(evil_dir.iterdir()) == []


# ------------------------------------ 6. PowerShell handoff & stale cleanup
def test_build_msi_handoff_script_is_ascii_safe_and_handles_1618_retry():
    script = build_msi_handoff_script(
        msi_path=r"C:\Work\O'Brien\AppData\Local\Simmy\updates\Simmy-0.4.0-x64.msi",
        current_pid=4242,
        relaunch_exe=r"C:\Work\O'Brien\AppData\Local\Programs\Simmy\brain\python\pythonw.exe",
        work_dir=r"C:\Work\O'Brien\AppData\Local\Programs\Simmy",
        log_path=r"C:\Work\O'Brien\AppData\Local\Simmy\updates\upgrade.log",
    )
    assert script.isascii()
    assert "\u2014" not in script and "\u2013" not in script
    assert "$TargetPid = 4242" in script
    assert "AddSeconds(10)" in script
    assert "Get-Process -Id $TargetPid" in script
    assert "msiexec.exe" in script
    assert "/qb" in script
    assert "/norestart" in script
    assert "/l*v" in script
    assert "$ExitCode -eq 1618" in script
    assert "$MaxAttempts = 3" in script
    assert "Start-Sleep -Seconds 5" in script
    assert "'-I', '-B', '-m', 'simmy.win_host'" in script
    assert "O''Brien" in script

    # Non-ASCII username path still produces a 100% pure ASCII script
    unicode_script = build_msi_handoff_script(
        msi_path="C:\\Work\\Jos\u00e9\\AppData\\Local\\Simmy\\updates\\Simmy-0.4.0-x64.msi",
        current_pid=9001,
        relaunch_exe="C:\\Work\\Jos\u00e9\\AppData\\Local\\Programs\\Simmy\\brain\\python\\pythonw.exe",
        work_dir="C:\\Work\\Jos\u00e9\\AppData\\Local\\Programs\\Simmy",
        log_path="C:\\Work\\Jos\u00e9\\AppData\\Local\\Simmy\\updates\\upgrade.log",
    )
    assert unicode_script.isascii()
    assert "FromBase64String" in unicode_script

    # Invalid PID or injection chars are refused
    with pytest.raises(UpdateCheckError):
        build_msi_handoff_script("a.msi", 0, "pythonw.exe", ".", "a.log")
    with pytest.raises(UpdateCheckError):
        build_msi_handoff_script('a"b.msi', 100, "pythonw.exe", ".", "a.log")
    with pytest.raises(UpdateCheckError):
        build_msi_handoff_script("a\nb.msi", 100, "pythonw.exe", ".", "a.log")


@pytest.mark.skipif(
    sys.platform != "win32" or not shutil.which("powershell"),
    reason="Windows PowerShell 5.1 is not installed in this environment",
)
def test_build_msi_handoff_script_valid_powershell_51_ast_syntax(tmp_path: Path):
    powershell = shutil.which("powershell")
    assert powershell is not None

    script = build_msi_handoff_script(
        msi_path=r"C:\Work\O'Brien\AppData\Local\Simmy\updates\Simmy-0.4.0-x64.msi",
        current_pid=12345,
        relaunch_exe=r"C:\Work\O'Brien\AppData\Local\Programs\Simmy\brain\python\pythonw.exe",
        work_dir=r"C:\Work\O'Brien\AppData\Local\Programs\Simmy",
        log_path=r"C:\Work\O'Brien\AppData\Local\Simmy\updates\simmy-upgrade.log",
    )
    ps1_file = tmp_path / "handoff.ps1"
    ps1_file.write_text(script, encoding="ascii")

    # Parse via both Parser::ParseFile and Parser::ParseInput (Windows PowerShell 5.1 AST)
    path_lit = str(ps1_file).replace("'", "''")
    ps_code = (
        f"$raw = Get-Content -LiteralPath '{path_lit}' -Raw; "
        "$tokens1 = $null; $errors1 = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseInput($raw, [ref]$tokens1, [ref]$errors1); "
        "$tokens2 = $null; $errors2 = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{path_lit}', [ref]$tokens2, [ref]$errors2); "
        "if ($errors1.Count -gt 0 -or $errors2.Count -gt 0) { "
        "$errors1 + $errors2 | ForEach-Object { $_.ToString() }; exit 1 }"
    )
    proc = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", ps_code],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert proc.returncode == 0, f"PowerShell 5.1 AST parse failed:\n{proc.stdout}\n{proc.stderr}"


def test_spawn_msi_upgrade_handoff_writes_private_script_and_detaches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert updates_dir() == tmp_path / "Local" / "Simmy" / "updates"

    valid_msi = tmp_path / "Simmy-0.4.0-x64.msi"
    valid_msi.write_bytes(MSI_CFBF_MAGIC + b"\x00" * 64)

    bad_msi = tmp_path / "not-an-msi.msi"
    bad_msi.write_bytes(b"not-cfbf-data")

    spawned: list[tuple[list[str], dict[str, Any]]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        spawned.append((cmd, kwargs))
        return object()

    # Refuses MSIX channel
    with pytest.raises(UpdateCheckError, match="MSIX"):
        spawn_msi_upgrade_handoff(valid_msi, channel_info=_make_channel("msix"), popen_fn=fake_popen)

    # Refuses non-CFBF MSI
    with pytest.raises(UpdateCheckError, match="CFBF"):
        spawn_msi_upgrade_handoff(bad_msi, channel_info=_make_channel("msi"), popen_fn=fake_popen)

    # Refuses missing MSI
    with pytest.raises(UpdateCheckError, match="not found"):
        spawn_msi_upgrade_handoff(tmp_path / "missing.msi", channel_info=_make_channel("msi"), popen_fn=fake_popen)

    assert spawned == []

    # Happy path with mocked popen_fn
    ok = spawn_msi_upgrade_handoff(
        valid_msi,
        current_pid=7777,
        relaunch_exe=tmp_path / "brain" / "python" / "pythonw.exe",
        work_dir=tmp_path,
        channel_info=_make_channel("msi"),
        popen_fn=fake_popen,
    )
    assert ok is True
    assert len(spawned) == 1
    cmd, kwargs = spawned[0]
    assert "-File" in cmd
    script_file = Path(cmd[cmd.index("-File") + 1])
    assert script_file.parent == updates_dir()
    assert script_file.is_file()
    assert script_file.read_text(encoding="ascii").isascii()
    assert kwargs["creationflags"] == (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
    assert kwargs["close_fds"] is True
    if sys.platform == "win32":
        expected_cwd = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32")
        assert kwargs["cwd"] == expected_cwd


def test_cleanup_stale_updates_removes_old_and_keeps_fresh(tmp_path: Path):
    now = 1_000_000.0
    max_age = 86_400.0

    old_part = tmp_path / "old.msi.part"
    old_msi = tmp_path / "Simmy-0.3.1-x64.msi"
    old_ps1 = tmp_path / "simmy-handoff-1.ps1"
    old_log = tmp_path / "simmy-upgrade-1.log"
    fresh_part = tmp_path / "active.msi.part"
    fresh_msi = tmp_path / "Simmy-0.4.0-x64.msi"
    fresh_ps1 = tmp_path / "simmy-handoff-2.ps1"
    fresh_log = tmp_path / "simmy-upgrade-2.log"
    unrelated = tmp_path / "readme.txt"
    subdir = tmp_path / "nested.msi"
    subdir.mkdir()

    for f in (old_part, old_msi, old_ps1, old_log, fresh_part, fresh_msi, fresh_ps1, fresh_log, unrelated):
        f.write_bytes(b"data")

    for old in (old_part, old_msi, old_ps1, old_log, unrelated):
        os.utime(old, (now - max_age - 60.0, now - max_age - 60.0))
    for fresh in (fresh_part, fresh_msi, fresh_ps1, fresh_log):
        os.utime(fresh, (now - 120.0, now - 120.0))

    removed = cleanup_stale_updates(directory=tmp_path, max_age_s=max_age, now=now)
    assert set(removed) == {old_part, old_msi, old_ps1, old_log}
    assert not old_part.exists()
    assert not old_msi.exists()
    assert not old_ps1.exists()
    assert not old_log.exists()
    assert fresh_part.is_file()
    assert fresh_msi.is_file()
    assert fresh_ps1.is_file()
    assert fresh_log.is_file()
    assert unrelated.is_file()
    assert subdir.is_dir()


# -------------------------------------------- 6b. QA audit remediation tests
def test_304_not_modified_and_throttled_preserve_msi_metadata_and_scope_etag(tmp_path: Path):
    feed = _sample_feed("v0.4.0", msi_sha="f" * 64, msi_size=19_123_456)
    expected_msi_url = feed["msi"]["browser_download_url"]
    expected_checksums_url = feed["checksums"]["browser_download_url"]
    expected_release_url = feed["html_url"]

    phase = {"step": "primary_200"}
    seen: list[tuple[str, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append((url, request.headers.get("if-none-match"), request.headers.get("accept-encoding")))
        if phase["step"] == "primary_200":
            assert url == PRIMARY_FEED_URL
            return httpx.Response(200, json=feed, headers={"ETag": '"etag-primary"'})
        if phase["step"] == "primary_304":
            assert url == PRIMARY_FEED_URL
            assert request.headers.get("if-none-match") == '"etag-primary"'
            return httpx.Response(304, headers={"ETag": '"etag-primary"'})
        if phase["step"] == "fallback_after_503":
            if url == PRIMARY_FEED_URL:
                assert request.headers.get("if-none-match") == '"etag-primary"'
                return httpx.Response(503, text="Upstream down")
            assert url == FALLBACK_FEED_URL
            # Cross-origin ETag from primary MUST NOT be forwarded to mirror fallback.
            assert "if-none-match" not in request.headers
            return httpx.Response(200, json=feed, headers={"ETag": '"etag-fallback"'})
        if phase["step"] == "fallback_304_no_leak_to_primary":
            if url == PRIMARY_FEED_URL:
                # Fallback ETag MUST NOT be forwarded to primary.
                assert "if-none-match" not in request.headers
                return httpx.Response(503, text="Still down")
            assert url == FALLBACK_FEED_URL
            assert request.headers.get("if-none-match") == '"etag-fallback"'
            return httpx.Response(304, headers={"ETag": '"etag-fallback"'})
        return httpx.Response(500)

    async def run() -> None:
        store = UpdateStateStore(tmp_path / "state.json")
        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("msi"),
            state_store=store,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # 1. Initial 200 persists full MSI download metadata + last_etag_url
            r1 = await checker.check(manual=True, http_client=client, now=1_000.0)
            assert r1.status == "available"
            assert r1.msi_url == expected_msi_url
            assert r1.checksums_url == expected_checksums_url
            assert r1.msi_sha256 == "f" * 64
            assert r1.msi_size == 19_123_456

            persisted = store.load()
            assert persisted.last_msi_url == expected_msi_url
            assert persisted.last_checksums_url == expected_checksums_url
            assert persisted.last_msi_sha256 == "f" * 64
            assert persisted.last_msi_size == 19_123_456
            assert persisted.last_etag_url == PRIMARY_FEED_URL

            # 2. Throttled result still exposes cached MSI metadata
            r_throttled = await checker.check(manual=True, http_client=client, now=1_005.0)
            assert r_throttled.status == "throttled"
            assert r_throttled.msi_url == expected_msi_url
            assert r_throttled.checksums_url == expected_checksums_url
            assert r_throttled.msi_sha256 == "f" * 64
            assert r_throttled.msi_size == 19_123_456
            assert r_throttled.release_url == expected_release_url
            assert r_throttled.latest_version == "0.4.0"

            # 3. 304 Not Modified preserves MSI download URLs and metadata
            phase["step"] = "primary_304"
            r_304 = await checker.check(manual=True, http_client=client, now=1_040.0)
            assert r_304.status == "available"
            assert r_304.not_modified is True
            assert r_304.msi_url == expected_msi_url
            assert r_304.checksums_url == expected_checksums_url
            assert r_304.msi_sha256 == "f" * 64
            assert r_304.msi_size == 19_123_456
            assert r_304.release_url == expected_release_url
            assert r_304.latest_version == "0.4.0"

            # 4. Primary 503 -> fallback does NOT receive primary's ETag
            phase["step"] = "fallback_after_503"
            r_fb = await checker.check(manual=True, http_client=client, now=1_080.0)
            assert r_fb.status == "available"
            assert r_fb.feed_url == FALLBACK_FEED_URL
            assert store.load().last_etag_url == FALLBACK_FEED_URL

            # 5. Next check does NOT send fallback's ETag to primary, DOES send to fallback
            phase["step"] = "fallback_304_no_leak_to_primary"
            r_fb_304 = await checker.check(manual=True, http_client=client, now=1_120.0)
            assert r_fb_304.status == "available"
            assert r_fb_304.not_modified is True
            assert r_fb_304.msi_url == expected_msi_url
            assert r_fb_304.checksums_url == expected_checksums_url

        # Every request explicitly disabled transparent decompression
        for _url, _etag, enc in seen:
            assert enc == "identity"

    asyncio.run(run())


def test_multitenant_github_repo_path_and_direct_cdn_initial_urls_rejected(tmp_path: Path):
    evil_repo_msi = "https://github.com/evil/repo/releases/download/v0.4.0/Simmy-0.4.0-x64.msi"
    evil_repo_sums = "https://github.com/evil/repo/releases/download/v0.4.0/SHA256SUMS.txt"
    direct_cdn_msi = "https://objects.githubusercontent.com/github-production-release-asset/Simmy-0.4.0-x64.msi"
    direct_release_cdn = "https://release-assets.githubusercontent.com/github-production-release-asset/SHA256SUMS.txt"
    valid_sums = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/SHA256SUMS.txt"
    valid_msi = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-0.4.0-x64.msi"

    # parse_release_feed rejects evil github.com repo paths and direct CDN URLs
    for override in (
        {"html_url": "https://github.com/evil/repo/releases/tag/v0.4.0"},
        {"msi_url": evil_repo_msi},
        {"msi_url": direct_cdn_msi},
        {"checksums_url": evil_repo_sums},
        {"checksums_url": direct_release_cdn},
        {"zip_url": "https://objects.githubusercontent.com/evil/Simmy-0.4.0-x64-portable.zip"},
    ):
        with pytest.raises(UpdateCheckError):
            parse_release_feed(_sample_feed("v0.4.0", **override))  # type: ignore[arg-type]

    # download_verified_msi rejects evil repo URLs and direct CDN initial URLs with zero HTTP calls
    called: list[str] = []

    def fail_handler(request: httpx.Request) -> httpx.Response:
        called.append(str(request.url))
        return httpx.Response(200)

    async def run_bad_initial() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
            for bad_msi, bad_sums in (
                (evil_repo_msi, valid_sums),
                (direct_cdn_msi, valid_sums),
                (valid_msi, evil_repo_sums),
                (valid_msi, direct_release_cdn),
            ):
                with pytest.raises(UpdateCheckError):
                    await download_verified_msi(
                        bad_msi,
                        bad_sums,
                        "0.4.0",
                        dest_dir=tmp_path / "initial",
                        http_client=client,
                        disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                        channel_info=_make_channel("msi"),
                    )

    asyncio.run(run_bad_initial())
    assert called == []

    # Redirect from non-github.com host (getsimmy.pages.dev) to objects.githubusercontent.com is refused
    visited: list[str] = []

    def bad_cdn_redir(request: httpx.Request) -> httpx.Response:
        visited.append(request.url.host)
        return httpx.Response(302, headers={"Location": direct_cdn_msi})

    async def run_bad_cdn_redir() -> uc.UpdateCheckResult:
        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("msi"),
            state_store=UpdateStateStore(tmp_path / "cdn-redir.json"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(bad_cdn_redir)) as client:
            return await checker.check(manual=True, http_client=client, now=2_000.0)

    res = asyncio.run(run_bad_cdn_redir())
    assert res.status == "error"
    assert visited == ["getsimmy.pages.dev"]


def test_download_verified_msi_filename_pinning_sha256_crosscheck_and_identity_encoding(tmp_path: Path):
    msi_bytes = MSI_CFBF_MAGIC + b"\x00" * 1024 + b"SIMMY-VERIFIED-MSI"
    msi_sha = hashlib.sha256(msi_bytes).hexdigest()
    valid_msi = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-0.4.0-x64.msi"
    generic_msi = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-x64.msi"
    wrong_ver_msi = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.3.3/Simmy-0.3.3-x64.msi"
    valid_sums = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/SHA256SUMS.txt"
    cdn_url = "https://objects.githubusercontent.com/github-production-release-asset/Simmy-0.4.0-x64.msi"

    # 1. Mismatched filename in URL rejected before any HTTP call
    called: list[str] = []

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        called.append(str(request.url))
        return httpx.Response(200)

    async def run_bad_name() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_if_called)) as client:
            with pytest.raises(UpdateCheckError, match="does not match expected"):
                await download_verified_msi(
                    wrong_ver_msi,
                    valid_sums,
                    "0.4.0",
                    dest_dir=tmp_path / "wrongname",
                    http_client=client,
                    disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                    channel_info=_make_channel("msi"),
                )

    asyncio.run(run_bad_name())
    assert called == []

    # 2. expected_sha256 mismatch vs SHA256SUMS.txt fails closed before MSI download
    msi_downloaded = {"hit": False}

    def mismatch_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        assert request.headers.get("accept-encoding") == "identity"
        if url == valid_sums:
            return httpx.Response(200, text=f"{msi_sha}  Simmy-0.4.0-x64.msi\n")
        msi_downloaded["hit"] = True
        return httpx.Response(200, content=msi_bytes)

    async def run_sha_mismatch() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(mismatch_handler)) as client:
            with pytest.raises(UpdateCheckError, match="mismatch between release metadata and SHA256SUMS.txt"):
                await download_verified_msi(
                    valid_msi,
                    valid_sums,
                    "0.4.0",
                    expected_sha256="1" * 64,
                    dest_dir=tmp_path / "shamismatch",
                    http_client=client,
                    disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                    channel_info=_make_channel("msi"),
                )

    asyncio.run(run_sha_mismatch())
    assert msi_downloaded["hit"] is False

    # 3. Case-insensitive expected_sha256 match + Accept-Encoding: identity on every hop
    seen_encodings: list[tuple[str, str | None]] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_encodings.append((url, request.headers.get("accept-encoding")))
        if url == valid_sums:
            return httpx.Response(200, text=f"{msi_sha}  Simmy-0.4.0-x64.msi\n")
        if url in (valid_msi, generic_msi):
            return httpx.Response(302, headers={"Location": cdn_url})
        if url == cdn_url:
            return httpx.Response(200, content=msi_bytes, headers={"Content-Length": str(len(msi_bytes))})
        return httpx.Response(404)

    async def run_ok() -> tuple[Path, Path]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
            p1 = await download_verified_msi(
                valid_msi,
                valid_sums,
                "0.4.0",
                expected_sha256=msi_sha.upper(),
                dest_dir=tmp_path / "ok1",
                http_client=client,
                disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                channel_info=_make_channel("msi"),
            )
            p2 = await download_verified_msi(
                generic_msi,
                valid_sums,
                "0.4.0",
                expected_sha256=msi_sha,
                dest_dir=tmp_path / "ok2",
                http_client=client,
                disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                channel_info=_make_channel("msi"),
            )
            return p1, p2

    p1, p2 = asyncio.run(run_ok())
    assert p1.read_bytes() == msi_bytes
    assert p2.name == "Simmy-0.4.0-x64.msi"
    assert p2.read_bytes() == msi_bytes
    assert len(seen_encodings) == 6
    assert all(enc == "identity" for _u, enc in seen_encodings)


def test_feed_429_fallback_and_slow_trickle_deadline_timeout(tmp_path: Path):
    # 1. HTTP 429 on primary falls back cleanly to FALLBACK_FEED_URL
    seen_429: list[str] = []

    def handler_429(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_429.append(url)
        if url == PRIMARY_FEED_URL:
            return httpx.Response(429, text="Too Many Requests")
        return httpx.Response(200, json=_sample_feed("v0.4.0"))

    async def run_429() -> uc.UpdateCheckResult:
        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("msi"),
            state_store=UpdateStateStore(tmp_path / "state-429.json"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_429)) as client:
            return await checker.check(manual=True, http_client=client, now=2_000.0)

    res_429 = asyncio.run(run_429())
    assert res_429.status == "available"
    assert res_429.feed_url == FALLBACK_FEED_URL
    assert seen_429 == [PRIMARY_FEED_URL, FALLBACK_FEED_URL]

    # 2. Slow-trickle MSI stream aborts at wall-clock deadline and leaves zero .part files
    class _SlowTrickleStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield MSI_CFBF_MAGIC
            for _ in range(50):
                await asyncio.sleep(0.03)
                yield b"\x00" * 16

        async def aclose(self) -> None:
            return None

    msi_url = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-0.4.0-x64.msi"
    sums_url = "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/SHA256SUMS.txt"
    trickle_dir = tmp_path / "trickle"

    def trickle_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == sums_url:
            return httpx.Response(200, text=f"{'a' * 64}  Simmy-0.4.0-x64.msi\n")
        return httpx.Response(200, stream=_SlowTrickleStream())

    async def run_trickle() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(trickle_handler)) as client:
            with pytest.raises(UpdateCheckError, match="timed out"):
                await download_verified_msi(
                    msi_url,
                    sums_url,
                    "0.4.0",
                    dest_dir=trickle_dir,
                    http_client=client,
                    disk_free_fn=lambda _p: MIN_FREE_DISK_BYTES * 2,
                    channel_info=_make_channel("msi"),
                    total_timeout_s=0.08,
                )

    asyncio.run(run_trickle())
    assert list(trickle_dir.iterdir()) == []


def test_handoff_script_system32_msiexec_trailing_backslash_and_null_exitcode_guard():
    script = build_msi_handoff_script(
        msi_path=r"C:\Work\Alice\AppData\Local\Simmy\updates\Simmy-0.4.0-x64.msi",
        current_pid=1234,
        relaunch_exe=r"C:\Work\Alice\AppData\Local\Programs\Simmy\brain\python\pythonw.exe",
        work_dir=r"C:\Work\Alice\AppData\Local\Programs\Simmy",
        log_path=r"C:\Work\Alice\AppData\Local\Simmy\updates\upgrade.log",
    )
    assert "(Join-Path $env:SystemRoot 'System32\\msiexec.exe')" in script
    assert "'msiexec.exe'" not in script
    assert "$null -ne $Proc -and $null -ne $Proc.ExitCode" in script

    # Rejects trailing backslash and ASCII control characters
    with pytest.raises(UpdateCheckError, match="trailing backslash"):
        build_msi_handoff_script(r"C:\Work\Alice\dir\\", 100, "pythonw.exe", ".", "a.log")
    with pytest.raises(UpdateCheckError, match="trailing backslash"):
        build_msi_handoff_script("a.msi", 100, "pythonw.exe", r"C:\Work\Alice\\", "a.log")
    for bad_ctrl in ("a\x07b.msi", "a\x7fb.msi", "a\tb.msi", "a.msi\n"):
        with pytest.raises(UpdateCheckError, match="control"):
            build_msi_handoff_script(bad_ctrl, 100, "pythonw.exe", ".", "a.log")


def test_concurrent_dismiss_version_preserved_across_update_check_and_single_load(tmp_path: Path):
    store = UpdateStateStore(tmp_path / "race_state.json")
    load_count = {"n": 0}
    orig_load = store.load

    def counting_load() -> UpdateState:
        load_count["n"] += 1
        return orig_load()

    store.load = counting_load  # type: ignore[method-assign]

    def handler_200(_request: httpx.Request) -> httpx.Response:
        # Simulate user clicking "Skip v0.4.0" while HTTP GET is in flight.
        store.dismiss_version("0.4.0")
        return httpx.Response(200, json=_sample_feed("v0.4.0"), headers={"ETag": '"etag-race"'})

    async def run() -> None:
        checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=_make_channel("msi"),
            state_store=store,
        )
        # 1. Throttled path after initial load must only load state ONCE
        store.save(UpdateState(last_checked_at=9_995.0, last_available_version="0.4.0"))
        load_count["n"] = 0
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_200)) as client:
            r_throttled = await checker.check(manual=True, http_client=client, now=10_000.0)
            assert r_throttled.status == "throttled"
            assert load_count["n"] == 1

            # 2. Concurrent dismiss_version during 200 OK is preserved atomically
            r_200 = await checker.check(manual=True, http_client=client, now=10_100.0)
            assert r_200.status == "available"
            assert r_200.dismissed is True
            assert orig_load().dismissed_version == "0.4.0"

            # 3. Concurrent dismiss_version during 304 Not Modified is also preserved
            def handler_304(_request: httpx.Request) -> httpx.Response:
                store.dismiss_version("0.5.0")
                return httpx.Response(304, headers={"ETag": '"etag-race"'})

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler_304)) as client_304:
                r_304 = await checker.check(manual=True, http_client=client_304, now=10_200.0)
                assert r_304.status == "available"
                assert r_304.not_modified is True
                assert orig_load().dismissed_version == "0.5.0"

    asyncio.run(run())


def test_portable_zip_precedence_over_msi_registry_and_install_location_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    non_git = tmp_path / "no-git"
    non_git.mkdir()

    portable_root = tmp_path / "SimmyPortable"
    portable_exe = portable_root / "brain" / "python" / "pythonw.exe"
    portable_exe.parent.mkdir(parents=True)
    portable_exe.write_bytes(b"")
    (portable_root / "Simmy.cmd").write_text("@echo off\n", encoding="ascii")

    # Portable ZIP with Simmy.cmd MUST be detected as "portable" even if HKCU has an MSI entry.
    info = detect_install_channel(
        executable=portable_exe,
        repo_root=non_git,
        msix_checker=lambda: False,
        has_msi_uninstall=lambda: True,
    )
    assert info.channel == "portable"
    assert info.can_auto_install is False
    assert info.install_root == str(portable_root)

    # Verify _has_msi_uninstall_entry matches InstallLocation when expected_install_root is given
    class FakeKey:
        def __init__(self, values: dict[str, str] | None = None, subkeys: list[str] | None = None) -> None:
            self.values = values or {}
            self.subkeys = subkeys or []

        def __enter__(self) -> FakeKey:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    entries = {
        "{GUID-SIMMY}": {
            "DisplayName": "Simmy",
            "InstallLocation": r"C:\Work\Alice\AppData\Local\Programs\Simmy\\",
        }
    }

    class FakeWinreg:
        HKEY_CURRENT_USER = object()

        @staticmethod
        def OpenKey(_root: Any, sub_key: str) -> FakeKey:
            if sub_key in entries:
                return FakeKey(values=entries[sub_key])
            return FakeKey(subkeys=list(entries.keys()))

        @staticmethod
        def EnumKey(key: FakeKey, idx: int) -> str:
            if idx >= len(key.subkeys):
                raise OSError("no more items")
            return key.subkeys[idx]

        @staticmethod
        def QueryValueEx(key: FakeKey, name: str) -> tuple[str, int]:
            if name not in key.values:
                raise OSError("missing value")
            return key.values[name], 1

    monkeypatch.setattr(uc.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winreg", FakeWinreg)  # type: ignore[arg-type]

    assert uc._has_msi_uninstall_entry(r"C:\Work\Alice\AppData\Local\Programs\Simmy") is True
    assert uc._has_msi_uninstall_entry(r"c:/work/alice/appdata/local/programs/simmy/") is True
    assert uc._has_msi_uninstall_entry(r"D:\Portable\Simmy") is False
    assert uc._has_msi_uninstall_entry(None) is True


# -------------------------------------------- 7. Static hygiene & SDLC checks
def test_update_checker_source_hygiene_and_dependency_policy():
    for rel in (Path("src/simmy/update_checker.py"), Path("tests/test_update_checker.py")):
        raw = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert raw.isascii(), f"{rel} must be pure ASCII (zero em/en-dashes)"
        assert "\u2014" not in raw and "\u2013" not in raw

    src_path = REPO_ROOT / "src" / "simmy" / "update_checker.py"
    src = src_path.read_text(encoding="utf-8")
    assert "ctypes.windll" not in src, "must use dedicated ctypes.WinDLL, never global ctypes.windll"

    tree = ast.parse(src)
    allowed_third_party = {"httpx", "certifi"}
    stdlib_names = set(sys.stdlib_module_names) | {"winreg"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top in stdlib_names or top in allowed_third_party, f"disallowed import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                top = node.module.split(".", 1)[0]
                assert top in stdlib_names or top in allowed_third_party, f"disallowed import: {node.module}"
