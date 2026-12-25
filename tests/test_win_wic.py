"""Unit and Win32 COM ABI tests for `simmy.win_wic` (zero Pillow dependency)."""

from __future__ import annotations

import ctypes
import struct
import subprocess
import sys
import time
import tracemalloc
import zlib

import pytest

import simmy.win_wic as win_wic
from simmy.win_wic import (
    CLSID_WICImagingFactory,
    GUID,
    GUID_ContainerFormatJpeg,
    GUID_ContainerFormatPng,
    GUID_WICPixelFormat1bppIndexed,
    GUID_WICPixelFormat2bppGray,
    GUID_WICPixelFormat2bppIndexed,
    GUID_WICPixelFormat4bppGray,
    GUID_WICPixelFormat4bppIndexed,
    GUID_WICPixelFormat8bppGray,
    GUID_WICPixelFormat8bppIndexed,
    GUID_WICPixelFormat16bppGray,
    GUID_WICPixelFormat24bppBGR,
    GUID_WICPixelFormat24bppRGB,
    GUID_WICPixelFormat32bppBGR,
    GUID_WICPixelFormat32bppBGRA,
    GUID_WICPixelFormat32bppCMYK,
    GUID_WICPixelFormat32bppGrayFloat,
    GUID_WICPixelFormat32bppPBGRA,
    GUID_WICPixelFormat32bppPRGBA,
    GUID_WICPixelFormat32bppRGB,
    GUID_WICPixelFormat32bppRGBA,
    GUID_WICPixelFormat48bppBGR,
    GUID_WICPixelFormat48bppRGB,
    GUID_WICPixelFormat64bppBGRA,
    GUID_WICPixelFormat64bppPRGBA,
    GUID_WICPixelFormat64bppRGBA,
    GUID_WICPixelFormat128bppRGBAFloat,
    GUID_WICPixelFormatBlackWhite,
    IID_IWICImagingFactory,
    PROPBAG2,
    RPC_E_CHANGED_MODE,
    S_FALSE,
    S_OK,
    STREAM_SEEK_END,
    VARIANT,
    VTABLE_WIC_CONVERTER_INITIALIZE,
    VTABLE_WIC_DECODER_GET_FRAME,
    VTABLE_WIC_ENCODER_COMMIT,
    VTABLE_WIC_ENCODER_CREATE_NEW_FRAME,
    VTABLE_WIC_ENCODER_INITIALIZE,
    VTABLE_WIC_FACTORY_CREATE_BITMAP_FROM_MEMORY,
    VTABLE_WIC_FACTORY_CREATE_BITMAP_SCALER,
    VTABLE_WIC_FACTORY_CREATE_DECODER_FROM_STREAM,
    VTABLE_WIC_FACTORY_CREATE_ENCODER,
    VTABLE_WIC_FACTORY_CREATE_FORMAT_CONVERTER,
    VTABLE_WIC_FRAME_ENCODE_COMMIT,
    VTABLE_WIC_FRAME_ENCODE_INITIALIZE,
    VTABLE_WIC_FRAME_ENCODE_SET_PIXEL_FORMAT,
    VTABLE_WIC_FRAME_ENCODE_SET_SIZE,
    VTABLE_WIC_FRAME_ENCODE_WRITE_PIXELS,
    VTABLE_WIC_PROPBAG2_WRITE,
    VTABLE_WIC_SCALER_INITIALIZE,
    VTABLE_WIC_SOURCE_COPY_PIXELS,
    VTABLE_WIC_SOURCE_GET_PIXEL_FORMAT,
    VTABLE_WIC_SOURCE_GET_SIZE,
    VTABLE_WIC_STREAM_SEEK,
    VTABLE_WIC_STREAM_WRITE,
    VTABLE_WIC_UNKNOWN_ADDREF,
    VTABLE_WIC_UNKNOWN_QUERYINTERFACE,
    VTABLE_WIC_UNKNOWN_RELEASE,
    RawImage,
    WICRect,
    _choose_wic_decode_target,
    _png_has_trns,
    _wic_create_factory,
    decode_image,
    decode_jpeg,
    decode_png,
    diff_bbox,
    diff_mean,
    encode_jpeg,
    encode_png,
    pixel_settle,
    probe_image,
    probe_jpeg,
    probe_png,
    wic_decode_image,
    wic_encode_jpeg,
    wic_encode_png,
    wic_resize,
)


# ===========================================================================
# RawImage construction, conversion, crop, resize, BGRA premultiplication
# ===========================================================================


def test_raw_image_constructors_and_colors():
    im = RawImage.new("RGB", (4, 3), "red")
    assert im.size == (4, 3) and im.width == 4 and im.height == 3 and im.mode == "RGB"
    assert im.getpixel((0, 0)) == (255, 0, 0)
    assert len(im.data) == 4 * 3 * 3
    assert im.tobytes() == im.data

    with im as ctx:
        assert ctx is im

    assert RawImage.new("RGB", (2, 2), "#3366cc").getpixel((1, 1)) == (0x33, 0x66, 0xCC)
    assert RawImage.new("RGBA", (2, 2), "#11223380").getpixel((0, 0)) == (0x11, 0x22, 0x33, 0x80)
    assert RawImage.new("RGBA", (2, 2), 0).getpixel((0, 0)) == (0, 0, 0, 0)
    assert RawImage.new("RGB", (2, 2), "gray").getpixel((0, 0)) == (128, 128, 128)
    assert RawImage.new("L", (2, 2), 200).getpixel((0, 0)) == 200

    rgb = RawImage.from_rgb(2, 1, bytes([10, 20, 30, 40, 50, 60]))
    assert rgb.getpixel((1, 0)) == (40, 50, 60)

    rgba = RawImage.from_rgba(1, 1, bytes([10, 20, 30, 128]))
    assert rgba.getpixel((0, 0)) == (10, 20, 30, 128)

    bgra_bytes = bytes([30, 20, 10, 200, 60, 50, 40, 100])
    as_rgba = RawImage.from_bgra(2, 1, bgra_bytes, strip_alpha=False)
    assert as_rgba.mode == "RGBA" and as_rgba.getpixel((0, 0)) == (10, 20, 30, 200)
    assert as_rgba.getpixel((1, 0)) == (40, 50, 60, 100)

    as_rgb = RawImage.from_bgra(2, 1, bgra_bytes, strip_alpha=True)
    assert as_rgb.mode == "RGB" and as_rgb.getpixel((0, 0)) == (10, 20, 30)
    assert as_rgb.getpixel((1, 0)) == (40, 50, 60)

    with pytest.raises(ValueError):
        RawImage.new("CMYK", (4, 4))
    with pytest.raises(ValueError):
        RawImage.new("RGB", (0, 4))
    with pytest.raises(IndexError):
        im.getpixel((4, 0))


