"""Comprehensive cross-platform ABI, mock-COM, pre-roll, backchannel, crash-safe
volume ducking, full-duplex failover/hot-swap, and physical takeover hook tests
for ``simmy.win_audio``.

Runs 100% offline on Linux/macOS/Windows with 0 skips and ZERO third-party deps.
"""

from __future__ import annotations

import ast
import ctypes
import json
import os
import struct
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import simmy.win_audio as win_audio
from simmy._win32 import OUR_TAG
from simmy.win_audio import (
    AEC_BITS_PER_SAMPLE,
    AEC_CHANNELS,
    AEC_SAMPLE_RATE,
    AUDCLNT_BUFFERFLAGS_SILENT,
    AUDCLNT_E_DEVICE_INVALIDATED,
    AUDCLNT_SHAREMODE_SHARED,
    AUDCLNT_STREAMFLAGS_LOOPBACK,
    BACKCHANNEL_PHRASES,
    CLSID_CWMAudioAEC,
    CLSID_MMDeviceEnumerator,
    DMO_MEDIA_TYPE,
    DMO_NO_ACTIVE_RENDER_STREAM,
    DMO_OUTPUT_DATA_BUFFER,
    E_INVALIDARG,
    E_NOINTERFACE,
    FRAME_BYTES,
    FRAME_MS,
    GUID,
    IID_IAudioCaptureClient,
    IID_IAudioClient,
    IID_IAudioRenderClient,
    IID_IAudioSessionControl2,
    IID_IAudioSessionEnumerator,
    IID_IAudioSessionManager2,
    IID_IMMDevice,
    IID_IMMDeviceEnumerator,
    IID_IMMNotificationClient,
    IID_IMediaBuffer,
    IID_IMediaObject,
    IID_IPropertyStore,
    IID_ISimpleAudioVolume,
    IID_IUnknown,
    KBDLLHOOKSTRUCT,
    KEEPALIVE_MS,
    KSDATAFORMAT_SUBTYPE_IEEE_FLOAT,
    KSDATAFORMAT_SUBTYPE_PCM,
    LASTINPUTINFO,
    LLKHF_INJECTED,
    LLMHF_INJECTED,
    MFPKEY_WMAAECMA_DEVICE_INDEXES,
    MFPKEY_WMAAECMA_DMO_SOURCE_MODE,
    MFPKEY_WMAAECMA_FEATR_NS,
    MFPKEY_WMAAECMA_FEATURE_MODE,
    MFPKEY_WMAAECMA_SYSTEM_MODE,
    MSLLHOOKSTRUCT,
    PKEY_Device_FriendlyName,
    POINT,
    PROPERTYKEY,
    PROPVARIANT,
    SINGLE_CHANNEL_AEC,
    STOP_WORDS,
    VARIANT_FALSE,
    VARIANT_TRUE,
    VK_ESCAPE,
    VK_F12,
    VT_BOOL,
    VT_I4,
    VTABLE_AUDIOCAPTURE_GET_BUFFER,
    VTABLE_AUDIOCAPTURE_GET_NEXT_PACKET_SIZE,
    VTABLE_AUDIOCAPTURE_RELEASE_BUFFER,
    VTABLE_AUDIOCLIENT_GET_BUFFER_SIZE,
    VTABLE_AUDIOCLIENT_GET_CURRENT_PADDING,
    VTABLE_AUDIOCLIENT_GET_MIX_FORMAT,
    VTABLE_AUDIOCLIENT_GET_SERVICE,
    VTABLE_AUDIOCLIENT_INITIALIZE,
    VTABLE_AUDIOCLIENT_START,
    VTABLE_AUDIOCLIENT_STOP,
    VTABLE_AUDIORENDER_GET_BUFFER,
    VTABLE_AUDIORENDER_RELEASE_BUFFER,
    VTABLE_AUDIOSESSIONCTL2_GET_PROCESS_ID,
    VTABLE_AUDIOSESSIONENUM_GET_COUNT,
    VTABLE_AUDIOSESSIONENUM_GET_SESSION,
    VTABLE_AUDIOSESSIONMGR2_GET_SESSION_ENUMERATOR,
    VTABLE_MEDIABUFFER_GET_BUFFER_AND_LENGTH,
    VTABLE_MEDIABUFFER_GET_MAX_LENGTH,
    VTABLE_MEDIABUFFER_SET_LENGTH,
    VTABLE_MEDIAOBJECT_ALLOCATE_STREAMING_RESOURCES,
    VTABLE_MEDIAOBJECT_FREE_STREAMING_RESOURCES,
    VTABLE_MEDIAOBJECT_PROCESS_OUTPUT,
    VTABLE_MEDIAOBJECT_SET_OUTPUT_TYPE,
    VTABLE_MMDEV_ENUM_AUDIO_ENDPOINTS,
    VTABLE_MMDEV_GET_DEFAULT_AUDIO_ENDPOINT,
    VTABLE_MMDEV_REGISTER_ENDPOINT_NOTIFICATION,
    VTABLE_MMDEV_UNREGISTER_ENDPOINT_NOTIFICATION,
    VTABLE_MMDEVICE_ACTIVATE,
    VTABLE_MMDEVICE_GET_ID,
    VTABLE_MMDEVICE_OPEN_PROPERTY_STORE,
    VTABLE_MMNOTIFY_ON_DEFAULT_DEVICE_CHANGED,
    VTABLE_MMNOTIFY_ON_DEVICE_REMOVED,
    VTABLE_MMNOTIFY_ON_PROPERTY_VALUE_CHANGED,
    VTABLE_PROPSTORE_GET_VALUE,
    VTABLE_PROPSTORE_SET_VALUE,
    VTABLE_SIMPLEAUDIOVOL_GET_MASTER_VOLUME,
    VTABLE_SIMPLEAUDIOVOL_GET_MUTE,
    VTABLE_SIMPLEAUDIOVOL_SET_MASTER_VOLUME,
    VTABLE_SIMPLEAUDIOVOL_SET_MUTE,
    VTABLE_UNKNOWN_ADDREF,
    VTABLE_UNKNOWN_QUERYINTERFACE,
    VTABLE_UNKNOWN_RELEASE,
    WAVE_FORMAT_EXTENSIBLE,
    WAVE_FORMAT_IEEE_FLOAT,
    WAVE_FORMAT_PCM,
    WAVEFORMATEX,
    WAVEFORMATEXTENSIBLE,
    WH_KEYBOARD_LL,
    WH_MOUSE_LL,
    WM_KEYDOWN,
    WM_KEYUP,
    WM_LBUTTONDOWN,
    WM_MBUTTONDOWN,
    WM_MOUSEMOVE,
    WM_MOUSEWHEEL,
    WM_RBUTTONDOWN,
    WM_SYSKEYDOWN,
    WM_SYSKEYUP,
    AudioBackendError,
    AudioCategory_Communications,
    AudioSessionHandle,
    BackchannelFilter,
    BargeInAction,
    FullDuplexAudioEngine,
    OpticalJitterFilter,
    PhysicalTakeoverHook,
    PreRollRingBuffer,
    ProcessVolumeDucker,
    _com_vtable_fn,
    _ComMediaBuffer,
    _ComNotificationClient,
    _pcm_convert_to_16k_mono_s16,
    _resolve_endpoint_index,
    _WindowsAecCapture,
    _WindowsAudioSessionScope,
    _WindowsWasapiSilentKeepalive,
    compute_idle_ms,
    configure_aec_dmo_properties,
    eCapture,
    enumerate_audio_devices,
    eRender,
    idle_ms_since_last_input,
    is_waveformat_ieee_float,
    make_pcm16_waveformat,
    make_propvariant_bool,
    make_propvariant_i4,
    pack_aec_device_indexes,
    pcm16_rms,
    scale_pcm16_volume,
    should_yield_to_human,
)
from simmy.win_wic import S_OK

REPO_ROOT = Path(__file__).resolve().parent.parent


