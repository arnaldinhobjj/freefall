"""Element tables from the Windows and Linux clients, and names with no text."""
import pytest

from freefall import instant
from freefall.elements import parse_table


def table(*elements):
    els = [{"x": 10, "y": 20 * n, "w": 40, "h": 15, "n": n, **e} for n, e in enumerate(elements, 1)]
    return parse_table({"table": "t1", "frame_seq": 1, "frame": [800, 600], "elements": els})


@pytest.mark.parametrize("text", ["click …", 'click ":"', "press ...", "click '…'"])
def test_a_name_with_no_text_presses_nothing(text):
    intent = instant.match(text)
    if intent is not None:
        assert instant.resolve(intent, table({"role": "AXButton"}, {"role": "AXButton", "title": "Send"})) is None
