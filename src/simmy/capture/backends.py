"""Screen grab backends. Each returns a `RawImage` already at the target size.

- mss: portable screen grabber using OS display APIs.
"""

from __future__ import annotations

import sys

from ..types import DisplayGeometry
from ..win_wic import RawImage
from .gate import downscale


class CaptureError(RuntimeError):
    pass


class MSSBackend:
    name = "mss"

    def __init__(self) -> None:
        import mss

        # mss objects are thread-affine on Windows (capture runs on the
        # Capturer thread), so create one per grab instead of sharing it.
        self._mss = mss.MSS

    def grab(self, display: DisplayGeometry, max_edge: int) -> RawImage:
        region = {
            "left": int(display.x),
            "top": int(display.y),
            "width": int(display.width_pt),
            "height": int(display.height_pt),
        }
        with self._mss() as sct:
            shot = sct.grab(region)
        w, h = shot.size
        img = RawImage.from_bgra(w, h, shot.bgra, strip_alpha=True)
        return downscale(img, max_edge)


def make_backend(prefer: str = "auto", exclude_bundle_ids: list[str] | None = None):
    if exclude_bundle_ids:
        if sys.platform == "win32":
            raise CaptureError("--exclude-app requires macOS. Windows captures the entire selected display.")
        raise CaptureError("--exclude-app is not supported; capture grabs the entire selected display.")
    if prefer in ("sck", "screencapturekit"):
        if sys.platform == "win32":
            raise CaptureError("sck is macOS-only; use --capture-backend mss on Windows")
        raise CaptureError("sck is not supported; use --capture-backend mss")
    if prefer in ("auto", "mss"):
        try:
            return MSSBackend()
        except Exception as exc:
            raise CaptureError(f"mss: {exc}") from exc
    raise CaptureError(f"unknown capture backend {prefer}")
