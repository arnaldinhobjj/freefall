"""Optional redaction of personal data in screen text sent to cloud models.

With `redact_pii = true`, accessibility text (the element table and app
state the planner reads) has email addresses, phone numbers, payment card
numbers, US social security numbers and IBANs replaced by a tag such as
[email]. The screenshot itself is not changed: use a local model, or
Private mode, to keep pixels at home. Off by default, because the planner
sometimes needs the text (a recipient's address) to pick the right element.
"""
from __future__ import annotations

import re

EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")
# Next to a full stop or colon too ("Tel:07700 900123."), but not a part of a
# longer dotted or colon number (12:30:45, 1.2.3).
PHONE = re.compile(r"(?<![\w+])(?<!\d[:.])\+?\(?\d[\d ().-]{6,}\d(?!\w|[:.]\d)")
IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
# A whole date, not the first digits of a longer number (01.23.45.67.89).
DATE = re.compile(r"(?<![\d+])(?<!\d[./-])(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[./-]\d{1,2}[./-](?:\d{4}|\d{2}))(?![./-]?\d)")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _card(m: re.Match) -> str:
    digits = re.sub(r"\D", "", m.group(0))
    return "[card]" if 13 <= len(digits) <= 19 and _luhn(digits) else m.group(0)


def _phone(m: re.Match) -> str:
    text = m.group(0)
    digits = re.sub(r"\D", "", text)
    if not 9 <= len(digits) <= 15 or DATE.search(text) or IPV4.fullmatch(text):
        return text
    return "[phone]"


def redact_pii(text: str) -> str:
    text = EMAIL.sub("[email]", text)
    text = IBAN.sub("[iban]", text)
    text = CARD.sub(_card, text)
    text = SSN.sub("[ssn]", text)
    return PHONE.sub(_phone, text)
