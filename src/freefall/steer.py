"""Steering a running task: is this sentence a change to what Freefall is
doing now ("no, the second one", "also cc Maria", "use Safari instead"), or
a new request? Skydive lets you "interrupt during any action by talking" and
say what to change; the running task keeps its context.

Rules only, no model: the sentence is already known to be for Freefall.
A sentence that reads as a change goes to the running planner as feedback;
anything else starts a new task, as before.
"""
from __future__ import annotations

import re

# How a correction or an addition begins.
LEAD = re.compile(
    r"^(?:no|nope|nah|not|don't|do not|wait|hold on|actually|instead|also|and|then|but|rather|sorry|oops|"
    r"i meant|i mean|i said|make (?:it|that|them)|change (?:it|that|them)|use|try|pick|choose|"
    r"the (?:other|first|second|third|fourth|last|next|previous|top|bottom|left|right|one)\b|"
    r"that one|this one|go back|undo that|skip (?:it|that|this)|keep going|continue|carry on|"
    r"slower|faster|bigger|smaller|more|less)\b",
    re.I,
)
# Anywhere in the sentence.
ANY = re.compile(r"\b(?:instead|rather than|i meant|not that(?: one)?|wrong (?:one|tab|window|file|app|field))\b", re.I)


def is_steer(text: str) -> bool:
    """True when `text` (the wake word already removed) changes or adds to
    the task that is running, rather than asking for something new."""
    t = re.sub(r"^[\s,.;:!?…—-]+", "", (text or "").strip())
    if not t:
        return False
    return bool(LEAD.search(t) or ANY.search(t))


def note(text: str) -> str:
    """What the planner is told. The words are the user's: quoted, and the
    planner keeps the task it has."""
    return (f"The user spoke to you while you were working: {text.strip()!r}. This changes or adds to the task. "
            "Look at the screen as it is now, adjust, and carry on; do not redo the steps that already worked.")