def _wait_until(predicate: Any, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


# ===========================================================================
# 1. Cross-Platform WinSDK COM ABI, Structs, GUIDs & Vtable Slot Tests
# ===========================================================================


def test_audio_and_hook_constants():
    assert AEC_SAMPLE_RATE == 16_000
    assert AEC_CHANNELS == 1
    assert AEC_BITS_PER_SAMPLE == 16
    assert FRAME_MS == 20
    assert FRAME_BYTES == 640
    assert KEEPALIVE_MS == 40
    assert AUDCLNT_BUFFERFLAGS_SILENT == 0x2
    assert AUDCLNT_SHAREMODE_SHARED == 0
    assert AUDCLNT_STREAMFLAGS_LOOPBACK == 0x00020000
    assert AudioCategory_Communications == 3
    assert DMO_NO_ACTIVE_RENDER_STREAM == -2016673782
    assert (DMO_NO_ACTIVE_RENDER_STREAM & 0xFFFFFFFF) == 0x87CC000A
    assert VT_I4 == 3
    assert VT_BOOL == 11
    assert VARIANT_TRUE == -1
    assert VARIANT_FALSE == 0
    assert WH_KEYBOARD_LL == 13
    assert WH_MOUSE_LL == 14
    assert WM_MOUSEMOVE == 0x0200
    assert WM_LBUTTONDOWN == 0x0201
    assert WM_RBUTTONDOWN == 0x0204
    assert WM_MBUTTONDOWN == 0x0207
    assert WM_MOUSEWHEEL == 0x020A
    assert WM_KEYDOWN == 0x0100
    assert WM_SYSKEYDOWN == 0x0104
    assert VK_ESCAPE == 0x1B
    assert VK_F12 == 0x7B
    assert LLMHF_INJECTED == 0x01
    assert LLKHF_INJECTED == 0x10
    assert OUR_TAG == 0x05C7D1FE


def test_winsdk_struct_sizes_and_alignment():
    assert ctypes.sizeof(GUID) == 16
    assert ctypes.sizeof(PROPERTYKEY) == 20
    assert ctypes.sizeof(WAVEFORMATEX) == 18
    assert ctypes.sizeof(WAVEFORMATEXTENSIBLE) == 40
    assert WAVEFORMATEXTENSIBLE.Format.offset == 0
    assert WAVEFORMATEXTENSIBLE.wValidBitsPerSample.offset == 18
    assert WAVEFORMATEXTENSIBLE.dwChannelMask.offset == 20
    assert WAVEFORMATEXTENSIBLE.SubFormat.offset == 24
    assert ctypes.sizeof(LASTINPUTINFO) == 8
    assert ctypes.sizeof(POINT) == 8

    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(PROPVARIANT) == 24
        assert PROPVARIANT.val.offset == 8
        assert ctypes.sizeof(MSLLHOOKSTRUCT) == 32
        assert MSLLHOOKSTRUCT.dwExtraInfo.offset == 24
        assert ctypes.sizeof(KBDLLHOOKSTRUCT) == 24
        assert KBDLLHOOKSTRUCT.dwExtraInfo.offset == 16
        assert ctypes.sizeof(DMO_OUTPUT_DATA_BUFFER) == 32
        assert ctypes.sizeof(DMO_MEDIA_TYPE) == 88
    else:
        assert ctypes.sizeof(PROPVARIANT) == 16


def test_propvariant_and_waveformat_helpers():
    pv_true = make_propvariant_bool(True)
    assert pv_true.vt == VT_BOOL
    assert pv_true.val.boolVal == -1  # VARIANT_TRUE MUST be -1, NEVER 1

    pv_false = make_propvariant_bool(False)
    assert pv_false.vt == VT_BOOL
    assert pv_false.val.boolVal == 0

    pv_mode = make_propvariant_i4(SINGLE_CHANNEL_AEC)
    assert pv_mode.vt == VT_I4
    assert pv_mode.val.lVal == 0

    pv_neg = make_propvariant_i4(-12345)
    assert pv_neg.vt == VT_I4
    assert pv_neg.val.lVal == -12345

    wfx = make_pcm16_waveformat()
    assert wfx.wFormatTag == 1
    assert wfx.nChannels == 1
    assert wfx.nSamplesPerSec == 16_000
    assert wfx.wBitsPerSample == 16
    assert wfx.nBlockAlign == 2
    assert wfx.nAvgBytesPerSec == 32_000
    assert wfx.cbSize == 0


def test_winsdk_guids_propertykeys_and_vtable_slots():
    expected_guids = [
        (CLSID_CWMAudioAEC, "{745057c7-f353-4f2d-a7ee-58434477730e}"),
        (IID_IMediaObject, "{d8ad0f58-5494-4102-97c5-ec798e59bcf4}"),
        (IID_IPropertyStore, "{886d8eeb-8cf2-4446-8d02-cdba1dbdcf99}"),
        (CLSID_MMDeviceEnumerator, "{bcde0395-e52f-467c-8e3d-c4579291692e}"),
        (IID_IMMDeviceEnumerator, "{a95664d2-9614-4f35-a746-de8db63617e6}"),
        (IID_IMMDevice, "{d666063f-1587-4e43-81f1-b948e807363f}"),
        (IID_IMMNotificationClient, "{7991eec9-7e89-4d85-8390-6c703cec60c0}"),
        (IID_IAudioClient, "{1cb9ad4c-dbfa-4c32-b178-c2f568a703b2}"),
        (IID_IAudioRenderClient, "{f294acfc-3146-4483-a7bf-addca7c260e2}"),
        (IID_IAudioCaptureClient, "{c8adbd64-e71e-48a0-a4de-185c395cd317}"),
        (IID_IAudioSessionManager2, "{77aa99a0-1bd6-484f-8bc7-2c654c9a9b6f}"),
        (IID_IAudioSessionEnumerator, "{e2f5bb11-0570-40ca-acdd-3aa01277dee8}"),
        (IID_IAudioSessionControl2, "{bfb7ff88-7239-4fc9-8fa2-07c950be9c6d}"),
        (IID_ISimpleAudioVolume, "{87ce5498-68d6-44e5-9215-6da47ef883d8}"),
    ]
    for guid_obj, text in expected_guids:
        assert guid_obj.to_bytes() == GUID.from_string(text).to_bytes()

    # Exact wmcodecdsp.h & devpkey PROPERTYKEYs
    aec_fmt = GUID.from_string("{6f52c567-0360-4bd2-9617-ccbf1421c939}").to_bytes()
    assert MFPKEY_WMAAECMA_SYSTEM_MODE.fmtid.to_bytes() == aec_fmt
    assert MFPKEY_WMAAECMA_SYSTEM_MODE.pid == 2
    assert MFPKEY_WMAAECMA_DMO_SOURCE_MODE.fmtid.to_bytes() == aec_fmt
    assert MFPKEY_WMAAECMA_DMO_SOURCE_MODE.pid == 3
    assert MFPKEY_WMAAECMA_DEVICE_INDEXES.fmtid.to_bytes() == aec_fmt
    assert MFPKEY_WMAAECMA_DEVICE_INDEXES.pid == 4
    assert MFPKEY_WMAAECMA_FEATURE_MODE.fmtid.to_bytes() == aec_fmt
    assert MFPKEY_WMAAECMA_FEATURE_MODE.pid == 5
    assert MFPKEY_WMAAECMA_FEATR_NS.fmtid.to_bytes() == aec_fmt
    assert MFPKEY_WMAAECMA_FEATR_NS.pid == 8
    assert (
        PKEY_Device_FriendlyName.fmtid.to_bytes()
        == GUID.from_string("{a45c254e-df1c-4efd-8020-67d146a850e0}").to_bytes()
    )
    assert PKEY_Device_FriendlyName.pid == 14

    # Exact WinSDK 0-based COM vtable slot indices
    assert (VTABLE_UNKNOWN_QUERYINTERFACE, VTABLE_UNKNOWN_ADDREF, VTABLE_UNKNOWN_RELEASE) == (0, 1, 2)
    assert VTABLE_MMDEV_ENUM_AUDIO_ENDPOINTS == 3
    assert VTABLE_MMDEV_GET_DEFAULT_AUDIO_ENDPOINT == 4
    assert VTABLE_MMDEV_REGISTER_ENDPOINT_NOTIFICATION == 6
    assert VTABLE_MMDEV_UNREGISTER_ENDPOINT_NOTIFICATION == 7
    assert VTABLE_MMDEVICE_ACTIVATE == 3
    assert VTABLE_MMDEVICE_OPEN_PROPERTY_STORE == 4
    assert VTABLE_MMDEVICE_GET_ID == 5
    assert VTABLE_AUDIOCLIENT_INITIALIZE == 3
    assert VTABLE_AUDIOCLIENT_GET_BUFFER_SIZE == 4
    assert VTABLE_AUDIOCLIENT_GET_CURRENT_PADDING == 6
    assert VTABLE_AUDIOCLIENT_GET_MIX_FORMAT == 8
    assert VTABLE_AUDIOCLIENT_START == 10
    assert VTABLE_AUDIOCLIENT_STOP == 11
    assert VTABLE_AUDIOCLIENT_GET_SERVICE == 14
    assert VTABLE_AUDIORENDER_GET_BUFFER == 3
    assert VTABLE_AUDIORENDER_RELEASE_BUFFER == 4
    assert VTABLE_AUDIOCAPTURE_GET_BUFFER == 3
    assert VTABLE_AUDIOCAPTURE_RELEASE_BUFFER == 4
    assert VTABLE_AUDIOCAPTURE_GET_NEXT_PACKET_SIZE == 5
    assert VTABLE_AUDIOSESSIONMGR2_GET_SESSION_ENUMERATOR == 5
    assert VTABLE_AUDIOSESSIONENUM_GET_COUNT == 3
    assert VTABLE_AUDIOSESSIONENUM_GET_SESSION == 4
    assert VTABLE_AUDIOSESSIONCTL2_GET_PROCESS_ID == 14
    assert VTABLE_SIMPLEAUDIOVOL_SET_MASTER_VOLUME == 3
    assert VTABLE_SIMPLEAUDIOVOL_GET_MASTER_VOLUME == 4
    assert VTABLE_SIMPLEAUDIOVOL_SET_MUTE == 5
    assert VTABLE_SIMPLEAUDIOVOL_GET_MUTE == 6
    assert VTABLE_MEDIAOBJECT_SET_OUTPUT_TYPE == 9
    assert VTABLE_MEDIAOBJECT_ALLOCATE_STREAMING_RESOURCES == 18
    assert VTABLE_MEDIAOBJECT_FREE_STREAMING_RESOURCES == 19
    assert VTABLE_MEDIAOBJECT_PROCESS_OUTPUT == 22
    assert VTABLE_PROPSTORE_GET_VALUE == 5
    assert VTABLE_PROPSTORE_SET_VALUE == 6


def test_com_media_buffer_vtable_dispatch_on_any_platform():
    mb = _ComMediaBuffer(max_bytes=1280)

    # QueryInterface for IMediaBuffer -> S_OK; unknown GUID -> E_NOINTERFACE
    qi = _com_vtable_fn(
        mb.ptr,
        VTABLE_UNKNOWN_QUERYINTERFACE,
        ctypes.c_int32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    )
    out = ctypes.c_void_p()
    assert qi(mb.ptr, ctypes.byref(IID_IMediaBuffer), ctypes.byref(out)) == S_OK
    assert out.value == mb.ptr
    assert qi(mb.ptr, ctypes.byref(IID_IUnknown), ctypes.byref(out)) == S_OK
    assert qi(mb.ptr, ctypes.byref(IID_IAudioClient), ctypes.byref(out)) == E_NOINTERFACE

    # GetMaxLength & SetLength
    get_max = _com_vtable_fn(mb.ptr, VTABLE_MEDIABUFFER_GET_MAX_LENGTH, ctypes.c_int32, ctypes.POINTER(ctypes.c_uint32))
    max_len = ctypes.c_uint32(0)
    assert get_max(mb.ptr, ctypes.byref(max_len)) == S_OK
    assert max_len.value == 1280

    set_len = _com_vtable_fn(mb.ptr, VTABLE_MEDIABUFFER_SET_LENGTH, ctypes.c_int32, ctypes.c_uint32)
    assert set_len(mb.ptr, 9999) == E_INVALIDARG
    assert set_len(mb.ptr, 640) == S_OK

    # GetBufferAndLength & payload write/read round-trip
    get_buf = _com_vtable_fn(
        mb.ptr,
        VTABLE_MEDIABUFFER_GET_BUFFER_AND_LENGTH,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_uint32),
    )
    buf_ptr = ctypes.c_void_p()
    cur_len = ctypes.c_uint32(0)
    assert get_buf(mb.ptr, ctypes.byref(buf_ptr), ctypes.byref(cur_len)) == S_OK
    assert cur_len.value == 640
    payload = b"\x01\x02" * 320
    ctypes.memmove(buf_ptr.value, payload, len(payload))
    assert mb.read_bytes() == payload
    mb.reset()
    assert mb.read_bytes() == b""


