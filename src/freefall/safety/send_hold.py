"""A send the user held stays held.

"Don't post it yet", "wait", or a change said over "Sending in 3 seconds": from
then on nothing may be sent by the clock alone. While the hold lasts, in that
task and the next ones, every step that could send asks on a card, however it
would do it: a button, a click at a point, Return, Cmd+Return or a line break
in typed text. Only the user ends it: "send it" (then the next send counts
down as usual) or a yes on the card (then the task after this one does).
"""
from __future__ import annotations

import re

from ..commands import Command, element_name, element_role

_SEND = r"(?:send|sent|sending|post|posting|submit|submitting|publish|publishing|reply|tweet|forward|share)"
_HOLDS = re.compile(
    rf"\b(?:don't|dont|do not|not|never|without|won't|nicht|n[aã]o|ne)\W+(?:\w+\W+){{0,2}}?{_SEND}\b"
    rf"|\bbefore (?:you |we |i |it |it's |its )?(?:\w+ )?{_SEND}\b|\bnot yet\b"
    r"|\blet me (?:just |first |quickly )?(?:read|review|proofread|double[- ]check|think)\b"
    r"|\blet me \w+ .{0,40}\b(?:first|before)\b"
    r"|\b(?:hold off|(?:just|only) (?:a |the )?draft|draft only|ask me (?:before|first)|check with me)\b"
    rf"|\bwait\b.{{0,40}}\b{_SEND}\b"
    r"|\b(?:n[aã]o|no) (?:l[oae]s? |me |se )?(?:envi|env[ií]|mand|public|post)\w*|\bpas (?:envoyer|encore)\b|\bnicht (?:ab)?senden\b", re.I)
_UNSURE = {"yet", "later", "tomorrow", "tonight", "until", "till", "before", "after", "when", "once", "if", "unless",
           "first", "draft", "no", "not", "don't", "dont", "never", "without", "won't", "cannot", "can't", "wait",
           "hold", "cancel", "stop", "should", "would", "could", "did", "didn't", "nicht", "não", "nao"}
_LEAD = (r"(?:(?:ok|okay|yes|yeah|yep|sure|perfect|great|good|now|then|and|please|just|freefall|go ahead(?: and)?|"
         r"alright|all right|let's|lets|you can|you may|can you|i want you to|looks good|sounds good|that's (?:good|great|fine|perfect))\W+)*")
_ASKS = re.compile(rf"(?:^|[.,;!?]|\band\b|\bthen\b)\W*{_LEAD}(?:send|post|submit|publish)"
                   r"(?:\W*$|\W+(?:it|this|that|them|now|the|my|to)\b)", re.I)
_REDIRECT = re.compile(r"^\W*(?:freefall\W+)?(?:no|wait|hold on)\W+(?:no\W+)?(?=(?:send|post) (?:it|that|this) (?:to|on|in) \w)", re.I)
_ALLOWS = re.compile(rf"^\W*{_LEAD}go ahead\W*(?:now|please|with it|with that|then)?\W*$", re.I)


def _plain(text: str) -> str:
    return text.replace("’", "'").strip()


def holds_send(text: str) -> bool:
    """The user says not to send, or not yet: "don't post it yet", "let me read this out"."""
    return _HOLDS.search(_plain(text)) is not None


def asks_to_send(text: str) -> bool:
    """A new, clear request to send what was held: "okay, send it now". Any
    doubt ("send it later", "should I send it?") is not one."""
    text = _plain(text)
    text = _REDIRECT.sub("", text)  # "no, send it to Paulo instead"
    if set(re.findall(r"[\w']+", text.lower())) & _UNSURE or holds_send(text):
        return False
    return _ASKS.search(text) is not None or _ALLOWS.match(text) is not None


FIELDS = {"textfield", "textarea", "combobox", "searchfield"}
# Too large to say what a click on them reaches.
_AREAS = {"group", "webarea", "window", "scrollarea", "splitgroup", "layoutarea", "list", "table", "outline", "unknown", "image"}
_LABEL = re.compile(rf"\b{_SEND}\b|\b(?:comment|ok|okay|yes|confirm|done|go|invite|schedule|finish|enviar|publicar|envoyer|senden)\b", re.I)
_FINDS = re.compile(r"\b(?:address|url|search|find|filter|location|spotlight)\b", re.I)
_FIND_KEYS = ({"cmd", "l"}, {"cmd", "t"}, {"cmd", "f"}, {"cmd", "space"}, {"cmd", "k"}, {"control", "l"}, {"control", "t"})


def _keys(cmd: Command) -> set[str]:
    keys = [cmd.args["key"]] if "key" in cmd.args else list(cmd.args.get("keys") or [])
    return {k.removeprefix("right") if k != "right" else k for k in keys}


def finds(cmd: Command, element: dict | None, before: bool) -> bool:
    """After this step, does typing go into an address or search field? There
    a Return looks something up."""
    if cmd.verb == "press":
        return _keys(cmd) in _FIND_KEYS or (before and not _keys(cmd) & {"tab", "escape", "return", "enter"})
    if cmd.verb in ("click", "double", "el_press", "el_focus", "el_type"):
        return element is not None and element_role(element) in FIELDS \
            and _FINDS.search(element_name(element)) is not None and "\n" not in str(cmd.args.get("text", ""))
    if cmd.verb == "type":
        return before and "\n" not in cmd.args["text"]
    return before and cmd.verb not in ("open", "drag")


def element_at(elements: list[dict], x: float, y: float) -> dict | None:
    """The smallest known control under a point, or None."""
    under = [e for e in elements if element_role(e) not in _AREAS
             and e["x"] <= x <= e["x"] + e["w"] and e["y"] <= y <= e["y"] + e["h"]]
    return min(under, key=lambda e: e["w"] * e["h"], default=None)


def composes_mail(elements: list[dict]) -> bool:
    """A mail being written shows its Subject field: there a line break in the
    text is only a line break. In a chat it sends."""
    return any(re.match(r"(?:subject|assunto|asunto|objet|betreff)\b", element_name(e), re.I) for e in elements)


def could_send(cmd: Command, element: dict | None, *, finding: bool = False, mail: bool = False) -> bool:
    """Could this step send something? `element`: what it acts on, None when
    that is not known. Unknown counts as yes."""
    if cmd.verb in ("click", "double", "el_press"):
        if element is None:
            return True
        if element_role(element) in FIELDS:
            return False
        name = element_name(element)
        return not name or _LABEL.search(name) is not None
    if cmd.verb in ("press", "hold"):
        keys = _keys(cmd)
        if keys & {"return", "enter"}:
            if "shift" in keys and len(keys) == 2:
                return False  # a line break everywhere
            return not (finding and len(keys) == 1)
        return keys == {"cmd", "shift", "d"} or keys == {"space"}
    if cmd.verb in ("type", "el_type"):
        text = cmd.args["text"].replace("\r", "\n")
        if "\n" not in text or (finding and text.count("\n") == 1 and text.endswith("\n")):
            return False
        return text.endswith("\n") or not mail
    return False


def only_fills(cmd: Command, element: dict | None) -> bool:
    """Clicking into a known text field, or typing there without a line break: it sends nothing."""
    return cmd.verb in ("click", "el_press", "el_focus", "el_type") and element is not None \
        and element_role(element) in FIELDS and not re.search(r"[\r\n]", str(cmd.args.get("text", "")))
