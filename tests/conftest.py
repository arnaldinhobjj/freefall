import pytest

from freefall.server.session import Session


@pytest.fixture(autouse=True)
def instant_confirmations(monkeypatch):
    """Scripted clients answer confirmations at once; the real cooldown
    (Session.CONFIRM_COOLDOWN_S) has its own test in test_permissions.py."""
    monkeypatch.setattr(Session, "CONFIRM_COOLDOWN_S", 0.0)