def test_com_notification_client_is_signal_only():
    ev = threading.Event()
    client = _ComNotificationClient(ev)

    qi = _com_vtable_fn(
        client.ptr,
        VTABLE_UNKNOWN_QUERYINTERFACE,
        ctypes.c_int32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    )
    out = ctypes.c_void_p()
    assert qi(client.ptr, ctypes.byref(IID_IMMNotificationClient), ctypes.byref(out)) == S_OK
    assert out.value == client.ptr
    assert not ev.is_set()

    on_default = _com_vtable_fn(
        client.ptr,
        VTABLE_MMNOTIFY_ON_DEFAULT_DEVICE_CHANGED,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_void_p,
    )
    assert on_default(client.ptr, 1, 0, None) == S_OK
    assert ev.is_set()
    assert client.notifications_received == 1

    ev.clear()
    on_removed = _com_vtable_fn(client.ptr, VTABLE_MMNOTIFY_ON_DEVICE_REMOVED, ctypes.c_int32, ctypes.c_void_p)
    assert on_removed(client.ptr, None) == S_OK
    assert ev.is_set()

    # Property value ticks should not trigger unnecessary device restarts
    ev.clear()
    prop_arg = ctypes.c_void_p if ctypes.sizeof(ctypes.c_void_p) == 8 else PROPERTYKEY
    on_prop = _com_vtable_fn(
        client.ptr, VTABLE_MMNOTIFY_ON_PROPERTY_VALUE_CHANGED, ctypes.c_int32, ctypes.c_void_p, prop_arg
    )
    arg_val: Any = (
        ctypes.byref(PKEY_Device_FriendlyName) if ctypes.sizeof(ctypes.c_void_p) == 8 else PKEY_Device_FriendlyName
    )
    assert on_prop(client.ptr, None, arg_val) == S_OK
    assert not ev.is_set()


def test_configure_aec_dmo_properties_order_and_error():
    calls: list[tuple[int, int, int]] = []

    def _set_prop(key: PROPERTYKEY, pv: PROPVARIANT) -> int:
        val = pv.val.boolVal if pv.vt == VT_BOOL else pv.val.lVal
        calls.append((key.pid, pv.vt, val))
        return S_OK

    configure_aec_dmo_properties(_set_prop)
    assert calls[:2] == [
        (MFPKEY_WMAAECMA_SYSTEM_MODE.pid, VT_I4, 0),
        (MFPKEY_WMAAECMA_DMO_SOURCE_MODE.pid, VT_BOOL, -1),
    ]
    assert calls[2:] == [
        (MFPKEY_WMAAECMA_FEATURE_MODE.pid, VT_BOOL, -1),
        (MFPKEY_WMAAECMA_FEATR_NS.pid, VT_I4, 1),
    ]

    with pytest.raises(AudioBackendError):
        configure_aec_dmo_properties(lambda _k, _v: DMO_NO_ACTIVE_RENDER_STREAM)


