"""Live mode: always-on listening. The default, `local`, cuts the mic stream
into utterances on this Mac and runs the ones meant for Freefall through the
planner (live/local.py). The cloud backends are one realtime session (voice +
screen) that acts through Freefall line commands. See the Live mode section
of the README."""
from __future__ import annotations

import importlib

from ..config import split_spec
from .agent import LIVE_PROMPT, TOOLS, LiveAgent
from .base import PRICES, LiveBackend, LiveEvent, Usage
from .resolve import Found, ProviderGrounder, Resolver, match_ax

__all__ = [
    "LIVE_PROMPT", "TOOLS", "LiveAgent", "LiveBackend", "LiveEvent", "Usage", "PRICES",
    "Found", "ProviderGrounder", "Resolver", "match_ax", "make_backend", "DEFAULT_LIVE",
]

DEFAULT_LIVE = "local"  # hands free on this Mac, no key (live/local.py)
LIVE_VENDORS = {
    "local": "local",
    "gemini-live": "gemini",
    "gemini": "gemini",
    "openai-realtime": "openai",
    "realtime": "openai",
    "openai": "openai",
    "qwen": "qwen",
    "qwen-omni": "qwen",
    "dashscope": "qwen",
    "fake": "fake",
}


def make_backend(spec: str | None, config, **kw) -> LiveBackend:
    vendor, model = split_spec(spec or DEFAULT_LIVE)
    mod = LIVE_VENDORS.get(vendor)
    if mod is None:
        raise ValueError(f"unknown live provider {vendor!r}; known: {', '.join(sorted(LIVE_VENDORS))}")
    module = importlib.import_module(f"{__name__}.{mod}")
    return module.create(model, config, **kw)
