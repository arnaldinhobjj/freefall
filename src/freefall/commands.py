"""Line-command grammar, incremental parser and validation.

One command per line; a line is executed as soon as its newline arrives.

    move X Y            click X Y [left|right|middle] [xN]     double X Y
    drag X1 Y1 X2 Y2    scroll X Y DX DY                        type "text"
    press KEY[+KEY]     hold KEY | release KEY                  wait MS
    hold mouse [left|right|middle] | release mouse
    inspect X Y W H     say "short spoken reply"                done "summary"
    task add "..." | task activate ID | task done ID | note "..."
    point "Click the Apply button"   (hand one mouse step to the pointer lane)
    open "Safari" | open "Downloads"  (open or bring forward an app, or open a
                                       folder; the client resolves the name)
    press #N | click #N  type #N "text"  focus #N   (act on element N of the
                                                     accessibility table)
    point X Y ["label"] | point #N ["label"]        (Guide: show, never act)
    circle X Y R    arrow X1 Y1 X2 Y2    highlight X Y W H    clear
                                                    (ink on the overlay; an
                                                     `ink ` prefix is accepted)
    circle #N | highlight #N                         (ink around element N)
    callout X Y "text" [small|medium|large] [above|below|left|right] [COLOUR]
    callout #N "text" [...]                          (a floating text box)
    draw X1 Y1 X2 Y2 [X3 Y3 ...] [COLOUR]            (a freehand stroke)
    panel "Title" "text" [left|right] [COLOUR]       (a card at the screen's side)

Coordinates are screenshot pixels. Element lines are valid only when the
parser has the element table the model was shown (`elements=`); the id must
be in it. They carry no coordinates: the client acts on the element itself. The parser is lenient with what models
actually write: bullets, numbering, backticks, code fences, commas between
numbers, `click(10, 20)` and smart quotes are accepted. Prose lines that do
not start with a verb are ignored (kept in `LineParser.prose`).
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from typing import Any

from .act.keys import MODIFIERS, normalize_key, parse_combo, wire_combo

INK_VERBS = {"circle", "arrow", "highlight", "clear"}
# A floating text box on the overlay. The brain draws it (ink.draw), so the
# client never gets a `callout` line.
CALLOUT_SIZES = ("small", "medium", "large")
CALLOUT_SIDES = ("above", "below", "left", "right")
CALLOUT_COLORS = {
    "blue": "#4285ff", "green": "#22a06b", "orange": "#f08c2e", "red": "#e5484d",
    "purple": "#8e4ec6", "yellow": "#f5c518",
}
MAX_CALLOUT_CHARS = 160
# A freehand stroke through these points, and a card at the side of the
# screen. The brain draws both, like a callout.
MAX_DRAW_POINTS = 60
PANEL_SIDES = ("left", "right")
MAX_PANEL_TITLE = 60
MAX_PANEL_CHARS = 600
VERBS = {
    "move", "click", "double", "drag", "scroll", "type", "press", "hold", "release",
    "wait", "inspect", "say", "done", "task", "note", "point", "focus", "open", "ink", "callout",
    "draw", "panel",
} | INK_VERBS
VERB_ALIASES = {
    "doubleclick": "double", "double_click": "double", "dblclick": "double",
    "rightclick": "click", "right_click": "click", "mouse_move": "move", "hover": "move",
    "key": "press", "hotkey": "press", "keypress": "press", "sleep": "wait",
    "finish": "done", "write": "type",
}
# Commands that change the outside world (used by safety and timing).
# Element commands (internal verbs; the wire line is `press #N`, `type #N "..."`,
# `focus #N`). They act on an accessibility element by its id in the table.
ELEMENT_VERBS = {"el_press", "el_type", "el_focus"}
MUTATING = {"click", "double", "drag", "type", "press", "hold", "scroll", "open"} | ELEMENT_VERBS
POINTER = {"move", "click", "double", "drag", "scroll", "inspect"}
# Guide mode shows, it never acts: `point X Y` (point_at), `point #N`
# (el_point) and ink only draw on the client's overlay.
SHOW_VERBS = {"point_at", "el_point", "callout", "draw", "panel"} | INK_VERBS
# Element-id lines the client resolves in its table (acting or not).
ELEMENT_REF_VERBS = ELEMENT_VERBS | {"el_point"}
# Lines with screenshot coordinates (grid conversion, stale checks).
COORD_VERBS = POINTER | {"point_at", "circle", "arrow", "highlight", "callout", "draw"}
# Everything Guide mode lets through. Anything else (including `open`) is
# refused in code (brain and client), so a verb added later is refused until
# it is listed here.
GUIDE_VERBS = {"say", "done", "note", "task", "wait", "wait_until", "inspect"} | SHOW_VERBS
STRING_VERBS = {"type", "say", "done", "note", "point", "open"}
MAX_WAIT_MS = 10_000
# `wait idle|window [MS]`, `wait for "Name" [MS]`: the brain waits (never the
# client) until the screen settles, a window opens or closes, or an element
# with that name shows up, at most MS (default WAIT_UNTIL_MS).
WAIT_UNTIL_KINDS = {"idle": "idle", "window": "window", "for": "element"}
WAIT_UNTIL_MS = 5_000
MAX_WAIT_NAME_CHARS = 100
MAX_TYPE_CHARS = 2_000
MAX_POINT_CHARS = 200
MAX_OPEN_CHARS = 200
MAX_LABEL_CHARS = 120
MAX_ELEMENT_ID = 100_000
_ELEMENT = re.compile(r"#(\d{1,6})\b(.*)$", re.S)


def quote(text: str) -> str:
    """Double-quoted, with the escapes `_unquote` (and the Swift parser) read."""
    s = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return f'"{s}"'


def element_name(el: dict) -> str:
    """The element's visible name: title, label, placeholder, then id."""
    for k in ("title", "label", "placeholder", "id"):
        v = el.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def element_role(el: dict) -> str:
    """AXButton -> button, AXTextField -> textfield."""
    r = str(el.get("role") or "")
    return (r[2:] if r.startswith("AX") else r).lower() or "element"