def test_aec_device_indexes_bit_packing_endpoint_resolution_and_wiring(monkeypatch: pytest.MonkeyPatch):
    # Official WinSDK wmcodecdsp.h / Microsoft Learn packing:
    # upper 16 bits = speaker/render/output index, lower 16 bits = mic/capture/input index
    assert pack_aec_device_indexes(-1, -1) == -1
    assert (pack_aec_device_indexes(-1, -1) & 0xFFFFFFFF) == 0xFFFFFFFF
    assert pack_aec_device_indexes(input_index=2, output_index=1) == ((1 << 16) | 2)
    assert (pack_aec_device_indexes(input_index=3, output_index=-1) & 0xFFFFFFFF) == 0xFFFF0003
    assert pack_aec_device_indexes(input_index=-1, output_index=2) == 0x0002FFFF

    # Endpoint index resolution helper
    ids = ["{dev-0}", "{dev-1}", "{dev-2}"]
    assert _resolve_endpoint_index(eCapture, None, _device_ids=ids) == -1
    assert _resolve_endpoint_index(eCapture, "{dev-0}", _device_ids=ids) == 0
    assert _resolve_endpoint_index(eRender, "{dev-2}", _device_ids=ids) == 2
    assert _resolve_endpoint_index(eRender, "{DEV-1}", _device_ids=ids) == 1
    assert _resolve_endpoint_index(eCapture, "{missing}", _device_ids=ids) == -1

    # configure_aec_dmo_properties writes MFPKEY_WMAAECMA_DEVICE_INDEXES when either index >= 0
    calls: list[tuple[int, int, int]] = []

    def _set_prop(key: PROPERTYKEY, pv: PROPVARIANT) -> int:
        val = pv.val.boolVal if pv.vt == VT_BOOL else pv.val.lVal
        calls.append((key.pid, pv.vt, val))
        return S_OK

    configure_aec_dmo_properties(_set_prop, input_device_index=2, output_device_index=1)
    assert calls[:3] == [
        (MFPKEY_WMAAECMA_SYSTEM_MODE.pid, VT_I4, 0),
        (MFPKEY_WMAAECMA_DMO_SOURCE_MODE.pid, VT_BOOL, -1),
        (MFPKEY_WMAAECMA_DEVICE_INDEXES.pid, VT_I4, (1 << 16) | 2),
    ]

    # _WindowsAecCapture and _WindowsWasapiSilentKeepalive preserve configured device IDs
    aec = _WindowsAecCapture(input_device_id="{mic-id}", output_device_id="{spk-id}")
    assert aec._input_device_id == "{mic-id}"
    assert aec._output_device_id == "{spk-id}"
    ka = _WindowsWasapiSilentKeepalive(device_id="{spk-id}")
    assert ka._device_id == "{spk-id}"

    # FullDuplexAudioEngine wires input_device_id / output_device_id into BOTH AEC and keepalive
    created: dict[str, Any] = {}

    class _StubKeepalive:
        def __init__(self, device_id: str | None = None) -> None:
            created["keepalive_output_id"] = device_id

        def start(self) -> None:
            pass

        def close(self) -> None:
            pass

    class _StubAec:
        def __init__(self, input_device_id: str | None = None, output_device_id: str | None = None) -> None:
            created["aec_input_id"] = input_device_id
            created["aec_output_id"] = output_device_id

        def start(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(win_audio, "IS_WIN", True)
    monkeypatch.setattr(win_audio, "_WindowsWasapiSilentKeepalive", _StubKeepalive)
    monkeypatch.setattr(win_audio, "_WindowsAecCapture", _StubAec)

    eng = FullDuplexAudioEngine(input_device_id="{mic-42}", output_device_id="{spk-99}")
    cap, keepalive, backend = eng._open_capture_stack()
    assert backend == "aec"
    assert cap is not None and keepalive is not None
    assert created == {
        "keepalive_output_id": "{spk-99}",
        "aec_input_id": "{mic-42}",
        "aec_output_id": "{spk-99}",
    }


def test_is_waveformat_ieee_float_and_24bit_pcm_conversion():
    assert KSDATAFORMAT_SUBTYPE_PCM.to_bytes() == GUID.from_string("{00000001-0000-0010-8000-00aa00389b71}").to_bytes()
    assert (
        KSDATAFORMAT_SUBTYPE_IEEE_FLOAT.to_bytes()
        == GUID.from_string("{00000003-0000-0010-8000-00aa00389b71}").to_bytes()
    )

    assert is_waveformat_ieee_float(WAVE_FORMAT_IEEE_FLOAT) is True
    assert is_waveformat_ieee_float(WAVE_FORMAT_PCM) is False
    assert is_waveformat_ieee_float(WAVE_FORMAT_EXTENSIBLE, KSDATAFORMAT_SUBTYPE_IEEE_FLOAT.to_bytes()) is True
    # Bluetooth HFP / USB integer PCM using WAVE_FORMAT_EXTENSIBLE MUST NOT be treated as float!
    assert is_waveformat_ieee_float(WAVE_FORMAT_EXTENSIBLE, KSDATAFORMAT_SUBTYPE_PCM.to_bytes()) is False
    assert is_waveformat_ieee_float(WAVE_FORMAT_EXTENSIBLE, None) is False

    # 24-bit signed integer PCM (16 kHz mono, 160 samples at +50% amplitude = +4194304)
    sample24 = (4_194_304).to_bytes(3, "little", signed=True)
    converted24 = _pcm_convert_to_16k_mono_s16(
        sample24 * 160, src_rate=16_000, src_channels=1, bits_per_sample=24, is_float=False
    )
    assert len(converted24) == 320
    assert 0.48 <= pcm16_rms(converted24) <= 0.52


def test_scale_pcm16_volume():
    assert scale_pcm16_volume(b"", 0.15) == b""
    pcm = struct.pack("<4h", 20000, -20000, 32767, -32768)

    # Unity gain (>= 0.999) returns unchanged bytes
    assert scale_pcm16_volume(pcm, 1.0) == pcm
    assert scale_pcm16_volume(pcm, 0.999) == pcm

    # Near-zero gain (<= 0.001) returns exact-length silence
    assert scale_pcm16_volume(pcm, 0.0) == b"\x00" * len(pcm)
    assert scale_pcm16_volume(pcm, 0.001) == b"\x00" * len(pcm)
    assert scale_pcm16_volume(pcm, -0.5) == b"\x00" * len(pcm)

    # 15% soft-duck scaling preserves sample signs and scales amplitude cleanly
    ducked = scale_pcm16_volume(pcm, 0.15)
    vals = struct.unpack("<4h", ducked)
    assert vals == (3000, -3000, 4915, -4915)
    assert 0.14 * pcm16_rms(pcm) <= pcm16_rms(ducked) <= 0.16 * pcm16_rms(pcm)


def test_pcm16_rms_and_resampler():
    assert pcm16_rms(b"") == 0.0
    silence = b"\x00" * FRAME_BYTES
    assert pcm16_rms(silence) == 0.0
    loud = struct.pack("<320h", *([16384] * 320))
    assert 0.49 <= pcm16_rms(loud) <= 0.51

    # 48 kHz stereo float32 -> 16 kHz mono PCM16 (480 stereo frames = 10 ms -> 160 mono frames = 320 bytes)
    stereo_f32 = struct.pack("<960f", *([0.5, 0.5] * 480))
    converted = _pcm_convert_to_16k_mono_s16(
        stereo_f32, src_rate=48_000, src_channels=2, bits_per_sample=32, is_float=True
    )
    assert len(converted) == 320
    assert 0.45 <= pcm16_rms(converted) <= 0.55


# ===========================================================================
# 2. Early-Mic Pre-Roll Ring Buffer Tests (300 ms sliding cap)
# ===========================================================================


def test_preroll_ring_buffer_sliding_300ms_and_drain():
    ring = PreRollRingBuffer(max_ms=300.0)
    assert ring.max_bytes == 9_600
    assert ring.duration_ms == 0.0

    # Push 20 frames (400 ms) of 20 ms each -> cap retains last 15 frames (frames 5..19)
    frames = [bytes([i]) * FRAME_BYTES for i in range(20)]
    for f in frames:
        ring.push(f)

    assert ring.size_bytes == 9_600
    assert ring.duration_ms == pytest.approx(300.0)
    snap = ring.snapshot()
    assert len(snap) == 9_600
    assert snap == b"".join(frames[5:])

    # snapshot() is non-destructive; drain_with() prepends pre-roll to onset and clears
    onset = b"\xff" * FRAME_BYTES
    combined = ring.drain_with(onset)
    assert combined == b"".join(frames[5:]) + onset
    assert ring.size_bytes == 0
    assert ring.duration_ms == 0.0

    # Oversized single push keeps only tail 9,600 bytes
    ring.push(b"\xaa" * 5000 + b"\xbb" * 9_600)
    assert ring.size_bytes == 9_600
    assert ring.snapshot() == b"\xbb" * 9_600

    ring.clear()
    assert ring.size_bytes == 0


# ===========================================================================
# 3. Soft TTS Ducking & Backchannel Filter Tests
# ===========================================================================


def test_backchannel_filter_vad_3_frame_soft_duck():
    bf = BackchannelFilter(vad_rms_threshold=0.03)

    # Not speaking -> always ignore
    for _ in range(5):
        assert bf.on_vad_frame(0.2, agent_speaking=False) == BargeInAction.IGNORE

    # 2 voiced frames -> still ignore; silence resets streak
    assert bf.on_vad_frame(0.1, agent_speaking=True) == "ignore"
    assert bf.on_vad_frame(0.1, agent_speaking=True) == "ignore"
    assert bf.on_vad_frame(0.005, agent_speaking=True) == "ignore"
    assert bf.voiced_streak == 0

    # 3 consecutive voiced 20 ms frames (60 ms < 100 ms) -> soft_duck!
    assert bf.on_vad_frame(0.08, agent_speaking=True) == "ignore"
    assert bf.on_vad_frame(0.08, agent_speaking=True) == "ignore"
    assert bf.on_vad_frame(0.08, agent_speaking=True) == "soft_duck"
    assert bf.is_soft_ducked is True


@pytest.mark.parametrize("phrase", ["mm-hmm", "Okay!", "Uh-huh.", "yeah", "got it", "MHM", "cool", "alright"])
def test_backchannel_filter_short_backchannels_restore(phrase: str):
    bf = BackchannelFilter()
    assert bf.classify_utterance(phrase, duration_ms=420.0) == "backchannel_restore"


@pytest.mark.parametrize(
    ("transcript", "duration_ms", "server_interrupted"),
    [
        ("okay", 900.0, False),  # >= 900 ms -> barge_in
        ("mm-hmm", 1250.0, False),
        ("stop", 250.0, False),  # stop word -> barge_in
        ("wait", 300.0, False),
        ("hold on", 450.0, False),
        ("cancel", 350.0, False),
        ("no", 200.0, False),
        ("please stop talking", 500.0, False),
        ("mm-hmm", 300.0, True),  # server_interrupted overrides backchannel
        ("open the browser", 600.0, False),  # non-backchannel command
    ],
)
def test_backchannel_filter_barge_in_cases(transcript: str, duration_ms: float, server_interrupted: bool):
    bf = BackchannelFilter()
    assert (
        bf.classify_utterance(transcript, duration_ms=duration_ms, server_interrupted=server_interrupted) == "barge_in"
    )
    assert "mm-hmm" in BACKCHANNEL_PHRASES
    assert "stop" in STOP_WORDS


# ===========================================================================
# 4. Crash-Safe Reversible Per-PID ISimpleAudioVolume Ducking Tests
# ===========================================================================


class _MockAudioSession:
    def __init__(
        self,
        pid: int,
        create_time: int,
        volume: float,
        *,
        muted: bool = False,
        on_set_volume: Any = None,
    ) -> None:
        self.pid = pid
        self.create_time = create_time
        self.volume = volume
        self.muted = muted
        self.closed = False
        self._on_set_volume = on_set_volume

    def get_volume(self) -> float:
        return self.volume

    def set_volume(self, value: float) -> None:
        if self._on_set_volume is not None:
            self._on_set_volume(self.pid, value)
        self.volume = value

    def get_mute(self) -> bool:
        return self.muted

    def set_mute(self, flag: bool) -> None:
        self.muted = flag

    def close(self) -> None:
        self.closed = True


def test_process_volume_ducker_atomic_persist_before_duck_and_skips_own_pids(tmp_path: Path):
    state_path = tmp_path / "audio_duck_restore.json"
    my_pid = os.getpid()
    own_helper_pid = my_pid + 1000
    persisted_before_mutation: list[bool] = []

    def _check_persisted(_pid: int, _new_vol: float) -> None:
        assert state_path.is_file(), "restore JSON MUST be atomically persisted BEFORE mutating any volume!"
        data = json.loads(state_path.read_text(encoding="utf-8"))
        assert len(data) == 2
        persisted_before_mutation.append(True)

    s_zero = _MockAudioSession(0, 100, 1.0)
    s_self = _MockAudioSession(my_pid, 200, 1.0)
    s_own = _MockAudioSession(own_helper_pid, 300, 0.9)
    s_spotify = _MockAudioSession(4242, 111_000, 0.80, on_set_volume=_check_persisted)
    s_quiet = _MockAudioSession(4343, 222_000, 0.12, on_set_volume=_check_persisted)

    all_sessions = [s_zero, s_self, s_own, s_spotify, s_quiet]
    ducker = ProcessVolumeDucker(
        state_path=state_path,
        own_pids={own_helper_pid},
        session_provider=lambda: all_sessions,
    )

    count = ducker.duck(duck_ratio=0.25)
    assert count == 2
    assert persisted_before_mutation == [True, True]

    # Excluded PIDs untouched
    assert s_zero.volume == 1.0
    assert s_self.volume == 1.0
    assert s_own.volume == 0.9

    # Target apps ducked with 0.05 floor
    assert s_spotify.volume == pytest.approx(0.20)
    assert s_quiet.volume == pytest.approx(0.05)  # max(0.05, 0.12 * 0.25 = 0.03)

    # Double ducking preserves original volumes in restore JSON
    assert ducker.duck(duck_ratio=0.25) == 2
    saved = {e["pid"]: e for e in json.loads(state_path.read_text(encoding="utf-8"))}
    assert saved[4242]["orig_vol"] == pytest.approx(0.80)
    assert saved[4343]["orig_vol"] == pytest.approx(0.12)

    # Normal restore restores both and removes state file
    restored = ducker.restore()
    assert restored == 2
    assert s_spotify.volume == pytest.approx(0.80)
    assert s_quiet.volume == pytest.approx(0.12)
    assert not state_path.exists()


def test_process_volume_ducker_skips_recycled_pid_and_respects_user_override(tmp_path: Path):
    state_path = tmp_path / "audio_duck_restore.json"
    s_normal = _MockAudioSession(5001, 1_000_000, 0.80)
    s_recycled = _MockAudioSession(5002, 2_000_000, 0.60)
    s_user_edited = _MockAudioSession(5003, 3_000_000, 0.90)
    sessions = [s_normal, s_recycled, s_user_edited]

    ducker = ProcessVolumeDucker(state_path=state_path, session_provider=lambda: sessions)
    assert ducker.duck(duck_ratio=0.25) == 3
    assert s_normal.volume == pytest.approx(0.20)
    assert s_recycled.volume == pytest.approx(0.15)
    assert s_user_edited.volume == pytest.approx(0.225)

    # Simulate PID 5002 recycled by a brand-new process with a new create_time & volume
    s_recycled.create_time = 9_999_999
    s_recycled.volume = 0.15

    # Simulate user manually dragging PID 5003 volume up to 0.70 (> 0.04 delta from 0.225)
    s_user_edited.volume = 0.70

    restored = ducker.restore()
    assert restored == 1
    assert s_normal.volume == pytest.approx(0.80)  # restored!
    assert s_recycled.volume == pytest.approx(0.15)  # skipped due to create_time mismatch!
    assert s_user_edited.volume == pytest.approx(0.70)  # skipped to respect user override!
    assert not state_path.exists()


def test_process_volume_ducker_recover_from_crash(tmp_path: Path):
    state_path = tmp_path / "audio_duck_restore.json"
    # Leftover file from an unclean prior process crash
    state_path.write_text(
        json.dumps(
            [
                {"pid": 7001, "create_time": 12345, "orig_vol": 0.75, "ducked_vol": 0.1875, "was_muted": False},
                {"pid": 7002, "create_time": 67890, "orig_vol": 0.90, "ducked_vol": 0.225, "was_muted": False},
            ]
        ),
        encoding="utf-8",
    )

    s_alive = _MockAudioSession(7001, 12345, 0.19)  # within 0.04 tolerance of 0.1875
    s_reused = _MockAudioSession(7002, 99999, 0.225)  # recycled PID -> must skip!

    fresh_ducker = ProcessVolumeDucker(state_path=state_path, session_provider=lambda: [s_alive, s_reused])
    recovered = fresh_ducker.recover_from_crash()
    assert recovered == 1
    assert s_alive.volume == pytest.approx(0.75)
    assert s_reused.volume == pytest.approx(0.225)
    assert not state_path.exists()

    # Corrupt restore file is removed safely without crashing
    state_path.write_text("{corrupt-json", encoding="utf-8")
    assert fresh_ducker.recover_from_crash() == 0
    assert not state_path.exists()


def _build_mock_com_audio_session_stack(
    events: list[str],
    *,
    pid: int = 8123,
    initial_vol: float = 0.80,
    get_vol_hr: int = S_OK,
    set_vol_hr: int = S_OK,
) -> tuple[Any, list[Any], dict[str, Any]]:
    """Build real ctypes COM vtables for IMMDeviceEnumerator -> ISimpleAudioVolume (cross-platform)."""
    ft = win_audio._COM_FUNCTYPE
    keepalive_refs: list[Any] = []
    state: dict[str, Any] = {"vol": float(initial_vol), "muted": 0}

    def _make_obj(vtable_fns: list[Any]) -> int:
        vt = (ctypes.c_void_p * len(vtable_fns))(*(ctypes.cast(fn, ctypes.c_void_p) for fn in vtable_fns))
        obj = win_audio._ComObjectStruct(ctypes.addressof(vt))
        keepalive_refs.extend(vtable_fns)
        keepalive_refs.append(vt)
        keepalive_refs.append(obj)
        return ctypes.addressof(obj)

    def _noop_qi(_this: int, _riid: Any, _ppv: Any) -> int:
        return E_NOINTERFACE

    def _noop_addref(_this: int) -> int:
        return 1

    def _make_release(label: str) -> Any:
        def _rel(_this: int) -> int:
            events.append(f"{label}.Release")
            return 0

        return ft(ctypes.c_uint32, ctypes.c_void_p)(_rel)

    # 1. ISimpleAudioVolume (slots 0..6)
    def _sav_set_vol(_this: int, level: float, _ctx: Any) -> int:
        events.append("ISimpleAudioVolume.SetMasterVolume")
        if set_vol_hr != S_OK:
            return set_vol_hr
        state["vol"] = float(level)
        return S_OK

    def _sav_get_vol(_this: int, out_p: Any) -> int:
        events.append("ISimpleAudioVolume.GetMasterVolume")
        if get_vol_hr != S_OK:
            return get_vol_hr
        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_float))[0] = state["vol"]
        return S_OK

    def _sav_set_mute(_this: int, flag: int, _ctx: Any) -> int:
        state["muted"] = int(flag)
        return S_OK

    def _sav_get_mute(_this: int, out_p: Any) -> int:
        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_int32))[0] = state["muted"]
        return S_OK

    sav_ptr = _make_obj(
        [
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(_noop_qi),
            ft(ctypes.c_uint32, ctypes.c_void_p)(_noop_addref),
            _make_release("ISimpleAudioVolume"),
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_float, ctypes.c_void_p)(_sav_set_vol),
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_sav_get_vol),
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p)(_sav_set_mute),
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_sav_get_mute),
        ]
    )

    # 2. IAudioSessionControl2 (slots 0..15; 14=GetProcessId, 15=IsSystemSoundsSession)
    def _ctl2_get_pid(_this: int, out_p: Any) -> int:
        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_uint32))[0] = pid
        return S_OK

    def _ctl2_is_sys(_this: int) -> int:
        return 1  # S_FALSE -> not system sounds

    ctl2_slots: list[Any] = [
        ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(_noop_qi),
        ft(ctypes.c_uint32, ctypes.c_void_p)(_noop_addref),
        _make_release("IAudioSessionControl2"),
    ]
    for _ in range(3, 14):
        ctl2_slots.append(ft(ctypes.c_int32, ctypes.c_void_p)(lambda _t: S_OK))
    ctl2_slots.append(ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_ctl2_get_pid))
    ctl2_slots.append(ft(ctypes.c_int32, ctypes.c_void_p)(_ctl2_is_sys))
    ctl2_ptr = _make_obj(ctl2_slots)

    # 3. IAudioSessionControl (QI returns ctl2_ptr or sav_ptr)
    def _ctl_qi(_this: int, riid_p: Any, ppv_p: Any) -> int:
        riid_raw = ctypes.cast(riid_p, ctypes.POINTER(GUID)).contents.to_bytes()
        if riid_raw == IID_IAudioSessionControl2.to_bytes():
            ctypes.cast(ppv_p, ctypes.POINTER(ctypes.c_void_p))[0] = ctl2_ptr
            return S_OK
        if riid_raw == IID_ISimpleAudioVolume.to_bytes():
            ctypes.cast(ppv_p, ctypes.POINTER(ctypes.c_void_p))[0] = sav_ptr
            return S_OK
        return E_NOINTERFACE

    ctl_ptr = _make_obj(
        [
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(_ctl_qi),
            ft(ctypes.c_uint32, ctypes.c_void_p)(_noop_addref),
            _make_release("IAudioSessionControl"),
        ]
    )

    # 4. IAudioSessionEnumerator (3=GetCount, 4=GetSession)
    def _enum_get_count(_this: int, out_p: Any) -> int:
        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_int32))[0] = 1
        return S_OK

    def _enum_get_session(_this: int, _idx: int, out_p: Any) -> int:
        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_void_p))[0] = ctl_ptr
        return S_OK

    sess_enum_ptr = _make_obj(
        [
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(_noop_qi),
            ft(ctypes.c_uint32, ctypes.c_void_p)(_noop_addref),
            _make_release("IAudioSessionEnumerator"),
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_enum_get_count),
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p)(_enum_get_session),
        ]
    )

    # 5. IAudioSessionManager2 (5=GetSessionEnumerator)
    def _mgr_get_enum(_this: int, out_p: Any) -> int:
        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_void_p))[0] = sess_enum_ptr
        return S_OK

    mgr_ptr = _make_obj(
        [
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(_noop_qi),
            ft(ctypes.c_uint32, ctypes.c_void_p)(_noop_addref),
            _make_release("IAudioSessionManager2"),
            ft(ctypes.c_int32, ctypes.c_void_p)(lambda _t: S_OK),
            ft(ctypes.c_int32, ctypes.c_void_p)(lambda _t: S_OK),
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_mgr_get_enum),
        ]
    )

    # 6. IMMDevice (3=Activate)
    def _dev_activate(_this: int, _iid: Any, _clsctx: int, _params: Any, out_p: Any) -> int:
        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_void_p))[0] = mgr_ptr
        return S_OK

    dev_ptr = _make_obj(
        [
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(_noop_qi),
            ft(ctypes.c_uint32, ctypes.c_void_p)(_noop_addref),
            _make_release("IMMDevice"),
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p)(
                _dev_activate
            ),
        ]
    )

    # 7. IMMDeviceEnumerator (4=GetDefaultAudioEndpoint)
    def _mm_get_default(_this: int, _flow: int, _role: int, out_p: Any) -> int:
        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_void_p))[0] = dev_ptr
        return S_OK

    mm_ptr = _make_obj(
        [
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(_noop_qi),
            ft(ctypes.c_uint32, ctypes.c_void_p)(_noop_addref),
            _make_release("IMMDeviceEnumerator"),
            ft(ctypes.c_int32, ctypes.c_void_p)(lambda _t: S_OK),
            ft(ctypes.c_int32, ctypes.c_void_p, ctypes.c_int32, ctypes.c_int32, ctypes.c_void_p)(_mm_get_default),
        ]
    )

    class _MockOle32:
        def CoInitializeEx(self, _reserved: Any, _coinit: int) -> int:
            events.append("CoInitializeEx")
            return S_OK

        def CoUninitialize(self) -> None:
            events.append("CoUninitialize")

        def CoCreateInstance(self, _clsid: Any, _outer: Any, _ctx: int, _iid: Any, out_p: Any) -> int:
            events.append("CoCreateInstance")
            out_p._obj.value = mm_ptr
            return S_OK

    return _MockOle32(), keepalive_refs, state