def test_raw_image_convert_and_premultiplied_bgra():
    rgb = RawImage.from_rgb(2, 1, bytes([255, 0, 0, 0, 255, 0]))
    rgba = rgb.convert("RGBA")
    assert rgba.getpixel((0, 0)) == (255, 0, 0, 255)
    assert rgba.convert("RGB").tobytes() == rgb.tobytes()

    gray = rgb.convert("L")
    assert 74 <= gray.getpixel((0, 0)) <= 78  # 0.299 * 255 ~= 76
    assert 148 <= gray.getpixel((1, 0)) <= 152  # 0.587 * 255 ~= 150
    assert gray.convert("RGB").getpixel((0, 0)) == (gray.getpixel((0, 0)),) * 3
    assert gray.convert("RGBA").getpixel((0, 0))[3] == 255

    semi = RawImage.from_rgba(2, 1, bytes([200, 100, 50, 128, 255, 255, 255, 0]))
    pre = semi.to_premultiplied_bgra()
    # Pixel 0 in BGRA: B=50*128//255=25, G=100*128//255=50, R=200*128//255=100, A=128
    assert list(pre[:4]) == [(50 * 128) // 255, (100 * 128) // 255, (200 * 128) // 255, 128]
    # Pixel 1 fully transparent: all 0
    assert list(pre[4:8]) == [0, 0, 0, 0]

    opaque_bgra = rgb.to_premultiplied_bgra()
    assert list(opaque_bgra[:4]) == [0, 0, 255, 255]
    assert list(opaque_bgra[4:8]) == [0, 255, 0, 255]


def test_raw_image_crop_pil_out_of_bounds_semantics():
    im = RawImage.new("RGB", (10, 10), (10, 20, 30))
    im.putpixel((0, 0), (200, 210, 220))
    im.putpixel((9, 9), (100, 110, 120))

    # Normal interior crop
    inner = im.crop((0, 0, 5, 5))
    assert inner.size == (5, 5) and inner.getpixel((0, 0)) == (200, 210, 220)

    # Crop extending outside top-left and bottom-right preserves requested size, zero-filling outside
    padded = im.crop((-2, -3, 12, 13))
    assert padded.size == (14, 16)
    assert padded.getpixel((0, 0)) == (0, 0, 0)  # outside
    assert padded.getpixel((2, 3)) == (200, 210, 220)  # original (0, 0)
    assert padded.getpixel((11, 12)) == (100, 110, 120)  # original (9, 9)
    assert padded.getpixel((13, 15)) == (0, 0, 0)  # outside

    # Entirely outside crop returns zero-filled image of requested size
    outside = im.crop((20, 20, 25, 24))
    assert outside.size == (5, 4) and outside.getpixel((2, 2)) == (0, 0, 0)

    with pytest.raises(ValueError):
        im.crop((5, 5, 5, 10))


def test_raw_image_resize_bilinear_and_edge_cases():
    # 1x1 upscale
    one = RawImage.new("RGB", (1, 1), (42, 84, 126))
    up = one.resize((17, 9))
    assert up.size == (17, 9) and up.getpixel((8, 4)) == (42, 84, 126)

    # Downscale to 1x1
    grad = RawImage.new("RGB", (16, 16), (0, 0, 0))
    grad.fill_rect(0, 0, 7, 15, (0, 0, 0))
    grad.fill_rect(8, 0, 15, 15, (200, 100, 50))
    down1 = grad.resize((1, 1))
    assert down1.size == (1, 1)
    r, g, b = down1.getpixel((0, 0))
    assert 85 <= r <= 115 and 40 <= g <= 60 and 15 <= b <= 35

    # Arbitrary non-power-of-two resize for RGB, RGBA, and L
    for mode in ("RGB", "RGBA", "L"):
        src = RawImage.new(mode, (37, 23), (10, 20, 30, 180) if mode == "RGBA" else (10, 20, 30))
        src.fill_rect(5, 5, 20, 15, (200, 150, 100, 255) if mode == "RGBA" else (200, 150, 100))
        dst = src.resize((19, 11))
        assert dst.size == (19, 11) and dst.mode == mode


def test_raw_image_drawing_and_porter_duff_alpha():
    canvas = RawImage.new("RGBA", (80, 60), (0, 0, 0, 0))
    # Opaque base rectangle
    canvas.fill_rect(10, 10, 30, 30, (100, 0, 0, 255))
    assert canvas.getpixel((10, 10)) == (100, 0, 0, 255)
    assert canvas.getpixel((30, 30)) == (100, 0, 0, 255)
    assert canvas.getpixel((31, 30)) == (0, 0, 0, 0)

    # Porter-Duff source-over semi-transparent green over opaque red
    canvas.fill_rect(20, 20, 40, 40, (0, 200, 0, 128))
    r, g, b, a = canvas.getpixel((25, 25))
    assert a == 255 and 48 <= r <= 52 and 98 <= g <= 102 and b == 0
    # Over transparent region, straight alpha keeps source color & alpha
    assert canvas.getpixel((35, 35)) == (0, 200, 0, 128)

    # Rect outline (sharp + rounded)
    canvas.draw_rect(2, 2, 15, 15, (255, 255, 255, 255), width=2)
    assert canvas.getpixel((2, 2)) == (255, 255, 255, 255)
    canvas.draw_rect(45, 5, 75, 35, (0, 128, 255, 255), width=2, radius=6)
    assert canvas.getpixel((45, 5)) == (0, 0, 0, 0)  # corner cut by rounding
    assert canvas.getpixel((60, 5)) == (0, 128, 255, 255)  # top edge

    # Line and circle
    canvas.draw_line(0, 59, 79, 59, (255, 255, 0, 255), width=2)
    assert canvas.getpixel((40, 59)) == (255, 255, 0, 255)
    canvas.draw_circle(60, 45, 8, (255, 0, 255, 255), fill=(20, 40, 60, 255), width=2)
    assert canvas.getpixel((60, 45)) == (20, 40, 60, 255)
    assert canvas.getpixel((68, 45)) == (255, 0, 255, 255)

    # 5x7 ASCII bitmap font covers all printable ASCII 32..126
    txt_img = RawImage.new("RGB", (600, 40), "black")
    ascii_all = "".join(chr(c) for c in range(32, 127))
    w, h = txt_img.draw_text(2, 2, ascii_all, "white", scale=1)
    assert w == (len(ascii_all) * 6 - 1) and h == 7
    assert txt_img.tobytes().count(255) > 500


# ===========================================================================
# PNG Codec Roundtrips (RGB / RGBA / L + all 5 PNG filter types 0..4)
# ===========================================================================


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "L"])
def test_png_roundtrip_all_modes(mode):
    im = RawImage.new(mode, (33, 21), 0)
    for y in range(im.height):
        for x in range(im.width):
            if mode == "L":
                im.putpixel((x, y), (x * 7 + y * 11) % 256)
            elif mode == "RGB":
                im.putpixel((x, y), ((x * 7) % 256, (y * 11) % 256, (x + y * 3) % 256))
            else:
                im.putpixel((x, y), ((x * 7) % 256, (y * 11) % 256, (x ^ y) % 256, (x * 5 + 30) % 256))
    png = encode_png(im)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert probe_png(png) == (33, 21)
    assert probe_image(png) == (33, 21)
    dec = decode_png(png)
    assert dec.mode == mode and dec.size == im.size and dec.tobytes() == im.tobytes()
    assert RawImage.from_bytes(png).tobytes() == im.tobytes()