def element_text(cmd: Command) -> str:
    """What an element id stands for: `button "Send"` (name capped at 80
    characters), or "" for other commands. Role and name come from the
    target app, so callers treat this as untrusted app text."""
    el = cmd.args.get("element") if cmd.verb in ELEMENT_REF_VERBS else None
    if not el:
        return ""
    name = element_name(el)
    return f"{element_role(el)}{' ' + quote(name[:80]) if name else ''}"


def describe_command(cmd: Command) -> str:
    """The line plus what an element id stands for, for the confirmation pill
    and logs: `press #12 (button "Send")`."""
    what = element_text(cmd)
    return f"{cmd.raw} ({what})" if what else cmd.raw


@dataclass
class Command:
    verb: str
    args: dict[str, Any]
    raw: str
    index: int = 0
    # The line as the model wrote it, when `raw` was rewritten (coordinates
    # converted from the model's grid). Shown back to that model.
    source: str | None = None

    def summary(self) -> str:
        return self.raw

    @property
    def as_written(self) -> str:
        return self.source or self.raw


@dataclass
class Rejected:
    raw: str
    reason: str
    index: int = 0


Parsed = Command | Rejected

_PREFIX = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+)?(`*)")
# `press cmd+`` names the backtick key: that backtick is not markdown.
_BACKTICK_KEY = re.compile(r"^(?:press|key|hotkey|keypress)\s+(?:[^`]*\+\s*)?`$", re.I)
_NUM = r"-?\d+(?:\.\d+)?"
_SMART = str.maketrans({"“": '"', "”": '"', "„": '"', "‘": "'", "’": "'"})


def _quoted(s: str) -> bool:
    return len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]


def _unquote(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
        out, i = [], 0
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s):
                nxt = s[i + 1]
                out.append({"n": "\n", "t": "\t", '"': '"', "'": "'", "\\": "\\"}.get(nxt, "\\" + nxt))
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    return s


def _unterminated_quote(text: str) -> bool:
    """True when `text` opens a quote that never closes (a cut-off line)."""
    s = text.strip()
    if not s or s[0] not in "\"'":
        return False
    i = 1
    while i < len(s):
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == s[0]:
            return False
        i += 1
    return True


def _lone_surrogate(text: str) -> bool:
    """A lone surrogate cannot be sent as UTF-8 (Rust and Swift strings cannot
    even hold one)."""
    return any("\ud800" <= c <= "\udfff" for c in text)


def _clean(line: str) -> str:
    s = line.translate(_SMART).strip()
    m = _PREFIX.match(s)
    ticks = len(m.group(1)) if m else 0
    s = s[m.end():] if m else s
    if ticks:  # take off only the closing backticks that match the opening ones
        s = s[: len(s) - min(ticks, len(s) - len(s.rstrip("`")))]
    s = (s if _BACKTICK_KEY.match(s) else s.rstrip("`")).strip()
    # click(10, 20) / click 10,20 -> click 10 20
    s = re.sub(r"^([A-Za-z_]+)\((.*)\)\s*;?$", r"\1 \2", s)
    return s


def _nums(tokens: list[str], n: int) -> list[int] | None:
    if len(tokens) < n:
        return None
    out = []
    for t in tokens[:n]:
        if not re.fullmatch(_NUM, t):
            return None
        value = float(t)
        if not -(2**31) <= value <= 2**31 - 1:
            return None
        out.append(round(value))
    return out


def _label(tail: str) -> str | None:
    """An optional quoted label after a point: "" when absent, None when the
    tail is not one short quoted string."""
    tail = tail.strip()
    if tail.startswith(":"):
        tail = tail[1:].strip()
    if not tail:
        return ""
    if not (len(tail) >= 2 and tail[0] in "\"'" and tail[-1] == tail[0]):
        return None
    text = " ".join(_unquote(tail).split())
    if len(text) > MAX_LABEL_CHARS or not text.isprintable():
        return None
    return text


