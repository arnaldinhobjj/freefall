"""A line break in typed text presses Return on Windows. No real input."""
from types import SimpleNamespace

from freefall.act import windows as W
from freefall.act.events import OSEvent


def test_line_break_is_sent_as_return(monkeypatch):
    monkeypatch.setattr(W, "time", SimpleNamespace(sleep=lambda _s: None))
    b = W.WindowsBackend.__new__(W.WindowsBackend)
    b._user32 = SimpleNamespace(MapVirtualKeyW=lambda vk, mode: 28)
    sent = []
    b._dispatch = sent.extend
    b.post(OSEvent("unicode", text="a\n\nb"))
    got = [(i.ki.wVk, i.ki.wScan, i.ki.dwFlags) for i in sent]
    ret = [(0x0D, 28, 0), (0x0D, 28, W.KEYEVENTF_KEYUP)]
    uni = [[(0, ord(c), W.KEYEVENTF_UNICODE), (0, ord(c), W.KEYEVENTF_UNICODE | W.KEYEVENTF_KEYUP)] for c in "ab"]
    assert got == uni[0] + ret + ret + uni[1]
    assert all(i.ki.dwExtraInfo == W.OUR_TAG for i in sent)