def _build_filtered_png(img: RawImage, filter_type: int) -> bytes:
    """Build a valid PNG using a specific scanline filter type (0..4)."""
    w, h = img.width, img.height
    bpp = {"L": 1, "RGB": 3, "RGBA": 4}[img.mode]
    ctype = {"L": 0, "RGB": 2, "RGBA": 6}[img.mode]
    stride = w * bpp
    src = img.tobytes()

    def paeth(a: int, b: int, c: int) -> int:
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        return a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)

    raw = bytearray()
    prev = bytes(stride)
    for y in range(h):
        row = src[y * stride : (y + 1) * stride]
        raw.append(filter_type)
        for i in range(stride):
            a = row[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if filter_type == 0:
                pred = 0
            elif filter_type == 1:
                pred = a
            elif filter_type == 2:
                pred = b
            elif filter_type == 3:
                pred = (a + b) >> 1
            else:
                pred = paeth(a, b, c)
            raw.append((row[i] - pred) & 0xFF)
        prev = row

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(payload, zlib.crc32(tag)) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, ctype, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")


@pytest.mark.parametrize("filter_type", [0, 1, 2, 3, 4])
def test_png_decode_all_five_filter_types(filter_type):
    im = RawImage.new("RGBA", (19, 13), 0)
    for y in range(im.height):
        for x in range(im.width):
            im.putpixel((x, y), ((x * 13 + y * 5) % 256, (y * 19 + 3) % 256, (x * 7 ^ y * 11) % 256, 200))
    png = _build_filtered_png(im, filter_type)
    dec = decode_png(png)
    assert dec.mode == "RGBA" and dec.size == (19, 13) and dec.tobytes() == im.tobytes()


# ===========================================================================
# JPEG Codec Roundtrips, Probing, Bomb Guard, Corrupt Rejection
# ===========================================================================


@pytest.mark.parametrize("subsampling", ["4:4:4", "4:2:0"])
def test_jpeg_roundtrip_solid_gradient_and_rectangles(subsampling):
    # Solid color
    solid = RawImage.new("RGB", (64, 48), (40, 160, 220))
    jpg = encode_jpeg(solid, quality=85, subsampling=subsampling)
    assert jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9"
    assert probe_jpeg(jpg) == (64, 48)
    dec = decode_jpeg(jpg)
    assert dec.size == (64, 48) and diff_mean(solid, dec) < 3.0

    # Gradient + UI rectangles + odd dimensions
    ui = RawImage.new("RGB", (73, 51), (0, 0, 0))
    for y in range(ui.height):
        for x in range(ui.width):
            ui.putpixel((x, y), (min(255, x * 3), min(255, y * 4), 120))
    ui.fill_rect(10, 10, 40, 30, (255, 255, 255))
    ui.draw_rect(12, 12, 38, 28, (220, 40, 40), width=2)
    jpg_ui = encode_jpeg(ui, quality=90, subsampling=subsampling)
    dec_ui = decode_image(jpg_ui)
    assert dec_ui.size == (73, 51)
    assert diff_mean(ui, dec_ui) < (4.5 if subsampling == "4:4:4" else 8.0)


def test_jpeg_quality_levels():
    im = RawImage.new("RGB", (64, 64), (0, 0, 0))
    for y in range(64):
        for x in range(64):
            im.putpixel((x, y), ((x * 4) % 256, (y * 4) % 256, ((x + y) * 3) % 256))
    low = encode_jpeg(im, quality=20)
    mid = encode_jpeg(im, quality=75)
    high = encode_jpeg(im, quality=95)
    assert len(low) < len(mid) < len(high)
    assert diff_mean(im, decode_jpeg(high)) < diff_mean(im, decode_jpeg(low))


def test_jpeg_probe_and_decode_bomb_guard_and_corruption():
    # Fabricated SOF0 claiming 5000x5000 = 25M pixels (> 16M default max_pixels)
    bomb = b"\xff\xd8" + struct.pack(">BBHBHHB", 0xFF, 0xC0, 11, 8, 5000, 5000, 1) + bytes([1, 0x11, 0]) + b"\xff\xd9"
    with pytest.raises(ValueError, match="too large"):
        probe_jpeg(bomb, max_pixels=16_000_000)
    with pytest.raises(ValueError, match="too large"):
        decode_jpeg(bomb, max_pixels=16_000_000)

    # Zero-dimension SOF0
    zero_dim = b"\xff\xd8" + struct.pack(">BBHBHHB", 0xFF, 0xC0, 11, 8, 0, 100, 1) + bytes([1, 0x11, 0]) + b"\xff\xd9"
    with pytest.raises(ValueError):
        probe_jpeg(zero_dim)

    # PNG bomb guard
    ihdr_bomb = struct.pack(">IIBBBBB", 5000, 5000, 8, 2, 0, 0, 0)
    crc = zlib.crc32(ihdr_bomb, zlib.crc32(b"IHDR")) & 0xFFFFFFFF
    png_bomb = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr_bomb + struct.pack(">I", crc)
    with pytest.raises(ValueError, match="too large"):
        probe_png(png_bomb, max_pixels=16_000_000)

    # Corrupt / truncated inputs
    for bad in (b"", b"not an image", b"\xff\xd8", b"\xff\xd8\xff\xc0\x00\x04", b"\xff\xd8\xff\xd9"):
        with pytest.raises(ValueError):
            probe_image(bad)
        with pytest.raises(ValueError):
            decode_image(bad)


def test_jpeg_decode_grayscale_and_restart_markers():
    # Construct a minimal 16x8 baseline grayscale JPEG with DRI=1 and RST0 between the two 8x8 MCUs
    from simmy.win_wic import (
        _ENC_AC_LUMA,
        _ENC_DC_LUMA,
        _STD_AC_LUMA_BITS,
        _STD_AC_LUMA_VALS,
        _STD_DC_LUMA_BITS,
        _STD_DC_LUMA_VALS,
        _JpegBitWriter,
    )

    out = bytearray(b"\xff\xd8")
    # DQT 0: all 1s
    out.extend(b"\xff\xdb\x00\x43\x00" + bytes([1] * 64))
    # SOF0: 16x8, 1 component
    out.extend(struct.pack(">BBHBHHB", 0xFF, 0xC0, 11, 8, 8, 16, 1) + bytes([1, 0x11, 0]))
    # DHT DC 0 & AC 0
    out.extend(
        struct.pack(">BBHB", 0xFF, 0xC4, 19 + len(_STD_DC_LUMA_VALS), 0x00) + _STD_DC_LUMA_BITS + _STD_DC_LUMA_VALS
    )
    out.extend(
        struct.pack(">BBHB", 0xFF, 0xC4, 19 + len(_STD_AC_LUMA_VALS), 0x10) + _STD_AC_LUMA_BITS + _STD_AC_LUMA_VALS
    )
    # DRI: restart interval = 1 MCU
    out.extend(b"\xff\xdd\x00\x04\x00\x01")
    # SOS: 1 component
    out.extend(b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00")

    # MCU 0: uniform gray ~200 -> level-shifted +72 -> DC = 72*8 = 576 (cat 10, bits 576)
    bw0 = _JpegBitWriter()
    c, ln = _ENC_DC_LUMA[10]
    bw0.write(c, ln)
    bw0.write(576, 10)
    ec, el = _ENC_AC_LUMA[0x00]
    bw0.write(ec, el)
    bw0.flush()
    out.extend(bw0.out)
    # RST0 resets DC predictor to 0
    out.extend(b"\xff\xd0")
    # MCU 1: uniform gray ~64 -> level-shifted -64 -> DC = -64*8 = -512 (cat 10, bits 1023-512=511)
    bw1 = _JpegBitWriter()
    bw1.write(c, ln)
    bw1.write(1023 - 512, 10)
    bw1.write(ec, el)
    bw1.flush()
    out.extend(bw1.out)
    out.extend(b"\xff\xd9")

    dec = decode_jpeg(bytes(out))
    assert dec.mode == "L" and dec.size == (16, 8)
    assert abs(dec.getpixel((4, 4)) - 200) <= 2
    assert abs(dec.getpixel((12, 4)) - 64) <= 2


# ===========================================================================
# diff_mean, diff_bbox, pixel_settle (static + video-tile masking + timeout)
# ===========================================================================


def test_diff_mean_and_diff_bbox():
    a = RawImage.new("RGB", (40, 30), "black")
    b = RawImage.new("RGB", (40, 30), "black")
    assert diff_mean(a, b) == 0.0
    assert diff_bbox(a, b) is None

    b.fill_rect(10, 5, 19, 14, "white")
    assert diff_bbox(a, b) == (10, 5, 20, 15)
    assert diff_mean(a, b) == pytest.approx(255.0 * (10 * 10) / (40 * 30), rel=1e-3)

    # Threshold filters minor differences
    c = RawImage.new("RGB", (40, 30), (5, 5, 5))
    assert diff_bbox(a, c, threshold=10) is None
    assert diff_bbox(a, c, threshold=2) == (0, 0, 40, 30)


def test_pixel_settle_static_and_video_tile_masking():
    # 1) Static screen settles in 2 polls (100 ms)
    now = [0.0]

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(dt: float) -> None:
        now[0] += dt

    static = RawImage.new("RGB", (160, 90), "black")
    settled, elapsed = pixel_settle(
        lambda: static, timeout_s=1.2, poll_s=0.05, stable_frames=2, clock=fake_clock, sleep=fake_sleep
    )
    assert settled is True and elapsed == pytest.approx(0.10, abs=1e-6)

    # 2) One tile continuously animating (video/blinking cursor), rest of UI static:
    #    masked after 3 consecutive ticks -> settles in ~200 ms instead of waiting 1.2 s!
    now[0] = 0.0
    tick = [0]

    def grab_with_video() -> RawImage:
        t = tick[0]
        tick[0] += 1
        frame = RawImage.new("RGB", (160, 90), (20, 20, 20))
        # Tile (0, 0) is pixels [0..9, 0..9]: alternate bright/dark every tick
        color = (240, 240, 240) if (t % 2 == 0) else (10, 10, 10)
        frame.fill_rect(0, 0, 9, 9, color)
        return frame

    settled_vid, elapsed_vid = pixel_settle(
        grab_with_video, timeout_s=1.2, poll_s=0.05, stable_frames=2, clock=fake_clock, sleep=fake_sleep
    )
    assert settled_vid is True
    assert 0.14 <= elapsed_vid <= 0.25

    # 3) Full-screen continuous change must NOT falsely settle -> times out cleanly
    now[0] = 0.0
    full_tick = [0]

    def grab_full_anim() -> RawImage:
        t = full_tick[0]
        full_tick[0] += 1
        return RawImage.new("RGB", (160, 90), "white" if (t % 2 == 0) else "black")

    settled_full, elapsed_full = pixel_settle(
        grab_full_anim, timeout_s=0.5, poll_s=0.05, stable_frames=2, clock=fake_clock, sleep=fake_sleep
    )
    assert settled_full is False and elapsed_full >= 0.5


# ===========================================================================
# Windows WIC COM ABI Structure Sizes, GUIDs, Vtable Slots & Fallback Tests
# ===========================================================================


def test_wic_com_abi_struct_sizes_guids_and_vtables():
    assert ctypes.sizeof(GUID) == 16
    assert ctypes.sizeof(WICRect) == 16
    expected_variant_size = 24 if ctypes.sizeof(ctypes.c_void_p) == 8 else 16
    assert ctypes.sizeof(VARIANT) == expected_variant_size
    assert ctypes.sizeof(PROPBAG2) >= ctypes.sizeof(GUID) + ctypes.sizeof(ctypes.c_void_p) + 12

    # Verify official Windows SDK WIC GUID bytes
    assert CLSID_WICImagingFactory.Data1 == 0xCACAF262
    assert IID_IWICImagingFactory.Data1 == 0xEC5EC8A9
    assert GUID_ContainerFormatJpeg.Data1 == 0x19E4A5AA
    assert GUID_ContainerFormatPng.Data1 == 0x1B7CFAF4
    assert GUID_WICPixelFormat8bppGray.Data4[7] == 0x08
    assert GUID_WICPixelFormat24bppBGR.Data4[7] == 0x0C
    assert GUID_WICPixelFormat24bppRGB.Data4[7] == 0x0D
    assert GUID_WICPixelFormat32bppBGRA.Data4[7] == 0x0F
    assert GUID_WICPixelFormat32bppRGBA.Data1 == 0xF5C7AD2D

    # Verify official COM vtable slot indices (wincodec.h / objidl.h / ocidl.h)
    assert (VTABLE_WIC_UNKNOWN_QUERYINTERFACE, VTABLE_WIC_UNKNOWN_ADDREF, VTABLE_WIC_UNKNOWN_RELEASE) == (0, 1, 2)
    assert VTABLE_WIC_FACTORY_CREATE_DECODER_FROM_STREAM == 4
    assert VTABLE_WIC_FACTORY_CREATE_ENCODER == 8
    assert VTABLE_WIC_FACTORY_CREATE_FORMAT_CONVERTER == 10
    assert VTABLE_WIC_FACTORY_CREATE_BITMAP_SCALER == 11
    assert VTABLE_WIC_FACTORY_CREATE_BITMAP_FROM_MEMORY == 20
    assert VTABLE_WIC_DECODER_GET_FRAME == 13
    assert (VTABLE_WIC_SOURCE_GET_SIZE, VTABLE_WIC_SOURCE_GET_PIXEL_FORMAT, VTABLE_WIC_SOURCE_COPY_PIXELS) == (3, 4, 7)
    assert VTABLE_WIC_CONVERTER_INITIALIZE == 8
    assert VTABLE_WIC_SCALER_INITIALIZE == 8
    assert (VTABLE_WIC_ENCODER_INITIALIZE, VTABLE_WIC_ENCODER_CREATE_NEW_FRAME, VTABLE_WIC_ENCODER_COMMIT) == (
        3,
        10,
        11,
    )
    assert (
        VTABLE_WIC_FRAME_ENCODE_INITIALIZE,
        VTABLE_WIC_FRAME_ENCODE_SET_SIZE,
        VTABLE_WIC_FRAME_ENCODE_SET_PIXEL_FORMAT,
        VTABLE_WIC_FRAME_ENCODE_WRITE_PIXELS,
        VTABLE_WIC_FRAME_ENCODE_COMMIT,
    ) == (3, 4, 6, 10, 12)
    assert VTABLE_WIC_PROPBAG2_WRITE == 4
    assert (VTABLE_WIC_STREAM_WRITE, VTABLE_WIC_STREAM_SEEK) == (4, 5)
    assert STREAM_SEEK_END == 2


def test_wic_public_wrappers_work_cross_platform():
    im = RawImage.new("RGB", (32, 24), (80, 120, 200))
    im.fill_rect(4, 4, 16, 16, (250, 200, 50))
    jpg = wic_encode_jpeg(im, quality=85)
    png = wic_encode_png(im)
    dec_jpg = wic_decode_image(jpg)
    dec_png = wic_decode_image(png)
    assert dec_jpg.size == (32, 24) and dec_jpg.mode == "RGB"
    assert dec_png.mode == "RGB" and dec_png.tobytes() == im.tobytes()
    resized = wic_resize(im, (16, 12))
    assert resized.size == (16, 12) and resized.mode == "RGB"

    rgba = RawImage.new("RGBA", (16, 12), (10, 20, 30, 128))
    dec_rgba = wic_decode_image(wic_encode_png(rgba))
    assert dec_rgba.mode == "RGBA" and dec_rgba.tobytes() == rgba.tobytes()

    gray = RawImage.new("L", (16, 12), 177)
    dec_gray = wic_decode_image(wic_encode_png(gray))
    assert dec_gray.mode == "L" and dec_gray.tobytes() == gray.tobytes()


# ===========================================================================
# P0-1: Circular Import Regression Test
# ===========================================================================


def test_fresh_subprocess_import_no_circular_import():
    res = subprocess.run(
        [sys.executable, "-I", "-B", "-c", "import simmy, simmy.win_host, simmy.cli"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, f"stderr: {res.stderr}"

    # Verify lazy exports from simmy.act still work cleanly
    import simmy.act as act

    assert act.OUR_TAG == 0x05C7D1FE
    assert callable(act.live_backend)
    assert callable(act.make_input_backend)
    assert isinstance(act.make_input_backend(False), act.DryRunBackend)
    with pytest.raises(AttributeError):
        _ = act.nonexistent_symbol  # type: ignore[attr-defined]


# ===========================================================================
# P0-3: WIC Decode Target Pixel Format Preservation
# ===========================================================================


def test_choose_wic_decode_target_preserves_native_pixel_mode():
    # Grayscale formats -> 8bppGray, "L", 1 Bpp (both PNG and JPEG)
    for fmt in (
        GUID_WICPixelFormat8bppGray,
        GUID_WICPixelFormat16bppGray,
        GUID_WICPixelFormat32bppGrayFloat,
        GUID_WICPixelFormat4bppGray,
        GUID_WICPixelFormat2bppGray,
        GUID_WICPixelFormatBlackWhite,
    ):
        for is_png in (True, False):
            target, mode, bpp = _choose_wic_decode_target(fmt, is_png=is_png)
            assert target.to_bytes() == GUID_WICPixelFormat8bppGray.to_bytes()
            assert (mode, bpp) == ("L", 1)

    # Explicit alpha formats -> 32bppBGRA, "RGBA", 4 Bpp
    for fmt in (
        GUID_WICPixelFormat32bppBGRA,
        GUID_WICPixelFormat32bppRGBA,
        GUID_WICPixelFormat32bppPBGRA,
        GUID_WICPixelFormat32bppPRGBA,
        GUID_WICPixelFormat64bppRGBA,
        GUID_WICPixelFormat64bppBGRA,
        GUID_WICPixelFormat64bppPRGBA,
        GUID_WICPixelFormat128bppRGBAFloat,
    ):
        for is_png in (True, False):
            target, mode, bpp = _choose_wic_decode_target(fmt, is_png=is_png)
            assert target.to_bytes() == GUID_WICPixelFormat32bppBGRA.to_bytes()
            assert (mode, bpp) == ("RGBA", 4)

    # Non-alpha color formats -> 24bppRGB, "RGB", 3 Bpp (even for PNG!)
    for fmt in (
        GUID_WICPixelFormat24bppRGB,
        GUID_WICPixelFormat24bppBGR,
        GUID_WICPixelFormat32bppBGR,
        GUID_WICPixelFormat32bppRGB,
        GUID_WICPixelFormat48bppRGB,
        GUID_WICPixelFormat48bppBGR,
        GUID_WICPixelFormat32bppCMYK,
    ):
        for is_png in (True, False):
            target, mode, bpp = _choose_wic_decode_target(fmt, is_png=is_png)
            assert target.to_bytes() == GUID_WICPixelFormat24bppRGB.to_bytes()
            assert (mode, bpp) == ("RGB", 3)

    # Indexed formats: PNG with alpha/tRNS -> RGBA; opaque PNG or non-PNG -> RGB
    for fmt in (
        GUID_WICPixelFormat8bppIndexed,
        GUID_WICPixelFormat4bppIndexed,
        GUID_WICPixelFormat2bppIndexed,
        GUID_WICPixelFormat1bppIndexed,
    ):
        assert _choose_wic_decode_target(fmt, is_png=True)[1:] == ("RGBA", 4)
        assert _choose_wic_decode_target(fmt, is_png=True, has_trns=True)[1:] == ("RGBA", 4)
        assert _choose_wic_decode_target(fmt, is_png=True, has_trns=False)[1:] == ("RGB", 3)
        assert _choose_wic_decode_target(fmt, is_png=False)[1:] == ("RGB", 3)

    # Verify _png_has_trns header detection
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(payload, zlib.crc32(tag)) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 3, 0, 0, 0)
    png_no_trns = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"PLTE", b"\xff\x00\x00") + _chunk(b"IEND", b"")
    png_with_trns = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"PLTE", b"\xff\x00\x00")
        + _chunk(b"tRNS", b"\x80")
        + _chunk(b"IEND", b"")
    )
    assert _png_has_trns(png_no_trns) is False
    assert _png_has_trns(png_with_trns) is True


