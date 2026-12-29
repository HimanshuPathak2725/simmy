"""Universal SAC-pure full-duplex Windows audio engine & active-only physical takeover hooks.

Zero third-party dependencies (stdlib only: ``ctypes``, ``collections``, ``json``,
``math``, ``os``, ``pathlib``, ``re``, ``struct``, ``sys``, ``tempfile``, ``threading``,
``time``) — 100% Windows 11 Smart App Control Enforce-mode compatible.

Imports cleanly on Linux/macOS so ALL WinSDK COM ABI layouts, mock-COM dispatch,
pre-roll ring buffer, backchannel/barge-in classification, crash-safe per-PID
volume ducking, AEC-to-WASAPI failover, IMMNotificationClient hot-swap, 32-bit
``GetLastInputInfo`` rollover, optical-jitter deadband, and active-only takeover
hook tests run offline with 0 skips.

Architecture:
1. Official WinSDK COM GUIDs, structs (``PROPERTYKEY``, ``PROPVARIANT``,
   ``WAVEFORMATEX``, ``DMO_MEDIA_TYPE``, ``DMO_OUTPUT_DATA_BUFFER``,
   ``LASTINPUTINFO``, ``POINT``, ``MSLLHOOKSTRUCT``, ``KBDLLHOOKSTRUCT``),
   and 0-based vtable slot constants verified against Windows SDK headers
   (``wmcodecdsp.h``, ``mediaobj.h``, ``mmdeviceapi.h``, ``audioclient.h``,
   ``audiopolicy.h``, ``propsys.h``, ``mmreg.h``, ``winuser.h``).
2. ``PreRollRingBuffer`` — bounded 300 ms (15 x 20 ms = 9,600 B) 16 kHz mono
   PCM16 sliding ring buffer for lossless speech-onset pre-roll.
3. ``BackchannelFilter`` & ``BargeInAction`` — 3-frame VAD soft-ducking (15% TTS
   within < 100 ms) plus < 900 ms backchannel restoration vs hard stop-word /
   server-interrupted barge-in.
4. ``ProcessVolumeDucker`` — crash-safe reversible per-PID ``ISimpleAudioVolume``
   ducking with atomic fsync'd JSON persistence BEFORE any volume mutation,
   ``(pid, create_time)`` PID-reuse protection, user-override preservation, and
   startup crash recovery.
5. ``FullDuplexAudioEngine`` — dedicated ``COINIT_MULTITHREADED`` (MTA) worker
   running ``CLSID_CWMAudioAEC`` primary capture alongside a mandatory 40 ms
   ``AUDCLNT_BUFFERFLAGS_SILENT`` WASAPI keepalive stream, automatic failover to
   shared-mode WASAPI ``IAudioCaptureClient``, lock-free signal-only
   ``IMMNotificationClient`` device hot-swap, and ``enumerate_audio_devices()``.
6. Active-only ``PhysicalTakeoverHook`` (``WH_MOUSE_LL`` + ``WH_KEYBOARD_LL``),
   ``OpticalJitterFilter`` (>= 12 px / >= 80 ms deadband), and wrap-safe 32-bit
   ``compute_idle_ms()`` / ``idle_ms_since_last_input()`` / ``should_yield_to_human()``.
"""

from __future__ import annotations

import array
import contextlib
import ctypes
import json
import logging
import math
import os
import queue
import re
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ._win32 import OUR_TAG
from .win_cred import local_dir
from .win_wic import (
    CLSCTX_INPROC_SERVER,
    COINIT_MULTITHREADED,
    GUID,
    RPC_E_CHANGED_MODE,
    S_FALSE,
    S_OK,
)

log = logging.getLogger("simmy.win_audio")

IS_WIN = sys.platform == "win32"

# ===========================================================================
# 1. Exact WinSDK Constants, COM GUIDs, Structs & 0-Based Vtable Slots
# ===========================================================================

# Audio framing & WASAPI / AEC constants
AEC_SAMPLE_RATE = 16_000
AEC_CHANNELS = 1
AEC_BITS_PER_SAMPLE = 16
FRAME_MS = 20
FRAME_BYTES = 640  # 16,000 Hz * 2 bytes * 0.02 s

KEEPALIVE_MS = 40
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AudioCategory_Communications = 3

# MMDevice / Audio API enumerations
eRender = 0
eCapture = 1
eAll = 2
eConsole = 0
eMultimedia = 1
eCommunications = 2
DEVICE_STATE_ACTIVE = 0x00000001
STGM_READ = 0x00000000
CLSCTX_ALL = 0x17
WAVE_FORMAT_PCM = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE
SINGLE_CHANNEL_AEC = 0

# COM / DMO / WASAPI HRESULTs (signed 32-bit)
E_NOINTERFACE = -2147467262  # 0x80004002
E_POINTER = -2147467261  # 0x80004003
E_INVALIDARG = -2147024809  # 0x80070057
DMO_NO_ACTIVE_RENDER_STREAM = -2016673782  # 0x87CC000A signed 32-bit
AUDCLNT_E_DEVICE_INVALIDATED = -2004287484  # 0x88890004
AUDCLNT_S_BUFFER_EMPTY = 0x08890001

# PROPVARIANT type tags & VARIANT_BOOL values (VARIANT_TRUE is ALWAYS -1, NEVER 1)
VT_EMPTY = 0
VT_I4 = 3
VT_BOOL = 11
VT_LPWSTR = 31
VARIANT_TRUE = -1
VARIANT_FALSE = 0

# Win32 low-level hook & input constants
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN = 0x020B
WM_MOUSEHWHEEL = 0x020E
VK_ESCAPE = 0x1B
VK_F12 = 0x7B
LLMHF_INJECTED = 0x01
LLMHF_LOWER_IL_INJECTED = 0x02
LLKHF_LOWER_IL_INJECTED = 0x02
LLKHF_INJECTED = 0x10
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# Official Windows SDK COM CLSIDs & IIDs
IID_IUnknown = GUID.from_string("{00000000-0000-0000-c000-000000000046}")
CLSID_CWMAudioAEC = GUID.from_string("{745057c7-f353-4f2d-a7ee-58434477730e}")
IID_IMediaObject = GUID.from_string("{d8ad0f58-5494-4102-97c5-ec798e59bcf4}")
IID_IMediaBuffer = GUID.from_string("{59eff8b9-938c-4a26-82f2-95cb84cdc837}")
IID_IPropertyStore = GUID.from_string("{886d8eeb-8cf2-4446-8d02-cdba1dbdcf99}")
CLSID_MMDeviceEnumerator = GUID.from_string("{bcde0395-e52f-467c-8e3d-c4579291692e}")
IID_IMMDeviceEnumerator = GUID.from_string("{a95664d2-9614-4f35-a746-de8db63617e6}")
IID_IMMDevice = GUID.from_string("{d666063f-1587-4e43-81f1-b948e807363f}")
IID_IMMDeviceCollection = GUID.from_string("{0bd7a1be-7a1a-44db-8397-cc5392387b5e}")
IID_IMMNotificationClient = GUID.from_string("{7991eec9-7e89-4d85-8390-6c703cec60c0}")
IID_IAudioClient = GUID.from_string("{1cb9ad4c-dbfa-4c32-b178-c2f568a703b2}")
IID_IAudioRenderClient = GUID.from_string("{f294acfc-3146-4483-a7bf-addca7c260e2}")
IID_IAudioCaptureClient = GUID.from_string("{c8adbd64-e71e-48a0-a4de-185c395cd317}")
IID_IAudioSessionManager2 = GUID.from_string("{77aa99a0-1bd6-484f-8bc7-2c654c9a9b6f}")
IID_IAudioSessionEnumerator = GUID.from_string("{e2f5bb11-0570-40ca-acdd-3aa01277dee8}")
IID_IAudioSessionControl2 = GUID.from_string("{bfb7ff88-7239-4fc9-8fa2-07c950be9c6d}")
IID_ISimpleAudioVolume = GUID.from_string("{87ce5498-68d6-44e5-9215-6da47ef883d8}")

# DirectShow / DMO media type & KSDATAFORMAT subtype GUIDs
MEDIATYPE_Audio = GUID.from_string("{73647561-0000-0010-8000-00aa00389b71}")
MEDIASUBTYPE_PCM = GUID.from_string("{00000001-0000-0010-8000-00aa00389b71}")
FORMAT_WaveFormatEx = GUID.from_string("{05589f81-c356-11ce-bf01-00aa0055595a}")
KSDATAFORMAT_SUBTYPE_PCM = GUID.from_string("{00000001-0000-0010-8000-00aa00389b71}")
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = GUID.from_string("{00000003-0000-0010-8000-00aa00389b71}")
_KSDATAFORMAT_SUBTYPE_IEEE_FLOAT_BYTES = KSDATAFORMAT_SUBTYPE_IEEE_FLOAT.to_bytes()


# ------------------------------------------------------------ Win32/COM Structs


class PROPERTYKEY(ctypes.Structure):
    """20-byte Win32 COM PROPERTYKEY structure (fmtid: GUID + pid: DWORD)."""

    _fields_ = [
        ("fmtid", GUID),
        ("pid", ctypes.c_uint32),
    ]


class _PROPVARIANT_UNION(ctypes.Union):
    """Union payload of Win32 PROPVARIANT (16 bytes on x64, 8 bytes on x86)."""

    _fields_ = [
        ("lVal", ctypes.c_int32),
        ("ulVal", ctypes.c_uint32),
        ("boolVal", ctypes.c_int16),
        ("pwszVal", ctypes.c_void_p),
        ("pad", ctypes.c_void_p * 2),
    ]


class PROPVARIANT(ctypes.Structure):
    """Win32 COM PROPVARIANT structure (24 bytes on x64, 16 bytes on x86)."""

    _fields_ = [
        ("vt", ctypes.c_uint16),
        ("wReserved1", ctypes.c_uint16),
        ("wReserved2", ctypes.c_uint16),
        ("wReserved3", ctypes.c_uint16),
        ("val", _PROPVARIANT_UNION),
    ]


class WAVEFORMATEX(ctypes.Structure):
    """18-byte Win32 mmreg.h WAVEFORMATEX structure (explicitly 1-byte packed)."""

    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    """40-byte Win32 mmreg.h WAVEFORMATEXTENSIBLE structure (explicitly 1-byte packed)."""

    _pack_ = 1
    _fields_ = [
        ("Format", WAVEFORMATEX),
        ("wValidBitsPerSample", ctypes.c_uint16),
        ("dwChannelMask", ctypes.c_uint32),
        ("SubFormat", GUID),
    ]


class DMO_MEDIA_TYPE(ctypes.Structure):
    """Win32 mediaobj.h DMO_MEDIA_TYPE structure (natural alignment)."""

    _fields_ = [
        ("majortype", GUID),
        ("subtype", GUID),
        ("bFixedSizeSamples", ctypes.c_int32),
        ("bTemporalCompression", ctypes.c_int32),
        ("lSampleSize", ctypes.c_uint32),
        ("formattype", GUID),
        ("pUnk", ctypes.c_void_p),
        ("cbFormat", ctypes.c_uint32),
        ("pbFormat", ctypes.c_void_p),
    ]


class DMO_OUTPUT_DATA_BUFFER(ctypes.Structure):
    """Win32 mediaobj.h DMO_OUTPUT_DATA_BUFFER structure (32 bytes on x64)."""

    _fields_ = [
        ("pBuffer", ctypes.c_void_p),
        ("dwStatus", ctypes.c_uint32),
        ("rtTimestamp", ctypes.c_int64),
        ("rtTimelength", ctypes.c_int64),
    ]


class LASTINPUTINFO(ctypes.Structure):
    """8-byte Win32 winuser.h LASTINPUTINFO structure."""

    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("dwTime", ctypes.c_uint32),
    ]


