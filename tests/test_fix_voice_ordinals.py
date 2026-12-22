""""last message" is a position; "last name" is a name."""
import pytest

from freefall.live.resolve import match_ax


def pick(target, role, *titles):
    m = match_ax(target, [dict(role=role, title=t, x=0, y=10 + 30 * i, w=100, h=20) for i, t in enumerate(titles)])
    return m and m[0]["title"]


@pytest.mark.parametrize("role", ["AXRow", "AXLink", "AXButton", "AXStaticText", "row"])
def test_a_row_that_mentions_the_words_is_not_the_target(role):
    assert pick("last message", role, "Message from Ana", "Your last message bounced", "Message from Bob") == "Message from Bob"
    assert pick("first email", role, "Email from Ana", "Re: my first email", "Email from Bob") == "Email from Ana"
    assert pick("last message", role, "Message from Ana", "Delete last message", "Message from Bob") == "Message from Bob"


def test_a_name_with_an_ordinal_still_resolves():
    assert pick("last name field", "AXTextField", "First name", "Last name", "Company name") == "Last name"
    assert pick("first name", "field", "User name", "Enter your legal first name", "Last name") == "Enter your legal first name"
    assert pick("first avenue", "AXLink", "Park Avenue", "First Avenue", "Third Avenue") == "First Avenue"
    assert pick("the last step button", "AXButton", "First step", "Last step", "Step 3") == "Last step"