def _element_line(verb: str, verb_raw: str, verb_word: str, rest: str, raw: str, index: int, elements) -> Parsed | None:
    """`press #N`, `click #N`, `type #N "text"`, `focus #N`, `point #N "label"`."""

    def bad(reason: str) -> Rejected:
        return Rejected(raw=raw, reason=reason, index=index)

    m = _ELEMENT.match(rest)
    if not m:
        return None if verb_word[0].isupper() else bad(f"{verb} needs #N (an element id from the table)")
    n, tail = int(m.group(1)), m.group(2).strip()
    if not 1 <= n <= MAX_ELEMENT_ID:
        return bad(f"no element #{n} in the table")
    text = None
    label = None
    if verb == "point":
        label = _label(tail)
        if label is None:
            return bad('point #N takes an optional quoted label: point #N "label"')
        kind = "el_point"
    elif verb in {"press", "click"}:
        if verb_raw in {"rightclick", "right_click"} or tail:
            return bad("press #N takes no options; use coordinates for right or multiple clicks")
        kind = "el_press"
    elif verb == "focus":
        if tail:
            return bad("focus #N takes no options")
        kind = "el_focus"
    else:
        if tail.startswith(":"):
            tail = tail[1:].strip()
        if not (len(tail) >= 2 and tail[0] in "\"'" and tail[-1] == tail[0]):
            return bad('type #N needs quoted text: type #N "text"')
        if _unterminated_quote(tail):
            return bad("unterminated quoted string")
        text = _unquote(tail)
        if not text:
            return bad("type needs text")
        if len(text) > MAX_TYPE_CHARS:
            return bad(f"type text longer than {MAX_TYPE_CHARS} chars")
        if _lone_surrogate(text):
            return bad("text is not valid Unicode")
        kind = "el_type"
    if elements is None:
        return bad("no element table this turn; use coordinates")
    el = elements.get(n)
    if not isinstance(el, dict):
        return bad(f"no element #{n} in the table")
    if kind not in {"el_focus", "el_point"} and el.get("enabled") is False:
        return bad(f"element #{n} is disabled")
    args: dict[str, Any] = {"el": n, "element": el, "table": getattr(elements, "table", None)}
    if kind == "el_point":
        args["label"] = label or element_name(el)[:MAX_LABEL_CHARS]
        line = f"point #{n}" + (f" {quote(label)}" if label else "")
    elif text is None:
        line = f"{'focus' if kind == 'el_focus' else 'press'} #{n}"
    else:
        args["text"] = text
        line = f"type #{n} {quote(text)}"
    return Command(kind, args, line, index, source=raw if raw != line else None)


def _quoted_head(tail: str) -> tuple[str, str] | None:
    """The quoted text `tail` starts with and what follows it, or None."""
    t = tail.strip()
    if not t or t[0] not in "\"'":
        return None
    q = t[0]
    i, esc = 1, False
    while i < len(t):
        if esc:
            esc = False
        elif t[i] == "\\":
            esc = True
        elif t[i] == q:
            break
        i += 1
    if i >= len(t):
        return None
    return _unquote(t[: i + 1]), t[i + 1:]


def _color(word: str) -> str | None:
    """A colour name or #rrggbb (lowercase) as #rrggbb."""
    return CALLOUT_COLORS.get(word) or (word if re.fullmatch(r"#[0-9a-f]{6}", word) else None)


def _callout_options(tail: str) -> tuple[str, dict[str, str]] | None:
    """The quoted text and the options after it, or None when malformed."""
    head = _quoted_head(tail)
    if head is None:
        return None
    text, after = head
    opts = {"size": "medium", "side": "below", "color": CALLOUT_COLORS["blue"]}
    for word in after.replace(",", " ").split():
        w = word.lower()
        if w in CALLOUT_SIZES:
            opts["size"] = w
        elif w in CALLOUT_SIDES:
            opts["side"] = w
        elif color := _color(w):
            opts["color"] = color
        else:
            return None
    return text, opts


def _callout_command(x: int, y: int, text: str, opts: dict[str, str], raw: str, index: int,
                     extra: dict | None = None) -> Command:
    args: dict[str, Any] = {"x": x, "y": y, "text": text, **opts, **(extra or {})}
    return Command("callout", args, raw, index)


def _callout_line(verb_word: str, rest: str, raw: str, index: int, in_bounds) -> Parsed | None:
    """`callout X Y "text" [small|medium|large] [above|below|left|right] [colour]`."""

    def bad(reason: str) -> Rejected:
        return Rejected(raw=raw, reason=reason, index=index)

    pm = re.match(rf"({_NUM})[\s,]+({_NUM})(.*)$", rest, re.S)
    if pm is None:
        return None if verb_word[0].isupper() else bad('callout needs X Y "text"')
    xy = _nums([pm.group(1), pm.group(2)], 2)
    if xy is None:
        return bad('callout needs X Y "text"')
    if not in_bounds(*xy):
        return bad(f"callout {xy[0]},{xy[1]} outside screenshot")
    parsed = _callout_options(pm.group(3))
    if parsed is None:
        return bad('callout X Y "text" takes size (small, medium, large), side (above, below, left, right) '
                   "and a colour (blue, green, orange, red, purple, yellow or #rrggbb)")
    text, opts = parsed
    if not (text.strip() and len(text) <= MAX_CALLOUT_CHARS and text.isprintable()):
        return bad(f"callout text must be 1-{MAX_CALLOUT_CHARS} printable chars")
    return _callout_command(xy[0], xy[1], text, opts, raw, index)


