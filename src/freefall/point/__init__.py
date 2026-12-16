"""Pointer lanes: a fast model that does the mouse work for one instruction.

The planner (any provider) writes `point "Click the Search button"`. The brain
hands the instruction to the configured pointer, which watches the target
app's frames and returns ordinary command lines (move, click, double, drag,
scroll). Each line goes through the safety gate and the client like any other.

    pointer = ""                          off (default)
    pointer = "dexter"                    dexter-server at FREEFALL_DEXTER_URL
    pointer = "dexter:ws://host:8765/ws"  dexter-server at that URL
    pointer = "grounder"                  a small vision model (the `grounder`
                                          setting) finds the target; grounder.py
    pointer = "grounder:<provider spec>"  that model instead
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from ..config import Config, split_spec
from .dexter import DexterPointer, PointerError, PointResult, check_url, cleartext_remote

__all__ = ["Pointer", "PointResult", "PointerError", "get_pointer", "pointer_url", "pointer_where", "guard_for"]


class Pointer(Protocol):
    name: str

    async def point(self, instruction: str, *, frames, dispatch: Callable[[str], Awaitable[bool]],
                    should_stop: Callable[[], bool] = ...) -> PointResult: ...


def pointer_url(spec: str, cfg: Config) -> str:
    vendor, rest = split_spec(spec)
    if vendor != "dexter":
        raise PointerError(f"unknown pointer {spec!r} (use dexter or dexter:ws://host:port/ws)")
    url = rest or cfg.dexter_url
    if not url:
        raise PointerError("pointer dexter needs FREEFALL_DEXTER_URL (for example ws://127.0.0.1:8770/ws)")
    check_url(url)
    if cleartext_remote(url) and not cfg.dexter_allow_cleartext:
        raise PointerError(
            f"{url} would send app frames to another host unencrypted. Use wss:// or an SSH tunnel to a "
            "127.0.0.1 port, or set FREEFALL_DEXTER_ALLOW_CLEARTEXT=1 on a network you trust")
    return url


def is_grounder(spec: str) -> bool:
    return split_spec(spec)[0] == "grounder"


def grounder_model(spec: str, cfg: Config) -> str:
    model = split_spec(spec)[1] or cfg.grounder
    if not model:
        raise PointerError("pointer grounder needs a model: set grounder, or pointer = \"grounder:<spec>\"")
    return model


def pointer_where(spec: str, cfg: Config) -> str:
    """Where the lane sends frames, for startup and doctor lines: the Dexter
    URL, or the grounder's model. Raises PointerError when misconfigured."""
    if is_grounder(spec):
        guard_for(cfg)  # a bad guard box fails at startup, not on the first point
        return f"grounder model {grounder_model(spec, cfg)}"
    return pointer_url(spec, cfg)


def guard_for(cfg: Config) -> Callable[[bytes], None] | None:
    """privacy.check against cfg.pointer_guard_box, or None when unset."""
    if not cfg.pointer_guard_box:
        return None
    try:
        x0, y0, x1, y1 = (int(v) for v in cfg.pointer_guard_box.split(","))
    except ValueError as exc:
        raise PointerError("pointer_guard_box must be x0,y0,x1,y1") from exc
    from ..privacy import check

    return lambda jpeg: check(jpeg, (x0, y0, x1, y1))


def get_pointer(spec: str, cfg: Config) -> Pointer | None:
    if not spec or spec.strip().lower() in ("off", "none"):
        return None
    if is_grounder(spec):
        from ..live.resolve import ProviderGrounder
        from .grounder import GrounderPointer

        return GrounderPointer(ProviderGrounder(grounder_model(spec, cfg), cfg), guard=guard_for(cfg))
    from .. import __version__

    return DexterPointer(
        pointer_url(spec, cfg),
        key=cfg.api_key("dexter"),
        max_seconds=cfg.pointer_max_seconds,
        max_presses=cfg.pointer_max_presses,
        guard=guard_for(cfg),
        package_version=f"freefall-{__version__}",
    )