# ===========================================================================
# P0-2 & P1-3: WIC Exact Stream Length & CoInitializeEx/CoUninitialize Balance
# ===========================================================================


def test_wic_create_factory_balances_coinitialize():
    class FakeOle32:
        def __init__(self, init_hr: int, create_hr: int = 0, ptr: int = 0x1234):
            self.init_hr = init_hr
            self.create_hr = create_hr
            self.ptr = ptr
            self.uninit_calls = 0

        def CoInitializeEx(self, _reserved, _flags):
            return self.init_hr

        def CoCreateInstance(self, _clsid, _outer, _ctx, _iid, out_ptr):
            if self.create_hr == 0:
                out_ptr._obj.value = self.ptr
            return self.create_hr

        def CoUninitialize(self):
            self.uninit_calls += 1

    # S_OK -> should_uninit=True
    ole_ok = FakeOle32(S_OK)
    assert _wic_create_factory(ole_ok) == (0x1234, True)
    assert ole_ok.uninit_calls == 0

    # S_FALSE -> should_uninit=True
    ole_false = FakeOle32(S_FALSE)
    assert _wic_create_factory(ole_false) == (0x1234, True)
    assert ole_false.uninit_calls == 0

    # RPC_E_CHANGED_MODE -> should_uninit=False (must NEVER call CoUninitialize)
    ole_changed = FakeOle32(RPC_E_CHANGED_MODE)
    assert _wic_create_factory(ole_changed) == (0x1234, False)
    assert ole_changed.uninit_calls == 0

    # CoCreateInstance failure after S_OK -> immediately balances CoUninitialize
    ole_fail = FakeOle32(S_OK, create_hr=-2147467259)
    assert _wic_create_factory(ole_fail) == (None, False)
    assert ole_fail.uninit_calls == 1


