"""Provider registry: "vendor:model" -> Provider instance (lazy imports)."""

from __future__ import annotations

import importlib
import inspect
from typing import Any

from ..config import Config, split_spec
from .base import Frame, Message, Provider, ProviderError, StreamTiming, ToolSpec

__all__ = [
    "get_provider",
    "VENDORS",
    "GEMINI_ONLY_VENDORS",
    "Provider",
    "Message",
    "Frame",
    "ToolSpec",
    "StreamTiming",
    "ProviderError",
]

# vendor alias -> module name inside simmy.providers
VENDORS: dict[str, str] = {
    "gemini": "gemini",
    "google": "gemini",
    "gemini-live": "gemini_live",
    "gemini-computer-use": "gemini_computer_use",
    "fake": "fake",
}

# Vendors permitted in Simmy's strict Gemini-only mode (plus `fake` for offline dry-run/tests).
GEMINI_ONLY_VENDORS: frozenset[str] = frozenset(VENDORS)


def instantiate(module: Any, suffix: str, rest: str, config: Config, **extra: Any) -> Any:
    """Call module.create(rest, config) or fall back to a `*<suffix>` class."""
    create = getattr(module, "create", None)
    if callable(create):
        return create(rest, config, **extra) if extra else create(rest, config)
    for _, cls in inspect.getmembers(module, inspect.isclass):
        if cls.__module__ == module.__name__ and cls.__name__.endswith(suffix):
            params = inspect.signature(cls).parameters
            kwargs: dict[str, Any] = {}
            if "model" in params:
                kwargs["model"] = rest
            if "config" in params:
                kwargs["config"] = config
            kwargs.update({k: v for k, v in extra.items() if k in params})
            return cls(**kwargs)
    raise ValueError(f"{module.__name__} has no create() or *{suffix} class")


def get_provider(spec: str, config: Config | None = None) -> Provider:
    config = config or Config()
    vendor, model = split_spec(spec)
    mod_name = VENDORS.get(vendor)
    if mod_name is None:
        raise ValueError(
            f"Simmy is restricted to Google Gemini Free Tier (gemini:*); provider {vendor!r} is disabled "
            f"(no third-party, local LLM, or paid fallback providers are allowed; known: {', '.join(sorted(VENDORS))})."
        )
    if not model and vendor != "fake":
        raise ValueError(f"provider spec {spec!r} needs a model, e.g. {vendor}:<model>")
    try:
        module = importlib.import_module(f"{__name__}.{mod_name}")
    except ModuleNotFoundError as exc:
        raise ValueError(f"provider {vendor!r} is not available in this build ({exc.name})") from exc
    return instantiate(module, "Provider", model, config)