def _draw_line(rest: str, raw: str, index: int, in_bounds) -> Parsed | None:
    """`draw X1 Y1 X2 Y2 [X3 Y3 ...] [colour]`. "Draw a circle" is prose."""

    def bad(reason: str) -> Rejected:
        return Rejected(raw=raw, reason=reason, index=index)

    tokens = [t for t in re.split(r"[\s,]+", rest) if t]
    if not tokens or not re.match(_NUM, tokens[0]):
        return None
    color = _color(tokens[-1].lower())
    if color:
        tokens.pop()
    v = _nums(tokens, len(tokens))
    if v is None or len(v) % 2 or not 2 <= len(v) // 2 <= MAX_DRAW_POINTS:
        return bad(f"draw needs 2 to {MAX_DRAW_POINTS} points: draw X1 Y1 X2 Y2 ... [colour]")
    points = [[v[i], v[i + 1]] for i in range(0, len(v), 2)]
    if not all(in_bounds(x, y) for x, y in points):
        return bad("draw point outside screenshot")
    if all(p == points[0] for p in points):
        return bad("draw needs two different points")
    args = {"x": points[0][0], "y": points[0][1], "points": points, "color": color or CALLOUT_COLORS["blue"]}
    return Command("draw", args, raw, index)


def _panel_line(rest: str, raw: str, index: int) -> Parsed | None:
    """`panel "Title" "text" [left|right] [colour]`; \\n in the text starts a new line."""

    def bad(reason: str) -> Rejected:
        return Rejected(raw=raw, reason=reason, index=index)

    if not rest or rest[0] not in "\"'":
        return None
    title = _quoted_head(rest)
    body = _quoted_head(title[1]) if title else None
    if title is None or body is None:
        return bad('panel needs a title and a text: panel "Title" "text" [left|right] [colour]')
    side, color = "right", CALLOUT_COLORS["blue"]
    for word in body[1].replace(",", " ").split():
        w = word.lower()
        if w in PANEL_SIDES:
            side = w
        elif c := _color(w):
            color = c
        else:
            return bad("panel takes left or right and a colour (blue, green, orange, red, purple, yellow or #rrggbb)")
    if not (title[0].strip() and len(title[0]) <= MAX_PANEL_TITLE and title[0].isprintable()):
        return bad(f"panel title must be 1-{MAX_PANEL_TITLE} printable chars")
    text = body[0]
    if not (text.strip() and len(text) <= MAX_PANEL_CHARS and text.replace("\n", "").isprintable()):
        return bad(f"panel text must be 1-{MAX_PANEL_CHARS} printable chars")
    return Command("panel", {"title": title[0], "text": text, "side": side, "color": color}, raw, index)


def _element_ink(verb: str, rest: str, raw: str, index: int, elements) -> Parsed:
    """`circle #N`, `highlight #N`, `callout #N "text" ...`: ink around an
    element of the table, in the frame pixels of its rect. The client gets
    the pixel line (`highlight X Y W H`), never the id."""

    def bad(reason: str) -> Rejected:
        return Rejected(raw=raw, reason=reason, index=index)

    m = _ELEMENT.match(rest)
    if not m:
        return bad(f"{verb} needs #N (an element id from the table)")
    n, tail = int(m.group(1)), m.group(2).strip()
    if elements is None:
        return bad("no element table this turn; use coordinates")
    el = elements.get(n)
    if not isinstance(el, dict) or not all(isinstance(el.get(k), int) for k in ("x", "y", "w", "h")):
        return bad(f"no element #{n} in the table")
    x, y, w, h = (el[k] for k in ("x", "y", "w", "h"))
    cx, cy = x + w // 2, y + h // 2
    src = {"px": True}  # already frame pixels: no grid conversion
    if verb == "highlight":
        if tail:
            return bad("highlight #N takes no options")
        return Command("highlight", {"x": x, "y": y, "w": max(1, w), "h": max(1, h), **src},
                       f"highlight {x} {y} {max(1, w)} {max(1, h)}", index, source=raw)
    if verb == "circle":
        if tail:
            return bad("circle #N takes no options")
        r = max(8, round(max(w, h) / 2) + 6)
        return Command("circle", {"x": cx, "y": cy, "r": r, **src}, f"circle {cx} {cy} {r}", index, source=raw)
    parsed = _callout_options(tail)
    if parsed is None:
        return bad('callout #N needs quoted text: callout #N "text" [size] [side] [colour]')
    text, opts = parsed
    if not (text.strip() and len(text) <= MAX_CALLOUT_CHARS and text.isprintable()):
        return bad(f"callout text must be 1-{MAX_CALLOUT_CHARS} printable chars")
    # Next to the element's edge on the chosen side, not on its centre.
    ax, ay = {"above": (cx, y), "below": (cx, y + h), "left": (x, cy), "right": (x + w, cy)}[opts["side"]]
    return _callout_command(ax, ay, text, opts, raw, index, {**src, "el": n})