def test_windows_audio_session_scope_com_lifetime_ordering_and_hresult_checking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1. Verify GetMasterVolume, SetMasterVolume, and ISimpleAudioVolume.Release ALL happen BEFORE CoUninitialize!
    events: list[str] = []
    mock_ole32, _refs, state = _build_mock_com_audio_session_stack(events, pid=8123, initial_vol=0.80)

    with _WindowsAudioSessionScope(ole32=mock_ole32, is_win=True, create_time_provider=lambda _p: 555_000) as handles:
        assert len(handles) == 1
        assert "CoUninitialize" not in events
        assert handles[0].get_volume() == pytest.approx(0.80)
        handles[0].set_volume(0.20)
        assert state["vol"] == pytest.approx(0.20)
        assert "CoUninitialize" not in events
        assert "ISimpleAudioVolume.Release" not in events

    idx_init = events.index("CoInitializeEx")
    idx_get = events.index("ISimpleAudioVolume.GetMasterVolume")
    idx_set = events.index("ISimpleAudioVolume.SetMasterVolume")
    idx_rel = events.index("ISimpleAudioVolume.Release")
    idx_uninit = events.index("CoUninitialize")
    assert idx_init < idx_get < idx_set < idx_rel < idx_uninit

    # 2. Verify non-zero HRESULT raises OSError on get_volume() / set_volume() and NEVER persists orig_vol=0.0!
    err_events: list[str] = []
    err_ole32, _err_refs, _err_state = _build_mock_com_audio_session_stack(
        err_events,
        pid=8124,
        initial_vol=0.75,
        get_vol_hr=AUDCLNT_E_DEVICE_INVALIDATED,
        set_vol_hr=AUDCLNT_E_DEVICE_INVALIDATED,
    )
    with _WindowsAudioSessionScope(ole32=err_ole32, is_win=True, create_time_provider=lambda _p: 666_000) as handles:
        assert len(handles) == 1
        with pytest.raises(OSError, match="GetMasterVolume failed: 0x88890004"):
            handles[0].get_volume()
        with pytest.raises(OSError, match="SetMasterVolume failed: 0x88890004"):
            handles[0].set_volume(0.25)

    assert err_events.index("ISimpleAudioVolume.Release") < err_events.index("CoUninitialize")

    # End-to-end ProcessVolumeDucker.duck() using failing COM scope MUST NOT write orig_vol=0.0!
    monkeypatch.setattr(win_audio, "_get_ole32", lambda: err_ole32)
    monkeypatch.setattr(win_audio, "IS_WIN", True)
    state_path = tmp_path / "audio_duck_restore.json"
    ducker = ProcessVolumeDucker(state_path=state_path, process_create_time_provider=lambda _p: 666_000)
    assert ducker.duck(duck_ratio=0.25) == 0
    assert not state_path.exists()

    # End-to-end ProcessVolumeDucker.duck() + restore() using healthy COM scope
    ok_events: list[str] = []
    ok_ole32, _ok_refs, ok_state = _build_mock_com_audio_session_stack(ok_events, pid=8125, initial_vol=0.80)
    monkeypatch.setattr(win_audio, "_get_ole32", lambda: ok_ole32)
    ok_ducker = ProcessVolumeDucker(state_path=state_path, process_create_time_provider=lambda _p: 777_000)
    assert ok_ducker.duck(duck_ratio=0.25) == 1
    assert ok_state["vol"] == pytest.approx(0.20)
    assert ok_events.index("ISimpleAudioVolume.SetMasterVolume") < ok_events.index("ISimpleAudioVolume.Release")
    assert ok_events.index("ISimpleAudioVolume.Release") < ok_events.index("CoUninitialize")

    ok_events.clear()
    assert ok_ducker.restore() == 1
    assert ok_state["vol"] == pytest.approx(0.80)
    assert ok_events.index("ISimpleAudioVolume.SetMasterVolume") < ok_events.index("ISimpleAudioVolume.Release")
    assert ok_events.index("ISimpleAudioVolume.Release") < ok_events.index("CoUninitialize")