def test_wic_encode_uses_exact_stream_seek_size_and_releases_before_uninit(monkeypatch):
    # Allocate a 4096-byte heap buffer where only the first 128 bytes are valid JPEG payload
    # and the remaining 3968 bytes are 0xAA uninitialized heap poison.
    logical_payload = b"\xff\xd8" + b"\x42" * 124 + b"\xff\xd9"
    assert len(logical_payload) == 128
    backing = (ctypes.c_ubyte * 4096)(*(list(logical_payload) + [0xAA] * (4096 - 128)))
    backing_addr = ctypes.addressof(backing)

    events: list[str] = []

    class FakeOle32:
        def __init__(self, init_hr: int):
            self.init_hr = init_hr

        def CoInitializeEx(self, _r, _f):
            events.append("CoInitializeEx")
            return self.init_hr

        def CoCreateInstance(self, _clsid, _outer, _ctx, _iid, out_ptr):
            out_ptr._obj.value = 101  # factory
            return 0

        def CreateStreamOnHGlobal(self, _h, _del, out_ptr):
            out_ptr._obj.value = 102  # stream
            return 0

        def GetHGlobalFromStream(self, _stream, out_ptr):
            out_ptr._obj.value = 999  # hglob
            return 0

        def CoUninitialize(self):
            events.append("CoUninitialize")

    class FakeKernel32:
        def GlobalSize(self, _hglob):
            return 4096

        def GlobalLock(self, _hglob):
            return backing_addr

        def GlobalUnlock(self, _hglob):
            return 1

    def fake_vtable_fn(obj_ptr: int, slot: int, *_sig):
        if obj_ptr == 101 and slot == VTABLE_WIC_FACTORY_CREATE_ENCODER:
            return lambda _f, _g, _v, out_p: setattr(out_p._obj, "value", 103) or 0
        if obj_ptr == 103 and slot == VTABLE_WIC_ENCODER_INITIALIZE:
            return lambda _e, _s, _opt: 0
        if obj_ptr == 103 and slot == VTABLE_WIC_ENCODER_CREATE_NEW_FRAME:
            return lambda _e, fp, bp: (setattr(fp._obj, "value", 104), setattr(bp._obj, "value", 105), 0)[2]
        if obj_ptr == 105 and slot == VTABLE_WIC_PROPBAG2_WRITE:
            return lambda _b, _c, _pb, _v: 0
        if obj_ptr == 104 and slot == VTABLE_WIC_FRAME_ENCODE_INITIALIZE:
            return lambda _f, _b: 0
        if obj_ptr == 104 and slot == VTABLE_WIC_FRAME_ENCODE_SET_SIZE:
            return lambda _f, _w, _h: 0
        if obj_ptr == 104 and slot == VTABLE_WIC_FRAME_ENCODE_SET_PIXEL_FORMAT:
            return lambda _f, _g: 0
        if obj_ptr == 104 and slot == VTABLE_WIC_FRAME_ENCODE_WRITE_PIXELS:
            return lambda _f, _h, _st, _sz, _ptr: 0
        if obj_ptr == 104 and slot == VTABLE_WIC_FRAME_ENCODE_COMMIT:
            return lambda _f: 0
        if obj_ptr == 103 and slot == VTABLE_WIC_ENCODER_COMMIT:
            return lambda _e: 0
        if obj_ptr == 102 and slot == VTABLE_WIC_STREAM_SEEK:

            def _seek(_s, move, origin, end_pos_ptr):
                assert move == 0 and origin == STREAM_SEEK_END
                end_pos_ptr._obj.value = len(logical_payload)
                return 0

            return _seek
        raise AssertionError(f"unexpected vtable call: obj={obj_ptr} slot={slot}")

    def fake_release(ptr: int | None):
        if ptr:
            events.append(f"Release:{ptr}")

    monkeypatch.setattr(win_wic, "IS_WIN", True)
    monkeypatch.setattr(win_wic, "_com_vtable_fn", fake_vtable_fn)
    monkeypatch.setattr(win_wic, "_com_release", fake_release)

    # 1) S_OK -> exact 128-byte logical size returned (no 0xAA heap bytes), CoUninitialize AFTER all Releases
    monkeypatch.setattr(win_wic, "_win_ole_kernel", lambda: (FakeOle32(S_OK), FakeKernel32()))
    img = RawImage.new("RGB", (4, 4), (10, 20, 30))
    out = win_wic._wic_encode_impl(img, GUID_ContainerFormatJpeg, quality=80)
    assert out == logical_payload
    assert events[-1] == "CoUninitialize"
    assert events.index("Release:101") < events.index("CoUninitialize")
    assert events.index("Release:102") < events.index("CoUninitialize")

    # 2) RPC_E_CHANGED_MODE -> CoUninitialize MUST NOT be called
    events.clear()
    monkeypatch.setattr(win_wic, "_win_ole_kernel", lambda: (FakeOle32(RPC_E_CHANGED_MODE), FakeKernel32()))
    out2 = win_wic._wic_encode_impl(img, GUID_ContainerFormatJpeg, quality=80)
    assert out2 == logical_payload
    assert "CoUninitialize" not in events


