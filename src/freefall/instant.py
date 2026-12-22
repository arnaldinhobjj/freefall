"""Instant commands: a small English grammar matched before any model call.

    open <app or folder>       -> open "<name>"
    scroll up|down [N]         -> scroll X Y 0 DY   (N notches of 3 lines, default 3)
    next tab | previous tab    -> press control+tab | press control+shift+tab
    zoom in | zoom out         -> press cmd+= | press cmd+-  (control on Windows)
    clear your notes           -> clear   (wipes what Freefall drew; "the
                                  notes" and "clear the screen" too, while
                                  something Freefall drew is still up)
    press <key chord>          -> press <chord>
    click | double click | right click   -> at the pointer
    click|press|tap <name> [button]      -> press #N, when exactly one element
                                  of the app's accessibility table has that
                                  name (needs a client that sends tables);
                                  otherwise the model plans it
    type <text>                -> type "<text>"
    again | a little more      -> within 15 s of a scroll: the same scroll
                                  (a little more: half of it)

A match becomes ordinary command lines. The session runs them through the
safety gate and its mode (dry-run, background, drive) exactly like lines a
model wrote. Anything else, including a phrase that only looks like one of
these ("open the settings and turn on dark mode", "type a reply to Anna"),
returns None and goes to the model as before. No model, network or key is
needed for a match.
"""
from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass

from .act.keys import parse_combo, wire_combo
from .commands import MAX_TYPE_CHARS, quote

REPEAT_WINDOW_S = 15.0
NOTCH_PX = 120  # one scroll notch: 3 lines of 40 px in screenshot space
DEFAULT_NOTCHES = 3
MAX_NOTCHES = 30
MAX_OPEN_CHARS = 60

# Words that make a phrase a task for the model rather than an instant command.
_TASKY = re.compile(r"\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b|[,;:!?]", re.I)
_ARTICLE = re.compile(r"^(a|an|the|my|some|this|that|new)\b", re.I)
_OPEN_NAME = re.compile(r"^[\w .'&+~/-]+$")
# "close all tabs", "exit full screen": a part of an app, not an app to
# quit ("no app or folder by that name").
_PART_OF_APP = re.compile(
    r"^(?:all|every|other|current)\b|^browser$|\b(?:tabs?|windows?|dialog|pop-?up|modal|sidebar"
    r"|(?<!control )panel|menu|document|file|page|full\s*screen)$", re.I)
# "open up Safari", "open the file": not the name of an app or folder.
_NOT_APP = re.compile(r"^up\s|^(?:browser|file|document|page|link|menu)$", re.I)
# "open google.com", "open report.pdf": a site or a file, not an app or a folder.
# Only common endings: apps have dots too (Paint.NET, Battle.net, notepad.exe).
_ADDRESS = re.compile(
    r"^(?!(?:paint|battle)\.net$)[^~/].*\w\.(?:com|org|net|edu|gov|html?|pdf|docx?|xlsx?|pptx?|csv|txt|png|jpe?g|gif"
    r"|mp[34]|mov|zip)$", re.I)
