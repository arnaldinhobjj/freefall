import pytest

from freefall.pii import redact_pii


@pytest.mark.parametrize("phone", ["01.23.45.67.89", "06-12-34-56-78", "+49-30-1234567", "+33 1.23.45.67.89"])
def test_phone_numbers_that_look_like_dates_are_redacted(phone):
    assert redact_pii(f"call {phone} now") == "call [phone] now"


@pytest.mark.parametrize("text", ["22-12-2026 1430", "2026-12-22 10", "due 22.12.2026 - 23.12.2026"])
def test_dates_stay(text):
    assert redact_pii(text) == text
