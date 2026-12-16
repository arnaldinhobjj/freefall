"""Grounder pointer lane: a small, fast vision model finds the click target.

The planner (a larger model) plans and writes `point "Click the Export
button"`; this lane turns the instruction into one pointer line. It reads
what to do from the instruction's first words (click, double click, right
click, move to / hover) and asks the grounding model where the rest of the
instruction is on the newest frame:

    pointer = "grounder"                       the `grounder` setting's model
    pointer = "grounder:<provider spec>"       that model, e.g.
                                               grounder:gemini-computer-use:gemini-3.5-flash-lite

Drags and scrolls are not handled here (the planner writes those lines
itself); the lane answers `impossible` and the planner gets that as feedback.
"""
from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable

from .dexter import PointResult

ACTIONS = [
    (re.compile(r"^\s*(?:double[- ]?click|double[- ]?tap)\s+(?:on\s+)?", re.I), "double"),
    (re.compile(r"^\s*(?:right[- ]?click|control[- ]?click|secondary[- ]?click)\s+(?:on\s+)?", re.I), "right"),
    (re.compile(r"^\s*(?:move(?:\s+the\s+(?:mouse|pointer))?\s+(?:to|over)|hover(?:\s+over)?)\s+", re.I), "move"),
    (re.compile(r"^\s*(?:click|press|tap|select|choose|open)\s+(?:on\s+)?", re.I), "click"),
]
UNSUPPORTED = re.compile(r"^\s*(?:drag|scroll|swipe|type|write)\b", re.I)


def split_instruction(instruction: str) -> tuple[str, str] | None:
    """("click" | "double" | "right" | "move", target), or None for drags,
    scrolls and typing. An instruction with no verb is a click."""
    if UNSUPPORTED.match(instruction):
        return None
    for pattern, kind in ACTIONS:
        m = pattern.match(instruction)
        if m:
            return kind, instruction[m.end():].strip() or instruction.strip()
    return "click", instruction.strip()


def line_for(kind: str, x: int, y: int) -> str:
    return {"click": f"click {x} {y}", "double": f"double {x} {y}", "right": f"click {x} {y} right",
            "move": f"move {x} {y}"}[kind]


class GrounderPointer:
    """`point "..."` -> one line from a grounding model (ProviderGrounder)."""

    def __init__(self, grounder, guard: Callable[[bytes], None] | None = None):
        self.grounder = grounder
        self.guard = guard  # pointer_guard_box: refuse frames lit outside it, before any upload
        self.name = f"grounder:{grounder.name}"

    async def point(self, instruction: str, *, frames, dispatch: Callable[..., Awaitable[bool]],
                    should_stop: Callable[[], bool] = lambda: False, stop_after_press: bool = False) -> PointResult:
        t0 = time.perf_counter()
        parsed = split_instruction(instruction)
        if parsed is None:
            return PointResult("impossible", "the grounder pointer only clicks, double clicks, right clicks and "
                                             "hovers; write drag and scroll lines yourself")
        kind, target = parsed
        frame = frames.newest()
        if frame is None:
            return PointResult("error", "no screen frame")
        if self.guard is not None:
            try:
                self.guard(frame.jpeg)
            except Exception as exc:
                return PointResult("error", f"frame refused by pointer_guard_box: {type(exc).__name__}")
        try:
            pt = await self.grounder.locate(target, frame)
        except Exception as exc:
            return PointResult("error", f"grounder failed: {type(exc).__name__}")
        ms = (time.perf_counter() - t0) * 1000
        if pt is None:
            return PointResult("impossible", f"{target!r} not found on screen", steps=1, step_ms=[ms])
        if should_stop():
            return PointResult("stopped", steps=1, step_ms=[ms])
        line = line_for(kind, *pt)
        ok = await dispatch(line, frame)  # the frame the coordinates came from
        status = ("pressed" if stop_after_press else "done") if ok else "error"
        return PointResult(status, "" if ok else "the line was refused or failed", steps=1, step_ms=[ms],
                           lines=[line], first_press_ms=ms if kind != "move" else None)