_POLITE = re.compile(r"^(?:please\s+|hey\s+freefall[,\s]+|freefall[,\s]+|can you\s+|could you\s+)+", re.I)
_SCROLL = re.compile(
    r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?|\s+(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$",
    re.I,
)
_TAB = re.compile(r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$", re.I)
_ZOOM = re.compile(r"^zoom\s+(in|out)$", re.I)
# "clear your notes": wipe what Freefall drew. "Remove the highlights" may mean
# the user's own document: that form counts only while Freefall's ink is up
# (`inked`), else it goes to the model. "Close the notes" is the Notes app.
_INK = r"(?:notes?|marks?|drawings?|annotations?|callouts?|arrows?|circles?|highlights?|panels?|labels?)"
_CLEAR_INK = re.compile(
    rf"^(?:clear|remove|hide|erase|close|dismiss)\s+(?:all\s+(?:of\s+)?)?your\s+{_INK}$", re.I)
_CLEAR_SHOWN = re.compile(
    r"^(?:(?:clear|remove|hide|erase|dismiss|close(?!.*\bnotes?$))\s+"
    rf"(?:all|(?:all\s+(?:of\s+)?)?(?:the|those|these))\s+{_INK}|clear\s+(?:the\s+)?screen)$", re.I)
_CLICK = re.compile(r"^(double[\s-]?click|right[\s-]?click|click)(?:\s+(?:here|there|it|that))?$", re.I)
_NAMED = re.compile(r"^(?:click|press|tap|hit)\s+(?:on\s+)?(.+)$", re.I)
# A role word after the name: "click the Save button".
_ROLE_WORD = re.compile(
    r"\s+(button|link|tab|checkbox|check\s+box|menu\s+item|menu|item|icon|field|switch|toggle)$", re.I)
# Roles as the Mac app sends them (AX...) and as the Windows and Linux clients do.
ROLE_HINTS = {
    "button": {"AXButton", "AXMenuButton", "AXPopUpButton", "button"}, "link": {"AXLink", "link"},
    "tab": {"AXTab", "AXRadioButton", "tab"}, "checkbox": {"AXCheckBox", "checkbox"},
    "check box": {"AXCheckBox", "checkbox"}, "switch": {"AXCheckBox", "checkbox"}, "toggle": {"AXCheckBox", "checkbox"},
    "menu item": {"AXMenuItem", "menuitem"}, "menu": {"AXMenuButton", "AXPopUpButton", "AXMenuItem", "menuitem"},
    "field": {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "field", "combobox"},
}
MAX_NAME_WORDS = 6
# By opening quote: another quoted part inside the text ('don't stop' is one text).
_MORE_QUOTES = {'"': re.compile('"'), "“": re.compile("[“”]"), "'": re.compile(r"'\s")}
_REPEAT = re.compile(
    r"^(?:(again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+more|more)"
    r"|((?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$",
    re.I,
)


class InstantError(ValueError):
    """A matched command that cannot run here; the message is for the user."""


@dataclass(frozen=True)
class Intent:
    kind: str  # open | quit | scroll | press | click | type | repeat | named | element | clear
    text: str = ""  # open: the name; type: the text; named: the element's name
    role: str = ""  # named: a role word the user said ("button"), or ""
    element: int = 0  # element: the table id it resolved to
    keys: tuple[str, ...] = ()
    dx: int = 0
    dy: int = 0
    button: str = "left"
    count: int = 1
    scale: float = 1.0  # repeat: 1 = again, 0.5 = a little more


def _clean(text: str) -> str:
    s = text.strip().replace("’", "'")
    s = _POLITE.sub("", s)
    s = re.sub(r"\s+please$", "", s, flags=re.I)
    return s.rstrip(" .!").strip()


def _quoted(s: str) -> str | None:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'“":
        return s[1:-1]
    if len(s) >= 2 and s[0] == "“" and s[-1] == "”":
        return s[1:-1]
    return None


def match(text: str, *, last_scroll: tuple[float, int, int] | None = None, now: float | None = None,
          inked: bool = False) -> Intent | None:
    """The instant command `text` asks for, or None (send it to the model).

    `last_scroll` is (time, dx, dy) of the last scroll that ran in this
    session; "again" and "a little more" match only within 15 s of it.
    `inked`: something Freefall drew is still on the screen.
    """
    if not isinstance(text, str) or "\n" in text.strip() or len(text) > MAX_TYPE_CHARS + 16:
        return None
    s = _clean(text)
    if not s:
        return None
    low = s.lower()
    verb, _, rest = s.partition(" ")
    verb = verb.lower()
    rest = rest.strip()

    if verb == "type" and rest:
        q = _quoted(rest)
        if q is not None:
            if _MORE_QUOTES[rest[0]].search(q):
                return None  # type "hello" and press "enter": two steps, not one text
            body = q
        else:
            # Unquoted: literal text only when it does not read like a task
            # ("type a reply to Anna" goes to the model; quote it to type it).
            body = rest
            if _ARTICLE.match(body) or _TASKY.search(body):
                return None
        if not body or len(body) > MAX_TYPE_CHARS or "\n" in body or not body.isprintable():
            return None
        return Intent("type", text=body)

    # Before "close X" quits an app: "close your panel" is no app.
    if _CLEAR_INK.match(low) or (inked and _CLEAR_SHOWN.match(low)):
        return Intent("clear")

    if verb in ("quit", "close", "exit") and rest:
        # "quit Spotify": bring it to the front, then its own Quit shortcut.
        # Not "close the window / this tab": those stay with the model.
        name = re.sub(r"^(the|my)\s+", "", rest, flags=re.I).strip()
        name = re.sub(r"\s+(app|application)$", "", name, flags=re.I).strip()
        if (
            not name
            or len(name) > MAX_OPEN_CHARS
            or len(name.split()) > 3
            or not _OPEN_NAME.match(name)
            or _ARTICLE.match(name)
            or _TASKY.search(name)
            or _PART_OF_APP.search(name)
            or _ADDRESS.search(name)
            or name.lower() in {"tab", "window", "it", "this", "that", "all", "everything", "freefall",
                                "this tab", "this window", "the window", "tabs", "windows", "app", "the app"}
        ):
            return None
        quit_keys: tuple[str, ...] = ("alt", "f4") if sys.platform == "win32" else ("cmd", "q")
        return Intent("quit", text=name, keys=quit_keys)

    if verb == "open" and rest:
        name = re.sub(r"^(the|my)\s+", "", rest, flags=re.I).strip()
        name = re.sub(r"\s+(app|application)$", "", name, flags=re.I).strip()
        name = re.sub(r"\s+folder$", "", name, flags=re.I).strip()
        if (
            not name
            or len(name) > MAX_OPEN_CHARS
            or len(name.split()) > 4
            or not _OPEN_NAME.match(name)
            or _ARTICLE.match(name)
            or _TASKY.search(name)
            or _NOT_APP.search(name)
            or _ADDRESS.search(name)
            or name.lower() in {"tab", "window", "it", "this", "that", "up", "a new tab", "new tab"}
        ):
            return None
        return Intent("open", text=name)

    m = _SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        notches = DEFAULT_NOTCHES
        if m.group(2):
            notches = int(m.group(2))
            if not 1 <= notches <= MAX_NOTCHES:
                return None
        elif m.group(3):
            word = m.group(3)
            notches = 8 if "lot" in word else DEFAULT_NOTCHES if word == "more" else 1
        return Intent("scroll", dy=sign * notches * NOTCH_PX)

    m = _TAB.match(low)
    if m:
        keys = ("control", "tab") if m.group(1) == "next" else ("control", "shift", "tab")
        return Intent("press", keys=keys)

    m = _ZOOM.match(low)
    if m:
        # Win+= / Win+- would drive the Windows Magnifier, not the app.
        mod = "control" if sys.platform == "win32" else "cmd"
        return Intent("press", keys=(mod, "=") if m.group(1) == "in" else (mod, "-"))

    if verb == "press" and rest:
        chord = re.sub(r"^(the\s+)", "", rest, flags=re.I)
        chord = re.sub(r"\s+(key|keys)$", "", chord, flags=re.I).strip()
        words = chord.replace("+", " ").split()
        if not words or len(words) > 5:
            return None
        combo = parse_combo("+".join(words))
        if combo is not None:
            return Intent("press", keys=tuple(combo))

    m = _CLICK.match(low)
    if m:
        word = m.group(1).replace("-", "").replace(" ", "")
        if word == "doubleclick":
            return Intent("click", count=2)
        if word == "rightclick":
            return Intent("click", button="right")
        return Intent("click")

    m = _NAMED.match(s)
    if m and (named := _named(m.group(1))) is not None:
        return named

    m = _REPEAT.match(low)
    if m and last_scroll is not None and now is not None:
        t, dx, dy = last_scroll
        if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
            return Intent("repeat", dx=dx, dy=dy, scale=0.5 if m.group(2) else 1.0)
    return None


def _named(rest: str) -> Intent | None:
    """"the Save button" -> Intent("named", "Save", role="button"), or None
    when it does not look like an on-screen name."""
    q = _quoted(rest)
    name = q if q is not None else rest
    role = ""
    if q is None:
        name = re.sub(r"^(the|a|an)\s+", "", name, flags=re.I).strip()
        m = _ROLE_WORD.search(name)
        if m and m.start() > 0:
            role = " ".join(m.group(1).lower().split())
            name = name[: m.start()].strip()
            q2 = _quoted(name)
            name = q2 if q2 is not None else name
    if (not name or len(name) > MAX_OPEN_CHARS or len(name.split()) > MAX_NAME_WORDS
            or not name.isprintable() or re.search(r"[,;!?\n]", name)
            or name.lower() in {"it", "this", "that", "here", "there", "all", "enter", "return"}):
        return None
    return Intent("named", text=name, role=role)


def _norm(s: str) -> str:
    return " ".join(s.casefold().replace("…", " ").replace("...", " ").split()).strip(" .:")


def resolve(intent: Intent, table) -> Intent | None:
    """A "named" intent -> Intent("element", element=N) when exactly one
    enabled element of `table` (elements.ElementTable) has that name, else
    None: missing, ambiguous or disabled names go to the model."""
    if intent.kind != "named" or table is None:
        return None
    from .commands import element_name
    from .elements import ACTIONABLE

    want = _norm(intent.text)
    if not want:
        return None  # "click …": no name left, and every untitled element has none either
    roles = ROLE_HINTS.get(intent.role)
    hits = [n for n, el in table.elements.items()
            if _norm(element_name(el)) == want and el.get("enabled") is not False
            and (roles is None or el.get("role") in roles)]
    if len(hits) > 1:
        hits = [n for n in hits if table.elements[n].get("role") in ACTIONABLE]
    if len(hits) != 1:
        return None
    return Intent("element", text=intent.text, element=hits[0])


def _scaled(v: int, k: float) -> int:
    """`v` times `k`, at least one 40 px line, same direction."""
    if not v:
        return 0
    return int(math.copysign(max(40, round(abs(v) * k)), v))


def plan(intent: Intent, width: int, height: int, pointer: tuple[int, int] | None = None) -> list[str]:
    """Command lines for `intent` on a frame of `width` x `height` pixels.

    `pointer` is the user's pointer in that frame's pixels, or None when it
    is unknown or outside the frame. Scrolls land at the pointer when known
    (the pointer then does not jump), else at the frame centre. A click
    needs the pointer.
    """
    if width <= 0 or height <= 0:
        raise InstantError("no screen frame yet")
    if pointer is not None and not (0 <= pointer[0] < width and 0 <= pointer[1] < height):
        pointer = None
    x, y = pointer if pointer is not None else (width // 2, height // 2)
    k = intent.kind
    if k == "scroll":
        return [f"scroll {x} {y} {intent.dx} {intent.dy}"]
    if k == "repeat":
        return [f"scroll {x} {y} {_scaled(intent.dx, intent.scale)} {_scaled(intent.dy, intent.scale)}"]
    if k == "press":
        return ["press " + wire_combo(intent.keys)]
    if k == "clear":
        return ["clear"]
    if k == "type":
        return ["type " + quote(intent.text)]
    if k == "open":
        return ["open " + quote(intent.text)]
    if k == "quit":
        return ["open " + quote(intent.text), "wait 300", "press " + "+".join(intent.keys)]
    if k == "element":
        return [f"press #{intent.element}"]
    if k == "click":
        if pointer is None:
            raise InstantError("Point at what to click, then hold the talk keys and say “click”: "
                               "the pointer is not over the screen Freefall sees.")
        if intent.count == 2:
            return [f"double {x} {y}"]
        return [f"click {x} {y}" + (" right" if intent.button == "right" else "")]
    raise InstantError(f"unknown instant command {k!r}")


def pointer_in_frame(gx: float, gy: float, frame, displays: dict) -> tuple[int, int] | None:
    """Global Quartz point -> pixels of `frame`, or None when outside it.

    A cropped frame (target-app capture) carries `region` [x, y, w, h] in
    global points; a whole-display frame maps through its display's origin
    and size from `session.create`.
    """
    if not (isinstance(gx, (int, float)) and isinstance(gy, (int, float)) and math.isfinite(gx) and math.isfinite(gy)):
        return None
    region = frame.meta.get("region")
    if isinstance(region, list) and len(region) == 4 and all(isinstance(v, (int, float)) for v in region):
        ox, oy, w_pt, h_pt = region
    else:
        d = displays.get(frame.meta.get("display"))
        if not d:
            return None
        try:
            ox, oy = float(d["origin"][0]), float(d["origin"][1])
            w_pt, h_pt = float(d["width_pt"]), float(d["height_pt"])
        except (KeyError, IndexError, TypeError, ValueError):
            return None
    if not (w_pt > 0 and h_pt > 0):
        return None
    lx, ly = gx - ox, gy - oy
    if not (0 <= lx < w_pt and 0 <= ly < h_pt):
        return None
    return int(lx * frame.width / w_pt), int(ly * frame.height / h_pt)