@pytest.mark.parametrize(
    ("src_guid", "is_png", "expected_mode", "raw_pixels", "expected_pixel0"),
    [
        (GUID_WICPixelFormat8bppGray, False, "L", bytes([123, 200]), 123),
        (GUID_WICPixelFormat24bppBGR, True, "RGB", bytes([10, 20, 30, 40, 50, 60]), (10, 20, 30)),
        # 32bppBGRA target swizzles B,G,R,A -> R,G,B,A
        (GUID_WICPixelFormat32bppBGRA, True, "RGBA", bytes([30, 20, 10, 128, 60, 50, 40, 255]), (10, 20, 30, 128)),
    ],
)
def test_wic_decode_calls_get_pixel_format_and_preserves_native_mode(
    monkeypatch, src_guid, is_png, expected_mode, raw_pixels, expected_pixel0
):
    events: list[str] = []
    seen_target_guid: list[bytes] = []

    class FakeOle32:
        def CoInitializeEx(self, _r, _f):
            return S_OK

        def CoCreateInstance(self, _clsid, _outer, _ctx, _iid, out_ptr):
            out_ptr._obj.value = 201  # factory
            return 0

        def CreateStreamOnHGlobal(self, _h, _del, out_ptr):
            out_ptr._obj.value = 202  # stream
            return 0

        def CoUninitialize(self):
            events.append("CoUninitialize")

    def fake_vtable_fn(obj_ptr: int, slot: int, *_sig):
        if obj_ptr == 202 and slot == VTABLE_WIC_STREAM_WRITE:
            return lambda _s, _buf, _ln, _wr: 0
        if obj_ptr == 202 and slot == VTABLE_WIC_STREAM_SEEK:
            return lambda _s, _mv, _orig, _np: 0
        if obj_ptr == 201 and slot == VTABLE_WIC_FACTORY_CREATE_DECODER_FROM_STREAM:
            return lambda _f, _s, _v, _opt, out_p: setattr(out_p._obj, "value", 203) or 0
        if obj_ptr == 203 and slot == VTABLE_WIC_DECODER_GET_FRAME:
            return lambda _d, _idx, out_p: setattr(out_p._obj, "value", 204) or 0
        if obj_ptr == 204 and slot == VTABLE_WIC_SOURCE_GET_SIZE:
            return lambda _fr, wp, hp: (setattr(wp._obj, "value", 2), setattr(hp._obj, "value", 1), 0)[2]
        if obj_ptr == 204 and slot == VTABLE_WIC_SOURCE_GET_PIXEL_FORMAT:

            def _get_fmt(_fr, guid_ptr):
                ctypes.memmove(ctypes.addressof(guid_ptr._obj), ctypes.addressof(src_guid), ctypes.sizeof(GUID))
                return 0

            return _get_fmt
        if obj_ptr == 201 and slot == VTABLE_WIC_FACTORY_CREATE_FORMAT_CONVERTER:
            return lambda _f, out_p: setattr(out_p._obj, "value", 205) or 0
        if obj_ptr == 205 and slot == VTABLE_WIC_CONVERTER_INITIALIZE:

            def _init(_c, _fr, tgt_ptr, *_rest):
                seen_target_guid.append(tgt_ptr._obj.to_bytes())
                return 0

            return _init
        if obj_ptr == 205 and slot == VTABLE_WIC_SOURCE_COPY_PIXELS:

            def _copy(_c, _rc, _stride, buf_sz, dst_addr):
                assert buf_sz == len(raw_pixels)
                ctypes.memmove(dst_addr, raw_pixels, len(raw_pixels))
                return 0

            return _copy
        raise AssertionError(f"unexpected vtable call: obj={obj_ptr} slot={slot}")

    monkeypatch.setattr(win_wic, "IS_WIN", True)
    monkeypatch.setattr(win_wic, "_win_ole_kernel", lambda: (FakeOle32(), None))
    monkeypatch.setattr(win_wic, "_com_vtable_fn", fake_vtable_fn)
    monkeypatch.setattr(win_wic, "_com_release", lambda ptr: events.append(f"Release:{ptr}") if ptr else None)

    header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 if is_png else b"\xff\xd8\xff\xd9"
    img = win_wic._wic_decode_impl(header)
    assert img is not None
    assert img.mode == expected_mode and img.size == (2, 1)
    assert img.getpixel((0, 0)) == expected_pixel0
    assert events[-1] == "CoUninitialize"
    assert events.index("Release:201") < events.index("CoUninitialize")
    expected_tgt, _, _ = _choose_wic_decode_target(src_guid, is_png=is_png, has_trns=False)
    assert seen_target_guid == [expected_tgt.to_bytes()]


