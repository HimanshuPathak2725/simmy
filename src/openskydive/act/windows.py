"""Live input injection on Windows via SendInput (ctypes, no new dependencies).

Every event carries OUR_TAG in dwExtraInfo so the low-level input hook can
tell agent input from real user input, like kCGEventSourceUserData on macOS.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import time
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path

from .._win32 import OUR_TAG, ensure_dpi_aware
from .events import OSEvent

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, OUR_TAG)
    return inp


def _key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki = KEYBDINPUT(vk, scan, flags, 0, OUR_TAG)
    return inp


def normalize_absolute(x: float, y: float, left: int, top: int, width: int, height: int) -> tuple[int, int]:
    """Virtual-screen pixel -> SendInput ABSOLUTE 0..65535 coordinates."""

    def axis(value: float, origin: int, span: int) -> int:
        if span <= 1:
            return 0
        scaled = round((value - origin) * 65535 / (span - 1))
        return max(0, min(65535, int(scaled)))

    return axis(x, left, width), axis(y, top, height)


# Canonical key names from act/keys.py -> Windows virtual-key codes.
VK_NAMES: dict[str, int] = {}
for _ch in "abcdefghijklmnopqrstuvwxyz":
    VK_NAMES[_ch] = ord(_ch.upper())
for _ch in "0123456789":
    VK_NAMES[_ch] = ord(_ch)
VK_NAMES.update(
    {
        "=": 0xBB,
        "+": 0xBB,
        "-": 0xBD,
        "[": 0xDB,
        "]": 0xDD,
        "'": 0xDE,
        ";": 0xBA,
        "\\": 0xDC,
        ",": 0xBC,
        "/": 0xBF,
        ".": 0xBE,
        "`": 0xC0,
        "return": 0x0D,
        "tab": 0x09,
        "space": 0x20,
        "delete": 0x08,
        "escape": 0x1B,
        "forwarddelete": 0x2E,
        "home": 0x24,
        "end": 0x23,
        "pageup": 0x21,
        "pagedown": 0x22,
        "left": 0x25,
        "up": 0x26,
        "right": 0x27,
        "down": 0x28,
        "help": 0x2F,
        "capslock": 0x14,
        "f1": 0x70,
        "f2": 0x71,
        "f3": 0x72,
        "f4": 0x73,
        "f5": 0x74,
        "f6": 0x75,
        "f7": 0x76,
        "f8": 0x77,
        "f9": 0x78,
        "f10": 0x79,
        "f11": 0x7A,
        "f12": 0x7B,
        "volumeup": 0xAF,
        "volumedown": 0xAE,
        "mute": 0xAD,
        "mediastop": 0xB2,
        # Meta/Super is called cmd in the shared grammar; option is Alt.
        "cmd": 0x5B,
        "shift": 0xA0,
        "option": 0xA4,
        "control": 0xA2,
        "rightcmd": 0x5C,
        "rightshift": 0xA1,
        "rightoption": 0xA5,
        "rightcontrol": 0xA3,
    }
)

EXTENDED_VKS = frozenset(
    {0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x90, 0x2C, 0x91, 0x5B, 0x5C, 0xA3, 0xA5, 0xB2}
)

BUTTON_DOWN = {"left": MOUSEEVENTF_LEFTDOWN, "right": MOUSEEVENTF_RIGHTDOWN, "middle": MOUSEEVENTF_MIDDLEDOWN}
BUTTON_UP = {"left": MOUSEEVENTF_LEFTUP, "right": MOUSEEVENTF_RIGHTUP, "middle": MOUSEEVENTF_MIDDLEUP}


@lru_cache(maxsize=1)
def packaged_apps() -> dict[str, str]:
    """Index Windows Store apps that have no .lnk file or executable on PATH."""
    root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    powershell = root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    # Fixed query only. Voice and model text never enter a shell command.
    query = (
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n"
        "ConvertTo-Json -Compress -InputObject @(Get-StartApps | Select-Object Name,AppID)"
    )
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", query],
        capture_output=True,
        timeout=10,
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    ids: dict[str, set[str]] = {}
    for item in json.loads(result.stdout):
        app_id = item.get("AppID", "")
        if re.fullmatch(r"[\w.-]+_[\w]+![\w.-]+", app_id):
            ids.setdefault(item["Name"].strip().casefold(), set()).add(app_id)
    return {name: next(iter(values)) for name, values in ids.items() if len(values) == 1}


def open_windows_app(name: str) -> None:
    """Launch an app by exact Start-menu shortcut or executable name."""
    app_name = name.strip()
    if not app_name or len(app_name) > 100 or any(ch in app_name for ch in '\\/:"<>|?*'):
        raise ValueError("open expects an app name, not a path or command")
    apps = {
        "notepad": "notepad.exe",
        "notepad.exe": "notepad.exe",
        "calculator": "calc.exe",
        "calc": "calc.exe",
        "paint": "mspaint.exe",
        "mspaint": "mspaint.exe",
        "file explorer": "explorer.exe",
        "explorer": "explorer.exe",
    }
    canonical = app_name.casefold()
    canonical = {
        "whats app": "whatsapp",
        "what's app": "whatsapp",
        "whatsapp desktop": "whatsapp",
        "browser": "google chrome",
        "chrome": "google chrome",
        "edge": "microsoft edge",
        "vs code": "visual studio code",
        "vscode": "visual studio code",
    }.get(canonical, canonical)
    exe = apps.get(canonical)
    if canonical == "whatsapp":
        # AppsFolder activation can leave the Store app hidden in the
        # notification area. Its bare protocol restores the main window.
        try:
            os.startfile("whatsapp:")
            return
        except OSError:
            pass  # Older installs may only register a Start menu entry.
    if exe is None:
        # Resolve the user's exact app label to a shortcut installed in one of
        # the standard Start-menu folders. No arguments or command text pass
        # through to the shortcut resolver.
        roots = [
            Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
            Path(os.environ.get("ProgramData", r"C:\ProgramData"))
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs",
        ]
        shortcut = next(
            (p for root in roots if root.is_dir() for p in root.rglob("*.lnk") if p.stem.casefold() == canonical),
            None,
        )
        if shortcut is not None:
            os.startfile(str(shortcut))  # type: ignore[attr-defined]  # Windows shell opens this installed shortcut.
            return
        try:
            app_id = packaged_apps().get(canonical)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise OSError("Windows could not list installed Store apps") from exc
        if app_id:
            os.startfile("shell:AppsFolder\\" + app_id)
            return
        # Never fall back to PATH or the current directory: an arbitrary name
        # must not be able to start a shell or a planted executable.
        raise FileNotFoundError(f"could not find app {app_name!r}; use its exact Start-menu name")
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    candidate = system_root / ("explorer.exe" if exe == "explorer.exe" else "System32/" + exe)
    if not candidate.is_file():
        raise FileNotFoundError(f"could not find app {app_name!r}")
    subprocess.Popen([str(candidate)], shell=False, close_fds=True)


def close_windows_app(name: str) -> None:
    """Ask one visible matching app window to close, preserving normal save prompts."""
    app_name = name.strip()
    if not app_name or len(app_name) > 100 or any(ch in app_name for ch in "\\/:"):
        raise ValueError("close expects an app name, not a path or command")
    aliases = {
        "notepad": {"notepad.exe"},
        "notepad.exe": {"notepad.exe"},
        "calculator": {"calculator.exe", "calculatorapp.exe"},
        "calc": {"calculator.exe", "calculatorapp.exe"},
        "paint": {"mspaint.exe"},
        "mspaint": {"mspaint.exe"},
        "file explorer": {"explorer.exe"},
        "explorer": {"explorer.exe"},
        "chrome": {"chrome.exe"},
        "google chrome": {"chrome.exe"},
        "microsoft edge": {"msedge.exe"},
        "edge": {"msedge.exe"},
        "firefox": {"firefox.exe"},
        "visual studio code": {"code.exe"},
        "vscode": {"code.exe"},
        "word": {"winword.exe"},
        "microsoft word": {"winword.exe"},
        "excel": {"excel.exe"},
        "powerpoint": {"powerpnt.exe"},
        "spotify": {"spotify.exe"},
        "whatsapp": {"whatsapp.exe", "whatsapp.root.exe"},
        "whats app": {"whatsapp.exe", "whatsapp.root.exe"},
    }
    expected = aliases.get(app_name.casefold(), set())
    if not expected:
        raise ValueError(f"close does not support {app_name!r}")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND

    def process_name(hwnd) -> str:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).casefold()
            return ""
        finally:
            kernel32.CloseHandle(handle)

    matches = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        title = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title, length + 1)
        if not title.value:
            return True
        image = process_name(hwnd)
        if image == "explorer.exe":
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls, len(cls))
            if cls.value not in {"CabinetWClass", "ExploreWClass"}:
                return True
        if image in expected:
            matches.append(hwnd)
        return True

    user32.EnumWindows(callback_type(visit), 0)
    if not matches:
        raise FileNotFoundError(f"no visible {app_name!r} window was found")
    # Prefer the window the user is looking at when the app has several.
    foreground = user32.GetForegroundWindow()
    target = foreground if foreground in matches else matches[0]
    if not user32.PostMessageW(target, 0x0010, 0, 0):  # WM_CLOSE preserves save prompts.
        raise ctypes.WinError(ctypes.get_last_error())


class _GUIThreadInfo(ctypes.Structure):
    _fields_ = (
        [("size", wintypes.DWORD), ("flags", wintypes.DWORD)]
        + [(field, wintypes.HWND) for field in ("active", "focus", "capture", "menu", "move", "caret")]
        + [("rect", wintypes.RECT)]
    )


def _editor_message(hwnd: int, message: int, param=0, data=None) -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    result = ctypes.c_size_t()
    if not user32.SendMessageTimeoutW(wintypes.HWND(hwnd), message, param, data, 2, 250, ctypes.byref(result)):
        raise OSError("Notepad did not acknowledge the request")
    return result.value


def focused_notepad(window: int = 0) -> tuple[int, int] | None:
    """Identify a Notepad window's active editor. Default to the foreground app."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    info = _GUIThreadInfo()
    info.size = ctypes.sizeof(info)
    thread = user32.GetWindowThreadProcessId(wintypes.HWND(window), None) if window else 0
    if not user32.GetGUIThreadInfo(thread, ctypes.byref(info)) or not info.active or not info.focus:
        return None
    if window and info.active != window:
        return None

    def class_name(hwnd):
        buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(wintypes.HWND(hwnd), buf, len(buf))
        return buf.value.casefold()

    if class_name(info.active) != "notepad" or class_name(info.focus) not in {"edit", "richeditd2dpt", "richedit50w"}:
        return None
    try:
        return info.focus, _editor_message(info.focus, 0x000E)  # WM_GETTEXTLENGTH
    except OSError:
        return None


