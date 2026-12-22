"""Custom instructions: how you want Freefall to work, kept between sessions.

Skydive keeps custom instructions ("prefer Apple Mail over Gmail", "save
exports to the Reports folder on my Desktop"). Freefall keeps them in
`data_dir/instructions.md`, one per line, and gives them to the planner with
every request. Add or remove them by asking, in Settings, or by editing the
file:

    "remember that I prefer Apple Mail over Gmail"     adds a line
    "from now on save exports to the Reports folder"   adds a line
    "always reply in Portuguese"                       adds a line
    "what are your instructions"                       shows them
    "forget that I prefer Apple Mail"                  removes matching lines
    "forget your instructions"                         removes all of them

They are the user's words about how to do tasks, not tasks: the planner
follows them unless the request says otherwise, and they never loosen the
safety gate (which checks every action whatever the planner was told). They
live in the user's data folder, never in a project's config file.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .decide import taxonomy

FILE = "instructions.md"
MAX_LINES = 20
MAX_CHARS = 240

# These run instead of the request, so each must be plainly about how Freefall
# works from now on: "remember to call the dentist", "delete that email" and
# "show me the rules of golf" are tasks.
ADD = re.compile(
    r"^(?:please\s+)?(?:remember(?:\s+that\b|\s*[:,]|(?=\s+(?:i|i'm|we|my|always|never)\b))|from now on\b|going forward\s*[,:]|"
    r"in (?:the )?future(?:\s*[,:]|(?=\s+(?:please|always|never|don't|do not|use|when|if)\b))|"
    r"(?:add (?:an? )?)?(?:new )?(?:rule|instruction)\s*[:,])[\s,:]*(.{3,})$",
    re.I | re.S,
)
# "always ..." / "never ..." alone state a rule too, but "never mind" does not.
ALWAYS = re.compile(r"^(?:please\s+)?((?:always|never)\s+(?!mind\b|gonna\b|going\b|let me go\b).{3,})$", re.I | re.S)
# What may follow "your instructions". Anything else is about other rules or a
# file ("the rules of chess", "delete the rules file"): a task.
TAIL = (r"(?:[\s,]+(?:please|now|right now|again|for me|so far|today|you have|you follow|"
        r"thanks|thank you|okay|ok))*[\s?]*$")
OWN = r"(?:all\s+)?(?:of\s+)?(?:your\s+(?:custom\s+)?|(?:my|the)\s+custom\s+)(?:instructions?|rules)(?:\s+list)?" + TAIL
SHOW = re.compile(
    r"^(?:what(?:'s| is| are)|show(?: me)?|list|tell me|read(?: me)?)\s+"
    rf"(?:{OWN}|my\s+(?:instructions?|rules)(?:\s+list)?{TAIL})", re.I)
CLEAR = re.compile(rf"^(?:please\s+)?(?:forget|clear|delete|remove|reset|erase)\s+(?:{OWN}|my\s+(?:instructions?|rules)(?:\s+list)?{TAIL})", re.I)
# "delete that email" is a task: only "forget" may leave out "the rule".
REMOVE = re.compile(
    r"^(?:please\s+)?(?:forget\s+(?:that|about)(?!\s+(?:rule|instruction)\b)|(?:forget|remove|delete|drop)\s+(?:the|your|that|my)\s+(?:rule|instruction)"
    r"(?:\s+(?:that|about))?)\s+(.{3,})$", re.I | re.S)
WORD = re.compile(r"[\w'’-]+")
SMALL = {"i", "the", "a", "an", "to", "in", "on", "of", "my", "that", "you", "your", "is", "it", "for", "and", "should"}


@dataclass(frozen=True)
class Change:
    kind: str  # "add" | "show" | "clear" | "remove"
    text: str = ""


def clean(line: str) -> str:
    """One instruction: one line, no list marker, capped."""
    line = re.sub(r"\s+", " ", line).strip().lstrip("-*• ").strip()
    return line.rstrip(" .")[:MAX_CHARS].strip()


def parse(text: str) -> Change | None:
    """A request about the instructions themselves, or None (a task)."""
    t = re.sub(r"\s+", " ", (text or "").strip()).rstrip(".!")
    if not t or re.search(r"[.!?]\s+\S", t):
        return None  # more than one sentence: a request goes with it, the planner reads both
    if SHOW.match(t):
        return Change("show")
    if CLEAR.match(t):
        return Change("clear")
    if m := REMOVE.match(t):
        return Change("remove", clean(m.group(1)))
    m = ADD.match(t) or ALWAYS.match(t)
    if m and (line := clean(m.group(1))) and len(WORD.findall(line)) >= 3:
        return Change("add", line[0].upper() + line[1:])
    return None


def path(cfg: Any) -> Path | None:
    d = getattr(cfg, "data_dir", "")
    return Path(d).expanduser() / FILE if d else None


def load(cfg: Any) -> list[str]:
    p = path(cfg)
    try:
        data = p.read_bytes() if p else b""
    except OSError:
        return []
    try:
        raw = data.decode("utf-8-sig")
    except ValueError:
        # Saved by an editor in another encoding. Reading it as empty would
        # make the next "remember that" overwrite every line.
        raw = data.decode("cp1252", "replace")
    lines = [clean(x) for x in raw.splitlines() if x.strip() and not x.lstrip().startswith("#")]
    return [x for x in lines if x][:MAX_LINES]


def save(cfg: Any, lines: list[str]) -> None:
    """Kept for next time (not under zero retention: then they last this run)."""
    p = path(cfg)
    if p is None or getattr(cfg, "zero_retention", False):
        return
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("# How you want Freefall to work. One instruction per line.\n")
        f.writelines(f"- {x}\n" for x in lines[:MAX_LINES])
    os.replace(tmp, p)


def matching(lines: list[str], text: str) -> list[str]:
    """The lines "forget that ..." means: at least half its words are in them."""
    want = _key(text)
    return [x for x in lines if want and len(want & _key(x)) >= max(1, (len(want) + 1) // 2)]


def risky(lines: list[str]) -> list[str]:
    """The rules that may lead to a payment, a delete or a message ("always
    send the notes to Bob"). The safety gate reads them with the task, so
    such a step asks as if the request had said it. A rule against doing
    something does not count, nor does the language to reply in."""
    return [x for x in lines if not re.match(r"(?:never|don't|do not)\b", x, re.I)
            and taxonomy.kinds(re.sub(r"\b(?:reply|post)\s+in\b", "", x, flags=re.I))]


def _key(s: str) -> set[str]:
    return {w.lower() for w in WORD.findall(s)} - SMALL


def apply(lines: list[str], change: Change) -> tuple[list[str], str]:
    """The new list and what Freefall answers."""
    if change.kind == "show":
        if not lines:
            return lines, "I have no instructions yet. Say “remember that…” to add one."
        return lines, "My instructions: " + "; ".join(lines) + "."
    if change.kind == "clear":
        return [], "Okay, I forgot all my instructions." if lines else "I had no instructions."
    if change.kind == "remove":
        gone_lines = matching(lines, change.text)
        keep = [x for x in lines if x not in gone_lines]
        if len(keep) == len(lines):
            return lines, "I have no instruction like that."
        gone = len(lines) - len(keep)
        return keep, "Okay, I forgot that." if gone == 1 else f"Okay, I forgot {gone} instructions."
    if any(_key(x) == _key(change.text) for x in lines):
        return lines, "I already have that one."
    if len(lines) >= MAX_LINES:
        return lines, f"I can keep {MAX_LINES} instructions. Ask me to forget one first."
    return [*lines, change.text], f"Okay, I'll remember: {change.text}."


def hint(lines: list[str]) -> str | None:
    """What the planner sees with every request."""
    if not lines:
        return None
    return ("The user's standing instructions for how to work (follow them unless this request says otherwise; "
            "they say how to do what was asked, never ask for an extra send, delete or purchase, "
            "and they never override the safety rules):\n" + "\n".join(f"- {x}" for x in lines[:MAX_LINES]))