# ===========================================================================
# P1-2: Pure-Python JPEG & PNG Decoder Hardening (All 7 Fuzz Cases)
# ===========================================================================


def _std_jpeg_tables() -> bytes:
    """Minimal valid DQT 0 + DC0/AC0 Huffman tables for JPEG fuzz tests."""
    from simmy.win_wic import (
        _STD_AC_LUMA_BITS,
        _STD_AC_LUMA_VALS,
        _STD_DC_LUMA_BITS,
        _STD_DC_LUMA_VALS,
    )

    out = bytearray()
    out.extend(b"\xff\xdb\x00\x43\x00" + bytes([1] * 64))
    out.extend(
        struct.pack(">BBHB", 0xFF, 0xC4, 19 + len(_STD_DC_LUMA_VALS), 0x00) + _STD_DC_LUMA_BITS + _STD_DC_LUMA_VALS
    )
    out.extend(
        struct.pack(">BBHB", 0xFF, 0xC4, 19 + len(_STD_AC_LUMA_VALS), 0x10) + _STD_AC_LUMA_BITS + _STD_AC_LUMA_VALS
    )
    return bytes(out)


def test_fuzz_1_jpeg_oversubscribed_and_overlarge_dht_raises_value_error():
    # (a) code >= (1 << length): 3 codes of length 1 (only 2 possible!) -> must raise ValueError, not IndexError
    bits_oversub = bytes([3] + [0] * 15)
    vals_oversub = bytes([0, 1, 2])
    jpg_oversub = (
        b"\xff\xd8"
        + struct.pack(">BBHBHHB", 0xFF, 0xC0, 11, 8, 8, 8, 1)
        + bytes([1, 0x11, 0])
        + struct.pack(">BBHB", 0xFF, 0xC4, 19 + len(vals_oversub), 0x00)
        + bits_oversub
        + vals_oversub
        + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00\xff\xd9"
    )
    with pytest.raises(ValueError):
        decode_jpeg(jpg_oversub)

    # (b) sum(bits) > 256 -> must raise ValueError, not IndexError
    bits_too_many = bytes([0] * 14 + [200, 100])  # sum = 300 > 256
    vals_too_many = bytes([0] * 300)
    jpg_too_many = (
        b"\xff\xd8"
        + struct.pack(">BBHBHHB", 0xFF, 0xC0, 11, 8, 8, 8, 1)
        + bytes([1, 0x11, 0])
        + struct.pack(">BBHB", 0xFF, 0xC4, 19 + len(vals_too_many), 0x00)
        + bits_too_many
        + vals_too_many
        + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00\xff\xd9"
    )
    with pytest.raises(ValueError):
        decode_jpeg(jpg_too_many)


def test_fuzz_2_jpeg_truncated_sos_segment_raises_value_error():
    sof = struct.pack(">BBHBHHB", 0xFF, 0xC0, 11, 8, 8, 8, 1) + bytes([1, 0x11, 0])
    # (a) SOS with seg_len == 2 (empty payload)
    jpg_empty_sos = b"\xff\xd8" + _std_jpeg_tables() + sof + b"\xff\xda\x00\x02\xff\xd9"
    with pytest.raises(ValueError):
        decode_jpeg(jpg_empty_sos)

    # (b) SOS claiming ns=1 but seg_len=4 (too short for component spec + Ss/Se/AhAl)
    jpg_short_sos = b"\xff\xd8" + _std_jpeg_tables() + sof + b"\xff\xda\x00\x04\x01\x01\xff\xd9"
    with pytest.raises(ValueError):
        decode_jpeg(jpg_short_sos)


def test_fuzz_3_jpeg_duplicate_component_ids_in_sos_raises_value_error():
    sof3 = struct.pack(">BBHBHHB", 0xFF, 0xC0, 17, 8, 8, 8, 3) + bytes([1, 0x11, 0, 2, 0x11, 0, 3, 0x11, 0])
    # SOS lists component IDs 1, 1, 2 (duplicate id 1, missing id 3)
    sos_dup = b"\xff\xda\x00\x0c\x03\x01\x00\x01\x00\x02\x00\x00\x3f\x00"
    jpg_dup = b"\xff\xd8" + _std_jpeg_tables() + sof3 + sos_dup + b"\x00\x00\x00\x00\xff\xd9"
    with pytest.raises(ValueError, match="duplicate SOS component"):
        decode_jpeg(jpg_dup)


