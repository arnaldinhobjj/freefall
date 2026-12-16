"""The kinds of irreversible steps: one list for Python and the Rust port."""
import re
from pathlib import Path

from freefall.decide import local, taxonomy


def test_kinds_name_each_category():
    assert taxonomy.kinds("click Send") == ["sends a message or posts"]
    assert taxonomy.kinds("Place order and pay now") == ["pays or buys"]
    assert taxonomy.kinds("Empty Trash") == ["deletes"]
    assert taxonomy.kinds("type the password") == ["enters credentials"]
    assert taxonomy.kinds("Authorize this app") == ["grants access"]
    assert taxonomy.kinds("Shut Down your Mac") == ["shuts down or resets"]
    assert taxonomy.kinds("open Safari and scroll") == []


def test_offline_risk_uses_every_kind():
    for words in ("submit the form", "subscribe", "grant access", "factory reset", "discard draft"):
        assert local.risk_level(words) == 4.0, words


def test_rust_port_has_the_same_pattern():
    rs = (Path(__file__).parents[1] / "clients/brain/src/decide.rs").read_text()
    m = re.search(r'pub static RISKY[^"]*r"\(\?i\)(.*?)"', rs, re.S)
    assert m and m.group(1) == taxonomy.ANY
