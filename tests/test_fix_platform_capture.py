import sys
from types import SimpleNamespace

import pytest

from freefall.capture import backends


@pytest.fixture
def mac_with_mss(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "mss", SimpleNamespace(MSS=object))

    def no_sck(*a, **kw):
        raise ImportError("no ScreenCaptureKit")
    monkeypatch.setattr(backends, "SCKBackend", no_sck)


@pytest.mark.parametrize("prefer", ["mss", "auto"])
def test_a_hidden_app_is_never_captured_by_the_fallback_backend(mac_with_mss, prefer):
    with pytest.raises(backends.CaptureError, match="exclude"):
        backends.make_backend(prefer, ["com.example.secrets"])


def test_the_fallback_still_works_when_nothing_is_hidden(mac_with_mss):
    assert backends.make_backend("auto").name == "mss"
