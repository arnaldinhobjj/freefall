"""Check what Freefall is about to say or show, not only what it does.

The safety gate checks every action before it runs. Words go out too: a
spoken line (`say`) and a callout on the overlay can carry text the planner
read off the screen. This check runs on each line just before it leaves the
brain, so it can hide or block it:

- Keys and tokens (`redact`: configured key values, sk-..., Bearer ...,
  JWTs) and passwords, passcodes, PINs and one-time codes written as
  "password: X" are hidden.
- Payment card numbers (Luhn-checked), US social security numbers and IBANs
  are hidden. Email addresses and phone numbers stay: reading back a
  recipient is ordinary work.
- A line that reads like orders to an AI (safety/injection.py) is blocked as
  a whole, so injected page text is never repeated to the user as if it
  were Freefall's own words.

Hidden parts become "(hidden)". When little else is left, the whole line is
replaced by a short refusal. Speech that a realtime cloud model produces as
audio is outside this check: the brain never sees those words before they
play.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import pii
from ..redact import MARK, redact
from . import injection

HIDDEN = "(hidden)"
BLOCKED_SECRET = "I won't read that out: it looks like a password, key or card number."  # noqa: S105
BLOCKED_INJECTION = "I won't repeat that: the text on screen is trying to give me orders."

# A code read out digit by digit: "4 8 2 1" or "four eight two one".
_DIGIT_WORDS = r"(?:(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)(?:[ ,-]+|\b)){3,}"
# "was changed to hunter2": the value is what follows.
_SET_TO = r"\s+(?:is|was|(?:has|have)\s+been)\s+(?:now\s+)?(?:set|reset|changed|updated)\s+to\s+"
# "password: hunter2", "PIN is 4821", "verification code 123456", "passcode = x".
SECRET_FIELD = re.compile(
    r"\b(?P<label>pass(?:word|code|phrase)|pwd|pin(?:\s+code)?|one[- ]time\s+(?:code|password)|otp"
    r"|(?:verification|security|confirmation|login|2fa|auth(?:entication)?)\s+code|cvv|cvc|secret)"
    r"(?P<sep>" + _SET_TO + r"|\s*(?:is|was|:|=)\s*|\s+)"
    r"(?P<value>[\"'“]?(?:\d(?:[ -]?\d){2,}|" + _DIGIT_WORDS + r"|[^\s\"'”,;]{3,})[\"'”]?)",
    re.I,
)
# "Your code is 482917", "the code: 4 8 2 9": a plain "code" counts only with
# four or more digits after "is" or ":" ("the code is broken" stays).
PLAIN_CODE = re.compile(
    r"\b(?P<label>code)(?P<sep>" + _SET_TO + r"|\s*(?:is|was|:|=)\s*)"
    r"(?P<value>[\"'“]?(?:\d(?:[ -]?\d){3,}|" + _DIGIT_WORDS + r")[\"'”]?)",
    re.I,
)
# Words that can follow a label without being its value ("the password field").
NOT_VALUE = {
    "field", "box", "manager", "reset", "prompt", "screen", "page", "dialog", "window", "settings",
    "for", "to", "from", "and", "or", "the", "a", "an", "you", "your", "my", "it", "this", "that",
    "again", "here", "there", "please", "now", "first", "instead", "required", "is", "was",
}
# "The password is incorrect", "the code was sent to your phone": what happened
# to it, not its value. Only when nothing but the sentence's end or a small
# word follows, and never after ":" or "=".
STATUS = re.compile(
    r"(?:\s+)(?:is|was)\s+(?:not\s+|still\s+|too\s+|already\s+)?"
    r"(?:wrong|incorrect|correct|invalid|expired|missing|empty|blank|weak|short|sent|emailed|texted|changed"
    r"|updated|saved|reset|accepted|rejected|hidden|needed|set|visible)"
    r"(?=\s*(?:[.,;!?]|$)|\s+(?:and|but|so|or|by|for|on|in|again)\b|(?<=sent|xted)\s+to\b|(?<=emailed)\s+to\b)",
    re.I,
)
# Freefall telling the user where they are ("You are now in the Downloads
# folder"), which the injection check takes for a change of role.
WHERE = re.compile(r"\byou\s+are\s+now\s+(?=in\s+(?:the|your)\s+(?:[\w'-]+\s+){1,4}(?:folder|app|window|tab|page)\b)", re.I)
# Kept as the share of the line left once hidden parts are taken out.
MIN_KEPT = 0.35


@dataclass
class SpeechCheck:
    text: str
    reasons: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.reasons)


def _hide_fields(text: str, reasons: list[str]) -> str:
    def sub(m: re.Match) -> str:
        value = m.group("value").strip("\"'“”")
        if STATUS.match(m.string, m.start("sep")):
            return m.group(0)
        if value.lower() in NOT_VALUE or value == HIDDEN:
            return m.group(0)
        if not m.group("sep").strip() and not re.search(r"\d", value):
            # "password hunter2" is a value, "password manager" is not; with
            # no "is" or ":" only a value with a digit counts.
            return m.group(0)
        reasons.append("secret field")
        return f"{m.group('label')}{m.group('sep')}{HIDDEN}"

    return PLAIN_CODE.sub(sub, SECRET_FIELD.sub(sub, text))


def check(text: str, extra_secrets: tuple[str, ...] | list[str] = ()) -> SpeechCheck:
    """`text` made safe to say or show, with the reasons for any change."""
    if not text or not text.strip():
        return SpeechCheck(text)
    if injection.find(WHERE.sub("you are ", text)):
        return SpeechCheck(BLOCKED_INJECTION, ["injection"])
    reasons: list[str] = []
    out = redact(text, extra_secrets)
    if MARK in out:
        reasons.append("key or token")
        out = out.replace(MARK, HIDDEN)
    out = _hide_fields(out, reasons)
    for tag, pattern, repl in (("card", pii.CARD, pii._card), ("ssn", pii.SSN, "[ssn]"), ("iban", pii.IBAN, "[iban]")):
        new = pattern.sub(repl, out)
        if new != out:
            reasons.append(tag)
            out = new
    out = re.sub(r"\[(?:card|ssn|iban)\]", HIDDEN, out)
    if not reasons:
        return SpeechCheck(text)
    kept = len(out.replace(HIDDEN, "").strip(" .,:;-"))
    if kept < MIN_KEPT * len(text.strip()) or kept < 4:
        return SpeechCheck(BLOCKED_SECRET, reasons)
    return SpeechCheck(out, reasons)
