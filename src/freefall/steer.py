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
    r"^(?:no|nope|nah|not|(?:don't|do not)(?!\s+(?:disturb|let my))|wait|hold on|actually|instead|also|and|then|but|rather|sorry|oops|"
    r"i meant|i mean|i said|make (?:it|that|them)|change (?:it|that|them)|"
    r"(?:send|put|move|give|call|name|save) (?:it|that|them)|change the .{2,30} to|the (?:\w+ ){1,2}one$|"
    r"that one|this one|go back|undo that|skip (?:it|that|this)|keep going|carry on|"
    r"slower|faster|bigger|smaller)\b",
    re.I,
)
# These also begin new requests ("use Safari to find flights to Lisbon"), so
# they count only in a short sentence ("use the blue one").
WEAK = re.compile(
    r"^(?:use|try|pick|choose|continue|more|less|"
    r"the (?:other|first|second|third|fourth|last|next|previous|top|bottom|left|right|one))\b", re.I)
WEAK_WORDS = 4
# Anywhere in the sentence.
ANY = re.compile(r"\b(?:instead|rather than|i meant|not that(?: one)?|wrong (?:one|tab|window|file|app|field))\b"
                 r"|\b(?:too|as well)[.!]?$", re.I)


def is_steer(text: str) -> bool:
    """True when `text` (the wake word already removed) changes or adds to
    the task that is running, rather than asking for something new."""
    t = re.sub(r"^[\s,.;:!?…—-]+", "", (text or "").strip())
    if not t:
        return False
    if WEAK.search(t) and len(t.split()) <= WEAK_WORDS:
        return True
    return bool(LEAD.search(t) or ANY.search(t))


# Before a correction: "oh, wait, they should...".
INTERJECTION = re.compile(r"^(?:(?:oh|um+|uh+|hmm+|well|ok|okay|hey|so|please)\b[\s,.;:!…—-]*)+", re.I)
DROP = re.compile(
    r"\b(?:never\s?mind|forget (?:it|that|this|them|about)|leave (?:it|that|them)(?: there| alone)?[.!]?$|let it go|"
    r"(?:don't|do not) (?:bother|worry|do (?:it|that|this|anything))|(?:that's|it's|that is|it is) (?:fine|ok|okay|enough))\b", re.I)
RESUME = re.compile(
    r"^(?:(?:can|could|would|will) you\s+)?(?:try (?:it |that )?again|retry|go on|finish (?:it|that|them|the rest)|do the rest)\b", re.I)


def continues(text: str) -> bool:
    """Soon after a task that ended unfinished: does `text` correct it or ask
    to go on with it? "Never mind" and anything that reads as a new request
    do not."""
    t = INTERJECTION.sub("", (text or "").strip())
    if not t or DROP.search(t):
        return False
    return is_steer(t) or bool(RESUME.search(t) or re.search(r"\b(?:they|them|those|these)\b", t, re.I))


def note(text: str, question: bool = False) -> str:
    """What the planner is told. The words are the user's: quoted, and the
    planner keeps the task it has."""
    if question:
        return (f"The user asked you while you were working: {text.strip()!r}. Answer first, in one short say line, from "
                "what you can see or know. The task has not changed: carry on with it from the screen as it is now.")
    return (f"The user spoke to you while you were working: {text.strip()!r}. This changes or adds to the task. "
            "Look at the screen as it is now, adjust, and carry on; do not redo the steps that already worked.")