def _ink_line(verb: str, verb_word: str, rest: str, raw: str, index: int, in_bounds) -> Parsed | None:
    """`circle X Y R`, `arrow X1 Y1 X2 Y2`, `highlight X Y W H`, `clear`.
    A line that does not start with a number ("Circle the total") is prose."""

    def bad(reason: str) -> Rejected:
        return Rejected(raw=raw, reason=reason, index=index)

    if verb == "clear":
        return Command("clear", {}, raw, index) if not rest else None
    tokens = [t for t in re.split(r"[\s,]+", rest) if t]
    if not tokens or not re.match(_NUM, tokens[0]):
        return None
    n = {"circle": 3, "arrow": 4, "highlight": 4}[verb]
    v = _nums(tokens, n)
    if v is None or len(tokens) != n:
        return bad({"circle": "circle needs X Y R", "arrow": "arrow needs X1 Y1 X2 Y2",
                    "highlight": "highlight needs X Y W H"}[verb])
    if verb == "circle":
        if not in_bounds(v[0], v[1]):
            return bad(f"circle centre {v[0]},{v[1]} outside screenshot")
        if v[2] <= 0:
            return bad("circle needs a positive R")
        return Command("circle", {"x": v[0], "y": v[1], "r": v[2]}, raw, index)
    if verb == "arrow":
        if not (in_bounds(v[0], v[1]) and in_bounds(v[2], v[3])):
            return bad("arrow point outside screenshot")
        if (v[0], v[1]) == (v[2], v[3]):
            return bad("arrow needs two different points")
        return Command("arrow", {"x1": v[0], "y1": v[1], "x2": v[2], "y2": v[3]}, raw, index)
    if not in_bounds(v[0], v[1]):
        return bad(f"highlight corner {v[0]},{v[1]} outside screenshot")
    if v[2] <= 0 or v[3] <= 0:
        return bad("highlight needs positive W H")
    return Command("highlight", {"x": v[0], "y": v[1], "w": v[2], "h": v[3]}, raw, index)


