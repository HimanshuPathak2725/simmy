"""Choose the OS input backend: dry-run records events, live posts them."""

from __future__ import annotations

import sys

from .events import OSEvent

OUR_TAG = 0x05C7D1FE  # marker for Simmy-injected OS input events


class DryRunBackend:
    """Records events instead of posting them. Injects nothing."""

    name = "dry-run"

    def __init__(self) -> None:
        self.posted: list[OSEvent] = []

    def post(self, e: OSEvent) -> None:
        self.posted.append(e)


def live_backend():
    if sys.platform == "win32":
        from .windows import WindowsBackend

        return WindowsBackend()
    raise RuntimeError("Live desktop input requires Windows; use DryRunBackend on non-Windows.")


def make_input_backend(live: bool):
    return live_backend() if live else DryRunBackend()
