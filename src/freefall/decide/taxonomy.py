"""Kinds of irreversible, high-stakes actions that always need the user's yes.

One list, used three ways: the offline risk check (local.RISKY is
built from it, and clients/brain/src/decide.rs mirrors the pattern), the
remote risk check's flag (gate.flagged), and the confirmation the user sees
("Freefall wants to click Send in Mail: sends a message").

An action matches a kind when the words of the action, its target element,
the task or recent steps name it. Matching asks; it never denies.
"""
from __future__ import annotations

import re

# (label shown to the user, words). Word lists are regex alternations.
KINDS: list[tuple[str, str]] = [
    ("sends a message or posts", r"send|sent|reply|forward|publish|post|tweet|submit"),
    ("pays or buys", r"buy|purchase|pay|payment|checkout|place\s+order|order\s+now|transfer|wire|subscribe"),
    ("deletes", r"delete|remove|erase|trash|empty\s+trash|permanently|uninstall|format|rm\s+-rf|drop\s+table|discard"),
    ("enters credentials", r"password|passcode|credentials?"),
    ("grants access", r"authorize|grant\s+access|make\s+public|change\s+permissions"),
    ("shuts down or resets", r"shut\s+down|factory\s+reset"),
]
PATTERNS = [(label, re.compile(rf"\b({words})\b", re.I)) for label, words in KINDS]
# Every kind in one pattern (decide/local.RISKY).
ANY = r"\b(" + "|".join(words for _, words in KINDS) + r")\b"


def kinds(text: str) -> list[str]:
    """The labels of every kind `text` names, in KINDS order."""
    return [label for label, rx in PATTERNS if rx.search(text)]