# ===========================================================================
# 5. FullDuplexAudioEngine (AEC + Keepalive + WASAPI Fallback + Hot-Swap)
# ===========================================================================


class _FakeKeepalive:
    def __init__(self, events: list[str]) -> None:
        self._events = events
        self.started = False
        self.pumps = 0
        self.closed = False

    def start(self) -> None:
        self.started = True
        self._events.append("keepalive.start")

    def pump(self) -> None:
        self.pumps += 1

    def close(self) -> None:
        self.closed = True
        self._events.append("keepalive.close")


class _FakeCapture:
    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        fail_on_start: Exception | None = None,
        fail_after_reads: tuple[int, Exception] | None = None,
        frame_byte: int = 0x11,
    ) -> None:
        self.name = name
        self._events = events
        self._fail_on_start = fail_on_start
        self._fail_after_reads = fail_after_reads
        self._frame = bytes([frame_byte]) * FRAME_BYTES
        self.reads = 0
        self.closed = False

    def start(self) -> None:
        self._events.append(f"{self.name}.start")
        if self._fail_on_start is not None:
            raise self._fail_on_start

    def read_frame(self) -> bytes:
        self.reads += 1
        if self._fail_after_reads is not None:
            limit, exc = self._fail_after_reads
            if self.reads >= limit:
                raise exc
        return self._frame

    def close(self) -> None:
        self.closed = True
        self._events.append(f"{self.name}.close")


