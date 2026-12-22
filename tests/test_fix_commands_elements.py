"""Element tables from the Windows and Linux clients, and names with no text."""
import pytest

from freefall import instant
from freefall.elements import parse_table

CLIENT_ROLES = ("button", "field", "link", "tab", "menuitem", "cell", "row", "checkbox", "radio", "combobox", "slider")


def table(*elements):
    els = [{"x": 10, "y": 20 * n, "w": 40, "h": 15, "n": n, **e} for n, e in enumerate(elements, 1)]
    return parse_table({"table": "t1", "frame_seq": 1, "frame": [800, 600], "elements": els})


@pytest.mark.parametrize("text", ["click …", 'click ":"', "press ...", "click '…'"])
def test_a_name_with_no_text_presses_nothing(text):
    intent = instant.match(text)
    if intent is not None:
        assert instant.resolve(intent, table({"role": "AXButton"}, {"role": "AXButton", "title": "Send"})) is None


@pytest.mark.parametrize("role", CLIENT_ROLES)
def test_nameless_controls_from_windows_and_linux_stay_in_the_table(role):
    assert len(table({"role": role})) == 1
    assert len(table({"role": "group"}, {"role": "text"}, {"role": "image"}, {"role": "window"})) == 0


@pytest.mark.parametrize("text, role", [
    ("click the Save button", "button"), ("click the Save link", "link"), ("click the Save tab", "tab"),
    ("click the Save checkbox", "checkbox"), ("click the Save menu item", "menuitem"), ("click the Save field", "field"),
])
def test_role_words_find_windows_and_linux_elements(text, role):
    hit = instant.resolve(instant.match(text), table({"role": "text", "title": "Save"}, {"role": role, "title": "Save"}))
    assert hit is not None and hit.element == 2


def test_the_control_wins_over_text_of_the_same_name():
    hit = instant.resolve(instant.match("click Save"), table({"role": "text", "title": "Save"}, {"role": "button", "title": "Save"}))
    assert hit is not None and hit.element == 2
