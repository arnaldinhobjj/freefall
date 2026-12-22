"""Windows and Linux clients name roles "button", "field", ...: targets
resolve there as they do with the Mac's AXButton and AXTextField."""
import pytest

from freefall.live.resolve import match_ax

MAC = {"field": "AXTextField", "button": "AXButton", "text": "AXStaticText", "link": "AXLink", "row": "AXRow",
       "checkbox": "AXCheckBox", "menuitem": "AXMenuItem", "tab": "AXTab", "combobox": "AXComboBox", "radio": "AXRadioButton"}
SCREEN = [
    ("text", "Results for Jev", 10), ("field", "", 40), ("button", "Search", 70), ("field", "Search", 100),
    ("row", "Jev result 1", 130), ("row", "Jev result 2", 160), ("link", "Help", 190), ("text", "Help", 220),
    ("menuitem", "Export", 250), ("text", "Export", 235), ("checkbox", "Updates", 280), ("tab", "Settings", 310),
    ("combobox", "Country", 340), ("text", "Country", 330), ("radio", "Large", 370),
]


@pytest.mark.parametrize("target, y", [
    ("the search field", 100), ("search button", 70), ("the field", 40), ("second result", 160), ("help link", 190),
    ("export menu", 250), ("updates checkbox", 280), ("settings tab", 310), ("country box", 340), ("search", 70),
])
@pytest.mark.parametrize("mac", [True, False])
def test_targets_resolve_with_either_role_names(target, y, mac):
    els = [dict(role=MAC[r] if mac else r, title=t, x=10, y=yy, w=100, h=20) for r, t, yy in SCREEN]
    m = match_ax(target, els)
    assert m is not None and m[0]["y"] == y