class _FakeNotifier:
    def __init__(self, ev: threading.Event, events: list[str]) -> None:
        self.com_client = _ComNotificationClient(ev)
        self._events = events
        self.registered = False
        self.unregistered = False

    def register(self) -> None:
        self.registered = True
        self._events.append("notifier.register")

    def unregister(self) -> None:
        self.unregistered = True
        self._events.append("notifier.unregister")


def test_full_duplex_engine_aec_primary_with_silent_keepalive():
    events: list[str] = []
    received: list[bytes] = []
    ka_ref: list[_FakeKeepalive] = []
    notifier_ref: list[_FakeNotifier] = []

    def _make_ka() -> _FakeKeepalive:
        ka = _FakeKeepalive(events)
        ka_ref.append(ka)
        return ka

    def _make_notifier(ev: threading.Event) -> _FakeNotifier:
        n = _FakeNotifier(ev, events)
        notifier_ref.append(n)
        return n

    engine = FullDuplexAudioEngine(
        on_audio_frame=received.append,
        aec_factory=lambda: _FakeCapture("aec", events, frame_byte=0x2A),
        wasapi_capture_factory=lambda: _FakeCapture("wasapi", events, frame_byte=0x3B),
        keepalive_factory=_make_ka,
        notifier_factory=_make_notifier,
        poll_interval_s=0.005,
    )

    assert engine.start(wait_ready_s=2.0) is True
    try:
        assert engine.backend_name == "aec"
        assert engine.keepalive_active is True
        assert engine.mta_thread_id != threading.get_ident()
        assert _wait_until(lambda: len(received) >= 3 and engine.keepalive_ticks >= 2)
        assert events.index("keepalive.start") < events.index("aec.start")
        assert ka_ref[0].started is True
        assert ka_ref[0].pumps >= 2
        assert engine.pre_roll.size_bytes >= FRAME_BYTES
        assert received[0] == bytes([0x2A]) * FRAME_BYTES
    finally:
        engine.stop()

    assert engine.backend_name == "stopped"
    assert engine.keepalive_active is False
    assert ka_ref[0].closed is True
    assert notifier_ref[0].registered is True
    assert notifier_ref[0].unregistered is True


def test_full_duplex_engine_automatic_fallback_on_aec_init_failure():
    events: list[str] = []
    received: list[bytes] = []

    def _failing_aec() -> _FakeCapture:
        return _FakeCapture(
            "aec",
            events,
            fail_on_start=AudioBackendError("aec", "no_active_render_stream", hresult=DMO_NO_ACTIVE_RENDER_STREAM),
        )

    engine = FullDuplexAudioEngine(
        on_audio_frame=received.append,
        aec_factory=_failing_aec,
        wasapi_capture_factory=lambda: _FakeCapture("wasapi", events, frame_byte=0x55),
        keepalive_factory=lambda: _FakeKeepalive(events),
        poll_interval_s=0.005,
    )

    with engine:
        assert engine.backend_name == "wasapi_shared"
        assert engine.fallback_count >= 1
        assert engine.keepalive_active is False
        assert _wait_until(lambda: len(received) >= 2)
        assert received[0] == bytes([0x55]) * FRAME_BYTES
        assert "keepalive.close" in events


def test_full_duplex_engine_runtime_aec_0x87cc000a_failover():
    events: list[str] = []
    received: list[bytes] = []

    engine = FullDuplexAudioEngine(
        on_audio_frame=received.append,
        aec_factory=lambda: _FakeCapture(
            "aec",
            events,
            fail_after_reads=(
                2,
                AudioBackendError("aec", "no_active_render_stream", hresult=DMO_NO_ACTIVE_RENDER_STREAM),
            ),
            frame_byte=0x11,
        ),
        wasapi_capture_factory=lambda: _FakeCapture("wasapi", events, frame_byte=0x77),
        keepalive_factory=lambda: _FakeKeepalive(events),
        poll_interval_s=0.005,
    )

    with engine:
        assert _wait_until(lambda: engine.backend_name == "wasapi_shared" and any(f[0] == 0x77 for f in received))
        assert engine.fallback_count >= 1
        assert engine.keepalive_active is False


def test_full_duplex_engine_immnotificationclient_hotswap_and_unregister():
    events: list[str] = []
    notifiers: list[_FakeNotifier] = []
    aec_instances: list[_FakeCapture] = []

    def _make_aec() -> _FakeCapture:
        cap = _FakeCapture(f"aec{len(aec_instances)}", events, frame_byte=0x10 + len(aec_instances))
        aec_instances.append(cap)
        return cap

    def _make_notifier(ev: threading.Event) -> _FakeNotifier:
        n = _FakeNotifier(ev, events)
        notifiers.append(n)
        return n

    engine = FullDuplexAudioEngine(
        aec_factory=_make_aec,
        wasapi_capture_factory=lambda: _FakeCapture("wasapi", events),
        keepalive_factory=lambda: _FakeKeepalive(events),
        notifier_factory=_make_notifier,
        poll_interval_s=0.005,
    )

    with engine:
        assert engine.backend_name == "aec"
        assert len(aec_instances) == 1

        # Trigger real COM IMMNotificationClient::OnDefaultDeviceChanged vtable callback
        com_ptr = notifiers[0].com_client.ptr
        on_default = _com_vtable_fn(
            com_ptr,
            VTABLE_MMNOTIFY_ON_DEFAULT_DEVICE_CHANGED,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_void_p,
        )
        assert on_default(com_ptr, 0, 0, None) == S_OK

        assert _wait_until(lambda: engine.hot_swap_count >= 1 and len(aec_instances) >= 2)
        assert aec_instances[0].closed is True
        assert engine.backend_name == "aec"

    assert notifiers[0].unregistered is True
    assert aec_instances[-1].closed is True


def test_enumerate_audio_devices():
    # Offline safe default on non-Windows
    if not win_audio.IS_WIN:
        assert enumerate_audio_devices() == {"inputs": [], "outputs": []}

    mocked = enumerate_audio_devices(
        _provider=lambda: {
            "inputs": [{"id": "mic-1", "name": "USB Microphone", "default": "true"}],
            "outputs": [{"id": "spk-1", "name": "Headphones", "default": "true"}],
        }
    )
    assert mocked["inputs"][0]["name"] == "USB Microphone"
    assert mocked["outputs"][0]["id"] == "spk-1"


# ===========================================================================
# 6. Wrap-Safe 32-bit Idle Yield & Active-Only Physical Takeover Hook Tests
# ===========================================================================