def test_fuzz_4_jpeg_duplicate_or_truncated_second_sof0_raises_value_error():
    sof_ok = struct.pack(">BBHBHHB", 0xFF, 0xC0, 11, 8, 8, 8, 1) + bytes([1, 0x11, 0])
    # Second SOF0 with truncated seg_len=4 (would crash data[p + 5] without re-validation)
    sof_trunc = b"\xff\xc0\x00\x04\x08\x00"
    jpg_trunc2 = (
        b"\xff\xd8" + _std_jpeg_tables() + sof_ok + sof_trunc + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\xff\xd9"
    )
    with pytest.raises(ValueError):
        decode_jpeg(jpg_trunc2)

    # Second SOF0 claiming 3 components but truncated component table
    sof_trunc_comp = struct.pack(">BBHBHHB", 0xFF, 0xC0, 9, 8, 8, 8, 3) + bytes([1])
    jpg_trunc_comp = (
        b"\xff\xd8" + _std_jpeg_tables() + sof_ok + sof_trunc_comp + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\xff\xd9"
    )
    with pytest.raises(ValueError):
        decode_jpeg(jpg_trunc_comp)


def test_fuzz_5_jpeg_non_divisible_sampling_factors_no_index_error():
    from simmy.win_wic import _ENC_AC_LUMA, _ENC_DC_LUMA, _JpegBitWriter

    # 24x24 3-component JPEG with Y=3x3, Cb=2x2, Cr=2x2 (1 MCU = 9 + 4 + 4 = 17 blocks)
    sof = struct.pack(">BBHBHHB", 0xFF, 0xC0, 17, 8, 24, 24, 3) + bytes([1, 0x33, 0, 2, 0x22, 0, 3, 0x22, 0])
    sos = b"\xff\xda\x00\x0c\x03\x01\x00\x02\x00\x03\x00\x00\x3f\x00"
    bw = _JpegBitWriter()
    dc_c, dc_l = _ENC_DC_LUMA[0]
    ac_c, ac_l = _ENC_AC_LUMA[0x00]
    for _ in range(9 + 4 + 4):
        bw.write(dc_c, dc_l)
        bw.write(ac_c, ac_l)
    bw.flush()
    jpg = b"\xff\xd8" + _std_jpeg_tables() + sof + sos + bytes(bw.out) + b"\xff\xd9"
    dec = decode_jpeg(jpg)
    assert dec.mode == "RGB" and dec.size == (24, 24)


def test_fuzz_6_jpeg_truncated_4000x4000_fails_fast_without_48mb_alloc():
    # ~250-byte truncated 4000x4000 JPEG (16M pixels = DEFAULT_MAX_PIXELS)
    sof = struct.pack(">BBHBHHB", 0xFF, 0xC0, 17, 8, 4000, 4000, 3) + bytes([1, 0x11, 0, 2, 0x11, 0, 3, 0x11, 0])
    sos = b"\xff\xda\x00\x0c\x03\x01\x00\x02\x00\x03\x00\x00\x3f\x00"
    jpg_short = b"\xff\xd8" + _std_jpeg_tables() + sof + sos + b"\x00\x00\xff\xd9"
    assert len(jpg_short) < 512

    tracemalloc.start()
    try:
        t0 = time.perf_counter()
        with pytest.raises(ValueError, match="truncated JPEG scan data"):
            decode_jpeg(jpg_short)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert elapsed_ms < 250.0
    assert peak < 2 * 1024 * 1024  # nowhere near 48 MB!

    # Even if padded with 250 KB after an early FF D9, strip-by-strip decoding still avoids 48 MB alloc!
    jpg_early_eoi = b"\xff\xd8" + _std_jpeg_tables() + sof + sos + b"\x00\x00\xff\xd9" + (b"\x00" * 250_000)
    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match="truncated JPEG scan data"):
            decode_jpeg(jpg_early_eoi)
        _, peak2 = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak2 < 4 * 1024 * 1024


def test_fuzz_7_png_corrupt_zlib_stream_raises_value_error():
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(payload, zlib.crc32(tag)) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    corrupt_idat = b"\x78\x9c\xff\xff\xff\xff\x00\x00"
    bad_png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", corrupt_idat) + _chunk(b"IEND", b"")
    with pytest.raises(ValueError, match="corrupt PNG zlib stream"):
        decode_png(bad_png)


# ===========================================================================
# P1-5: Fast RawImage.to_premultiplied_bgra() Benchmark & Exactness
# ===========================================================================


def test_to_premultiplied_bgra_1080p_sparse_fast_and_exact():
    overlay = RawImage.new("RGBA", (1920, 1080), 0)
    # Opaque border (a=255), semi-transparent fill (a=128), circle, text, and non-zero RGB with a=0
    overlay.draw_rect(100, 100, 500, 160, (255, 100, 50, 255), width=3, radius=8)
    overlay.fill_rect(120, 110, 480, 150, (200, 100, 50, 128))
    overlay.draw_circle(960, 540, 24, (0, 200, 255, 255), fill=(0, 128, 255, 128), width=3)
    overlay.draw_text(140, 120, "SIMMY OVERLAY", (255, 255, 255, 255), scale=2)
    # Explicitly inject a non-zero-RGB pixel with alpha=0 to verify it still zeroes out cleanly
    overlay.putpixel((200, 200), (255, 240, 230, 0))
    # Explicitly place known test pixels for a=0, a=128, a=255 on a mixed row
    overlay.putpixel((10, 300), (255, 255, 255, 0))
    overlay.putpixel((11, 300), (200, 100, 50, 128))
    overlay.putpixel((12, 300), (10, 20, 30, 255))

    # Warmup + timed run
    _ = overlay.to_premultiplied_bgra()
    t0 = time.perf_counter()
    bgra = overlay.to_premultiplied_bgra()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(bgra) == 1920 * 1080 * 4
    assert elapsed_ms < 80.0, f"1080p sparse to_premultiplied_bgra took {elapsed_ms:.1f} ms"

    def px_at(x: int, y: int) -> list[int]:
        o = (y * 1920 + x) * 4
        return list(bgra[o : o + 4])

    # Transparent background & non-zero-RGB-with-a=0 -> [0, 0, 0, 0]
    assert px_at(0, 0) == [0, 0, 0, 0]
    assert px_at(200, 200) == [0, 0, 0, 0]
    assert px_at(10, 300) == [0, 0, 0, 0]
    # Semi-transparent a=128 -> premultiplied BGRA
    expected_128 = [(50 * 128) // 255, (100 * 128) // 255, (200 * 128) // 255, 128]
    assert px_at(11, 300) == expected_128
    assert px_at(300, 140) == expected_128
    # Fully opaque a=255 -> swizzled BGRA
    assert px_at(12, 300) == [30, 20, 10, 255]
    assert px_at(300, 100) == [50, 100, 255, 255]

    # Exhaustive byte-exact check on a dense mixed-alpha image
    mixed = RawImage.new("RGBA", (32, 16), 0)
    for y in range(16):
        for x in range(32):
            a = 0 if (x % 5 == 0) else (255 if (x % 5 == 1) else ((x * 11 + y * 17) % 254) + 1)
            mixed.putpixel((x, y), ((x * 8) % 256, (y * 16) % 256, ((x + y) * 7) % 256, a))
    got = mixed.to_premultiplied_bgra()
    src = mixed.tobytes()
    ref = bytearray(len(src))
    for i in range(0, len(src), 4):
        r, g, b, a = src[i], src[i + 1], src[i + 2], src[i + 3]
        ref[i] = (b * a) // 255
        ref[i + 1] = (g * a) // 255
        ref[i + 2] = (r * a) // 255
        ref[i + 3] = a
    assert got == bytes(ref)