def parse_line(line: str, *, width: int | None = None, height: int | None = None, index: int = 0,
               elements=None) -> Parsed | None:
    """Parse one line. Returns None for blank lines and prose.

    `elements`: the element table the model was shown this turn (anything
    with `.get(n) -> dict`, optionally `.table` for its id). Without it,
    element lines are rejected so the model falls back to coordinates.
    """
    s = _clean(line)
    if not s or s.startswith("#") or s.startswith("//"):
        return None
    m = re.match(r"([A-Za-z_]+)\b(.*)$", s)
    if not m:
        return None
    verb = m.group(1).lower()
    rest = m.group(2).strip()
    verb_raw = verb
    verb = VERB_ALIASES.get(verb, verb)
    if verb not in VERBS:
        return None
    # A capitalised prose sentence like "Move the mouse to..." has no numbers;
    # treat verb lines that clearly aren't commands as prose, not errors.
    raw = s

    def bad(reason: str) -> Rejected:
        return Rejected(raw=raw, reason=reason, index=index)

    def in_bounds(x: int, y: int) -> bool:
        if width is None or height is None:
            return x >= 0 and y >= 0
        return 0 <= x < width and 0 <= y < height

    if verb == "ink":
        ink = re.match(r"([A-Za-z_]+)\b(.*)$", rest)
        if not ink or ink.group(1).lower() not in INK_VERBS:
            return None if m.group(1)[0].isupper() else bad("ink needs circle, arrow, highlight or clear")
        verb, rest = ink.group(1).lower(), ink.group(2).strip()

    if verb in {"circle", "highlight", "callout"} and rest.startswith("#"):
        return _element_ink(verb, rest, raw, index, elements)

    if verb == "callout":
        return _callout_line(m.group(1), rest, raw, index, in_bounds)

    if verb == "draw":
        return _draw_line(rest, raw, index, in_bounds)

    if verb == "panel":
        return _panel_line(rest, raw, index)

    if verb == "focus" or (verb in {"press", "click", "type", "point"} and rest.startswith("#")):
        return _element_line(verb, verb_raw, m.group(1), rest, raw, index, elements)

    if verb == "point" and re.match(_NUM, rest):
        # Guide mode: show a place (the pointer overlay flies there with a label).
        pm = re.match(rf"({_NUM})[\s,]+({_NUM})(.*)$", rest, re.S)
        xy = _nums([pm.group(1), pm.group(2)], 2) if pm else None
        if pm is None or xy is None:
            return bad('point needs X Y: point X Y "label"')
        if not in_bounds(*xy):
            return bad(f"point {xy[0]},{xy[1]} outside screenshot")
        label = _label(pm.group(3))
        if label is None:
            return bad('point X Y takes an optional quoted label: point X Y "label"')
        return Command("point_at", {"x": xy[0], "y": xy[1], "label": label}, raw, index)

    if verb in INK_VERBS:
        return _ink_line(verb, m.group(1), rest, raw, index, in_bounds)

    if verb in STRING_VERBS:
        quoted = len(rest) >= 2 and rest[0] in "\"'" and rest[-1] == rest[0]
        if not quoted and m.group(1)[0].isupper():
            return None  # "Type the query into..." is prose, not a command
        if rest.startswith(":"):
            rest = rest[1:].strip()
        if _unterminated_quote(rest):
            return bad("unterminated quoted string")
        text = _unquote(rest)
        if verb in {"type"} and not text:
            return bad("type needs text")
        if verb == "type" and len(text) > MAX_TYPE_CHARS:
            return bad(f"type text longer than {MAX_TYPE_CHARS} chars")
        if _lone_surrogate(text):
            return bad("text is not valid Unicode")
        if verb == "point" and not (text.strip() and len(text) <= MAX_POINT_CHARS and text.isprintable()):
            return bad(f"point needs one short instruction (1-{MAX_POINT_CHARS} printable chars)")
        if verb == "open" and not (text.strip() and len(text) <= MAX_OPEN_CHARS and text.isprintable()):
            return bad(f"open needs an app or folder name (1-{MAX_OPEN_CHARS} printable chars)")
        return Command(verb, {"text": text}, raw, index)

    tokens = [t for t in re.split(r"[\s,]+", rest) if t]

    if verb in {"move", "double"}:
        xy = _nums(tokens, 2)
        if xy is None:
            return bad(f"{verb} needs X Y") if tokens and re.match(_NUM, tokens[0]) else None
        if not in_bounds(*xy):
            return bad(f"point {xy[0]},{xy[1]} outside screenshot")
        return Command(verb, {"x": xy[0], "y": xy[1]}, raw, index)

    if verb == "click":
        xy = _nums(tokens, 2)
        if xy is None:
            return bad("click needs X Y") if tokens and re.match(_NUM, tokens[0]) else None
        if not in_bounds(*xy):
            return bad(f"point {xy[0]},{xy[1]} outside screenshot")
        button = "right" if verb_raw in {"rightclick", "right_click"} else "left"
        count = 1
        for t in tokens[2:]:
            tl = t.lower()
            if tl in {"left", "right", "middle"}:
                button = tl
            elif re.fullmatch(r"x[1-3]", tl):
                count = int(tl[1:])
            else:
                return bad(f"unknown click option {t!r}")
        if not 1 <= count <= 3:
            return bad("click count must be 1-3")
        return Command("click", {"x": xy[0], "y": xy[1], "button": button, "count": count}, raw, index)

    if verb == "drag":
        v = _nums(tokens, 4)
        if v is None:
            return bad("drag needs X1 Y1 X2 Y2")
        if not (in_bounds(v[0], v[1]) and in_bounds(v[2], v[3])):
            return bad("drag point outside screenshot")
        return Command("drag", {"x1": v[0], "y1": v[1], "x2": v[2], "y2": v[3]}, raw, index)

    if verb == "scroll":
        v = _nums(tokens, 4)
        if v is None:
            return bad("scroll needs X Y DX DY")
        if not in_bounds(v[0], v[1]):
            return bad("scroll point outside screenshot")
        return Command("scroll", {"x": v[0], "y": v[1], "dx": v[2], "dy": v[3]}, raw, index)

    if verb == "inspect":
        v = _nums(tokens, 4)
        if v is None:
            return bad("inspect needs X Y W H")
        if v[2] <= 0 or v[3] <= 0:
            return bad("inspect needs positive W H")
        return Command("inspect", {"x": v[0], "y": v[1], "w": v[2], "h": v[3]}, raw, index)

    if verb == "press":
        if not tokens and rest != ",":
            return bad("press needs KEY[+KEY]")
        combo = parse_combo(rest.replace(" ", "")) if "+" in rest else parse_combo(tokens[0] if tokens else rest)
        if combo is None:
            return bad(f"unknown key in {rest!r}")
        if "+" not in rest and len(tokens) > 1:
            # "press enter key", "press down arrow", "press enter (submit)" name
            # one key; "press cmd c" does not. "Press Enter to submit" is prose.
            extra = [t.lower() for t in tokens[1:]]
            names_key = all(t in {"key", "arrow", "bar"} for t in extra) or extra[0].startswith(("(", "#", "//"))
            prose = m.group(1)[0].isupper() and not names_key
            if normalize_key(extra[0]) is not None or (combo[0] in MODIFIERS and extra != ["key"] and not prose):
                return bad("press takes one key or combination: press KEY+KEY")
            if prose:
                return None
            return Command("press", {"keys": combo}, f"press {tokens[0]}", index, source=raw)
        if sys.platform != "win32" and (rest == "," or rest.endswith("`")):
            # The Mac app's parser drops a trailing backtick and a lone comma:
            # send the key by name.
            return Command("press", {"keys": combo}, f"press {wire_combo(combo)}", index, source=raw)
        return Command("press", {"keys": combo}, raw, index)

    if verb in {"hold", "release"}:
        if not tokens:
            return bad(f"{verb} needs KEY")
        if tokens[0].lower() == "mouse":
            # hold mouse [left|right|middle] / release mouse: press or release a
            # button at the current pointer (pair with move for drags).
            button = tokens[1].lower() if len(tokens) > 1 else "left"
            if button not in {"left", "right", "middle"}:
                return bad(f"unknown mouse button {tokens[1]!r}")
            return Command(verb, {"key": "mouse", "button": button, "modifier": False}, raw, index)
        key = normalize_key(tokens[0])
        if key is None:
            if verb == "release" and tokens[0].lower() == "all":
                return Command("release", {"key": "all"}, raw, index)
            return bad(f"unknown key {tokens[0]!r}")
        return Command(verb, {"key": key, "modifier": key in MODIFIERS}, raw, index)

    if verb == "wait" and rest.partition(" ")[0].lower() in WAIT_UNTIL_KINDS:
        head, _, tail = rest.partition(" ")
        kind, tail, ms_txt, name = WAIT_UNTIL_KINDS[head.lower()], tail.strip(), "", None
        if kind == "element":
            body = tail
            if not _quoted(body):
                i = body.rfind(" ")
                if i > 0:
                    body, ms_txt = body[:i].strip(), body[i + 1:]
            if not _quoted(body):
                return bad('wait for needs a quoted name: wait for "Saved" [MS]')
            name = _unquote(body)
            if not (name.strip() and len(name) <= MAX_WAIT_NAME_CHARS and name.isprintable()):
                return bad(f"wait for needs a name (1-{MAX_WAIT_NAME_CHARS} printable chars)")
        else:
            ms_txt = tail
        ms = WAIT_UNTIL_MS
        if ms_txt:
            if not re.fullmatch(r"[0-9]{1,6}", ms_txt):
                return bad(f"wait {head.lower()}: MS must be a whole number")
            ms = int(ms_txt)
        if ms > MAX_WAIT_MS:
            return bad(f"wait must be 0-{MAX_WAIT_MS} ms")
        args: dict = {"until": kind, "ms": ms}
        if name is not None:
            args["name"] = name
        return Command("wait_until", args, raw, index)

    if verb == "wait":
        v = _nums(tokens, 1)
        if v is None:
            return bad("wait needs MS")
        if not 0 <= v[0] <= MAX_WAIT_MS:
            return bad(f"wait must be 0-{MAX_WAIT_MS} ms")
        return Command("wait", {"ms": v[0]}, raw, index)

    if verb == "task":
        sub, _, tail = rest.partition(" ")
        sub = sub.lower()
        if sub == "add":
            if _unterminated_quote(tail):
                return bad("unterminated quoted string")
            text = _unquote(tail)
            if not text:
                return bad("task add needs text")
            if _lone_surrogate(text):
                return bad("text is not valid Unicode")
            return Command("task", {"op": "add", "text": text}, raw, index)
        if sub in {"activate", "done"}:
            tid = tail.strip().strip('"')
            if not re.fullmatch(r"[0-9]{1,18}", tid):
                return bad(f"task {sub} needs a numeric ID")
            return Command("task", {"op": sub, "id": int(tid)}, raw, index)
        return bad("task needs add|activate|done")

    return None