def test_compute_idle_ms_32bit_rollover_and_yield(monkeypatch: pytest.MonkeyPatch):
    assert compute_idle_ms(1250, 1000) == 250
    assert compute_idle_ms(0x00000010, 0xFFFFFFFF) == 17  # 49.7-day rollover wrap!
    assert compute_idle_ms(0x00000100, 0xFFFFFF00) == 512
    assert compute_idle_ms(0xFFFFFFFF, 0xFFFFFFFF) == 0

    if not win_audio.IS_WIN:
        assert idle_ms_since_last_input() == 10_000
        assert should_yield_to_human(250) is False

    monkeypatch.setattr(win_audio, "idle_ms_since_last_input", lambda: 120)
    assert should_yield_to_human(250) is True
    monkeypatch.setattr(win_audio, "idle_ms_since_last_input", lambda: 300)
    assert should_yield_to_human(250) is False


def test_optical_jitter_filter_deadband():
    flt = OpticalJitterFilter(min_distance_px=12.0, min_duration_ms=80.0)

    # +/-8 px optical sensor jitter over 500 ms -> ALWAYS ignored!
    jitter_samples = [
        (500, 500, 0.0),
        (508, 500, 40.0),
        (492, 500, 80.0),
        (508, 504, 140.0),
        (495, 496, 220.0),
        (507, 503, 300.0),
        (494, 498, 420.0),
        (508, 500, 500.0),
    ]
    for x, y, t in jitter_samples:
        assert flt.feed(x, y, t) is False

    # Instantaneous single-tick spike >= 12 px but < 80 ms -> ignored!
    flt.reset()
    assert flt.feed(100, 100, 0.0) is False
    assert flt.feed(140, 100, 25.0) is False  # 40 px in 25 ms < 80 ms -> False
    assert flt.feed(100, 100, 90.0) is False  # returned to anchor -> dist 0 -> False

    # Idle gap > 250 ms resets anchor
    flt.reset()
    assert flt.feed(100, 100, 0.0) is False
    assert flt.feed(150, 100, 400.0) is False  # gap 400 ms > 250 ms resets anchor

    # Deliberate human move >= 12 px sustained >= 80 ms -> triggers!
    flt.reset()
    assert flt.feed(200, 200, 0.0) is False
    assert flt.feed(206, 200, 40.0) is False
    assert flt.feed(212, 200, 80.0) is True


def test_physical_takeover_hook_active_only_and_event_filtering():
    takeovers: list[str] = []
    kills: list[str] = []

    hook = PhysicalTakeoverHook(
        on_takeover=takeovers.append,
        on_kill=kills.append,
        install_win32_hooks=False,
    )

    # Inactive by default -> zero events processed (zero idle lag)
    assert hook.active is False
    assert hook.process_mouse_event(WM_LBUTTONDOWN, 10, 10, 0, 0, 10.0) is None
    assert hook.process_key_event(WM_KEYDOWN, VK_F12, 0, 0, 20.0) is None
    assert takeovers == []
    assert kills == []

    # Activate hook
    assert hook.activate() is True
    assert hook.active is True

    # Ignore OUR_TAG and INJECTED flags for both mouse & keyboard
    assert hook.process_mouse_event(WM_LBUTTONDOWN, 10, 10, 0, OUR_TAG, 100.0) is None
    assert hook.process_mouse_event(WM_LBUTTONDOWN, 10, 10, LLMHF_INJECTED, 0, 110.0) is None
    assert hook.process_key_event(WM_KEYDOWN, VK_F12, 0, OUR_TAG, 120.0) is None
    assert hook.process_key_event(WM_KEYDOWN, 0x41, LLKHF_INJECTED, 0, 130.0) is None
    assert takeovers == []
    assert kills == []

    # +/-8 px optical jitter ignored; >= 12 px over >= 80 ms triggers takeover
    assert hook.process_mouse_event(WM_MOUSEMOVE, 300, 300, 0, 0, 200.0) is None
    assert hook.process_mouse_event(WM_MOUSEMOVE, 308, 300, 0, 0, 260.0) is None
    assert hook.process_mouse_event(WM_MOUSEMOVE, 292, 300, 0, 0, 310.0) is None
    assert takeovers == []
    assert hook.process_mouse_event(WM_MOUSEMOVE, 315, 300, 0, 0, 340.0) == "mouse_move"
    assert takeovers == ["mouse_move"]

    # Real clicks & scroll trigger mouse_click takeover
    for msg in (WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN, WM_MOUSEWHEEL):
        assert hook.process_mouse_event(msg, 315, 300, 0, 0, 400.0) == "mouse_click"
    assert takeovers[-4:] == ["mouse_click"] * 4

    # Real non-kill key triggers key_press takeover
    assert hook.process_key_event(WM_KEYDOWN, 0x41, 0, 0, 450.0) == "key_press"
    assert hook.process_key_event(WM_SYSKEYDOWN, 0x42, 0, 0, 460.0) == "key_press"
    assert takeovers[-2:] == ["key_press", "key_press"]

    # F12 instant kill
    assert hook.process_key_event(WM_KEYDOWN, VK_F12, 0, 0, 500.0) == "kill:f12"
    assert kills == ["f12"]

    # Slow Esc (> 650 ms) ignored!
    assert hook.process_key_event(WM_KEYDOWN, VK_ESCAPE, 0, 0, 1000.0) is None
    assert hook.process_key_event(WM_KEYUP, VK_ESCAPE, 0, 0, 1050.0) is None
    assert hook.process_key_event(WM_KEYDOWN, VK_ESCAPE, 0, 0, 1700.0) is None
    assert hook.process_key_event(WM_KEYUP, VK_ESCAPE, 0, 0, 1750.0) is None
    assert kills == ["f12"]

    # Fast distinct Esc x2 (within 650 ms with key-up in between) -> instant kill!
    assert hook.process_key_event(WM_KEYDOWN, VK_ESCAPE, 0, 0, 2200.0) == "kill:escape_x2"
    assert hook.process_key_event(WM_KEYUP, VK_ESCAPE, 0, 0, 2250.0) is None
    assert kills == ["f12", "escape_x2"]

    # Deactivate cleanly
    hook.deactivate()
    assert hook.active is False
    assert hook.process_key_event(WM_KEYDOWN, VK_F12, 0, 0, 2300.0) is None
    assert kills == ["f12", "escape_x2"]

    # Context manager transitions active -> inactive
    with hook:
        assert hook.active is True
    assert hook.active is False


def test_physical_takeover_hook_ignores_held_esc_repeat_and_kills_on_distinct_double_press():
    kills: list[str] = []
    hook = PhysicalTakeoverHook(on_kill=kills.append, install_win32_hooks=False)
    hook.activate()

    # Holding Esc generates repeated WM_KEYDOWN without WM_KEYUP -> MUST NOT trigger escape_x2!
    assert hook.process_key_event(WM_KEYDOWN, VK_ESCAPE, 0, 0, 100.0) is None
    for t in (150.0, 200.0, 250.0, 300.0, 350.0):
        assert hook.process_key_event(WM_KEYDOWN, VK_ESCAPE, 0, 0, t) is None
    assert kills == []

    # Releasing Esc (WM_KEYUP) and pressing again within 650 ms -> triggers escape_x2!
    assert hook.process_key_event(WM_KEYUP, VK_ESCAPE, 0, 0, 400.0) is None
    assert hook.process_key_event(WM_KEYDOWN, VK_ESCAPE, 0, 0, 480.0) == "kill:escape_x2"
    assert kills == ["escape_x2"]

    # WM_SYSKEYUP also clears held Esc state cleanly
    assert hook.process_key_event(WM_SYSKEYUP, VK_ESCAPE, 0, 0, 520.0) is None
    assert hook.process_key_event(WM_KEYDOWN, VK_ESCAPE, 0, 0, 1000.0) is None
    assert hook.process_key_event(WM_KEYDOWN, VK_ESCAPE, 0, 0, 1100.0) is None  # held repeat ignored
    assert hook.process_key_event(WM_SYSKEYUP, VK_ESCAPE, 0, 0, 1150.0) is None
    assert hook.process_key_event(WM_KEYDOWN, VK_ESCAPE, 0, 0, 1200.0) == "kill:escape_x2"
    assert kills == ["escape_x2", "escape_x2"]
    hook.deactivate()


# ===========================================================================
# 7. CI Policy AST Guard (NO .emit() / .request() in src/simmy/win_audio.py)
# ===========================================================================


def test_no_forbidden_emit_or_request_calls_in_win_audio():
    src_path = REPO_ROOT / "src" / "simmy" / "win_audio.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    forbidden_calls: list[tuple[int, str]] = []
    forbidden_defs: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("emit", "request"):
                forbidden_calls.append((node.lineno, node.func.attr))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in ("emit", "request"):
                forbidden_defs.append((node.lineno, node.name))

    assert forbidden_calls == [], f"Forbidden .emit/.request calls found: {forbidden_calls}"
    assert forbidden_defs == [], f"Forbidden emit/request method defs found: {forbidden_defs}"
    assert isinstance(AudioSessionHandle, type)
