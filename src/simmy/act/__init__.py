"""Input injection backends and OS event planning."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .backend import OUR_TAG, DryRunBackend, live_backend, make_input_backend

__all__ = ["DryRunBackend", "OUR_TAG", "live_backend", "make_input_backend"]

_LAZY_EXPORTS = frozenset(__all__)


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        from . import backend

        return getattr(backend, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _LAZY_EXPORTS)