def notepad_editors() -> dict[int, int]:
    """Map each visible Notepad window's active editor to its document length."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    editors = {}
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback
    def visit(window, _):
        hwnd = wintypes.HWND(window)
        name = ctypes.create_unicode_buffer(128)
        if user32.IsWindowVisible(hwnd) and user32.GetClassNameW(hwnd, name, len(name)) and name.value == "Notepad":
            editor = focused_notepad(window)
            if editor:
                editors[editor[0]] = editor[1]
        return True

    user32.EnumWindows(visit, 0)
    return editors


def write_blank_notepad(editor: int, text: str) -> None:
    """Target a new empty editor, even when Windows keeps another app in front."""
    if notepad_editors().get(editor) != 0:
        raise ValueError("The blank Notepad tab is no longer available")
    # EM_REPLACESEL supports Undo. No global keystrokes or clipboard changes.
    _editor_message(editor, 0x00C2, 1, ctypes.c_wchar_p(text))
    size = len(text.encode("utf-16-le")) // 2 + 1
    buf = ctypes.create_unicode_buffer(size)
    _editor_message(editor, 0x000D, size, buf)  # WM_GETTEXT
    if buf.value != text:
        raise ValueError("Could not verify the new document. Check Notepad before retrying.")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAncestor.restype = wintypes.HWND
    window = user32.GetAncestor(wintypes.HWND(editor), 2)  # GA_ROOT
    if window:
        user32.SetForegroundWindow(wintypes.HWND(window))


class WindowsBackend:
    name = "sendinput"

    def __init__(self) -> None:
        ensure_dpi_aware()
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self._user32.SendInput.restype = wintypes.UINT

    def _dispatch(self, inputs: list[INPUT]) -> None:
        if not inputs:
            return
        array = (INPUT * len(inputs))(*inputs)
        sent = self._user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
        if sent != len(inputs):
            err = ctypes.get_last_error()
            raise OSError(
                err or 1,
                f"SendInput failed ({sent}/{len(inputs)} events); the target window may be elevated (UIPI)",
            )

    def _virtual_screen(self) -> tuple[int, int, int, int]:
        metrics = self._user32.GetSystemMetrics
        return (
            metrics(SM_XVIRTUALSCREEN),
            metrics(SM_YVIRTUALSCREEN),
            metrics(SM_CXVIRTUALSCREEN),
            metrics(SM_CYVIRTUALSCREEN),
        )

    def _move_inputs(self, x: float, y: float) -> list[INPUT]:
        left, top, width, height = self._virtual_screen()
        nx, ny = normalize_absolute(x, y, left, top, width, height)
        return [_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)]

    def _vk_inputs(self, vk: int, up: bool) -> list[INPUT]:
        scan = int(self._user32.MapVirtualKeyW(vk, 0)) & 0xFF  # MAPVK_VK_TO_VSC
        flags = KEYEVENTF_KEYUP if up else 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        return [_key_input(vk=vk, scan=scan, flags=flags)]

    def post(self, e: OSEvent) -> None:
        if e.kind == "sleep":
            time.sleep(e.ms / 1000.0)
            return
        if e.kind in {"mouse_move", "mouse_drag", "mouse_down", "mouse_up", "scroll"}:
            inputs: list[INPUT] = []
            # Mouse down/up and scroll act at the cursor: position it first when
            # the event carries coordinates, matching QuartzBackend's placement.
            if e.x is not None and e.y is not None:
                inputs += self._move_inputs(e.x, e.y)
            if e.kind == "mouse_down":
                if e.button not in BUTTON_DOWN:
                    raise ValueError(f"unknown mouse button {e.button!r}")
                inputs.append(_mouse_input(BUTTON_DOWN[e.button]))
            elif e.kind == "mouse_up":
                if e.button not in BUTTON_UP:
                    raise ValueError(f"unknown mouse button {e.button!r}")
                inputs.append(_mouse_input(BUTTON_UP[e.button]))
            elif e.kind == "scroll":
                # OSEvent scroll deltas are CGEvent line units: vertical negative
                # = down (Windows wheel negative = down), horizontal positive =
                # left (Windows HWHEEL positive = right).
                if e.dy:
                    inputs.append(_mouse_input(MOUSEEVENTF_WHEEL, data=e.dy * WHEEL_DELTA))
                if e.dx:
                    inputs.append(_mouse_input(MOUSEEVENTF_HWHEEL, data=-e.dx * WHEEL_DELTA))
            self._dispatch(inputs)
            return
        if e.kind in {"key_down", "key_up"}:
            vk = VK_NAMES.get(e.key or "")  # already canonicalized by the parser
            if vk is None:
                raise ValueError(f"unavailable key on Windows: {e.key!r}")
            self._dispatch(self._vk_inputs(vk, up=e.kind == "key_up"))
            return
        if e.kind == "unicode":
            units = (e.text or "").encode("utf-16-le")
            inputs = []
            for i in range(0, len(units), 2):
                code_unit = units[i] | (units[i + 1] << 8)
                inputs.append(_key_input(scan=code_unit, flags=KEYEVENTF_UNICODE))
                inputs.append(_key_input(scan=code_unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
            self._dispatch(inputs)
            if inputs:
                time.sleep(0.004)
            return
        raise ValueError(f"unknown event kind {e.kind}")
