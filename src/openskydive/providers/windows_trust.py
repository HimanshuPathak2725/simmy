"""Fail-closed Windows ACL checks for trusted local executables.

The ChatGPT provider starts the user's Codex CLI as a subprocess with a reduced
environment and its shell/tools disabled. Before doing so, verify that the
executable and the directory containing it cannot be replaced by an untrusted
principal. This is the Windows ACL equivalent of the POSIX owner/mode check in
``chatgpt.py``. No third-party Windows package is required.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x1
_DACL_SECURITY_INFORMATION = 0x4
_ACL_SIZE_INFORMATION = 2

_TRUSTED_SIDS = {
    "S-1-5-18",  # Local System
    "S-1-5-32-544",  # Built-in Administrators
}

# Rights that can modify a file, its DACL/owner, or replace a child in a
# directory. Generic and maximum-allowed bits are treated as write access.
_WRITE_MASK = (
    0x00000002  # FILE_WRITE_DATA / FILE_ADD_FILE
    | 0x00000004  # FILE_APPEND_DATA / FILE_ADD_SUBDIRECTORY
    | 0x00000010  # FILE_WRITE_EA
    | 0x00000040  # FILE_DELETE_CHILD
    | 0x00000100  # FILE_WRITE_ATTRIBUTES
    | 0x00010000  # DELETE
    | 0x00040000  # WRITE_DAC
    | 0x00080000  # WRITE_OWNER
    | 0x02000000  # MAXIMUM_ALLOWED
    | 0x10000000  # GENERIC_ALL
    | 0x40000000  # GENERIC_WRITE
)

_ALLOW_ACE_TYPES = {0, 5, 9, 11}  # allow, object allow, callback allow, callback object allow
_DENY_ACE_TYPES = {1, 6, 10, 12}
_NON_ACCESS_ACE_TYPES = {2, 7, 13, 15, 17, 18, 19, 20, 21}


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]


class _TokenUser(ctypes.Structure):
    _fields_ = [("user", _SidAndAttributes)]


class _AclSizeInformation(ctypes.Structure):
    _fields_ = [
        ("ace_count", wintypes.DWORD),
        ("acl_bytes_in_use", wintypes.DWORD),
        ("acl_bytes_free", wintypes.DWORD),
    ]


def _apis():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    kernel32.OpenProcessToken.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetAce.restype = wintypes.BOOL
    return kernel32, advapi32


def _sid_string(advapi32, kernel32, sid: ctypes.c_void_p) -> str:
    rendered = ctypes.c_void_p()
    if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(rendered)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.wstring_at(rendered.value)
    finally:
        kernel32.LocalFree(rendered)


def _current_user_sid() -> str:
    kernel32, advapi32 = _apis()
    token = wintypes.HANDLE()
    if not kernel32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD()
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise ctypes.WinError(ctypes.get_last_error())
        data = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, _TOKEN_USER, data, needed.value, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        user = ctypes.cast(data, ctypes.POINTER(_TokenUser)).contents
        return _sid_string(advapi32, kernel32, user.user.sid)
    finally:
        kernel32.CloseHandle(token)


def checks_available() -> bool:
    """Whether the native token and SID APIs needed for ACL checks work."""
    try:
        _current_user_sid()
    except (AttributeError, OSError, TypeError, ValueError):
        return False
    return True


def _ace_sid_offset(ace_address: int, ace_type: int) -> int:
    # ACCESS_ALLOWED_ACE and callback ACE: header + access mask, then SID.
    sid_offset = 8
    if ace_type in (5, 11):  # object ACEs also contain flags and optional GUIDs
        object_flags = ctypes.c_uint32.from_address(ace_address + 8).value
        sid_offset = 12 + (16 if object_flags & 1 else 0) + (16 if object_flags & 2 else 0)
    return sid_offset


def _safe_acl(path: Path) -> bool:
    """True only when trusted owners and principals control path modifications."""
    try:
        kernel32, advapi32 = _apis()
        user_sid = _current_user_sid()
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        result = advapi32.GetNamedSecurityInfoW(
            str(path),
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(owner),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(descriptor),
        )
        if result:
            raise OSError(result, "GetNamedSecurityInfoW failed", str(path))
        try:
            owner_sid = _sid_string(advapi32, kernel32, owner)
            if owner_sid not in ({user_sid} | _TRUSTED_SIDS):
                return False
            # A NULL DACL grants full access to everyone; fail closed.
            if not dacl.value:
                return False
            info = _AclSizeInformation()
            if not advapi32.GetAclInformation(dacl, ctypes.byref(info), ctypes.sizeof(info), _ACL_SIZE_INFORMATION):
                raise ctypes.WinError(ctypes.get_last_error())
            for index in range(info.ace_count):
                ace = ctypes.c_void_p()
                if not advapi32.GetAce(dacl, index, ctypes.byref(ace)):
                    raise ctypes.WinError(ctypes.get_last_error())
                address = ace.value
                ace_type = ctypes.c_ubyte.from_address(address).value
                if ace_type in _DENY_ACE_TYPES or ace_type in _NON_ACCESS_ACE_TYPES:
                    continue
                if ace_type not in _ALLOW_ACE_TYPES:
                    return False  # unknown ACE semantics must not authorize a launch
                mask = ctypes.c_uint32.from_address(address + 4).value
                if not mask & _WRITE_MASK:
                    continue
                sid_offset = _ace_sid_offset(address, ace_type)
                principal_sid = _sid_string(advapi32, kernel32, ctypes.c_void_p(address + sid_offset))
                if principal_sid not in ({user_sid} | _TRUSTED_SIDS):
                    return False
            return True
        finally:
            if descriptor.value:
                kernel32.LocalFree(descriptor)
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def safe_owner(path: Path) -> bool:
    """Windows implementation of the provider's executable trust predicate."""
    return _safe_acl(path)