class POINT(ctypes.Structure):
    """8-byte Win32 POINT structure."""

    _fields_ = [
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    """Win32 winuser.h MSLLHOOKSTRUCT structure (32 bytes on x64, natural alignment)."""

    _fields_ = [
        ("pt", POINT),
        ("mouseData", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    """Win32 winuser.h KBDLLHOOKSTRUCT structure (24 bytes on x64, natural alignment)."""

    _fields_ = [
        ("vkCode", ctypes.c_uint32),
        ("scanCode", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class FILETIME(ctypes.Structure):
    """8-byte Win32 FILETIME structure."""

    _fields_ = [
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    ]


class MSG(ctypes.Structure):
    """Win32 MSG structure for hook message pump."""

    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint32),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_uint32),
        ("pt", POINT),
    ]


# Official Windows SDK wmcodecdsp.h & functiondiscoverykeys_devpkey.h PROPERTYKEYs
_WMAAECMA_FMTID = GUID.from_string("{6f52c567-0360-4bd2-9617-ccbf1421c939}")
MFPKEY_WMAAECMA_SYSTEM_MODE = PROPERTYKEY(_WMAAECMA_FMTID, 2)
MFPKEY_WMAAECMA_DMO_SOURCE_MODE = PROPERTYKEY(_WMAAECMA_FMTID, 3)
MFPKEY_WMAAECMA_DEVICE_INDEXES = PROPERTYKEY(_WMAAECMA_FMTID, 4)
MFPKEY_WMAAECMA_FEATURE_MODE = PROPERTYKEY(_WMAAECMA_FMTID, 5)
MFPKEY_WMAAECMA_FEATR_NS = PROPERTYKEY(_WMAAECMA_FMTID, 8)
PKEY_Device_FriendlyName = PROPERTYKEY(GUID.from_string("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 14)

# Official 0-based COM Vtable slot indices (verified against WinSDK headers)
# IUnknown
VTABLE_UNKNOWN_QUERYINTERFACE = 0
VTABLE_UNKNOWN_ADDREF = 1
VTABLE_UNKNOWN_RELEASE = 2

# IMMDeviceEnumerator (mmdeviceapi.h)
VTABLE_MMDEV_ENUM_AUDIO_ENDPOINTS = 3
VTABLE_MMDEV_GET_DEFAULT_AUDIO_ENDPOINT = 4
VTABLE_MMDEV_GET_DEVICE = 5
VTABLE_MMDEV_REGISTER_ENDPOINT_NOTIFICATION = 6
VTABLE_MMDEV_UNREGISTER_ENDPOINT_NOTIFICATION = 7

# IMMDeviceCollection (mmdeviceapi.h)
VTABLE_MMDEVCOL_GET_COUNT = 3
VTABLE_MMDEVCOL_ITEM = 4

# IMMDevice (mmdeviceapi.h)
VTABLE_MMDEVICE_ACTIVATE = 3
VTABLE_MMDEVICE_OPEN_PROPERTY_STORE = 4
VTABLE_MMDEVICE_GET_ID = 5
VTABLE_MMDEVICE_GET_STATE = 6

# IMMNotificationClient (mmdeviceapi.h)
VTABLE_MMNOTIFY_ON_DEVICE_STATE_CHANGED = 3
VTABLE_MMNOTIFY_ON_DEVICE_ADDED = 4
VTABLE_MMNOTIFY_ON_DEVICE_REMOVED = 5
VTABLE_MMNOTIFY_ON_DEFAULT_DEVICE_CHANGED = 6
VTABLE_MMNOTIFY_ON_PROPERTY_VALUE_CHANGED = 7

# IAudioClient (audioclient.h)
VTABLE_AUDIOCLIENT_INITIALIZE = 3
VTABLE_AUDIOCLIENT_GET_BUFFER_SIZE = 4
VTABLE_AUDIOCLIENT_GET_STREAM_LATENCY = 5
VTABLE_AUDIOCLIENT_GET_CURRENT_PADDING = 6
VTABLE_AUDIOCLIENT_IS_FORMAT_SUPPORTED = 7
VTABLE_AUDIOCLIENT_GET_MIX_FORMAT = 8
VTABLE_AUDIOCLIENT_GET_DEVICE_PERIOD = 9
VTABLE_AUDIOCLIENT_START = 10
VTABLE_AUDIOCLIENT_STOP = 11
VTABLE_AUDIOCLIENT_RESET = 12
VTABLE_AUDIOCLIENT_SET_EVENT_HANDLE = 13
VTABLE_AUDIOCLIENT_GET_SERVICE = 14

# IAudioRenderClient (audioclient.h)
VTABLE_AUDIORENDER_GET_BUFFER = 3
VTABLE_AUDIORENDER_RELEASE_BUFFER = 4

# IAudioCaptureClient (audioclient.h)
VTABLE_AUDIOCAPTURE_GET_BUFFER = 3
VTABLE_AUDIOCAPTURE_RELEASE_BUFFER = 4
VTABLE_AUDIOCAPTURE_GET_NEXT_PACKET_SIZE = 5

# IAudioSessionManager2 / IAudioSessionEnumerator / IAudioSessionControl2 (audiopolicy.h)
VTABLE_AUDIOSESSIONMGR2_GET_SESSION_ENUMERATOR = 5
VTABLE_AUDIOSESSIONENUM_GET_COUNT = 3
VTABLE_AUDIOSESSIONENUM_GET_SESSION = 4
VTABLE_AUDIOSESSIONCTL2_GET_PROCESS_ID = 14
VTABLE_AUDIOSESSIONCTL2_IS_SYSTEM_SOUNDS = 15

# ISimpleAudioVolume (audiopolicy.h)
VTABLE_SIMPLEAUDIOVOL_SET_MASTER_VOLUME = 3
VTABLE_SIMPLEAUDIOVOL_GET_MASTER_VOLUME = 4
VTABLE_SIMPLEAUDIOVOL_SET_MUTE = 5
VTABLE_SIMPLEAUDIOVOL_GET_MUTE = 6

# IMediaObject (verified against Microsoft WinSDK mediaobj.h:
# 3=GetStreamCount, 4=GetInputStreamInfo, 5=GetOutputStreamInfo, 6=GetInputType,
# 7=GetOutputType, 8=SetInputType, 9=SetOutputType, 10=GetInputCurrentType,
# 11=GetOutputCurrentType, 12=GetInputSizeInfo, 13=GetOutputSizeInfo,
# 14=GetInputMaxLatency, 15=SetInputMaxLatency, 16=Flush, 17=Discontinuity,
# 18=AllocateStreamingResources, 19=FreeStreamingResources, 20=GetInputStatus,
# 21=ProcessInput, 22=ProcessOutput, 23=Lock)
VTABLE_MEDIAOBJECT_SET_OUTPUT_TYPE = 9
VTABLE_MEDIAOBJECT_FLUSH = 16
VTABLE_MEDIAOBJECT_ALLOCATE_STREAMING_RESOURCES = 18
VTABLE_MEDIAOBJECT_FREE_STREAMING_RESOURCES = 19
VTABLE_MEDIAOBJECT_PROCESS_OUTPUT = 22

# IMediaBuffer (mediaobj.h)
VTABLE_MEDIABUFFER_SET_LENGTH = 3
VTABLE_MEDIABUFFER_GET_MAX_LENGTH = 4
VTABLE_MEDIABUFFER_GET_BUFFER_AND_LENGTH = 5

# IPropertyStore (propsys.h)
VTABLE_PROPSTORE_GET_COUNT = 3
VTABLE_PROPSTORE_GET_AT = 4
VTABLE_PROPSTORE_GET_VALUE = 5
VTABLE_PROPSTORE_SET_VALUE = 6
VTABLE_PROPSTORE_COMMIT = 7


def make_propvariant_i4(val: int) -> PROPVARIANT:
    """Create a ``VT_I4`` ``PROPVARIANT`` containing signed 32-bit integer ``val``."""
    pv = PROPVARIANT()
    pv.vt = VT_I4
    pv.val.lVal = int(val)
    return pv


def make_propvariant_bool(flag: bool) -> PROPVARIANT:
    """Create a ``VT_BOOL`` ``PROPVARIANT`` using Win32 ``VARIANT_TRUE (-1)`` / ``VARIANT_FALSE (0)``."""
    pv = PROPVARIANT()
    pv.vt = VT_BOOL
    pv.val.boolVal = VARIANT_TRUE if bool(flag) else VARIANT_FALSE
    return pv


def make_pcm16_waveformat(
    sample_rate: int = AEC_SAMPLE_RATE,
    channels: int = AEC_CHANNELS,
    bits_per_sample: int = AEC_BITS_PER_SAMPLE,
) -> WAVEFORMATEX:
    """Build a ``WAVEFORMATEX`` for uncompressed PCM audio (default: 16 kHz mono 16-bit)."""
    sr = max(1, int(sample_rate))
    ch = max(1, int(channels))
    bps = max(8, int(bits_per_sample))
    block_align = ch * (bps // 8)
    wfx = WAVEFORMATEX()
    wfx.wFormatTag = WAVE_FORMAT_PCM
    wfx.nChannels = ch
    wfx.nSamplesPerSec = sr
    wfx.nBlockAlign = block_align
    wfx.nAvgBytesPerSec = sr * block_align
    wfx.wBitsPerSample = bps
    wfx.cbSize = 0
    return wfx


def is_waveformat_ieee_float(format_tag: int, subformat_bytes: bytes | None = None) -> bool:
    """Return True iff the WAVEFORMAT describes IEEE 32-bit float samples.

    Returns True ONLY for ``WAVE_FORMAT_IEEE_FLOAT (3)`` OR
    ``WAVE_FORMAT_EXTENSIBLE (0xFFFE)`` whose ``SubFormat`` GUID matches
    ``KSDATAFORMAT_SUBTYPE_IEEE_FLOAT``. Never assumes integer PCM
    ``WAVE_FORMAT_EXTENSIBLE`` streams (Bluetooth HFP / USB mics) are float.
    """
    tag = int(format_tag)
    if tag == WAVE_FORMAT_IEEE_FLOAT:
        return True
    if tag == WAVE_FORMAT_EXTENSIBLE and subformat_bytes is not None:
        return bytes(subformat_bytes) == _KSDATAFORMAT_SUBTYPE_IEEE_FLOAT_BYTES
    return False


def pack_aec_device_indexes(input_index: int = -1, output_index: int = -1) -> int:
    """Pack capture & render MMDevice collection indices for ``MFPKEY_WMAAECMA_DEVICE_INDEXES``.

    Per official WinSDK ``wmcodecdsp.h`` / Microsoft Learn specification (``VT_I4``):
    upper 16 bits = render/speaker/output device index, lower 16 bits = capture/mic/input
    device index; ``-1`` selects the system default device.
    """
    packed_u32 = ((int(output_index) & 0xFFFF) << 16) | (int(input_index) & 0xFFFF)
    return ctypes.c_int32(packed_u32).value


def pcm16_rms(pcm: bytes | bytearray | memoryview) -> float:
    """Compute normalized ``[0.0, 1.0]`` RMS amplitude for little-endian signed 16-bit PCM."""
    n = len(pcm) - (len(pcm) % 2)
    if n <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(bytes(pcm[:n]))
    if sys.byteorder != "little":
        samples.byteswap()
    total_sq = sum(s * s for s in samples)
    return min(1.0, math.sqrt(total_sq / len(samples)) / 32768.0)


def scale_pcm16_volume(pcm: bytes | bytearray | memoryview, gain: float) -> bytes:
    """Fast pure-Python volume scaling for little-endian signed 16-bit PCM.

    - Returns ``bytes(pcm)`` unchanged when ``gain >= 0.999``.
    - Returns silence of equal byte length when ``gain <= 0.001`` (or non-finite).
    - Scales samples and clamps defensively to ``[-32768, 32767]``.
    """
    raw = bytes(pcm)
    if not raw:
        return b""
    g = float(gain)
    if not math.isfinite(g) or g <= 0.001:
        return bytes(len(raw))
    if g >= 0.999:
        return raw
    n = len(raw) - (len(raw) % 2)
    if n <= 0:
        return raw
    samples = array.array("h")
    samples.frombytes(raw[:n])
    if sys.byteorder != "little":
        samples.byteswap()
    out = array.array("h", (max(-32768, min(32767, int(round(s * g)))) for s in samples))
    if sys.byteorder != "little":
        out.byteswap()
    scaled = out.tobytes()
    return scaled + raw[n:] if n < len(raw) else scaled


# ------------------------------------------------------------ COM / Win32 glue

_COM_FUNCTYPE: Any = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
_dll_cache: dict[str, Any] = {}


def _com_vtable_fn(obj_ptr: int, slot: int, restype: Any, *argtypes: Any) -> Any:
    """Bind COM vtable method at 0-based ``slot`` on an active COM interface pointer."""
    vtable_ptr = ctypes.cast(ctypes.c_void_p(obj_ptr), ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(ctypes.c_void_p(vtable_ptr), ctypes.POINTER(ctypes.c_void_p))[slot]
    if not fn_addr:
        raise RuntimeError(f"NULL COM vtable slot {slot}")
    proto = _COM_FUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_release(ptr: int | ctypes.c_void_p | None) -> None:
    """Safely invoke ``IUnknown::Release`` (slot 2) on a non-null COM pointer."""
    addr = ptr.value if isinstance(ptr, ctypes.c_void_p) else ptr
    if not addr:
        return
    with contextlib.suppress(Exception):
        fn = _com_vtable_fn(int(addr), VTABLE_UNKNOWN_RELEASE, ctypes.c_uint32)
        fn(ctypes.c_void_p(int(addr)))


def _com_query_interface(ptr: int, riid: GUID) -> int:
    """Invoke ``IUnknown::QueryInterface`` (slot 0). Returns new interface pointer or 0."""
    if not ptr:
        return 0
    out = ctypes.c_void_p()
    fn = _com_vtable_fn(
        ptr,
        VTABLE_UNKNOWN_QUERYINTERFACE,
        ctypes.c_int32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    )
    hr = int(fn(ctypes.c_void_p(ptr), ctypes.byref(riid), ctypes.byref(out)))
    if hr < 0 or not out.value:
        return 0
    return int(out.value)


def _load_win_dll(name: str, configure: Callable[[Any], Any]) -> Any:
    if sys.platform != "win32":
        return None
    if name in _dll_cache:
        return _dll_cache[name]
    try:
        win_dll: Any = ctypes.WinDLL  # type: ignore[attr-defined]
        dll = configure(win_dll(name, use_last_error=True))
    except OSError:
        dll = None
    _dll_cache[name] = dll
    return dll


def _configure_ole32(dll: Any) -> Any:
    dll.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    dll.CoInitializeEx.restype = ctypes.c_int32
    dll.CoUninitialize.argtypes = []
    dll.CoUninitialize.restype = None
    dll.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    dll.CoCreateInstance.restype = ctypes.c_int32
    dll.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    dll.CoTaskMemFree.restype = None
    dll.PropVariantClear.argtypes = [ctypes.POINTER(PROPVARIANT)]
    dll.PropVariantClear.restype = ctypes.c_int32
    return dll


def _configure_kernel32(dll: Any) -> Any:
    dll.GetTickCount.argtypes = []
    dll.GetTickCount.restype = ctypes.c_uint32
    dll.GetCurrentThreadId.argtypes = []
    dll.GetCurrentThreadId.restype = ctypes.c_uint32
    dll.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    dll.GetModuleHandleW.restype = ctypes.c_void_p
    dll.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int32, ctypes.c_uint32]
    dll.OpenProcess.restype = ctypes.c_void_p
    dll.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    dll.GetProcessTimes.restype = ctypes.c_int32
    dll.CloseHandle.argtypes = [ctypes.c_void_p]
    dll.CloseHandle.restype = ctypes.c_int32
    return dll


def _configure_user32(dll: Any) -> Any:
    dll.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
    dll.GetLastInputInfo.restype = ctypes.c_int32
    dll.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
    dll.SetWindowsHookExW.restype = ctypes.c_void_p
    dll.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
    dll.UnhookWindowsHookEx.restype = ctypes.c_int32
    dll.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t]
    dll.CallNextHookEx.restype = ctypes.c_ssize_t
    dll.GetMessageW.argtypes = [ctypes.POINTER(MSG), ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
    dll.GetMessageW.restype = ctypes.c_int
    dll.PeekMessageW.argtypes = [
        ctypes.POINTER(MSG),
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
    ]
    dll.PeekMessageW.restype = ctypes.c_int32
    dll.PostThreadMessageW.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_size_t, ctypes.c_ssize_t]
    dll.PostThreadMessageW.restype = ctypes.c_int32
    return dll


def _get_ole32() -> Any:
    return _load_win_dll("ole32", _configure_ole32)


def _get_kernel32() -> Any:
    return _load_win_dll("kernel32", _configure_kernel32)


def _get_user32() -> Any:
    return _load_win_dll("user32", _configure_user32)


def _get_process_create_time(pid: int) -> int | None:
    """Return Windows process creation timestamp (100-ns FILETIME integer) or ``None``."""
    if not IS_WIN or pid <= 0:
        return None
    k32 = _get_kernel32()
    if k32 is None:
        return None
    hproc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
    if not hproc:
        return None
    try:
        ft_create = FILETIME()
        ft_exit = FILETIME()
        ft_kernel = FILETIME()
        ft_user = FILETIME()
        ok = k32.GetProcessTimes(
            hproc,
            ctypes.byref(ft_create),
            ctypes.byref(ft_exit),
            ctypes.byref(ft_kernel),
            ctypes.byref(ft_user),
        )
        if not ok:
            return None
        return (int(ft_create.dwHighDateTime) << 32) | int(ft_create.dwLowDateTime)
    finally:
        k32.CloseHandle(hproc)


# ------------------------------------------------------------ Pure-ctypes COM Servers


class _ComObjectStruct(ctypes.Structure):
    _fields_ = [("lpVtbl", ctypes.c_void_p)]


class _ComMediaBuffer:
    """Pure-ctypes COM ``IMediaBuffer`` implementation for ``IMediaObject::ProcessOutput``."""

    def __init__(self, max_bytes: int = FRAME_BYTES * 8) -> None:
        self._max_bytes = max(FRAME_BYTES, int(max_bytes))
        self._length = 0
        self._refcount = 1
        self._buf = ctypes.create_string_buffer(self._max_bytes)
        self._buf_addr = ctypes.addressof(self._buf)

        def _qi(this_ptr: int, riid_ptr: Any, ppv_ptr: Any) -> int:
            if not riid_ptr or not ppv_ptr:
                return E_POINTER
            riid = ctypes.cast(riid_ptr, ctypes.POINTER(GUID)).contents
            raw = riid.to_bytes()
            if raw in (IID_IUnknown.to_bytes(), IID_IMediaBuffer.to_bytes()):
                self._refcount += 1
                ctypes.cast(ppv_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = this_ptr
                return S_OK
            ctypes.cast(ppv_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = None
            return E_NOINTERFACE

        def _addref(_this: int) -> int:
            self._refcount += 1
            return self._refcount

        def _release(_this: int) -> int:
            self._refcount = max(0, self._refcount - 1)
            return self._refcount

        def _set_length(_this: int, cb_length: int) -> int:
            if cb_length > self._max_bytes:
                return E_INVALIDARG
            self._length = int(cb_length)
            return S_OK

        def _get_max_length(_this: int, pcb_max: Any) -> int:
            if not pcb_max:
                return E_POINTER
            ctypes.cast(pcb_max, ctypes.POINTER(ctypes.c_uint32))[0] = self._max_bytes
            return S_OK

        def _get_buffer_and_length(_this: int, pp_buf: Any, pcb_len: Any) -> int:
            if not pp_buf and not pcb_len:
                return E_POINTER
            if pp_buf:
                ctypes.cast(pp_buf, ctypes.POINTER(ctypes.c_void_p))[0] = self._buf_addr
            if pcb_len:
                ctypes.cast(pcb_len, ctypes.POINTER(ctypes.c_uint32))[0] = self._length
            return S_OK

        self._cb_qi = _COM_FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(_qi)
        self._cb_addref = _COM_FUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(_addref)
        self._cb_release = _COM_FUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(_release)
        self._cb_set_len = _COM_FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_uint32)(_set_length)
        self._cb_get_max = _COM_FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_get_max_length)
        self._cb_get_buf = _COM_FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(
            _get_buffer_and_length
        )

        self._vtable = (ctypes.c_void_p * 6)(
            ctypes.cast(self._cb_qi, ctypes.c_void_p),
            ctypes.cast(self._cb_addref, ctypes.c_void_p),
            ctypes.cast(self._cb_release, ctypes.c_void_p),
            ctypes.cast(self._cb_set_len, ctypes.c_void_p),
            ctypes.cast(self._cb_get_max, ctypes.c_void_p),
            ctypes.cast(self._cb_get_buf, ctypes.c_void_p),
        )
        self._com_obj = _ComObjectStruct(ctypes.addressof(self._vtable))
        self.ptr: int = ctypes.addressof(self._com_obj)

    def reset(self) -> None:
        self._length = 0

    def read_bytes(self) -> bytes:
        if self._length <= 0:
            return b""
        return self._buf.raw[: self._length]


class _ComNotificationClient:
    """Lock-free signal-only COM ``IMMNotificationClient`` implementation.

    Every callback ONLY signals ``device_changed_ev.set()`` and returns ``S_OK``;
    it NEVER mutates COM objects or re-enters ``IMMDeviceEnumerator`` inside the
    Windows audio RPC callback thread.
    """

    def __init__(self, device_changed_ev: threading.Event) -> None:
        self._ev = device_changed_ev
        self._refcount = 1
        self.notifications_received = 0

        def _qi(this_ptr: int, riid_ptr: Any, ppv_ptr: Any) -> int:
            if not riid_ptr or not ppv_ptr:
                return E_POINTER
            riid = ctypes.cast(riid_ptr, ctypes.POINTER(GUID)).contents
            raw = riid.to_bytes()
            if raw in (IID_IUnknown.to_bytes(), IID_IMMNotificationClient.to_bytes()):
                self._refcount += 1
                ctypes.cast(ppv_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = this_ptr
                return S_OK
            ctypes.cast(ppv_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = None
            return E_NOINTERFACE

        def _addref(_this: int) -> int:
            self._refcount += 1
            return self._refcount

        def _release(_this: int) -> int:
            self._refcount = max(0, self._refcount - 1)
            return self._refcount

        def _on_state_changed(_this: int, _dev_id: Any, _new_state: int) -> int:
            self.notifications_received += 1
            self._ev.set()
            return S_OK

        def _on_device_added(_this: int, _dev_id: Any) -> int:
            self.notifications_received += 1
            self._ev.set()
            return S_OK

        def _on_device_removed(_this: int, _dev_id: Any) -> int:
            self.notifications_received += 1
            self._ev.set()
            return S_OK

        def _on_default_changed(_this: int, _flow: int, _role: int, _dev_id: Any) -> int:
            self.notifications_received += 1
            self._ev.set()
            return S_OK

        def _on_prop_changed(_this: int, _dev_id: Any, _key: Any) -> int:
            return S_OK

        # On Windows x64 MSVC ABI, 20-byte PROPERTYKEY passed by value uses a hidden pointer.
        propkey_arg: Any = ctypes.c_void_p if ctypes.sizeof(ctypes.c_void_p) == 8 else PROPERTYKEY

        self._cb_qi = _COM_FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(_qi)
        self._cb_addref = _COM_FUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(_addref)
        self._cb_release = _COM_FUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(_release)
        self._cb_state = _COM_FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32)(
            _on_state_changed
        )
        self._cb_added = _COM_FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_on_device_added)
        self._cb_removed = _COM_FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_on_device_removed)
        self._cb_default = _COM_FUNCTYPE(
            ctypes.c_int32, ctypes.c_void_p, ctypes.c_int32, ctypes.c_int32, ctypes.c_void_p
        )(_on_default_changed)
        self._cb_prop = _COM_FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, propkey_arg)(_on_prop_changed)

        self._vtable = (ctypes.c_void_p * 8)(
            ctypes.cast(self._cb_qi, ctypes.c_void_p),
            ctypes.cast(self._cb_addref, ctypes.c_void_p),
            ctypes.cast(self._cb_release, ctypes.c_void_p),
            ctypes.cast(self._cb_state, ctypes.c_void_p),
            ctypes.cast(self._cb_added, ctypes.c_void_p),
            ctypes.cast(self._cb_removed, ctypes.c_void_p),
            ctypes.cast(self._cb_default, ctypes.c_void_p),
            ctypes.cast(self._cb_prop, ctypes.c_void_p),
        )
        self._com_obj = _ComObjectStruct(ctypes.addressof(self._vtable))
        self.ptr: int = ctypes.addressof(self._com_obj)


# ===========================================================================
# 2. Early-Mic Pre-Roll Ring Buffer (300 ms sliding cap)
# ===========================================================================


class PreRollRingBuffer:
    """Thread-safe sliding ring buffer storing the last ``max_ms`` of 16 kHz mono PCM16.

    Default capacity: ``300 ms`` at 16 kHz mono 16-bit PCM (``15 x 20 ms = 9,600 bytes``).
    """

    def __init__(
        self,
        max_ms: float = 300.0,
        *,
        sample_rate: int = AEC_SAMPLE_RATE,
        channels: int = AEC_CHANNELS,
        bytes_per_sample: int = AEC_BITS_PER_SAMPLE // 8,
    ) -> None:
        if max_ms <= 0:
            raise ValueError(f"max_ms must be positive, got {max_ms!r}")
        self._max_ms = float(max_ms)
        self._sample_rate = max(1, int(sample_rate))
        self._channels = max(1, int(channels))
        self._bytes_per_sample = max(1, int(bytes_per_sample))
        self._frame_align = self._channels * self._bytes_per_sample
        self._bytes_per_sec = self._sample_rate * self._frame_align
        raw_max = int(round(self._bytes_per_sec * (self._max_ms / 1000.0)))
        self._max_bytes = max(self._frame_align, raw_max - (raw_max % self._frame_align))
        self._chunks: deque[bytes] = deque()
        self._total_bytes = 0
        self._lock = threading.Lock()

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def size_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    @property
    def duration_ms(self) -> float:
        with self._lock:
            return (self._total_bytes / self._bytes_per_sec) * 1000.0

    def push(self, pcm: bytes) -> None:
        """Append PCM bytes, evicting oldest audio beyond ``max_bytes``."""
        if not pcm:
            return
        chunk = bytes(pcm)
        with self._lock:
            if len(chunk) >= self._max_bytes:
                trimmed = chunk[-self._max_bytes :]
                self._chunks.clear()
                self._chunks.append(trimmed)
                self._total_bytes = len(trimmed)
                return

            self._chunks.append(chunk)
            self._total_bytes += len(chunk)
            while self._total_bytes > self._max_bytes and self._chunks:
                excess = self._total_bytes - self._max_bytes
                head = self._chunks[0]
                if len(head) <= excess:
                    self._chunks.popleft()
                    self._total_bytes -= len(head)
                else:
                    self._chunks[0] = head[excess:]
                    self._total_bytes -= excess

    def snapshot(self) -> bytes:
        """Return buffered pre-roll PCM bytes without clearing."""
        with self._lock:
            return b"".join(self._chunks)

    def drain_with(self, onset_pcm: bytes = b"") -> bytes:
        """Atomically drain buffered pre-roll PCM and append ``onset_pcm``."""
        with self._lock:
            pre_roll = b"".join(self._chunks)
            self._chunks.clear()
            self._total_bytes = 0
        return pre_roll + bytes(onset_pcm) if onset_pcm else pre_roll

    def clear(self) -> None:
        """Discard all buffered pre-roll audio."""
        with self._lock:
            self._chunks.clear()
            self._total_bytes = 0


# ===========================================================================
# 3. Soft TTS Ducking & Backchannel Filter
# ===========================================================================


class BargeInAction(str, Enum):
    """Barge-in / backchannel classification outcomes."""

    IGNORE = "ignore"
    SOFT_DUCK = "soft_duck"
    BACKCHANNEL_RESTORE = "backchannel_restore"
    BARGE_IN = "barge_in"


SOFT_DUCK_TTS_VOLUME = 0.15

BACKCHANNEL_PHRASES: frozenset[str] = frozenset(
    {
        "uh-huh",
        "uh huh",
        "mm-hmm",
        "mm hmm",
        "mmhmm",
        "mhm",
        "yeah",
        "yep",
        "ok",
        "okay",
        "sure",
        "right",
        "got it",
        "cool",
        "hm",
        "hmm",
        "aha",
        "alright",
        "fine",
    }
)

STOP_WORDS: frozenset[str] = frozenset(
    {
        "stop",
        "wait",
        "cancel",
        "hold on",
        "pause",
        "no",
        "quiet",
        "abort",
        "shut up",
        "nevermind",
        "never mind",
    }
)

_PUNCT_EDGE_RE = re.compile(r"^[^a-z0-9]+|[^a-z0-9]+$")
_NON_WORD_SPACE_RE = re.compile(r"[^\w\s'-]+")
_MULTI_SPACE_RE = re.compile(r"\s+")


def _normalize_utterance(transcript: str) -> str:
    s = (transcript or "").strip().lower()
    if not s:
        return ""
    s = _NON_WORD_SPACE_RE.sub(" ", s)
    s = _MULTI_SPACE_RE.sub(" ", s).strip()
    return _PUNCT_EDGE_RE.sub("", s)


class BackchannelFilter:
    """Fast VAD soft-duck trigger & short-backchannel vs hard-barge-in classifier.

    - Counts consecutive voiced 20 ms VAD frames while the agent is speaking;
      at ``>= 3`` frames (60 ms < 100 ms), returns ``"soft_duck"`` so TTS drops
      to 15% volume smoothly without killing the response yet.
    - When the utterance transcript arrives:
      - ``server_interrupted=True`` or any stop word -> ``"barge_in"`` (hard flush).
      - ``duration_ms < 900.0`` and phrase in ``BACKCHANNEL_PHRASES`` ->
        ``"backchannel_restore"`` (smoothly restore TTS volume).
      - Otherwise -> ``"barge_in"``.
    """

    def __init__(
        self,
        *,
        vad_rms_threshold: float = 0.025,
        voiced_frames_for_duck: int = 3,
        backchannel_max_ms: float = 900.0,
        soft_duck_volume: float = SOFT_DUCK_TTS_VOLUME,
        backchannel_phrases: frozenset[str] = BACKCHANNEL_PHRASES,
        stop_words: frozenset[str] = STOP_WORDS,
    ) -> None:
        self.vad_rms_threshold = float(vad_rms_threshold)
        self.voiced_frames_for_duck = max(1, int(voiced_frames_for_duck))
        self.backchannel_max_ms = float(backchannel_max_ms)
        self.soft_duck_volume = max(0.0, min(1.0, float(soft_duck_volume)))
        self.backchannel_phrases = frozenset(backchannel_phrases)
        self.stop_words = frozenset(stop_words)
        self._stop_patterns = tuple(
            re.compile(rf"(?<!\w){re.escape(w)}(?!\w)") for w in sorted(self.stop_words, key=len, reverse=True)
        )
        self._voiced_streak = 0
        self._soft_ducked = False

    @property
    def voiced_streak(self) -> int:
        return self._voiced_streak

    @property
    def is_soft_ducked(self) -> bool:
        return self._soft_ducked

    def reset(self) -> None:
        self._voiced_streak = 0
        self._soft_ducked = False

    def on_vad_frame(self, rms: float, *, agent_speaking: bool) -> str:
        """Process one 20 ms VAD frame RMS energy value and return a ``BargeInAction`` value."""
        if not agent_speaking:
            self._voiced_streak = 0
            self._soft_ducked = False
            return BargeInAction.IGNORE.value

        if float(rms) >= self.vad_rms_threshold:
            self._voiced_streak += 1
            if self._voiced_streak >= self.voiced_frames_for_duck:
                self._soft_ducked = True
                return BargeInAction.SOFT_DUCK.value
            return BargeInAction.IGNORE.value

        self._voiced_streak = 0
        return BargeInAction.IGNORE.value

    def _contains_stop_word(self, normalized: str) -> bool:
        if not normalized:
            return False
        spaced = normalized.replace("-", " ")
        return any(pat.search(normalized) or pat.search(spaced) for pat in self._stop_patterns)

    def classify_utterance(
        self,
        transcript: str,
        duration_ms: float,
        *,
        server_interrupted: bool = False,
    ) -> str:
        """Classify a recognized user utterance during agent speech."""
        self._voiced_streak = 0
        self._soft_ducked = False

        if server_interrupted:
            return BargeInAction.BARGE_IN.value

        norm = _normalize_utterance(transcript)
        if self._contains_stop_word(norm):
            return BargeInAction.BARGE_IN.value

        spaced = norm.replace("-", " ")
        if float(duration_ms) < self.backchannel_max_ms and (
            norm in self.backchannel_phrases or spaced in self.backchannel_phrases
        ):
            return BargeInAction.BACKCHANNEL_RESTORE.value

        return BargeInAction.BARGE_IN.value


# ===========================================================================
# 4. Crash-Safe Reversible Per-PID ISimpleAudioVolume Ducking
# ===========================================================================


@dataclass
class AudioSessionHandle:
    """Testable abstraction over a Windows ``ISimpleAudioVolume`` session."""

    pid: int
    create_time: int | None
    get_volume: Callable[[], float]
    set_volume: Callable[[float], None]
    get_mute: Callable[[], bool]
    set_mute: Callable[[bool], None]
    close: Callable[[], None] | None = None


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Persist JSON atomically via ``mkstemp`` + ``flush`` + ``os.fsync`` + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


class _WindowsAudioSessionScope:
    """COM-scoped context manager for enumerating and controlling Windows audio sessions.

    Eliminates COM use-after-free by keeping COM initialized for the entire lifetime of
    enumerated ``ISimpleAudioVolume`` handles:
    - ``__enter__`` calls ``CoInitializeEx(None, COINIT_MULTITHREADED)`` (tracking
      ``should_uninit = hr in (S_OK, S_FALSE)``) and enumerates active render sessions.
    - Every ``AudioSessionHandle`` method strictly checks ``hr == S_OK`` and raises
      ``OSError`` on non-zero HRESULT (never silently returning ``0.0``).
    - ``__exit__`` releases EVERY ``ISimpleAudioVolume`` pointer FIRST, and ONLY THEN
      calls ``CoUninitialize()`` when ``should_uninit`` is True.
    """

    def __init__(
        self,
        *,
        ole32: Any = None,
        is_win: bool | None = None,
        create_time_provider: Callable[[int], int | None] | None = None,
    ) -> None:
        self._ole32_override = ole32
        self._is_win = IS_WIN if is_win is None else bool(is_win)
        self._ctime_provider = create_time_provider
        self._ole32: Any = None
        self._should_uninit: bool = False
        self._handles: list[AudioSessionHandle] = []

    def _cleanup(self) -> None:
        handles = self._handles
        self._handles = []
        for h in handles:
            if callable(h.close):
                with contextlib.suppress(Exception):
                    h.close()
        if self._should_uninit and self._ole32 is not None:
            self._should_uninit = False
            with contextlib.suppress(Exception):
                self._ole32.CoUninitialize()

    def _make_handle(self, v_ptr: int, p_id: int, c_t: int | None) -> AudioSessionHandle:
        closed = [False]

        def _get_vol() -> float:
            if closed[0]:
                raise OSError("GetMasterVolume failed: session handle closed")
            lvl = ctypes.c_float(0.0)
            fn = _com_vtable_fn(
                v_ptr,
                VTABLE_SIMPLEAUDIOVOL_GET_MASTER_VOLUME,
                ctypes.c_int32,
                ctypes.POINTER(ctypes.c_float),
            )
            hr_call = int(fn(ctypes.c_void_p(v_ptr), ctypes.byref(lvl)))
            if hr_call != S_OK:
                raise OSError(f"GetMasterVolume failed: 0x{hr_call & 0xFFFFFFFF:08X}")
            return float(lvl.value)

        def _set_vol(level: float) -> None:
            if closed[0]:
                raise OSError("SetMasterVolume failed: session handle closed")
            clamped = max(0.0, min(1.0, float(level)))
            fn = _com_vtable_fn(
                v_ptr,
                VTABLE_SIMPLEAUDIOVOL_SET_MASTER_VOLUME,
                ctypes.c_int32,
                ctypes.c_float,
                ctypes.c_void_p,
            )
            hr_call = int(fn(ctypes.c_void_p(v_ptr), ctypes.c_float(clamped), None))
            if hr_call != S_OK:
                raise OSError(f"SetMasterVolume failed: 0x{hr_call & 0xFFFFFFFF:08X}")

        def _get_mute() -> bool:
            if closed[0]:
                raise OSError("GetMute failed: session handle closed")
            muted = ctypes.c_int32(0)
            fn = _com_vtable_fn(
                v_ptr,
                VTABLE_SIMPLEAUDIOVOL_GET_MUTE,
                ctypes.c_int32,
                ctypes.POINTER(ctypes.c_int32),
            )
            hr_call = int(fn(ctypes.c_void_p(v_ptr), ctypes.byref(muted)))
            if hr_call != S_OK:
                raise OSError(f"GetMute failed: 0x{hr_call & 0xFFFFFFFF:08X}")
            return bool(muted.value)

        def _set_mute(flag: bool) -> None:
            if closed[0]:
                raise OSError("SetMute failed: session handle closed")
            fn = _com_vtable_fn(
                v_ptr,
                VTABLE_SIMPLEAUDIOVOL_SET_MUTE,
                ctypes.c_int32,
                ctypes.c_int32,
                ctypes.c_void_p,
            )
            hr_call = int(fn(ctypes.c_void_p(v_ptr), 1 if flag else 0, None))
            if hr_call != S_OK:
                raise OSError(f"SetMute failed: 0x{hr_call & 0xFFFFFFFF:08X}")

        def _close() -> None:
            if not closed[0]:
                closed[0] = True
                _com_release(v_ptr)

        return AudioSessionHandle(
            pid=p_id,
            create_time=c_t,
            get_volume=_get_vol,
            set_volume=_set_vol,
            get_mute=_get_mute,
            set_mute=_set_mute,
            close=_close,
        )

    def __enter__(self) -> list[AudioSessionHandle]:
        if not self._is_win and self._ole32_override is None:
            return []
        ole32 = self._ole32_override if self._ole32_override is not None else _get_ole32()
        if ole32 is None:
            return []
        self._ole32 = ole32

        hr_init = int(ole32.CoInitializeEx(None, COINIT_MULTITHREADED))
        self._should_uninit = hr_init in (S_OK, S_FALSE)
        if hr_init < 0 and (hr_init & 0xFFFFFFFF) != (RPC_E_CHANGED_MODE & 0xFFFFFFFF):
            return []

        enumerator = ctypes.c_void_p()
        device = ctypes.c_void_p()
        session_mgr = ctypes.c_void_p()
        session_enum = ctypes.c_void_p()

        try:
            try:
                hr = int(
                    ole32.CoCreateInstance(
                        ctypes.byref(CLSID_MMDeviceEnumerator),
                        None,
                        CLSCTX_ALL,
                        ctypes.byref(IID_IMMDeviceEnumerator),
                        ctypes.byref(enumerator),
                    )
                )
                if hr < 0 or not enumerator.value:
                    return []

                get_default = _com_vtable_fn(
                    enumerator.value,
                    VTABLE_MMDEV_GET_DEFAULT_AUDIO_ENDPOINT,
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr = int(get_default(ctypes.c_void_p(enumerator.value), eRender, eMultimedia, ctypes.byref(device)))
                if hr < 0 or not device.value:
                    return []

                activate = _com_vtable_fn(
                    device.value,
                    VTABLE_MMDEVICE_ACTIVATE,
                    ctypes.c_int32,
                    ctypes.POINTER(GUID),
                    ctypes.c_uint32,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr = int(
                    activate(
                        ctypes.c_void_p(device.value),
                        ctypes.byref(IID_IAudioSessionManager2),
                        CLSCTX_ALL,
                        None,
                        ctypes.byref(session_mgr),
                    )
                )
                if hr < 0 or not session_mgr.value:
                    return []

                get_enum = _com_vtable_fn(
                    session_mgr.value,
                    VTABLE_AUDIOSESSIONMGR2_GET_SESSION_ENUMERATOR,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr = int(get_enum(ctypes.c_void_p(session_mgr.value), ctypes.byref(session_enum)))
                if hr < 0 or not session_enum.value:
                    return []

                get_count = _com_vtable_fn(
                    session_enum.value,
                    VTABLE_AUDIOSESSIONENUM_GET_COUNT,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_int32),
                )
                get_session = _com_vtable_fn(
                    session_enum.value,
                    VTABLE_AUDIOSESSIONENUM_GET_SESSION,
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_void_p),
                )

                count = ctypes.c_int32(0)
                if int(get_count(ctypes.c_void_p(session_enum.value), ctypes.byref(count))) < 0:
                    return []

                for idx in range(max(0, int(count.value))):
                    ctl_ptr = ctypes.c_void_p()
                    if (
                        int(get_session(ctypes.c_void_p(session_enum.value), idx, ctypes.byref(ctl_ptr))) < 0
                        or not ctl_ptr.value
                    ):
                        continue
                    ctl2 = 0
                    vol_ptr = 0
                    try:
                        ctl2 = _com_query_interface(int(ctl_ptr.value), IID_IAudioSessionControl2)
                        if not ctl2:
                            continue
                        is_sys = _com_vtable_fn(ctl2, VTABLE_AUDIOSESSIONCTL2_IS_SYSTEM_SOUNDS, ctypes.c_int32)
                        if int(is_sys(ctypes.c_void_p(ctl2))) == S_OK:
                            continue
                        pid_val = ctypes.c_uint32(0)
                        get_pid = _com_vtable_fn(
                            ctl2,
                            VTABLE_AUDIOSESSIONCTL2_GET_PROCESS_ID,
                            ctypes.c_int32,
                            ctypes.POINTER(ctypes.c_uint32),
                        )
                        if int(get_pid(ctypes.c_void_p(ctl2), ctypes.byref(pid_val))) < 0 or pid_val.value == 0:
                            continue
                        vol_ptr = _com_query_interface(int(ctl_ptr.value), IID_ISimpleAudioVolume)
                        if not vol_ptr:
                            continue

                        pid_int = int(pid_val.value)
                        ctime = (
                            self._ctime_provider(pid_int)
                            if self._ctime_provider is not None
                            else _get_process_create_time(pid_int)
                        )
                        self._handles.append(self._make_handle(vol_ptr, pid_int, ctime))
                        vol_ptr = 0  # ownership transferred to self._handles
                    finally:
                        _com_release(vol_ptr)
                        _com_release(ctl2)
                        _com_release(ctl_ptr.value)
            finally:
                _com_release(session_enum.value)
                _com_release(session_mgr.value)
                _com_release(device.value)
                _com_release(enumerator.value)
        except BaseException:
            self._cleanup()
            raise

        return list(self._handles)

    def __exit__(self, *_exc: object) -> None:
        self._cleanup()


def with_windows_audio_sessions(fn: Callable[[list[AudioSessionHandle]], Any]) -> Any:
    """Run ``fn(sessions)`` inside an active ``_WindowsAudioSessionScope`` COM context."""
    with _WindowsAudioSessionScope() as sessions:
        return fn(sessions)


class ProcessVolumeDucker:
    """Crash-safe reversible per-PID ``ISimpleAudioVolume`` ducker.

    Guarantees:
    - Always skips ``own_pids | {0, os.getpid()}``.
    - Persists restore entries atomically (``mkstemp`` + ``fsync`` + ``os.replace``)
      to ``audio_duck_restore.json`` BEFORE modifying any session volume.
    - Verifies ``(pid, create_time)`` on restore & crash recovery so a recycled
      PID is NEVER corrupted.
    - Respects manual user volume edits (skips restoring if
      ``abs(cur_vol - ducked_vol) > user_override_tolerance``).
    - Removes the restore file once recovery/restore finishes cleanly.
    """

    def __init__(
        self,
        *,
        state_path: Path | None = None,
        own_pids: Iterable[int] = (),
        session_provider: Callable[[], Sequence[Any]] | None = None,
        process_create_time_provider: Callable[[int], int | None] | None = None,
        user_override_tolerance: float = 0.04,
    ) -> None:
        self.state_path: Path = (
            Path(state_path) if state_path is not None else (local_dir() / "audio_duck_restore.json")
        )
        self._own_pids: set[int] = {int(p) for p in own_pids}
        self._session_provider = session_provider
        self._ctime_provider = process_create_time_provider
        self.user_override_tolerance = float(user_override_tolerance)
        self._lock = threading.Lock()

    def _excluded_pids(self) -> set[int]:
        return self._own_pids | {0, os.getpid()}

    @contextlib.contextmanager
    def _session_scope(self) -> Iterator[list[Any]]:
        if self._session_provider is not None:
            sessions = list(self._session_provider())
            try:
                yield sessions
            finally:
                self._close_sessions(sessions)
        else:
            with _WindowsAudioSessionScope(create_time_provider=self._ctime_provider) as sessions:
                yield sessions

    def _close_sessions(self, sessions: Sequence[Any]) -> None:
        for sess in sessions:
            close_fn = getattr(sess, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()

    def _resolve_create_time(self, pid: int, session: Any) -> int | None:
        if self._ctime_provider is not None:
            ct = self._ctime_provider(pid)
            return int(ct) if ct is not None else None
        raw = getattr(session, "create_time", None)
        if raw is not None:
            return int(raw)
        return _get_process_create_time(pid)

    def _load_persisted_entries(self) -> list[dict[str, Any]]:
        if not self.state_path.is_file():
            return []
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("Removing unreadable duck restore file %s: %s", self.state_path, exc)
            with contextlib.suppress(OSError):
                self.state_path.unlink(missing_ok=True)
            return []
        items = raw.get("entries", []) if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return []
        valid: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                valid.append(
                    {
                        "pid": int(item["pid"]),
                        "create_time": int(item["create_time"]),
                        "orig_vol": float(item["orig_vol"]),
                        "ducked_vol": float(item["ducked_vol"]),
                        "was_muted": bool(item.get("was_muted", False)),
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue
        return valid

    def duck(self, duck_ratio: float = 0.25) -> int:
        """Persist original volumes atomically FIRST, then duck non-own audio sessions."""
        ratio = max(0.0, min(1.0, float(duck_ratio)))
        with self._lock:
            existing_by_key: dict[tuple[int, int], dict[str, Any]] = {
                (e["pid"], e["create_time"]): e for e in self._load_persisted_entries()
            }
            excluded = self._excluded_pids()
            with self._session_scope() as sessions:
                plan: list[tuple[Any, dict[str, Any]]] = []
                entries: list[dict[str, Any]] = []
                seen_keys: set[tuple[int, int]] = set()

                for sess in sessions:
                    pid = int(getattr(sess, "pid", 0))
                    if pid in excluded:
                        continue
                    ctime = self._resolve_create_time(pid, sess)
                    if ctime is None:
                        continue
                    key = (pid, ctime)
                    if key in seen_keys:
                        # Same process has another session handle; still apply volume if planned.
                        prev = next((e for _, e in plan if e["pid"] == pid and e["create_time"] == ctime), None)
                        if prev is not None:
                            plan.append((sess, prev))
                        continue

                    prev_saved = existing_by_key.get(key)
                    if prev_saved is not None:
                        orig_vol = float(prev_saved["orig_vol"])
                        was_muted = bool(prev_saved["was_muted"])
                    else:
                        try:
                            orig_vol = max(0.0, min(1.0, float(sess.get_volume())))
                            was_muted = bool(sess.get_mute())
                        except Exception as exc:
                            log.debug("Skipping audio session pid=%s on volume read failure: %s", pid, exc)
                            continue

                    target_vol = min(orig_vol, max(0.05, orig_vol * ratio)) if orig_vol > 0.0 else 0.0
                    entry: dict[str, Any] = {
                        "pid": pid,
                        "create_time": ctime,
                        "orig_vol": round(orig_vol, 6),
                        "ducked_vol": round(target_vol, 6),
                        "was_muted": was_muted,
                    }
                    seen_keys.add(key)
                    entries.append(entry)
                    plan.append((sess, entry))

                if not entries:
                    return 0

                # CRITICAL CRASH SAFETY: persist restore file atomically BEFORE touching any volume.
                _atomic_write_json(self.state_path, entries)

                ducked_pids: set[tuple[int, int]] = set()
                for sess, entry in plan:
                    try:
                        sess.set_volume(float(entry["ducked_vol"]))
                        ducked_pids.add((int(entry["pid"]), int(entry["create_time"])))
                    except Exception as exc:
                        log.debug("Failed to duck pid=%s: %s", entry["pid"], exc)
                return len(ducked_pids)

    def _restore_entries_locked(self, entries: list[dict[str, Any]]) -> int:
        if not entries:
            with contextlib.suppress(OSError):
                self.state_path.unlink(missing_ok=True)
            return 0

        restored = 0
        with self._session_scope() as sessions:
            by_pid: dict[int, list[Any]] = {}
            for sess in sessions:
                by_pid.setdefault(int(getattr(sess, "pid", 0)), []).append(sess)

            for entry in entries:
                pid = int(entry["pid"])
                expected_ctime = int(entry["create_time"])
                ducked_vol = float(entry["ducked_vol"])
                orig_vol = max(0.0, min(1.0, float(entry["orig_vol"])))

                candidates = by_pid.get(pid, [])
                if not candidates:
                    continue

                pid_restored = False
                for sess in candidates:
                    cur_ctime = self._resolve_create_time(pid, sess)
                    if cur_ctime is None or int(cur_ctime) != expected_ctime:
                        # Recycled PID or terminated process — never touch!
                        continue
                    try:
                        cur_vol = float(sess.get_volume())
                    except Exception:
                        continue
                    if abs(cur_vol - ducked_vol) > self.user_override_tolerance:
                        # User manually changed volume while ducked — preserve their preference!
                        continue
                    try:
                        sess.set_volume(orig_vol)
                        pid_restored = True
                    except Exception as exc:
                        log.debug("Failed to restore pid=%s: %s", pid, exc)
                if pid_restored:
                    restored += 1

        with contextlib.suppress(OSError):
            self.state_path.unlink(missing_ok=True)
        return restored

    def restore(self) -> int:
        """Restore ducked process volumes safely and delete ``audio_duck_restore.json``."""
        with self._lock:
            entries = self._load_persisted_entries()
            return self._restore_entries_locked(entries)

    def recover_from_crash(self) -> int:
        """On startup, restore any volumes left ducked by an unclean prior exit."""
        with self._lock:
            if not self.state_path.is_file():
                return 0
            entries = self._load_persisted_entries()
            return self._restore_entries_locked(entries)


# ===========================================================================
# 5. Dedicated MTA Full-Duplex Audio Engine + Device Enumeration
# ===========================================================================


class AudioBackendError(RuntimeError):
    """Structured error raised by AEC / WASAPI audio backends."""

    def __init__(self, backend: str, reason: str, *, hresult: int | None = None) -> None:
        self.backend = backend
        self.reason = reason
        self.hresult = hresult
        suffix = f" (hr=0x{hresult & 0xFFFFFFFF:08X})" if hresult is not None else ""
        super().__init__(f"{backend}:{reason}{suffix}")


def _pcm_convert_to_16k_mono_s16(
    raw: bytes,
    *,
    src_rate: int,
    src_channels: int,
    bits_per_sample: int,
    is_float: bool = False,
) -> bytes:
    """Pure-Python downmix + linear resample fallback to 16 kHz mono signed 16-bit PCM."""
    if not raw or src_rate <= 0 or src_channels <= 0:
        return b""
    bytes_per_sample = max(1, bits_per_sample // 8)
    frame_bytes = src_channels * bytes_per_sample
    n_frames = len(raw) // frame_bytes
    if n_frames <= 0:
        return b""
    if src_rate == AEC_SAMPLE_RATE and src_channels == 1 and bits_per_sample == 16 and not is_float:
        return raw[: n_frames * 2]

    # Decode into mono float [-1.0, 1.0]
    mono: list[float] = []
    if is_float and bits_per_sample == 32:
        floats = array.array("f")
        floats.frombytes(raw[: n_frames * frame_bytes])
        if sys.byteorder != "little":
            floats.byteswap()
        if src_channels == 1:
            mono = list(floats)
        else:
            inv_ch = 1.0 / src_channels
            for i in range(0, len(floats), src_channels):
                mono.append(sum(floats[i : i + src_channels]) * inv_ch)
    elif bits_per_sample == 16 and not is_float:
        ints = array.array("h")
        ints.frombytes(raw[: n_frames * frame_bytes])
        if sys.byteorder != "little":
            ints.byteswap()
        scale = 1.0 / 32768.0
        if src_channels == 1:
            mono = [s * scale for s in ints]
        else:
            inv_ch = scale / src_channels
            for i in range(0, len(ints), src_channels):
                mono.append(sum(ints[i : i + src_channels]) * inv_ch)
    elif bits_per_sample == 24 and not is_float:
        scale24 = 1.0 / 8388608.0
        inv_ch = scale24 / src_channels
        mv = memoryview(raw[: n_frames * frame_bytes])
        for f_idx in range(n_frames):
            base = f_idx * frame_bytes
            acc = 0.0
            for ch_idx in range(src_channels):
                off = base + ch_idx * 3
                acc += int.from_bytes(mv[off : off + 3], "little", signed=True)
            mono.append(acc * inv_ch)
    elif bits_per_sample == 32 and not is_float:
        ints32 = array.array("i")
        if ints32.itemsize != 4:
            return b""
        ints32.frombytes(raw[: n_frames * frame_bytes])
        if sys.byteorder != "little":
            ints32.byteswap()
        scale32 = 1.0 / 2147483648.0
        if src_channels == 1:
            mono = [s * scale32 for s in ints32]
        else:
            inv_ch = scale32 / src_channels
            for i in range(0, len(ints32), src_channels):
                mono.append(sum(ints32[i : i + src_channels]) * inv_ch)
    else:
        return b""

    if src_rate == AEC_SAMPLE_RATE:
        resampled = mono
    else:
        out_len = max(1, int(round(len(mono) * AEC_SAMPLE_RATE / src_rate)))
        step = src_rate / AEC_SAMPLE_RATE
        last_idx = len(mono) - 1
        resampled = []
        for i in range(out_len):
            pos = i * step
            i0 = int(pos)
            if i0 >= last_idx:
                resampled.append(mono[last_idx])
            else:
                frac = pos - i0
                resampled.append(mono[i0] * (1.0 - frac) + mono[i0 + 1] * frac)

    out = array.array(
        "h",
        (max(-32768, min(32767, int(round(s * 32767.0)))) for s in resampled),
    )
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


class _WindowsWasapiSilentKeepalive:
    """40 ms shared-mode ``AUDCLNT_BUFFERFLAGS_SILENT`` render keepalive stream.

    Keeping an active silent render stream prevents ``CLSID_CWMAudioAEC`` from
    failing with ``0x87CC000A`` (``DMO_NO_ACTIVE_RENDER_STREAM``) when no other
    application is playing audio.
    """

    def __init__(self, device_id: str | None = None) -> None:
        self._device_id = device_id
        self._enumerator = 0
        self._device = 0
        self._client = 0
        self._render = 0
        self._buffer_frames = 0
        self._started = False

    def start(self) -> None:
        if not IS_WIN:
            raise AudioBackendError("keepalive", "non_windows")
        ole32 = _get_ole32()
        if ole32 is None:
            raise AudioBackendError("keepalive", "ole32_unavailable")

        pwfx = ctypes.c_void_p()
        try:
            enum_p = ctypes.c_void_p()
            hr = int(
                ole32.CoCreateInstance(
                    ctypes.byref(CLSID_MMDeviceEnumerator),
                    None,
                    CLSCTX_ALL,
                    ctypes.byref(IID_IMMDeviceEnumerator),
                    ctypes.byref(enum_p),
                )
            )
            if hr < 0 or not enum_p.value:
                raise AudioBackendError("keepalive", "create_enumerator_failed", hresult=hr)
            self._enumerator = int(enum_p.value)

            dev_p = ctypes.c_void_p()
            if self._device_id:
                get_dev = _com_vtable_fn(
                    self._enumerator,
                    VTABLE_MMDEV_GET_DEVICE,
                    ctypes.c_int32,
                    ctypes.c_wchar_p,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr = int(get_dev(self._enumerator, self._device_id, ctypes.byref(dev_p)))
            else:
                get_def = _com_vtable_fn(
                    self._enumerator,
                    VTABLE_MMDEV_GET_DEFAULT_AUDIO_ENDPOINT,
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr = int(get_def(self._enumerator, eRender, eConsole, ctypes.byref(dev_p)))
            if hr < 0 or not dev_p.value:
                raise AudioBackendError("keepalive", "get_render_endpoint_failed", hresult=hr)
            self._device = int(dev_p.value)

            client_p = ctypes.c_void_p()
            activate = _com_vtable_fn(
                self._device,
                VTABLE_MMDEVICE_ACTIVATE,
                ctypes.c_int32,
                ctypes.POINTER(GUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = int(activate(self._device, ctypes.byref(IID_IAudioClient), CLSCTX_ALL, None, ctypes.byref(client_p)))
            if hr < 0 or not client_p.value:
                raise AudioBackendError("keepalive", "activate_audioclient_failed", hresult=hr)
            self._client = int(client_p.value)

            get_mix = _com_vtable_fn(
                self._client,
                VTABLE_AUDIOCLIENT_GET_MIX_FORMAT,
                ctypes.c_int32,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = int(get_mix(self._client, ctypes.byref(pwfx)))
            if hr < 0 or not pwfx.value:
                raise AudioBackendError("keepalive", "get_mix_format_failed", hresult=hr)

            init_fn = _com_vtable_fn(
                self._client,
                VTABLE_AUDIOCLIENT_INITIALIZE,
                ctypes.c_int32,
                ctypes.c_int32,
                ctypes.c_uint32,
                ctypes.c_int64,
                ctypes.c_int64,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )
            hr = int(init_fn(self._client, AUDCLNT_SHAREMODE_SHARED, 0, KEEPALIVE_MS * 10_000, 0, pwfx.value, None))
            if hr < 0:
                raise AudioBackendError("keepalive", "initialize_failed", hresult=hr)

            buf_frames = ctypes.c_uint32(0)
            get_buf_size = _com_vtable_fn(
                self._client,
                VTABLE_AUDIOCLIENT_GET_BUFFER_SIZE,
                ctypes.c_int32,
                ctypes.POINTER(ctypes.c_uint32),
            )
            hr = int(get_buf_size(self._client, ctypes.byref(buf_frames)))
            if hr < 0 or buf_frames.value == 0:
                raise AudioBackendError("keepalive", "get_buffer_size_failed", hresult=hr)
            self._buffer_frames = int(buf_frames.value)

            render_p = ctypes.c_void_p()
            get_svc = _com_vtable_fn(
                self._client,
                VTABLE_AUDIOCLIENT_GET_SERVICE,
                ctypes.c_int32,
                ctypes.POINTER(GUID),
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = int(get_svc(self._client, ctypes.byref(IID_IAudioRenderClient), ctypes.byref(render_p)))
            if hr < 0 or not render_p.value:
                raise AudioBackendError("keepalive", "get_render_client_failed", hresult=hr)
            self._render = int(render_p.value)

            # Prime with silence before Start()
            self.pump()

            start_fn = _com_vtable_fn(self._client, VTABLE_AUDIOCLIENT_START, ctypes.c_int32)
            hr = int(start_fn(self._client))
            if hr < 0:
                raise AudioBackendError("keepalive", "start_failed", hresult=hr)
            self._started = True
        except BaseException:
            self.close()
            raise
        finally:
            if pwfx.value:
                ole32.CoTaskMemFree(pwfx.value)

    def pump(self) -> None:
        if not self._client or not self._render or self._buffer_frames <= 0:
            return
        padding = ctypes.c_uint32(0)
        get_pad = _com_vtable_fn(
            self._client,
            VTABLE_AUDIOCLIENT_GET_CURRENT_PADDING,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_uint32),
        )
        hr = int(get_pad(self._client, ctypes.byref(padding)))
        if hr < 0:
            raise AudioBackendError("keepalive", "get_padding_failed", hresult=hr)
        avail = self._buffer_frames - int(padding.value)
        if avail <= 0:
            return
        pdata = ctypes.c_void_p()
        get_buf = _com_vtable_fn(
            self._render,
            VTABLE_AUDIORENDER_GET_BUFFER,
            ctypes.c_int32,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(get_buf(self._render, avail, ctypes.byref(pdata)))
        if hr < 0:
            raise AudioBackendError("keepalive", "get_buffer_failed", hresult=hr)
        rel_buf = _com_vtable_fn(
            self._render,
            VTABLE_AUDIORENDER_RELEASE_BUFFER,
            ctypes.c_int32,
            ctypes.c_uint32,
            ctypes.c_uint32,
        )
        hr = int(rel_buf(self._render, avail, AUDCLNT_BUFFERFLAGS_SILENT))
        if hr < 0:
            raise AudioBackendError("keepalive", "release_buffer_failed", hresult=hr)

    def close(self) -> None:
        if self._started and self._client:
            with contextlib.suppress(Exception):
                stop_fn = _com_vtable_fn(self._client, VTABLE_AUDIOCLIENT_STOP, ctypes.c_int32)
                stop_fn(self._client)
            self._started = False
        _com_release(self._render)
        _com_release(self._client)
        _com_release(self._device)
        _com_release(self._enumerator)
        self._render = self._client = self._device = self._enumerator = 0


def _resolve_endpoint_index(
    role_flow: int,
    device_id: str | None,
    *,
    _device_ids: Sequence[str] | None = None,
) -> int:
    """Resolve an MMDevice endpoint ``device_id`` to its 0-based ``IMMDeviceCollection`` index.

    Returns ``-1`` (system default) when ``device_id`` is empty/None, not found,
    or on non-Windows without an injectable ``_device_ids`` list.
    """
    if not device_id:
        return -1
    target = str(device_id).strip()
    if not target:
        return -1

    if _device_ids is not None:
        for i, dev_id in enumerate(_device_ids):
            if dev_id == target:
                return i
        low_target = target.lower()
        for i, dev_id in enumerate(_device_ids):
            if dev_id.lower() == low_target:
                return i
        return -1

    if not IS_WIN:
        return -1
    ole32 = _get_ole32()
    if ole32 is None:
        return -1

    enumerator = ctypes.c_void_p()
    col_p = ctypes.c_void_p()
    try:
        hr = int(
            ole32.CoCreateInstance(
                ctypes.byref(CLSID_MMDeviceEnumerator),
                None,
                CLSCTX_ALL,
                ctypes.byref(IID_IMMDeviceEnumerator),
                ctypes.byref(enumerator),
            )
        )
        if hr < 0 or not enumerator.value:
            return -1

        enum_endpoints = _com_vtable_fn(
            enumerator.value,
            VTABLE_MMDEV_ENUM_AUDIO_ENDPOINTS,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        if (
            int(
                enum_endpoints(
                    ctypes.c_void_p(enumerator.value), int(role_flow), DEVICE_STATE_ACTIVE, ctypes.byref(col_p)
                )
            )
            < 0
            or not col_p.value
        ):
            return -1

        get_cnt = _com_vtable_fn(
            col_p.value,
            VTABLE_MMDEVCOL_GET_COUNT,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_uint32),
        )
        get_item = _com_vtable_fn(
            col_p.value,
            VTABLE_MMDEVCOL_ITEM,
            ctypes.c_int32,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        cnt = ctypes.c_uint32(0)
        if int(get_cnt(ctypes.c_void_p(col_p.value), ctypes.byref(cnt))) < 0:
            return -1

        low_target = target.lower()
        ci_match = -1
        for i in range(int(cnt.value)):
            dev_p = ctypes.c_void_p()
            if int(get_item(ctypes.c_void_p(col_p.value), i, ctypes.byref(dev_p))) < 0 or not dev_p.value:
                continue
            try:
                pstr = ctypes.c_void_p()
                get_id = _com_vtable_fn(
                    dev_p.value,
                    VTABLE_MMDEVICE_GET_ID,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                if int(get_id(ctypes.c_void_p(dev_p.value), ctypes.byref(pstr))) >= 0 and pstr.value:
                    try:
                        cur_id = ctypes.wstring_at(pstr.value)
                    finally:
                        ole32.CoTaskMemFree(pstr.value)
                    if cur_id == target:
                        return i
                    if ci_match < 0 and cur_id.lower() == low_target:
                        ci_match = i
            finally:
                _com_release(dev_p.value)
        return ci_match
    finally:
        _com_release(col_p.value)
        _com_release(enumerator.value)


def configure_aec_dmo_properties(
    set_property: Callable[[PROPERTYKEY, PROPVARIANT], int],
    *,
    enable_noise_suppression: bool = True,
    input_device_index: int = -1,
    output_device_index: int = -1,
) -> None:
    """Configure ``CLSID_CWMAudioAEC`` ``IPropertyStore`` in strict WinSDK order.

    Sets ``MFPKEY_WMAAECMA_SYSTEM_MODE = 0`` (``SINGLE_CHANNEL_AEC``),
    ``MFPKEY_WMAAECMA_DMO_SOURCE_MODE = VARIANT_TRUE (-1)``, and (when either
    device index ``>= 0``) ``MFPKEY_WMAAECMA_DEVICE_INDEXES`` BEFORE
    ``SetOutputType`` and ``AllocateStreamingResources``.
    """
    hr = int(set_property(MFPKEY_WMAAECMA_SYSTEM_MODE, make_propvariant_i4(SINGLE_CHANNEL_AEC)))
    if hr < 0:
        raise AudioBackendError("aec", "set_system_mode_failed", hresult=hr)
    hr = int(set_property(MFPKEY_WMAAECMA_DMO_SOURCE_MODE, make_propvariant_bool(True)))
    if hr < 0:
        raise AudioBackendError("aec", "set_source_mode_failed", hresult=hr)
    in_idx = int(input_device_index)
    out_idx = int(output_device_index)
    if in_idx >= 0 or out_idx >= 0:
        packed = pack_aec_device_indexes(input_index=in_idx, output_index=out_idx)
        hr = int(set_property(MFPKEY_WMAAECMA_DEVICE_INDEXES, make_propvariant_i4(packed)))
        if hr < 0:
            raise AudioBackendError("aec", "set_device_indexes_failed", hresult=hr)
    if enable_noise_suppression:
        # Optional feature overrides — ignore benign rejections on constrained drivers.
        if int(set_property(MFPKEY_WMAAECMA_FEATURE_MODE, make_propvariant_bool(True))) >= 0:
            set_property(MFPKEY_WMAAECMA_FEATR_NS, make_propvariant_i4(1))


class _WindowsAecCapture:
    """Windows ``CLSID_CWMAudioAEC`` full-duplex AEC DMO capture backend."""

    def __init__(
        self,
        input_device_id: str | None = None,
        output_device_id: str | None = None,
    ) -> None:
        self._input_device_id = input_device_id
        self._output_device_id = output_device_id
        self._dmo = 0
        self._props = 0
        self._allocated = False
        self._media_buf = _ComMediaBuffer(max_bytes=FRAME_BYTES * 8)
        self._wfx = make_pcm16_waveformat(AEC_SAMPLE_RATE, AEC_CHANNELS, AEC_BITS_PER_SAMPLE)

    def start(self) -> None:
        if not IS_WIN:
            raise AudioBackendError("aec", "non_windows")
        ole32 = _get_ole32()
        if ole32 is None:
            raise AudioBackendError("aec", "ole32_unavailable")

        try:
            dmo_p = ctypes.c_void_p()
            hr = int(
                ole32.CoCreateInstance(
                    ctypes.byref(CLSID_CWMAudioAEC),
                    None,
                    CLSCTX_INPROC_SERVER,
                    ctypes.byref(IID_IMediaObject),
                    ctypes.byref(dmo_p),
                )
            )
            if hr < 0 or not dmo_p.value:
                raise AudioBackendError("aec", "cocreate_failed", hresult=hr)
            self._dmo = int(dmo_p.value)

            self._props = _com_query_interface(self._dmo, IID_IPropertyStore)
            if not self._props:
                raise AudioBackendError("aec", "qi_propertystore_failed")

            set_val_fn = _com_vtable_fn(
                self._props,
                VTABLE_PROPSTORE_SET_VALUE,
                ctypes.c_int32,
                ctypes.POINTER(PROPERTYKEY),
                ctypes.POINTER(PROPVARIANT),
            )

            def _set_prop(key: PROPERTYKEY, pv: PROPVARIANT) -> int:
                return int(set_val_fn(self._props, ctypes.byref(key), ctypes.byref(pv)))

            # Strictly configure properties (including endpoint indexes) BEFORE SetOutputType & AllocateStreamingResources
            in_idx = _resolve_endpoint_index(eCapture, self._input_device_id)
            out_idx = _resolve_endpoint_index(eRender, self._output_device_id)
            configure_aec_dmo_properties(
                _set_prop,
                input_device_index=in_idx,
                output_device_index=out_idx,
            )

            mt = DMO_MEDIA_TYPE()
            mt.majortype = MEDIATYPE_Audio
            mt.subtype = MEDIASUBTYPE_PCM
            mt.bFixedSizeSamples = 1
            mt.bTemporalCompression = 0
            mt.lSampleSize = self._wfx.nBlockAlign
            mt.formattype = FORMAT_WaveFormatEx
            mt.pUnk = None
            mt.cbFormat = ctypes.sizeof(WAVEFORMATEX)
            mt.pbFormat = ctypes.addressof(self._wfx)

            set_out = _com_vtable_fn(
                self._dmo,
                VTABLE_MEDIAOBJECT_SET_OUTPUT_TYPE,
                ctypes.c_int32,
                ctypes.c_uint32,
                ctypes.POINTER(DMO_MEDIA_TYPE),
                ctypes.c_uint32,
            )
            hr = int(set_out(self._dmo, 0, ctypes.byref(mt), 0))
            if hr < 0:
                raise AudioBackendError("aec", "set_output_type_failed", hresult=hr)

            alloc_fn = _com_vtable_fn(
                self._dmo,
                VTABLE_MEDIAOBJECT_ALLOCATE_STREAMING_RESOURCES,
                ctypes.c_int32,
            )
            hr = int(alloc_fn(self._dmo))
            if hr == DMO_NO_ACTIVE_RENDER_STREAM:
                raise AudioBackendError("aec", "no_active_render_stream", hresult=hr)
            if hr < 0:
                raise AudioBackendError("aec", "allocate_resources_failed", hresult=hr)
            self._allocated = True
        except BaseException:
            self.close()
            raise

    def read_frame(self) -> bytes:
        if not self._dmo or not self._allocated:
            raise AudioBackendError("aec", "not_started")
        self._media_buf.reset()
        out_buf = DMO_OUTPUT_DATA_BUFFER()
        out_buf.pBuffer = self._media_buf.ptr
        out_buf.dwStatus = 0
        status = ctypes.c_uint32(0)

        proc_out = _com_vtable_fn(
            self._dmo,
            VTABLE_MEDIAOBJECT_PROCESS_OUTPUT,
            ctypes.c_int32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(DMO_OUTPUT_DATA_BUFFER),
            ctypes.POINTER(ctypes.c_uint32),
        )
        hr = int(proc_out(self._dmo, 0, 1, ctypes.byref(out_buf), ctypes.byref(status)))
        if hr == DMO_NO_ACTIVE_RENDER_STREAM:
            raise AudioBackendError("aec", "no_active_render_stream", hresult=hr)
        if hr < 0:
            raise AudioBackendError("aec", "process_output_failed", hresult=hr)
        return self._media_buf.read_bytes()

    def close(self) -> None:
        if self._allocated and self._dmo:
            with contextlib.suppress(Exception):
                free_fn = _com_vtable_fn(
                    self._dmo,
                    VTABLE_MEDIAOBJECT_FREE_STREAMING_RESOURCES,
                    ctypes.c_int32,
                )
                free_fn(self._dmo)
            self._allocated = False
        _com_release(self._props)
        _com_release(self._dmo)
        self._props = self._dmo = 0


class _WindowsWasapiSharedCapture:
    """Shared-mode WASAPI ``IAudioCaptureClient`` fallback backend."""

    def __init__(self, device_id: str | None = None) -> None:
        self._device_id = device_id
        self._enumerator = 0
        self._device = 0
        self._client = 0
        self._capture = 0
        self._started = False
        self._src_rate = AEC_SAMPLE_RATE
        self._src_channels = AEC_CHANNELS
        self._src_bits = AEC_BITS_PER_SAMPLE
        self._src_float = False
        self._frame_bytes = 2

    def start(self) -> None:
        if not IS_WIN:
            raise AudioBackendError("wasapi_shared", "non_windows")
        ole32 = _get_ole32()
        if ole32 is None:
            raise AudioBackendError("wasapi_shared", "ole32_unavailable")

        pwfx = ctypes.c_void_p()
        try:
            enum_p = ctypes.c_void_p()
            hr = int(
                ole32.CoCreateInstance(
                    ctypes.byref(CLSID_MMDeviceEnumerator),
                    None,
                    CLSCTX_ALL,
                    ctypes.byref(IID_IMMDeviceEnumerator),
                    ctypes.byref(enum_p),
                )
            )
            if hr < 0 or not enum_p.value:
                raise AudioBackendError("wasapi_shared", "create_enumerator_failed", hresult=hr)
            self._enumerator = int(enum_p.value)

            dev_p = ctypes.c_void_p()
            if self._device_id:
                get_dev = _com_vtable_fn(
                    self._enumerator,
                    VTABLE_MMDEV_GET_DEVICE,
                    ctypes.c_int32,
                    ctypes.c_wchar_p,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr = int(get_dev(self._enumerator, self._device_id, ctypes.byref(dev_p)))
            else:
                get_def = _com_vtable_fn(
                    self._enumerator,
                    VTABLE_MMDEV_GET_DEFAULT_AUDIO_ENDPOINT,
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr = int(get_def(self._enumerator, eCapture, eCommunications, ctypes.byref(dev_p)))
            if hr < 0 or not dev_p.value:
                raise AudioBackendError("wasapi_shared", "get_capture_endpoint_failed", hresult=hr)
            self._device = int(dev_p.value)

            client_p = ctypes.c_void_p()
            activate = _com_vtable_fn(
                self._device,
                VTABLE_MMDEVICE_ACTIVATE,
                ctypes.c_int32,
                ctypes.POINTER(GUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = int(activate(self._device, ctypes.byref(IID_IAudioClient), CLSCTX_ALL, None, ctypes.byref(client_p)))
            if hr < 0 or not client_p.value:
                raise AudioBackendError("wasapi_shared", "activate_audioclient_failed", hresult=hr)
            self._client = int(client_p.value)

            init_fn = _com_vtable_fn(
                self._client,
                VTABLE_AUDIOCLIENT_INITIALIZE,
                ctypes.c_int32,
                ctypes.c_int32,
                ctypes.c_uint32,
                ctypes.c_int64,
                ctypes.c_int64,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )

            # Prefer native Win10/11 Audio Engine auto-conversion to 16 kHz mono PCM16.
            wfx_target = make_pcm16_waveformat(AEC_SAMPLE_RATE, AEC_CHANNELS, AEC_BITS_PER_SAMPLE)
            auto_flags = AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
            hr = int(
                init_fn(
                    self._client,
                    AUDCLNT_SHAREMODE_SHARED,
                    auto_flags,
                    100 * 10_000,
                    0,
                    ctypes.byref(wfx_target),
                    None,
                )
            )
            if hr >= 0:
                self._src_rate = AEC_SAMPLE_RATE
                self._src_channels = AEC_CHANNELS
                self._src_bits = AEC_BITS_PER_SAMPLE
                self._src_float = False
                self._frame_bytes = int(wfx_target.nBlockAlign)
            else:
                get_mix = _com_vtable_fn(
                    self._client,
                    VTABLE_AUDIOCLIENT_GET_MIX_FORMAT,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr_mix = int(get_mix(self._client, ctypes.byref(pwfx)))
                if hr_mix < 0 or not pwfx.value:
                    raise AudioBackendError("wasapi_shared", "get_mix_format_failed", hresult=hr_mix)
                mix_wfx = ctypes.cast(pwfx.value, ctypes.POINTER(WAVEFORMATEX)).contents
                hr = int(init_fn(self._client, AUDCLNT_SHAREMODE_SHARED, 0, 100 * 10_000, 0, pwfx.value, None))
                if hr < 0:
                    raise AudioBackendError("wasapi_shared", "initialize_failed", hresult=hr)
                self._src_rate = int(mix_wfx.nSamplesPerSec)
                self._src_channels = int(mix_wfx.nChannels)
                self._src_bits = int(mix_wfx.wBitsPerSample)
                subformat_bytes: bytes | None = None
                if int(mix_wfx.wFormatTag) == WAVE_FORMAT_EXTENSIBLE and int(mix_wfx.cbSize) >= 22:
                    mix_ext = ctypes.cast(pwfx.value, ctypes.POINTER(WAVEFORMATEXTENSIBLE)).contents
                    subformat_bytes = mix_ext.SubFormat.to_bytes()
                self._src_float = is_waveformat_ieee_float(int(mix_wfx.wFormatTag), subformat_bytes)
                self._frame_bytes = max(1, int(mix_wfx.nBlockAlign))

            cap_p = ctypes.c_void_p()
            get_svc = _com_vtable_fn(
                self._client,
                VTABLE_AUDIOCLIENT_GET_SERVICE,
                ctypes.c_int32,
                ctypes.POINTER(GUID),
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = int(get_svc(self._client, ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(cap_p)))
            if hr < 0 or not cap_p.value:
                raise AudioBackendError("wasapi_shared", "get_capture_client_failed", hresult=hr)
            self._capture = int(cap_p.value)

            start_fn = _com_vtable_fn(self._client, VTABLE_AUDIOCLIENT_START, ctypes.c_int32)
            hr = int(start_fn(self._client))
            if hr < 0:
                raise AudioBackendError("wasapi_shared", "start_failed", hresult=hr)
            self._started = True
        except BaseException:
            self.close()
            raise
        finally:
            if pwfx.value:
                ole32.CoTaskMemFree(pwfx.value)

    def read_frame(self) -> bytes:
        if not self._capture or not self._started:
            raise AudioBackendError("wasapi_shared", "not_started")
        next_pkt = _com_vtable_fn(
            self._capture,
            VTABLE_AUDIOCAPTURE_GET_NEXT_PACKET_SIZE,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_uint32),
        )
        get_buf = _com_vtable_fn(
            self._capture,
            VTABLE_AUDIOCAPTURE_GET_BUFFER,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        rel_buf = _com_vtable_fn(
            self._capture,
            VTABLE_AUDIOCAPTURE_RELEASE_BUFFER,
            ctypes.c_int32,
            ctypes.c_uint32,
        )

        chunks: list[bytes] = []
        pkt_frames = ctypes.c_uint32(0)
        while True:
            hr = int(next_pkt(self._capture, ctypes.byref(pkt_frames)))
            if hr == AUDCLNT_E_DEVICE_INVALIDATED or hr < 0:
                raise AudioBackendError("wasapi_shared", "next_packet_failed", hresult=hr)
            if pkt_frames.value == 0:
                break
            pdata = ctypes.c_void_p()
            num_frames = ctypes.c_uint32(0)
            flags = ctypes.c_uint32(0)
            hr = int(
                get_buf(self._capture, ctypes.byref(pdata), ctypes.byref(num_frames), ctypes.byref(flags), None, None)
            )
            if hr == AUDCLNT_S_BUFFER_EMPTY:
                break
            if hr < 0:
                raise AudioBackendError("wasapi_shared", "get_buffer_failed", hresult=hr)
            n_frames = int(num_frames.value)
            try:
                if n_frames > 0:
                    if (int(flags.value) & AUDCLNT_BUFFERFLAGS_SILENT) != 0 or not pdata.value:
                        raw = bytes(n_frames * self._frame_bytes)
                    else:
                        raw = ctypes.string_at(pdata.value, n_frames * self._frame_bytes)
                    chunks.append(
                        _pcm_convert_to_16k_mono_s16(
                            raw,
                            src_rate=self._src_rate,
                            src_channels=self._src_channels,
                            bits_per_sample=self._src_bits,
                            is_float=self._src_float,
                        )
                    )
            finally:
                rel_buf(self._capture, n_frames)
        return b"".join(chunks)

    def close(self) -> None:
        if self._started and self._client:
            with contextlib.suppress(Exception):
                stop_fn = _com_vtable_fn(self._client, VTABLE_AUDIOCLIENT_STOP, ctypes.c_int32)
                stop_fn(self._client)
            self._started = False
        _com_release(self._capture)
        _com_release(self._client)
        _com_release(self._device)
        _com_release(self._enumerator)
        self._capture = self._client = self._device = self._enumerator = 0


class _WindowsEndpointNotifier:
    """Manages ``IMMDeviceEnumerator::RegisterEndpointNotificationCallback`` lifecycle."""

    def __init__(self, device_changed_ev: threading.Event) -> None:
        self._ev = device_changed_ev
        self._enumerator = 0
        self._client: _ComNotificationClient | None = None
        self._registered = False

    def register(self) -> None:
        if not IS_WIN:
            return
        ole32 = _get_ole32()
        if ole32 is None:
            return
        enum_p = ctypes.c_void_p()
        hr = int(
            ole32.CoCreateInstance(
                ctypes.byref(CLSID_MMDeviceEnumerator),
                None,
                CLSCTX_ALL,
                ctypes.byref(IID_IMMDeviceEnumerator),
                ctypes.byref(enum_p),
            )
        )
        if hr < 0 or not enum_p.value:
            return
        self._enumerator = int(enum_p.value)
        self._client = _ComNotificationClient(self._ev)
        reg_fn = _com_vtable_fn(
            self._enumerator,
            VTABLE_MMDEV_REGISTER_ENDPOINT_NOTIFICATION,
            ctypes.c_int32,
            ctypes.c_void_p,
        )
        hr = int(reg_fn(self._enumerator, ctypes.c_void_p(self._client.ptr)))
        if hr >= 0:
            self._registered = True
        else:
            self.unregister()

    def unregister(self) -> None:
        if self._registered and self._enumerator and self._client is not None:
            with contextlib.suppress(Exception):
                unreg_fn = _com_vtable_fn(
                    self._enumerator,
                    VTABLE_MMDEV_UNREGISTER_ENDPOINT_NOTIFICATION,
                    ctypes.c_int32,
                    ctypes.c_void_p,
                )
                unreg_fn(self._enumerator, ctypes.c_void_p(self._client.ptr))
            self._registered = False
        _com_release(self._enumerator)
        self._enumerator = 0
        self._client = None


def enumerate_audio_devices(
    *,
    _provider: Callable[[], dict[str, list[dict[str, str]]]] | None = None,
) -> dict[str, list[dict[str, str]]]:
    """Enumerate active input microphones and output speakers for the UI Device Picker.

    Returns ``{"inputs": [{"id": ..., "name": ..., "default": "true"|"false"}], "outputs": [...]}``.
    """
    if _provider is not None:
        res = _provider()
        return {"inputs": list(res.get("inputs", [])), "outputs": list(res.get("outputs", []))}

    empty: dict[str, list[dict[str, str]]] = {"inputs": [], "outputs": []}
    if not IS_WIN:
        return empty
    ole32 = _get_ole32()
    if ole32 is None:
        return empty

    hr_init = int(ole32.CoInitializeEx(None, COINIT_MULTITHREADED))
    should_uninit = hr_init in (S_OK, S_FALSE)
    if hr_init < 0 and (hr_init & 0xFFFFFFFF) != (RPC_E_CHANGED_MODE & 0xFFFFFFFF):
        return empty

    enumerator = ctypes.c_void_p()
    try:
        hr = int(
            ole32.CoCreateInstance(
                ctypes.byref(CLSID_MMDeviceEnumerator),
                None,
                CLSCTX_ALL,
                ctypes.byref(IID_IMMDeviceEnumerator),
                ctypes.byref(enumerator),
            )
        )
        if hr < 0 or not enumerator.value:
            return empty

        enum_endpoints = _com_vtable_fn(
            enumerator.value,
            VTABLE_MMDEV_ENUM_AUDIO_ENDPOINTS,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        get_default = _com_vtable_fn(
            enumerator.value,
            VTABLE_MMDEV_GET_DEFAULT_AUDIO_ENDPOINT,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )

        def _device_id(dev_ptr: int) -> str:
            pstr = ctypes.c_void_p()
            fn = _com_vtable_fn(dev_ptr, VTABLE_MMDEVICE_GET_ID, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p))
            if int(fn(dev_ptr, ctypes.byref(pstr))) < 0 or not pstr.value:
                return ""
            try:
                return ctypes.wstring_at(pstr.value)
            finally:
                ole32.CoTaskMemFree(pstr.value)

        def _device_name(dev_ptr: int) -> str:
            store_p = ctypes.c_void_p()
            open_ps = _com_vtable_fn(
                dev_ptr,
                VTABLE_MMDEVICE_OPEN_PROPERTY_STORE,
                ctypes.c_int32,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_void_p),
            )
            if int(open_ps(dev_ptr, STGM_READ, ctypes.byref(store_p))) < 0 or not store_p.value:
                return ""
            pv = PROPVARIANT()
            try:
                get_val = _com_vtable_fn(
                    store_p.value,
                    VTABLE_PROPSTORE_GET_VALUE,
                    ctypes.c_int32,
                    ctypes.POINTER(PROPERTYKEY),
                    ctypes.POINTER(PROPVARIANT),
                )
                if int(get_val(store_p.value, ctypes.byref(PKEY_Device_FriendlyName), ctypes.byref(pv))) < 0:
                    return ""
                if pv.vt == VT_LPWSTR and pv.val.pwszVal:
                    return ctypes.wstring_at(pv.val.pwszVal)
                return ""
            finally:
                with contextlib.suppress(Exception):
                    ole32.PropVariantClear(ctypes.byref(pv))
                _com_release(store_p.value)

        def _list_flow(flow: int) -> list[dict[str, str]]:
            default_id = ""
            def_dev = ctypes.c_void_p()
            if int(get_default(enumerator.value, flow, eConsole, ctypes.byref(def_dev))) >= 0 and def_dev.value:
                try:
                    default_id = _device_id(def_dev.value)
                finally:
                    _com_release(def_dev.value)

            col_p = ctypes.c_void_p()
            if (
                int(enum_endpoints(enumerator.value, flow, DEVICE_STATE_ACTIVE, ctypes.byref(col_p))) < 0
                or not col_p.value
            ):
                return []
            items: list[dict[str, str]] = []
            try:
                get_cnt = _com_vtable_fn(
                    col_p.value,
                    VTABLE_MMDEVCOL_GET_COUNT,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_uint32),
                )
                get_item = _com_vtable_fn(
                    col_p.value,
                    VTABLE_MMDEVCOL_ITEM,
                    ctypes.c_int32,
                    ctypes.c_uint32,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                cnt = ctypes.c_uint32(0)
                if int(get_cnt(col_p.value, ctypes.byref(cnt))) < 0:
                    return []
                for i in range(int(cnt.value)):
                    dev_p = ctypes.c_void_p()
                    if int(get_item(col_p.value, i, ctypes.byref(dev_p))) < 0 or not dev_p.value:
                        continue
                    try:
                        dev_id = _device_id(dev_p.value)
                        dev_name = _device_name(dev_p.value) or dev_id
                        items.append(
                            {
                                "id": dev_id,
                                "name": dev_name,
                                "default": "true" if (default_id and dev_id == default_id) else "false",
                            }
                        )
                    finally:
                        _com_release(dev_p.value)
            finally:
                _com_release(col_p.value)
            return items

        return {"inputs": _list_flow(eCapture), "outputs": _list_flow(eRender)}
    finally:
        _com_release(enumerator.value)
        if should_uninit:
            with contextlib.suppress(Exception):
                ole32.CoUninitialize()


class FullDuplexAudioEngine:
    """Dedicated MTA full-duplex audio engine with AEC, 40 ms silent keepalive,
    shared-mode WASAPI fallback, and lock-free ``IMMNotificationClient`` hot-swap.

    Runs strictly on its own ``COINIT_MULTITHREADED`` daemon thread so COM
    apartments never collide with Win32 UI STA threads.
    """

    def __init__(
        self,
        *,
        on_audio_frame: Callable[[bytes], None] | None = None,
        aec_factory: Callable[[], Any] | None = None,
        wasapi_capture_factory: Callable[[], Any] | None = None,
        keepalive_factory: Callable[[], Any] | None = None,
        notifier_factory: Callable[[threading.Event], Any] | None = None,
        pre_roll: PreRollRingBuffer | None = None,
        backchannel_filter: BackchannelFilter | None = None,
        input_device_id: str | None = None,
        output_device_id: str | None = None,
        poll_interval_s: float = FRAME_MS / 1000.0,
    ) -> None:
        self._on_audio_frame = on_audio_frame
        self._aec_factory = aec_factory
        self._wasapi_capture_factory = wasapi_capture_factory
        self._keepalive_factory = keepalive_factory
        self._notifier_factory = notifier_factory
        self.pre_roll: PreRollRingBuffer = pre_roll if pre_roll is not None else PreRollRingBuffer(max_ms=300.0)
        self.backchannel_filter: BackchannelFilter = (
            backchannel_filter if backchannel_filter is not None else BackchannelFilter()
        )
        self.input_device_id = input_device_id
        self.output_device_id = output_device_id
        self._poll_interval_s = max(0.002, float(poll_interval_s))

        self._stop_ev = threading.Event()
        self._ready_ev = threading.Event()
        self._device_changed_ev = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._frame_queue: queue.Queue[bytes] = queue.Queue(maxsize=64)

        self.backend_name: str = "stopped"
        self.keepalive_active: bool = False
        self.keepalive_ticks: int = 0
        self.hot_swap_count: int = 0
        self.fallback_count: int = 0
        self.frames_captured: int = 0
        self.last_error: str | None = None
        self.mta_thread_id: int | None = None
        self.tts_volume: float = 1.0

    @property
    def is_running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive() and not self._stop_ev.is_set()

    def set_tts_volume(self, volume: float) -> float:
        """Update TTS output gain (clamped to ``[0.0, 1.0]``) for soft-ducking/restoration."""
        self.tts_volume = max(0.0, min(1.0, float(volume)))
        return self.tts_volume

    def signal_device_change(self) -> None:
        """Lock-free hot-swap trigger matching ``IMMNotificationClient`` callbacks."""
        self._device_changed_ev.set()

    def start(self, *, wait_ready_s: float = 2.0) -> bool:
        """Start the dedicated MTA audio worker thread."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop_ev.clear()
            self._ready_ev.clear()
            self._device_changed_ev.clear()
            self.last_error = None
            t = threading.Thread(target=self._run_mta_loop, name="simmy-audio-mta", daemon=True)
            self._thread = t
            t.start()
        if wait_ready_s > 0:
            return self._ready_ev.wait(timeout=wait_ready_s)
        return True

    def stop(self, timeout_s: float = 2.0) -> None:
        """Signal the MTA worker to shut down cleanly and release all COM resources."""
        self._stop_ev.set()
        self._device_changed_ev.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout_s)
        with self._lock:
            self._thread = None
            self.backend_name = "stopped"
            self.keepalive_active = False

    def __enter__(self) -> FullDuplexAudioEngine:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    def read_frame_nowait(self) -> bytes | None:
        try:
            return self._frame_queue.get_nowait()
        except queue.Empty:
            return None

    def _safe_close(self, obj: Any) -> None:
        if obj is None:
            return
        for method_name in ("close", "stop", "unregister"):
            fn = getattr(obj, method_name, None)
            if callable(fn):
                with contextlib.suppress(Exception):
                    fn()
                return

    def _start_obj(self, obj: Any) -> None:
        start_fn = getattr(obj, "start", None)
        if callable(start_fn):
            start_fn()

    def _open_keepalive(self) -> Any:
        if self._keepalive_factory is not None:
            ka = self._keepalive_factory()
        elif IS_WIN:
            ka = _WindowsWasapiSilentKeepalive(device_id=self.output_device_id)
        else:
            return None
        if ka is not None:
            self._start_obj(ka)
            self.keepalive_active = True
        return ka

    def _open_capture_stack(self) -> tuple[Any, Any, str]:
        """Open primary AEC + 40 ms silent keepalive; automatically fall back to shared-mode WASAPI."""
        keepalive: Any = None
        aec_err: Exception | None = None

        # 1. Start mandatory 40 ms silent WASAPI keepalive BEFORE AEC init (prevents 0x87CC000A)
        try:
            keepalive = self._open_keepalive()
        except Exception as exc:
            self.last_error = f"keepalive:{exc}"
            self.keepalive_active = False
            keepalive = None

        # 2. Primary capture: CLSID_CWMAudioAEC
        if self._aec_factory is not None or IS_WIN:
            aec: Any = None
            try:
                aec = (
                    self._aec_factory()
                    if self._aec_factory is not None
                    else _WindowsAecCapture(
                        input_device_id=self.input_device_id,
                        output_device_id=self.output_device_id,
                    )
                )
                if aec is not None:
                    self._start_obj(aec)
                    return aec, keepalive, "aec"
            except Exception as exc:
                self._safe_close(aec)
                aec_err = exc
                self.last_error = str(exc)
                self.fallback_count += 1
                log.warning("AEC capture unavailable (%s); falling back to shared-mode WASAPI", exc)

        # AEC failed or unavailable -> tear down keepalive (only needed for AEC) and open shared WASAPI
        if keepalive is not None:
            self._safe_close(keepalive)
            keepalive = None
            self.keepalive_active = False

        # 3. Fallback capture: shared-mode WASAPI IAudioCaptureClient
        if self._wasapi_capture_factory is not None or IS_WIN:
            wasapi: Any = None
            try:
                wasapi = (
                    self._wasapi_capture_factory()
                    if self._wasapi_capture_factory is not None
                    else _WindowsWasapiSharedCapture(device_id=self.input_device_id)
                )
                if wasapi is not None:
                    self._start_obj(wasapi)
                    return wasapi, None, "wasapi_shared"
            except Exception as exc:
                self._safe_close(wasapi)
                self.last_error = f"wasapi_shared:{exc}"
                log.warning("Shared-mode WASAPI capture failed: %s", exc)
        elif aec_err is not None:
            self.last_error = str(aec_err)

        return None, None, "none"

    def _dispatch_frame(self, pcm: bytes) -> None:
        if not pcm:
            return
        self.frames_captured += 1
        self.pre_roll.push(pcm)
        try:
            self._frame_queue.put_nowait(pcm)
        except queue.Full:
            with contextlib.suppress(queue.Empty):
                self._frame_queue.get_nowait()
            with contextlib.suppress(queue.Full):
                self._frame_queue.put_nowait(pcm)
        if self._on_audio_frame is not None:
            try:
                self._on_audio_frame(pcm)
            except Exception as exc:
                log.debug("on_audio_frame callback error: %s", exc)

    def _run_mta_loop(self) -> None:
        """Dedicated ``COINIT_MULTITHREADED`` thread body."""
        self.mta_thread_id = threading.get_ident()
        ole32 = _get_ole32() if IS_WIN else None
        should_uninit = False
        if ole32 is not None:
            hr_init = int(ole32.CoInitializeEx(None, COINIT_MULTITHREADED))
            should_uninit = hr_init in (S_OK, S_FALSE)

        notifier: Any = None
        capture: Any = None
        keepalive: Any = None

        try:
            # Register signal-only IMMNotificationClient for endpoint hot-swap
            if self._notifier_factory is not None:
                notifier = self._notifier_factory(self._device_changed_ev)
                reg_fn = getattr(notifier, "register", None)
                if callable(reg_fn):
                    reg_fn()
            elif IS_WIN:
                notifier = _WindowsEndpointNotifier(self._device_changed_ev)
                notifier.register()

            capture, keepalive, self.backend_name = self._open_capture_stack()
            self._ready_ev.set()

            while not self._stop_ev.is_set():
                # Handle signal-only IMMNotificationClient device hot-swap on MTA thread
                if self._device_changed_ev.is_set():
                    self._device_changed_ev.clear()
                    if self._stop_ev.is_set():
                        break
                    self._safe_close(capture)
                    self._safe_close(keepalive)
                    capture = None
                    keepalive = None
                    self.keepalive_active = False
                    self._stop_ev.wait(timeout=0.15)
                    if self._stop_ev.is_set():
                        break
                    capture, keepalive, self.backend_name = self._open_capture_stack()
                    self.hot_swap_count += 1
                    continue

                # Continuously pump 40 ms silent keepalive while AEC is active
                if keepalive is not None:
                    pump_fn = getattr(keepalive, "pump", None)
                    if callable(pump_fn):
                        try:
                            pump_fn()
                            self.keepalive_ticks += 1
                        except Exception as exc:
                            self.last_error = f"keepalive:{exc}"
                            self._device_changed_ev.set()
                            continue

                if capture is None:
                    self._stop_ev.wait(timeout=self._poll_interval_s)
                    continue

                try:
                    read_fn = getattr(capture, "read_frame", None)
                    pcm = read_fn() if callable(read_fn) else b""
                except Exception as exc:
                    self.last_error = str(exc)
                    if self.backend_name == "aec":
                        # Automatic runtime failover from AEC (e.g., 0x87CC000A) to shared WASAPI
                        self.fallback_count += 1
                        self._safe_close(capture)
                        self._safe_close(keepalive)
                        capture = None
                        keepalive = None
                        self.keepalive_active = False
                        new_capture: Any = None
                        try:
                            if self._wasapi_capture_factory is not None:
                                new_capture = self._wasapi_capture_factory()
                            elif IS_WIN:
                                new_capture = _WindowsWasapiSharedCapture(device_id=self.input_device_id)
                            if new_capture is not None:
                                self._start_obj(new_capture)
                                capture = new_capture
                                self.backend_name = "wasapi_shared"
                            else:
                                self.backend_name = "none"
                        except Exception as fb_exc:
                            self._safe_close(new_capture)
                            self.last_error = f"wasapi_shared:{fb_exc}"
                            capture = None
                            self.backend_name = "none"
                    else:
                        # Shared WASAPI stream error (e.g., AUDCLNT_E_DEVICE_INVALIDATED) -> hot-swap retry
                        self._device_changed_ev.set()
                    continue

                if pcm:
                    self._dispatch_frame(bytes(pcm))

                self._stop_ev.wait(timeout=self._poll_interval_s)
        finally:
            self._ready_ev.set()
            self._safe_close(capture)
            self._safe_close(keepalive)
            self.keepalive_active = False
            # Always unregister IMMNotificationClient BEFORE CoUninitialize / thread exit
            if notifier is not None:
                unreg_fn = getattr(notifier, "unregister", None)
                if callable(unreg_fn):
                    with contextlib.suppress(Exception):
                        unreg_fn()
                else:
                    self._safe_close(notifier)
            self.backend_name = "stopped"
            if should_uninit and ole32 is not None:
                with contextlib.suppress(Exception):
                    ole32.CoUninitialize()


# ===========================================================================
# 6. Active-Only Physical Takeover Hook & Wrap-Safe Human Idle Yield
# ===========================================================================


def compute_idle_ms(now_tick32: int, last_input_tick32: int) -> int:
    """Wrap-safe 32-bit tick difference handling 49.7-day ``GetTickCount()`` rollover."""
    return (int(now_tick32) - int(last_input_tick32)) & 0xFFFFFFFF


def idle_ms_since_last_input() -> int:
    """Return milliseconds since last physical user input (``10_000`` on non-Windows)."""
    if not IS_WIN:
        return 10_000
    user32 = _get_user32()
    kernel32 = _get_kernel32()
    if user32 is None or kernel32 is None:
        return 10_000
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return 10_000
    now_tick = int(kernel32.GetTickCount())
    return compute_idle_ms(now_tick, int(lii.dwTime))


_LAST_OWN_SEND_INPUT_AT: float = 0.0


def record_own_send_input() -> None:
    """Record that Simmy itself just called Win32 ``SendInput`` so cooperative yield ignores it."""
    global _LAST_OWN_SEND_INPUT_AT
    _LAST_OWN_SEND_INPUT_AT = time.monotonic()


def should_yield_to_human(threshold_ms: int = 250) -> bool:
    """Return ``True`` when physical user input occurred within ``threshold_ms``."""
    if _LAST_OWN_SEND_INPUT_AT > 0.0 and (time.monotonic() - _LAST_OWN_SEND_INPUT_AT) < 0.35:
        return False
    return idle_ms_since_last_input() < int(threshold_ms)


class OpticalJitterFilter:
    """Optical-mouse micro-jitter & single-tick glitch deadband filter.

    Tracks anchor ``(x, y, t_ms)`` on the first non-injected ``WM_MOUSEMOVE``,
    resets the anchor if the idle gap exceeds ``reset_idle_ms`` (default 250 ms),
    ignores micro-jitter ``< min_distance_px`` (default 12 px) OR instantaneous
    glitches ``< min_duration_ms`` (default 80 ms), and triggers ONLY when
    displacement ``>= min_distance_px`` AND sustained ``>= min_duration_ms``.
    """

    def __init__(
        self,
        min_distance_px: float = 12.0,
        min_duration_ms: float = 80.0,
        *,
        reset_idle_ms: float = 250.0,
    ) -> None:
        self.min_distance_px = float(min_distance_px)
        self.min_duration_ms = float(min_duration_ms)
        self.reset_idle_ms = float(reset_idle_ms)
        self._anchor_x: int | None = None
        self._anchor_y: int | None = None
        self._anchor_t: float | None = None
        self._last_t: float | None = None

    def reset(self) -> None:
        self._anchor_x = None
        self._anchor_y = None
        self._anchor_t = None
        self._last_t = None

    def feed(self, x: int, y: int, now_ms: float) -> bool:
        """Process a non-injected mouse move sample; return ``True`` on deliberate human move."""
        ix, iy, t = int(x), int(y), float(now_ms)
        if (
            self._anchor_x is None
            or self._anchor_y is None
            or self._anchor_t is None
            or self._last_t is None
            or t < self._last_t
            or (t - self._last_t) > self.reset_idle_ms
        ):
            self._anchor_x = ix
            self._anchor_y = iy
            self._anchor_t = t
            self._last_t = t
            return False

        self._last_t = t
        dist = math.hypot(ix - self._anchor_x, iy - self._anchor_y)
        elapsed = t - self._anchor_t
        if dist >= self.min_distance_px and elapsed >= self.min_duration_ms:
            self._anchor_x = ix
            self._anchor_y = iy
            self._anchor_t = t
            return True
        return False


_MOUSE_TAKEOVER_MSGS = frozenset(
    {
        WM_LBUTTONDOWN,
        WM_RBUTTONDOWN,
        WM_MBUTTONDOWN,
        WM_XBUTTONDOWN,
        WM_MOUSEWHEEL,
        WM_MOUSEHWHEEL,
    }
)


class PhysicalTakeoverHook:
    """Active-only physical takeover & emergency kill hook (``WH_MOUSE_LL`` + ``WH_KEYBOARD_LL``).

    Hooks are installed ONLY between ``activate()`` and ``deactivate()`` (while
    Simmy is actively driving input), eliminating idle mouse latency when Simmy
    is waiting or conversing.
    """

    def __init__(
        self,
        *,
        on_takeover: Callable[[str], None] | None = None,
        on_kill: Callable[[str], None] | None = None,
        jitter_filter: OpticalJitterFilter | None = None,
        escape_double_window_ms: float = 650.0,
        install_win32_hooks: bool = True,
    ) -> None:
        self._on_takeover = on_takeover
        self._on_kill = on_kill
        self._jitter: OpticalJitterFilter = (
            jitter_filter if jitter_filter is not None else OpticalJitterFilter(12.0, 80.0)
        )
        self.escape_double_window_ms = float(escape_double_window_ms)
        self._install_win32_hooks = bool(install_win32_hooks)

        self._lock = threading.Lock()
        self._active = False
        self._last_escape_ms: float | None = None
        self._esc_down: bool = False
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self.hook_error: str | None = None

    @property
    def active(self) -> bool:
        return self._active

    def _fire_takeover(self, reason: str) -> None:
        if self._on_takeover is not None:
            try:
                self._on_takeover(reason)
            except Exception as exc:
                log.debug("on_takeover callback error: %s", exc)

    def _fire_kill(self, reason: str) -> None:
        if self._on_kill is not None:
            try:
                self._on_kill(reason)
            except Exception as exc:
                log.debug("on_kill callback error: %s", exc)

    def process_mouse_event(
        self,
        msg: int,
        x: int,
        y: int,
        flags: int,
        extra_info: int,
        now_ms: float,
    ) -> str | None:
        """Pure-Python low-level mouse hook classifier (cross-platform testable)."""
        if not self._active:
            return None
        if int(extra_info) == OUR_TAG or (int(flags) & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED)) != 0:
            # Reset jitter anchor across Simmy's own cursor jumps so a 1-px mouse tick after
            # SendInput never computes an 800-px displacement and triggers a false takeover.
            if msg == WM_MOUSEMOVE:
                self._jitter.reset()
            return None
        if msg in _MOUSE_TAKEOVER_MSGS:
            self._fire_takeover("mouse_click")
            return "mouse_click"
        if msg == WM_MOUSEMOVE:
            if self._jitter.feed(x, y, now_ms):
                self._fire_takeover("mouse_move")
                return "mouse_move"
            return None
        return None

    def process_key_event(
        self,
        msg: int,
        vk: int,
        flags: int,
        extra_info: int,
        now_ms: float,
    ) -> str | None:
        """Pure-Python low-level keyboard hook classifier (cross-platform testable)."""
        if not self._active:
            return None
        if int(extra_info) == OUR_TAG or (int(flags) & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED)) != 0:
            return None
        key = int(vk)
        if msg in (WM_KEYUP, WM_SYSKEYUP):
            if key == VK_ESCAPE:
                self._esc_down = False
            return None
        if msg not in (WM_KEYDOWN, WM_SYSKEYDOWN):
            return None
        if key == VK_F12:
            self._last_escape_ms = None
            self._esc_down = False
            self._fire_kill("f12")
            return "kill:f12"
        if key == VK_ESCAPE:
            if self._esc_down:
                # Ignore OS key-repeat while Esc is held down
                return None
            self._esc_down = True
            t = float(now_ms)
            prev = self._last_escape_ms
            if prev is not None and 0.0 <= (t - prev) <= self.escape_double_window_ms:
                self._last_escape_ms = None
                self._fire_kill("escape_x2")
                return "kill:escape_x2"
            self._last_escape_ms = t
            return None
        self._fire_takeover("key_press")
        return "key_press"

    def _run_hook_thread(self) -> None:
        user32 = _get_user32()
        kernel32 = _get_kernel32()
        if user32 is None or kernel32 is None:
            self.hook_error = "win32_dll_unavailable"
            self._ready.set()
            return

        msg = MSG()
        # Ensure thread message queue exists before PostThreadMessageW(WM_QUIT)
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        hook_proto = _COM_FUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t)

        def _mouse_proc(n_code: int, wparam: int, lparam: int) -> int:
            if n_code >= 0 and lparam:
                with contextlib.suppress(Exception):
                    info = MSLLHOOKSTRUCT.from_address(int(lparam))
                    self.process_mouse_event(
                        int(wparam),
                        int(info.pt.x),
                        int(info.pt.y),
                        int(info.flags),
                        int(info.dwExtraInfo),
                        time.monotonic() * 1000.0,
                    )
            return int(user32.CallNextHookEx(None, n_code, wparam, lparam))

        def _key_proc(n_code: int, wparam: int, lparam: int) -> int:
            if n_code >= 0 and lparam:
                with contextlib.suppress(Exception):
                    info = KBDLLHOOKSTRUCT.from_address(int(lparam))
                    self.process_key_event(
                        int(wparam),
                        int(info.vkCode),
                        int(info.flags),
                        int(info.dwExtraInfo),
                        time.monotonic() * 1000.0,
                    )
            return int(user32.CallNextHookEx(None, n_code, wparam, lparam))

        mouse_cb = hook_proto(_mouse_proc)
        key_cb = hook_proto(_key_proc)
        hmod = kernel32.GetModuleHandleW(None)
        h_kb = user32.SetWindowsHookExW(WH_KEYBOARD_LL, ctypes.cast(key_cb, ctypes.c_void_p), hmod, 0)
        if not h_kb:
            self.hook_error = "SetWindowsHookExW(WH_KEYBOARD_LL) failed"
            self._ready.set()
            return
        h_ms = user32.SetWindowsHookExW(WH_MOUSE_LL, ctypes.cast(mouse_cb, ctypes.c_void_p), hmod, 0)
        if not h_ms:
            user32.UnhookWindowsHookEx(h_kb)
            self.hook_error = "SetWindowsHookExW(WH_MOUSE_LL) failed"
            self._ready.set()
            return

        self._thread_id = int(kernel32.GetCurrentThreadId())
        self._ready.set()
        try:
            while self._active:
                ret = int(user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                if ret <= 0:
                    break
        finally:
            with contextlib.suppress(Exception):
                user32.UnhookWindowsHookEx(h_kb)
            with contextlib.suppress(Exception):
                user32.UnhookWindowsHookEx(h_ms)
            self._thread_id = None

    def activate(self, *, timeout_s: float = 2.0) -> bool:
        """Install active-only takeover hooks while Simmy is executing desktop actions."""
        with self._lock:
            if self._active:
                return True
            self._active = True
            self._jitter.reset()
            self._last_escape_ms = None
            self._esc_down = False
            self.hook_error = None

            if not (IS_WIN and self._install_win32_hooks):
                return True

            self._ready.clear()
            t = threading.Thread(target=self._run_hook_thread, name="simmy-takeover-hook", daemon=True)
            self._thread = t
            t.start()

        self._ready.wait(timeout=timeout_s)
        return self.hook_error is None

    def deactivate(self, *, timeout_s: float = 2.0) -> None:
        """Unhook immediately when Simmy returns to idle (zero idle mouse lag)."""
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._jitter.reset()
            self._last_escape_ms = None
            self._esc_down = False
            tid = self._thread_id
            t = self._thread
            self._thread = None

        if IS_WIN and tid:
            user32 = _get_user32()
            if user32 is not None:
                with contextlib.suppress(Exception):
                    user32.PostThreadMessageW(int(tid), WM_QUIT, 0, 0)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout_s)

    def __enter__(self) -> PhysicalTakeoverHook:
        self.activate()
        return self

    def __exit__(self, *args: object) -> None:
        self.deactivate()


__all__ = [
    "AEC_BITS_PER_SAMPLE",
    "AEC_CHANNELS",
    "AEC_SAMPLE_RATE",
    "AUDCLNT_BUFFERFLAGS_SILENT",
    "AUDCLNT_E_DEVICE_INVALIDATED",
    "AUDCLNT_S_BUFFER_EMPTY",
    "AUDCLNT_SHAREMODE_SHARED",
    "AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM",
    "AUDCLNT_STREAMFLAGS_EVENTCALLBACK",
    "AUDCLNT_STREAMFLAGS_LOOPBACK",
    "AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY",
    "AudioBackendError",
    "AudioCategory_Communications",
    "AudioSessionHandle",
    "BACKCHANNEL_PHRASES",
    "BackchannelFilter",
    "BargeInAction",
    "CLSID_CWMAudioAEC",
    "CLSID_MMDeviceEnumerator",
    "CLSCTX_ALL",
    "CLSCTX_INPROC_SERVER",
    "COINIT_MULTITHREADED",
    "DEVICE_STATE_ACTIVE",
    "DMO_MEDIA_TYPE",
    "DMO_NO_ACTIVE_RENDER_STREAM",
    "DMO_OUTPUT_DATA_BUFFER",
    "FILETIME",
    "FORMAT_WaveFormatEx",
    "FRAME_BYTES",
    "FRAME_MS",
    "FullDuplexAudioEngine",
    "GUID",
    "IID_IAudioCaptureClient",
    "IID_IAudioClient",
    "IID_IAudioRenderClient",
    "IID_IAudioSessionControl2",
    "IID_IAudioSessionEnumerator",
    "IID_IAudioSessionManager2",
    "IID_IMMDevice",
    "IID_IMMDeviceCollection",
    "IID_IMMDeviceEnumerator",
    "IID_IMMNotificationClient",
    "IID_IMediaBuffer",
    "IID_IMediaObject",
    "IID_IPropertyStore",
    "IID_ISimpleAudioVolume",
    "IID_IUnknown",
    "IS_WIN",
    "KBDLLHOOKSTRUCT",
    "KEEPALIVE_MS",
    "KSDATAFORMAT_SUBTYPE_IEEE_FLOAT",
    "KSDATAFORMAT_SUBTYPE_PCM",
    "LASTINPUTINFO",
    "LLKHF_INJECTED",
    "LLMHF_INJECTED",
    "MEDIASUBTYPE_PCM",
    "MEDIATYPE_Audio",
    "MFPKEY_WMAAECMA_DEVICE_INDEXES",
    "MFPKEY_WMAAECMA_DMO_SOURCE_MODE",
    "MFPKEY_WMAAECMA_FEATR_NS",
    "MFPKEY_WMAAECMA_FEATURE_MODE",
    "MFPKEY_WMAAECMA_SYSTEM_MODE",
    "MSG",
    "MSLLHOOKSTRUCT",
    "OUR_TAG",
    "OpticalJitterFilter",
    "PKEY_Device_FriendlyName",
    "POINT",
    "PROPERTYKEY",
    "PROPVARIANT",
    "PhysicalTakeoverHook",
    "PreRollRingBuffer",
    "ProcessVolumeDucker",
    "SINGLE_CHANNEL_AEC",
    "SOFT_DUCK_TTS_VOLUME",
    "STGM_READ",
    "STOP_WORDS",
    "VARIANT_FALSE",
    "VARIANT_TRUE",
    "VK_ESCAPE",
    "VK_F12",
    "VT_BOOL",
    "VT_EMPTY",
    "VT_I4",
    "VT_LPWSTR",
    "VTABLE_AUDIOCAPTURE_GET_BUFFER",
    "VTABLE_AUDIOCAPTURE_GET_NEXT_PACKET_SIZE",
    "VTABLE_AUDIOCAPTURE_RELEASE_BUFFER",
    "VTABLE_AUDIOCLIENT_GET_BUFFER_SIZE",
    "VTABLE_AUDIOCLIENT_GET_CURRENT_PADDING",
    "VTABLE_AUDIOCLIENT_GET_DEVICE_PERIOD",
    "VTABLE_AUDIOCLIENT_GET_MIX_FORMAT",
    "VTABLE_AUDIOCLIENT_GET_SERVICE",
    "VTABLE_AUDIOCLIENT_INITIALIZE",
    "VTABLE_AUDIOCLIENT_START",
    "VTABLE_AUDIOCLIENT_STOP",
    "VTABLE_AUDIORENDER_GET_BUFFER",
    "VTABLE_AUDIORENDER_RELEASE_BUFFER",
    "VTABLE_AUDIOSESSIONCTL2_GET_PROCESS_ID",
    "VTABLE_AUDIOSESSIONCTL2_IS_SYSTEM_SOUNDS",
    "VTABLE_AUDIOSESSIONENUM_GET_COUNT",
    "VTABLE_AUDIOSESSIONENUM_GET_SESSION",
    "VTABLE_AUDIOSESSIONMGR2_GET_SESSION_ENUMERATOR",
    "VTABLE_MEDIABUFFER_GET_BUFFER_AND_LENGTH",
    "VTABLE_MEDIABUFFER_GET_MAX_LENGTH",
    "VTABLE_MEDIABUFFER_SET_LENGTH",
    "VTABLE_MEDIAOBJECT_ALLOCATE_STREAMING_RESOURCES",
    "VTABLE_MEDIAOBJECT_FLUSH",
    "VTABLE_MEDIAOBJECT_FREE_STREAMING_RESOURCES",
    "VTABLE_MEDIAOBJECT_PROCESS_OUTPUT",
    "VTABLE_MEDIAOBJECT_SET_OUTPUT_TYPE",
    "VTABLE_MMDEV_ENUM_AUDIO_ENDPOINTS",
    "VTABLE_MMDEV_GET_DEFAULT_AUDIO_ENDPOINT",
    "VTABLE_MMDEV_GET_DEVICE",
    "VTABLE_MMDEV_REGISTER_ENDPOINT_NOTIFICATION",
    "VTABLE_MMDEV_UNREGISTER_ENDPOINT_NOTIFICATION",
    "VTABLE_MMDEVCOL_GET_COUNT",
    "VTABLE_MMDEVCOL_ITEM",
    "VTABLE_MMDEVICE_ACTIVATE",
    "VTABLE_MMDEVICE_GET_ID",
    "VTABLE_MMDEVICE_GET_STATE",
    "VTABLE_MMDEVICE_OPEN_PROPERTY_STORE",
    "VTABLE_PROPSTORE_GET_VALUE",
    "VTABLE_PROPSTORE_SET_VALUE",
    "VTABLE_SIMPLEAUDIOVOL_GET_MASTER_VOLUME",
    "VTABLE_SIMPLEAUDIOVOL_GET_MUTE",
    "VTABLE_SIMPLEAUDIOVOL_SET_MASTER_VOLUME",
    "VTABLE_SIMPLEAUDIOVOL_SET_MUTE",
    "VTABLE_UNKNOWN_ADDREF",
    "VTABLE_UNKNOWN_QUERYINTERFACE",
    "VTABLE_UNKNOWN_RELEASE",
    "WAVEFORMATEX",
    "WAVEFORMATEXTENSIBLE",
    "WAVE_FORMAT_EXTENSIBLE",
    "WAVE_FORMAT_IEEE_FLOAT",
    "WAVE_FORMAT_PCM",
    "WH_KEYBOARD_LL",
    "WH_MOUSE_LL",
    "WM_KEYDOWN",
    "WM_KEYUP",
    "WM_LBUTTONDOWN",
    "WM_MBUTTONDOWN",
    "WM_MOUSEMOVE",
    "WM_MOUSEWHEEL",
    "WM_QUIT",
    "WM_RBUTTONDOWN",
    "WM_SYSKEYDOWN",
    "WM_SYSKEYUP",
    "compute_idle_ms",
    "configure_aec_dmo_properties",
    "eAll",
    "eCapture",
    "eCommunications",
    "eConsole",
    "eMultimedia",
    "eRender",
    "enumerate_audio_devices",
    "idle_ms_since_last_input",
    "is_waveformat_ieee_float",
    "make_pcm16_waveformat",
    "make_propvariant_bool",
    "make_propvariant_i4",
    "pack_aec_device_indexes",
    "pcm16_rms",
    "scale_pcm16_volume",
    "should_yield_to_human",
    "with_windows_audio_sessions",
]
