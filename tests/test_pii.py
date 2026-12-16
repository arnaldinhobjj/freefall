"""Opt-in PII redaction of screen text."""
from freefall.pii import redact_pii


def test_redacts_common_personal_data():
    text = ("Reply to jane.doe+news@example.co.uk or call +1 (415) 555-0132; card 4111 1111 1111 1111, "
            "SSN 078-05-1120, IBAN DE89 3704 0044 0532 0130 00")
    out = redact_pii(text)
    for secret in ("jane.doe", "555-0132", "4111", "078-05", "DE89"):
        assert secret not in out, secret
    assert "[email]" in out and "[phone]" in out and "[card]" in out and "[ssn]" in out and "[iban]" in out


def test_leaves_ordinary_numbers_alone():
    for text in ("Version 14.2.1", "1280 x 800", "Page 3 of 12", "2026-12-16 09:41", "Order 12345",
                 "card 4111 1111 1111 1112"):  # fails the Luhn check
        assert redact_pii(text) == text, text


def test_element_lines_keep_ids_and_coordinates():
    line = '#7 text "jane@example.com" @734,144'
    assert redact_pii(line) == '#7 text "[email]" @734,144'
    assert redact_pii('#12 cell "Call 415 555 0132" @1280,800') == '#12 cell "Call [phone]" @1280,800'


def test_config_flag_reaches_brain_config():
    from freefall.brain.loop import BrainConfig
    from freefall.config import Config

    assert Config().redact_pii is False and BrainConfig().redact_pii is False