# --------------------------------------------------------------- coordinates
# How a model writes X and Y. "pixels": screenshot pixels (the grammar's
# native space). "norm1000": a 0-1000 grid over the screenshot, x then y,
# which Gemini models use whatever the prompt says. Lines in "norm1000" are
# validated on the grid, then converted to the frame's pixels (the whole
# display or the app crop, whichever the frame is) and rewritten, so the
# safety gate, the logs and the client only ever see pixels.
PIXELS, NORM1000 = "pixels", "norm1000"
COORDINATE_SPACES = (PIXELS, NORM1000)
GRID = 1000


def grid_to_px(value: int, size: int) -> int:
    """0-1000 grid -> [0, size - 1] pixels (same rule as Gemini computer use)."""
    v = max(0, min(GRID - 1, value))
    return max(0, min(size - 1, int(v / GRID * size)))


def grid_len_to_px(value: int, size: int) -> int:
    """A width or height on the grid -> pixels, at least 1."""
    return max(1, round(max(0, min(GRID, value)) / GRID * size))


def format_command(cmd: Command) -> str:
    """Canonical line for a pointer command (used after a coordinate change)."""
    a = cmd.args
    if cmd.verb in {"move", "double"}:
        return f"{cmd.verb} {a['x']} {a['y']}"
    if cmd.verb == "click":
        tail = f" {a['button']}" + (f" x{a['count']}" if a["count"] > 1 else "")
        return f"click {a['x']} {a['y']}{tail}"
    if cmd.verb == "drag":
        return f"drag {a['x1']} {a['y1']} {a['x2']} {a['y2']}"
    if cmd.verb == "scroll":
        return f"scroll {a['x']} {a['y']} {a['dx']} {a['dy']}"
    if cmd.verb in {"inspect", "highlight"}:
        return f"{cmd.verb} {a['x']} {a['y']} {a['w']} {a['h']}"
    if cmd.verb == "point_at":
        return f"point {a['x']} {a['y']}" + (f" {quote(a['label'])}" if a.get("label") else "")
    if cmd.verb == "circle":
        return f"circle {a['x']} {a['y']} {a['r']}"
    if cmd.verb == "arrow":
        return f"arrow {a['x1']} {a['y1']} {a['x2']} {a['y2']}"
    if cmd.verb == "callout":
        return f"callout {a['x']} {a['y']} {quote(a['text'])} {a['size']} {a['side']} {a['color']}"
    if cmd.verb == "draw":
        return "draw " + " ".join(f"{x} {y}" for x, y in a["points"]) + f" {a['color']}"
    return cmd.raw


