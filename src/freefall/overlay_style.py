"""Change how Freefall's notes on screen look, by asking.

Skydive lets you change its overlay ("make the text bigger", "use a dark
background") just by saying so. Freefall's notes on the overlay are callouts
(commands.py `callout`), drawn by the brain, so the brain keeps the choice:

    "make your notes bigger"          size large (one step up)
    "use green for your notes"        colour green
    "make the callouts small and red" both
    "reset your notes" / "default"    back to medium blue

A request names the overlay (your notes, callouts, labels, annotations,
overlay text, "your text") and a change (bigger, smaller, a size word, a
colour). "make the text bigger" alone is not one: that is a request to zoom
the app, and goes to the planner as before.

The choice is kept in `data_dir/overlay.json` and used for every callout
whose line names no size or colour. A line that names one keeps it, so the
model can still mark a warning red.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .commands import CALLOUT_COLORS, CALLOUT_SIZES

FILE = "overlay.json"
DEFAULT_SIZE = "medium"
DEFAULT_COLOR = "blue"

# Colour words people say, mapped to the callout palette.
COLOR_WORDS = {
    **{c: c for c in CALLOUT_COLORS},
    "violet": "purple", "lilac": "purple", "gold": "yellow", "amber": "orange", "navy": "blue",
    "teal": "green", "lime": "green", "crimson": "red", "scarlet": "red", "pink": "red",
}
SIZE_WORDS = {
    "small": "small", "smaller": "-1", "tiny": "small", "little": "small",
    "medium": "medium", "normal": "medium", "regular": "medium",
    "large": "large", "big": "large", "bigger": "+1", "larger": "+1", "huge": "large",
}
NOUNS = r"(?:notes?|callouts?|labels?|annotations?|bubbles?|captions?|tips?|hints?|boxes|drawings?)"
# Only these name the overlay after "the": "the notes" may be the Notes app.
OWN_NOUNS = r"(?:callouts?|annotations?|bubbles?)"
# What names the overlay: "your notes", "the callouts", "overlay text",
# "your text", "the text you show/draw/write".
OVERLAY = re.compile(
    rf"\b(?:(?:your|freefall'?s|on-?screen)\s+(?:\w+\s+)?{NOUNS}"
    rf"|(?:the|those|these)\s+(?:\w+\s+)?{OWN_NOUNS}"
    r"|overlay(?:\s+(?:text|colou?rs?|style|look))?"
    r"|your\s+(?:text|writing|colou?rs?|style)"
    r"|(?:the\s+)?text\s+you\s+(?:show|draw|write|put)\w*)\b",
    re.I,
)
RESET = re.compile(r"\b(?:reset|default|back\s+to\s+normal|as\s+it\s+was|original)\b", re.I)
# Words that make it something else: a question about them, or a task in an app.
NOT_STYLE = re.compile(r"\b(?:what|why|how|delete|send|open|read|copy|save|type|write\s+a"
                       r"|app|window|folder|file|document|page|tab|list|field|font)\b", re.I)


@dataclass
class Style:
    size: str = DEFAULT_SIZE
    color: str = DEFAULT_COLOR

    def words(self) -> str:
        """'large and green', for the spoken answer."""
        return f"{self.size} and {self.color}"


@dataclass
class Change:
    size: str | None = None  # small|medium|large|+1|-1
    color: str | None = None
    reset: bool = False

    def apply(self, s: Style) -> Style:
        if self.reset:
            s = Style()
        size, color = s.size, s.color
        if self.size in ("+1", "-1"):
            i = CALLOUT_SIZES.index(size) + (1 if self.size == "+1" else -1)
            size = CALLOUT_SIZES[max(0, min(len(CALLOUT_SIZES) - 1, i))]
        elif self.size:
            size = self.size
        return Style(size, self.color or color)


def parse(text: str) -> Change | None:
    """The style change `text` asks for, or None when it is not one."""
    t = " ".join(str(text).lower().replace(",", " ").split())
    if len(t.split()) > 14 or not OVERLAY.search(t) or NOT_STYLE.search(t):
        return None
    words = re.findall(r"[a-z]+", t)
    size = next((SIZE_WORDS[w] for w in words if w in SIZE_WORDS), None)
    if m := re.search(r"\btoo\s+(small|tiny|little|big|large|huge)\b", t):
        # "your notes are too small": one step the other way.
        size = "+1" if m.group(1) in ("small", "tiny", "little") else "-1"
    color = next((COLOR_WORDS[w] for w in words if w in COLOR_WORDS), None)
    reset = bool(RESET.search(t))
    if not (size or color or reset):
        return None
    return Change(size, color, reset)


def path(cfg: Any) -> Path | None:
    d = getattr(cfg, "data_dir", "")
    return Path(d).expanduser() / FILE if d else None


def load(cfg: Any) -> Style:
    p = path(cfg)
    try:
        raw = json.loads(p.read_text(encoding="utf-8")) if p else {}
    except (OSError, ValueError):
        return Style()
    size = raw.get("size") if isinstance(raw, dict) else None
    color = raw.get("color") if isinstance(raw, dict) else None
    return Style(size if size in CALLOUT_SIZES else DEFAULT_SIZE,
                 color if color in CALLOUT_COLORS else DEFAULT_COLOR)


def save(cfg: Any, style: Style) -> None:
    """Kept for next time (not under zero retention: then it lasts this run)."""
    p = path(cfg)
    if p is None or getattr(cfg, "zero_retention", False):
        return
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(asdict(style), f)
    os.replace(tmp, p)


def callout_options(raw: str, args: dict[str, Any], style: Style) -> dict[str, str]:
    """Size and colour for a callout line: what the line names, else the
    user's style. `raw` is the line as written; its words after the quoted
    text are the options it named."""
    tail = raw.rsplit('"', 1)[-1] if raw.count('"') >= 2 else raw.rsplit("'", 1)[-1]
    named = {w.lower() for w in tail.replace(",", " ").split()}
    size = args.get("size", DEFAULT_SIZE) if named & set(CALLOUT_SIZES) else style.size
    color = args.get("color") if (named & set(CALLOUT_COLORS) or any(w.startswith("#") for w in named)) \
        else CALLOUT_COLORS[style.color]
    return {"size": str(size), "color": str(color or CALLOUT_COLORS[style.color])}