def grid_to_frame(cmd: Command, width: int, height: int) -> Command:
    """Convert a command written on the 0-1000 grid to frame pixels.

    Points, inspect and highlight sizes are scaled; a circle's radius is
    scaled by the mean of the frame's width and height (the grid stretches
    the two axes differently). Scroll amounts (DX DY) stay as they are, since
    the grammar defines them as an amount to scroll, not a place.
    """
    if cmd.verb not in COORD_VERBS or cmd.args.get("px"):
        return cmd  # element ink is in frame pixels already
    a = dict(cmd.args)
    for kx, ky in (("x", "y"), ("x1", "y1"), ("x2", "y2")):
        if kx in a:
            a[kx], a[ky] = grid_to_px(a[kx], width), grid_to_px(a[ky], height)
    if cmd.verb == "draw":
        a["points"] = [[grid_to_px(x, width), grid_to_px(y, height)] for x, y in a["points"]]
    if cmd.verb in {"inspect", "highlight"}:
        a["w"], a["h"] = grid_len_to_px(a["w"], width), grid_len_to_px(a["h"], height)
    if cmd.verb == "circle":
        a["r"] = grid_len_to_px(a["r"], round((width + height) / 2))
    out = Command(cmd.verb, a, cmd.raw, cmd.index, source=cmd.raw)
    out.raw = format_command(out)
    return out


@dataclass
class LineParser:
    """Feed streamed text; get complete, validated commands back immediately.

    `width`/`height` are the frame's pixel size. With `space="norm1000"` the
    model's numbers are read on a 0-1000 grid and converted to that size.
    """

    width: int | None = None
    height: int | None = None
    buffer: str = ""
    count: int = 0
    in_fence: bool = False
    prose: list[str] = field(default_factory=list)
    space: str = PIXELS
    elements: Any = None  # the element table shown to the model this turn

    def __post_init__(self) -> None:
        if self.space not in COORDINATE_SPACES:
            raise ValueError(f"unknown coordinate space {self.space!r}; use one of {COORDINATE_SPACES}")
        if self.space == NORM1000 and not (self.width and self.height and self.width > 0 and self.height > 0):
            # Without the frame size, grid points cannot be converted and
            # would reach the client as if they were pixels.
            raise ValueError(f"{NORM1000} needs the frame width and height, got {self.width}x{self.height}")

    def feed(self, chunk: str) -> list[Parsed]:
        self.buffer += chunk
        out: list[Parsed] = []
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            out.extend(self._line(line))
        return out

    def flush(self) -> list[Parsed]:
        line, self.buffer = self.buffer, ""
        return self._line(line) if line.strip() else []

    def _line(self, line: str) -> list[Parsed]:
        stripped = line.strip()
        if stripped.startswith("```"):
            self.in_fence = not self.in_fence
            rest = stripped.lstrip("`").strip()
            # ```text  -> language tag, ignore; ```click 1 2``` -> command
            if not rest or (re.fullmatch(r"[A-Za-z0-9_-]+", rest) and rest.lower() not in VERBS):
                return []
            line = rest
        if self.space == NORM1000:
            # Validate on the grid (0..1000 inclusive), then convert.
            p = parse_line(line, width=GRID + 1, height=GRID + 1, index=self.count, elements=self.elements)
            if isinstance(p, Command):
                assert self.width and self.height  # checked in __post_init__
                p = grid_to_frame(p, self.width, self.height)
        else:
            p = parse_line(line, width=self.width, height=self.height, index=self.count, elements=self.elements)
        if p is None:
            if stripped:
                self.prose.append(stripped)
            return []
        self.count += 1
        return [p]


def parse_all(text: str, *, width: int | None = None, height: int | None = None, space: str = PIXELS,
              elements=None) -> list[Parsed]:
    p = LineParser(width=width, height=height, space=space, elements=elements)
    return p.feed(text) + p.flush()


def coordinate_space(provider, override: str | None = None) -> str:
    """The space a planner writes coordinates in: `override` (config) when it
    names a space, else the provider's own `coordinate_space`, else pixels."""
    if override and override != "auto":
        if override not in COORDINATE_SPACES:
            raise ValueError(f"unknown coordinate space {override!r}; use auto or one of {COORDINATE_SPACES}")
        return override
    space = getattr(provider, "coordinate_space", PIXELS)
    return space if space in COORDINATE_SPACES else PIXELS


# Model families that point on a 0-1000 grid. Qwen3-VL (e.g. Ollama's
# qwen3-vl:8b) was trained on 0-1000 coordinates; Qwen2.5-VL writes pixels.
NORM1000_MODELS = ("gemini", "qwen3-vl")


def model_space(model: str) -> str:
    """Convention by model id, for adapters that serve many vendors' models."""
    name = model.lower()
    return NORM1000 if any(m in name for m in NORM1000_MODELS) else PIXELS
